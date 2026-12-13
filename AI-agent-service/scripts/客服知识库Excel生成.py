# -*- coding: utf-8 -*-
"""
Generate customer-service knowledge-base Excel files from source documents.

What this script does:
1. Read files from a source folder.
2. Extract text from txt/md/csv/xlsx/docx/pdf when supported by the local Python env.
3. Call the AI chat API configured in ai.py.
4. Ask AI to produce clean KB entries mapped to the 7 customer-service KBs.
5. Write one master xlsx and one xlsx per KB for the later upload script.

The script bypasses system proxies by default, matching 客服知识库写入.py.
Use --use-proxy only when you explicitly want to use the desktop/system proxy.
"""

import argparse
import csv
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from xml.sax.saxutils import escape


ROOT = Path(__file__).resolve().parent
DEFAULT_SOURCE_DIR = ROOT / "知识库整理"
DEFAULT_OUTPUT_DIR = ROOT / "kb_excel_output"
DEFAULT_AI_PATH = ROOT / "ai.py"

SUPPORTED_EXTS = {
    ".txt",
    ".md",
    ".csv",
    ".xlsx",
    ".xlsm",
    ".docx",
    ".pdf",
}

KB_DEFS = {
    "01": {
        "name": "平台与会员",
        "scope": "平台介绍、适用人群、会员权益、会员费用、入驻流程、认证资料、账号资料。",
        "exclude": "具体功能点击路径、交易纠纷判责、具体报价。",
    },
    "02": {
        "name": "功能操作",
        "scope": "APP/系统功能怎么用，包括发布、上下架、编辑、报价单、图片上传、搜索、系统异常。",
        "exclude": "平台规则解释、交易纠纷、会员销售话术。",
    },
    "03": {
        "name": "交易流程",
        "scope": "报价、确认交易、发货、验机、打款、退货、退款基础流程、取消交易、物流流程。",
        "exclude": "具体订单状态、赔偿承诺、纠纷判责结果。",
    },
    "04": {
        "name": "规则与风控",
        "scope": "平台规则、违规、账号限制、封禁、投诉纠纷、资质审核、安全风控、敏感资料。",
        "exclude": "普通功能教程、具体账号处理结论。",
    },
    "05": {
        "name": "增长与经营",
        "scope": "曝光提升、卖大哥、榜单、经营建议、成交提升、报价转化、商户活跃。",
        "exclude": "具体功能按钮教程、具体流量承诺。",
    },
    "06": {
        "name": "销售转化话术",
        "scope": "会员转化、价格异议、邀请入驻、催成交、沉默商户激活、BD/客服可复制话术。",
        "exclude": "平台正式规则、功能教程、交易纠纷处理。",
    },
    "07": {
        "name": "价格与行情",
        "scope": "行情波动、成色/容量/版本/维修/电池对价格的影响、报价口径解释。",
        "exclude": "具体单台机器报价、实时回收价、最终成交承诺。",
    },
}

OUTPUT_HEADERS = [
    "kb_code",
    "kb_name",
    "id",
    "title",
    "scenario",
    "answer",
    "steps",
    "notes",
    "questions",
    "keywords",
    "content",
    "source_file",
    "source_ext",
    "source_chunk",
    "confidence",
    "review_suggestion",
    "status",
    "updated_at",
]

HEADER_LABELS = {
    "kb_code": "知识库编号",
    "kb_name": "知识库名称",
    "id": "文档ID",
    "title": "标题",
    "scenario": "适用场景",
    "answer": "标准回答",
    "steps": "操作步骤/规则说明",
    "notes": "注意事项",
    "questions": "示例问法",
    "keywords": "关键词",
    "content": "知识内容Markdown",
    "source_file": "来源文件",
    "source_ext": "来源类型",
    "source_chunk": "来源分段",
    "confidence": "AI置信度",
    "review_suggestion": "审核建议",
    "status": "状态",
    "updated_at": "更新时间",
}


def log(message):
    print(f"[{time.strftime('%H:%M:%S')}] {message}")


