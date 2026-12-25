"""Report how a documentation page reads: words of prose, sentence length, long sentences.

A report, not a gate (docs/contributing/documentation.md, "Writing"). Prose is the text
outside code blocks, tables, headings, quotes and includes.

    python scripts/doc_prose_report.py                  # every page under docs/
    python scripts/doc_prose_report.py docs/library     # a folder
    python scripts/doc_prose_report.py --long FILE      # also print the long sentences
"""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass
from pathlib import Path

LONG = 35  # words: a sentence above this should be split
SKIP = ("|", "#", ">", "<", "--8<--", "!!!", "```")
ITEM = re.compile(r"^(?:[-*]|\d+\.)\s+")


@dataclass(frozen=True)
class Page:
    path: Path
    words: int
    sentences: list[str]

    @property
    def average(self) -> float:
        return sum(len(s.split()) for s in self.sentences) / max(1, len(self.sentences))

    @property
    def long(self) -> list[str]:
        return [s for s in self.sentences if len(s.split()) > LONG]


def prose(text: str) -> list[str]:
    """The page's running text in blocks (a paragraph or a list item), without code,
    tables or headings."""
    text = re.sub(r"```.*?```", "", text, flags=re.DOTALL)
    blocks: list[list[str]] = [[]]
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith(SKIP):
            blocks.append([])
            continue
        if ITEM.match(line):
            blocks.append([])
            line = ITEM.sub("", line)
        blocks[-1].append(line)
    return [" ".join(block) for block in blocks if block]


def read(path: Path) -> Page:
    blocks = prose(path.read_text(encoding="utf-8"))
    parts = [s for block in blocks for s in re.split(r"(?<=[.!?])\s+", block)]
    sentences = [s for s in parts if len(s.split()) > 3]
    return Page(path, sum(len(re.findall(r"\w+", b)) for b in blocks), sentences)


def pages(targets: list[str]) -> list[Path]:
    found: list[Path] = []
    for target in targets or ["docs"]:
        path = Path(target)
        found.extend(sorted(path.rglob("*.md")) if path.is_dir() else [path])
    return [p for p in found if p.name != "changelog.md"]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("targets", nargs="*", help="pages or folders (default: docs/)")
    parser.add_argument("--long", action="store_true", help="print the long sentences too")
    args = parser.parse_args(argv)
    report = sorted((read(p) for p in pages(args.targets)), key=lambda p: -p.words)
    print(f"{'words':>6} {'avg':>5} {'>35':>4}  page")
    for page in report:
        print(f"{page.words:>6} {page.average:>5.1f} {len(page.long):>4}  {page.path}")
        if args.long:
            for sentence in page.long:
                print(f"        - ({len(sentence.split())}) {sentence}")
    total = sum(p.words for p in report)
    print(f"{total:>6} words in {len(report)} pages, {sum(len(p.long) for p in report)} long")
    return 0


if __name__ == "__main__":
    sys.exit(main())
