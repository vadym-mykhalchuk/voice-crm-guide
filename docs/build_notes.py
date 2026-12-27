"""Builds technical-notes.pdf from technical-notes.html.

Refuses while the notes or the README still have an unfilled TODO slot; --draft builds technical-notes-draft.pdf anyway.
"""

import re
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

DOCS = Path(__file__).resolve().parent
SOURCE = DOCS / "technical-notes.html"
MAX_PAGES = 2


def open_slots() -> list[str]:
    return [
        f"{path.name}:{number}: {slot}"
        for path in (SOURCE, DOCS.parent / "README.md")
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        for slot in re.findall(r"TODO[\w-]*", line)
    ]


def main() -> None:
    draft = "--draft" in sys.argv[1:]
    slots = open_slots()
    print("\n".join(slots))
    if slots and not draft:
        sys.exit("Not built: fill in the slots above, or use --draft.")
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page()
        page.goto(SOURCE.as_uri())
        if draft:
            page.add_style_tag(content=".todo { background: #ffe9a8 }")
        pdf = page.pdf(prefer_css_page_size=True, print_background=True, tagged=True)
        browser.close()
    pages = len(re.findall(rb"/Type\s*/Page\b", pdf))
    if pages > MAX_PAGES and not draft:
        sys.exit(f"Not built: {pages} pages, the limit is {MAX_PAGES}.")
    target = DOCS / ("technical-notes-draft.pdf" if draft else "technical-notes.pdf")
    target.write_bytes(pdf)
    print(f"{target.name}: {pages} pages")


if __name__ == "__main__":
    main()