def configure_no_proxy(url):
    host = urllib.parse.urlparse(url).hostname
    if not host:
        return
    current = os.environ.get("NO_PROXY") or os.environ.get("no_proxy") or ""
    values = [value.strip() for value in current.split(",") if value.strip()]
    if host not in values:
        values.append(host)
    os.environ["NO_PROXY"] = ",".join(values)
    os.environ["no_proxy"] = ",".join(values)


def read_ai_config(ai_path):
    text = Path(ai_path).read_text(encoding="utf-8", errors="ignore")

    def pick(name, default=""):
        pattern = rf"^\s*{re.escape(name)}\s*=\s*[\"']([^\"']+)[\"']"
        match = re.search(pattern, text, flags=re.MULTILINE)
        return match.group(1).strip() if match else default

    config = {
        "api_url": pick("AI_API_URL"),
        "token": pick("AI_TOKEN"),
        "model": pick("TARGET_MODEL", "Doubao-pro-32k"),
    }
    missing = [key for key, value in config.items() if not value]
    if missing:
        raise RuntimeError(f"Cannot read AI config from {ai_path}: missing {', '.join(missing)}")
    return config


def safe_id(text, max_len=120):
    text = re.sub(r"\s+", "_", text.strip())
    text = re.sub(r"[^0-9A-Za-z_\-\u4e00-\u9fff]+", "_", text)
    return text.strip("_")[:max_len] or "untitled"


def stable_hash(text, length=8):
    return hashlib.md5(text.encode("utf-8", errors="ignore")).hexdigest()[:length]


def read_text_file(path):
    for encoding in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return path.read_text(encoding=encoding)
        except UnicodeDecodeError:
            continue
    return path.read_text(encoding="utf-8", errors="ignore")


def extract_csv(path):
    text = read_text_file(path)
    sample = text[:2048]
    try:
        dialect = csv.Sniffer().sniff(sample)
    except csv.Error:
        dialect = csv.excel
    rows = []
    reader = csv.reader(text.splitlines(), dialect)
    for row in reader:
        if any(cell.strip() for cell in row):
            rows.append(" | ".join(cell.strip() for cell in row))
    return "\n".join(rows)


def extract_xlsx_with_openpyxl(path):
    try:
        import openpyxl
    except Exception:
        return None

    wb = openpyxl.load_workbook(path, data_only=True, read_only=True)
    chunks = []
    for sheet in wb.worksheets:
        chunks.append(f"Sheet: {sheet.title}")
        for row in sheet.iter_rows(values_only=True):
            values = ["" if cell is None else str(cell).strip() for cell in row]
            if any(values):
                chunks.append(" | ".join(values))
    return "\n".join(chunks)


def extract_xlsx_minimal(path):
    """Very small xlsx text extractor, used when openpyxl is unavailable."""
    shared_strings = []
    with zipfile.ZipFile(path) as zf:
        if "xl/sharedStrings.xml" in zf.namelist():
            xml = zf.read("xl/sharedStrings.xml").decode("utf-8", errors="ignore")
            shared_strings = [
                re.sub(r"<[^>]+>", "", item)
                for item in re.findall(r"<si[^>]*>(.*?)</si>", xml, flags=re.S)
            ]
        sheet_names = [name for name in zf.namelist() if name.startswith("xl/worksheets/sheet")]
        lines = []
        for sheet in sorted(sheet_names):
            xml = zf.read(sheet).decode("utf-8", errors="ignore")
            for row_xml in re.findall(r"<row[^>]*>(.*?)</row>", xml, flags=re.S):
                cells = []
                for cell_xml in re.findall(r"<c[^>]*?(?:t=\"([^\"]+)\")?[^>]*>(.*?)</c>", row_xml, flags=re.S):
                    cell_type, body = cell_xml
                    match = re.search(r"<v[^>]*>(.*?)</v>", body, flags=re.S)
                    if not match:
                        continue
                    value = match.group(1)
                    if cell_type == "s" and value.isdigit() and int(value) < len(shared_strings):
                        value = shared_strings[int(value)]
                    cells.append(value.strip())
                if any(cells):
                    lines.append(" | ".join(cells))
        return "\n".join(lines)


