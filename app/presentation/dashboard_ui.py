# -*- coding: utf-8 -*-
"""Embedded single-page dark dashboard UI for MyASUS Google AI Helper."""

DASHBOARD_HTML = r"""<!DOCTYPE html>
<html lang="vi">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>MyASUS Google AI Helper — Dashboard</title>
<style>
  :root {
    --bg: #0b0f17;
    --panel: #131a26;
    --panel-2: #1a2333;
    --border: #263248;
    --text: #e6edf7;
    --muted: #8b9bb4;
    --accent: #3b82f6;
    --accent-hover: #2563eb;
    --green: #10b981;
    --amber: #f59e0b;
    --red: #ef4444;
    --purple: #a855f7;
    --cyan: #06b6d4;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    background: var(--bg); color: var(--text); font-size: 14px; line-height: 1.45;
  }
  header {
    display: flex; align-items: center; justify-content: space-between; gap: 16px;
    padding: 14px 22px; background: var(--panel); border-bottom: 1px solid var(--border);
    position: sticky; top: 0; z-index: 20;
  }
  .brand { display: flex; align-items: center; gap: 10px; font-weight: 700; font-size: 16px; }
  .brand-dot { width: 10px; height: 10px; border-radius: 50%; background: var(--green); box-shadow: 0 0 8px var(--green); }
  .pill {
    display: inline-flex; align-items: center; gap: 6px; padding: 4px 10px;
    border-radius: 999px; font-size: 12px; background: var(--panel-2); border: 1px solid var(--border); color: var(--muted);
  }
  .pill.ok { color: #6ee7b7; border-color: rgba(16,185,129,0.4); }
  .pill.warn { color: #fcd34d; border-color: rgba(245,158,11,0.4); }
  .wrap { max-width: 1440px; margin: 0 auto; padding: 18px 22px 48px; }
  .kpis { display: grid; grid-template-columns: repeat(auto-fit, minmax(165px, 1fr)); gap: 12px; margin-bottom: 18px; }
  .kpi {
    background: var(--panel); border: 1px solid var(--border); border-radius: 10px;
    padding: 14px 16px;
  }
  .kpi-label { color: var(--muted); font-size: 12px; text-transform: uppercase; letter-spacing: 0.4px; }
  .kpi-val { font-size: 26px; font-weight: 700; margin-top: 4px; }
  .kpi-sub { font-size: 12px; color: var(--muted); margin-top: 2px; }
  .c-green { color: var(--green); }
  .c-purple { color: var(--purple); }
  .c-cyan { color: var(--cyan); }
  .c-amber { color: var(--amber); }
  .c-red { color: var(--red); }

  .tabs { display: flex; gap: 6px; border-bottom: 1px solid var(--border); margin-bottom: 16px; flex-wrap: wrap; }
  .tab {
    padding: 9px 15px; cursor: pointer; background: transparent; border: none;
    color: var(--muted); font-weight: 600; font-size: 13px; border-bottom: 2px solid transparent;
    transition: all .15s;
  }
  .tab:hover { color: var(--text); }
  .tab.active { color: var(--text); border-bottom-color: var(--accent); }
  .pane { display: none; }
  .pane.active { display: block; }

  .card {
    background: var(--panel); border: 1px solid var(--border); border-radius: 10px;
    padding: 16px; margin-bottom: 16px;
  }
  .toolbar { display: flex; flex-wrap: wrap; gap: 10px; align-items: center; margin-bottom: 12px; }
  input[type="text"], input[type="number"], select, textarea {
    background: var(--panel-2); color: var(--text); border: 1px solid var(--border);
    border-radius: 7px; padding: 7px 10px; font-size: 13px; outline: none;
  }
  input:focus, select:focus, textarea:focus { border-color: var(--accent); }
  textarea { width: 100%; font-family: ui-monospace, Consolas, monospace; min-height: 180px; resize: vertical; }
  button {
    background: var(--panel-2); color: var(--text); border: 1px solid var(--border);
    border-radius: 7px; padding: 7px 13px; font-size: 13px; font-weight: 600; cursor: pointer;
    transition: background .15s, border-color .15s;
  }
  button:hover { border-color: #3e5274; background: #222e42; }
  button.primary { background: var(--accent); border-color: var(--accent); color: #fff; }
  button.primary:hover { background: var(--accent-hover); }
  button.danger { background: rgba(239,68,68,0.16); border-color: rgba(239,68,68,0.45); color: #fca5a5; }
  button.danger:hover { background: rgba(239,68,68,0.28); }
  button.sm { padding: 4px 9px; font-size: 12px; }

  .table-wrap { overflow-x: auto; max-height: 62vh; overflow-y: auto; border: 1px solid var(--border); border-radius: 8px; }
  table { width: 100%; border-collapse: collapse; font-size: 13px; }
  th, td { padding: 8px 10px; border-bottom: 1px solid var(--border); text-align: left; white-space: nowrap; }
  th { position: sticky; top: 0; background: var(--panel-2); color: var(--muted); font-size: 12px; text-transform: uppercase; z-index: 2; }
  tr:hover td { background: rgba(59,130,246,0.06); }
  td.wrap-cell { white-space: normal; max-width: 340px; word-break: break-word; }
  a { color: #60a5fa; text-decoration: none; }
  a:hover { text-decoration: underline; }
  .mono { font-family: ui-monospace, Consolas, monospace; font-size: 12.5px; }

  .badge {
    display: inline-block; padding: 2px 8px; border-radius: 999px; font-size: 11px; font-weight: 700; text-transform: uppercase;
  }
  .b-pro { background: rgba(168,85,247,0.2); color: #d8b4fe; }
  .b-plus { background: rgba(6,182,212,0.2); color: #67e8f9; }
  .b-redeemed { background: rgba(16,185,129,0.2); color: #6ee7b7; }
  .b-retry_later, .b-wait_24h, .b-registered { background: rgba(245,158,11,0.2); color: #fcd34d; }
  .b-invalid_cn, .b-invalid_sn { background: rgba(239,68,68,0.2); color: #fca5a5; }
  tr.offer-used td { opacity: 0.55; }
  tr.offer-used td a { text-decoration: line-through; }
  .b-used { background: rgba(139,155,180,0.22); color: #9fb0c9; }
  .b-unused { background: rgba(16,185,129,0.2); color: #6ee7b7; }
  .b-no_offer, .b-other_account, .b-unprocessed, .b-ineligible { background: rgba(139,155,180,0.18); color: #9fb0c9; }

  .grid-2 { display: grid; grid-template-columns: repeat(auto-fit, minmax(360px, 1fr)); gap: 16px; }
  .form-row { display: flex; flex-wrap: wrap; gap: 10px; align-items: center; margin-bottom: 10px; }
  .form-row label { display: flex; flex-direction: column; gap: 4px; font-size: 12px; color: var(--muted); }
  .chk { flex-direction: row !important; align-items: center; gap: 6px !important; color: var(--text) !important; cursor: pointer; }
  pre.logbox {
    background: #070a10; border: 1px solid var(--border); border-radius: 8px; padding: 12px;
    height: 360px; overflow: auto; font-family: ui-monospace, Consolas, monospace; font-size: 12px;
    color: #cbd5e1; white-space: pre-wrap; word-break: break-word; margin: 0;
  }
  #toast {
    position: fixed; right: 20px; bottom: 20px; background: #1e293b; color: #f8fafc;
    border: 1px solid var(--accent); padding: 10px 16px; border-radius: 8px; font-size: 13px;
    display: none; z-index: 50; box-shadow: 0 8px 24px rgba(0,0,0,0.45);
  }
</style>
</head>
<body>
<header>
  <div class="brand">
    <span class="brand-dot" id="redisDot"></span>
    <span>MyASUS Google AI Helper</span>
    <span class="pill" id="redisStatus">Connecting...</span>
  </div>
  <div style="display:flex; gap:8px; align-items:center;">
    <span class="pill" id="lastUpdated">-</span>
    <button onclick="loadOverview()">Lam moi</button>
  </div>
</header>

<div class="wrap">
  <div class="kpis">
    <div class="kpi"><div class="kpi-label">Tong thiet bi</div><div class="kpi-val" id="kTotal">-</div><div class="kpi-sub" id="kSource">-</div></div>
    <div class="kpi"><div class="kpi-label">Da doi (Offers)</div><div class="kpi-val c-green" id="kRedeemed">-</div><div class="kpi-sub" id="kTiers">Pro: - | Plus: -</div></div>
    <div class="kpi"><div class="kpi-label">Retry / Cho 24h</div><div class="kpi-val c-amber" id="kRetry">-</div><div class="kpi-sub" id="kUnproc">Chua chay: -</div></div>
    <div class="kpi"><div class="kpi-label">Sai CN / Sai SN</div><div class="kpi-val c-red" id="kInvalid">-</div><div class="kpi-sub" id="kInvalidSub">CN: - | SN: -</div></div>
    <div class="kpi"><div class="kpi-label">No Offer</div><div class="kpi-val" id="kNoOffer">-</div><div class="kpi-sub">Het suat / Khong du DK</div></div>
    <div class="kpi"><div class="kpi-label">Tai khoan 0-Product</div><div class="kpi-val c-cyan" id="kAccZero">-</div><div class="kpi-sub" id="kAccCache">Cache session: -</div></div>
  </div>

  <div class="tabs">
    <button class="tab active" data-tab="offers">Offers (<span id="tOffers">0</span>)</button>
    <button class="tab" data-tab="devices">Thiet bi (<span id="tDevices">0</span>)</button>
    <button class="tab" data-tab="add">Them SN</button>
    <button class="tab" data-tab="accounts">Tai khoan &amp; Cache</button>
    <button class="tab" data-tab="runner">Chay Script &amp; Logs</button>
  </div>

  <!-- TAB 1: OFFERS -->
  <div class="pane active" id="pane-offers">
    <div class="card">
      <div class="toolbar">
        <input type="text" id="offerSearch" placeholder="Tim SN, model, link..." oninput="renderOffers()" style="min-width:240px;" />
        <select id="offerTier" onchange="renderOffers()">
          <option value="all">Tat ca goi</option>
          <option value="pro">Chi Pro</option>
          <option value="plus">Chi Plus</option>
        </select>
        <select id="offerUsedFilter" onchange="renderOffers()">
          <option value="all">Tat ca trang thai</option>
          <option value="unused">Chua dung</option>
          <option value="used">Da dung</option>
        </select>
        <button class="primary" onclick="copyAllOffers()">Copy tat ca link dang loc</button>
        <button onclick="window.location='/api/offers/export.csv'">Tai CSV</button>
      </div>
      <div class="table-wrap">
        <table>
          <thead><tr><th>#</th><th>Thoi gian</th><th>SN</th><th>Model</th><th>Goi</th><th>Trang thai</th><th>Link Offer</th><th>Tai khoan</th><th>Thao tac</th></tr></thead>
          <tbody id="offersBody"></tbody>
        </table>
      </div>
    </div>
  </div>

  <!-- TAB 2: DEVICES -->
  <div class="pane" id="pane-devices">
    <div class="card">
      <div class="toolbar">
        <input type="text" id="devSearch" placeholder="Tim SN, model, CN, message..." oninput="renderDevices()" style="min-width:260px;" />
        <select id="devStatus" onchange="renderDevices()">
          <option value="all">Tat ca trang thai</option>
          <option value="invalid_cn">invalid_cn (sai CN)</option>
          <option value="invalid_sn">invalid_sn (sai SN)</option>
          <option value="retry_later">retry_later</option>
          <option value="wait_24h">wait_24h</option>
          <option value="unprocessed">unprocessed</option>
          <option value="redeemed">redeemed</option>
          <option value="no_offer">no_offer</option>
          <option value="other_account">other_account</option>
        </select>
        <select id="devTier" onchange="renderDevices()">
          <option value="all">Tat ca goi</option>
          <option value="pro">pro</option>
          <option value="plus">plus</option>
          <option value="ineligible">ineligible</option>
        </select>
        <span class="pill" id="devCountLabel">0 dong</span>
      </div>
      <div class="table-wrap">
        <table>
          <thead><tr><th>SN</th><th>Model</th><th>CN</th><th>Goi</th><th>Trang thai</th><th>Tai khoan</th><th>Ghi chu / Link</th><th>Thao tac</th></tr></thead>
          <tbody id="devicesBody"></tbody>
        </table>
      </div>
    </div>
  </div>

  <!-- TAB 3: ADD DEVICES -->
  <div class="pane" id="pane-add">
    <div class="card">
      <h3 style="margin-top:0;">Them danh sach SN (tu dong bo dong thieu CN, chuan hoa model &amp; push Redis)</h3>
      <textarea id="addCsvInput" placeholder="sn,model,cn&#10;T6NRKD01505923E,ASUS ROG Strix G18 G815LR-S9002W,GXA6"></textarea>
      <div class="toolbar" style="margin-top:12px;">
        <button class="primary" onclick="submitAddDevices()">Them &amp; Dong bo Redis</button>
        <button onclick="document.getElementById('addCsvInput').value=''">Xoa o nhap</button>
      </div>
      <pre class="logbox" id="addResult" style="height:180px;">Chua co thao tac.</pre>
    </div>
  </div>

  <!-- TAB 4: ACCOUNTS & SESSION CACHE -->
  <div class="pane" id="pane-accounts">
    <div class="grid-2">
      <div class="card">
        <h3 style="margin-top:0;">Phien dang nhap dang cache (config/session_cache.json)</h3>
        <div class="table-wrap" style="max-height:50vh;">
          <table>
            <thead><tr><th>Email</th><th>CusId</th><th>JWT con lai</th><th>Lan dung cuoi</th><th></th></tr></thead>
            <tbody id="sessionsBody"></tbody>
          </table>
        </div>
      </div>
      <div class="card">
        <h3 style="margin-top:0;">Tong quan pool tai khoan (config/accounts.json)</h3>
        <div id="accSummary" style="margin-bottom:12px; color:var(--muted);">-</div>
        <div class="table-wrap" style="max-height:46vh;">
          <table>
            <thead><tr><th>Email</th><th>Trang thai</th><th>So may</th><th>Cache</th></tr></thead>
            <tbody id="accountsBody"></tbody>
          </table>
        </div>
      </div>
    </div>
  </div>

  <!-- TAB 5: RUNNER & LOGS -->
  <div class="pane" id="pane-runner">
    <div class="grid-2">
      <div class="card">
        <h3 style="margin-top:0;">Chay batch redeem_api.py</h3>
        <div class="form-row">
          <label>Proxy Country<input type="text" id="rCountry" value="US" style="width:90px;" /></label>
          <label>Proxy Pool<input type="text" id="rPool" value="static_ip" style="width:120px;" /></label>
          <label>Account Pool<input type="number" id="rAccPool" value="10" min="1" max="50" style="width:80px;" /></label>
          <label>Delay (s)<input type="number" id="rDelay" value="5" min="0" max="60" style="width:80px;" /></label>
        </div>
        <div class="form-row">
          <label class="chk"><input type="checkbox" id="rTw" checked /> --tw</label>
          <label class="chk"><input type="checkbox" id="rRedisOnly" checked /> --redis-only</label>
          <label class="chk"><input type="checkbox" id="rOnlyRetry" /> --only-retry</label>
          <label class="chk"><input type="checkbox" id="rProbeOnly" /> --probe-only</label>
          <label class="chk"><input type="checkbox" id="rHeadless" /> --headless</label>
        </div>
        <div class="form-row">
          <button class="primary" onclick="startBatchJob()">Chay redeem_api.py</button>
          <button class="danger" onclick="stopJob()">Dung job</button>
          <span class="pill" id="jobStatePill">Idle</span>
        </div>
      </div>
      <div class="card">
        <h3 style="margin-top:0;">Chay le 1 SN (test_single_redeem.py)</h3>
        <div class="form-row">
          <label>SN<input type="text" id="sSn" placeholder="W3NRCX03Y312124" style="width:170px;" /></label>
          <label>Model<input type="text" id="sModel" placeholder="GU405AR" style="width:110px;" /></label>
          <label>CN<input type="text" id="sCn" placeholder="62EA" style="width:80px;" /></label>
        </div>
        <div class="form-row">
          <button class="primary" onclick="startSingleJob()">Chay 1 SN</button>
          <button onclick="startSingleJob(true)">Chi Probe ActivityList</button>
        </div>
      </div>
    </div>
    <div class="card">
      <div class="toolbar" style="justify-content:space-between;">
        <strong id="jobCmdLabel">Log output</strong>
        <button class="sm" onclick="pollJob()">Cap nhat log</button>
      </div>
      <pre class="logbox" id="jobLogBox">Chua co job nao dang chay.</pre>
    </div>
  </div>
</div>

<div id="toast"></div>

<script>
let DATA = null;
let jobTimer = null;

function toast(msg) {
  const el = document.getElementById('toast');
  el.textContent = msg;
  el.style.display = 'block';
  clearTimeout(window._tTimer);
  window._tTimer = setTimeout(() => el.style.display = 'none', 3200);
}

function esc(s) {
  return String(s == null ? '' : s)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
}

document.querySelectorAll('.tab').forEach(btn => {
  btn.addEventListener('click', () => {
    document.querySelectorAll('.tab').forEach(b => b.classList.remove('active'));
    document.querySelectorAll('.pane').forEach(p => p.classList.remove('active'));
    btn.classList.add('active');
    document.getElementById('pane-' + btn.dataset.tab).classList.add('active');
  });
});

async function loadOverview() {
  try {
    const res = await fetch('/api/overview');
    DATA = await res.json();
    const rs = document.getElementById('redisStatus');
    const dot = document.getElementById('redisDot');
    if (DATA.redis_connected) {
      rs.textContent = 'Redis Online'; rs.className = 'pill ok';
      dot.style.background = 'var(--green)'; dot.style.boxShadow = '0 0 8px var(--green)';
    } else {
      rs.textContent = 'Local Only'; rs.className = 'pill warn';
      dot.style.background = 'var(--amber)'; dot.style.boxShadow = '0 0 8px var(--amber)';
    }
    document.getElementById('lastUpdated').textContent = 'Sync: ' + DATA.updated_at;
    const c = DATA.counts || {};
    document.getElementById('kTotal').textContent = DATA.total_devices;
    document.getElementById('kSource').textContent = DATA.redis_connected ? 'Nguon: Redis + Local' : 'Nguon: Local';
    const ou = DATA.offer_used_counts || {};
    document.getElementById('kRedeemed').textContent = DATA.offers.length;
    document.getElementById('kTiers').textContent = `Pro: ${DATA.offer_tiers.pro || 0} | Plus: ${DATA.offer_tiers.plus || 0} | Chua dung: ${ou.unused || 0}`;
    document.getElementById('kRetry').textContent = (c.retry_later || 0) + (c.wait_24h || 0);
    document.getElementById('kUnproc').textContent = 'Chua chay: ' + (c.unprocessed || 0);
    document.getElementById('kInvalid').textContent = (c.invalid_cn || 0) + (c.invalid_sn || 0);
    document.getElementById('kInvalidSub').textContent = `Sai CN: ${c.invalid_cn || 0} | Sai SN: ${c.invalid_sn || 0}`;
    document.getElementById('kNoOffer').textContent = c.no_offer || 0;
    document.getElementById('kAccZero').textContent = DATA.accounts_summary.zero_product_active;
    document.getElementById('kAccCache').textContent = `Cache: ${DATA.sessions.length} / Tong: ${DATA.accounts_summary.total}`;

    document.getElementById('tOffers').textContent = DATA.offers.length;
    document.getElementById('tDevices').textContent = DATA.devices.length;
    renderOffers();
    renderDevices();
    renderAccounts();
  } catch (e) {
    toast('Loi tai du lieu: ' + e);
  }
}

function getFilteredOffers() {
  if (!DATA) return [];
  const q = (document.getElementById('offerSearch').value || '').trim().toLowerCase();
  const tier = document.getElementById('offerTier').value;
  const usedF = document.getElementById('offerUsedFilter').value;
  return DATA.offers.filter(o => {
    if (tier !== 'all' && o.sub !== tier) return false;
    if (usedF === 'used' && !o.used) return false;
    if (usedF === 'unused' && o.used) return false;
    if (!q) return true;
    return (o.sn + ' ' + o.model + ' ' + o.link + ' ' + o.account).toLowerCase().includes(q);
  });
}

function renderOffers() {
  const rows = getFilteredOffers();
  const tb = document.getElementById('offersBody');
  tb.innerHTML = rows.map((o, i) => `
    <tr class="${o.used ? 'offer-used' : ''}">
      <td>${i + 1}</td>
      <td class="mono">${esc(o.time)}</td>
      <td class="mono">${esc(o.sn)}</td>
      <td>${esc(o.model)}</td>
      <td><span class="badge b-${esc(o.sub)}">${esc(o.sub)}</span></td>
      <td>${o.used
        ? `<span class="badge b-used" title="${esc(o.used_at || '')}">Da dung</span>`
        : '<span class="badge b-unused">Chua dung</span>'}</td>
      <td class="mono"><a href="${esc(o.link)}" target="_blank" rel="noopener">${esc(o.link)}</a></td>
      <td class="mono">${esc(o.account)}</td>
      <td>
        <button class="sm" onclick="copyText('${esc(o.link)}')">Copy</button>
        <button class="sm ${o.used ? '' : 'primary'}" onclick="toggleOfferUsed('${esc(o.sn)}', ${!o.used})">${o.used ? 'Bo danh dau' : 'Da dung'}</button>
      </td>
    </tr>
  `).join('') || '<tr><td colspan="9" style="color:var(--muted);">Khong co offer phu hop.</td></tr>';
}

async function toggleOfferUsed(sn, nextUsed) {
  const res = await fetch('/api/offers/mark-used', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({sn, used: !!nextUsed})
  });
  const j = await res.json();
  if (j.ok) {
    toast(nextUsed ? `Da danh dau ${sn} = Da dung (synced Redis)` : `Da bo danh dau ${sn}`);
    loadOverview();
  } else {
    toast('Loi: ' + (j.error || 'unknown'));
  }
}

function copyText(txt) {
  navigator.clipboard.writeText(txt).then(() => toast('Da copy!')).catch(() => toast('Khong copy duoc'));
}

function copyAllOffers() {
  const links = getFilteredOffers().map(o => o.link).filter(Boolean);
  if (!links.length) return toast('Khong co link nao.');
  navigator.clipboard.writeText(links.join('\n')).then(() => toast(`Da copy ${links.length} link!`));
}

function renderDevices() {
  if (!DATA) return;
  const q = (document.getElementById('devSearch').value || '').trim().toLowerCase();
  const st = document.getElementById('devStatus').value;
  const tier = document.getElementById('devTier').value;
  const rows = DATA.devices.filter(d => {
    if (st !== 'all' && d.status !== st) return false;
    if (tier !== 'all' && d.tier !== tier) return false;
    if (!q) return true;
    return (d.sn + ' ' + d.model + ' ' + d.cn + ' ' + d.account + ' ' + d.message + ' ' + d.link).toLowerCase().includes(q);
  });
  document.getElementById('devCountLabel').textContent = rows.length + ' dong';
  const tb = document.getElementById('devicesBody');
  tb.innerHTML = rows.slice(0, 500).map(d => {
    const info = d.link
      ? `<a href="${esc(d.link)}" target="_blank" rel="noopener">${esc(d.link)}</a>`
      : esc(d.message || '-');
    return `
      <tr>
        <td class="mono">${esc(d.sn)}</td>
        <td>${esc(d.model)}</td>
        <td class="mono">${esc(d.cn)}</td>
        <td><span class="badge b-${esc(d.tier)}">${esc(d.tier)}</span></td>
        <td><span class="badge b-${esc(d.status)}">${esc(d.status)}</span></td>
        <td class="mono">${esc(d.account || '-')}</td>
        <td class="wrap-cell">${info}</td>
        <td>
          <button class="sm" onclick="editSn('${esc(d.sn)}','${esc(d.model)}','${esc(d.cn)}')">Sua SN</button>
          <button class="sm" onclick="editCn('${esc(d.sn)}','${esc(d.model)}','${esc(d.cn)}')">Sua CN</button>
          <button class="sm" onclick="prefillSingle('${esc(d.sn)}','${esc(d.model)}','${esc(d.cn)}')">Test</button>
          <button class="sm danger" onclick="deleteDevice('${esc(d.sn)}')">Xoa</button>
        </td>
      </tr>
    `;
  }).join('') || '<tr><td colspan="8" style="color:var(--muted);">Khong co thiet bi phu hop.</td></tr>';
}

function prefillSingle(sn, model, cn) {
  document.getElementById('sSn').value = sn;
  document.getElementById('sModel').value = model;
  document.getElementById('sCn').value = cn;
  document.querySelector('.tab[data-tab="runner"]').click();
}

async function deleteDevice(sn) {
  if (!confirm(`Xoa vinh vien SN ${sn} khoi devices.txt, device_state.json va Redis?`)) return;
  const res = await fetch('/api/devices/delete', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({sn})
  });
  const j = await res.json();
  if (j.ok) {
    toast('Da xoa SN ' + sn + ' (local + Redis)');
    loadOverview();
  } else {
    toast('Loi: ' + (j.error || 'unknown'));
  }
}

async function editSn(oldSn, model, cn) {
  const newSn = prompt(`Nhap SN moi thay cho ${oldSn} (${model}, CN=${cn}):`, oldSn);
  if (!newSn || newSn.trim().toUpperCase() === oldSn.toUpperCase()) return;
  const res = await fetch('/api/devices/update-sn', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({old_sn: oldSn, new_sn: newSn.trim().toUpperCase(), model, cn})
  });
  const j = await res.json();
  if (j.ok) {
    toast(`Da doi SN ${j.old_sn} -> ${j.new_sn} (status=${j.status}, synced Redis)`);
    loadOverview();
  } else {
    toast('Loi: ' + (j.error || 'unknown'));
  }
}

async function editCn(sn, model, oldCn) {
  const newCn = prompt(`Nhap CN moi (4 ky tu) cho ${sn} (${model}):`, oldCn);
  if (!newCn || newCn.trim().toUpperCase() === oldCn.toUpperCase()) return;
  const res = await fetch('/api/devices/update-cn', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({sn, model, cn: newCn.trim().toUpperCase()})
  });
  const j = await res.json();
  if (j.ok) {
    toast(`Da doi CN ${sn} -> ${j.cn} (status=retry_later, synced Redis)`);
    loadOverview();
  } else {
    toast('Loi: ' + (j.error || 'unknown'));
  }
}

async function submitAddDevices() {
  const csvText = document.getElementById('addCsvInput').value;
  if (!csvText.trim()) return toast('Hay dan danh sach sn,model,cn');
  const res = await fetch('/api/devices/add', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({csv: csvText})
  });
  const j = await res.json();
  document.getElementById('addResult').textContent = JSON.stringify(j, null, 2);
  if (j.ok) {
    toast(`Da them ${j.added} may (bo qua ${j.skipped_no_cn} thieu CN, ${j.duplicates} trung).`);
    loadOverview();
  } else {
    toast('Loi: ' + (j.error || 'unknown'));
  }
}

function renderAccounts() {
  if (!DATA) return;
  const sb = document.getElementById('sessionsBody');
  sb.innerHTML = DATA.sessions.map(s => `
    <tr>
      <td class="mono">${esc(s.email)}</td>
      <td class="mono">${esc((s.cusid || '-').slice(0, 18))}...</td>
      <td>${s.jwt_valid ? `<span class="badge b-redeemed">~${s.rem_min} phut</span>` : '<span class="badge b-retry_later">Het han JWT</span>'}</td>
      <td class="mono">${esc(s.updated_at || '-')}</td>
      <td><button class="sm danger" onclick="invalidateSession('${esc(s.email)}')">Xoa cache</button></td>
    </tr>
  `).join('') || '<tr><td colspan="5" style="color:var(--muted);">Chua co phien nao trong session_cache.json.</td></tr>';

  const as = DATA.accounts_summary;
  document.getElementById('accSummary').textContent =
    `Tong: ${as.total} | Active 0-product: ${as.zero_product_active} | Da co may: ${as.with_devices}`;
  const ab = document.getElementById('accountsBody');
  ab.innerHTML = DATA.accounts.slice(0, 200).map(a => `
    <tr>
      <td class="mono">${esc(a.email)}</td>
      <td><span class="badge b-${a.status === 'active' ? 'redeemed' : 'no_offer'}">${esc(a.status)}</span></td>
      <td>${a.device_count}</td>
      <td>${a.cached ? '<span class="badge b-plus">Cached</span>' : '-'}</td>
    </tr>
  `).join('');
}

async function invalidateSession(email) {
  const res = await fetch('/api/sessions/invalidate', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({email})
  });
  const j = await res.json();
  if (j.ok) { toast('Da xoa cache cho ' + email); loadOverview(); }
}

async function startBatchJob() {
  const payload = {
    mode: 'batch',
    proxy_country: document.getElementById('rCountry').value.trim(),
    proxy_pool: document.getElementById('rPool').value.trim(),
    account_pool_size: parseInt(document.getElementById('rAccPool').value || '10', 10),
    device_delay: parseFloat(document.getElementById('rDelay').value || '5'),
    tw: document.getElementById('rTw').checked,
    redis_only: document.getElementById('rRedisOnly').checked,
    only_retry: document.getElementById('rOnlyRetry').checked,
    probe_only: document.getElementById('rProbeOnly').checked,
    headless: document.getElementById('rHeadless').checked,
  };
  await _launchJob(payload);
}

async function startSingleJob(probeOnly = false) {
  const sn = document.getElementById('sSn').value.trim();
  const model = document.getElementById('sModel').value.trim();
  const cn = document.getElementById('sCn').value.trim();
  if (!sn || !model || !cn) return toast('Can nhap du SN, Model, CN');
  const payload = {
    mode: 'single',
    sn, model, cn,
    probe_only: !!probeOnly,
    proxy_country: document.getElementById('rCountry').value.trim(),
    proxy_pool: document.getElementById('rPool').value.trim(),
    account_pool_size: parseInt(document.getElementById('rAccPool').value || '10', 10),
    tw: document.getElementById('rTw').checked,
    headless: document.getElementById('rHeadless').checked,
  };
  await _launchJob(payload);
}

async function _launchJob(payload) {
  const res = await fetch('/api/job/start', {
    method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(payload)
  });
  const j = await res.json();
  if (!j.ok) return toast('Loi: ' + (j.error || 'unknown'));
  toast('Da khoi chay job!');
  pollJob();
  clearInterval(jobTimer);
  jobTimer = setInterval(pollJob, 2000);
}

async function stopJob() {
  const res = await fetch('/api/job/stop', { method: 'POST' });
  const j = await res.json();
  toast(j.message || 'Da gui lenh dung.');
  pollJob();
}

async function pollJob() {
  try {
    const res = await fetch('/api/job/status');
    const j = await res.json();
    const pill = document.getElementById('jobStatePill');
    pill.textContent = j.running ? 'Running (PID ' + j.pid + ')' : (j.exit_code === null ? 'Idle' : 'Done (exit=' + j.exit_code + ')');
    pill.className = 'pill ' + (j.running ? 'ok' : '');
    document.getElementById('jobCmdLabel').textContent = j.cmd ? ('Lenh: ' + j.cmd) : 'Log output';
    const box = document.getElementById('jobLogBox');
    const atBottom = box.scrollTop + box.clientHeight >= box.scrollHeight - 30;
    box.textContent = (j.lines || []).join('\n') || 'Chua co log.';
    if (atBottom) box.scrollTop = box.scrollHeight;
    if (!j.running && jobTimer) {
      clearInterval(jobTimer);
      jobTimer = null;
      loadOverview();
    }
  } catch (e) {}
}

loadOverview();
pollJob();
</script>
</body>
</html>
"""
