"""Render every tables/<name>.md (a Markdown table) to stories/images/<name>.png.

Medium has no table support, so the stories show tables as images. All images
are 1400 px wide (700 CSS px at 2x) so they display at the same text size.

Requirements: pip install playwright, plus a local Google Chrome.
Usage: python tools/render_tables.py [name ...]
"""
import html
import re
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
TABLES, IMAGES = ROOT / "tables", ROOT / "stories" / "images"
WIDTH = 700  # CSS px; rendered at device scale factor 2

CSS = """
* { box-sizing: border-box; }
body { margin: 0; background: #fff; }
#wrap { width: %dpx; padding: 4px; background: #fff; }
table { width: 100%%; border-collapse: collapse; font: 15px/1.42 -apple-system, "Helvetica Neue", Arial, sans-serif;
        color: #242424; }
th { background: #242424; color: #fff; font-weight: 600; font-size: 14px; text-align: left; padding: 9px 11px;
     vertical-align: bottom; }
td { padding: 8px 11px; border-bottom: 1px solid #e3e3e3; vertical-align: top; overflow-wrap: break-word; }
tr:nth-child(even) td { background: #f6f6f6; }
td.num { text-align: right; white-space: nowrap; }
th.num { text-align: right; }
td.rowhead { font-weight: 600; }
code { font: 13px/1.3 "SF Mono", Menlo, Consolas, monospace; background: #ebebeb; border-radius: 3px;
       padding: 1px 4px; overflow-wrap: break-word; }
th code { background: #3d3d3d; color: #fff; }
""" % WIDTH


def breakable(code: str) -> str:
    """HTML-escape inline code. Identifiers longer than 16 characters may wrap after _ or a dot
    (not inside ...) and between camelCase words; shorter words never split."""
    words = []
    for w in re.split(r"(\s+)", code):
        e = html.escape(w)
        if len(w) > 16:
            e = re.sub(r"(_|\.(?=[A-Za-z]))", r"\1<wbr>", e)
            e = re.sub(r"([a-z])([A-Z])", r"\1<wbr>\2", e)
        words.append(e)
    return "".join(words)


def inline(md: str) -> str:
    parts = re.split(r"(`[^`]+`)", md.strip())
    out = []
    for p in parts:
        if p.startswith("`") and p.endswith("`") and len(p) > 1:
            out.append(f"<code>{breakable(p[1:-1])}</code>")
        else:
            s = html.escape(p)
            s = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", s)
            s = re.sub(r"(?<![\w*])\*(?!\s)(.+?)\*(?!\w)", r"<em>\1</em>", s)
            out.append(s)
    return "".join(out)


def cells(row: str) -> list[str]:
    return [c.strip() for c in row.strip().strip("|").split("|")]


NUMERIC = re.compile(r"^(about\s+)?[-\d]")


def to_html(md: str) -> str:
    rows = [r for r in md.strip().splitlines() if r.strip()]
    head, body = cells(rows[0]), [cells(r) for r in rows[2:]]
    ncol = len(head)
    num = [c > 0 and all(NUMERIC.match(r[c]) for r in body) for c in range(ncol)]
    rowhead = head[0] == ""  # comparison tables: first column holds row labels
    th = "".join(f'<th class="{"num" if num[c] else ""}">{inline(h)}</th>' for c, h in enumerate(head))
    trs = []
    for r in body:
        tds = []
        for c, v in enumerate(r):
            cls = "num" if num[c] else ("rowhead" if rowhead and c == 0 else "")
            tds.append(f'<td class="{cls}">{inline(v)}</td>')
        trs.append("<tr>" + "".join(tds) + "</tr>")
    return (f"<!doctype html><html><head><meta charset='utf-8'><style>{CSS}</style></head><body>"
            f"<div id='wrap'><table><thead><tr>{th}</tr></thead><tbody>{''.join(trs)}</tbody></table></div>"
            "</body></html>")


def main(names: list[str]):
    IMAGES.mkdir(parents=True, exist_ok=True)
    files = [TABLES / f"{n}.md" for n in names] if names else sorted(TABLES.glob("*.md"))
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome")
        page = browser.new_page(viewport={"width": WIDTH + 100, "height": 800}, device_scale_factor=2)
        for f in files:
            page.set_content(to_html(f.read_text(encoding="utf-8")))
            out = IMAGES / f"{f.stem}.png"
            overflow = page.evaluate(
                "() => document.querySelector('table').offsetWidth - document.querySelector('#wrap').clientWidth + 8")
            if overflow > 0:
                raise SystemExit(f"{f.name}: table is {overflow}px wider than the {WIDTH}px canvas; shorten a cell")
            page.locator("#wrap").screenshot(path=str(out))
            print(f"{out.relative_to(ROOT)}")
        browser.close()


if __name__ == "__main__":
    main(sys.argv[1:])
