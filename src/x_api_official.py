"""Collect public X Posts through the official X API v2.

The CLI intentionally uses documented endpoints and honors API rate-limit
headers. Set X_BEARER_TOKEN in the environment or in a local .env file.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
from pathlib import Path
import sys
import time
from typing import Any, Iterable, Mapping

try:
    import requests
except ImportError:  # pragma: no cover - depends on local environment.
    requests = None

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover - helpful when running without deps.
    def load_dotenv() -> bool:
        return False

try:
    from .dedup import DedupDB
except ImportError:  # pragma: no cover
    DedupDB = None  # type: ignore[assignment,misc]


API_BASE_URL = "https://api.x.com/2"
DEFAULT_TWEET_FIELDS = ",".join(
    [
        "id",
        "text",
        "author_id",
        "created_at",
        "lang",
        "public_metrics",
        "conversation_id",
        "referenced_tweets",
        "possibly_sensitive",
        "attachments",
    ]
)
DEFAULT_MEDIA_FIELDS = ",".join(
    [
        "media_key",
        "type",
        "url",
        "preview_image_url",
        "variants",
        "duration_ms",
    ]
)
DEFAULT_USER_FIELDS = ",".join(
    [
        "id",
        "name",
        "username",
        "verified",
        "created_at",
        "description",
        "public_metrics",
        "protected",
    ]
)


class XApiClient:
    def __init__(self, bearer_token: str, wait_on_rate_limit: bool = True) -> None:
        if requests is None:
            raise RuntimeError("Missing dependency: run `pip install -r requirements.txt`.")

        self.wait_on_rate_limit = wait_on_rate_limit
        self.session = requests.Session()
        self.session.headers.update(
            {
                "Authorization": f"Bearer {bearer_token}",
                "Accept": "application/json",
                "User-Agent": "official-x-api-example/1.0",
            }
        )

    def get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        url = f"{API_BASE_URL}{path}"
        last_error = ""

        for attempt in range(4):
            response = self.session.get(url, params=clean_params(params), timeout=30)

            if response.status_code == 429 and self.wait_on_rate_limit:
                wait_seconds = seconds_until_rate_limit_reset(response.headers)
                print(
                    f"Rate limited. Waiting {wait_seconds}s before retrying {path}.",
                    file=sys.stderr,
                )
                time.sleep(wait_seconds)
                continue

            if response.status_code in {500, 502, 503, 504} and attempt < 3:
                wait_seconds = min(30, 2 ** attempt)
                print(
                    f"X API returned {response.status_code}. Retrying in {wait_seconds}s.",
                    file=sys.stderr,
                )
                time.sleep(wait_seconds)
                continue

            if response.ok:
                return response.json()

            last_error = response.text[:1000]
            break

        raise RuntimeError(f"X API request failed for {path}: {last_error}")


def clean_params(params: dict[str, Any] | None) -> dict[str, Any]:
    if not params:
        return {}
    return {
        key: value
        for key, value in params.items()
        if value is not None and value != "" and value != []
    }


def seconds_until_rate_limit_reset(headers: Mapping[str, str]) -> int:
    reset_at = headers.get("x-rate-limit-reset")
    if not reset_at:
        return 60
    try:
        return max(1, int(reset_at) - int(time.time()) + 3)
    except ValueError:
        return 60


def get_user_id(client: XApiClient, username: str) -> str:
    username = username.lstrip("@")
    payload = client.get(
        f"/users/by/username/{username}",
        {"user.fields": DEFAULT_USER_FIELDS},
    )
    data = payload.get("data")
    if not data or "id" not in data:
        raise RuntimeError(f"Could not resolve username @{username}: {payload}")
    return data["id"]


def iter_recent_search(
    client: XApiClient,
    query: str,
    limit: int,
    page_size: int,
    start_time: str | None,
    end_time: str | None,
    since_id: str | None,
    until_id: str | None,
    sort_order: str,
    dedup_db: "DedupDB | None" = None,
) -> Iterable[dict[str, Any]]:
    params: dict[str, Any] = {
        "query": query,
        "tweet.fields": DEFAULT_TWEET_FIELDS,
        "media.fields": DEFAULT_MEDIA_FIELDS,
        "user.fields": DEFAULT_USER_FIELDS,
        "expansions": "author_id,attachments.media_keys",
        "start_time": start_time,
        "end_time": end_time,
        "since_id": since_id,
        "until_id": until_id,
        "sort_order": sort_order,
    }
    yield from iter_paginated_posts(
        client=client,
        path="/tweets/search/recent",
        params=params,
        limit=limit,
        page_size=page_size,
        min_page_size=10,
        max_page_size=100,
        dedup_db=dedup_db,
        query=query,
    )


def iter_user_posts(
    client: XApiClient,
    user_id: str,
    limit: int,
    page_size: int,
    exclude: list[str],
    start_time: str | None,
    end_time: str | None,
    dedup_db: "DedupDB | None" = None,
) -> Iterable[dict[str, Any]]:
    params: dict[str, Any] = {
        "tweet.fields": DEFAULT_TWEET_FIELDS,
        "media.fields": DEFAULT_MEDIA_FIELDS,
        "user.fields": DEFAULT_USER_FIELDS,
        "expansions": "author_id,attachments.media_keys",
        "exclude": ",".join(exclude) if exclude else None,
        "start_time": start_time,
        "end_time": end_time,
    }
    yield from iter_paginated_posts(
        client=client,
        path=f"/users/{user_id}/tweets",
        params=params,
        limit=limit,
        page_size=page_size,
        min_page_size=5,
        max_page_size=100,
        dedup_db=dedup_db,
        query=f"user:{user_id}",
    )


def iter_paginated_posts(
    client: XApiClient,
    path: str,
    params: dict[str, Any],
    limit: int,
    page_size: int,
    min_page_size: int,
    max_page_size: int,
    dedup_db: "DedupDB | None" = None,
    query: str = "",
) -> Iterable[dict[str, Any]]:
    emitted = 0
    next_token: str | None = None

    while emitted < limit:
        remaining = limit - emitted
        current_page_size = min(max_page_size, max(min_page_size, min(page_size, remaining)))
        page_params = params | {"max_results": current_page_size}
        if next_token:
            page_params["pagination_token"] = next_token

        payload = client.get(path, page_params)
        posts = payload.get("data") or []
        users_by_id = {
            user["id"]: user for user in payload.get("includes", {}).get("users", [])
        }
        media_by_key = {
            media["media_key"]: media
            for media in payload.get("includes", {}).get("media", [])
            if "media_key" in media
        }

        for post in posts:
            row = dict(post)
            if dedup_db is not None:
                tid = str(row.get("id", ""))
                if tid and dedup_db.is_seen(tid):
                    continue
                if tid:
                    dedup_db.mark_seen([tid], query=query)
            author = users_by_id.get(row.get("author_id"))
            if author:
                row["author"] = author
            media = media_for_post(row, media_by_key)
            if media:
                row["media"] = media
            yield row
            emitted += 1
            if emitted >= limit:
                return

        next_token = payload.get("meta", {}).get("next_token")
        if not next_token:
            return


def media_for_post(
    post: dict[str, Any],
    media_by_key: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """Normalize X API media objects to the JSONL shape used by the downloader."""
    media_keys = (post.get("attachments") or {}).get("media_keys") or []
    items: list[dict[str, Any]] = []
    for media_key in media_keys:
        raw = media_by_key.get(media_key)
        if not raw:
            continue
        media_type = str(raw.get("type") or "")
        if media_type == "photo":
            url = raw.get("url") or raw.get("preview_image_url") or ""
            if url:
                items.append({"type": "photo", "url": url})
        elif media_type in {"video", "animated_gif"}:
            variants: list[dict[str, Any]] = []
            for variant in raw.get("variants") or []:
                if not isinstance(variant, dict):
                    continue
                variants.append(
                    {
                        "url": variant.get("url", ""),
                        "content_type": variant.get("content_type", ""),
                        "bitrate": variant.get("bit_rate", 0) or 0,
                    }
                )
            fallback_url = raw.get("url") or raw.get("preview_image_url") or ""
            items.append(
                {
                    "type": media_type,
                    "url": fallback_url,
                    "variants": variants,
                    "duration_ms": raw.get("duration_ms"),
                }
            )
    return items


def write_jsonl(rows: Iterable[dict[str, Any]], output: Path | None) -> int:
    if output:
        output.parent.mkdir(parents=True, exist_ok=True)

    manager = output.open("w", encoding="utf-8") if output else contextlib.nullcontext(sys.stdout)
    count = 0

    with manager as file_handle:
        for row in rows:
            file_handle.write(json.dumps(row, ensure_ascii=False) + "\n")
            count += 1

    return count


def positive_int(raw: str) -> int:
    value = int(raw)
    if value < 1:
        raise argparse.ArgumentTypeError("must be >= 1")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Collect Posts with official X API v2 endpoints."
    )
    parser.add_argument(
        "--no-wait-on-rate-limit",
        action="store_true",
        help="Fail fast on 429 instead of waiting for x-rate-limit-reset.",
    )

    subparsers = parser.add_subparsers(dest="command", required=True)

    search = subparsers.add_parser("search", help="Recent search from the last 7 days.")
    search.add_argument("--query", required=True, help="X search query.")
    add_common_collection_args(search)
    search.add_argument("--since-id")
    search.add_argument("--until-id")
    search.add_argument("--sort-order", choices=["recency", "relevancy"], default="recency")
    search.add_argument("--dedup", action="store_true",
                        help="Skip tweet IDs already in data/seen_ids.db.")

    user_posts = subparsers.add_parser("user-posts", help="Posts authored by one user.")
    target = user_posts.add_mutually_exclusive_group(required=True)
    target.add_argument("--user-id", help="Numeric X user ID.")
    target.add_argument("--username", help="X username, with or without @.")
    add_common_collection_args(user_posts)
    user_posts.add_argument(
        "--exclude",
        action="append",
        choices=["replies", "retweets"],
        default=[],
        help="Exclude replies and/or retweets. Can be passed more than once.",
    )
    user_posts.add_argument("--dedup", action="store_true",
                            help="Skip tweet IDs already in data/seen_ids.db.")

    return parser


def add_common_collection_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--limit", type=positive_int, default=100)
    parser.add_argument("--page-size", type=positive_int, default=100)
    parser.add_argument("--start-time", help="UTC RFC3339 time, e.g. 2026-07-01T00:00:00Z.")
    parser.add_argument("--end-time", help="UTC RFC3339 time, e.g. 2026-07-02T00:00:00Z.")
    parser.add_argument("--output", type=Path, help="Output JSONL path. Defaults to stdout.")


def main() -> int:
    load_dotenv()
    args = build_parser().parse_args()

    bearer_token = os.getenv("X_BEARER_TOKEN")
    if not bearer_token:
        print("Missing X_BEARER_TOKEN. Copy .env.example to .env and add your token.", file=sys.stderr)
        return 2

    client = XApiClient(
        bearer_token=bearer_token,
        wait_on_rate_limit=not args.no_wait_on_rate_limit,
    )

    try:
        dedup_db = None
        if getattr(args, "dedup", False) and DedupDB is not None:
            dedup_db = DedupDB()
            print(f"Dedup enabled — {dedup_db.count()} IDs already seen.", file=sys.stderr)

        if args.command == "search":
            rows = iter_recent_search(
                client=client,
                query=args.query,
                limit=args.limit,
                page_size=args.page_size,
                start_time=args.start_time,
                end_time=args.end_time,
                since_id=args.since_id,
                until_id=args.until_id,
                sort_order=args.sort_order,
                dedup_db=dedup_db,
            )
        elif args.command == "user-posts":
            user_id = args.user_id or get_user_id(client, args.username)
            rows = iter_user_posts(
                client=client,
                user_id=user_id,
                limit=args.limit,
                page_size=args.page_size,
                exclude=args.exclude,
                start_time=args.start_time,
                end_time=args.end_time,
                dedup_db=dedup_db,
            )
        else:  # pragma: no cover - argparse prevents this branch.
            raise RuntimeError(f"Unknown command {args.command}")

        count = write_jsonl(rows, args.output)
        destination = args.output if args.output else "stdout"
        print(f"Wrote {count} posts to {destination}.", file=sys.stderr)
        return 0
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
