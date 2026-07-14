"""Collect public X Posts through X's web GraphQL API using browser cookies.

This avoids HTML scraping and robots.txt blocks. You still need a logged-in X
session: copy auth_token and ct0 from your browser (DevTools -> Application ->
Cookies -> x.com). Use a spare account, not your main one.

Per-account proxies: edit data/account_proxies.json (see account_proxies.example.json)
or set X_PROXY_<USERNAME> in .env, then run setup-proxies.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
from pathlib import Path
import sys
from typing import Any, AsyncIterable

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover
    def load_dotenv() -> bool:
        return False

try:
    from twscrape import API
    from twscrape.models import Tweet
except ImportError:  # pragma: no cover
    API = None
    Tweet = Any

from .account_pool import (
    DEFAULT_ACCOUNTS_DB,
    DEFAULT_PROXY_CONFIG,
    cookies_header,
    list_accounts,
    load_accounts_from_env,
    load_login_accounts_from_env,
    load_proxy_map,
    sync_account_proxies,
    sync_accounts_from_env,
    sync_login_accounts_from_env,
    upsert_cookie_account,
    set_account_proxy,
)
from .dedup import DedupDB


def positive_int(raw: str) -> int:
    value = int(raw)
    if value < 1:
        raise argparse.ArgumentTypeError("must be >= 1")
    return value


async def write_jsonl_stream(rows: AsyncIterable[dict[str, Any]], output: Path | None) -> int:
    if output:
        output.parent.mkdir(parents=True, exist_ok=True)
    elif hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    manager = output.open("w", encoding="utf-8") if output else contextlib.nullcontext(sys.stdout)
    count = 0

    with manager as file_handle:
        async for row in rows:
            file_handle.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
            count += 1

    return count


def cookie_header_from_env() -> tuple[str, str]:
    cookies = os.getenv("X_COOKIES", "").strip()
    if cookies:
        return cookies, os.getenv("X_COOKIE_USERNAME", "main").strip() or "main"

    accounts = load_accounts_from_env()
    if not accounts:
        raise RuntimeError(
            "Missing cookies. Set X_AUTH_TOKEN_<NAME> and X_CT0_<NAME> in .env "
            "(e.g. X_AUTH_TOKEN_MAIN, X_CT0_MAIN), or use X_ACCOUNT_<NAME>=user:pass:email:emailpass "
            "for auto-login, or legacy X_AUTH_TOKEN + X_CT0."
        )

    preferred = os.getenv("X_COOKIE_USERNAME", "").strip().lower()
    if preferred and preferred in accounts:
        auth_token, ct0 = accounts[preferred]
        return cookies_header(auth_token, ct0), preferred

    username, (auth_token, ct0) = next(iter(sorted(accounts.items())))
    return cookies_header(auth_token, ct0), username


async def ensure_env_accounts(api: API, config_path: Path) -> list[str]:
    """Best-effort sync of accounts declared in .env. Does NOT require .env to
    have any accounts — accounts added via the UI or `add-account` (stored
    directly in accounts.db) are valid on their own."""
    proxy_map = load_proxy_map(config_path)
    synced = await sync_accounts_from_env(api, proxy_map=proxy_map)
    if synced:
        await sync_account_proxies(api, proxy_map)
    return synced


async def ensure_any_accounts(api: API) -> None:
    """Fail fast with a clear message instead of hanging in
    `get_for_queue_or_wait` when there is nothing usable in the pool."""
    accounts = await api.pool.get_all()
    if not accounts:
        raise RuntimeError(
            "No accounts available. Add one via the UI 'Add Cookie Account' panel, "
            "the `add-account` / `add-login-account` CLI command, "
            "X_AUTH_TOKEN_<NAME>/X_CT0_<NAME>, or X_ACCOUNT_<NAME>=user:pass:email:emailpass in .env."
        )

    active = [account for account in accounts if account.active]
    if not active:
        names = ", ".join(account.username for account in accounts)
        raise RuntimeError(
            f"All accounts are inactive ({names}). Cookies may be missing/expired "
            "or rejected by X (401). Update cookies via UI/add-account, "
            "or use X_ACCOUNT_<NAME> for auto-login, and try again."
        )


def make_api(accounts_db: Path) -> API:
    # Do not pass global proxy here — each account uses its own proxy from DB.
    return API(str(accounts_db))


async def apply_proxy_config(api: API, config_path: Path) -> list[tuple[str, str | None]]:
    proxy_map = load_proxy_map(config_path)
    if not proxy_map:
        return []
    return await sync_account_proxies(api, proxy_map)


def _extract_media(tweet: Tweet) -> list[dict[str, Any]]:
    """Extract media items (photos, videos, GIFs) from a twscrape Tweet."""
    items: list[dict[str, Any]] = []
    raw_media = getattr(tweet, "media", None)
    if raw_media is None:
        return items

    # twscrape exposes .photos, .videos, .animated on the tweet.media object
    photos = getattr(raw_media, "photos", None) or []
    for photo in photos:
        url = getattr(photo, "url", None) or ""
        if url:
            items.append({"type": "photo", "url": url})

    videos = getattr(raw_media, "videos", None) or []
    for video in videos:
        variants: list[dict[str, Any]] = []
        for v in getattr(video, "variants", None) or []:
            variants.append({
                "url": getattr(v, "url", ""),
                "content_type": getattr(v, "contentType", ""),
                "bitrate": getattr(v, "bitrate", 0) or 0,
            })
        items.append({
            "type": "video",
            "url": getattr(video, "url", "") or (variants[0]["url"] if variants else ""),
            "variants": variants,
            "duration_ms": getattr(video, "duration", None),
        })

    gifs = getattr(raw_media, "animated", None)
    if gifs:
        gif_list = gifs if isinstance(gifs, list) else [gifs]
        for gif in gif_list:
            url = getattr(gif, "url", "") or (gif.variants[0].url if getattr(gif, "variants", None) else "")
            if url:
                items.append({"type": "animated_gif", "url": url})

    return items


def tweet_to_row(tweet: Tweet) -> dict[str, Any]:
    user = tweet.user
    author = {
        "id": user.id_str,
        "name": user.displayname,
        "username": user.username,
        "verified": user.verified,
        "created_at": user.created.isoformat() if user.created else None,
        "description": user.rawDescription,
        "public_metrics": {
            "followers_count": user.followersCount,
            "following_count": user.friendsCount,
            "tweet_count": user.statusesCount,
            "listed_count": user.listedCount,
        },
        "protected": user.protected,
    }
    return {
        "id": tweet.id_str,
        "text": tweet.rawContent,
        "author_id": user.id_str,
        "created_at": tweet.date.isoformat() if tweet.date else None,
        "lang": tweet.lang,
        "public_metrics": {
            "reply_count": tweet.replyCount,
            "retweet_count": tweet.retweetCount,
            "like_count": tweet.likeCount,
            "quote_count": tweet.quoteCount,
            "bookmark_count": tweet.bookmarkedCount,
            "impression_count": tweet.viewCount,
        },
        "conversation_id": tweet.conversationIdStr,
        "url": tweet.url,
        "possibly_sensitive": tweet.possibly_sensitive,
        "media": _extract_media(tweet),
        "author": author,
        "source": "cookie_graphql",
    }



async def iter_search_rows(
    api: API,
    query: str,
    limit: int,
    product: str,
    dedup_db: DedupDB | None = None,
) -> AsyncIterable[dict[str, Any]]:
    emitted = 0
    async for tweet in api.search(query, limit=limit, kv={"product": product}):
        if dedup_db is not None:
            tid = str(tweet.id)
            if dedup_db.is_seen(tid):
                continue
            dedup_db.mark_seen([tid], query=query)
        yield tweet_to_row(tweet)
        emitted += 1
        if emitted >= limit:
            return


async def iter_user_post_rows(
    api: API,
    username: str,
    limit: int,
    include_replies: bool,
    dedup_db: DedupDB | None = None,
) -> AsyncIterable[dict[str, Any]]:
    username = username.lstrip("@")
    user = await api.user_by_login(username)
    if user is None:
        raise RuntimeError(f"Could not resolve username @{username}.")

    if include_replies:
        tweets = api.user_tweets_and_replies(user.id, limit=limit)
    else:
        tweets = api.user_tweets(user.id, limit=limit)

    emitted = 0
    async for tweet in tweets:
        if dedup_db is not None:
            tid = str(tweet.id)
            if dedup_db.is_seen(tid):
                continue
            dedup_db.mark_seen([tid], query=f"user:{username}")
        yield tweet_to_row(tweet)
        emitted += 1
        if emitted >= limit:
            return


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Collect Posts from X using browser cookies (no paid X API)."
    )
    parser.add_argument(
        "--accounts-db",
        type=Path,
        default=DEFAULT_ACCOUNTS_DB,
        help="SQLite file twscrape uses to store sessions.",
    )
    parser.add_argument(
        "--proxy-config",
        type=Path,
        default=DEFAULT_PROXY_CONFIG,
        help="JSON file mapping account username -> proxy URL.",
    )

    subparsers = parser.add_subparsers(dest="command", required=True)

    search = subparsers.add_parser("search", help="Search recent posts.")
    search.add_argument("--query", required=True, help="X search query.")
    search.add_argument("--limit", type=positive_int, default=50)
    search.add_argument(
        "--product",
        choices=["Latest", "Top", "Media"],
        default="Latest",
        help="Search tab on X.",
    )
    search.add_argument("--output", type=Path, help="Output JSONL path. Defaults to stdout.")
    search.add_argument("--dedup", action="store_true",
                        help="Skip tweet IDs already in data/seen_ids.db.")

    user_posts = subparsers.add_parser("user-posts", help="Posts from one username.")
    user_posts.add_argument("--username", required=True, help="X username, with or without @.")
    user_posts.add_argument("--limit", type=positive_int, default=50)
    user_posts.add_argument(
        "--include-replies",
        action="store_true",
        help="Include replies; default is timeline posts only.",
    )
    user_posts.add_argument("--output", type=Path, help="Output JSONL path. Defaults to stdout.")
    user_posts.add_argument("--dedup", action="store_true",
                            help="Skip tweet IDs already in data/seen_ids.db.")

    setup = subparsers.add_parser(
        "setup-cookies",
        help="Save all accounts from .env into the local accounts database.",
    )

    setup_proxies = subparsers.add_parser(
        "setup-proxies",
        help="Apply per-account proxies from account_proxies.json / X_PROXY_* env vars.",
    )

    list_cmd = subparsers.add_parser(
        "list-accounts",
        help="Show accounts in the pool and their proxy assignment.",
    )

    add_account = subparsers.add_parser(
        "add-account",
        help="Add or update one cookie account with optional per-account proxy.",
    )
    add_account.add_argument("--username", required=True)
    add_account.add_argument("--auth-token", required=True)
    add_account.add_argument("--ct0", required=True)
    add_account.add_argument(
        "--proxy",
        help="Proxy for this account only, e.g. http://user:pass@host:port",
    )

    set_proxy = subparsers.add_parser(
        "set-proxy",
        help="Set or clear proxy for one account in the pool.",
    )
    set_proxy.add_argument("--username", required=True)
    set_proxy.add_argument(
        "--proxy",
        help="Proxy URL. Omit to clear proxy for this account.",
    )

    add_login = subparsers.add_parser(
        "add-login-account",
        help="Add an account using username/password (twscrape auto-login).",
    )
    add_login.add_argument("--username", required=True, help="X username.")
    add_login.add_argument("--password", required=True, help="X password.")
    add_login.add_argument("--email", required=True, help="Email linked to X account.")
    add_login.add_argument("--email-password", required=True, help="Email password.")
    add_login.add_argument(
        "--proxy",
        help="Proxy for this account, e.g. http://user:pass@host:port",
    )

    subparsers.add_parser(
        "login-all",
        help="Run twscrape login_all() to activate accounts added via username/password.",
    )

    return parser


async def async_main(args: argparse.Namespace) -> int:
    if API is None:
        print("Missing dependency: run `pip install -r requirements.txt`.", file=sys.stderr)
        return 2

    api = make_api(args.accounts_db)

    if args.command == "list-accounts":
        rows = await list_accounts(api)
        if not rows:
            print("No accounts in pool.", file=sys.stderr)
            return 0
        for row in rows:
            status = "active" if row["active"] else "inactive"
            print(f"{row['username']}\t{status}\tproxy={row['proxy_display']}", file=sys.stderr)
            if row["error_msg"]:
                print(f"  error: {row['error_msg']}", file=sys.stderr)
        return 0

    if args.command == "setup-proxies":
        updated = await apply_proxy_config(api, args.proxy_config)
        if not updated:
            print(
                f"No proxy updates. Fill {args.proxy_config} or set X_PROXY_<USERNAME> in .env.",
                file=sys.stderr,
            )
            return 0
        for username, proxy in updated:
            print(f"Updated proxy for '{username}'.", file=sys.stderr)
        return 0

    if args.command == "add-account":
        cookies = cookies_header(args.auth_token, args.ct0)
        await upsert_cookie_account(api, args.username, cookies, proxy=args.proxy)
        if args.proxy:
            print(f"Saved account '{args.username}' with dedicated proxy.", file=sys.stderr)
        else:
            print(f"Saved account '{args.username}'.", file=sys.stderr)
        return 0

    if args.command == "set-proxy":
        await set_account_proxy(api, args.username, args.proxy)
        if args.proxy:
            print(f"Set proxy for '{args.username}'.", file=sys.stderr)
        else:
            print(f"Cleared proxy for '{args.username}'.", file=sys.stderr)
        return 0

    if args.command == "add-login-account":
        existing = await api.pool.get_account(args.username)
        if existing is None:
            await api.pool.add_account(
                username=args.username,
                password=args.password,
                email=args.email,
                email_password=args.email_password,
                proxy=args.proxy,
            )
        else:
            existing.password = args.password
            existing.email = args.email
            existing.email_password = args.email_password
            if args.proxy:
                existing.proxy = args.proxy
            await api.pool.save(existing)
        print(f"Saved login account '{args.username}'. Run 'login-all' to activate.", file=sys.stderr)
        return 0

    if args.command == "login-all":
        print("Running login_all() — twscrape will attempt to login all inactive accounts...", file=sys.stderr)
        await api.pool.login_all()
        print("Done. Use 'list-accounts' to check status.", file=sys.stderr)
        return 0

    synced = await ensure_env_accounts(api, args.proxy_config)

    if args.command == "setup-cookies":
        if synced:
            print(f"Synced {len(synced)} account(s) from .env: {', '.join(synced)}", file=sys.stderr)
        else:
            existing = await api.pool.get_all()
            print(
                f"No accounts in .env to sync. Pool already has {len(existing)} "
                "account(s) (e.g. added via UI/add-account).",
                file=sys.stderr,
            )
        return 0

    try:
        await ensure_any_accounts(api)

        dedup_db: DedupDB | None = DedupDB() if getattr(args, "dedup", False) else None
        if dedup_db is not None:
            print(f"Dedup enabled — {dedup_db.count()} IDs already seen.", file=sys.stderr)

        if args.command == "search":
            rows = iter_search_rows(api, args.query, args.limit, args.product,
                                    dedup_db=dedup_db)
        elif args.command == "user-posts":
            rows = iter_user_post_rows(
                api,
                username=args.username,
                limit=args.limit,
                include_replies=args.include_replies,
                dedup_db=dedup_db,
            )
        else:  # pragma: no cover
            raise RuntimeError(f"Unknown command {args.command}")

        count = await write_jsonl_stream(rows, args.output)
        destination = args.output if args.output else "stdout"
        print(f"Wrote {count} posts to {destination}.", file=sys.stderr)
        return 0
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


def main() -> int:
    load_dotenv()
    args = build_parser().parse_args()
    return asyncio.run(async_main(args))


if __name__ == "__main__":
    raise SystemExit(main())