def extract_docx(path):
    try:
        import docx
    except Exception as exc:
        raise RuntimeError("docx support requires python-docx") from exc
    document = docx.Document(path)
    parts = []
    for paragraph in document.paragraphs:
        text = paragraph.text.strip()
        if text:
            parts.append(text)
    for table in document.tables:
        for row in table.rows:
            values = [cell.text.strip().replace("\n", " ") for cell in row.cells]
            if any(values):
                parts.append(" | ".join(values))
    return "\n".join(parts)


def extract_pdf(path):
    try:
        import pypdf
    except Exception:
        pypdf = None
    if pypdf:
        parts = []
        with path.open("rb") as handle:
            reader = pypdf.PdfReader(handle)
            for page in reader.pages:
                parts.append(page.extract_text() or "")
        return "\n".join(parts)

    try:
        import PyPDF2
    except Exception:
        PyPDF2 = None
    if PyPDF2:
        parts = []
        with path.open("rb") as handle:
            reader = PyPDF2.PdfReader(handle)
            for page in reader.pages:
                parts.append(page.extract_text() or "")
        return "\n".join(parts)

    try:
        import pdfplumber
    except Exception:
        pdfplumber = None
    if pdfplumber:
        parts = []
        with pdfplumber.open(path) as pdf:
            for page in pdf.pages:
                parts.append(page.extract_text() or "")
        return "\n".join(parts)

    raise RuntimeError("pdf support requires pypdf, PyPDF2 or pdfplumber")


def extract_text(path):
    ext = path.suffix.lower()
    if ext in {".txt", ".md"}:
        return read_text_file(path)
    if ext == ".csv":
        return extract_csv(path)
    if ext in {".xlsx", ".xlsm"}:
        return extract_xlsx_with_openpyxl(path) or extract_xlsx_minimal(path)
    if ext == ".docx":
        return extract_docx(path)
    if ext == ".pdf":
        return extract_pdf(path)
    raise RuntimeError(f"unsupported file type: {ext}")


