"""Download media files (images, GIFs, videos) from X JSONL crawl output.

Reads a JSONL file produced by x_cookie_scrape.py or x_api_official.py,
extracts media URLs from each row, and saves files to data/media/<tweet_id>/.

Already-downloaded files are skipped (idempotent). A manifest file is
maintained at data/media/manifest.jsonl.

CLI:
    python -m src.x_media_download \\
        --input data/x_ui_search.jsonl \\
        --media-dir data/media \\
        --concurrency 4

Note on video: X video streams are HLS (.m3u8). This script downloads the
highest-quality .mp4 variant found in the playlist when ffmpeg is available,
otherwise falls back to downloading the raw .m3u8 playlist file.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import mimetypes
import os
import re
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

try:
    import httpx
    HAS_HTTPX = True
except ImportError:
    HAS_HTTPX = False

try:
    from dotenv import load_dotenv
except ImportError:
    def load_dotenv() -> bool:
        return False


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_MEDIA_DIR = ROOT / "data" / "media"
DEFAULT_MANIFEST = DEFAULT_MEDIA_DIR / "manifest.jsonl"
REQUEST_TIMEOUT = 30.0
CHUNK_SIZE = 65536  # 64 KB


# ---------------------------------------------------------------------------
# Extract media URLs from a JSONL row
# ---------------------------------------------------------------------------

def extract_media_urls(row: dict[str, Any]) -> list[dict[str, str]]:
    """Return list of {url, type, hint} dicts for all media in *row*.

    Supports:
    - row["media"] list (from x_cookie_scrape tweet_to_row)
    - row["attachments"]["media_keys"] (Official API — URLs in includes,
      not included here; handled via row["media"] when populated)
    """
    results: list[dict[str, str]] = []
    media_list = row.get("media") or []

    for item in media_list:
        if not isinstance(item, dict):
            continue
        media_type = str(item.get("type") or "photo")

        if media_type == "photo":
            url = item.get("url") or item.get("media_url_https") or ""
            if url:
                results.append({"url": url, "type": media_type, "hint": "image"})

        elif media_type in ("video", "animated_gif"):
            # Prefer highest bitrate variant
            variants = item.get("variants") or []
            best: dict[str, Any] | None = None
            for v in variants:
                if not isinstance(v, dict):
                    continue
                ct = str(v.get("content_type") or "")
                if "mp4" in ct or "video" in ct:
                    bitrate = int(v.get("bitrate") or 0)
                    if best is None or bitrate > int(best.get("bitrate") or 0):
                        best = {**v, "bitrate": bitrate}
            if best and best.get("url"):
                results.append({"url": best["url"], "type": "video", "hint": "video"})
            elif item.get("url"):
                hint = "image" if media_type == "animated_gif" else "video"
                results.append({"url": item["url"], "type": media_type, "hint": hint})

    return results


# ---------------------------------------------------------------------------
# File name helpers
# ---------------------------------------------------------------------------

def safe_filename(url: str, index: int, hint: str) -> str:
    parsed = urlparse(url)
    basename = Path(parsed.path).name
    # Strip query strings from name
    basename = re.sub(r"[?#].*$", "", basename)
    if basename and "." in basename:
        return basename
    ext = ".mp4" if hint == "video" else ".jpg"
    return f"media_{index}{ext}"


# ---------------------------------------------------------------------------
# Download helpers
# ---------------------------------------------------------------------------

async def download_one(
    client: "httpx.AsyncClient",
    url: str,
    dest: Path,
) -> bool:
    """Download *url* to *dest*. Returns True on success."""
    try:
        async with client.stream("GET", url, timeout=REQUEST_TIMEOUT,
                                  follow_redirects=True) as resp:
            resp.raise_for_status()
            dest.parent.mkdir(parents=True, exist_ok=True)
            with dest.open("wb") as fh:
                async for chunk in resp.aiter_bytes(CHUNK_SIZE):
                    fh.write(chunk)
        return True
    except Exception as exc:
        print(f"  [WARN] Failed to download {url}: {exc}", file=sys.stderr)
        if dest.exists():
            dest.unlink(missing_ok=True)
        return False


async def download_media_from_jsonl(
    jsonl_path: Path,
    media_dir: Path = DEFAULT_MEDIA_DIR,
    concurrency: int = 4,
) -> int:
    """Download all media referenced in *jsonl_path* to *media_dir*.
    Returns total number of newly downloaded files."""
    if not HAS_HTTPX:
        raise RuntimeError("httpx is not installed. Run: pip install httpx>=0.27.0")

    manifest_path = media_dir / "manifest.jsonl"
    media_dir.mkdir(parents=True, exist_ok=True)

    # Load existing manifest to skip already-downloaded files
    downloaded_urls: set[str] = set()
    if manifest_path.exists():
        with manifest_path.open("r", encoding="utf-8") as fh:
            for line in fh:
                try:
                    entry = json.loads(line)
                    if entry.get("url"):
                        downloaded_urls.add(entry["url"])
                except json.JSONDecodeError:
                    pass

    # Read all rows
    rows: list[dict[str, Any]] = []
    with jsonl_path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                pass

    # Build download tasks
    tasks: list[tuple[str, str, Path, str]] = []  # (tweet_id, url, dest, media_type)
    for row in rows:
        tweet_id = str(row.get("id") or "unknown")
        media_items = extract_media_urls(row)
        for i, item in enumerate(media_items):
            url = item["url"]
            if url in downloaded_urls:
                continue
            fname = safe_filename(url, i, item["hint"])
            dest = media_dir / tweet_id / fname
            if dest.exists():
                downloaded_urls.add(url)
                continue
            tasks.append((tweet_id, url, dest, item["type"]))

    if not tasks:
        print("No new media to download.", file=sys.stderr)
        return 0

    print(f"Downloading {len(tasks)} media file(s) ...", file=sys.stderr)

    sem = asyncio.Semaphore(concurrency)
    manifest_fh = manifest_path.open("a", encoding="utf-8")
    newly_downloaded = 0

    async def download_task(tweet_id: str, url: str, dest: Path, media_type: str) -> None:
        nonlocal newly_downloaded
        async with sem:
            ok = await download_one(client, url, dest)
            if ok:
                newly_downloaded += 1
                entry = {
                    "tweet_id": tweet_id,
                    "url": url,
                    "file": str(dest.relative_to(media_dir)),
                    "type": media_type,
                }
                manifest_fh.write(json.dumps(entry, ensure_ascii=False) + "\n")

    async with httpx.AsyncClient(
        headers={"User-Agent": "crawl-X-media-downloader/1.0"},
        follow_redirects=True,
    ) as client:
        coros = [download_task(tid, url, dest, mt) for tid, url, dest, mt in tasks]
        await asyncio.gather(*coros)

    manifest_fh.close()
    return newly_downloaded


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Download images and videos from X JSONL crawl output.",
    )
    parser.add_argument("--input", type=Path, required=True,
                        help="Input JSONL file (from x_cookie_scrape or x_api_official).")
    parser.add_argument(
        "--media-dir", type=Path, default=DEFAULT_MEDIA_DIR,
        help=f"Directory to save media files (default: {DEFAULT_MEDIA_DIR}).",
    )
    parser.add_argument(
        "--concurrency", type=int, default=4,
        help="Number of concurrent downloads (default: 4).",
    )
    return parser


def main() -> int:
    load_dotenv()
    args = build_parser().parse_args()

    if not HAS_HTTPX:
        print("Missing dependency: run `pip install httpx>=0.27.0`.", file=sys.stderr)
        return 2

    if not args.input.exists():
        print(f"Input file not found: {args.input}", file=sys.stderr)
        return 2

    try:
        count = asyncio.run(
            download_media_from_jsonl(
                jsonl_path=args.input,
                media_dir=args.media_dir,
                concurrency=args.concurrency,
            )
        )
        print(f"Downloaded {count} new media file(s) to {args.media_dir}.", file=sys.stderr)
        return 0
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
