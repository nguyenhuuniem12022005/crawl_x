"""Local browser UI for the crawl-X scripts.

Run:
    python -m src.x_crawl_ui

The server only binds to localhost by default and uses the existing CLI modules
under the same Python interpreter. No extra web framework is required.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import posixpath
import re
import subprocess
import sys
import threading
import time
from typing import Any
from urllib.parse import parse_qs, urlparse

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover
    def load_dotenv() -> bool:
        return False

from .sort_x_posts_safe import is_risky_sensitive, load_jsonl, metric, write_jsonl
from .account_pool import (
    DEFAULT_ACCOUNTS_DB,
    cookies_header,
    list_accounts,
    set_account_proxy,
    upsert_cookie_account,
)
from .dedup import DedupDB

try:
    from twscrape import API
except ImportError:  # pragma: no cover
    API = None


ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT / "data"
MAX_LOG_LINES = 1200
ACCOUNT_NAME_RE = re.compile(r"^[A-Za-z0-9_]{1,32}$")
APP_VERSION = "2.0"


def auth_credentials() -> tuple[str, str] | None:
    """Optional Basic Auth for team/LAN use. Set both X_UI_USERNAME and
    X_UI_PASSWORD in .env to require a login before the UI can be used."""
    username = os.getenv("X_UI_USERNAME", "").strip()
    password = os.getenv("X_UI_PASSWORD", "")
    if username and password:
        return username, password
    return None


def timestamp_slug() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S")


def display_path(path: Path) -> str:
    try:
        return path.resolve().relative_to(ROOT).as_posix()
    except ValueError:
        return str(path)


def workspace_path(raw: str, *, must_exist: bool = False) -> Path:
    value = (raw or "").strip()
    if not value:
        raise ValueError("Path is required.")

    path = Path(value)
    if not path.is_absolute():
        path = ROOT / path

    resolved = path.resolve()
    try:
        resolved.relative_to(ROOT)
    except ValueError as exc:
        raise ValueError("Path must stay inside this workspace.") from exc

    if must_exist and not resolved.exists():
        raise ValueError(f"Path does not exist: {display_path(resolved)}")

    return resolved


def int_between(value: Any, name: str, low: int, high: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a number.") from exc
    if number < low or number > high:
        raise ValueError(f"{name} must be between {low} and {high}.")
    return number


def crawl_source(value: Any) -> str:
    source = str(value or "cookie_graphql").strip()
    if source not in {"cookie_graphql", "official_api"}:
        raise ValueError("Invalid crawl source.")
    return source


@dataclass
class Job:
    id: str
    label: str
    command: list[str]
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    status: str = "running"
    returncode: int | None = None
    log: deque[str] = field(default_factory=lambda: deque(maxlen=MAX_LOG_LINES))
    process: subprocess.Popen[str] | None = None

    def snapshot(self, *, include_log: bool = False) -> dict[str, Any]:
        payload = {
            "id": self.id,
            "label": self.label,
            "command": self.command,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "status": self.status,
            "returncode": self.returncode,
            "elapsed_seconds": round((self.finished_at or time.time()) - self.started_at, 1),
        }
        if include_log:
            payload["log"] = "".join(self.log)
        return payload


class AppState:
    def __init__(self) -> None:
        self.jobs: dict[str, Job] = {}
        self.lock = threading.Lock()

    def start_job(self, label: str, command: list[str]) -> Job:
        job_id = f"job_{timestamp_slug()}_{len(self.jobs) + 1}"
        job = Job(id=job_id, label=label, command=command)

        env = os.environ.copy()
        env.setdefault("PYTHONIOENCODING", "utf-8")
        env.setdefault("TWS_LOG_LEVEL", "WARNING")
        env.setdefault("TWS_TELEMETRY", "0")
        env.setdefault("DO_NOT_TRACK", "1")

        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        job.process = subprocess.Popen(
            command,
            cwd=ROOT,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=env,
            creationflags=creationflags,
        )

        with self.lock:
            self.jobs[job.id] = job

        thread = threading.Thread(target=self._watch_job, args=(job,), daemon=True)
        thread.start()
        return job

    def _watch_job(self, job: Job) -> None:
        assert job.process is not None
        assert job.process.stdout is not None

        for line in job.process.stdout:
            with self.lock:
                job.log.append(line)

        returncode = job.process.wait()
        with self.lock:
            job.returncode = returncode
            job.finished_at = time.time()
            if job.status == "stopping":
                job.status = "stopped"
            else:
                job.status = "done" if returncode == 0 else "failed"

    def stop_job(self, job_id: str) -> Job:
        with self.lock:
            job = self.jobs.get(job_id)
            if job is None:
                raise KeyError(job_id)
            process = job.process
            if job.status == "running" and process and process.poll() is None:
                job.status = "stopping"
                process.terminate()
        return job

    def list_jobs(self) -> list[dict[str, Any]]:
        with self.lock:
            jobs = list(self.jobs.values())
            return [job.snapshot() for job in sorted(jobs, key=lambda item: item.started_at, reverse=True)]

    def get_job(self, job_id: str) -> Job:
        with self.lock:
            job = self.jobs.get(job_id)
            if job is None:
                raise KeyError(job_id)
            return job


STATE = AppState()


def python_cmd() -> str:
    return sys.executable


def module_command(module: str, *args: str) -> list[str]:
    return [python_cmd(), "-m", module, *args]


def list_jsonl_files() -> list[dict[str, Any]]:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    rows = []
    for path in sorted(DATA_DIR.glob("*.jsonl"), key=lambda item: item.stat().st_mtime, reverse=True):
        stat = path.stat()
        rows.append(
            {
                "path": display_path(path),
                "name": path.name,
                "size": stat.st_size,
                "modified": datetime.fromtimestamp(stat.st_mtime).isoformat(timespec="seconds"),
            }
        )
    return rows


def summarize_row(row: dict[str, Any]) -> dict[str, Any]:
    author = row.get("author") or {}
    metrics = row.get("public_metrics") or {}
    return {
        "id": row.get("id"),
        "created_at": row.get("created_at"),
        "username": author.get("username") or row.get("username"),
        "likes": metrics.get("like_count"),
        "views": metrics.get("impression_count"),
        "retweets": metrics.get("retweet_count"),
        "replies": metrics.get("reply_count"),
        "url": row.get("url") or row.get("input_url"),
        "text": (row.get("text") or "")[:260],
    }


def preview_jsonl(path: Path, limit: int) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    total = 0
    errors = 0
    skipped_sensitive = 0
    with path.open("r", encoding="utf-8") as file_handle:
        for line in file_handle:
            if not line.strip():
                continue
            total += 1
            try:
                value = json.loads(line)
            except json.JSONDecodeError:
                errors += 1
                continue
            if isinstance(value, dict) and is_risky_sensitive(value):
                skipped_sensitive += 1
                continue
            if isinstance(value, dict) and len(rows) < limit:
                rows.append(summarize_row(value))
    return {
        "path": display_path(path),
        "total_rows": total,
        "preview_rows": rows,
        "errors": errors,
        "skipped_sensitive": skipped_sensitive,
    }


def sort_key(row: dict[str, Any], mode: str) -> tuple[Any, ...]:
    metrics = row.get("public_metrics") or {}
    likes = metric(row, "like_count")
    views = metric(row, "impression_count")
    retweets = metric(row, "retweet_count")
    replies = metric(row, "reply_count")
    quotes = metric(row, "quote_count")
    bookmarks = metric(row, "bookmark_count")
    created_at = row.get("created_at") or ""

    if mode == "views_likes":
        return views, likes, created_at
    if mode == "total":
        return likes + views + retweets + replies + quotes + bookmarks, likes, views, created_at
    if mode == "engagement":
        return likes + retweets + replies + quotes + bookmarks, likes, views, created_at
    if mode == "newest":
        return created_at, likes, views
    if mode == "oldest":
        return created_at, likes, views
    if mode == "retweets":
        return retweets, likes, views, created_at

    # Keep a read of metrics so lint/static tools see this as intentional.
    _ = metrics
    return likes, views, created_at


def sort_jsonl(input_path: Path, output_path: Path, mode: str, limit: int | None) -> dict[str, Any]:
    rows = load_jsonl(input_path)
    safe_rows = [row for row in rows if not is_risky_sensitive(row)]
    reverse = mode != "oldest"
    sorted_rows = sorted(safe_rows, key=lambda item: sort_key(item, mode), reverse=reverse)
    if limit:
        sorted_rows = sorted_rows[:limit]

    count = write_jsonl(sorted_rows, output_path)
    return {
        "input": display_path(input_path),
        "output": display_path(output_path),
        "total_rows": len(rows),
        "written_rows": count,
        "skipped_sensitive": len(rows) - len(safe_rows),
        "mode": mode,
        "preview_rows": [summarize_row(row) for row in sorted_rows[:25]],
    }


async def update_account_proxy(username: str, proxy: str | None) -> dict[str, Any]:
    if API is None:
        raise RuntimeError("Missing dependency: run `pip install -r requirements.txt`.")

    username = username.strip().lower()
    if not username:
        raise ValueError("Username is required.")
    proxy = proxy.strip() if proxy else None

    accounts_db = ROOT / DEFAULT_ACCOUNTS_DB
    if not accounts_db.exists():
        raise ValueError(f"No accounts database yet at {display_path(accounts_db)}.")

    api = API(str(accounts_db))
    await set_account_proxy(api, username, proxy)
    return {"username": username, "proxy": proxy or "(none)"}


async def fetch_accounts_status() -> list[dict[str, Any]]:
    if API is None:
        return []
    accounts_db = ROOT / DEFAULT_ACCOUNTS_DB
    if not accounts_db.exists():
        return []
    api = API(str(accounts_db))
    return await list_accounts(api)


def reset_accounts_db() -> dict[str, Any]:
    path = ROOT / "data" / "accounts.db"
    existed = path.exists()
    if existed:
        path.unlink()
    return {"removed": existed, "path": display_path(path)}


def get_dedup_count() -> int:
    """Return number of tweet IDs stored in seen_ids.db, or 0 if not yet created."""
    try:
        db = DedupDB()
        count = db.count()
        db.close()
        return count
    except Exception:
        return 0


async def save_cookie_account(
    username: str,
    auth_token: str,
    ct0: str,
    proxy: str | None,
) -> dict[str, Any]:
    if API is None:
        raise RuntimeError("Missing dependency: run `pip install -r requirements.txt`.")

    username = username.strip().lower()
    auth_token = auth_token.strip()
    ct0 = ct0.strip()
    proxy = proxy.strip() if proxy else None

    if not ACCOUNT_NAME_RE.fullmatch(username):
        raise ValueError("Username label must use only letters, numbers, or underscore.")
    if not auth_token:
        raise ValueError("auth_token is required.")
    if not ct0:
        raise ValueError("ct0 is required.")

    accounts_db = ROOT / DEFAULT_ACCOUNTS_DB
    accounts_db.parent.mkdir(parents=True, exist_ok=True)
    api = API(str(accounts_db))
    await upsert_cookie_account(
        api,
        username=username,
        cookies=cookies_header(auth_token, ct0),
        proxy=proxy,
    )
    return {
        "username": username,
        "accounts_db": display_path(accounts_db),
        "proxy": "(set)" if proxy else "(none)",
    }


class Handler(BaseHTTPRequestHandler):
    server_version = f"crawl-x-ui/{APP_VERSION}"

    def check_auth(self) -> bool:
        creds = auth_credentials()
        if creds is None:
            return True
        expected_user, expected_pass = creds
        header = self.headers.get("Authorization", "")
        if header.startswith("Basic "):
            try:
                decoded = base64.b64decode(header[6:].strip()).decode("utf-8")
                user, _, password = decoded.partition(":")
            except Exception:
                user, password = "", ""
            if user == expected_user and password == expected_pass:
                return True
        self.send_response(HTTPStatus.UNAUTHORIZED)
        self.send_header("WWW-Authenticate", 'Basic realm="crawl-X Control"')
        self.send_header("Content-Length", "0")
        self.end_headers()
        return False

    def do_GET(self) -> None:  # noqa: N802
        if not self.check_auth():
            return
        parsed = urlparse(self.path)
        try:
            if parsed.path == "/":
                self.send_html(INDEX_HTML)
            elif parsed.path == "/api/files":
                self.send_json({"files": list_jsonl_files()})
            elif parsed.path == "/api/jobs":
                self.send_json({"jobs": STATE.list_jobs()})
            elif parsed.path.startswith("/api/jobs/"):
                job_id = parsed.path.rsplit("/", 1)[-1]
                self.send_json({"job": STATE.get_job(job_id).snapshot(include_log=True)})
            elif parsed.path == "/api/preview":
                query = parse_qs(parsed.query)
                path = workspace_path(query.get("path", [""])[0], must_exist=True)
                limit = int_between(query.get("limit", ["25"])[0], "limit", 1, 200)
                self.send_json(preview_jsonl(path, limit))
            elif parsed.path == "/api/accounts":
                rows = asyncio.run(fetch_accounts_status())
                self.send_json({"accounts": rows})
            elif parsed.path == "/api/dedup-count":
                self.send_json({"count": get_dedup_count()})
            else:
                self.send_error(HTTPStatus.NOT_FOUND)
        except Exception as exc:
            self.send_json({"error": str(exc)}, status=400)

    def do_POST(self) -> None:  # noqa: N802
        if not self.check_auth():
            return
        parsed = urlparse(self.path)
        try:
            data = self.read_json()
            if parsed.path == "/api/crawl-search":
                self.handle_crawl_search(data)
            elif parsed.path == "/api/user-posts":
                self.handle_user_posts(data)
            elif parsed.path == "/api/sort":
                self.handle_sort(data)
            elif parsed.path == "/api/account-action":
                self.handle_account_action(data)
            elif parsed.path == "/api/ollama-score":
                self.handle_ollama_score(data)
            elif parsed.path == "/api/download-media":
                self.handle_download_media(data)
            elif parsed.path.startswith("/api/jobs/") and parsed.path.endswith("/stop"):
                parts = parsed.path.strip("/").split("/")
                job = STATE.stop_job(parts[2])
                self.send_json({"job": job.snapshot(include_log=True)})
            else:
                self.send_error(HTTPStatus.NOT_FOUND)
        except Exception as exc:
            self.send_json({"error": str(exc)}, status=400)

    def log_message(self, format: str, *args: Any) -> None:
        print(f"[ui] {self.address_string()} - {format % args}", file=sys.stderr)

    def read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length).decode("utf-8") if length else "{}"
        data = json.loads(body or "{}")
        if not isinstance(data, dict):
            raise ValueError("JSON body must be an object.")
        return data

    def send_html(self, html: str) -> None:
        body = html.encode("utf-8")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, payload: dict[str, Any], status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def handle_crawl_search(self, data: dict[str, Any]) -> None:
        query = str(data.get("query") or "").strip()
        if not query:
            raise ValueError("Query is required.")
        source = crawl_source(data.get("source"))
        product = str(data.get("product") or "Latest")
        limit = int_between(data.get("limit", 50), "limit", 1, 10000)
        output = data.get("output") or f"data/x_ui_search_{timestamp_slug()}.jsonl"
        output_path = workspace_path(str(output))

        if source == "cookie_graphql":
            if product not in {"Latest", "Top", "Media"}:
                raise ValueError("Invalid product.")
            label = "Cookie search"
            command = module_command(
                "src.x_cookie_scrape",
                "search",
                "--query",
                query,
                "--product",
                product,
                "--limit",
                str(limit),
                "--output",
                str(output_path),
            )
            if data.get("dedup"):
                command.append("--dedup")
        else:
            sort_order = {"Latest": "recency", "Top": "relevancy"}.get(product)
            if not sort_order:
                raise ValueError("Official API search supports only Latest or Top.")
            label = "Official API search"
            command = module_command(
                "src.x_api_official",
                "search",
                "--query",
                query,
                "--sort-order",
                sort_order,
                "--limit",
                str(limit),
                "--output",
                str(output_path),
            )
            if data.get("dedup"):
                command.append("--dedup")

        job = STATE.start_job(label, command)
        self.send_json({"job": job.snapshot(include_log=True), "output": display_path(output_path)})

    def handle_user_posts(self, data: dict[str, Any]) -> None:
        username = str(data.get("username") or "").strip().lstrip("@")
        if not username:
            raise ValueError("Username is required.")
        source = crawl_source(data.get("source"))
        limit = int_between(data.get("limit", 50), "limit", 1, 10000)
        output = data.get("output") or f"data/x_ui_user_{username}_{timestamp_slug()}.jsonl"
        output_path = workspace_path(str(output))

        if source == "cookie_graphql":
            label = "Cookie user posts"
            command = module_command(
                "src.x_cookie_scrape",
                "user-posts",
                "--username",
                username,
                "--limit",
                str(limit),
                "--output",
                str(output_path),
            )
            if data.get("include_replies"):
                command.append("--include-replies")
            if data.get("dedup"):
                command.append("--dedup")
        else:
            label = "Official API user posts"
            command = module_command(
                "src.x_api_official",
                "user-posts",
                "--username",
                username,
                "--limit",
                str(limit),
                "--output",
                str(output_path),
            )
            if not data.get("include_replies"):
                command.extend(["--exclude", "replies"])
            if data.get("dedup"):
                command.append("--dedup")

        job = STATE.start_job(label, command)
        self.send_json({"job": job.snapshot(include_log=True), "output": display_path(output_path)})

    def handle_sort(self, data: dict[str, Any]) -> None:
        input_path = workspace_path(str(data.get("input") or ""), must_exist=True)
        output = data.get("output") or f"data/{input_path.stem}_safe_sorted.jsonl"
        output_path = workspace_path(str(output))
        mode = str(data.get("mode") or "likes_views")
        if mode not in {"likes_views", "views_likes", "total", "engagement", "newest", "oldest", "retweets", "ai_score"}:
            raise ValueError("Invalid sort mode.")
        limit_value = data.get("limit")
        limit = None
        if limit_value not in (None, "", 0, "0"):
            limit = int_between(limit_value, "limit", 1, 100000)

        result = sort_jsonl(input_path, output_path, mode, limit)
        self.send_json({"result": result})

    def handle_ollama_score(self, data: dict[str, Any]) -> None:
        input_path = workspace_path(str(data.get("input") or ""), must_exist=True)
        output = data.get("output") or f"data/{input_path.stem}_scored.jsonl"
        output_path = workspace_path(str(output))
        model = str(data.get("model") or os.getenv("OLLAMA_MODEL", "llama3")).strip()
        topic = str(data.get("topic") or "interesting content").strip()
        concurrency = int_between(data.get("concurrency", 3), "concurrency", 1, 20)
        base_url = str(data.get("base_url") or os.getenv("OLLAMA_BASE_URL", "http://localhost:11434")).rstrip("/")

        label = f"Ollama score ({model})"
        command = module_command(
            "src.x_ollama_score",
            "--input", str(input_path),
            "--output", str(output_path),
            "--model", model,
            "--topic", topic,
            "--concurrency", str(concurrency),
            "--base-url", base_url,
        )
        job = STATE.start_job(label, command)
        self.send_json({"job": job.snapshot(include_log=True), "output": display_path(output_path)})

    def handle_download_media(self, data: dict[str, Any]) -> None:
        input_path = workspace_path(str(data.get("input") or ""), must_exist=True)
        concurrency = int_between(data.get("concurrency", 4), "concurrency", 1, 20)
        media_dir = workspace_path(str(data.get("media_dir") or "data/media"))

        label = f"Download media: {input_path.name}"
        command = module_command(
            "src.x_media_download",
            "--input", str(input_path),
            "--media-dir", str(media_dir),
            "--concurrency", str(concurrency),
        )
        job = STATE.start_job(label, command)
        self.send_json({"job": job.snapshot(include_log=True)})

    def handle_account_action(self, data: dict[str, Any]) -> None:
        action = str(data.get("action") or "")
        if action == "set_proxy":
            result = asyncio.run(
                update_account_proxy(
                    username=str(data.get("username") or ""),
                    proxy=str(data.get("proxy") or "").strip() or None,
                )
            )
            self.send_json({"result": result})
            return
        if action == "add_cookie":
            result = asyncio.run(
                save_cookie_account(
                    username=str(data.get("username") or ""),
                    auth_token=str(data.get("auth_token") or ""),
                    ct0=str(data.get("ct0") or ""),
                    proxy=str(data.get("proxy") or "").strip() or None,
                )
            )
            self.send_json({"result": result})
            return
        if action == "list":
            job = STATE.start_job("List accounts", module_command("src.x_cookie_scrape", "list-accounts"))
            self.send_json({"job": job.snapshot(include_log=True)})
            return
        if action == "setup":
            job = STATE.start_job("Setup cookies", module_command("src.x_cookie_scrape", "setup-cookies"))
            self.send_json({"job": job.snapshot(include_log=True)})
            return
        if action == "reset":
            self.send_json({"result": reset_accounts_db()})
            return
        if action == "reset_setup":
            reset_accounts_db()
            job = STATE.start_job("Reset DB and setup cookies", module_command("src.x_cookie_scrape", "setup-cookies"))
            self.send_json({"job": job.snapshot(include_log=True)})
            return
        raise ValueError("Unknown account action.")


INDEX_HTML = r"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>crawl-X Control</title>
  <style>
    :root {
      color-scheme: light;
      --bg: #f4f6fb;
      --surface: #ffffff;
      --line: #e2e6ef;
      --text: #1a2233;
      --muted: #6b7488;
      --blue: #4f46e5;
      --blue-ink: #4338ca;
      --green: #15803d;
      --green-soft: #ecfdf3;
      --red: #b91c1c;
      --red-soft: #fef2f2;
      --amber: #b45309;
      --ink: #0f172a;
      --soft: #eef1f8;
      --sidebar-bg: #101828;
      --sidebar-bg-soft: #1c2436;
      --sidebar-text: #cbd2e1;
      --sidebar-text-dim: #7d8699;
      --sidebar-line: #263047;
      --radius: 10px;
      --shadow-sm: 0 1px 2px rgba(16, 24, 40, .06);
    }

    * { box-sizing: border-box; }
    body {
      margin: 0;
      background: var(--bg);
      color: var(--text);
      font: 14px/1.5 "Segoe UI", Inter, system-ui, sans-serif;
      letter-spacing: 0;
    }

    header {
      min-height: 58px;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      padding: 10px 22px;
      background: var(--surface);
      border-bottom: 1px solid var(--line);
      flex-wrap: wrap;
    }

    .brand {
      display: flex;
      align-items: center;
      gap: 10px;
    }

    .brand-mark {
      width: 32px;
      height: 32px;
      border-radius: 8px;
      background: linear-gradient(135deg, var(--blue), #7c3aed);
      color: #fff;
      display: flex;
      align-items: center;
      justify-content: center;
      font-weight: 800;
      font-size: 14px;
      flex-shrink: 0;
    }

    .header-flow {
      color: var(--muted);
      font-size: 12px;
      margin-top: 3px;
    }

    .header-flow strong {
      color: var(--ink);
    }

    h1 {
      margin: 0;
      font-size: 17px;
      font-weight: 700;
      letter-spacing: -.01em;
    }

    .shell {
      display: grid;
      grid-template-columns: 232px minmax(0, 1fr) 380px;
      min-height: calc(100vh - 58px);
    }

    nav {
      background: var(--sidebar-bg);
      border-right: 1px solid var(--sidebar-line);
      padding: 16px 12px;
      display: flex;
      flex-direction: column;
      gap: 2px;
    }

    .nav-label {
      color: var(--sidebar-text-dim);
      font-size: 11px;
      font-weight: 700;
      text-transform: uppercase;
      letter-spacing: .06em;
      padding: 10px 10px 6px;
    }

    nav button {
      width: 100%;
      display: flex;
      align-items: center;
      gap: 10px;
      justify-content: flex-start;
      margin-bottom: 2px;
      background: transparent;
      color: var(--sidebar-text);
      border: 1px solid transparent;
      border-radius: 8px;
      padding: 9px 10px;
      font-weight: 500;
    }

    nav button:hover {
      background: var(--sidebar-bg-soft);
      color: #fff;
    }

    nav button.active {
      background: var(--blue);
      border-color: var(--blue);
      color: #fff;
      font-weight: 600;
    }

    nav button .nav-icon {
      font-size: 15px;
      width: 18px;
      text-align: center;
      flex-shrink: 0;
    }

    main {
      padding: 20px;
      overflow: auto;
    }

    aside {
      background: var(--surface);
      border-left: 1px solid var(--line);
      display: grid;
      grid-template-rows: auto auto minmax(0, 1fr);
      min-width: 0;
    }

    .aside-head {
      padding: 14px;
      border-bottom: 1px solid var(--line);
      display: flex;
      gap: 8px;
      align-items: center;
      justify-content: space-between;
    }

    .tab { display: none; }
    .tab.active { display: block; }

    .grid {
      display: grid;
      grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: 14px;
    }

    .panel {
      background: var(--surface);
      border: 1px solid var(--line);
      border-radius: var(--radius);
      padding: 16px;
      box-shadow: var(--shadow-sm);
    }

    .panel h2 {
      margin: 0 0 12px;
      font-size: 15px;
      display: flex;
      align-items: center;
      gap: 8px;
    }

    .page-head {
      margin-bottom: 16px;
    }

    .page-head h1 {
      font-size: 20px;
      margin: 0 0 4px;
    }

    .page-head p {
      margin: 0;
      color: var(--muted);
      font-size: 13px;
    }

    .stat-grid {
      display: grid;
      grid-template-columns: repeat(4, minmax(0, 1fr));
      gap: 14px;
      margin-bottom: 16px;
    }

    .stat-card {
      background: var(--surface);
      border: 1px solid var(--line);
      border-radius: var(--radius);
      padding: 14px 16px;
      box-shadow: var(--shadow-sm);
    }

    .stat-card .stat-label {
      color: var(--muted);
      font-size: 12px;
      font-weight: 600;
      text-transform: uppercase;
      letter-spacing: .04em;
    }

    .stat-card .stat-value {
      font-size: 26px;
      font-weight: 800;
      color: var(--ink);
      margin-top: 6px;
      display: flex;
      align-items: baseline;
      gap: 6px;
    }

    .stat-card .stat-value small {
      font-size: 13px;
      font-weight: 600;
      color: var(--muted);
    }

    .stat-card.warn .stat-value { color: var(--red); }
    .stat-card.good .stat-value { color: var(--green); }

    @media (max-width: 1100px) {
      .stat-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    }

    label {
      display: block;
      margin: 10px 0 5px;
      color: var(--muted);
      font-size: 12px;
      font-weight: 600;
    }

    input, textarea, select {
      width: 100%;
      border: 1px solid var(--line);
      border-radius: 6px;
      background: #fff;
      color: var(--text);
      min-height: 34px;
      padding: 7px 9px;
      font: inherit;
      letter-spacing: 0;
    }

    textarea {
      min-height: 92px;
      resize: vertical;
    }

    .row {
      display: grid;
      grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: 10px;
    }

    .actions {
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
      margin-top: 12px;
    }

    button {
      min-height: 34px;
      border: 1px solid var(--line);
      background: #fff;
      border-radius: 7px;
      padding: 7px 12px;
      cursor: pointer;
      color: var(--ink);
      font: inherit;
      font-weight: 600;
      transition: filter .1s ease;
    }

    button:hover { filter: brightness(0.97); }

    button.primary {
      background: var(--blue);
      border-color: var(--blue);
      color: #fff;
    }

    button.primary:hover { background: var(--blue-ink); border-color: var(--blue-ink); }

    button.good {
      background: var(--green);
      border-color: var(--green);
      color: #fff;
    }

    button.danger {
      background: var(--red-soft);
      border-color: #fecaca;
      color: var(--red);
    }

    button:disabled {
      opacity: .55;
      cursor: not-allowed;
    }

    .hint {
      color: var(--muted);
      font-size: 12px;
      margin-top: 8px;
    }

    .status {
      min-height: 24px;
      margin-top: 10px;
      color: var(--muted);
      white-space: pre-wrap;
    }

    .jobs {
      overflow: auto;
      border-bottom: 1px solid var(--line);
      max-height: 240px;
    }

    .job {
      padding: 10px 14px;
      border-bottom: 1px solid var(--line);
      cursor: pointer;
    }

    .job.selected {
      background: var(--soft);
    }

    .job-title {
      font-weight: 700;
      display: flex;
      justify-content: space-between;
      gap: 8px;
    }

    .job-meta {
      color: var(--muted);
      font-size: 12px;
      margin-top: 3px;
    }

    pre {
      margin: 0;
      padding: 12px;
      white-space: pre-wrap;
      overflow: auto;
      min-height: 260px;
      max-height: calc(100vh - 360px);
      font: 12px/1.45 Consolas, "Cascadia Mono", monospace;
      color: #111827;
      background: #fbfdff;
    }

    table {
      width: 100%;
      border-collapse: collapse;
      background: var(--surface);
      border: 1px solid var(--line);
      border-radius: var(--radius);
      overflow: hidden;
      box-shadow: var(--shadow-sm);
    }

    th, td {
      border-bottom: 1px solid var(--line);
      padding: 8px;
      text-align: left;
      vertical-align: top;
      font-size: 12px;
    }

    th {
      color: var(--muted);
      background: #f8fafc;
      font-weight: 700;
    }

    .text-cell {
      max-width: 420px;
      word-break: break-word;
    }

    .pill {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      border: 1px solid var(--line);
      border-radius: 999px;
      padding: 4px 10px;
      font-size: 12px;
      color: var(--muted);
      background: #fff;
    }

    .pill-dot {
      width: 7px;
      height: 7px;
      border-radius: 999px;
      background: var(--green);
      flex-shrink: 0;
    }

    .pill.warn .pill-dot { background: var(--amber); }

    .checkbox {
      display: flex;
      align-items: center;
      gap: 8px;
      margin-top: 12px;
      color: var(--text);
      font-size: 13px;
    }

    .checkbox input {
      width: 16px;
      height: 16px;
      min-height: 16px;
    }

    .job-error {
      background: #fff1f0;
      border-bottom: 1px solid #ffccc7;
      color: #a8071a;
      padding: 10px 14px;
      font-size: 12.5px;
      white-space: pre-wrap;
      max-height: 160px;
      overflow: auto;
    }

    .status-running { color: var(--blue); font-weight: 700; }
    .status-done { color: var(--green); font-weight: 700; }
    .status-failed { color: var(--red); font-weight: 700; }
    .status-stopped, .status-stopping { color: var(--muted); font-weight: 700; }

    .ok-text { color: var(--green); font-weight: 600; }
    .warn-text { color: var(--red); font-weight: 600; }

    .proxy-edit-row {
      display: flex;
      gap: 6px;
      align-items: center;
      min-width: 240px;
    }

    .proxy-edit-row input {
      min-height: 28px;
      padding: 4px 7px;
      font-size: 12px;
    }

    .proxy-edit-row button {
      min-height: 28px;
      padding: 4px 10px;
      font-size: 12px;
      white-space: nowrap;
    }

    code {
      background: var(--soft);
      border-radius: 4px;
      padding: 1px 5px;
      font-size: 12px;
    }

    @media (max-width: 1100px) {
      .shell {
        grid-template-columns: 180px minmax(0, 1fr);
      }
      aside {
        grid-column: 1 / -1;
        border-left: 0;
        border-top: 1px solid var(--line);
      }
      .grid {
        grid-template-columns: 1fr;
      }
    }

    @media (max-width: 720px) {
      header {
        height: auto;
        align-items: flex-start;
        flex-direction: column;
        gap: 6px;
        padding: 12px;
      }
      .shell {
        grid-template-columns: 1fr;
      }
      nav {
        display: flex;
        overflow-x: auto;
        border-right: 0;
        border-bottom: 1px solid var(--line);
      }
      nav button {
        width: auto;
        white-space: nowrap;
      }
      .row {
        grid-template-columns: 1fr;
      }
    }
  </style>
</head>
<body>
  <header>
    <div class="brand">
      <div class="brand-mark">X</div>
      <div>
        <h1>crawl-X Control</h1>
        <div class="header-flow">Thứ tự dùng: <strong>Tài khoản &amp; Proxy</strong> → <strong>Crawl</strong> → <strong>Files</strong> → <strong>Sort</strong></div>
      </div>
    </div>
    <span class="pill" id="serverPill"><span class="pill-dot"></span><span id="serverPillText">Đang kết nối…</span></span>
  </header>
  <div class="shell">
    <nav>
      <div class="nav-label">Tổng quan</div>
      <button class="active" data-tab="dashboard"><span class="nav-icon">&#9776;</span>Dashboard</button>
      <div class="nav-label">Quy trình</div>
      <button data-tab="accounts"><span class="nav-icon">&#128100;</span>1. Tài khoản &amp; Proxy</button>
      <button data-tab="crawl"><span class="nav-icon">&#128269;</span>2. Crawl (tìm bài)</button>
      <button data-tab="files"><span class="nav-icon">&#128193;</span>3. Files (xem)</button>
      <button data-tab="sort"><span class="nav-icon">&#8645;</span>4. Sort (sắp xếp)</button>
      <button data-tab="ai-score"><span class="nav-icon">&#129302;</span>5. AI Score (Ollama)</button>
    </nav>
    <main>
      <section id="dashboard" class="tab active">
        <div class="page-head">
          <h1>Tổng quan hệ thống</h1>
          <p>Trạng thái account, job và dữ liệu đã crawl — cập nhật khi mở tab này.</p>
        </div>
        <div class="stat-grid">
          <div class="stat-card good" id="statAccountsActive">
            <div class="stat-label">Account hoạt động</div>
            <div class="stat-value">–</div>
          </div>
          <div class="stat-card warn" id="statAccountsInactive">
            <div class="stat-label">Account lỗi / hết hạn</div>
            <div class="stat-value">–</div>
          </div>
          <div class="stat-card" id="statJobsRunning">
            <div class="stat-label">Job đang chạy</div>
            <div class="stat-value">–</div>
          </div>
          <div class="stat-card" id="statFiles">
            <div class="stat-label">File JSONL đã crawl</div>
            <div class="stat-value">–</div>
          </div>
          <div class="stat-card" id="statDedup">
            <div class="stat-label">ID đã dedup (seen_ids.db)</div>
            <div class="stat-value">–</div>
          </div>
        </div>
        <div class="grid">
          <div class="panel">
            <h2>Thao tác nhanh</h2>
            <div class="hint">Các lối tắt hay dùng nhất, không cần chuyển tab thủ công.</div>
            <div class="actions">
              <button class="primary" id="dashGoCrawl">Bắt đầu Crawl</button>
              <button id="dashGoAccounts">Kiểm tra tài khoản / proxy</button>
              <button id="dashGoFiles">Xem file đã crawl</button>
              <button id="dashRefresh">Làm mới số liệu</button>
            </div>
          </div>
          <div class="panel">
            <h2>Account trong pool</h2>
            <div class="hint">Xem nhanh account nào còn dùng được. Chi tiết đầy đủ ở tab "1. Tài khoản &amp; Proxy".</div>
            <div id="dashAccountsTable"><div class="hint">Đang tải…</div></div>
          </div>
        </div>
        <div class="panel" style="margin-top:14px">
          <h2>Job gần đây</h2>
          <div id="dashRecentJobs"><div class="hint">Đang tải…</div></div>
        </div>
      </section>

      <section id="crawl" class="tab">
        <div class="grid">
          <div class="panel">
            <h2>Search</h2>
            <div class="hint">Điền từ khóa/câu tìm kiếm vào ô <strong>Query</strong> bên dưới (đây là nơi nhập nội dung muốn crawl, ví dụ hot trend). Kết quả sẽ ghi ra file JSONL ở ô <strong>Output JSONL</strong>.</div>
            <label for="searchSource">Source</label>
            <select id="searchSource">
              <option value="cookie_graphql" selected>Cookie GraphQL</option>
              <option value="official_api">Official X API</option>
            </select>
            <label for="searchQuery">Query</label>
            <textarea id="searchQuery">(AI OR tech OR startup OR programming OR software) lang:en min_faves:50</textarea>
            <div class="row">
              <div>
                <label for="searchProduct">Mode</label>
                <select id="searchProduct">
                  <option>Latest</option>
                  <option selected>Top</option>
                  <option>Media</option>
                </select>
              </div>
              <div>
                <label for="searchLimit">Limit</label>
                <input id="searchLimit" type="number" min="1" max="10000" value="50">
              </div>
            </div>
            <label for="searchOutput">Output JSONL</label>
            <input id="searchOutput" value="data/x_ui_search.jsonl">
            <label class="checkbox">
              <input id="searchDedup" type="checkbox" checked>
              Bỏ qua tweet đã crawl (Dedup)
            </label>
            <div class="actions">
              <button class="primary" id="runSearch">Run search</button>
              <button id="quickViVideo">Fill video VI query</button>
              <button id="goCheckAccounts">Kiểm tra tài khoản / proxy</button>
            </div>
            <div class="hint">Search writes streaming JSONL, so rows appear while the job is still running.</div>
            <div class="hint" id="searchSourceHint">Cookie GraphQL supports Latest, Top, and Media. Official X API supports Latest and Top.</div>
          </div>

          <div class="panel">
            <h2>User Timeline</h2>
            <div class="hint">Lấy bài đăng của một tài khoản X cụ thể theo username (không cần dấu @).</div>
            <label for="userSource">Source</label>
            <select id="userSource">
              <option value="cookie_graphql" selected>Cookie GraphQL</option>
              <option value="official_api">Official X API</option>
            </select>
            <label for="userName">Username</label>
            <input id="userName" placeholder="XDevelopers">
            <div class="row">
              <div>
                <label for="userLimit">Limit</label>
                <input id="userLimit" type="number" min="1" max="10000" value="100">
              </div>
              <div>
                <label for="userOutput">Output JSONL</label>
                <input id="userOutput" value="data/x_ui_user_posts.jsonl">
              </div>
            </div>
            <label class="checkbox">
              <input id="includeReplies" type="checkbox">
              Include replies
            </label>
            <label class="checkbox">
              <input id="userDedup" type="checkbox" checked>
              Bỏ qua tweet đã crawl (Dedup)
            </label>
            <div class="actions">
              <button class="primary" id="runUserPosts">Run user posts</button>
            </div>
            <div class="hint" id="userSourceHint">Official X API uses your Bearer token from `X_BEARER_TOKEN`.</div>
          </div>
        </div>
        <div id="crawlStatus" class="status"></div>
        <div class="hint">Nếu job chạy mãi không xong hoặc báo lỗi 401 / "No account available": mở tab <strong>1. Tài khoản &amp; Proxy</strong> để kiểm tra cookie/proxy — lỗi cụ thể cũng hiện ở khung đỏ trong "Nhật ký thao tác" bên phải.</div>
      </section>

      <section id="sort" class="tab">
        <div class="panel">
          <h2>Sort JSONL</h2>
          <div class="hint">Chọn file JSONL đã crawl ở ô <strong>Input file</strong> (gõ đường dẫn hoặc chọn từ danh sách gợi ý), chọn cách sắp xếp ở <strong>Order</strong>, rồi bấm <strong>Sort file</strong>. Kết quả ghi ra <strong>Output file</strong>.</div>
          <div class="row">
            <div>
              <label for="sortInput">Input file</label>
              <input id="sortInput" list="jsonlFiles" value="data/x_video_hot_vi.jsonl">
            </div>
            <div>
              <label for="sortOutput">Output file</label>
              <input id="sortOutput" value="data/x_video_hot_vi_safe_sorted.jsonl">
            </div>
          </div>
          <div class="row">
            <div>
              <label for="sortMode">Order</label>
              <select id="sortMode">
                <option value="likes_views">Likes, then views</option>
                <option value="views_likes">Views, then likes</option>
                <option value="total">Total likes + views + engagement</option>
                <option value="engagement">Engagement only</option>
                <option value="retweets">Retweets, then likes</option>
                <option value="newest">Newest first</option>
                <option value="oldest">Oldest first</option>
                <option value="ai_score">AI Score (Ollama)</option>
              </select>
            </div>
            <div>
              <label for="sortLimit">Keep top N</label>
              <input id="sortLimit" type="number" min="0" max="100000" value="0">
            </div>
          </div>
          <div class="hint">Safe sort always skips rows marked sensitive or age-risk before ranking.</div>
          <div class="actions">
            <button class="good" id="runSort">Sort file</button>
            <button id="previewSortOutput">Preview output</button>
          </div>
        </div>
        <div id="sortStatus" class="status"></div>
        <div id="sortPreview"></div>
      </section>

      <section id="accounts" class="tab">
        <div class="grid">
          <div class="panel">
            <h2>Account Pool</h2>
            <div class="hint">Bấm <strong>List accounts</strong> để xem tài khoản nào còn dùng được, tài khoản nào bị lỗi cookie (401) hoặc thiếu proxy — kết quả hiện ở bảng "Trạng thái Account &amp; Proxy" bên dưới và trong nhật ký job bên phải.</div>
            <div class="actions">
              <button class="primary" id="listAccounts">List accounts</button>
              <button id="setupCookies">Setup cookies (sync tu .env)</button>
              <button class="danger" id="resetSetup">Reset DB and setup</button>
            </div>
            <div class="hint">Dùng "Reset DB and setup" khi vừa đổi cookie/proxy trong `.env` mà job cứ chờ mãi ở "No account available".</div>
          </div>

          <div class="panel">
            <h2>Trạng thái Account &amp; Proxy</h2>
            <div class="hint">Bảng này tự cập nhật sau khi bạn bấm "List accounts" / "Setup cookies" / "Reset DB and setup" ở panel bên cạnh. Account nào bị lỗi proxy/timeout: sửa thẳng ô <strong>Sửa proxy</strong> rồi bấm <strong>Lưu</strong> — không cần nhập lại cookie.</div>
            <div id="accountsTable"><div class="hint">Chưa có dữ liệu. Bấm "List accounts" để tải.</div></div>
          </div>

          <div class="panel">
            <h2>Add Cookie Account</h2>
            <div class="hint">Thêm hoặc cập nhật 1 account: điền tên account (label), <strong>auth_token</strong> + <strong>ct0</strong> lấy từ trình duyệt (F12 → Application → Cookies → x.com), và proxy riêng cho account này ở ô <strong>Proxy</strong> (bỏ trống nếu không dùng proxy).</div>
            <div class="row">
              <div>
                <label for="cookieUsername">Account label</label>
                <input id="cookieUsername" placeholder="main">
              </div>
              <div>
                <label for="cookieProxy">Proxy</label>
                <input id="cookieProxy" placeholder="http://user:pass@host:port">
              </div>
            </div>
            <label for="cookieAuthToken">auth_token</label>
            <input id="cookieAuthToken" type="password" autocomplete="off">
            <label for="cookieCt0">ct0</label>
            <input id="cookieCt0" type="password" autocomplete="off">
            <div class="actions">
              <button class="primary" id="saveCookieAccount">Save cookie account</button>
              <button id="clearCookieForm">Clear</button>
            </div>
            <div class="hint">Values are saved to `data/accounts.db`, not printed in job logs.</div>
          </div>
          <div class="panel">
            <h2>Proxy Reminder</h2>
            <div class="hint">Proxy được gắn theo từng account (1 account = 1 proxy): điền ở ô Proxy khi thêm account, hoặc qua biến <code>X_PROXY_&lt;TEN_ACC&gt;</code> trong <code>.env</code>.</div>
            <div class="hint">Nếu không dùng proxy, giữ <code>data/account_proxies.json</code> là <code>{}</code> trước khi reset account DB.</div>
            <div class="hint">Proxy chết/timeout là nguyên nhân phổ biến khiến crawl chạy rất lâu hoặc bị treo — kiểm tra bảng trạng thái bên cạnh và khung lỗi trong Nhật ký thao tác nếu nghi ngờ.</div>
          </div>
        </div>
        <div id="accountStatus" class="status"></div>
      </section>

      <section id="files" class="tab">
        <div class="panel">
          <h2>Preview JSONL</h2>
          <div class="hint">Xem nhanh nội dung 1 file JSONL đã crawl: chọn file ở ô <strong>File</strong> (gõ đường dẫn hoặc chọn từ danh sách gợi ý bên dưới), rồi bấm <strong>Preview</strong>.</div>
          <div class="row">
            <div>
              <label for="previewInput">File</label>
              <input id="previewInput" list="jsonlFiles" value="data/x_video_hot_vi.jsonl">
            </div>
            <div>
              <label for="previewLimit">Rows</label>
              <input id="previewLimit" type="number" min="1" max="200" value="25">
            </div>
          </div>
          <div class="actions">
            <button id="refreshFiles">Refresh files</button>
            <button class="primary" id="previewFile">Preview</button>
          </div>
          <div style="margin-top:14px;border-top:1px solid var(--line);padding-top:14px">
            <div class="hint"><strong>Tải media từ file này</strong> — ảnh, GIF, video sẽ lưu vào <code>data/media/&lt;tweet_id&gt;/</code>.</div>
            <div class="row" style="margin-top:8px">
              <div>
                <label for="mediaConcurrency">Song song</label>
                <input id="mediaConcurrency" type="number" min="1" max="20" value="4" style="max-width:80px">
              </div>
            </div>
            <div class="actions">
              <button id="downloadMedia">&#128247; Tải media</button>
            </div>
          </div>
        </div>
        <div id="fileStatus" class="status"></div>
        <div id="filePreview"></div>
      </section>

      <section id="ai-score" class="tab">
        <div class="panel">
          <h2>&#129302; AI Score — Ollama</h2>
          <div class="hint">Chấm điểm từng bài trong file JSONL bằng model Ollama local. Kết quả ghi thêm field <code>ai_score</code> (0–1) và <code>ai_reason</code> vào từng dòng.</div>
          <div class="hint">Yêu cầu: Ollama đang chạy tại <code>http://localhost:11434</code> và đã pull model (vd: <code>ollama pull llama3</code>).</div>
          <div class="row">
            <div>
              <label for="scoreInput">Input JSONL</label>
              <input id="scoreInput" list="jsonlFiles" value="data/x_ui_search.jsonl">
            </div>
            <div>
              <label for="scoreOutput">Output JSONL</label>
              <input id="scoreOutput" value="data/x_ui_search_scored.jsonl">
            </div>
          </div>
          <div class="row">
            <div>
              <label for="scoreModel">Ollama model</label>
              <input id="scoreModel" value="llama3" placeholder="llama3">
            </div>
            <div>
              <label for="scoreConcurrency">Song song</label>
              <input id="scoreConcurrency" type="number" min="1" max="20" value="3">
            </div>
          </div>
          <label for="scoreTopic">Topic / chủ đề tham chiếu</label>
          <input id="scoreTopic" value="AI tools and technology" placeholder="AI tools, crypto, sports...">
          <label for="scoreBaseUrl">Ollama URL</label>
          <input id="scoreBaseUrl" value="http://localhost:11434">
          <div class="actions">
            <button class="primary" id="runScore">&#129302; Chấm điểm bằng AI</button>
          </div>
          <div id="scoreStatus" class="status"></div>
        </div>
      </section>

      <datalist id="jsonlFiles"></datalist>
    </main>
    <aside>
      <div>
        <div class="aside-head">
          <strong>Nhật ký thao tác (Jobs)</strong>
          <div class="actions" style="margin:0">
            <button id="refreshJobs">Refresh</button>
            <button class="danger" id="stopJob">Stop</button>
          </div>
        </div>
        <div id="jobs" class="jobs"></div>
      </div>
      <div id="jobError" class="job-error" style="display:none"></div>
      <pre id="jobLog">Chưa chọn job nào. Chạy Crawl/Sort/Account action rồi bấm vào job trong danh sách bên trên để xem log chi tiết.</pre>
    </aside>
  </div>
  <script>
    const state = { selectedJob: null, files: [] };

    function byId(id) { return document.getElementById(id); }

    async function api(path, options = {}) {
      const response = await fetch(path, {
        headers: { "Content-Type": "application/json" },
        ...options
      });
      const data = await response.json();
      if (!response.ok || data.error) throw new Error(data.error || response.statusText);
      return data;
    }

    function post(path, body) {
      return api(path, { method: "POST", body: JSON.stringify(body) });
    }

    function setStatus(id, value) {
      byId(id).textContent = typeof value === "string" ? value : JSON.stringify(value, null, 2);
    }

    function switchTab(name) {
      document.querySelectorAll("nav button").forEach(btn => btn.classList.toggle("active", btn.dataset.tab === name));
      document.querySelectorAll(".tab").forEach(tab => tab.classList.toggle("active", tab.id === name));
      if (name === "dashboard") loadDashboard().catch(() => {});
    }

    async function loadFiles() {
      const data = await api("/api/files");
      state.files = data.files;
      const list = byId("jsonlFiles");
      list.innerHTML = "";
      for (const file of data.files) {
        const option = document.createElement("option");
        option.value = file.path;
        option.label = `${file.name} (${Math.round(file.size / 1024)} KB)`;
        list.appendChild(option);
      }
      return data.files;
    }

    async function loadJobs() {
      const data = await api("/api/jobs");
      const box = byId("jobs");
      box.innerHTML = "";
      if (!data.jobs.length) {
        box.innerHTML = '<div class="job"><div class="job-meta">No jobs yet.</div></div>';
        return;
      }
      for (const job of data.jobs) {
        const item = document.createElement("div");
        item.className = "job" + (job.id === state.selectedJob ? " selected" : "");
        item.innerHTML = `
          <div class="job-title"><span>${escapeHtml(job.label)}</span><span class="status-${job.status}">${escapeHtml(job.status)}</span></div>
          <div class="job-meta">${escapeHtml(job.id)} · ${job.elapsed_seconds}s</div>
        `;
        item.onclick = () => selectJob(job.id);
        box.appendChild(item);
      }
    }

    async function selectJob(id) {
      state.selectedJob = id;
      const data = await api(`/api/jobs/${id}`);
      const pre = byId("jobLog");
      pre.textContent = [
        `$ ${data.job.command.map(shellEscape).join(" ")}`,
        "",
        data.job.log || ""
      ].join("\n");
      pre.scrollTop = pre.scrollHeight;

      const errBox = byId("jobError");
      const summary = extractErrorSummary(data.job);
      if (summary) {
        errBox.textContent = `⚠ Job "${data.job.label}" (${data.job.status}) có thể đang lỗi:\n${summary}`;
        errBox.style.display = "block";
      } else {
        errBox.style.display = "none";
      }

      if (["List accounts", "Setup cookies", "Reset DB and setup cookies"].includes(data.job.label)) {
        refreshAccountsTab().catch(() => renderAccountsTable(data.job.log));
      }

      await loadJobs();
    }

    function extractErrorSummary(job) {
      const log = job.log || "";
      const lines = log.split("\n");
      const markers = [
        /error/i, /traceback/i, /could not authenticate/i, /no account available/i,
        /timed out/i, /timeout/i, /connecterror/i, /connect_error/i, /missing cookies/i,
        /exception/i, /refused/i
      ];
      const hits = lines.filter(line => line.trim() && markers.some(re => re.test(line)));
      if (hits.length) return hits.slice(-6).join("\n");
      if (job.status === "failed") return "Job thất bại nhưng không tìm thấy dòng lỗi rõ ràng. Xem log đầy đủ bên dưới.";
      return "";
    }

    function renderAccountsTable(logText) {
      const lines = (logText || "").split("\n");
      const rows = [];
      let current = null;
      for (const raw of lines) {
        const line = raw.replace(/\r$/, "");
        const m = line.match(/^([A-Za-z0-9_]+)\t(active|inactive)\tproxy=(.*)$/);
        if (m) {
          current = { username: m[1], status: m[2], proxy: m[3], error: "" };
          rows.push(current);
          continue;
        }
        const errM = line.match(/^\s+error:\s*(.*)$/);
        if (errM && current) current.error = errM[1];
      }
      renderAccountsRows("accountsTable", rows);
    }

    function renderAccountsRows(containerId, rows, options = {}) {
      const box = byId(containerId);
      if (!box) return;
      if (!rows.length) {
        box.innerHTML = '<div class="hint">Chưa có account nào trong pool.</div>';
        return;
      }
      const editable = !!options.editable;
      box.innerHTML = `
        <table>
          <thead>
            <tr>
              <th>Account</th><th>Trạng thái</th><th>Proxy</th><th>Lỗi</th>${editable ? "<th>Sửa proxy</th>" : ""}
            </tr>
          </thead>
          <tbody>
            ${rows.map(r => `
              <tr>
                <td>${escapeHtml(r.username)}</td>
                <td class="${r.status === "active" && !r.error ? "ok-text" : "warn-text"}">${escapeHtml(r.status)}</td>
                <td>${editable ? "" : escapeHtml(r.proxy)}</td>
                <td class="warn-text">${escapeHtml(r.error)}</td>
                ${editable ? `
                <td>
                  <div class="proxy-edit-row">
                    <input class="proxy-edit-input" data-username="${escapeAttr(r.username)}" value="${escapeAttr(r.rawProxy || "")}" placeholder="http://user:pass@host:port">
                    <button class="proxy-save-btn" data-username="${escapeAttr(r.username)}">Lưu</button>
                  </div>
                </td>` : ""}
              </tr>
            `).join("")}
          </tbody>
        </table>
      `;
      if (editable) {
        box.querySelectorAll(".proxy-save-btn").forEach(btn => {
          btn.onclick = () => saveAccountProxy(btn.dataset.username, box);
        });
      }
    }

    async function saveAccountProxy(username, box) {
      const input = box.querySelector(`.proxy-edit-input[data-username="${CSS.escape(username)}"]`);
      const btn = box.querySelector(`.proxy-save-btn[data-username="${CSS.escape(username)}"]`);
      const proxy = input ? input.value.trim() : "";
      btn.disabled = true;
      btn.textContent = "Đang lưu…";
      try {
        await post("/api/account-action", { action: "set_proxy", username, proxy });
        setStatus("accountStatus", `Đã cập nhật proxy cho '${username}'.`);
        await refreshAccountsTab();
      } catch (err) {
        setStatus("accountStatus", `Lỗi khi sửa proxy '${username}': ${err.message}`);
        btn.disabled = false;
        btn.textContent = "Lưu";
      }
    }

    async function refreshAccountsTab() {
      const rows = await loadAccountsJson();
      renderAccountsRows("accountsTable", rows, { editable: true });
      if (isTabActive("dashboard")) await loadDashboard().catch(() => {});
    }

    async function loadAccountsJson() {
      const data = await api("/api/accounts");
      return (data.accounts || []).map(a => ({
        username: a.username,
        status: a.active ? "active" : "inactive",
        proxy: a.proxy_display,
        rawProxy: a.proxy || "",
        error: a.error_msg || ""
      }));
    }

    async function loadDashboard() {
      const [accounts, jobsData, filesData] = await Promise.all([
        loadAccountsJson().catch(() => []),
        api("/api/jobs").catch(() => ({ jobs: [] })),
        api("/api/files").catch(() => ({ files: [] }))
      ]);

      const active = accounts.filter(a => a.status === "active" && !a.error).length;
      const inactive = accounts.length - active;
      const running = jobsData.jobs.filter(j => j.status === "running" || j.status === "stopping").length;

      setStatValue("statAccountsActive", active, `/ ${accounts.length} account`);
      setStatValue("statAccountsInactive", inactive, inactive ? "cần cập nhật cookie" : "ổn định");
      setStatValue("statJobsRunning", running, `/ ${jobsData.jobs.length} tổng`);
      setStatValue("statFiles", filesData.files.length, "file .jsonl");

      renderAccountsRows("dashAccountsTable", accounts);

      const recentBox = byId("dashRecentJobs");
      if (!jobsData.jobs.length) {
        recentBox.innerHTML = '<div class="hint">Chưa có job nào chạy.</div>';
      } else {
        recentBox.innerHTML = `
          <table>
            <thead><tr><th>Job</th><th>Trạng thái</th><th>Thời gian chạy</th></tr></thead>
            <tbody>
              ${jobsData.jobs.slice(0, 8).map(j => `
                <tr>
                  <td>${escapeHtml(j.label)}</td>
                  <td class="status-${j.status}">${escapeHtml(j.status)}</td>
                  <td>${formatDuration(j.elapsed_seconds)}</td>
                </tr>
              `).join("")}
            </tbody>
          </table>
        `;
      }
    }

    function setStatValue(id, value, sub) {
      const el = byId(id);
      if (!el) return;
      const valueEl = el.querySelector(".stat-value");
      valueEl.innerHTML = `${value}${sub ? ` <small>${escapeHtml(sub)}</small>` : ""}`;
    }

    function formatDuration(seconds) {
      const total = Math.max(0, Math.round(seconds || 0));
      const m = Math.floor(total / 60);
      const s = total % 60;
      return m ? `${m}m ${s}s` : `${s}s`;
    }

    async function stopSelectedJob() {
      if (!state.selectedJob) return;
      await post(`/api/jobs/${state.selectedJob}/stop`, {});
      await selectJob(state.selectedJob);
    }

    async function startSearch() {
      const data = await post("/api/crawl-search", {
        source: byId("searchSource").value,
        query: byId("searchQuery").value,
        product: byId("searchProduct").value,
        limit: byId("searchLimit").value,
        output: byId("searchOutput").value,
        dedup: byId("searchDedup").checked
      });
      setStatus("crawlStatus", `Started ${data.job.id}\nOutput: ${data.output}`);
      state.selectedJob = data.job.id;
      await loadJobs();
      await selectJob(data.job.id);
    }

    async function startUserPosts() {
      const data = await post("/api/user-posts", {
        source: byId("userSource").value,
        username: byId("userName").value,
        limit: byId("userLimit").value,
        output: byId("userOutput").value,
        include_replies: byId("includeReplies").checked,
        dedup: byId("userDedup").checked
      });
      setStatus("crawlStatus", `Started ${data.job.id}\nOutput: ${data.output}`);
      state.selectedJob = data.job.id;
      await loadJobs();
      await selectJob(data.job.id);
    }

    async function runOllamaScore() {
      const data = await post("/api/ollama-score", {
        input: byId("scoreInput").value,
        output: byId("scoreOutput").value,
        model: byId("scoreModel").value,
        topic: byId("scoreTopic").value,
        concurrency: byId("scoreConcurrency").value,
        base_url: byId("scoreBaseUrl").value
      });
      setStatus("scoreStatus", `Started ${data.job.id}\nOutput: ${data.output}`);
      state.selectedJob = data.job.id;
      await loadJobs();
      await selectJob(data.job.id);
    }

    async function downloadMediaFromFile() {
      const inputPath = byId("previewInput").value;
      if (!inputPath) { setStatus("fileStatus", "Chọn file trước."); return; }
      const data = await post("/api/download-media", {
        input: inputPath,
        concurrency: byId("mediaConcurrency").value
      });
      setStatus("fileStatus", `Started ${data.job.id} — media sẽ lưu vào data/media/`);
      state.selectedJob = data.job.id;
      await loadJobs();
      await selectJob(data.job.id);
    }

    async function sortFile() {
      const data = await post("/api/sort", {
        input: byId("sortInput").value,
        output: byId("sortOutput").value,
        mode: byId("sortMode").value,
        limit: byId("sortLimit").value
      });
      setStatus("sortStatus", data.result);
      renderPreview("sortPreview", data.result.preview_rows);
      await loadFiles();
    }

    async function accountAction(action) {
      if (action === "reset_setup" && !confirm("Delete data/accounts.db and rebuild it from .env?")) return;
      const data = await post("/api/account-action", { action });
      setStatus("accountStatus", data.job ? `Started ${data.job.id}` : data.result);
      if (data.job) {
        state.selectedJob = data.job.id;
        await loadJobs();
        await selectJob(data.job.id);
      }
    }

    async function saveCookieAccount() {
      const data = await post("/api/account-action", {
        action: "add_cookie",
        username: byId("cookieUsername").value,
        auth_token: byId("cookieAuthToken").value,
        ct0: byId("cookieCt0").value,
        proxy: byId("cookieProxy").value
      });
      byId("cookieAuthToken").value = "";
      byId("cookieCt0").value = "";
      setStatus("accountStatus", data.result);
    }

    function clearCookieForm() {
      byId("cookieUsername").value = "";
      byId("cookieProxy").value = "";
      byId("cookieAuthToken").value = "";
      byId("cookieCt0").value = "";
      setStatus("accountStatus", "");
    }

    async function previewFile(targetInputId = "previewInput", targetId = "filePreview", statusId = "fileStatus") {
      const path = byId(targetInputId).value;
      const limit = targetInputId === "previewInput" ? byId("previewLimit").value : 25;
      const data = await api(`/api/preview?path=${encodeURIComponent(path)}&limit=${encodeURIComponent(limit)}`);
      setStatus(statusId, `${data.path}\nRows: ${data.total_rows}\nSkipped sensitive/age-risk rows: ${data.skipped_sensitive}\nJSON errors in preview scan: ${data.errors}`);
      renderPreview(targetId, data.preview_rows);
    }

    function renderPreview(targetId, rows) {
      if (!rows || !rows.length) {
        byId(targetId).innerHTML = '<div class="status">No rows to preview.</div>';
        return;
      }
      const html = `
        <table>
          <thead>
            <tr>
              <th>Time</th><th>User</th><th>Likes</th><th>Views</th><th>Text</th><th>URL</th>
            </tr>
          </thead>
          <tbody>
            ${rows.map(row => `
              <tr>
                <td>${escapeHtml(row.created_at || "")}</td>
                <td>${escapeHtml(row.username || "")}</td>
                <td>${escapeHtml(row.likes ?? "")}</td>
                <td>${escapeHtml(row.views ?? "")}</td>
                <td class="text-cell">${escapeHtml(row.text || "")}</td>
                <td class="text-cell">${row.url ? `<a href="${escapeAttr(row.url)}" target="_blank" rel="noreferrer">open</a>` : ""}</td>
              </tr>
            `).join("")}
          </tbody>
        </table>
      `;
      byId(targetId).innerHTML = html;
    }

    function escapeHtml(value) {
      return String(value)
        .replaceAll("&", "&amp;")
        .replaceAll("<", "&lt;")
        .replaceAll(">", "&gt;")
        .replaceAll('"', "&quot;")
        .replaceAll("'", "&#039;");
    }

    function escapeAttr(value) {
      return escapeHtml(value).replaceAll("`", "&#096;");
    }

    function shellEscape(value) {
      const text = String(value);
      return /\s/.test(text) ? `"${text.replaceAll('"', '\\"')}"` : text;
    }

    function syncSearchSourceUi() {
      const source = byId("searchSource").value;
      const product = byId("searchProduct");
      const hint = byId("searchSourceHint");
      const mediaOption = Array.from(product.options).find(option => option.value === "Media");
      if (mediaOption) mediaOption.disabled = source === "official_api";
      if (source === "official_api" && product.value === "Media") {
        product.value = "Latest";
      }
      hint.textContent = source === "official_api"
        ? "Official X API supports Latest and Top. Media is Cookie GraphQL only."
        : "Cookie GraphQL supports Latest, Top, and Media. Search writes streaming JSONL while the job is running.";
    }

    function syncUserSourceUi() {
      const source = byId("userSource").value;
      const hint = byId("userSourceHint");
      hint.textContent = source === "official_api"
        ? "Official X API uses your Bearer token from X_BEARER_TOKEN."
        : "Cookie GraphQL uses the account pool from the Tai khoan & Proxy tab.";
    }

    document.querySelectorAll("nav button").forEach(btn => btn.onclick = () => switchTab(btn.dataset.tab));
    byId("searchSource").onchange = syncSearchSourceUi;
    byId("userSource").onchange = syncUserSourceUi;
    byId("runSearch").onclick = () => startSearch().catch(err => setStatus("crawlStatus", err.message));
    byId("quickViVideo").onclick = () => {
      byId("searchQuery").value = '(video OR capcut OR premiere OR "làm video" OR "dựng video") lang:vi min_faves:5 -filter:replies';
      byId("searchProduct").value = "Latest";
      byId("searchOutput").value = "data/x_video_hot_vi.jsonl";
      byId("searchSource").value = "cookie_graphql";
      syncSearchSourceUi();
    };
    byId("goCheckAccounts").onclick = () => {
      switchTab("accounts");
      refreshAccountsTab().catch(err => setStatus("accountStatus", err.message));
    };
    byId("dashGoCrawl").onclick = () => switchTab("crawl");
    byId("dashGoFiles").onclick = () => switchTab("files");
    byId("dashGoAccounts").onclick = () => {
      switchTab("accounts");
      refreshAccountsTab().catch(err => setStatus("accountStatus", err.message));
    };
    byId("dashRefresh").onclick = () => loadDashboard().catch(() => {});
    byId("runUserPosts").onclick = () => startUserPosts().catch(err => setStatus("crawlStatus", err.message));
    byId("runSort").onclick = () => sortFile().catch(err => setStatus("sortStatus", err.message));
    byId("previewSortOutput").onclick = () => previewFile("sortOutput", "sortPreview", "sortStatus").catch(err => setStatus("sortStatus", err.message));
    byId("saveCookieAccount").onclick = () => saveCookieAccount().catch(err => setStatus("accountStatus", err.message));
    byId("clearCookieForm").onclick = () => clearCookieForm();
    byId("listAccounts").onclick = () => refreshAccountsTab().then(() => setStatus("accountStatus", "Đã tải danh sách account.")).catch(err => setStatus("accountStatus", err.message));
    byId("setupCookies").onclick = () => accountAction("setup").catch(err => setStatus("accountStatus", err.message));
    byId("resetSetup").onclick = () => accountAction("reset_setup").catch(err => setStatus("accountStatus", err.message));
    byId("refreshFiles").onclick = () => loadFiles().then(files => setStatus("fileStatus", `Loaded ${files.length} JSONL files.`)).catch(err => setStatus("fileStatus", err.message));
    byId("previewFile").onclick = () => previewFile().catch(err => setStatus("fileStatus", err.message));
    byId("downloadMedia").onclick = () => downloadMediaFromFile().catch(err => setStatus("fileStatus", err.message));
    byId("runScore").onclick = () => runOllamaScore().catch(err => setStatus("scoreStatus", err.message));
    byId("refreshJobs").onclick = () => loadJobs();
    byId("stopJob").onclick = () => stopSelectedJob().catch(err => byId("jobLog").textContent = err.message);

    // Load dedup count on dashboard
    async function loadDedupCount() {
      try {
        const data = await api("/api/dedup-count");
        setStatValue("statDedup", data.count.toLocaleString());
      } catch (_) {}
    }
    loadDedupCount().catch(() => {});

    function isTabActive(name) {
      const el = byId(name);
      return !!el && el.classList.contains("active");
    }

    setInterval(async () => {
      try {
        await loadJobs();
        if (state.selectedJob) await selectJob(state.selectedJob);
        if (isTabActive("dashboard")) await loadDashboard();
      } catch (_) {}
    }, 2500);

    async function pingServer() {
      const pillText = byId("serverPillText");
      try {
        await api("/api/files");
        pillText.textContent = `Kết nối tới ${window.location.host}`;
        byId("serverPill").classList.remove("warn");
      } catch (err) {
        pillText.textContent = "Mất kết nối tới server";
        byId("serverPill").classList.add("warn");
      }
    }

    loadFiles().catch(() => {});
    loadJobs().catch(() => {});
    loadDashboard().catch(() => {});
    syncSearchSourceUi();
    syncUserSourceUi();
    pingServer();
    setInterval(pingServer, 10000);
  </script>
</body>
</html>
"""


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run the local crawl-X browser UI.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    return parser


def main() -> int:
    load_dotenv()
    args = build_parser().parse_args()
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    url = f"http://{args.host}:{args.port}/"
    print(f"crawl-X UI running at {url}", file=sys.stderr)
    if args.host not in ("127.0.0.1", "localhost"):
        print(
            "Bound to a non-localhost address: reachable by others on the network.",
            file=sys.stderr,
        )
    if auth_credentials() is None:
        print(
            "WARNING: no login required (X_UI_USERNAME/X_UI_PASSWORD not set in .env). "
            "Set both before exposing this UI beyond your own machine.",
            file=sys.stderr,
        )
    else:
        print("Login required: Basic Auth enabled via X_UI_USERNAME/X_UI_PASSWORD.", file=sys.stderr)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("Stopping crawl-X UI.", file=sys.stderr)
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
