# crawl-X

Công cụ crawl bài đăng từ X/Twitter theo từ khóa hoặc timeline, kèm UI web để quản lý tài khoản/proxy, chạy crawl, xem file JSONL, sắp xếp nội dung, chấm điểm bằng Ollama và tải media.

## Chức năng chính

| Module | Vai trò |
| --- | --- |
| `src/x_crawl_ui.py` | UI web nội bộ, quản lý account/proxy và job crawl |
| `src/x_runner.py` | Pipeline headless: crawl -> dedup -> AI score -> tải media |
| `src/x_cookie_scrape.py` | Crawl qua Cookie GraphQL bằng `twscrape` |
| `src/x_api_official.py` | Crawl qua X API v2 chính thức |
| `src/dedup.py` | Lưu tweet ID đã crawl vào SQLite `data/seen_ids.db` |
| `src/x_ollama_score.py` | Chấm `ai_score` và `ai_reason` bằng Ollama local |
| `src/x_media_download.py` | Tải ảnh/GIF/video vào `data/media/<tweet_id>/` |
| `src/sort_x_posts_safe.py` | Lọc nội dung nhạy cảm và sắp xếp JSONL |
| `src/account_pool.py` | Quản lý cookie account và proxy riêng từng account |

## Cài đặt

```powershell
py -3.12 -m venv .venv-win
.\.venv-win\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
```

Python 3.11+ là đủ, khuyến nghị Python 3.12.

## Cấu hình `.env`

```dotenv
X_BEARER_TOKEN=...
X_AUTH_TOKEN_MAIN=...
X_CT0_MAIN=...
X_PROXY_MAIN=http://user:pass@host:port
X_UI_USERNAME=
X_UI_PASSWORD=
RUNNER_QUERY=openai lang:vi
RUNNER_LIMIT=200
RUNNER_SOURCE=cookie_graphql
RUNNER_PRODUCT=Latest
RUNNER_DEDUP=true
RUNNER_SCORE=false
RUNNER_MEDIA=false
RUNNER_TOPIC=AI tools and technology
RUNNER_MEDIA_CONCURRENCY=4
RUNNER_CRON=0 8 * * *
OLLAMA_BASE_URL=http://localhost:11434
OLLAMA_MODEL=llama3
```

Có thể thêm nhiều account bằng `X_AUTH_TOKEN_<TÊN>`, `X_CT0_<TÊN>` và `X_PROXY_<TÊN>`.

## UI web

```powershell
.\.venv-win\Scripts\python.exe -m src.x_crawl_ui
```

Mở `http://127.0.0.1:8765/`. Đổi port bằng `--port 8766`. Chia sẻ trong LAN/VPN bằng `--host 0.0.0.0 --port 8765` và nên bật `X_UI_USERNAME`/`X_UI_PASSWORD`.

## Crawl bằng X API chính thức

Cần `X_BEARER_TOKEN`.

```powershell
.\.venv-win\Scripts\python.exe -m src.x_api_official search `
  --query "openai lang:vi" `
  --limit 100 `
  --output data/x_api_search.jsonl

.\.venv-win\Scripts\python.exe -m src.x_api_official user-posts `
  --username XDevelopers `
  --exclude replies `
  --exclude retweets `
  --limit 50 `
  --output data/x_user_posts.jsonl
```

Output của Official API có `author` và `media` khi API trả về `includes.users`/`includes.media`, nên có thể dùng tiếp với media downloader.

## Crawl bằng Cookie GraphQL

Lấy cookie từ trình duyệt: F12 -> Application -> Cookies -> `https://x.com`, copy `auth_token` và `ct0` vào `.env`.

```powershell
.\.venv-win\Scripts\python.exe -m src.x_cookie_scrape setup-cookies

.\.venv-win\Scripts\python.exe -m src.x_cookie_scrape search `
  --query "openai lang:vi" `
  --product Latest `
  --limit 50 `
  --output data/x_cookie_search.jsonl

.\.venv-win\Scripts\python.exe -m src.x_cookie_scrape user-posts `
  --username XDevelopers `
  --limit 50 `
  --output data/x_user_posts.jsonl
```

## Dedup

Thêm `--dedup` vào lệnh crawl để bỏ qua tweet ID đã có trong `data/seen_ids.db`.

```powershell
.\.venv-win\Scripts\python.exe -m src.x_cookie_scrape search `
  --query "openai lang:vi" `
  --limit 200 `
  --dedup `
  --output data/openai_vi.jsonl

