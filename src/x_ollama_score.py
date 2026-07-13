"""Score X posts using a local Ollama model.

Each post is scored 0.0–1.0 based on relevance to a topic and content
quality. The score is written as `ai_score` (float) and `ai_reason`
(one-sentence string) on each JSONL row.

CLI:
    python -m src.x_ollama_score \\
        --input data/x_ui_search.jsonl \\
        --output data/x_ui_search_scored.jsonl \\
        --model llama3 \\
        --topic "AI tools"

Requires Ollama running locally (default: http://localhost:11434).
Install a model first: ollama pull llama3
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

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


DEFAULT_BASE_URL = "http://localhost:11434"
DEFAULT_MODEL = "llama3"
REQUEST_TIMEOUT = 120.0  # seconds per post


# ---------------------------------------------------------------------------
# Prompt
# ---------------------------------------------------------------------------

SCORE_PROMPT = """\
You are a content quality evaluator for social media posts.

Topic context: {topic}

Evaluate the following post and respond with ONLY a JSON object with two keys:
- "score": a float between 0.0 and 1.0 (1.0 = highly relevant and high quality)
- "reason": one sentence explaining the score

Scoring criteria:
- Relevance to the topic context (50%)
- Information quality and credibility (30%)
- Engagement potential and clarity (20%)

Post to evaluate:
---
Author: @{username}
Text: {text}
Likes: {likes} | Views: {views} | Retweets: {retweets}
---

Respond with ONLY valid JSON, no markdown, no extra text:
{{"score": 0.75, "reason": "..."}}"""


def build_prompt(row: dict[str, Any], topic: str) -> str:
    author = row.get("author") or {}
    metrics = row.get("public_metrics") or {}
    return SCORE_PROMPT.format(
        topic=topic,
        username=author.get("username") or "unknown",
        text=(row.get("text") or "")[:500],
        likes=metrics.get("like_count", 0),
        views=metrics.get("impression_count", 0),
        retweets=metrics.get("retweet_count", 0),
    )


# ---------------------------------------------------------------------------
# Ollama API call
# ---------------------------------------------------------------------------

async def call_ollama(
    client: "httpx.AsyncClient",
    base_url: str,
    model: str,
    prompt: str,
) -> tuple[float, str]:
    """Call Ollama /api/generate and return (score, reason).
    Returns (0.0, error_message) on failure."""
    try:
        response = await client.post(
            f"{base_url}/api/generate",
            json={"model": model, "prompt": prompt, "stream": False},
            timeout=REQUEST_TIMEOUT,
        )
        response.raise_for_status()
        data = response.json()
        raw_text = data.get("response", "").strip()

        # Parse JSON from model output
        parsed = json.loads(raw_text)
        score = float(parsed.get("score", 0.0))
        score = max(0.0, min(1.0, score))
        reason = str(parsed.get("reason", "")).strip()
        return score, reason

    except (httpx.HTTPError, json.JSONDecodeError, KeyError, ValueError) as exc:
        return 0.0, f"score_error: {exc}"


# ---------------------------------------------------------------------------
# Batch processor
# ---------------------------------------------------------------------------

async def score_jsonl_file(
    input_path: Path,
    output_path: Path,
    base_url: str = DEFAULT_BASE_URL,
    model: str = DEFAULT_MODEL,
    topic: str = "interesting content",
    concurrency: int = 3,
) -> int:
    """Score all rows in *input_path*, write scored rows to *output_path*.
    Returns number of rows written."""
    if not HAS_HTTPX:
        raise RuntimeError("httpx is not installed. Run: pip install httpx>=0.27.0")

    # Load rows
    rows: list[dict[str, Any]] = []
    with input_path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue

    output_path.parent.mkdir(parents=True, exist_ok=True)
    sem = asyncio.Semaphore(concurrency)
    scored = 0

    async def score_one(
        client: httpx.AsyncClient,
        row: dict[str, Any],
    ) -> dict[str, Any]:
        nonlocal scored
        async with sem:
            prompt = build_prompt(row, topic)
            ai_score, ai_reason = await call_ollama(client, base_url, model, prompt)
            row = dict(row)
            row["ai_score"] = ai_score
            row["ai_reason"] = ai_reason
            scored += 1
            if scored % 10 == 0:
                print(f"  Scored {scored}/{len(rows)} ...", file=sys.stderr)
            return row

    async with httpx.AsyncClient() as client:
        tasks = [score_one(client, row) for row in rows]
        scored_rows = await asyncio.gather(*tasks)

    with output_path.open("w", encoding="utf-8") as fh:
        for row in scored_rows:
            fh.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")

    return len(scored_rows)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Score X posts with a local Ollama model.",
    )
    parser.add_argument("--input", type=Path, required=True, help="Input JSONL file.")
    parser.add_argument(
        "--output", type=Path,
        help="Output JSONL file (default: <input>_scored.jsonl).",
    )
    parser.add_argument(
        "--base-url",
        default=None,
        help=f"Ollama base URL (default: OLLAMA_BASE_URL env or {DEFAULT_BASE_URL}).",
    )
    parser.add_argument(
        "--model",
        default=None,
        help=f"Ollama model name (default: OLLAMA_MODEL env or {DEFAULT_MODEL}).",
    )
    parser.add_argument(
        "--topic",
        default="interesting and relevant content",
        help="Topic context for scoring relevance.",
    )
    parser.add_argument(
        "--concurrency", type=int, default=3,
        help="Number of concurrent Ollama requests (default: 3).",
    )
    return parser


async def async_main(args: argparse.Namespace) -> int:
    if not HAS_HTTPX:
        print("Missing dependency: run `pip install httpx>=0.27.0`.", file=sys.stderr)
        return 2

    input_path = args.input
    if not input_path.exists():
        print(f"Input file not found: {input_path}", file=sys.stderr)
        return 2

    output_path = args.output or input_path.with_name(input_path.stem + "_scored.jsonl")
    base_url = (args.base_url or os.getenv("OLLAMA_BASE_URL", DEFAULT_BASE_URL)).rstrip("/")
    model = args.model or os.getenv("OLLAMA_MODEL", DEFAULT_MODEL)

    print(f"Scoring {input_path.name} with model={model} topic={args.topic!r}", file=sys.stderr)
    print(f"Ollama URL: {base_url}", file=sys.stderr)

    try:
        count = await score_jsonl_file(
            input_path=input_path,
            output_path=output_path,
            base_url=base_url,
            model=model,
            topic=args.topic,
            concurrency=args.concurrency,
        )
        print(f"Wrote {count} scored rows to {output_path}.", file=sys.stderr)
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
