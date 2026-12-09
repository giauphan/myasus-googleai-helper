# MyASUS × Google AI Helper

> **Scope:** Windows 10/11 x64 with Microsoft Store **MyASUS** installed (region = HK/International, language = Traditional Chinese HK) for offer claiming, plus **Camoufox** for standalone ASUS account creation and product registration.
> See [WORKFLOW_GUIDE.md](WORKFLOW_GUIDE.md) for the full multi-VM, Proxy Guard, and Redis reference.

## Quick Setup (New Windows PC)

Open PowerShell **as Administrator** inside `myasus-googleai-helper\`:

### 1. Base Environment & Python Dependencies
```powershell
powershell -ExecutionPolicy Bypass -File .\setup.ps1
```
*(Or double-click `setup.bat`. Requires 64-bit Python 3.10+.)*

### 2. Install Camoufox (for Account Creation & Product Registration)
```powershell
pip install -U camoufox
python -m camoufox fetch
```

### 3. Configure `config\`
1. Copy `config\accounts_config.example.json` -> `config\accounts_config.json` and fill in:
   - `gmail_user`, `gmail_app_password` (16-char Google App Password for IMAP OTP)
   - `email_domain`, `email_prefix`, `default_account_password`
   - `proxy` settings (default round-robin `"country": "VN,US,JP,UK"`)
2. Copy `config\.env.example` -> `config\.env` and fill in:
   - `MYASUS_REDIS_URL` (Upstash Redis TLS URL for multi-VM sync)
   - `PROXY_GUARD_URL` (Toolcase Gateway Proxy Guard URL)
3. *(Optional)* Enable WebView2 CDP for background MyASUS login/OTP/ticket capture, then restart MyASUS once:
   ```powershell
   reg add "HKCU\Software\Policies\Microsoft\Edge\WebView2\AdditionalBrowserArguments" /v "*" /t REG_SZ /d "--remote-debugging-port=9222 --remote-allow-origins=*" /f
   ```

### 4. Verify Setup
```powershell
python .\account_manager.py --doctor
python .\account_manager.py --proxy-guard --check-proxy
python .\redeem_worker.py --check-redis
```

## 3 Separate Commands (Workflow)

```powershell
# 1) Create ASUS accounts via Camoufox (with Gmail IMAP 6-box OTP)
python .\account_manager.py --create-account --count 30 --camoufox --tw

# 2) Register SNs from devices.txt to accounts via Camoufox (syncs device_state.json + Redis)
python .\account_manager.py --add-products --tw

