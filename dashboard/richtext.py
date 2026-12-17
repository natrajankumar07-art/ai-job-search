"""Turn a request result's simple Markdown into safe HTML: headings, bullets, tables, bold, code.

Results are model-written from third-party postings, so the text is escaped
before any tag is added and the only tags ever produced are the fixed ones below,
without attributes taken from the text. Links, images and raw HTML stay visible
as text. Anything not recognised is shown as written, never dropped."""

from __future__ import annotations

import re
from html import escape

HEADING = re.compile(r"(#{1,6})\s+(\S.*)")
BULLET = re.compile(r"\s*[-*]\s+(\S.*)")
DIVIDER_CELL = re.compile(r":?-+:?")
CODE = re.compile(r"`([^`]+)`")
BOLD = re.compile(r"\*\*(?=\S)([^*]+)\*\*")


def inline(text: str) -> str:
    parts = CODE.split(escape(text.strip(), quote=True))  # odd parts were inside backticks
    return "".join(f"<code>{p}</code>" if i % 2 else BOLD.sub(r"<strong>\1</strong>", p)
                   for i, p in enumerate(parts))


def cells(line: str) -> list[str]:
    line = line.strip()
    line = line[1:] if line.startswith("|") else line
    line = line[:-1] if line.endswith("|") and not line.endswith("\\|") else line
    return [c.strip().replace("\\|", "|") for c in re.split(r"(?<!\\)\|", line)]


def _starts_table(lines: list[str], i: int) -> bool:
    if i + 1 >= len(lines) or "|" not in lines[i] or "|" not in lines[i + 1]:
        return False
    divider = cells(lines[i + 1])
    return len(divider) == len(cells(lines[i])) and all(DIVIDER_CELL.fullmatch(c) for c in divider)


def _row(line: str, tag: str, width: int) -> str:
    found = cells(line)
    found += [""] * (width - len(found))
    return "<tr>" + "".join(f"<{tag}>{inline(c)}</{tag}>" for c in found) + "</tr>"


def render(text: str) -> str:
    lines, out, para, i = str(text or "").splitlines(), [], [], 0

    def flush():
        if para:
            out.append("<p>" + "<br>".join(inline(p) for p in para) + "</p>")
            para.clear()

    while i < len(lines):
        line = lines[i]
        heading, bullet = HEADING.fullmatch(line.strip()), BULLET.fullmatch(line)
        if not line.strip():
            flush()
        elif heading:
            flush()
            tag = "h3" if len(heading[1]) <= 2 else "h4"
            out.append(f"<{tag}>{inline(heading[2])}</{tag}>")
        elif _starts_table(lines, i):
            flush()
            width = len(cells(line))
            out.append("<div class=scroll><table><thead>" + _row(line, "th", width) + "</thead><tbody>")
            i += 2
            while i < len(lines) and "|" in lines[i] and lines[i].strip():
                out.append(_row(lines[i], "td", width))
                i += 1
            out.append("</tbody></table></div>")
            continue
        elif bullet:
            flush()
            out.append("<ul>")
            while i < len(lines) and (item := BULLET.fullmatch(lines[i])):
                out.append(f"<li>{inline(item[1])}</li>")
                i += 1
            out.append("</ul>")
            continue
        else:
            para.append(line)
        i += 1
    flush()
    return "".join(out)
