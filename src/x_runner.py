"""Headless pipeline runner for crawl-X.

Runs the full pipeline (crawl → dedup → Ollama score → media download)
without any UI interaction. Supports one-shot and daemon/cron modes.

One-shot:
    python -m src.x_runner --query "openai lang:vi" --limit 100

Daemon (APScheduler):
    python -m src.x_runner --daemon --cron "0 8 * * *"

Config from .env:
    python -m src.x_runner --config-from-env
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
import time
from datetime import datetime
from pathlib import Path

try:
    from dotenv import load_dotenv
except ImportError:
    def load_dotenv() -> bool:
        return False

try:
    from apscheduler.schedulers.blocking import BlockingScheduler
    HAS_APSCHEDULER = True
except ImportError:
    HAS_APSCHEDULER = False

ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT / "data"


# ---------------------------------------------------------------------------
# Logging setup
# ---------------------------------------------------------------------------

def setup_logging(log_path: Path | None) -> None:
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stdout)]
    if log_path:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.FileHandler(log_path, encoding="utf-8"))
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        handlers=handlers,
    )


log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Pipeline steps
# ---------------------------------------------------------------------------

def _timestamp() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S")


async def step_crawl(
    query: str,
    limit: int,
    source: str,
    product: str,
    dedup: bool,
    download_media: bool,
) -> Path | None:
    """Run crawl step, return output JSONL path or None on failure."""
    from .dedup import DedupDB

    output = DATA_DIR / f"runner_{_timestamp()}.jsonl"
    DATA_DIR.mkdir(parents=True, exist_ok=True)

    if source == "official_api":
        from .x_api_official import (
            XApiClient,
            iter_recent_search,
            write_jsonl,
        )
        bearer = os.getenv("X_BEARER_TOKEN", "").strip()
        if not bearer:
            log.error("Missing X_BEARER_TOKEN — skipping official API crawl.")
            return None

        log.info("Crawling via Official API: %s (limit=%d)", query, limit)
        sort_order = {"Latest": "recency", "Top": "relevancy"}.get(product, "recency")
        client = XApiClient(bearer_token=bearer, wait_on_rate_limit=True)
        rows_iter = iter_recent_search(
            client=client, query=query, limit=limit, page_size=100,
            start_time=None, end_time=None, since_id=None, until_id=None,
            sort_order=sort_order,
        )

        if dedup:
            db = DedupDB()
            rows_iter = _dedup_sync(rows_iter, db, query)

        count = write_jsonl(rows_iter, output)

    else:
        from twscrape import API as TwscrapeAPI
        from .account_pool import DEFAULT_ACCOUNTS_DB, sync_accounts_from_env, load_proxy_map, load_login_accounts_from_env
        from .x_cookie_scrape import iter_search_rows, write_jsonl_stream, make_api, ensure_any_accounts

        accounts_db = ROOT / DEFAULT_ACCOUNTS_DB
        accounts_db.parent.mkdir(parents=True, exist_ok=True)
        api = make_api(accounts_db)
        proxy_map = load_proxy_map()
        await sync_accounts_from_env(api, proxy_map=proxy_map)

        # Log if login-based accounts were detected
        login_accounts = load_login_accounts_from_env()
        if login_accounts:
            log.info("Detected %d login account(s) from X_ACCOUNT_* env vars — auto-login enabled.", len(login_accounts))

        try:
            await ensure_any_accounts(api)
        except RuntimeError as exc:
            log.error("No active accounts: %s", exc)
            return None

        log.info("Crawling via Cookie GraphQL: %s (limit=%d)", query, limit)
        rows_async = iter_search_rows(api, query, limit, product)

        if dedup:
            db = DedupDB()
            rows_async = _dedup_async(rows_async, db, query)

        count = await write_jsonl_stream(rows_async, output)

    log.info("Crawl done: wrote %d rows to %s", count, output)
    return output if count > 0 else None


def _dedup_sync(rows_iter, db, query: str):
    """Filter already-seen tweet IDs from a sync iterator."""
    for row in rows_iter:
        tweet_id = str(row.get("id", ""))
        if not tweet_id or db.is_seen(tweet_id):
            continue
        db.mark_seen([tweet_id], query=query)
        yield row


async def _dedup_async(rows_async, db, query: str):
    """Filter already-seen tweet IDs from an async iterator."""
    async for row in rows_async:
        tweet_id = str(row.get("id", ""))
        if not tweet_id or db.is_seen(tweet_id):
            continue
        db.mark_seen([tweet_id], query=query)
        yield row


async def step_score(jsonl_path: Path, topic: str) -> None:
    """Run Ollama scoring on a JSONL file (in-place updates file with ai_score)."""
    try:
        from .x_ollama_score import score_jsonl_file
    except ImportError:
        log.warning("x_ollama_score not available — skipping score step.")
        return

    base_url = os.getenv("OLLAMA_BASE_URL", "http://localhost:11434").rstrip("/")
    model = os.getenv("OLLAMA_MODEL", "llama3").strip()

    log.info("Scoring with Ollama (model=%s, topic=%s) ...", model, topic)
    try:
        count = await score_jsonl_file(
            input_path=jsonl_path,
            output_path=jsonl_path.with_name(jsonl_path.stem + "_scored.jsonl"),
            base_url=base_url,
            model=model,
            topic=topic,
        )
        log.info("Scored %d rows.", count)
    except Exception as exc:
        log.error("Ollama scoring failed: %s", exc)


async def step_download_media(jsonl_path: Path) -> None:
    """Download media files referenced in the JSONL."""
    try:
        from .x_media_download import download_media_from_jsonl
    except ImportError:
        log.warning("x_media_download not available — skipping media step.")
        return

    concurrency = int(os.getenv("RUNNER_MEDIA_CONCURRENCY", "4"))
    log.info("Downloading media (concurrency=%d) ...", concurrency)
    try:
        count = await download_media_from_jsonl(
            jsonl_path=jsonl_path,
            media_dir=DATA_DIR / "media",
            concurrency=concurrency,
        )
        log.info("Downloaded %d media file(s).", count)
    except Exception as exc:
        log.error("Media download failed: %s", exc)


# ---------------------------------------------------------------------------
# Full pipeline
# ---------------------------------------------------------------------------

async def run_pipeline(args: argparse.Namespace) -> int:
    query = args.query or os.getenv("RUNNER_QUERY", "").strip()
    if not query:
        log.error("No query specified. Use --query or RUNNER_QUERY in .env.")
        return 2

    limit = args.limit or int(os.getenv("RUNNER_LIMIT", "200"))
    source = args.source or os.getenv("RUNNER_SOURCE", "cookie_graphql")
    product = args.product or os.getenv("RUNNER_PRODUCT", "Latest")
    env_dedup = os.getenv("RUNNER_DEDUP", "true").lower() not in ("0", "false", "no")
    dedup = args.dedup if args.dedup is not None else env_dedup
    score = args.score or os.getenv("RUNNER_SCORE", "false").lower() in ("1", "true", "yes")
    media = args.media or os.getenv("RUNNER_MEDIA", "false").lower() in ("1", "true", "yes")
    topic = args.topic or os.getenv("RUNNER_TOPIC", query)

    log.info("=== Pipeline start: query=%r limit=%d source=%s dedup=%s score=%s media=%s ===",
             query, limit, source, dedup, score, media)
    t0 = time.monotonic()

    jsonl_path = await step_crawl(query, limit, source, product, dedup, media)
    if jsonl_path is None:
        log.warning("Crawl returned no data — pipeline stopped.")
        return 1

    if score:
        await step_score(jsonl_path, topic)

    if media:
        await step_download_media(jsonl_path)

    elapsed = time.monotonic() - t0
    log.info("=== Pipeline done in %.1fs ===", elapsed)
    return 0


# ---------------------------------------------------------------------------
# Daemon / cron mode
# ---------------------------------------------------------------------------

def run_daemon(args: argparse.Namespace) -> int:
    if not HAS_APSCHEDULER:
        print(
            "APScheduler is not installed. Run: pip install APScheduler>=3.10.0",
            file=sys.stderr,
        )
        return 2

    cron_expr = args.cron or os.getenv("RUNNER_CRON", "0 8 * * *")
    parts = cron_expr.strip().split()
    if len(parts) != 5:
        print(f"Invalid cron expression: {cron_expr!r}", file=sys.stderr)
        return 2

    minute, hour, day, month, day_of_week = parts

    def job() -> None:
        log.info("Scheduler triggered — running pipeline.")
        try:
            asyncio.run(run_pipeline(args))
        except Exception as exc:
            log.error("Pipeline error: %s", exc)

    scheduler = BlockingScheduler(timezone="UTC")
    scheduler.add_job(
        job,
        "cron",
        minute=minute, hour=hour, day=day, month=month, day_of_week=day_of_week,
    )
    log.info("Daemon started. Cron schedule: %s (UTC). Press Ctrl+C to stop.", cron_expr)

    # Also run once immediately on startup if --run-now is given
    if args.run_now:
        log.info("--run-now: running pipeline immediately before entering scheduler loop.")
        job()

    try:
        scheduler.start()
    except (KeyboardInterrupt, SystemExit):
        log.info("Daemon stopped.")
    return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Headless pipeline runner: crawl -> dedup -> score -> download media.",
    )

    # Config
    parser.add_argument("--config-from-env", action="store_true",
                        help="Load all settings from .env / environment variables.")
    parser.add_argument("--log", type=Path, help="Append logs to this file (default: stderr only).")

    # Crawl
    parser.add_argument("--query", help="Search query (overrides RUNNER_QUERY).")
    parser.add_argument("--limit", type=int, help="Max posts (overrides RUNNER_LIMIT).")
    parser.add_argument("--source", choices=["cookie_graphql", "official_api"],
                        help="Crawl source (overrides RUNNER_SOURCE).")
    parser.add_argument("--product", choices=["Latest", "Top", "Media"],
                        help="Search tab (overrides RUNNER_PRODUCT).")

    # Pipeline toggles
    parser.add_argument("--dedup", dest="dedup", action="store_true", default=None,
                        help="Skip already-crawled tweet IDs (overrides RUNNER_DEDUP).")
    parser.add_argument("--no-dedup", dest="dedup", action="store_false",
                        help="Disable dedup even if RUNNER_DEDUP=true.")
    parser.add_argument("--score", action="store_true",
                        help="Run Ollama scoring after crawl (overrides RUNNER_SCORE).")
    parser.add_argument("--media", action="store_true",
                        help="Download media files after crawl (overrides RUNNER_MEDIA).")
    parser.add_argument("--topic", help="Topic context for Ollama scoring (default: query).")

    # Daemon
    parser.add_argument("--daemon", action="store_true",
                        help="Run as a daemon using APScheduler (requires APScheduler).")
    parser.add_argument("--cron", metavar="EXPR",
                        help='Cron expression for daemon mode (default: "0 8 * * *").')
    parser.add_argument("--run-now", action="store_true",
                        help="In daemon mode, also run pipeline immediately on start.")

    return parser


def main() -> int:
    load_dotenv()
    args = build_parser().parse_args()

    setup_logging(args.log)

    if args.daemon:
        return run_daemon(args)

    return asyncio.run(run_pipeline(args))


if __name__ == "__main__":
    raise SystemExit(main())