# 3) Claim Google AI offers in MyASUS (skips already-registered SNs)
python .\redeem_worker.py --proxy-guard --device-delay 3 --post-reg-wait 5 --transient-retries 2 --transient-delay 8
```

- Push updated `devices.txt` to Redis for all worker VMs: `python .\redeem_worker.py --push-devices`
- Check progress: `python .\redeem_worker.py --status`
- Add `--proxy-guard` to Command 1 or 2 to route Camoufox through the local Proxy Guard relay (`VN,US,JP,UK` round-robin; falls back to direct if all proxies fail).

## Project Structure & Components

| Path | Role |
|---|---|
| `account_manager.py` | CLI entrypoint for `--create-account` (Camoufox/MyASUS), `--add-products` (Camoufox), `--list`, `--doctor`, `--list-products` / `--delete-product`, and `--check-proxy` |
| `redeem_worker.py` | Batch offer-claim worker (`device_inject` watch + MyASUS UIA/CDP + Proxy Guard + Upstash Redis sync) |
| `device_inject.py` | **Memory injection engine v2**: patches `CurrentDeviceSN` / `CurrentDeviceModel` .NET String pointers in `AsusMyASUS.exe` |
| `asus_googleai_oneclick.py` | One-click helper to switch MyASUS region to HK and check eligibility |
| `myasus_protocol.py` | Direct protocol probe (`ActivityList`, `Content.jwt`) |
| `app/` | Modular layers (`domain/`, `application/`, `infrastructure/`, `presentation/`): Camoufox driver, WebView2 CDP, PowerShell UIA, Proxy Guard relay, Redis sync, Gmail IMAP OTP |
| `config/` | Runtime configuration: `accounts_config.json`, `accounts.json`, `.env`, `eligible_models.json`, `kv_extract.example.json` |
| `devices.txt` | Input device list (`sn,model,cn`) |
| `setup.ps1` / `setup.bat` | Portable Windows environment setup & verification scripts |
| `WORKFLOW_GUIDE.md` | Full operator guide (Proxy Guard, Redis multi-VM sharding, troubleshooting) |

---

## Original Technical Reference (MyASUS v2 Injection & Protocol)

> **適用範圍**：本工具只用於 **ASUS（華碩）主板 / 華碩整機**，且已安裝並登入 Microsoft Store 版 MyASUS。
> MyASUS 讀設備資訊依賴 ASUS System Control Interface 驅動與 ASUSTeK WMI/ACPI 接口，非華碩硬件取不到序號與機型，
> 工具會在第一步（找不到 MyASUS 包）直接退出。支援 ASUS 筆記本、ASUS 台式整機、ASUS 主板自裝機。

華碩 2026 年「買指定筆記本送 Google AI Pro / Google AI Plus」的兌換入口只存在於 MyASUS 客戶端的
「使用者中心 → 會員專屬優惠券」裡，而且必須同時滿足三個條件才會真的發出資格查詢：

1. **客戶端地區 = HK/國際版** — 國行安裝默認 `crm_config.json` 是 `"region":"CN"`
2. **介面語言 = 繁體中文（香港）** — 否則 `RegionCode` 取到 `en`，`GetPromotion` 直接 NullReference，
   `GoProValidate` 返回空 body，日誌只寫「JSON 字符串無效」，看起來像「沒券」
3. **已登入華碩帳號** — 未登入時同一個接口也是空響應

## 用法

### 方式一：打包版（免裝 Python）

解壓 `MyASUS_GoogleAI_Helper.zip`，裡面是兩個單文件 exe（首次啟動解包到 %TEMP%，慢一兩秒）：

| exe | 作用 |
|---|---|
| `MyASUS_GoogleAI_DIR.exe` | 切地區 HK → 換序號/機型 → 導航到券頁 → 讀 Result |
| `MyASUS_Redeem_Worker.exe` | 在券頁上循環點 Redeem、填 CN、抓激活鏈接 |

一鍵助手，雙擊後照提示走：

```
請輸入要用來查資格的 15 位序號（機器背面 / 包裝箱貼紙）
直接回車 = 用本機序號（只切地區）
```

兌換 worker（先在 App 裡停在「使用者中心 → 會員專屬優惠券」並登入）：

```bash
MyASUS_Redeem_Worker.exe --cn 4Y5F --sn T9NRCX05C44038B --no-engine --dry-run   # 先確認按鈕在
MyASUS_Redeem_Worker.exe --cn 4Y5F --sn T9NRCX05C44038B --no-engine --attempts 1
```

> 打包版裡沒有 `device_inject.py`，所以 worker 的 `--sn` 只用來命名激活鏈接文件；要換序號請先用 `DIR.exe` 注入，或改用源碼版跑 worker（源碼版會自己起注入守護）。

### 方式二：源碼

```bash
python asus_googleai_oneclick.py                    # 互動輸入序號
python asus_googleai_oneclick.py --sn T9NRCX05C44038B --watch 60
python asus_googleai_oneclick.py --sn T9NRCX05C44038B --model FA608PM   # SN 與機型一起換
python asus_googleai_oneclick.py --no-inject         # 只切地區，用本機序號查
python asus_googleai_oneclick.py --restore           # 還原地區設定
```

### 只跑注入引擎

```bash
python device_inject.py probe                        # 只看：字段在哪、現在填的是什麼
python device_inject.py patch --sn T9NRCX05C44038B  # 寫一次 + 讀回驗證
python device_inject.py watch --sn T9NRCX05C44038B --model-override FA608PM --duration 1800
python device_inject.py models --discover-models "FA608PM,GM5HG0A,FX608JMR"
```

引擎需要管理員權限（要跨完整性級別讀寫 `AsusMyASUS.exe`）。App 沒跑時加 `--launch`。

### 協議探針（不裝 App、不點 UI）

```bash
python myasus_protocol.py probe --sn T9NRCX05C44038B --model FA608PM --proxy http://127.0.0.1:7897
python myasus_protocol.py content --event Gemini_AI_Pro   # 拉官方活動 Content.jwt 看條款與名單
```

需要 `requests` + `cryptography`，以及 `kv_extract.json`（見文末）。

## 換序號是怎麼做的（v2）

### 一句話

不動任何字符串，只改 `UserCenterPluginModel` 裡兩個引用欄位的 **8 字節指針**，讓它指向一個新造的合法 .NET String：

```
寫入前： CurrentDeviceSN  ->  "本機真實 SN 字符串對象"
寫入後： CurrentDeviceSN  ->  "目標 SN 字符串對象"（現造，長度隨意）
```

### 為什麼不能改內容

.NET x64 的 `System.String` 佈局：

```
[0x00..0x07]  MethodTable*
[0x08..0x0B]  length (int32)
[0x0C..]      chars (UTF-16LE) + \0\0
```

兩條老路都走不通：

| 做法 | 結果 |
|---|---|
| 改字符內容 + 空格補齊 | 只能等長；服務端按整串比對，短了就是無效值 → `Result 11` |
| 改字符內容 + 改長度頭 | 對象邏輯尺寸變小，GC 沿對象鏈遍歷時算錯下一個對象地址 → `clr.dll 0xc0000005`，退出碼 `80131506` |

實測記錄（改長度頭版本）：`hits=74 / relinked=0 / failed=18`，之後進程反覆崩潰，事件檢視器：

```
AsusMyASUS.exe 3.0.0.0 / clr.dll 4.8.9300.0 / 0xc0000005
.NET Runtime：由於 .NET 運行時中出現內部錯誤，進程終止 … 退出代碼為 80131506
```

這是 CLR 自身崩潰，不是可捕獲的異常。

### v2 的做法：現造對象，只換指針

1. `VirtualAllocEx` 在目標進程分配一塊內存（默認 0x100 字節）；
2. 手工寫一個合法 String 對象：MethodTable 從同進程裡已有的同類字符串對象借（必須指向 `MEM_IMAGE` 區的真實類型表），
   然後寫 `length` 和 `chars`，長度與實際字符數一致；
3. 把 `CurrentDeviceSN` 欄位的 8 字節換成這個新對象的地址。

對象本身合法、引用只有一個、GC 完全感知不到差異 —— **長度問題就此消失**，任意長度的 SN、任意長度的機型名都能用。

### 字段怎麼定位

`UserCenterPluginModel` 裡 `CurrentDeviceSN`、`CurrentDeviceCN`、`CurrentDeviceModel` 是相鄰聲明的，形成六元組：

```
[SN][CN][Model][+8][+16][+24]     每個槽都是 String 引用
```

用「App 當前顯示的機型名」當錨點：

1. 全內存找 content == 機型的合法 String 對象（MethodTable 必須落在映像區、length 必須等於字符數）；
2. 全內存搜「值等於該對象基址」的 8 字節對齊槽 → 候選 Model 槽；
3. 校驗 Model 槽前後：`-16` 是 SN 槽、`-8` 是 CN 槽（CN 必須是空串），`+8/+16/+24` 也都是同 MethodTable 的 String；
4. 通過校驗的 `-16` 就是 CurrentDeviceSN 字段地址。

刻意不用「長得像 SN 的字符串」做泛判定 —— 那會把 `Project = "MyASUS"` 之類誤認成 SN 欄位。

### 為什麼要一直守著

MyASUS 進入使用者中心時可能**新建**一個 `UserCenterPluginModel`（SN 是空串），或者把字段重置回本機值。
所以引擎不是寫一次就走，而是默認每 20ms 校準一次（`--interval`），並且把所有發現的實例全部寫入。

券頁顯示「There are no events or coupons available」時：先確認 `device_inject.py probe` 能看到字段塊，再在 App 裡重新點一次
「會員專屬優惠券」讓它重新請求。

### 邊界

* 改動只在 MyASUS 進程內存裡，**重啟客戶端即完全恢復**，磁盤無痕；
* 每次 App 換 PID 需要重新 attach，引擎會自動跟隨；
* 目標 SN 必須是**沒被註冊過**且機型在活動名單內的序號 —— 這一條注入解決不了，是活動規則（一機一券、先註冊先得）。

## 券類型與返回碼

### 兩套接口，兩套碼表

**A. 客戶端本地調用 `AsusApi.Api.Redeem.GoProValidate`**（舊腳本讀 `AsusApi_*.log` 的那條）：

| Result | 含義 |
|---|---|
| 0 / 1 | 有資格，去 App 點領券 |
| 2 | 無資格：序號已被註冊，或機型不在活動名單 |

**B. REST `POST /api/Redemption/Event/ActivityList`**（協議探針走的那條）：

| Result | 含義 |
|---|---|
| 1 | 有資格且未兌換，`Events` 裡帶 EventKey |
| 11 | 這台 SN 不在活動名單（地區/機型不符） |
| 23 | Invalid model —— 機型字符串不對 |
| 25 | 後端忙 / 處理失敗，放慢再試 |

EventKey 與檔位：

| EventKey | 檔位 |
|---|---|
| `Gemini_AI_Pro` | Google AI Pro（5TB，US$19.99/月） |
| `Google_AI_Plus` | Google AI Plus（400GB，US$4.99/月） |

`RedeemState`：`1` = 可兌換；`2` / `3` = 已兌換、已請求或鎖定 —— 這時換帳號也沒用。
HTTP `429` = `Member/Token` 限流，停 10–30 分鐘或換節點。

## UI 自動化用到的控件

`redeem` 流程靠 UI Automation，控件靠 AutomationId / Name 定位（MyASUS 4.0.82.0 實測）：

| 控件 | 定位方式 | 用途 |
|---|---|---|
| `RedeemItemButton` | AutomationId | 券上的「Redeem」按鈕 |
| `CnTF` | AutomationId | Check Number 輸入框 |
| `SubmitBtn` | AutomationId | 提交 |
| `OKBtn` | AutomationId | 結果彈窗的確定 |
| `User Center` | Name | 側欄導航 |
| `Member exclusive coupons` | Name | 券頁 |

成功文案正則：`successful|Success!|Redeem code|redeem code|Congratulations|Open Google|Redemption complete`；
失敗文案：`Redemption failed|backend|Error message|Please try again`。
兌換成功後客戶端會把 Google 兌換鏈接放進剪貼板，想抓就讀 `Get-Clipboard`，存成 `activation_link_<SN>.txt`。

## 兌換 worker

`redeem_worker.py` 把「點 Redeem → 填 Check Number → 提交 → 等結果 → 抓激活鏈接」跑成循環，券到手就落盤。

```bash
python redeem_worker.py --cn FLD7 --sn T9NRCX05C44038B --model FA608PM
python redeem_worker.py --cn FLD7 --sn XXX --attempts 20 --interval 0.3
python redeem_worker.py --cn FLD7 --sn XXX --dry-run   # 只確認 RedeemItemButton 在，不點
python redeem_worker.py --cn FLD7 --ps1-only           # 只吐出 ps1，自己改
```

| 參數 | 說明 |
|---|---|
| `--cn` | Check Number，4 位字母數字（必填） |
| `--sn` | 注入的目標 SN，同時用來命名激活鏈接文件 |
| `--model` / `--model-override` | 原樣傳給注入引擎 |
| `--attempts` | 0 = 無限，默認 0 |
| `--interval` | 兩輪之間間隔秒，默認 0.3 |
| `--submit-delay` | 填完 CN 到點提交的等待，默認 0.8 |
| `--dry-run` | 只找控件不點，用來確認 UI 沒改版 |
| `--no-engine` | 不自動起 `device_inject watch`（已經在別處跑著時用） |
| `--ps1-only` | 只生成 `redeem_loop_generated.ps1`，不執行 |

流程：

1. 檢查 `AsusMyASUS.exe` 是否在跑，不在直接退出（退出碼 3）
2. 起 `device_inject.py watch --sn ... --quiet` 守住字段（`--no-engine` 可關）
3. 生成帶 BOM 的臨時 `.ps1` 並執行，逐行轉發日誌到 `redeem_worker.log`
4. 命中成功文案 → 讀剪貼板 → `activation_link_<SN>.txt` → 打印 `ACTIVATION_LINK=...` → 退出碼 0
5. Ctrl+C → 寫 `redeem.stop`，當前一輪結束後退出，並清掉臨時 ps1

為什麼是 PowerShell 不是純 Python：控件樹要走 UI Automation，PowerShell 自帶 `UIAutomationClient` / `UIAutomationTypes` 兩套程序集，不用裝 pywin32 / comtypes；Python 只管參數、進程、注入守護和落盤。

失敗基本是三類：券已鎖（`redeem_state=3`）、CN 不對、機型不在名單（Result 11 / 23）。日誌裡 `attempt N: failed: ...` 後面就是彈窗原文。

## 常見坑

| 現象 | 原因 | 處理 |
|---|---|---|
| 券頁一直 no events | App 新建了 `UserCenterPluginModel`，SN 是空串 | 引擎持續校準 + App 裡重點一次券頁 |
| `Result 11` | SN 不在名單 / 地區不對 | 換序號；確認地區 HK、語言繁中（香港） |
| `Result 23` | 機型字符串不對 | `--model-override` 換成正確機型 |
| `Result 25` | 後端忙 | 放慢、隔幾分鐘再試 |
| HTTP 429 | `Member/Token` 按帳號限流 | 停 10–30 分鐘；UI 模式每兌換一次消耗一個 token，別連點 |
| 注入後 App 閃退 | 老版本等長/改長度頭方案 | 用 v2 引擎；`clr.dll 0xc0000005` 是 CLR 崩潰，重啟即恢復 |

## 環境

* Windows 10/11 (64-bit)
* Microsoft Store 版 MyASUS（測試版本 4.0.82.0，登入過一次）
* Python 3.10+ (64-bit)
* Camoufox (`pip install -U camoufox` + `python -m camoufox fetch`) 用於 `--create-account --camoufox` 與 `--add-products`
* 協議探針額外需要 `requests`、`cryptography`
* 能訪問 asus.com 的網路（或配置 Proxy Guard `VN,US,JP,UK`）

## 協議層要用的密鑰

`myasus_protocol.py` 需要 KVBox 混淆表與內嵌密文（`CommonValidate` / `MemberToken` / `ProductApi` 各一套）
以及對應的 RSA 公鑰。這些常量在 ASUS 客戶端二進制裡，不在本倉庫：把它們填進 `kv_extract.json`，結構見 `kv_extract.example.json`。

信封格式：`X-AST-Crypto-Version: 2`，body 為 `{Content, Data, Nonce, Tag, Timestamp}`，
AES-GCM-128 加密內層 JSON，AES key 用 RSA-OAEP-SHA256 封裝。

## 活動與機型名單

* 活動頁：https://www.asus.com/hk/content/asus-googleai/
* 條款：https://www.asus.com/support/faq/1057238/
* 合格機型名單（靜態 JSON，約 680 款）：https://dlcdnwebimgs.asus.com/files/media/202607/19800b40-fe82-4c4d-b0c7-96b2e9af5ff9/model.json
* 活動內容 JWT：`https://dlcdnets.asus.com/pub/ASUS/APService/Notebook/Redemption/MyASUS/{EventKey}/Content.jwt`

## 說明

本專案只做本地查詢與自動化操作，不含任何激活、綁卡、訂閱動作；兌換到的鏈接需要你本人登入 Google 完成後續。

## 友链

- [LINUX DO](https://linux.do/)：开放的开发者社区，本项目在此发布与交流。

## License

MIT
