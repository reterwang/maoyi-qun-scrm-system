"""Deterministically remove supported reply presentation without rewriting content."""
import re
import string


_KB_TAG = re.compile(r"""<kb(?=[\s/>])(?:[^<>"']|"[^"\r\n]*"|'[^'\r\n]*')*>""", re.IGNORECASE)
_ESCAPE = re.compile(r"\\([" + re.escape(string.punctuation) + r"])")
_PREFIX = re.compile(r"^ {0,3}(?:>[ \t]?|[-+*][ \t]+)")
_HEADING = re.compile(r"^ {0,3}#{1,6}[ \t]+(.*)$")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})([^`~]*)$")
_SEPARATOR = re.compile(r":?-{3,}:?")
_INLINE = re.compile(
    r"(?<![\\`])(?P<ticks>`{1,3})(?P<code>[^`\n]+)(?P=ticks)(?!`)"
    r"|(?<!\\)(?P<link>!?\[(?P<label>(?:\\[^\n]|[^\\\[\]\n]){0,1024})\]\()"
    r"|(?P<url>https?://[^\s<>]+)"
    r"|(?<![\\*])(?P<stars>\*{2,3})(?=\S)(?P<strong>[^*\n]{1,4096})(?<![\\\s])(?P=stars)(?!\*)"
    r"|(?<![\w\\_])(?P<underscores>_{1,3})(?=\S)(?P<under>[^_\n]{1,4096})(?<![\\\s])(?P=underscores)(?![\w_])"
    r"|(?<![\w\\*])\*(?=\S)(?P<emphasis>[^*\n]{1,4096})(?<![\\\s])\*(?![\w*])"
)


def _link_destination(text: str, start: int) -> tuple[int, str] | None:
    depth, index = 1, start
    # Bound unsupported destinations rather than repeatedly scanning an entire answer.
    while index < min(len(text), start + 8192):
        char = text[index]
        if char == "\\" and index + 1 < len(text):
            index += 2
            continue
        if char in "\r\n":
            return None
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if not depth:
                url = text[start:index].strip()
                if url.startswith("<") and url.endswith(">"):
                    url = url[1:-1]
                if not url or any(char.isspace() or char in "<>" for char in url):
                    return None
                return index + 1, _ESCAPE.sub(r"\1", url)
        index += 1
    return None


def _inline(text: str, depth: int = 0) -> str:
    if depth >= 4:
        return text
    parts, position = [], 0
    while match := _INLINE.search(text, position):
        parts.append(text[position:match.start()])
        end = match.end()
        if match.group("link") is not None:
            destination = _link_destination(text, end)
            if destination is None:
                value = match.group()
            else:
                end, url = destination
                label = _ESCAPE.sub(r"\1", _inline(match.group("label"), depth + 1))
                value = f"{label or ('图片' if match.group('link').startswith('!') else url)}：{url}"
        elif match.group("code") is not None:
            value = match.group("code")
        elif match.group("url") is not None:
            value = match.group("url")
        else:
            value = _inline(next(match.group(name) for name in ("strong", "under", "emphasis")
                                 if match.group(name) is not None), depth + 1)
        parts.append(value)
        position = end
    parts.append(text[position:])
    return "".join(parts)


def _cells(line: str) -> list[str] | None:
    cells, start, index = [], 0, 0
    line = line.strip()
    while index < len(line):
        if line[index] == "\\":
            index += 2
            continue
        if line[index] == "|":
            cells.append(line[start:index].strip())
            start = index + 1
        index += 1
    if not cells:
        return None
    cells.append(line[start:].strip())
    if line.startswith("|"):
        cells.pop(0)
    if start == len(line):
        cells.pop()
    return cells


def _table(lines: list[str]) -> list[str] | None:
    rows = [_cells(line) for line in lines]
    if len(rows) < 3 or any(row is None for row in rows):
        return None
    header, separator, *records = rows
    if len(header) < 2 or any(len(row) != len(header) for row in rows):
        return None
    if not all(_SEPARATOR.fullmatch(cell) for cell in separator):
        return None
    labels = [_inline(cell) for cell in header]
    if not all(labels) or len(set(labels)) != len(labels):
        return None
    if any(all(_SEPARATOR.fullmatch(cell) for cell in row) for row in records):
        return None
    return ["；".join(f"{label}：{_inline(cell)}" for label, cell in zip(labels, row)) for row in records]


def _line(text: str) -> str:
    while prefix := _PREFIX.match(text):
        text = text[prefix.end():]
    if heading := _HEADING.fullmatch(text):
        text = re.sub(r"[ \t]+#+[ \t]*$", "", heading.group(1))
    return _inline(text)


def plain_reply(text: str) -> str:
    """Render explicit Markdown constructs as plain text; retain ambiguous pipe blocks."""
    lines = _KB_TAG.sub("", text).split("\n")
    output, index = [], 0
    while index < len(lines):
        line = lines[index]
        if fence := _FENCE.fullmatch(line):
            marker = fence.group(1)
            closing = re.compile(r"^ {0,3}" + re.escape(marker[0]) + "{" + str(len(marker)) + r",}[ \t]*$")
            end = next((end for end in range(index + 1, len(lines)) if closing.fullmatch(lines[end])), None)
            if end is not None:
                output.extend(lines[index + 1:end])
                index = end + 1
                continue
        if "|" in line:
            end = index + 1
            while end < len(lines) and "|" in lines[end]:
                end += 1
            block = lines[index:end]
            output.extend(_table(block) or block)
            index = end
            continue
        output.append(_line(line))
        index += 1
    return "\n".join(output)
