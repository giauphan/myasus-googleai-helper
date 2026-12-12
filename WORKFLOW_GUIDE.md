# MyASUS Google AI Helper — Fast Workflow, Proxy Guard & Account Guide

> Covers the modular CLI workflow in `myasus-googleai-helper/` (`redeem_worker.py`, `account_manager.py`, `device_inject.py`), `config/` layout, Proxy Guard v1.42.0, Upstash Redis sync, and multi-VM sharding.

---

## ⚡ QUICK START — 3 COMMANDS RIÊNG BIỆT (COPY & CHẠY)

> **Lưu ý:** Mở PowerShell bằng **Run as Administrator** tại `myasus-googleai-helper\`.

### 1) Tạo sẵn tài khoản ASUS bằng Camoufox (tách riêng, hỗ trợ OTP & `--tw`)
```powershell
python .\account_manager.py --create-account --count 30 --camoufox --tw
```
*(Thêm `--proxy-guard` nếu muốn xoay proxy round-robin `VN,US,JP,UK` theo `config\accounts_config.json`.)*

### 2) Đăng ký sản phẩm (`devices.txt`) vào tài khoản bằng Camoufox (tách riêng, tự đồng bộ `device_state.json` + Redis)
```powershell
python .\account_manager.py --add-products --tw
```
*(Có thể thêm `--proxy-guard`, `--limit 20`, hoặc `--no-redis`.)*

### 3) Chạy Redeem hàng loạt trên MyASUS (`redeem_worker.py` tự bỏ qua bước đăng ký cho các SN đã đăng ký ở Bước 2)
* **Chạy 1 máy (hoặc nhiều VM cùng nối Upstash Redis trong `config\.env` / `config\accounts_config.json`):**
```powershell
python .\redeem_worker.py --proxy-guard --device-delay 3 --post-reg-wait 5 --transient-retries 2 --transient-delay 8
```
* *(Khi thêm SN mới vào `devices.txt` từ 1 máy, chạy lệnh này để đẩy list mới lên Redis cho mọi VM khác tự kéo về; thêm `--watch-redis` nếu muốn VM tự đợi SN mới 15s/lần):*
```powershell
python .\redeem_worker.py --push-devices
```
* *(Hoặc nếu **không** dùng Redis và muốn chia tay 3 VM trên cùng `devices.txt`, đổi `--shard 1/3`, `2/3`, `3/3` trên từng VM):*
```powershell
python .\redeem_worker.py --shard 1/3 --proxy-guard --device-delay 3 --post-reg-wait 5
```

### Kiểm tra nhanh (Doctor / Proxy / Redis / Tiến độ)
```powershell
python .\account_manager.py --doctor
python .\account_manager.py --proxy-guard --proxy-country VN --check-proxy
python .\redeem_worker.py --check-redis
python .\redeem_worker.py --status
```

---

---

## 1. Prerequisites & Automated Setup (Windows 11 x64)

1. **Administrator PowerShell**: `device_inject.py` opens `AsusMyASUS.exe` with `PROCESS_VM_READ | PROCESS_VM_WRITE` — run PowerShell **as Administrator** inside `myasus-googleai-helper\`.
2. **One-Command Setup** (auto-installs Python 3.11 x64 if missing, installs `requirements.txt` including `requests`, `cryptography`, `camoufox`, downloads the Camoufox browser via `python -m camoufox fetch`, and verifies configs):
   ```powershell
   powershell -ExecutionPolicy Bypass -File .\setup.ps1
   ```
3. **MyASUS App** (for Command 3 `redeem_worker.py`): Installed from Microsoft Store, region set to HK/International, language Traditional Chinese (HK), signed in at least once to **Member Center -> Member Exclusive Coupons**.
4. **WebView2 CDP (Recommended for Background Login/OTP/Ticket)**:
   ```powershell
   reg add "HKCU\Software\Policies\Microsoft\Edge\WebView2\AdditionalBrowserArguments" /v "*" /t REG_SZ /d "--remote-debugging-port=9222 --remote-allow-origins=*" /f
   ```
   Restart MyASUS once after adding the registry policy.
5. **System Health Check (5 parallel probes)**:
   ```powershell
   python .\account_manager.py --doctor
   ```

---

## 2. Configuration (`config\accounts_config.json` & `config\.env`)

Copy `config\accounts_config.example.json` to `config\accounts_config.json` (and optionally `config\.env.example` to `config\.env` for `MYASUS_REDIS_URL` / `PROXY_GUARD_URL`):

```json
{
  "imap_host": "imap.gmail.com",
  "imap_port": 993,
  "gmail_user": "your_main_gmail@gmail.com",
  "gmail_app_password": "xxxx xxxx xxxx xxxx",
  "email_domain": "domain.example",
  "email_prefix": "asus",
  "default_account_password": "ChangeMe_StrongPass!2026",
  "max_devices_per_account": 2,
  "otp_timeout_sec": 120,
  "otp_poll_interval_sec": 3.0,
  "proxy": {
    "enabled": false,
    "use_proxy_guard": true,
    "proxy_guard_url": "https://domain.example/custom/proxy-guard",
    "country": "VN,US,JP,UK",
    "strategy": "round_robin",
    "pool": "residential",
    "tag": "",
    "session_id": "",
    "mode": "upstream",
    "fallback_proxy": "",
    "fallback_file": "",
    "rotate_per_device": false,
    "apply_system_proxy": true
  },
  "redis": {
    "enabled": false,
    "url": "",
    "tls": true,
    "prefix": "myasus",
    "lock_ttl_sec": 300,
    "worker_id": ""
  }
}
```

- Set `MYASUS_REDIS_URL` and `PROXY_GUARD_URL` in `config\.env` (loaded automatically by both `account_manager.py` and `redeem_worker.py`).
- `"country": "VN,US,JP,UK"` enables **round-robin country rotation** across `VN -> US -> JP -> UK -> VN` on every `start()` / `rotate()`, automatically trying the next country if one pool is unavailable.
- `"pool": "residential"` routes Proxy Guard leases through the residential proxy pool (`--proxy-pool residential`, or pass `--proxy-pool all` to clear pool filtering for a run; also configurable via `PROXY_GUARD_POOL` in `config\.env`).
- Any CLI flag (`--proxy-country`, `--proxy-strategy`, `--proxy-pool`, `--proxy`, `--proxy-file`) overrides `accounts_config.json`; pass `--no-proxy` to disable proxy for a single run.
- **Pre-flight Proxy Check & Safe Fallback**: Before running, `start_and_verify()` probes both exit IP (`api.ipify.org`) and ASUS SSO (`https://account.asus.com/`) through the local relay, rotating dead nodes automatically; if all attempts fail, it turns off the proxy (`none`) and runs direct.
- **Stale WinINET Cleanup**: Both CLIs automatically detect and clear any dead `127.0.0.1:<port>` WinINET proxy left behind after a `Ctrl+C` / crash. When using `--camoufox` or `--add-products`, proxy is applied at the Camoufox browser level without modifying Windows WinINET.