def split_text(text, max_chars):
    text = re.sub(r"\r\n?", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if not text:
        return []

    paragraphs = [part.strip() for part in re.split(r"\n\s*\n", text) if part.strip()]
    chunks = []
    current = []
    current_len = 0
    for paragraph in paragraphs:
        if len(paragraph) > max_chars:
            if current:
                chunks.append("\n\n".join(current))
                current = []
                current_len = 0
            for start in range(0, len(paragraph), max_chars):
                chunks.append(paragraph[start : start + max_chars])
            continue
        if current and current_len + len(paragraph) + 2 > max_chars:
            chunks.append("\n\n".join(current))
            current = [paragraph]
            current_len = len(paragraph)
        else:
            current.append(paragraph)
            current_len += len(paragraph) + 2
    if current:
        chunks.append("\n\n".join(current))
    return chunks


def build_system_prompt():
    kb_lines = []
    for code, item in KB_DEFS.items():
        kb_lines.append(
            f"{code}_{item['name']}：适合放入：{item['scope']} 不适合放入：{item['exclude']}"
        )
    return f"""你是侠客汇 AI 客服知识库整理助手。

你的任务：阅读输入资料，提炼出适合写入客服知识库的知识条目，并分配到 7 个知识库之一。

7 个知识库范围：
{chr(10).join(kb_lines)}

整理要求：
1. 每个条目只能属于一个知识库。
2. 每个条目只解决一个清晰主题，不要把多个主题混在一起。
3. content 必须是可直接写入知识库的正文，不要包含文件名、id、来源路径。
4. content 第一行必须使用一个 Markdown 标题，例如：### 会员入驻与权益。
5. 后续不要再使用 ### 或 ####，小标题请写成“主题：”“步骤：”“注意事项：”“示例问法：”。
6. 涉及退款、赔偿、封号、审核结果、具体订单、具体手机报价，不要承诺结果，要写明需要人工确认。
7. 如果资料没有客服问答价值，返回空数组。
8. 不要编造资料中没有的信息。

只输出合法 JSON，不要输出 Markdown 代码块：
{{
  "items": [
    {{
      "kb_code": "01",
      "title": "条目标题",
      "scenario": "用户在什么情况下会问这个问题",
      "answer": "客服可以直接参考的标准回答",
      "steps": "如果有流程或规则，写清楚步骤；没有则为空",
      "notes": "不能承诺、必须转人工或需要注意的边界；没有则为空",
      "questions": ["用户可能问法1", "用户可能问法2"],
      "keywords": ["关键词1", "关键词2"],
      "confidence": 0.8
    }}
  ]
}}
"""


def call_ai(config, source_name, chunk_index, total_chunks, text, bypass_proxy=True, timeout=120):
    user_prompt = f"""资料文件：{source_name}
资料分段：{chunk_index}/{total_chunks}

资料内容：
{text}
"""
    payload = {
        "model": config["model"],
        "messages": [
            {"role": "system", "content": build_system_prompt()},
            {"role": "user", "content": user_prompt},
        ],
    }
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        config["api_url"],
        data=body,
        headers={"Content-Type": "application/json", "token": config["token"]},
        method="POST",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    if bypass_proxy:
        response_ctx = opener.open(request, timeout=timeout)
    else:
        response_ctx = urllib.request.urlopen(request, timeout=timeout)
    with response_ctx as response:
        response_text = response.read().decode("utf-8", errors="replace")
    result = json.loads(response_text)
    if "choices" not in result:
        raise RuntimeError(f"AI API returned unexpected response: {result}")
    return result["choices"][0]["message"]["content"].strip()


def parse_ai_json(reply):
    reply = reply.strip()
    if reply.startswith("```json"):
        reply = reply[7:]
    if reply.startswith("```"):
        reply = reply[3:]
    if reply.endswith("```"):
        reply = reply[:-3]
    reply = reply.strip()
    try:
        data = json.loads(reply)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", reply, flags=re.S)
        if not match:
            raise
        data = json.loads(match.group(0))
    if isinstance(data, list):
        return data
    return data.get("items", [])


def normalize_content(title, content):
    title = (title or "未命名知识条目").strip()
    content = (content or "").strip()
    content = re.sub(r"^```(?:markdown|md)?\s*", "", content)
    content = re.sub(r"\s*```$", "", content)
    if not re.match(r"^#{1,6}\s+", content):
        content = f"### {title}\n\n{content}"
    lines = []
    has_heading = False
    for raw_line in content.splitlines():
        line = raw_line.rstrip()
        heading = re.match(r"^(#{1,6})\s*(.+)$", line.strip())
        if heading:
            if not has_heading:
                lines.append(f"### {heading.group(2).strip()}")
                has_heading = True
            else:
                lines.append(f"主题：{heading.group(2).strip()}")
        else:
            lines.append(line)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines).strip())


def to_text(value):
    if value is None:
        return ""
    if isinstance(value, list):
        return "\n".join(f"- {str(item).strip()}" for item in value if str(item).strip())
    return str(value).strip()


def normalize_list_text(value, separator="；"):
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    return separator.join(str(item).strip() for item in value if str(item).strip())


def build_markdown_content(title, scenario, answer, steps, notes, questions):
    parts = [f"# {title.strip()}"]
    if scenario:
        parts.append(f"## 适用场景\n{scenario.strip()}")
    if answer:
        parts.append(f"## 标准回答\n{answer.strip()}")
    if steps:
        parts.append(f"## 操作步骤 / 规则说明\n{steps.strip()}")
    if notes:
        parts.append(f"## 注意事项\n{notes.strip()}")
    if questions:
        if questions.startswith("-"):
            question_lines = questions
        else:
            question_lines = "\n".join(
                f"- {item.strip()}" for item in re.split(r"[；;\n]+", questions) if item.strip()
            )
        parts.append(f"## 示例问法\n{question_lines}")
    return "\n\n".join(parts).strip()


