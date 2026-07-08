"""Sort X JSONL posts by engagement after filtering risky sensitive rows.

The input rows are expected to look like the outputs from x_cookie_scrape.py:
each line is a JSON object with public_metrics.like_count and
public_metrics.impression_count.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys
import unicodedata
from typing import Any, Iterable


DEFAULT_INPUT = Path("data/x_video_hot_vi.jsonl")
DEFAULT_OUTPUT = Path("data/x_video_hot_vi_safe_sorted.jsonl")

SENSITIVE_TERMS = {
    "18+",
    "adult",
    "nude",
    "nsfw",
    "onlyfans",
    "porn",
    "sex",
    "xxx",
    "dit",
    "dam",
    "khoe hang",
    "clip nong",
    "video nong",
    "show zu",
    "show vu",
    "show hang",
    "hot le",
    "xoa hot",
    "gui video show",
    "be gui video",
}
MINOR_YEAR_RE = re.compile(r"\b20(0[8-9]|1[0-4])\b")


def normalize_text(value: str) -> str:
    decomposed = unicodedata.normalize("NFKD", value.lower())
    without_marks = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return without_marks.replace("đ", "d")


def metric(row: dict[str, Any], key: str) -> int:
    metrics = row.get("public_metrics") or {}
    try:
        return int(metrics.get(key) or 0)
    except (TypeError, ValueError):
        return 0


def text_blob(row: dict[str, Any]) -> str:
    author = row.get("author") or {}
    parts = [
        str(row.get("text") or ""),
        str(author.get("name") or ""),
        str(author.get("username") or ""),
        str(author.get("description") or ""),
    ]
    return normalize_text(" ".join(parts))


def is_risky_sensitive(row: dict[str, Any]) -> bool:
    if row.get("possibly_sensitive") is True:
        return True

    blob = text_blob(row)
    if any(term in blob for term in SENSITIVE_TERMS):
        return True
    return bool(MINOR_YEAR_RE.search(blob))


def load_jsonl(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as file_handle:
        for line_number, line in enumerate(file_handle, start=1):
            value = line.strip()
            if not value:
                continue
            row = json.loads(value)
            if not isinstance(row, dict):
                raise ValueError(f"Line {line_number} is not a JSON object.")
            rows.append(row)
    return rows


def write_jsonl(rows: Iterable[dict[str, Any]], path: Path) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    with path.open("w", encoding="utf-8") as file_handle:
        for row in rows:
            file_handle.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
            count += 1
    return count


def sort_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(
        rows,
        key=lambda row: (
            metric(row, "like_count"),
            metric(row, "impression_count"),
            row.get("created_at") or "",
        ),
        reverse=True,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Filter risky sensitive X posts, then sort by likes and views."
    )
    parser.add_argument("--input", type=Path, default=DEFAULT_INPUT)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    return parser


def main() -> int:
    args = build_parser().parse_args()

    try:
        rows = load_jsonl(args.input)
        safe_rows = [row for row in rows if not is_risky_sensitive(row)]
        count = write_jsonl(sort_rows(safe_rows), args.output)
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    skipped = len(rows) - count
    print(
        f"Wrote {count} sorted row(s) to {args.output}. "
        f"Skipped {skipped} potentially sensitive row(s).",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
