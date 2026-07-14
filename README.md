# crawl-X

Công cụ crawl bài đăng từ X/Twitter theo từ khóa hoặc timeline. Hỗ trợ hai phương thức: **X API v2 chính thức** và **Cookie GraphQL (twscrape)**. Kèm web UI để quản lý account/proxy, chạy crawl, xem JSONL, AI score bằng Ollama và tải media.

## Kiến trúc

```
crawl-X/
├── src/
│   ├── x_crawl_ui.py          # Web UI nội bộ (quản lý account, proxy, job crawl)
│   ├── x_runner.py            # Pipeline headless: crawl → dedup → AI score → media
│   ├── x_cookie_scrape.py     # Crawl qua Cookie GraphQL (twscrape)
│   ├── x_api_official.py      # Crawl qua X API v2 chính thức
│   ├── x_browser_login.py     # Tự động lấy cookie bằng trình duyệt (Selenium)
│   ├── x_media_download.py    # Tải ảnh / GIF / video
│   ├── x_ollama_score.py      # Chấm điểm AI bằng Ollama local
│   ├── sort_x_posts_safe.py   # Lọc + sắp xếp JSONL
│   ├── account_pool.py        # Quản lý cookie pool và proxy
│   └── dedup.py               # Dedup tweet ID bằng SQLite
├── scripts/
│   ├── run_daily.ps1          # Chạy cron trên Windows
│   └── run_daily.sh           # Chạy cron trên Linux/macOS
├── docs/
│   └── X_CRAWL_METHODS.md     # So sánh các phương pháp lấy dữ liệu X
├── .env.example               # Mẫu cấu hình
├── requirements.txt
├── Dockerfile
└── docker-compose.yml
```

Dữ liệu runtime (`data/*.jsonl`, `data/*.db`, `data/media/`) được gitignore, chỉ tồn tại local.

## Cài đặt

```powershell
py -3.12 -m venv .venv-win
.\.venv-win\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
```

> Python 3.11+ là đủ, khuyến nghị 3.12.

## Cấu hình `.env`

Sao chép từ `.env.example` rồi điền thông tin:

```dotenv
# --- X API chính thức ---
X_BEARER_TOKEN=...

# --- Cookie GraphQL (ít nhất một account) ---
X_AUTH_TOKEN_MAIN=...
X_CT0_MAIN=...
X_PROXY_MAIN=http://user:pass@host:port

# --- Hoặc đăng nhập bằng username/password ---
# Format: username:password:email:email_password
X_ACCOUNT_MAIN=myuser:mypass123:myemail@gmail.com:emailpass456

# --- Bảo vệ Web UI ---
X_UI_USERNAME=admin
X_UI_PASSWORD=secret

# --- Cấu hình Runner ---
RUNNER_QUERY=openai lang:vi
RUNNER_LIMIT=200
RUNNER_SOURCE=cookie_graphql   # hoặc official_api
RUNNER_PRODUCT=Latest
RUNNER_DEDUP=true
RUNNER_SCORE=false
RUNNER_MEDIA=false
RUNNER_TOPIC=AI tools and technology
RUNNER_MEDIA_CONCURRENCY=4
RUNNER_CRON=0 8 * * *

# --- Ollama ---
OLLAMA_BASE_URL=http://localhost:11434
OLLAMA_MODEL=llama3
```

Có thể thêm nhiều account: `X_AUTH_TOKEN_<TÊN>`, `X_CT0_<TÊN>`, `X_PROXY_<TÊN>`.

## Quản lý Account

### Cách 1 — Cookie thủ công (F12 → Application → Cookies → `x.com`)

```powershell
# Nạp cookie từ .env vào DB
.\.venv-win\Scripts\python.exe -m src.x_cookie_scrape setup-cookies

# Thêm account cụ thể
.\.venv-win\Scripts\python.exe -m src.x_cookie_scrape add-account `
  --username main --auth-token ... --ct0 ... --proxy http://host:port

# Kiểm tra trạng thái
.\.venv-win\Scripts\python.exe -m src.x_cookie_scrape list-accounts
```

### Cách 2 — Username/Password (twscrape tự đăng nhập)

```dotenv
X_ACCOUNT_MAIN=myuser:mypass123:myemail@gmail.com:emailpass456
X_PROXY_MAIN=http://user:pass@host:port
```

```powershell
# Đăng nhập tất cả account trong .env
.\.venv-win\Scripts\python.exe -m src.x_cookie_scrape login-all
```

### Cách 3 — Browser Login (Selenium, lấy cookie qua trình duyệt thật)

```powershell
.\.venv-win\Scripts\python.exe -m src.x_browser_login
```

> Mở Chrome, tự điền thông tin, đợi xác thực xong rồi lưu cookie vào `data/accounts.db`. Hỗ trợ 2FA/Captcha thủ công trong cửa sổ trình duyệt.

| | Cookie thủ công | Username/Password | Browser Login |
|---|---|---|---|
| Cấu hình | Copy `auth_token` + `ct0` | `user:pass:email:emailpass` | Tự động qua Chrome |
| Yêu cầu IP | Phải login cùng IP server | Tự login trên IP server | Dùng IP máy local |
| Khi hết hạn | Copy lại tay | Tự re-login | Chạy lại script |
| 2FA / Captcha | Không hỗ trợ | Không hỗ trợ | Giải tay trong Chrome |

> Ba cách có thể dùng song song. Mọi account đều tham gia pool xoay vòng như nhau.

### Quản lý proxy

```powershell
# Gán proxy cho account
.\.venv-win\Scripts\python.exe -m src.x_cookie_scrape set-proxy `
  --username main --proxy http://host:port

# Nạp proxy từ data/account_proxies.json
.\.venv-win\Scripts\python.exe -m src.x_cookie_scrape setup-proxies
```