def review_suggestion(confidence, notes):
    try:
        score = float(confidence)
    except (TypeError, ValueError):
        score = 0
    if score < 0.6:
        return "必须人工审核：AI置信度较低"
    if score < 0.8:
        return "建议人工复核：确认分类和口径"
    sensitive_words = ("退款", "赔偿", "封号", "审核", "投诉", "纠纷", "报价", "价格", "人工")
    if any(word in notes for word in sensitive_words):
        return "建议人工复核：包含敏感或高风险口径"
    return "可抽检"


def make_row(raw_item, source_file, source_ext, source_chunk):
    kb_code = str(raw_item.get("kb_code", "")).strip().zfill(2)
    if kb_code not in KB_DEFS:
        return None
    title = str(raw_item.get("title", "")).strip() or "未命名知识条目"
    scenario = to_text(raw_item.get("scenario", ""))
    answer = to_text(raw_item.get("answer", ""))
    steps = to_text(raw_item.get("steps", ""))
    notes = to_text(raw_item.get("notes", ""))
    questions_text = normalize_list_text(raw_item.get("questions", []))
    keywords_text = normalize_list_text(raw_item.get("keywords", []))

    content = str(raw_item.get("content", "")).strip()
    if not content:
        content = build_markdown_content(title, scenario, answer, steps, notes, questions_text)
    content = normalize_content(title, content)
    if len(content) < 20 or not answer:
        return None

    doc_id = f"客服KB_{kb_code}_{safe_id(title, 60)}_{stable_hash(source_file + title + content)}"
    confidence = str(raw_item.get("confidence", "")).strip()
    return {
        "kb_code": kb_code,
        "kb_name": KB_DEFS[kb_code]["name"],
        "id": doc_id,
        "title": title,
        "scenario": scenario,
        "answer": answer,
        "steps": steps,
        "notes": notes,
        "questions": questions_text,
        "keywords": keywords_text,
        "content": content,
        "source_file": source_file,
        "source_ext": source_ext,
        "source_chunk": str(source_chunk),
        "confidence": confidence,
        "review_suggestion": review_suggestion(confidence, notes),
        "status": "pending_review",
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }


def write_xlsx(path, rows, headers=OUTPUT_HEADERS):
    path.parent.mkdir(parents=True, exist_ok=True)

    def cell_ref(row_idx, col_idx):
        name = ""
        col = col_idx
        while col:
            col, rem = divmod(col - 1, 26)
            name = chr(65 + rem) + name
        return f"{name}{row_idx}"

    all_rows = [[HEADER_LABELS.get(header, header) for header in headers]]
    for row in rows:
        all_rows.append([str(row.get(header, "")) for header in headers])
    dimension_ref = f"A1:{cell_ref(len(all_rows), len(headers))}"

    sheet_rows = []
    for r_idx, row in enumerate(all_rows, 1):
        cells = []
        for c_idx, value in enumerate(row, 1):
            value = escape(value, {'"': "&quot;"})
            value = value.replace("\r\n", "\n").replace("\r", "\n")
            cells.append(
                f'<c r="{cell_ref(r_idx, c_idx)}" t="inlineStr"><is><t xml:space="preserve">{value}</t></is></c>'
            )
        sheet_rows.append(f'<row r="{r_idx}">{"".join(cells)}</row>')

    worksheet = f"""<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"
 xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
 <dimension ref="{dimension_ref}"/>
 <sheetData>{''.join(sheet_rows)}</sheetData>
</worksheet>"""
    workbook = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"
 xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
 <sheets><sheet name="items" sheetId="1" r:id="rId1"/></sheets>
</workbook>"""
    workbook_rels = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
 <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>
</Relationships>"""
    rels = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
 <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>
</Relationships>"""
    content_types = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
 <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
 <Default Extension="xml" ContentType="application/xml"/>
 <Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>
 <Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
</Types>"""

    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", rels)
        zf.writestr("xl/workbook.xml", workbook)
        zf.writestr("xl/_rels/workbook.xml.rels", workbook_rels)
        zf.writestr("xl/worksheets/sheet1.xml", worksheet)


