# -*- coding: utf-8 -*-
"""
将 Markdown 客服知识库写入 RAG 网关。

当前策略：
1. 保留原 7 个知识库 token，用于 FULL 模式清理旧知识库数据。
2. 只启用前 3 个知识库 token，依次写入 dify_kb_3 下的 3 个新知识库目录。
3. FULL 模式会先删除旧 7 库记录和新 3 库记录，再上传新 3 库内容。
4. 默认绕过桌面/系统代理访问 api.zhuaninc.com，可用 --use-proxy 改为走系统代理。

更新逻辑：
1. 全量重建：
   python -u .\客服知识库写入.py --mode FULL
   会根据 synced_customer_service_kb_ids.json 记录删除旧 7 库和当前 3 库的历史文档，
   然后重新上传 dify_kb_3 下 3 个知识库的全部 Markdown。

2. 只重建某个知识库：
   python -u .\客服知识库写入.py --mode INCREMENTAL --only 01 --replace-kb
   只删除并重传指定知识库，不影响其他知识库。

3. 只替换指定文件：
   python -u .\客服知识库写入.py --mode INCREMENTAL --files 04_抢单模式与自由市场玩法.md --replace-files
   只删除并重传指定 Markdown 文件对应的旧片段，不影响同库其他文件。

4. 只新增或覆盖同 ID 内容：
   python -u .\客服知识库写入.py --mode INCREMENTAL --files xxx.md
   不主动删除旧片段，直接 upsert 新内容。通常建议小改用 --replace-files。

5. 先预览不调用接口：
   在任意命令后追加 --dry-run。
"""

import argparse
import json
import os
import re
import time
import urllib.error
import urllib.request
from pathlib import Path


SYNC_MODE = "FULL"

UPSERT_URL = "http://api.zhuaninc.com/api/rag/batchUpsertDoc"
DELETE_URL = "http://api.zhuaninc.com/api/rag/deleteDoc"
NO_PROXY_HOSTS = "api.zhuaninc.com"

BASE_DIR = Path(__file__).resolve().parent
KB_ROOT = BASE_DIR / "dify_kb_3"
LEGACY_KB_ROOT = BASE_DIR / "dify_kb_7"
ID_RECORD_FILE = "synced_customer_service_kb_ids.json"
RECORD_SCHEMA_VERSION = 2

# ============================================================
# 编辑器直接运行配置区
# ============================================================
# 如果你在 VSCode 里直接点右上角“运行 Python 文件”，脚本会使用这里的配置。
# 如果你在命令行里传了参数，命令行参数会覆盖这里的默认值。
#
# 常用配置 1：全量重建全部知识库
# SCRIPT_MODE = "FULL"
# SCRIPT_ONLY = []
# SCRIPT_FILES = []
# SCRIPT_REPLACE_FILES = False
# SCRIPT_REPLACE_KB = False
# SCRIPT_DRY_RUN = False
#
# 常用配置 2：只重建第 01 个知识库
# SCRIPT_MODE = "INCREMENTAL"
# SCRIPT_ONLY = ["01"]
# SCRIPT_FILES = []
# SCRIPT_REPLACE_FILES = False
# SCRIPT_REPLACE_KB = True
# SCRIPT_DRY_RUN = False
#
# 常用配置 3：只替换指定 Markdown 文件
# SCRIPT_MODE = "INCREMENTAL"
# SCRIPT_ONLY = []
# SCRIPT_FILES = ["04_抢单模式与自由市场玩法.md", "06_细分市场准入与退出规则.md"]
# SCRIPT_REPLACE_FILES = True
# SCRIPT_REPLACE_KB = False
# SCRIPT_DRY_RUN = False
#
# 默认先设为 dry-run，避免误删误传；确认输出没问题后再改成 False。
SCRIPT_MODE = "INCREMENTAL"
SCRIPT_ONLY = []
SCRIPT_FILES = ["04_抢单模式与自由市场玩法.md", "06_细分市场准入与退出规则.md"]
SCRIPT_REPLACE_FILES = False
SCRIPT_REPLACE_KB = False
SCRIPT_DRY_RUN = False
SCRIPT_USE_PROXY = False
SCRIPT_MAX_BATCH = 50

