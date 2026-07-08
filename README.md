# Crawl X - 2 cach lay du lieu + giao dien quan ly

Repo nay cung cap 2 cach lay Posts/timeline tu X (Twitter), cung mot giao dien web (UI) de crawl, quan ly account/proxy va xu ly file JSONL ma khong can go lenh.

1. `src/x_api_official.py` - dung X API v2 chinh thuc. Day la cach nen dung neu chap nhan tra phi, vi co xac thuc, rate-limit header, phan trang va endpoint duoc tai lieu hoa day du.
2. `src/x_cookie_scrape.py` - lay Posts qua GraphQL noi bo cua X bang cookie trinh duyet. Mien phi, khong can API key tra phi, phu hop crawl khoi luong nho. Day la script chinh ma UI dang dung.

Tai lieu day du: xem `docs/X_CRAWL_METHODS.md`.

Tai lieu X dang dung:

- Recent Search: `GET https://api.x.com/2/tweets/search/recent`
- User Posts: `GET https://api.x.com/2/users/{id}/tweets`
- User lookup theo username: `GET https://api.x.com/2/users/by/username/{username}`
- Rate limit: doc header `x-rate-limit-limit`, `x-rate-limit-remaining`, `x-rate-limit-reset`; vuot gioi han se gap loi `429`.

## Cai dat

```powershell
py -3.12 -m venv .venv-win
.\.venv-win\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
```

## Cau hinh `.env`

Mo `.env` va dien cac gia tri can dung:

```dotenv
# Cach 1 - X API chinh thuc
X_BEARER_TOKEN=...

# Cach 2 - Cookie GraphQL
X_AUTH_TOKEN_MAIN=...
X_CT0_MAIN=...

X_AUTH_TOKEN_FARM1=...
X_CT0_FARM1=...

# Proxy rieng cho tung account
X_PROXY_MAIN=http://user:pass@host:port
X_PROXY_FARM1=http://user:pass@host2:port

# Dang nhap UI khi chay cho nhieu nguoi dung chung
X_UI_USERNAME=
X_UI_PASSWORD=
```

Co the khai bao nhieu account bang cach them cap `X_AUTH_TOKEN_<TEN>` / `X_CT0_<TEN>` moi, va `X_PROXY_<TEN>` neu account do can proxy rieng.

## Giao dien Web (UI)

Chay UI tren may local:

```powershell
.\.venv-win\Scripts\python.exe -m src.x_crawl_ui
```

Mo trinh duyet tai:

```text
http://127.0.0.1:8765/
```

UI co cac tab, dung theo dung thu tu nay:

1. `Dashboard` - tong quan so account con hoat dong, job dang chay, so file da crawl va cac loi tat hay dung.
2. `Tai khoan & Proxy` - them/sua cookie account, dong bo tu `.env`, xem trang thai tung account va sua proxy ngay trong bang.
3. `Crawl` - chon nguon `Cookie GraphQL` hoac `Official X API`, sau do search theo tu khoa hoac lay timeline theo username.
4. `Files` - xem nhanh noi dung cac file JSONL da crawl trong `data/`.
5. `Sort` - sap xep file JSONL theo luot thich/luot xem/tong tuong tac; mac dinh loc bo dong nhay cam/rui ro tuoi truoc khi xep hang.

Moi job chay (search, sort, setup account...) deu hien trong khung `Nhat ky thao tac` ben phai, kem khung loi mau do neu job that bai.

Neu cong 8765 dang ban, chay cong khac:

```powershell
.\.venv-win\Scripts\python.exe -m src.x_crawl_ui --port 8766
```

### Chay cho ca nhom dung chung (LAN)

Mac dinh UI chi lang nghe tren `127.0.0.1`. De dong nghiep khac truy cap qua mang noi bo:

1. Dien `X_UI_USERNAME` va `X_UI_PASSWORD` trong `.env` de bat dang nhap.
2. Chay server lang nghe tren moi network interface:

```powershell
.\.venv-win\Scripts\python.exe -m src.x_crawl_ui --host 0.0.0.0 --port 8765
```

3. Chia se URL `http://<IP-may-ban>:8765/` cho dong nghiep trong cung mang/VPN.