## Web UI

```powershell
.\.venv-win\Scripts\python.exe -m src.x_crawl_ui
```

Mở `http://127.0.0.1:8765/`. Đổi port: `--port 8766`. Chia sẻ LAN/VPN: `--host 0.0.0.0 --port 8765` (nên bật auth).

## Crawl thủ công

### X API v2 chính thức

Cần `X_BEARER_TOKEN`.

```powershell
.\.venv-win\Scripts\python.exe -m src.x_api_official search `
  --query "openai lang:vi" --limit 100 --output data/x_api_search.jsonl

.\.venv-win\Scripts\python.exe -m src.x_api_official user-posts `
  --username XDevelopers --exclude replies --exclude retweets `
  --limit 50 --output data/x_user_posts.jsonl
```

### Cookie GraphQL

```powershell
.\.venv-win\Scripts\python.exe -m src.x_cookie_scrape search `
  --query "openai lang:vi" --product Latest --limit 50 `
  --dedup --output data/x_cookie_search.jsonl

.\.venv-win\Scripts\python.exe -m src.x_cookie_scrape user-posts `
  --username XDevelopers --limit 50 --output data/x_user_posts.jsonl
```

## Runner headless

```powershell
# Chạy thủ công
.\.venv-win\Scripts\python.exe -m src.x_runner `
  --query "openai lang:vi" --limit 200 --dedup

# Đọc config từ .env
.\.venv-win\Scripts\python.exe -m src.x_runner --config-from-env

# Chạy đầy đủ pipeline (crawl + dedup + AI score + tải media)
.\.venv-win\Scripts\python.exe -m src.x_runner `
  --query "openai lang:vi" --limit 200 --dedup --score --media `
  --topic "AI technology"

# Daemon cron (UTC)
.\.venv-win\Scripts\python.exe -m src.x_runner `
  --daemon --cron "0 8 * * *" --run-now `
  --config-from-env --log data/runner.log
```

## AI Score bằng Ollama

Cần Ollama đang chạy: `ollama serve` và `ollama pull llama3`.

```powershell
.\.venv-win\Scripts\python.exe -m src.x_ollama_score `
  --input data/x_ui_search.jsonl `
  --output data/x_ui_search_scored.jsonl `
  --model llama3 --topic "AI tools and technology" --concurrency 3
```

Output bổ sung `ai_score` và `ai_reason` vào mỗi tweet.

## Sắp xếp JSONL

Mode: `likes_views`, `views_likes`, `total`, `engagement`, `newest`, `oldest`, `retweets`, `ai_score`.

```powershell
.\.venv-win\Scripts\python.exe -m src.sort_x_posts_safe `
  --input data/x_ui_search_scored.jsonl `
  --output data/x_ui_search_top.jsonl `
  --mode ai_score --limit 50
```

Luôn lọc nội dung nhạy cảm trước khi xếp hạng.

## Tải media

```powershell
.\.venv-win\Scripts\python.exe -m src.x_media_download `
  --input data/x_ui_search.jsonl --concurrency 4
```

Lưu vào `data/media/<tweet_id>/`. Idempotent theo `data/media/manifest.jsonl`. Video/GIF ưu tiên `.mp4` bitrate cao nhất.

## Docker

```bash
# UI only
docker compose up -d --build

# UI + Runner
docker compose --profile runner up -d --build

# Cập nhật sau khi đổi .env
docker compose --profile runner up -d
```

Dữ liệu mount tại `./data`.

## Lịch chạy ngoài

```powershell
# Windows Task Scheduler
scripts\run_daily.ps1
```

```bash
# Linux crontab
0 8 * * * /path/to/crawl-X/scripts/run_daily.sh >> /var/log/crawl-x.log 2>&1
```

## Lỗi thường gặp

### No account available / job chờ mãi

```powershell
Remove-Item .\data\accounts.db -ErrorAction SilentlyContinue
.\.venv-win\Scripts\python.exe -m src.x_cookie_scrape setup-cookies
.\.venv-win\Scripts\python.exe -m src.x_cookie_scrape list-accounts
```

Nếu không dùng proxy, đảm bảo `data/account_proxies.json` là `{}`.

### Lỗi 401

Cookie hết hạn. Lấy lại `auth_token` + `ct0`, cập nhật `.env`, rồi reset DB như trên.

### Ollama không phản hồi

```powershell
curl http://localhost:11434/api/tags
ollama serve
ollama list
```

### Runner báo "No query specified"

Thêm `RUNNER_QUERY` vào `.env` hoặc truyền `--query`.

## Lưu ý

- Cookie GraphQL có rủi ro vi phạm ToS của X — chỉ dùng cho mục đích cá nhân/nghiên cứu.
- Nên dùng **account phụ**, không dùng account chính.
- Khối lượng nhỏ (~200 tweet/lần) thường ổn định hơn.
- X API v2 chính thức ổn định hơn và phù hợp production hơn.
- Xem thêm: [`docs/X_CRAWL_METHODS.md`](docs/X_CRAWL_METHODS.md) để so sánh các phương pháp.