---

## 3. Proxy Guard Commands

```powershell
# Verify Proxy Guard lease, live exit IP, and account.asus.com reachability
python .\account_manager.py --proxy-guard --check-proxy
python .\redeem_worker.py --proxy-guard --proxy-country VN,US,JP,UK --proxy-strategy round_robin --check-proxy

# Run with direct/fallback proxy or proxy list file (proxies.txt)
python .\redeem_worker.py --proxy "http://user:pass@host:port" --check-proxy
python .\redeem_worker.py --proxy-guard --proxy-file .\proxies.txt
```

Supported Proxy Guard strategies: `round_robin` (default), `lowest_failures`, `sticky_session`, `random`.
Health telemetry (`success`, `407`, `429`/`403`) is reported automatically back to `POST /proxies/report`.

---

## 4. Account Pool & Product Registration (`account_manager.py`)

```powershell
# View account pool & registered device counts (2 max/account)
python .\account_manager.py --list

# Command 1: Pre-create 30 ASUS accounts via Camoufox (Taiwan signup + Gmail IMAP 6-box OTP)
python .\account_manager.py --create-account --count 30 --camoufox --tw
# (Optional: add --proxy-guard for browser-level Proxy Guard, --signup-url <url>, or --headless)

# Command 2: Batch-register unregistered SNs from devices.txt (+ Redis) via Camoufox
python .\account_manager.py --add-products --tw
# (Optional: --limit 10, --devices devices.txt, --proxy-guard, --no-redis)

# Add an existing ASUS account manually
python .\account_manager.py --add user@example.com --password "YourPassword"

# List registered products on an account (auto-switches MyASUS & extracts aticket via CDP)
python .\account_manager.py --account user@example.com --list-products

# Preview & delete all registered products except a specific redeemed SN
python .\account_manager.py --account user@example.com --delete-all-products --keep-sn W1N0CV13Z92305E --dry-run
python .\account_manager.py --account user@example.com --delete-all-products --keep-sn W1N0CV13Z92305E
```