# 原 7 个知识库 token。FULL 模式会按编号删除这些知识库里的旧文档。
ALL_KB_TOKENS = {
    "01": "PaKCCchMNBPEQKNgimYljgLRwxSx",
    "02": "PeLIcyoDaidaoSnsNsqYfoollNUY",
    "03": "XumfzqVaCjYNgVirXXzcipRunXwC",
    "04": "gAeVeufqfkccgVGUBjFbBRrQRrzX",
    "05": "yzrQtiKMbGaCzSqGXMdNsveALDBl",
    "06": "yKoFsiBSeYFZvMCQhURReWwvzAoF",
    "07": "WTCrbGTUrNLYDXqdfDvDUfyrCuDy",
}

# 当前启用的 3 个知识库，依次写入原前 3 个知识库。
ACTIVE_KB_TOKENS = {
    "01_平台介绍会员与经营玩法": ALL_KB_TOKENS["01"],
    "02_功能操作与交易流程": ALL_KB_TOKENS["02"],
    "03_规则风控与售后边界": ALL_KB_TOKENS["03"],
}

MAX_BATCH = 50
WAIT_SECONDS = 15
MAX_RETRIES = 8
REQUEST_TIMEOUT = 120
MAX_CHARS_PER_ITEM = 2600

UPLOAD_README = False
UPLOAD_ROOT_GUIDE = False
UPLOAD_PLACEHOLDERS = False

NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
BYPASS_PROXY = True


def now_log():
    return time.strftime("%H:%M:%S")


def configure_no_proxy():
    values = [
        value.strip()
        for value in (os.environ.get("NO_PROXY") or os.environ.get("no_proxy") or "").split(",")
        if value.strip()
    ]
    for host in NO_PROXY_HOSTS.split(","):
        host = host.strip()
        if host and host not in values:
            values.append(host)
    os.environ["NO_PROXY"] = ",".join(values)
    os.environ["no_proxy"] = ",".join(values)


def post_json(url, payload, timeout=REQUEST_TIMEOUT):
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    opener = NO_PROXY_OPENER if BYPASS_PROXY else urllib.request
    response_ctx = opener.open(request, timeout=timeout)
    with response_ctx as response:
        text = response.read().decode("utf-8", errors="replace")
        return json.loads(text) if text else {}


def payload_size_kb(payload):
    return len(json.dumps(payload, ensure_ascii=False).encode("utf-8")) / 1024


def send_request_with_retry(url, payload, action_name="操作"):
    retry_count = 0
    while True:
        try:
            res_json = post_json(url, payload)
            res_code = res_json.get("respCode")
            if res_code in (0, -41005):
                if res_code == -41005:
                    print(f"   {action_name}: 网关超时(-41005)，但数据已接收，继续后续流程。")
                return True

            retry_count += 1
            if retry_count > MAX_RETRIES:
                print(f"   {action_name} 超过最大重试次数，停止本批次。返回：{res_json}")
                return False
            print(
                f"   {action_name} 返回 Code:{res_code}，payload={payload_size_kb(payload):.1f}KB，"
                f"已等待 {retry_count * WAIT_SECONDS}s，继续重试..."
            )
            time.sleep(WAIT_SECONDS)
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            retry_count += 1
            if retry_count > MAX_RETRIES:
                print(
                    f"   {action_name} HTTP异常 {exc.code}，超过最大重试次数。"
                    f"payload={payload_size_kb(payload):.1f}KB，响应：{body[:1000]}"
                )
                return False
            wait_seconds = min(60, 5 * retry_count)
            print(f"   {action_name} HTTP异常 {exc.code}: {body[:500]}，{wait_seconds}s 后重试...")
            time.sleep(wait_seconds)
        except Exception as exc:
            retry_count += 1
            if retry_count > MAX_RETRIES:
                print(
                    f"   {action_name} 网络异常超过最大重试次数。"
                    f"payload={payload_size_kb(payload):.1f}KB，错误：{exc}"
                )
                return False
            wait_seconds = min(60, 5 * retry_count)
            print(f"   {action_name} 网络异常：{exc}，{wait_seconds}s 后重试...")
            time.sleep(wait_seconds)


def load_id_record(path):
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}