.\.venv-win\Scripts\python.exe -c "from src.dedup import DedupDB; db = DedupDB(); print(db.count())"
```

## Runner headless

```powershell
.\.venv-win\Scripts\python.exe -m src.x_runner `
  --query "openai lang:vi" `
  --limit 200 `
  --dedup

.\.venv-win\Scripts\python.exe -m src.x_runner --config-from-env

.\.venv-win\Scripts\python.exe -m src.x_runner `
  --query "openai lang:vi" `
  --limit 200 `
  --dedup --score --media `
  --topic "AI technology"
```

Tắt dedup dù `.env` đang bật `RUNNER_DEDUP=true`:

```powershell
.\.venv-win\Scripts\python.exe -m src.x_runner --config-from-env --no-dedup
```

Daemon cron UTC:

```powershell
.\.venv-win\Scripts\python.exe -m src.x_runner `
  --daemon `
  --cron "0 8 * * *" `
  --run-now `
  --config-from-env `
  --log data/runner.log
```

## AI Score bằng Ollama

Cần Ollama đang chạy và đã pull model, ví dụ `ollama pull llama3`.

```powershell
.\.venv-win\Scripts\python.exe -m src.x_ollama_score `
  --input data/x_ui_search.jsonl `
  --output data/x_ui_search_scored.jsonl `
  --model llama3 `
  --topic "AI tools and technology" `
  --concurrency 3
```

Output thêm `ai_score` và `ai_reason`.

## Sort JSONL

CLI hỗ trợ `likes_views`, `views_likes`, `total`, `engagement`, `newest`, `oldest`, `retweets`, `ai_score`.

```powershell
.\.venv-win\Scripts\python.exe -m src.sort_x_posts_safe `
  --input data/x_ui_search_scored.jsonl `
  --output data/x_ui_search_top.jsonl `
  --mode ai_score `
  --limit 50
```

Sorter luôn lọc bỏ row nhạy cảm/rủi ro trước khi xếp hạng.

## Tải media

```powershell
.\.venv-win\Scripts\python.exe -m src.x_media_download `
  --input data/x_ui_search.jsonl `
  --concurrency 4
```

Media được lưu vào `data/media/<tweet_id>/`. Script idempotent: file đã tải sẽ được bỏ qua theo `data/media/manifest.jsonl`. Video/GIF ưu tiên variant `.mp4` có bitrate cao nhất nếu có.

## Quản lý account và proxy

```powershell
.\.venv-win\Scripts\python.exe -m src.x_cookie_scrape list-accounts

.\.venv-win\Scripts\python.exe -m src.x_cookie_scrape add-account `
  --username main `
  --auth-token ... `
  --ct0 ... `
  --proxy http://host:port

.\.venv-win\Scripts\python.exe -m src.x_cookie_scrape set-proxy `
  --username main `
  --proxy http://host:port

.\.venv-win\Scripts\python.exe -m src.x_cookie_scrape set-proxy --username main
.\.venv-win\Scripts\python.exe -m src.x_cookie_scrape setup-proxies
```

## Docker

```bash
docker compose up -d --build
docker compose --profile runner up -d --build
```

Dữ liệu được mount tại `./data`.

## Lịch chạy ngoài

```powershell
scripts\run_daily.ps1
```

```bash
0 8 * * * /path/to/crawl-X/scripts/run_daily.sh >> /var/log/crawl-x.log 2>&1
```

## Lỗi thường gặp

### No account available hoặc job chờ mãi

```powershell
Remove-Item .\data\accounts.db -ErrorAction SilentlyContinue
.\.venv-win\Scripts\python.exe -m src.x_cookie_scrape setup-cookies
.\.venv-win\Scripts\python.exe -m src.x_cookie_scrape list-accounts
```

Nếu không dùng proxy, đảm bảo `data/account_proxies.json` là object rỗng:

```json
{}
```

### Lỗi 401

Cookie hết hạn hoặc bị X từ chối. Lấy lại `auth_token` và `ct0`, cập nhật `.env`, rồi reset DB như trên.

### Ollama không phản hồi

```powershell
curl http://localhost:11434/api/tags
ollama serve
ollama list
```

### Runner báo "No query specified"

Thêm `RUNNER_QUERY` vào `.env` hoặc truyền `--query`.

## Lưu ý

- Cookie GraphQL có rủi ro vi phạm Điều khoản Dịch vụ của X; nên dùng cho mục đích cá nhân/thử nghiệm/nghiên cứu.
- Nên dùng account phụ, không dùng account chính.
- Khối lượng nhỏ thường ổn định hơn.
- X API chính thức ổn định hơn và phù hợp production hơn.