- `--create-account --camoufox --tw` automatically detects validation/form errors (`email格式錯誤`, `ParameterIsRequired`, etc.), resets cookies/page (`about:blank` -> `signup.aspx`), retries cleanly, and fills 6-box Gmail IMAP OTPs.
- `--add-products --tw` logs into each account with free slots (`< max_devices`) via `signin.aspx`, registers SNs on `product_reg.aspx`, reads the exact `ProductApi/RegProduct` JSON response (`StatusCode=0` -> `registered`, `StatusCode=3` -> `other_account`), updates `device_state.json` + `accounts.json`, and syncs `myasus:devices` + `myasus:state` with Upstash Redis.
- Deleting non-redeemed SNs resets them to `new` in `device_state.json`.
- Deleting already-`redeemed` SNs keeps `status: "redeemed"` and the offer link cached while clearing the old account binding so `redeem_worker.py` never re-registers them on another account.

---

## 5. Fast Batch Redeem (`redeem_worker.py`)

### Recommended Single-PC / Multi-VM Fast Run
1. Pre-create accounts beforehand (`account_manager.py --create-account --count 30 --camoufox --tw`) — `redeem_worker.py` does **not** create new accounts inline.
2. *(Recommended)* Pre-register SNs beforehand (`account_manager.py --add-products --tw`) so `redeem_worker.py` skips registration (`skip_reg=True`) and goes straight to claiming offers.
3. Run `redeem_worker.py` in an **Administrator PowerShell**:
   ```powershell
   python .\redeem_worker.py --proxy-guard --device-delay 3 --post-reg-wait 5 --transient-retries 2 --transient-delay 8
   ```
   - `device_inject.py daemon` stays resident throughout the batch, caching the `MemProc` handle and `UserCenterPluginModel` pointers so subsequent devices inject in milliseconds without rescanning memory.
   - Runnable devices are grouped by `(account, sub)` (`pro` together, `plus` together) to minimize tab switching.

### Upstash Redis Online Multi-VM Coordination (Recommended)
Set `MYASUS_REDIS_URL` in `config\.env` on every VM:
- `python .\redeem_worker.py --push-devices`: Push local `devices.txt` to `myasus:devices` so all other VMs pull new SNs automatically.
- `python .\redeem_worker.py --check-redis`: Verify TLS connection and `myasus:state` entry count.
- `python .\redeem_worker.py --watch-redis`: Keep polling Redis every 15s for newly pushed devices once the queue empties.
- Each worker atomically claims SNs via `SET NX EX` locks so two VMs never process the same SN simultaneously.
- By default `redeem_worker.py` only processes the SNs in its own `devices.txt` and reads/writes just those SNs on Redis (`HMGET`); it does **not** download the whole shared device list or state. Pass `--redis-pull-devices` (or `--watch-redis`) to also pull devices that other VMs pushed to `myasus:devices`; `--no-redis` disables Redis completely.
- `python .\redeem_cli.py --proxy-guard --device-delay 3 --post-reg-wait 5 --transient-retries 2 --transient-delay 8`: Redis-driven entry point. It takes the device list from `myasus:devices` (ignores `devices.txt`; add `--redis-pull-devices` to merge both instead) and accepts every `redeem_worker.py` option.

### Offline Multi-VM Sharding (`--shard K/N`)
If not using Redis, split `devices.txt` across separate VMs/PCs using `--shard K/N`:

```powershell
# VM 1 (processes 1/3 of devices.txt)
python .\redeem_worker.py --shard 1/3 --proxy-guard --device-delay 3 --post-reg-wait 5

# VM 2 (processes 2/3 of devices.txt)
python .\redeem_worker.py --shard 2/3 --proxy-guard --device-delay 3 --post-reg-wait 5

# VM 3 (processes 3/3 of devices.txt)
python .\redeem_worker.py --shard 3/3 --proxy-guard --device-delay 3 --post-reg-wait 5
```

### Other Useful Flags
- `--status`: Print `device_state.json`, `accounts.json`, and regenerate `asus-gemini/device_status_report.csv`.
- `--sub pro` or `--sub plus`: Filter batch by subscription tier.
- `--only-wait24`: Process only devices whose 24-hour eligibility cooldown has elapsed.
- `--only-retry`: Retry only `retry_later` devices.
- `--force-retry`: Ignore cooldowns/failure cache and retry.

---

## 6. Logs & Output Files

- `logs/redeem_worker.log` & `logs/inject.log`: Worker and injector logs.
- `device_state.json`: Cached SN status (`new`, `registered`, `wait_24h`, `redeemed`, `invalid_cn`, `other_account`, `retry_later`).
- `asus-gemini/asus subscriptuon gemini.csv`: Claimed Google AI Pro / Plus activation links.
- `asus-gemini/device_status_report.csv`: Per-device status report (`SN,MODEL,type,status,short message`).
