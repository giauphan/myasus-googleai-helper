# Repository Rules (`myasus-googleai-helper`)

## 1. Security & GitHub Push Policy (MANDATORY)

- **NEVER commit or push real/private domains to GitHub.**
  - Do not hardcode or include real gateway domains (`PROXY_GUARD_URL` / `proxy_guard_url`), private email catch-all domains (`email_domain`), real Redis/Upstash hostnames or tokens (`MYASUS_REDIS_URL` / `redis.url`), real Gmail addresses, App Passwords, or production account passwords in any tracked file (`*.py`, `*.ps1`, `*.md`, `*.example.*`, `tests/*`, docs, or comments).
- **Use placeholders only in tracked files:**
  - Proxy Guard URL: `https://domain.example/custom/proxy-guard`
  - Catch-all email domain: `domain.example` (e.g. `asus1@domain.example`)
  - Redis URL: `rediss://default:YOUR_UPSTASH_PASSWORD@your-redis-host.upstash.io:6379`
  - Gmail / passwords: `your_main_gmail@gmail.com`, `xxxx xxxx xxxx xxxx`, `ChangeMe_StrongPass!2026`
- **Keep all real values strictly in gitignored runtime files:**
  - `config/.env`
  - `config/accounts_config.json`
  - `config/accounts.json`, `device_state.json`, `devices.txt`, `kv_extract.json`, `asus-gemini/`
  - Never run `git add -f` on gitignored config or state files.
- **Git Hook Enforcement:**
  - Keep `.githooks/` active (`git config core.hooksPath .githooks`).
  - Both `.githooks/pre-commit` and `.githooks/pre-push` run `.githooks/check_no_real_domains.sh` to block commits or pushes containing real domains, private endpoints, or credentials.

## 2. Project Structure & Workflows

- Entrypoints:
  - `account_manager.py` -> `app/presentation/account_cli.py`
  - `redeem_worker.py` -> `app/presentation/redeem_cli.py`
- Layers: `app/domain/` (models, parsers, policies), `app/application/` (usecases), `app/infrastructure/` (Camoufox, WebView2 CDP, PowerShell UIA, Proxy Guard, Redis, Gmail IMAP, storage), `app/presentation/` (CLIs).
- Keep the 3 operational flows separated:
  1. Account creation: `python .\account_manager.py --create-account --count 30 --camoufox --tw`
  2. Product registration: `python .\account_manager.py --add-products --tw --proxy-guard`
  3. Offer claiming: `python .\redeem_worker.py --proxy-guard --device-delay 3 --post-reg-wait 5 --transient-retries 2 --transient-delay 8`
- Always compile changed Python files (`python -m py_compile ...`) and run relevant isolated checks before finishing a task.