def discover_files(source_dir):
    files = []
    for path in sorted(Path(source_dir).rglob("*")):
        if path.is_file() and path.suffix.lower() in SUPPORTED_EXTS:
            files.append(path)
    return files


def main():
    parser = argparse.ArgumentParser(description="Use AI to generate customer-service KB Excel files.")
    parser.add_argument("--source-dir", default=str(DEFAULT_SOURCE_DIR), help="Source document folder.")
    parser.add_argument("--output-dir", default=str(DEFAULT_OUTPUT_DIR), help="Output folder.")
    parser.add_argument("--ai-path", default=str(DEFAULT_AI_PATH), help="Path to ai.py.")
    parser.add_argument("--model", default="", help="Override TARGET_MODEL from ai.py.")
    parser.add_argument("--max-chars", type=int, default=7000, help="Max source chars per AI call.")
    parser.add_argument("--sleep", type=float, default=0.8, help="Seconds to sleep between AI calls.")
    parser.add_argument("--limit-files", type=int, default=0, help="Only process first N files, 0 means all.")
    parser.add_argument("--use-proxy", action="store_true", help="Use system proxy. Default bypasses proxy.")
    parser.add_argument("--dry-run", action="store_true", help="Extract files only; do not call AI.")
    args = parser.parse_args()

    source_dir = Path(args.source_dir).resolve()
    output_dir = Path(args.output_dir).resolve()
    ai_config = read_ai_config(args.ai_path)
    if args.model:
        ai_config["model"] = args.model
    if not args.use_proxy:
        configure_no_proxy(ai_config["api_url"])

    files = discover_files(source_dir)
    if args.limit_files:
        files = files[: args.limit_files]

    log(f"source_dir={source_dir}")
    log(f"output_dir={output_dir}")
    log(f"AI model={ai_config['model']}")
    log(f"files={len(files)}")

    rows = []
    errors = []

    for file_index, path in enumerate(files, 1):
        rel = path.relative_to(source_dir).as_posix()
        log(f"[{file_index}/{len(files)}] reading {rel}")
        try:
            text = extract_text(path)
        except Exception as exc:
            log(f"skip {rel}: {exc}")
            errors.append({"file": rel, "error": str(exc)})
            continue

        chunks = split_text(text, args.max_chars)
        if not chunks:
            errors.append({"file": rel, "error": "empty extracted text"})
            continue
        if args.dry_run:
            log(f"dry-run extracted {len(text)} chars, {len(chunks)} chunks")
            continue

        for chunk_index, chunk in enumerate(chunks, 1):
            log(f"AI processing {rel} chunk {chunk_index}/{len(chunks)}")
            try:
                reply = call_ai(
                    ai_config,
                    rel,
                    chunk_index,
                    len(chunks),
                    chunk,
                    bypass_proxy=not args.use_proxy,
                )
                items = parse_ai_json(reply)
            except Exception as exc:
                log(f"AI failed {rel} chunk {chunk_index}: {exc}")
                errors.append({"file": rel, "chunk": str(chunk_index), "error": str(exc)})
                continue

            for item in items:
                row = make_row(item, rel, path.suffix.lower(), chunk_index)
                if row:
                    rows.append(row)
            time.sleep(args.sleep)

    output_dir.mkdir(parents=True, exist_ok=True)
    master_path = output_dir / "客服知识库待写入.xlsx"
    write_xlsx(master_path, rows)
    log(f"written master: {master_path} ({len(rows)} rows)")

    for kb_code, kb_def in KB_DEFS.items():
        kb_rows = [row for row in rows if row["kb_code"] == kb_code]
        kb_path = output_dir / f"{kb_code}_{kb_def['name']}.xlsx"
        write_xlsx(kb_path, kb_rows)
        log(f"written {kb_path.name}: {len(kb_rows)} rows")

    if errors:
        error_path = output_dir / "处理失败记录.xlsx"
        error_headers = ["file", "chunk", "error"]
        write_xlsx(error_path, errors, error_headers)
        log(f"written error report: {error_path} ({len(errors)} rows)")

    if args.dry_run:
        log("dry-run complete; no AI calls were made.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
