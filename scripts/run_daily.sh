#!/usr/bin/env bash
# run_daily.sh — Chay crawl hang ngay, khong can mo UI
# Su dung: bash scripts/run_daily.sh
# Hoac them vao crontab: 0 8 * * * /path/to/crawl-X/scripts/run_daily.sh

set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PYTHON="$ROOT/.venv/bin/python"

# Fallback
if [ ! -x "$PYTHON" ]; then
    PYTHON="python3"
fi

echo "[run_daily] Bat dau chay: $(date '+%Y-%m-%d %H:%M:%S')"

"$PYTHON" -m src.x_runner \
    --config-from-env \
    --log data/runner.log

echo "[run_daily] Hoan thanh: $(date '+%Y-%m-%d %H:%M:%S')"
