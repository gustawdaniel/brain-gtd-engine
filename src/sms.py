import json
import logging
import os
import re
from pathlib import Path
from typing import Optional, Dict, Any
from fastapi import APIRouter, Request, Query
from fastapi.responses import HTMLResponse, JSONResponse
from src.db import save_sms_message, get_recent_sms

logger = logging.getLogger("brain-sms")

router = APIRouter(tags=["sms"])

# Telefony instalacji (alias → nazwa, operator, kod, numer, kolor) to dane właściciela,
# więc leżą w pliku instalacji, a nie w kodzie. Format (sms_devices.json):
#   {"p8": {"name": "Pixel 8", "operator": "Play", "code": "pl03",
#           "number": "<numer>", "color": "#38bdf8"}}
# Brak pliku = brak przypisanych telefonów (SMS-y nadal są zapisywane, bez numeru).
SMS_DEVICES_FILE = Path(os.environ.get("GTD_SMS_DEVICES_FILE", "/brain/gtd/sms_devices.json"))


def load_device_map() -> Dict[str, Dict[str, str]]:
    if not SMS_DEVICES_FILE.exists():
        return {}
    try:
        data = json.loads(SMS_DEVICES_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        raise RuntimeError(f"Nie mogę wczytać {SMS_DEVICES_FILE}: {e}") from e
    if not isinstance(data, dict):
        raise RuntimeError(f"{SMS_DEVICES_FILE}: oczekuję obiektu {{alias: {{...}}}}, dostałem {type(data).__name__}")
    return {str(alias): {**info, "alias": str(alias)} for alias, info in data.items()}


def resolve_device_meta(device_raw: str):
    raw_lower = (device_raw or "").lower().strip()
    for alias, info in load_device_map().items():
        if alias in raw_lower or info.get("name", "").lower() in raw_lower:
            return info.get("code", ""), info.get("number", "")
    return "", ""


def clean_sms_content(content: str, sender: str = "", sim_slot: str = "", device_alias: str = "") -> str:
    """Strips SmsForwarder boilerplate envelope (sender, slots, timestamps, device mark)

    leaving only the pure, actual SMS text.
    """
    if not content:
        return ""
    lines = [l.strip() for l in content.strip().splitlines()]
    cleaned_lines = []
    device_marks = {(device_alias or "").lower()}
    for alias, info in load_device_map().items():
        device_marks |= {alias.lower(), info.get("name", "").lower()}
    device_marks.discard("")

    sender_clean = re.sub(r"[^\d+]", "", sender or "")

    for line in lines:
        if not line:
            continue
        line_clean = re.sub(r"[^\d+]", "", line)
        if sender_clean and (line == sender or (line_clean and line_clean == sender_clean)):
            continue
        if re.match(r"^SIM\d+.*", line, re.IGNORECASE):
            continue
        if re.match(r"^SubId[：:].*", line, re.IGNORECASE):
            continue
        if re.match(r"^\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}$", line):
            continue
        if line.lower() in device_marks:
            continue
        cleaned_lines.append(line)

    res = "\n".join(cleaned_lines).strip()
    return res if res else content.strip()


def format_sim_slot(slot: str) -> str:
    """Formats raw card slot strings like 'SIM2_' or 'SIM1_测试运营商_18888888888' into clean 'SIM 1' / 'SIM 2'."""
    if not slot:
        return ""
    slot_upper = slot.strip().upper()
    if slot_upper.startswith("SIM1"):
        return "SIM 1"
    if slot_upper.startswith("SIM2"):
        return "SIM 2"
    return slot.strip()


@router.post("/api/v1/telemetry/sms")
async def ingest_sms(request: Request):
    """Receives and stores an SMS message from SMS Ingest Edge Proxy or phone forwarder."""
    try:
        data = await request.json()
    except Exception:
        data = dict(request.query_params)

    sender = data.get("sender") or data.get("from") or "Nieznany"
    raw_content = data.get("content") or data.get("msg") or data.get("text") or data.get("body") or ""
    device_alias = data.get("device_alias") or data.get("device_mark") or ""
    sim_slot = data.get("sim_slot") or data.get("card_slot") or ""
    phone_code = data.get("phone_code") or ""
    phone_number = data.get("phone_number") or ""
    raw_payload = data.get("raw_payload") or data

    if device_alias and not phone_number:
        p_code, p_num = resolve_device_meta(device_alias)
        phone_code = phone_code or p_code
        phone_number = phone_number or p_num

    cleaned_content = clean_sms_content(raw_content, sender=sender, sim_slot=sim_slot, device_alias=device_alias)

    sms_id = save_sms_message(
        sender=sender,
        content=cleaned_content,
        device_alias=device_alias,
        sim_slot=sim_slot,
        phone_code=phone_code,
        phone_number=phone_number,
        raw_payload=raw_payload
    )

    logger.info(f"📥 Zapisano SMS #{sms_id} od {sender} na urządzeniu {device_alias} ({phone_number})")
    return {"status": "ok", "id": sms_id, "cleaned_content": cleaned_content}


@router.get("/api/v1/telemetry/sms")
async def list_sms(
    limit: int = Query(100, ge=1, le=1000),
    device: Optional[str] = Query(None)
):
    """Returns recent SMS messages, optionally filtered by device alias, with clean content."""
    messages = get_recent_sms(limit=limit, device_alias=device)
    for msg in messages:
        # Dynamically ensure content and sim_slot are cleaned for existing records
        msg["clean_content"] = clean_sms_content(
            msg.get("content") or "",
            sender=msg.get("sender") or "",
            sim_slot=msg.get("sim_slot") or "",
            device_alias=msg.get("device_alias") or ""
        )
        msg["clean_sim_slot"] = format_sim_slot(msg.get("sim_slot") or "")
    return {"status": "ok", "count": len(messages), "messages": messages}


@router.get("/api/v1/telemetry/sms/devices")
async def list_sms_devices():
    """Telefony instalacji dla panelu /sms (z pliku instalacji, bez danych w kodzie)."""
    return {"status": "ok", "devices": list(load_device_map().values()),
            "https_url": os.environ.get("BRAIN_HTTPS_URL", "")}


@router.get("/sms", response_class=HTMLResponse)
@router.get("/sms/", response_class=HTMLResponse)
def sms_inbox_page():
    """Serves the SMS Inbox Web UI for reading SMS across all fleet phones."""
    return HTMLResponse(content=SMS_INBOX_HTML)


SMS_INBOX_HTML = r"""<!DOCTYPE html>
<html lang="pl">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>SMS Inbox | Flota Telefonów — Brain OS</title>
  <link rel="icon" type="image/svg+xml" href="/favicon.svg">
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com">
  <link href="https://fonts.googleapis.com/css2?family=Inter:wght@300;400;500;600;700&family=JetBrains+Mono:wght@400;500;600;700&display=swap" rel="stylesheet">
  <style>
    :root {
      --bg: #090d16;
      --card-bg: rgba(15, 23, 42, 0.75);
      --card-border: rgba(99, 102, 241, 0.18);
      --accent: #6366f1;
      --accent-glow: rgba(99, 102, 241, 0.35);
      --cyan: #38bdf8;
      --emerald: #10b981;
      --emerald-glow: rgba(16, 185, 129, 0.25);
      --amber: #f59e0b;
      --rose: #f43f5e;
      --text: #f8fafc;
      --muted: #94a3b8;
      --border-subtle: rgba(255, 255, 255, 0.08);
    }
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body {
      background-color: var(--bg);
      color: var(--text);
      font-family: 'Inter', -apple-system, BlinkMacSystemFont, sans-serif;
      min-height: 100vh;
      padding: 24px 16px;
    }
    .container {
      max-width: 960px;
      margin: 0 auto;
    }
    header {
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      margin-bottom: 20px;
      padding-bottom: 16px;
      border-bottom: 1px solid var(--border-subtle);
      gap: 16px;
    }
    .title-group h1 {
      font-size: 22px;
      font-weight: 700;
      letter-spacing: -0.5px;
      display: flex;
      align-items: center;
      gap: 10px;
    }
    .title-group p {
      font-size: 13px;
      color: var(--muted);
      margin-top: 3px;
    }
    .header-actions {
      display: flex;
      align-items: center;
      gap: 12px;
    }
    .btn {
      background: rgba(99, 102, 241, 0.12);
      border: 1px solid var(--accent);
      color: var(--text);
      padding: 7px 14px;
      border-radius: 8px;
      cursor: pointer;
      font-size: 13px;
      font-weight: 500;
      transition: all 0.2s;
      display: flex;
      align-items: center;
      gap: 6px;
    }
    .btn:hover {
      background: var(--accent);
      box-shadow: 0 0 12px var(--accent-glow);
    }
    .https-pill {
      font-family: 'JetBrains Mono', monospace;
      font-size: 11px;
      font-weight: 600;
      padding: 4px 8px;
      border-radius: 6px;
      display: inline-flex;
      align-items: center;
      gap: 5px;
      text-decoration: none;
      background: rgba(16, 185, 129, 0.12);
      border: 1px solid rgba(16, 185, 129, 0.35);
      color: #34d399;
      transition: all 0.2s;
    }
    .https-pill:hover {
      background: rgba(16, 185, 129, 0.22);
      box-shadow: 0 0 10px rgba(16, 185, 129, 0.3);
    }
    .devices-bar {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
      gap: 10px;
      margin-bottom: 20px;
    }
    .device-card {
      background: var(--card-bg);
      border: 1px solid var(--border-subtle);
      border-radius: 10px;
      padding: 10px 14px;
      cursor: pointer;
      transition: all 0.2s;
      position: relative;
    }
    .device-card:hover {
      border-color: rgba(255, 255, 255, 0.25);
      transform: translateY(-1px);
    }
    .device-card.active {
      border-color: var(--cyan);
      box-shadow: 0 0 12px rgba(56, 189, 248, 0.2);
      background: rgba(15, 23, 42, 0.95);
    }
    .device-alias {
      font-family: 'JetBrains Mono', monospace;
      font-size: 11px;
      font-weight: 700;
      padding: 2px 6px;
      border-radius: 4px;
      display: inline-block;
      margin-bottom: 4px;
    }
    .device-name {
      font-size: 13px;
      font-weight: 600;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }
    .device-num {
      font-size: 11px;
      color: var(--muted);
      font-family: 'JetBrains Mono', monospace;
      margin-top: 2px;
    }
    .search-bar {
      margin-bottom: 18px;
      display: flex;
      gap: 12px;
    }
    .search-input {
      flex: 1;
      background: rgba(15, 23, 42, 0.6);
      border: 1px solid var(--border-subtle);
      border-radius: 8px;
      padding: 9px 14px;
      color: var(--text);
      font-size: 13px;
      outline: none;
      transition: border-color 0.2s;
    }
    .search-input:focus {
      border-color: var(--accent);
    }
    .sms-list {
      display: flex;
      flex-direction: column;
      gap: 12px;
    }
    .sms-item {
      background: var(--card-bg);
      border: 1px solid var(--card-border);
      border-radius: 10px;
      padding: 14px 16px;
      position: relative;
      transition: all 0.2s;
      backdrop-filter: blur(8px);
    }
    .sms-item:hover {
      border-color: rgba(255, 255, 255, 0.22);
    }
    .sms-header {
      display: flex;
      justify-content: space-between;
      align-items: center;
      margin-bottom: 10px;
      flex-wrap: wrap;
      gap: 8px;
    }
    .sms-sender-group {
      display: flex;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
    }
    .sms-sender {
      font-size: 15px;
      font-weight: 700;
      color: #fff;
      display: flex;
      align-items: center;
      gap: 6px;
    }
    .pill {
      display: inline-flex;
      align-items: center;
      gap: 4px;
      padding: 2px 7px;
      border-radius: 5px;
      font-size: 11px;
      font-family: 'JetBrains Mono', monospace;
      font-weight: 600;
    }
    .sms-time {
      font-size: 12px;
      color: var(--muted);
      font-family: 'JetBrains Mono', monospace;
    }
    .sms-main-row {
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 12px;
      background: rgba(0, 0, 0, 0.22);
      padding: 9px 12px;
      border-radius: 6px;
      border-left: 3px solid var(--accent);
    }
    .sms-body-text {
      font-size: 14px;
      line-height: 1.45;
      color: #f1f5f9;
      white-space: pre-wrap;
      word-break: break-word;
      flex: 1;
    }
    .sms-right-actions {
      display: flex;
      align-items: center;
      gap: 8px;
      flex-shrink: 0;
    }
    .btn-otp-pill {
      display: inline-flex;
      align-items: center;
      gap: 5px;
      background: rgba(16, 185, 129, 0.16);
      border: 1px solid var(--emerald);
      color: #34d399;
      font-family: 'JetBrains Mono', monospace;
      font-size: 12px;
      font-weight: 700;
      padding: 4px 9px;
      border-radius: 6px;
      cursor: pointer;
      transition: all 0.2s;
      box-shadow: 0 0 10px var(--emerald-glow);
      white-space: nowrap;
    }
    .btn-otp-pill:hover {
      background: var(--emerald);
      color: #000;
      box-shadow: 0 0 16px rgba(16, 185, 129, 0.5);
    }
    .btn-icon-copy {
      display: inline-flex;
      align-items: center;
      justify-content: center;
      width: 28px;
      height: 28px;
      background: rgba(255, 255, 255, 0.05);
      border: 1px solid rgba(255, 255, 255, 0.1);
      color: var(--muted);
      border-radius: 6px;
      cursor: pointer;
      transition: all 0.15s;
    }
    .btn-icon-copy:hover {
      background: rgba(255, 255, 255, 0.15);
      color: #fff;
      border-color: rgba(255, 255, 255, 0.3);
    }
    .empty-state {
      text-align: center;
      padding: 48px 20px;
      color: var(--muted);
    }
    .toast {
      position: fixed;
      bottom: 24px;
      right: 24px;
      background: var(--emerald);
      color: #000;
      font-weight: 700;
      font-size: 13px;
      padding: 10px 18px;
      border-radius: 8px;
      box-shadow: 0 4px 20px rgba(0,0,0,0.6);
      opacity: 0;
      transform: translateY(10px);
      transition: all 0.25s ease;
      pointer-events: none;
      z-index: 999;
    }
    .toast.show {
      opacity: 1;
      transform: translateY(0);
    }
  </style>
</head>
<body>
  <div class="container">
    <header>
      <div class="title-group">
        <h1>📱 SMS Inbox • Brain OS</h1>
        <p>Centralna skrzynka odbiorcza 4 kart SIM & błyskawiczne kopiowanie kodów 2FA</p>
      </div>
      <div class="header-actions">
        <a id="https-pill" class="https-pill" title="Połączenie HTTPS (Tailscale)" style="display:none">
          <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round">
            <rect x="3" y="11" width="18" height="11" rx="2" ry="2"></rect>
            <path d="M7 11V7a5 5 0 0 1 10 0v4"></path>
          </svg>
          <span>HTTPS</span>
        </a>
        <label style="font-size: 12px; color: var(--muted); display: flex; align-items: center; gap: 6px; cursor: pointer;">
          <input type="checkbox" id="auto-refresh" checked> Auto (10s)
        </label>
        <button class="btn" onclick="fetchSMS()">🔄 Odśwież</button>
      </div>
    </header>

    <div class="devices-bar" id="devices-bar">
      <div class="device-card active" data-alias="" onclick="selectDevice('')">
        <div class="device-alias" style="background: rgba(255,255,255,0.1); color: #fff;">WSZYSTKIE</div>
        <div class="device-name">Wszystkie telefony</div>
        <div class="device-num" id="total-count">Ładowanie...</div>
      </div>
    </div>

    <div class="search-bar">
      <input type="text" id="search-input" class="search-input" placeholder="🔍 Filtruj wiadomości, nadawców, treść lub kody..." oninput="renderSMS()">
    </div>

    <div class="sms-list" id="sms-list">
      <div class="empty-state">Ładowanie wiadomości...</div>
    </div>
  </div>

  <div id="toast" class="toast">Skopiowano kod do schowka!</div>

  <script>
    let allMessages = [];
    let currentFilter = '';
    let deviceMeta = {};
    let httpsUrl = '';

    function hexToRgba(hex, alpha) {
      const m = /^#?([0-9a-f]{2})([0-9a-f]{2})([0-9a-f]{2})$/i.exec(hex || '');
      if (!m) return `rgba(255,255,255,${alpha})`;
      return `rgba(${parseInt(m[1], 16)},${parseInt(m[2], 16)},${parseInt(m[3], 16)},${alpha})`;
    }

    function escapeHtml(v) {
      return String(v ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
    }

    async function loadDevices() {
      const res = await fetch('/api/v1/telemetry/sms/devices');
      if (!res.ok) throw new Error(`devices HTTP ${res.status}`);
      const data = await res.json();
      httpsUrl = data.https_url || '';
      const bar = document.getElementById('devices-bar');
      for (const d of data.devices) {
        const color = d.color || '#ffffff';
        deviceMeta[d.alias] = { bg: hexToRgba(color, 0.18), text: color, name: d.name || d.alias, sim: d.operator || '' };
        const card = document.createElement('div');
        card.className = 'device-card';
        card.dataset.alias = d.alias;
        card.onclick = () => selectDevice(d.alias);
        card.innerHTML = `
          <div class="device-alias" style="background: ${hexToRgba(color, 0.2)}; color: ${escapeHtml(color)};">${escapeHtml(d.alias)}${d.code ? ' • ' + escapeHtml(d.code) : ''}</div>
          <div class="device-name">${escapeHtml(d.name || d.alias)}</div>
          <div class="device-num">${escapeHtml(d.number || '')}${d.operator ? ' (' + escapeHtml(d.operator) + ')' : ''}</div>`;
        bar.appendChild(card);
      }
    }

    function initSecurityStatus() {
      const pill = document.getElementById('https-pill');
      const isHttps = window.location.protocol === 'https:';
      if (isHttps) {
        pill.title = 'Aktywne bezpieczne połączenie HTTPS (Let\'s Encrypt)';
        pill.removeAttribute('href');
        pill.style.cursor = 'default';
        pill.style.display = '';
      } else if (httpsUrl) {
        pill.href = httpsUrl.replace(/\/$/, '') + '/sms';
        pill.title = `Przejdź na HTTPS w sieci Tailscale (${httpsUrl})`;
        pill.style.display = '';
      }
    }

    function showToast(text) {
      const toast = document.getElementById('toast');
      toast.innerText = text;
      toast.classList.add('show');
      setTimeout(() => toast.classList.remove('show'), 2200);
    }

    function copyToClipboard(text, successMsg) {
      if (navigator.clipboard && window.isSecureContext) {
        navigator.clipboard.writeText(text).then(() => {
          showToast(successMsg || 'Skopiowano!');
        }).catch(() => fallbackCopy(text, successMsg));
      } else {
        fallbackCopy(text, successMsg);
      }
    }

    function fallbackCopy(text, successMsg) {
      const textarea = document.createElement('textarea');
      textarea.value = text;
      textarea.style.position = 'fixed';
      textarea.style.top = '0';
      textarea.style.left = '0';
      textarea.style.width = '2em';
      textarea.style.height = '2em';
      textarea.style.padding = '0';
      textarea.style.border = 'none';
      textarea.style.outline = 'none';
      textarea.style.boxShadow = 'none';
      textarea.style.background = 'transparent';
      textarea.style.fontSize = '12px';
      document.body.appendChild(textarea);
      textarea.focus();
      textarea.select();
      textarea.setSelectionRange(0, text.length);
      try {
        const successful = document.execCommand('copy');
        if (successful) {
          showToast(successMsg || 'Skopiowano!');
        } else {
          showToast('Nie udało się skopiować automatycznie');
        }
      } catch (err) {
        showToast('Błąd schowka');
      }
      document.body.removeChild(textarea);
    }

    function extractCode(text) {
      if (!text) return null;

      const keywords = 'kod|kodu|kodem|has[łl]o|has[łl]a|has[łl]em|weryfikac|autoryzac|auth|code|otp|pin|token|jednorazow|sms';
      const kwRegex = new RegExp('(?:' + keywords + ')', 'i');

      const trimmed = text.trim();
      // Standalone pure numeric code
      if (/^\d{4,8}$/.test(trimmed)) {
        if (/^202[0-9]$/.test(trimmed)) return null;
        return trimmed;
      }
      if (/^\d{3,4}-\d{3,4}$/.test(trimmed)) {
        return trimmed;
      }

      // If OTP keywords are present in message
      if (kwRegex.test(text)) {
        const m1 = text.match(/(?:kod|has[łl]o|pin|token|code|otp|autoryzac\w*|weryfikac\w*)[^0-9\n]{1,25}?([0-9]{4,8}|[A-Z0-9]{3,4}-[A-Z0-9]{3,4}|G-[0-9]{6})\b/i);
        if (m1) {
          const code = m1[1];
          if (!/^202[0-9]$/.test(code)) return code;
        }

        const allNums = [...text.matchAll(/\b(\d{4,8})\b/g)];
        for (const match of allNums) {
          const num = match[1];
          if (/^202[0-9]$/.test(num)) continue;
          return num;
        }
      }

      return null;
    }

    function selectDevice(alias) {
      currentFilter = alias;
      document.querySelectorAll('.device-card').forEach(el => {
        el.classList.toggle('active', el.getAttribute('data-alias') === alias);
      });
      renderSMS();
    }

    async function fetchSMS() {
      try {
        const res = await fetch('/api/v1/telemetry/sms?limit=250');
        const data = await res.json();
        allMessages = data.messages || [];
        document.getElementById('total-count').innerText = `${allMessages.length} odebranych`;
        renderSMS();
      } catch (e) {
        console.error('Fetch error:', e);
      }
    }

    function formatDate(isoStr) {
      if (!isoStr) return '';
      const d = new Date(isoStr);
      const now = new Date();
      const isToday = d.toDateString() === now.toDateString();
      const timeStr = d.toLocaleTimeString('pl-PL', { hour: '2-digit', minute: '2-digit', second: '2-digit' });
      if (isToday) {
        return `Dzisiaj, ${timeStr}`;
      }
      const dateStr = d.toLocaleDateString('pl-PL', { day: '2-digit', month: '2-digit' });
      return `${dateStr}, ${timeStr}`;
    }

    function renderSMS() {
      const listEl = document.getElementById('sms-list');
      const query = (document.getElementById('search-input').value || '').toLowerCase().trim();

      const filtered = allMessages.filter(item => {
        if (currentFilter && item.device_alias !== currentFilter) return false;
        if (query) {
          const s = (item.sender || '').toLowerCase();
          const c = (item.clean_content || item.content || '').toLowerCase();
          const d = (item.device_alias || '').toLowerCase();
          const p = (item.phone_number || '').toLowerCase();
          return s.includes(query) || c.includes(query) || d.includes(query) || p.includes(query);
        }
        return true;
      });

      if (filtered.length === 0) {
        listEl.innerHTML = '<div class="empty-state">Brak wiadomości SMS spełniających wybrane kryteria.</div>';
        return;
      }

      listEl.innerHTML = filtered.map(item => {
        const dev = deviceMeta[item.device_alias] || { bg: 'rgba(255,255,255,0.1)', text: '#fff', name: item.device_alias || 'Nieznany', sim: '' };
        const contentText = item.clean_content || item.content || '';
        const code = extractCode(contentText);
        const slotText = item.clean_sim_slot || '';

        return `
          <div class="sms-item">
            <div class="sms-header">
              <div class="sms-sender-group">
                <span class="sms-sender">💬 ${escapeHtml(item.sender || 'Nieznany')}</span>
                <span class="pill" style="background: ${dev.bg}; color: ${dev.text};">${item.device_alias || ''} • ${dev.name}</span>
                ${item.phone_number ? `<span class="pill" style="background: rgba(255,255,255,0.06); color: var(--muted);">${item.phone_number}</span>` : ''}
                ${slotText ? `<span class="pill" style="background: rgba(255,255,255,0.06); color: var(--muted);">${escapeHtml(slotText)}</span>` : ''}
              </div>
              <div class="sms-time" title="${item.received_at || ''}">🕒 ${formatDate(item.received_at)}</div>
            </div>
            <div class="sms-main-row">
              <div class="sms-body-text">${escapeHtml(contentText)}</div>
              <div class="sms-right-actions">
                ${code ? `
                  <button class="btn-otp-pill" onclick="copyToClipboard('${escapeJs(code)}', '📋 Skopiowano kod: ${escapeJs(code)}')" title="Kopiuj kod autoryzacyjny">
                    📋 <span>${escapeHtml(code)}</span>
                  </button>
                ` : ''}
                <button class="btn-icon-copy" onclick="copyToClipboard('${escapeJs(contentText)}', 'Skopiowano treść SMS')" title="Kopiuj całą treść wiadomości">
                  <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
                    <rect x="9" y="9" width="13" height="13" rx="2" ry="2"></rect>
                    <path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"></path>
                  </svg>
                </button>
              </div>
            </div>
          </div>
        `;
      }).join('');
    }

    function escapeHtml(text) {
      const map = {'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#039;'};
      return (text || '').replace(/[&<>"']/g, m => map[m]);
    }

    function escapeJs(text) {
      return (text || '').replace(/\\/g, '\\\\').replace(/'/g, "\\'").replace(/"/g, '\\"').replace(/\n/g, '\\n');
    }

    loadDevices()
      .catch(e => { console.error('SMS devices', e); showToast('Nie udało się wczytać listy telefonów: ' + e.message); })
      .finally(() => { initSecurityStatus(); fetchSMS(); });
    setInterval(() => {
      if (document.getElementById('auto-refresh').checked) {
        fetchSMS();
      }
    }, 10000);
  </script>
</body>
</html>
"""
