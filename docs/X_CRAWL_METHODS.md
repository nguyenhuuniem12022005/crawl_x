# Tai lieu: Cac cach lay du lieu tu X (Twitter)

Tai lieu nay tong hop cac phuong phap lay Posts/timeline/search tu X, kem uu nhuoc diem va khi nao nen dung. Cap nhat theo thuc te 2026.

## Doc nhanh

| # | Phuong phap | Chi phi | On dinh | Can account X | Co trong repo |
|---|-------------|---------|---------|---------------|---------------|
| 1 | X API v2 chinh thuc | Tra phi | Cao | Khong (Bearer token) | `src/x_api_official.py` |
| 2 | Cookie + GraphQL (twscrape) | Mien phi | Trung binh | Co (cookie session) | `src/x_cookie_scrape.py` |
| 3 | Export archive ca nhan | Mien phi | Rat cao | Co (cua ban) | Khong |
| 4 | Pool nhieu account | Mien phi + proxy | Thap-Trung binh | Nhieu account | Khong (twscrape ho tro pool) |
| 5 | Dich vu hosted (Apify, v.v.) | Tra phi | Trung binh-Cao | Khong (vendor quan ly) | Khong |
| 6 | Dataset / Archive cong khai | Mien phi | Cao (lich su) | Khong | Khong |
| 7 | Google/Bing index | Mien phi | Thap | Khong | Khong |
| 8 | Google Alerts / nguon gian tiep | Mien phi | Trung binh | Khong | Khong |
| 9 | Nitter / snscrape / twint | - | Da chet | - | Khong |

---

## 1. X API v2 chinh thuc

Mo ta: Dung endpoint tai lieu hoa cua X (`api.x.com/2`), xac thuc bang Bearer Token.

Script trong repo: `src/x_api_official.py`

Vi du:

```powershell
python -m src.x_api_official search --query "openai lang:vi" --limit 50 --output data/out.jsonl
```

Uu diem:

- On dinh nhat trong cac cach dang co.
- Output co cau truc JSON, co pagination va rate limit header ro rang.
- Khong can dang nhap X bang tai khoan ca nhan.
- Ho tro search, timeline, user lookup va filter thoi gian.

Nhuoc diem:

- Can X Developer Account va Bearer Token.
- Co chi phi khi chay volume lon.
- Recent Search chi lay duoc khoang thoi gian gan day theo gioi han endpoint.

Phu hop khi:

- Can chay production, cron job, pipeline on dinh.
- Can du lieu co cau truc va kha nang audit tot.

---

## 2. Cookie + GraphQL (twscrape)

Mo ta: Dung cookie session tu trinh duyet (`auth_token`, `ct0`) de goi GraphQL noi bo ma web X dung.

Script trong repo: `src/x_cookie_scrape.py`

Vi du:

```powershell
python -m src.x_cookie_scrape search --query "openai lang:vi" --limit 50 --output data/out.jsonl
```

Uu diem:

- Mien phi, khong can X Developer Account.
- Lay duoc search, timeline va profile.
- Output JSONL day du: text, metrics, author.
- Volume nho thuong chay on voi account phu.

Nhuoc diem:

- Co rui ro ToS cua X.
- Cookie co quyen dang nhap day du, can bao mat ky.
- Can maintain khi X doi GraphQL.
- Khong on dinh bang API chinh thuc cho production.

Phu hop khi:

- Crawl ca nhan, thu nghiem, volume nho.
- Chap nhan dung account phu va quan ly rui ro cookie/proxy.

---

## 3. Export archive du lieu ca nhan

Mo ta: Trong X vao Settings -> Your account -> Download an archive. X se tao file archive chua du lieu cua chinh tai khoan do.

Uu diem:

- Mien phi va an toan nhat neu chi can du lieu cua chinh ban.
- Khong lo bi block automation.

Nhuoc diem:

- Chi co du lieu cua ban.
- Khong real-time.

---

## 4. Pool nhieu account

Mo ta: Dung nhieu account de phan tan rate limit va tang throughput. `twscrape` co san `AccountsPool`.

Uu diem:

- Tang throughput ly thuyet.
- Phan tan rate limit tren nhieu session.

Nhuoc diem:

- Kho tao va giu account.
- Can proxy tot neu scale.
- Van co rui ro ToS.

---

## 5. Dich vu hosted

Mo ta: Dung dich vu nhu Apify de vendor quan ly scraper, cookie va proxy.

Uu diem:

- Setup nhanh.
- It phai maintain code khi X doi API/noi bo.

Nhuoc diem:

- Co chi phi khi scale.
- Phu thuoc vendor.
- Du lieu di qua ben thu ba.

---

## 6. Dataset / Archive cong khai

Mo ta: Dung dataset co san tu Kaggle, Internet Archive hoac cac nghien cuu da crawl san.

Phu hop khi:

- Nghien cuu lich su.
- Khong can du lieu real-time.

---

## 7. Google / Bing index

Mo ta: Tim `site:x.com "keyword"` tren search engine va lay ket qua gian tiep.

Nhuoc diem:

- Thieu tweet.
- Khong co metrics day du.
- Khong kiem soat duoc coverage.

---

## 8. Google Alerts / nguon gian tiep

Mo ta: Theo doi keyword qua Google Alerts, Reddit, Telegram hoac newsletter. Cach nay khong lay raw JSON tu X.

---

## 9. Cac cach da chet / khong nen dung

| Cong cu / cach | Trang thai | Ghi chu |
|----------------|------------|---------|
| `snscrape` | Broken | Endpoint cu bi X vo |
| `twint` | Unmaintained | Tu khoang 2023 |
| `Nitter / RSS mirror` | Hau het chet | X chan instance |
| `Guest token khong auth` | Khong on dinh | X patch lien tuc |
| `Bypass robots.txt + HTML` | Fail | Login wall + SPA |

---

## Bang quyet dinh nhanh

- Tweet cua chinh toi: Export archive.
- Search / timeline, ca nhan, it tweet: `src/x_cookie_scrape.py`.
- Search / timeline, production, on dinh: `src/x_api_official.py`.
- Khong muon tu code/maintain: dich vu hosted.
- Nghien cuu lich su: dataset cong khai.
- Chi theo doi chu de, khong can raw JSON: Google Alerts / nguon gian tiep.

---

## Lien ket trong repo

| File | Vai tro |
|------|---------|
| `src/x_api_official.py` | API chinh thuc |
| `src/x_cookie_scrape.py` | Cookie GraphQL |
| `src/x_crawl_ui.py` | Web UI quan ly account/proxy va chay job crawl |
| `.env.example` | Mau cau hinh token/cookie |
| `README.md` | Huong dan chay nhanh |

---

Tom tat: Khong co cach nao vua mien phi, vua on dinh lau dai, vua search real-time, vua khong can API/cookie ma van hop ToS. Chon cach theo uu tien: an toan phap ly (API/export) hoac mien phi + chap nhan rui ro (cookie GraphQL).
