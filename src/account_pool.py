"""Shared helpers for twscrape account pool: cookies and per-account proxies."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

try:
    from twscrape import API
    from twscrape.utils import parse_cookies
except ImportError:  # pragma: no cover
    API = Any
    parse_cookies = None

DEFAULT_ACCOUNTS_DB = Path("data/accounts.db")
DEFAULT_PROXY_CONFIG = Path("data/account_proxies.json")


def cookies_header(auth_token: str, ct0: str) -> str:
    return f"auth_token={auth_token.strip()}; ct0={ct0.strip()}"


def mask_proxy(proxy: str | None) -> str:
    if not proxy:
        return "(none)"
    if "@" in proxy:
        scheme, _, rest = proxy.partition("://")
        prefix = f"{scheme}://" if scheme else ""
        creds, _, host = rest.rpartition("@")
        user = creds.split(":", 1)[0]
        return f"{prefix}{user}:***@{host}"
    return proxy


def load_proxy_map(config_path: Path = DEFAULT_PROXY_CONFIG) -> dict[str, str]:
    proxy_map: dict[str, str] = {}

    if config_path.is_file():
        data = json.loads(config_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError(f"{config_path} must be a JSON object username -> proxy.")
        for username, proxy in data.items():
            if not isinstance(username, str):
                continue
            if proxy is None or str(proxy).strip() == "":
                continue
            proxy_map[username.strip()] = str(proxy).strip()

    for key, value in os.environ.items():
        match = re.fullmatch(r"X_PROXY_(.+)", key, flags=re.IGNORECASE)
        if not match or not value.strip():
            continue
        username = match.group(1).lower()
        proxy_map[username] = value.strip()

    return proxy_map


def load_accounts_from_env() -> dict[str, tuple[str, str]]:
    """Load username -> (auth_token, ct0) from X_AUTH_TOKEN_<NAME> / X_CT0_<NAME>."""
    accounts: dict[str, tuple[str, str]] = {}
    suffixes: set[str] = set()

    for key in os.environ:
        match = re.fullmatch(r"X_AUTH_TOKEN_(.+)", key, flags=re.IGNORECASE)
        if match:
            suffixes.add(match.group(1))

    for suffix in suffixes:
        username = suffix.lower()
        auth_token = os.getenv(f"X_AUTH_TOKEN_{suffix}", "").strip()
        ct0 = os.getenv(f"X_CT0_{suffix}", "").strip()
        if auth_token and ct0:
            accounts[username] = (auth_token, ct0)

    legacy_auth = os.getenv("X_AUTH_TOKEN", "").strip()
    legacy_ct0 = os.getenv("X_CT0", "").strip()
    if legacy_auth and legacy_ct0:
        legacy_user = os.getenv("X_COOKIE_USERNAME", "main").strip().lower() or "main"
        accounts.setdefault(legacy_user, (legacy_auth, legacy_ct0))

    return accounts


def load_login_accounts_from_env() -> dict[str, tuple[str, str, str, str]]:
    """Load username -> (username, password, email, email_password) from
    X_ACCOUNT_<NAME>=username:password:email:email_password in .env.

    This allows twscrape to login automatically instead of requiring
    manually-copied browser cookies."""
    accounts: dict[str, tuple[str, str, str, str]] = {}

    for key, value in os.environ.items():
        match = re.fullmatch(r"X_ACCOUNT_(.+)", key, flags=re.IGNORECASE)
        if not match or not value.strip():
            continue

        parts = value.strip().split(":")
        if len(parts) < 2:
            continue  # Need at least username:password (or email:password)

        x_username = parts[0].strip()
        x_password = parts[1].strip()
        x_email = parts[2].strip() if len(parts) > 2 else x_username
        x_email_password = ":".join(parts[3:]).strip() if len(parts) > 3 else "_"

        if x_username and x_password:
            pool_name = match.group(1).lower()
            accounts[pool_name] = (x_username, x_password, x_email, x_email_password)

    return accounts


async def sync_accounts_from_env(
    api: API,
    proxy_map: dict[str, str] | None = None,
) -> list[str]:
    proxy_map = proxy_map or {}
    synced: list[str] = []

    # 1. Cookie-based accounts (existing)
    for username, (auth_token, ct0) in load_accounts_from_env().items():
        cookies = cookies_header(auth_token, ct0)
        proxy = proxy_map.get(username)
        await upsert_cookie_account(api, username, cookies, proxy=proxy)
        synced.append(username)

    # 2. Login-based accounts (new: username/password)
    login_synced = await sync_login_accounts_from_env(api, proxy_map=proxy_map)
    synced.extend(login_synced)

    return synced


async def sync_login_accounts_from_env(
    api: API,
    proxy_map: dict[str, str] | None = None,
) -> list[str]:
    """Add login-based accounts from X_ACCOUNT_<NAME> env vars and run
    login_all() to let twscrape obtain fresh cookies automatically."""
    proxy_map = proxy_map or {}
    synced: list[str] = []
    login_accounts = load_login_accounts_from_env()

    if not login_accounts:
        return synced

    for pool_name, (username, password, email, email_password) in login_accounts.items():
        existing = await api.pool.get_account(username)
        proxy = proxy_map.get(pool_name) or proxy_map.get(username)
        if existing is None:
            await api.pool.add_account(
                username=username,
                password=password,
                email=email,
                email_password=email_password,
                proxy=proxy,
            )
        else:
            # Update credentials if they changed
            existing.password = password
            existing.email = email
            existing.email_password = email_password
            if proxy is not None:
                existing.proxy = proxy
            await api.pool.save(existing)
        synced.append(username)

    # Auto-login all accounts that are not yet active
    if synced:
        await api.pool.login_all()

    return synced


async def upsert_cookie_account(
    api: API,
    username: str,
    cookies: str,
    proxy: str | None = None,
) -> None:
    if parse_cookies is None:
        raise RuntimeError("twscrape is not installed.")

    existing = await api.pool.get_account(username)
    if existing is None:
        await api.pool.add_account(
            username=username,
            password="_",
            email="_",
            email_password="_",
            cookies=cookies,
            proxy=proxy,
        )
        return

    existing.cookies = parse_cookies(cookies)
    if proxy is not None:
        existing.proxy = proxy
    if "ct0" in existing.cookies:
        existing.active = True
    await api.pool.save(existing)


async def set_account_proxy(api: API, username: str, proxy: str | None) -> None:
    account = await api.pool.get_account(username)
    if account is None:
        raise RuntimeError(f"Account '{username}' not found in pool.")
    account.proxy = proxy.strip() if proxy else None
    await api.pool.save(account)


async def sync_account_proxies(
    api: API,
    proxy_map: dict[str, str],
) -> list[tuple[str, str | None]]:
    updated: list[tuple[str, str | None]] = []
    accounts = await api.pool.get_all()
    for account in accounts:
        if account.username not in proxy_map:
            continue
        proxy = proxy_map[account.username]
        if account.proxy != proxy:
            account.proxy = proxy
            await api.pool.save(account)
            updated.append((account.username, proxy))
    return updated


async def list_accounts(api: API) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for account in await api.pool.get_all():
        rows.append(
            {
                "username": account.username,
                "active": account.active,
                "proxy": account.proxy,
                "proxy_display": mask_proxy(account.proxy),
                "error_msg": account.error_msg,
            }
        )
    rows.sort(key=lambda row: row["username"].lower())
    return rows