Luu y: Day van la HTTP thuong, chi nen dung trong mang noi bo/VPN tin cay, khong expose thang ra Internet.

## Cach 1: X API chinh thuc

Lay ket qua Recent Search:

```powershell
python -m src.x_api_official search `
  --query "from:XDevelopers -is:retweet" `
  --limit 50 `
  --output data/x_api_search.jsonl
```

Lay Posts theo username:

```powershell
python -m src.x_api_official user-posts `
  --username XDevelopers `
  --exclude replies `
  --exclude retweets `
  --limit 50 `
  --output data/x_user_posts.jsonl
```

Loc theo khoang thoi gian UTC:

```powershell
python -m src.x_api_official search `
  --query "openai lang:en" `
  --start-time "2026-07-01T00:00:00Z" `
  --end-time "2026-07-02T00:00:00Z" `
  --limit 100 `
  --output data/openai_recent.jsonl
```

Output la JSONL, moi dong la mot Post. Neu API tra ve user trong `includes`, script se gan them object `author`.

## Cach 2: Cookie GraphQL

Script goi GraphQL noi bo ma X dung, khong fetch HTML nen khong bi chan boi `robots.txt`.

Buoc 1 - Lay cookie tu trinh duyet:

1. Dang nhap X tren Chrome/Edge (nen dung tai khoan phu).
2. F12 -> Application -> Cookies -> `https://x.com`.
3. Copy 2 gia tri: `auth_token` va `ct0`.

Buoc 2 - Dien vao `.env`:

```dotenv
X_AUTH_TOKEN_MAIN=...
X_CT0_MAIN=...
```

Buoc 3 - Dong bo account vao database roi chay crawl:

```powershell
python -m src.x_cookie_scrape setup-cookies
```

Search:

```powershell
python -m src.x_cookie_scrape search `
  --query "openai lang:vi" `
  --limit 50 `
  --output data/x_cookie_search.jsonl
```

Timeline theo username:

```powershell
python -m src.x_cookie_scrape user-posts `
  --username XDevelopers `
  --limit 50 `
  --output data/x_cookie_user_posts.jsonl
```

`x_cookie_scrape.py` ghi JSONL theo kieu streaming: co tweet nao ghi ngay tweet do, khong gom het vao RAM truoc khi ghi file.

### Quan ly account/proxy

```powershell
python -m src.x_cookie_scrape list-accounts
python -m src.x_cookie_scrape add-account --username main --auth-token ... --ct0 ... --proxy http://host:port
python -m src.x_cookie_scrape set-proxy --username main --proxy http://host:port
python -m src.x_cookie_scrape set-proxy --username main
python -m src.x_cookie_scrape setup-proxies
```

Trong UI, cac thao tac tren deu co san o tab `Tai khoan & Proxy`.

### Loi thuong gap: cookie dung nhung van cho mai o `get_for_queue_or_wait`

`data/accounts.db` la SQLite DB cua `twscrape`, dung de luu cookie da dong bo, proxy, trang thai active/inactive, loi cu, khoa rate-limit va lan dung gan nhat. Neu ban doi cookie trong `.env`, doi/bo proxy, hoac tung gap loi authenticate, DB cu co the van giu trang thai loi.

Cach reset nhanh:

```powershell
Remove-Item .\data\accounts.db -ErrorAction SilentlyContinue
python -m src.x_cookie_scrape setup-cookies
python -m src.x_cookie_scrape list-accounts
```

Neu khong dung proxy, dam bao `data/account_proxies.json` la object rong truoc khi reset DB:

```json
{}
```

Luu y:

- Dung tai khoan phu, khong dung account chinh.
- Volume nho (duoi khoang 500 tweet/ngay) thuong on dinh hon.
- Cookie GraphQL co rui ro ToS cua X, chi nen dung cho muc dich ca nhan/thu nghiem.
- Proxy chet/timeout la nguyen nhan pho bien khien crawl chay lau hoac bao loi SSL.

Trong thuc te, de lay Posts tu X hay dung `src/x_api_official.py` (on dinh, tra phi) hoac `src/x_cookie_scrape.py` (mien phi, rui ro ToS - nen dung qua UI cho de quan ly).