def save_id_record(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def normalize_record(record):
    """兼容旧记录格式：旧格式是 {知识库名: [id...]}。"""
    if record.get("_schema") == RECORD_SCHEMA_VERSION:
        return record

    normalized = {"_schema": RECORD_SCHEMA_VERSION, "knowledge_bases": {}}
    for kb_name, value in (record or {}).items():
        if kb_name.startswith("_"):
            continue
        if isinstance(value, list):
            normalized["knowledge_bases"][kb_name] = {"ids": value, "files": {}}
        elif isinstance(value, dict):
            normalized["knowledge_bases"][kb_name] = {
                "ids": value.get("ids", []),
                "files": value.get("files", {}),
            }
    return normalized


def record_kb_ids(record, kb_name):
    record = normalize_record(record)
    entry = record.get("knowledge_bases", {}).get(kb_name, {})
    return list(entry.get("ids", []) or [])


def record_file_ids(record, kb_name, rel_file):
    record = normalize_record(record)
    entry = record.get("knowledge_bases", {}).get(kb_name, {})
    return list((entry.get("files", {}) or {}).get(rel_file, []) or [])


def update_record_entry(record, kb_name, pushed_ids, pushed_file_ids, replace_kb=False, remove_ids=None):
    record = normalize_record(record)
    knowledge_bases = record.setdefault("knowledge_bases", {})
    entry = knowledge_bases.setdefault(kb_name, {"ids": [], "files": {}})
    remove_ids = set(remove_ids or [])

    if replace_kb:
        entry["ids"] = list(pushed_ids)
        entry["files"] = dict(pushed_file_ids)
        return record

    file_map = dict(entry.get("files", {}) or {})
    for rel_file, ids in pushed_file_ids.items():
        file_map[rel_file] = list(ids)

    merged_ids = []
    seen = set()
    for ids in file_map.values():
        for doc_id in ids:
            if doc_id and doc_id not in remove_ids and doc_id not in seen:
                merged_ids.append(doc_id)
                seen.add(doc_id)
    for doc_id in entry.get("ids", []) or []:
        if doc_id and doc_id not in remove_ids and doc_id not in seen:
            merged_ids.append(doc_id)
            seen.add(doc_id)

    entry["ids"] = merged_ids
    entry["files"] = file_map
    return record


def safe_id(text):
    text = text.strip().replace("\\", "/")
    text = re.sub(r"\s+", "_", text)
    text = re.sub(r"[^0-9A-Za-z_\-\u4e00-\u9fff/\.]+", "_", text)
    text = text.replace("/", "__").replace(".", "_")
    return text[:180]


def kb_code_from_name(name):
    match = re.match(r"^(\d{2})_", name or "")
    return match.group(1) if match else ""


def should_upload_file(path):
    if path.suffix.lower() != ".md":
        return False
    if not UPLOAD_README and path.name.lower() == "readme.md":
        return False
    if not UPLOAD_ROOT_GUIDE and path.name.startswith("00_"):
        return False
    if not UPLOAD_PLACEHOLDERS and "待补充" in path.name:
        return False
    return True


def split_markdown(text):
    text = text.replace("\r\n", "\n").strip()
    if not text:
        return []

    parts = [part.strip() for part in re.split(r"\n-{3,}\n", text) if part.strip()]
    chunks = []
    for part in parts:
        if len(part) <= MAX_CHARS_PER_ITEM:
            chunks.append(part)
            continue

        current = []
        current_len = 0
        paragraphs = [p.strip() for p in re.split(r"\n\s*\n", part) if p.strip()]
        for paragraph in paragraphs:
            if current and current_len + len(paragraph) > MAX_CHARS_PER_ITEM:
                chunks.append("\n\n".join(current).strip())
                current = [paragraph]
                current_len = len(paragraph)
            else:
                current.append(paragraph)
                current_len += len(paragraph) + 2
        if current:
            chunks.append("\n\n".join(current).strip())
    return chunks


def normalize_chunk_for_upload(chunk):
    lines = []
    has_main_heading = False
    for raw_line in chunk.splitlines():
        line = raw_line.rstrip()
        stripped = line.strip()
        if not stripped:
            lines.append("")
            continue
        if stripped == "---":
            continue
        heading = re.match(r"^(#{1,6})\s*(.+)$", stripped)
        if heading:
            title = heading.group(2).strip()
            if not has_main_heading:
                lines.append(f"### {title}")
                has_main_heading = True
            else:
                lines.append(f"主题：{title}")
        else:
            lines.append(line)
    text = "\n".join(lines).strip()
    return re.sub(r"\n{3,}", "\n\n", text)


def extract_chunk_title(clean_chunk, file_path):
    for line in clean_chunk.splitlines():
        heading = re.match(r"^#{1,6}\s*(.+)$", line.strip())
        if heading:
            return heading.group(1).strip()
    return file_path.stem


def build_items_for_file(root, kb_name, file_path):
    kb_code = kb_code_from_name(kb_name)
    text = file_path.read_text(encoding="utf-8")
    chunks = split_markdown(text)
    items = []
    for index, chunk in enumerate(chunks, 1):
        clean_chunk = normalize_chunk_for_upload(chunk)
        chunk_title = extract_chunk_title(clean_chunk, file_path)
        doc_id = safe_id(f"客服KB_{kb_code}_{chunk_title}_{index:03d}")
        items.append({"id": doc_id, "content": clean_chunk})
    return items


def normalize_filter_value(root, value):
    path = Path(value)
    if path.is_absolute():
        try:
            return path.resolve().relative_to(root).as_posix()
        except ValueError:
            return path.resolve().as_posix()
    return value.replace("\\", "/").strip()


def file_matches_filters(root, kb_dir, file_path, file_filters):
    if not file_filters:
        return True
    root_rel = file_path.relative_to(root).as_posix()
    kb_rel = file_path.relative_to(kb_dir).as_posix()
    abs_path = file_path.resolve().as_posix()
    candidates = {root_rel, kb_rel, file_path.name, abs_path}
    for raw_filter in file_filters:
        value = normalize_filter_value(root, raw_filter)
        if value in candidates:
            return True
        if value and (value in root_rel or value in kb_rel or value in file_path.name):
            return True
    return False


def discover_items(root, active_names, file_filters=None):
    result = {}
    file_id_map = {}
    for kb_name in active_names:
        kb_dir = root / kb_name
        if not kb_dir.exists():
            print(f"[{now_log()}] 警告：目录不存在，跳过：{kb_dir}")
            result[kb_name] = []
            file_id_map[kb_name] = {}
            continue

        items = []
        kb_file_ids = {}
        for file_path in sorted(kb_dir.rglob("*.md")):
            if should_upload_file(file_path) and file_matches_filters(root, kb_dir, file_path, file_filters):
                file_items = build_items_for_file(root, kb_name, file_path)
                rel_file = file_path.relative_to(root).as_posix()
                kb_file_ids[rel_file] = [item["id"] for item in file_items]
                items.extend(file_items)
        result[kb_name] = items
        file_id_map[kb_name] = kb_file_ids
    return result, file_id_map


def collect_delete_ids(record_paths):
    delete_map = {code: [] for code in ALL_KB_TOKENS}
    seen = {code: set() for code in ALL_KB_TOKENS}
    for path in record_paths:
        record = normalize_record(load_id_record(path))
        if not record:
            continue
        print(f"[{now_log()}] 读取历史 ID 记录：{path}")
        for kb_name in record.get("knowledge_bases", {}):
            code = kb_code_from_name(kb_name)
            if code not in delete_map:
                continue
            ids = record_kb_ids(record, kb_name)
            for doc_id in ids or []:
                if doc_id and doc_id not in seen[code]:
                    delete_map[code].append(doc_id)
                    seen[code].add(doc_id)
    return delete_map


def process_delete_ids(kb_name, token, ids, max_batch, reason="删除"):
    ids = [doc_id for doc_id in ids if doc_id]
    if not ids:
        print(f"[{now_log()}] {kb_name}: 无需{reason}的历史 ID。")
        return
    print(f"[{now_log()}] {kb_name}: 开始{reason}，共 {len(ids)} 条。")
    for i in range(0, len(ids), max_batch):
        batch = ids[i : i + max_batch]
        payload = {
            "logStr": f"DEL_CUSTOMER_KB_{safe_id(kb_name)}_{int(time.time())}_{i}",
            "token": token,
            "request": {"idList": batch},
        }
        batch_no = i // max_batch + 1
        if send_request_with_retry(DELETE_URL, payload, action_name=f"{kb_name} {reason}第 {batch_no} 批"):
            print(f"   {kb_name}: {reason}批次 {batch_no} 完成")
            time.sleep(WAIT_SECONDS)


def process_delete_all(record_paths, max_batch):
    delete_map = collect_delete_ids(record_paths)
    for code in sorted(ALL_KB_TOKENS):
        token = ALL_KB_TOKENS[code]
        ids = delete_map.get(code, [])
        if not ids:
            print(f"[{now_log()}] 旧知识库 {code}: 无历史 ID，跳过删除。")
            continue
        print(f"[{now_log()}] 旧知识库 {code}: 开始删除旧数据，共 {len(ids)} 条。")
        for i in range(0, len(ids), max_batch):
            batch = ids[i : i + max_batch]
            payload = {
                "logStr": f"DEL_CUSTOMER_KB_{code}_{int(time.time())}_{i}",
                "token": token,
                "request": {"idList": batch},
            }
            batch_no = i // max_batch + 1
            if send_request_with_retry(DELETE_URL, payload, action_name=f"旧知识库 {code} 删除第 {batch_no} 批"):
                print(f"   旧知识库 {code}: 删除批次 {batch_no} 完成")
                time.sleep(WAIT_SECONDS)


def process_upsert(kb_name, token, items, max_batch):
    if not items:
        print(f"[{now_log()}] {kb_name}: 没有可推送内容。")
        return []

    print(f"[{now_log()}] {kb_name}: 开始推送，共 {len(items)} 条，每批 {max_batch} 条。")
    pushed_ids = []
    for i in range(0, len(items), max_batch):
        batch = items[i : i + max_batch]
        payload = {
            "logStr": f"UP_CUSTOMER_KB_{safe_id(kb_name)}_{int(time.time())}_{i}",
            "token": token,
            "request": {"items": batch},
        }
        batch_no = i // max_batch + 1
        print(f"   {kb_name}: 准备推送第 {batch_no} 批，{len(batch)} 条，payload={payload_size_kb(payload):.1f}KB")
        if send_request_with_retry(UPSERT_URL, payload, action_name=f"{kb_name} 推送第 {batch_no} 批"):
            pushed_ids.extend(item["id"] for item in batch)
            print(f"   {kb_name}: 推送批次 {batch_no} 成功 ({min(i + max_batch, len(items))}/{len(items)})")
            if i + max_batch < len(items):
                time.sleep(WAIT_SECONDS)
        else:
            print(f"   {kb_name}: 推送批次 {batch_no} 失败，已停止该知识库后续批次。")
            break
    return pushed_ids


def validate_tokens(selected_names):
    missing = [name for name in selected_names if not (ACTIVE_KB_TOKENS.get(name) or "").strip()]
    if missing:
        print("以下知识库 token 为空，请先配置：")
        for name in missing:
            print(f" - {name}")
        return False
    return True


def resolve_selected_names(only_values):
    if not only_values:
        return list(ACTIVE_KB_TOKENS.keys())

    selected = []
    by_code = {kb_code_from_name(name): name for name in ACTIVE_KB_TOKENS}
    for value in only_values:
        if value in ACTIVE_KB_TOKENS:
            selected.append(value)
            continue
        if value in by_code:
            selected.append(by_code[value])
            continue
        matches = [name for name in ACTIVE_KB_TOKENS if value in name]
        selected.extend(matches)
    return list(dict.fromkeys(selected))


def main():
    global BYPASS_PROXY

    examples = """
常用示例：
  全量重建全部知识库：
    python -u .\\客服知识库写入.py --mode FULL

  只重建第 01 个知识库：
    python -u .\\客服知识库写入.py --mode INCREMENTAL --only 01 --replace-kb

  只替换两个指定文件：
    python -u .\\客服知识库写入.py --mode INCREMENTAL --files 04_抢单模式与自由市场玩法.md 06_细分市场准入与退出规则.md --replace-files

  先看会处理哪些文件，不调用接口：
    python -u .\\客服知识库写入.py --mode INCREMENTAL --files 04_抢单模式与自由市场玩法.md --replace-files --dry-run
"""
    parser = argparse.ArgumentParser(
        description="将 3 个 Markdown 客服知识库写入 RAG 网关。",
        epilog=examples,
        formatter_class=argparse.RawTextHelpFormatter,
    )
    parser.add_argument("--mode", choices=["FULL", "INCREMENTAL"], default=SCRIPT_MODE)
    parser.add_argument("--root", default=str(KB_ROOT), help="当前 3 库 Markdown 根目录。")
    parser.add_argument("--legacy-root", default=str(LEGACY_KB_ROOT), help="旧 7 库记录所在目录，用于 FULL 删除。")
    parser.add_argument("--only", nargs="*", default=SCRIPT_ONLY, help="只上传指定知识库，可传目录名或编号，如 01。")
    parser.add_argument("--files", nargs="*", default=SCRIPT_FILES, help="只上传指定 Markdown 文件，可传文件名、相对路径或绝对路径。")
    parser.add_argument("--replace-files", action="store_true", default=SCRIPT_REPLACE_FILES, help="增量更新指定文件前，先删除这些文件在记录中的旧片段。")
    parser.add_argument("--replace-kb", action="store_true", default=SCRIPT_REPLACE_KB, help="只重建 --only 选中的知识库，不影响其他知识库。")
    parser.add_argument("--max-batch", type=int, default=SCRIPT_MAX_BATCH, help="每批推送/删除条数。")
    parser.add_argument("--use-proxy", action="store_true", default=SCRIPT_USE_PROXY, help="使用系统代理。默认绕过系统代理访问 RAG 网关。")
    parser.add_argument("--dry-run", action="store_true", default=SCRIPT_DRY_RUN, help="只打印将要处理的内容，不调用接口。")
    parser.add_argument("--no-dry-run", action="store_false", dest="dry_run", help="关闭脚本顶部 SCRIPT_DRY_RUN，正式调用接口。")
    args = parser.parse_args()

    start_time = time.time()
    BYPASS_PROXY = not args.use_proxy
    if BYPASS_PROXY:
        configure_no_proxy()

    root = Path(args.root).resolve()
    legacy_root = Path(args.legacy_root).resolve()
    current_record_path = root / ID_RECORD_FILE
    legacy_record_path = legacy_root / ID_RECORD_FILE
    record_paths = [legacy_record_path, current_record_path]

    selected_names = resolve_selected_names(args.only)
    items_by_kb, file_ids_by_kb = discover_items(root, selected_names, args.files)

    print(f"============== 当前运行模式: {args.mode} ==============")
    print(f"当前 3 库根目录: {root}")
    print(f"旧 7 库记录目录: {legacy_root}")
    if args.files:
        print("指定文件过滤：")
        for file_value in args.files:
            print(f" - {file_value}")
    if args.replace_files:
        print("文件替换模式：会先删除指定文件旧片段，再上传新片段。")
    if args.replace_kb:
        print("知识库替换模式：会先删除选中知识库旧片段，再上传新片段。")
    print("当前上传目标：")
    for name in selected_names:
        print(f" - {name}: {len(items_by_kb.get(name, []))} 条 -> 写入原知识库 {kb_code_from_name(name)}")

    if args.dry_run:
        print("dry-run 模式：不调用接口。")
        print("FULL 模式会读取并删除这些记录文件中的历史 ID：")
        for path in record_paths:
            print(f" - {path}")
        print("本次匹配到的文件：")
        for kb_name, file_ids in file_ids_by_kb.items():
            for rel_file, ids in file_ids.items():
                print(f" - {kb_name}: {rel_file} ({len(ids)} 条)")
        return 0

    if not validate_tokens(selected_names):
        return 2

    latest_record = normalize_record(load_id_record(current_record_path))
    deleted_ids_by_kb = {kb_name: [] for kb_name in selected_names}

    if args.mode == "FULL":
        process_delete_all(record_paths, args.max_batch)
        latest_record = {"_schema": RECORD_SCHEMA_VERSION, "knowledge_bases": {}}
    else:
        print(f"[{now_log()}] 增量模式：跳过删除旧数据。")

    if args.replace_kb:
        for kb_name in selected_names:
            token = ACTIVE_KB_TOKENS[kb_name].strip()
            ids_to_delete = record_kb_ids(latest_record, kb_name)
            process_delete_ids(kb_name, token, ids_to_delete, args.max_batch, reason="重建知识库删除")
            deleted_ids_by_kb[kb_name].extend(ids_to_delete)

    if args.replace_files:
        for kb_name in selected_names:
            token = ACTIVE_KB_TOKENS[kb_name].strip()
            ids_to_delete = []
            for rel_file, new_ids in file_ids_by_kb.get(kb_name, {}).items():
                old_ids = record_file_ids(latest_record, kb_name, rel_file)
                ids_to_delete.extend(old_ids or new_ids)
            ids_to_delete = list(dict.fromkeys(ids_to_delete))
            process_delete_ids(kb_name, token, ids_to_delete, args.max_batch, reason="替换文件删除")
            deleted_ids_by_kb[kb_name].extend(ids_to_delete)

    for kb_name in selected_names:
        token = ACTIVE_KB_TOKENS[kb_name].strip()
        pushed_ids = process_upsert(kb_name, token, items_by_kb.get(kb_name, []), args.max_batch)
        latest_record = update_record_entry(
            latest_record,
            kb_name,
            pushed_ids,
            file_ids_by_kb.get(kb_name, {}),
            replace_kb=(args.mode == "FULL" or args.replace_kb),
            remove_ids=deleted_ids_by_kb.get(kb_name, []),
        )
        save_id_record(current_record_path, latest_record)

    duration = int(time.time() - start_time)
    print(f"\n同步流程结束。总耗时: {duration // 60}分{duration % 60}秒")
    print(f"ID 记录文件: {current_record_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
