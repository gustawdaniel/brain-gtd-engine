"""Web rendering for daily journal notes.

Kept separate from ``main.py`` so the FastAPI routes stay thin and the HTML
markup can evolve without touching the engine bootstrapping code.
"""

from __future__ import annotations

import html
import re
from datetime import datetime
from pathlib import Path
from typing import List, Optional

import markdown

_PL_WEEKDAYS = (
    "poniedziałek",
    "wtorek",
    "środa",
    "czwartek",
    "piątek",
    "sobota",
    "niedziela",
)
_PL_MONTHS = (
    "stycznia",
    "lutego",
    "marca",
    "kwietnia",
    "maja",
    "czerwca",
    "lipca",
    "sierpnia",
    "września",
    "października",
    "listopada",
    "grudnia",
)
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_MERMAID_RE = re.compile(
    r'<pre><code class="language-mermaid">(.*?)</code></pre>', re.S
)


def _journal_path(days_root: Path, date_str: str) -> Path:
    """Return a validated path to one journal file.

    Rejects anything that is not a plain YYYY-MM-DD date and keeps the final
    path inside ``days_root``. The old handler interpolated the date directly
    into a filesystem path, which allowed traversal via crafted URLs.
    """
    if not _DATE_RE.fullmatch(date_str):
        raise FileNotFoundError(date_str)

    root = days_root.resolve()
    path = (root / f"{date_str}.md").resolve()
    if root not in path.parents or not path.is_file():
        raise FileNotFoundError(date_str)
    return path


def read_journal_markdown(days_root: Path, date_str: str) -> str:
    """Return the raw Markdown body for one day."""
    return _journal_path(days_root, date_str).read_text(encoding="utf-8")


def _date_label(date_str: str) -> str:
    try:
        dt = datetime.strptime(date_str, "%Y-%m-%d")
        return f"{dt.day} {_PL_MONTHS[dt.month - 1]} {dt.year} · {_PL_WEEKDAYS[dt.weekday()]}"
    except ValueError:
        return date_str


def _excerpt(md_text: str, limit: int = 240) -> str:
    """Extract the first readable prose paragraph from a journal note."""
    text = re.sub(r"```.*?```", "", md_text, flags=re.S)
    text = re.sub(r"<[^>]+>", "", text)
    paragraph: List[str] = []

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            if paragraph:
                break
            continue
        if line.startswith(("#", "|", ">", "---", "!", "[")):
            continue
        if line.startswith(("- ", "* ")) and len(line) < 40:
            continue
        paragraph.append(line)
        if sum(len(part) for part in paragraph) >= limit:
            break

    excerpt = " ".join(paragraph)
    excerpt = re.sub(r"[*_`]", "", excerpt)
    excerpt = re.sub(r"\s+", " ", excerpt).strip()
    if len(excerpt) > limit:
        excerpt = excerpt[:limit].rsplit(" ", 1)[0] + "…"
    return excerpt or "Brak syntezy tekstowej — otwórz pełną notatkę."


def _file_meta(path: Path) -> str:
    try:
        text = path.read_text(encoding="utf-8")
        lines = text.count("\n") + (1 if text else 0)
        size_kb = path.stat().st_size / 1024
        return f"{lines} linii · {size_kb:.0f} KB"
    except OSError:
        return ""


def _available_days(days_root: Path) -> List[str]:
    if not days_root.exists():
        return []
    return sorted(
        (p.stem for p in days_root.glob("*.md") if _DATE_RE.fullmatch(p.stem)),
        reverse=True,
    )


def _replace_mermaid_blocks(html_body: str) -> str:
    """Turn fenced Mermaid code blocks into elements rendered by Mermaid JS."""

    def _replace(match: re.Match) -> str:
        code = html.unescape(match.group(1)).strip()
        encoded = html.escape(code, quote=True)
        return f'<div class="mermaid" data-source="{encoded}"></div>'

    return _MERMAID_RE.sub(_replace, html_body)


_MERMAID_SCRIPT = """
<script type="module">
  const nodes = Array.from(document.querySelectorAll('.mermaid'));
  if (nodes.length) {
    const meta = document.querySelector('meta[name="journal-api-prefix"]');
    const apiPrefix = meta ? meta.content : '';
    const repairUrl = apiPrefix + '/api/v1/journal/mermaid/repair';

    function showError(el, source, error) {
      el.classList.remove('mermaid-loading');
      el.classList.add('mermaid-error');
      el.innerHTML = '';
      const box = document.createElement('div');
      box.className = 'mermaid-error-box';
      const title = document.createElement('strong');
      title.textContent = 'Nie udało się wyrenderować diagramu Mermaid';
      const msg = document.createElement('pre');
      msg.textContent = error;
      const details = document.createElement('details');
      const summary = document.createElement('summary');
      summary.textContent = 'Pokaż źródło diagramu';
      const code = document.createElement('pre');
      code.textContent = source;
      details.append(summary, code);
      box.append(title, msg, details);
      el.append(box);
    }

    function addBadge(el, text) {
      const badge = document.createElement('div');
      badge.className = 'mermaid-fixed';
      badge.textContent = '✓ ' + text;
      el.parentElement.insertBefore(badge, el.nextSibling);
    }

    let mermaid;
    try {
      mermaid = (await import('https://cdn.jsdelivr.net/npm/mermaid@11.17.2/dist/mermaid.esm.min.mjs')).default;
      mermaid.initialize({
        startOnLoad: false,
        theme: 'dark',
        securityLevel: 'loose',
        fontFamily: 'Inter, sans-serif',
        themeVariables: {
          background: '#121620',
          primaryColor: '#1f2937',
          primaryTextColor: '#e2e8f0',
          primaryBorderColor: '#34d399',
          lineColor: '#34d399',
          secondaryColor: '#161b28',
          tertiaryColor: '#0b0e14'
        }
      });
    } catch (err) {
      for (const el of nodes) {
        showError(el, el.dataset.source || '', 'Nie udało się załadować biblioteki Mermaid: ' + (err && err.message ? err.message : err));
      }
    }

    if (mermaid) {
      for (const el of nodes) {
        let source = el.dataset.source || '';
        let lastError = '';
        let repaired = false;

        for (let attempt = 0; attempt < 3; attempt++) {
          try {
            await mermaid.parse(source);
            const renderId = 'mermaid-' + Math.random().toString(36).slice(2);
            const rendered = await mermaid.render(renderId, source);
            el.classList.remove('mermaid-loading', 'mermaid-error');
            el.innerHTML = rendered.svg;
            if (repaired) addBadge(el, 'Mermaid poprawiony przez LLM');
            break;
          } catch (err) {
            lastError = err && err.message ? err.message : String(err);
            if (attempt === 2) {
              showError(el, source, lastError);
              break;
            }
            try {
              const response = await fetch(repairUrl, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ code: source, error: lastError })
              });
              if (!response.ok) throw new Error('HTTP ' + response.status);
              const data = await response.json();
              if (!data.fixed || data.fixed === source) {
                throw new Error(data.detail || 'Brak poprawki');
              }
              source = data.fixed;
              repaired = true;
            } catch (repairErr) {
              showError(
                el,
                source,
                lastError + ' | repair: ' + (repairErr && repairErr.message ? repairErr.message : repairErr)
              );
              break;
            }
          }
        }
      }
    }
  }
</script>
"""


_BASE_CSS = """
    :root {
      --bg: #090b10;
      --panel: #121620;
      --panel-2: #161b28;
      --text: #e2e8f0;
      --muted: #94a3b8;
      --accent: #34d399;
      --accent-dim: rgba(52, 211, 153, 0.14);
      --border: rgba(255, 255, 255, 0.08);
      --link: #38bdf8;
      --danger: #f87171;
    }
    * { box-sizing: border-box; }
    body {
      font-family: 'Inter', -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;
      background: radial-gradient(circle at 12% 0%, #122028 0%, var(--bg) 42%);
      color: var(--text);
      line-height: 1.65;
      margin: 0;
      padding: 18px;
      min-height: 100vh;
    }
    .container { max-width: 920px; margin: 0 auto; }
    a { color: var(--link); text-decoration: none; }
    a:hover { text-decoration: underline; }
    .page-header {
      display: flex;
      align-items: flex-start;
      justify-content: space-between;
      gap: 16px;
      margin: 8px 0 24px;
    }
    .page-header h1 { margin: 0; font-size: 24px; color: #fff; letter-spacing: -0.02em; }
    .subtitle { margin: 6px 0 0; color: var(--muted); font-size: 13px; }
    .badge {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      background: var(--accent-dim);
      color: var(--accent);
      border: 1px solid rgba(52, 211, 153, 0.28);
      padding: 4px 10px;
      border-radius: 999px;
      font-size: 12px;
      font-weight: 600;
      white-space: nowrap;
    }
    .back-btn {
      color: var(--accent);
      font-size: 13px;
      font-weight: 600;
      display: inline-flex;
      align-items: center;
      gap: 4px;
    }
    .grid {
      display: grid;
      grid-template-columns: repeat(auto-fill, minmax(280px, 1fr));
      gap: 14px;
    }
    .card {
      background: linear-gradient(180deg, var(--panel-2), var(--panel));
      border: 1px solid var(--border);
      border-radius: 16px;
      padding: 16px;
      display: flex;
      flex-direction: column;
      gap: 10px;
      transition: transform 0.15s ease, border-color 0.15s ease;
    }
    .card:hover {
      transform: translateY(-2px);
      border-color: rgba(52, 211, 153, 0.35);
    }
    .card-top {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
    }
    .card-date { font-size: 15px; font-weight: 700; color: #fff; }
    .card-date a { color: inherit; }
    .card-day { color: var(--accent); font-size: 11px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.08em; }
    .excerpt { margin: 0; color: var(--muted); font-size: 13.5px; flex: 1; }
    .card-footer {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      padding-top: 10px;
      border-top: 1px solid var(--border);
      font-size: 11.5px;
      color: var(--muted);
    }
    .raw-link { font-size: 12px; font-weight: 600; color: var(--accent); }
    .empty { color: var(--muted); padding: 24px 0; }
    .journal-shell {
      max-width: 860px;
      margin: 0 auto;
      background: var(--panel);
      border: 1px solid var(--border);
      border-radius: 18px;
      padding: 26px;
      box-shadow: 0 14px 44px rgba(0, 0, 0, 0.38);
    }
    .journal-header {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      margin-bottom: 18px;
      padding-bottom: 12px;
      border-bottom: 1px solid var(--border);
    }
    .day-nav {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      margin: 0 0 22px;
      padding: 10px 12px;
      background: rgba(255, 255, 255, 0.03);
      border: 1px solid var(--border);
      border-radius: 12px;
      font-size: 12.5px;
    }
    .nav-btn { color: var(--accent); font-weight: 600; }
    .nav-spacer { flex: 1; }
    .content h1, .content h2, .content h3 { color: #fff; line-height: 1.3; }
    .content h1 { font-size: 22px; margin-top: 0; }
    .content h2 { font-size: 17px; border-bottom: 1px solid var(--border); padding-bottom: 6px; margin-top: 26px; }
    .content h3 { font-size: 14px; margin-top: 20px; color: #a7f3d0; }
    .content p, .content li { font-size: 14px; }
    .content blockquote {
      margin: 14px 0;
      padding: 10px 14px;
      border-left: 3px solid var(--accent);
      background: rgba(52, 211, 153, 0.06);
      color: var(--muted);
    }
    .content code {
      font-family: 'JetBrains Mono', ui-monospace, SFMono-Regular, Menlo, monospace;
      background: rgba(255, 255, 255, 0.06);
      padding: 2px 6px;
      border-radius: 5px;
      font-size: 12.5px;
    }
    .content pre {
      background: #0b0e14;
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 12px;
      overflow-x: auto;
    }
    .content pre code { background: none; padding: 0; }
    .content table { width: 100%; border-collapse: collapse; margin: 14px 0; font-size: 13px; }
    .content th, .content td { padding: 8px 10px; text-align: left; border-bottom: 1px solid var(--border); vertical-align: top; }
    .content th { color: var(--muted); font-size: 11px; text-transform: uppercase; letter-spacing: 0.05em; }
    .content img { max-width: 100%; height: auto; border-radius: 10px; }
    .content details {
      margin: 12px 0;
      padding: 10px 12px;
      background: rgba(255, 255, 255, 0.025);
      border: 1px solid var(--border);
      border-radius: 10px;
    }
    .content summary { cursor: pointer; color: var(--accent); font-weight: 600; }
    .mermaid {
      margin: 18px 0;
      padding: 14px;
      min-height: 60px;
      background: #0b0e14;
      border: 1px solid var(--border);
      border-radius: 12px;
      overflow-x: auto;
      text-align: center;
    }
    .mermaid:empty::before {
      content: 'Ładowanie diagramu Mermaid…';
      color: var(--muted);
      font-size: 12px;
    }
    .mermaid svg { max-width: 100%; height: auto; }
    .mermaid-error {
      border-color: rgba(248, 113, 113, 0.45);
      text-align: left;
    }
    .mermaid-error-box { color: #fca5a5; font-size: 13px; }
    .mermaid-error-box strong { display: block; margin-bottom: 6px; color: var(--danger); }
    .mermaid-error-box pre {
      margin: 8px 0 0;
      padding: 8px;
      white-space: pre-wrap;
      overflow-wrap: anywhere;
      background: rgba(248, 113, 113, 0.06);
      border: 1px solid rgba(248, 113, 113, 0.18);
      border-radius: 8px;
      font-size: 11.5px;
    }
    .mermaid-error-box summary { color: #fca5a5; cursor: pointer; margin-top: 8px; }
    .mermaid-fixed {
      margin: -8px 0 16px;
      font-size: 11px;
      color: var(--accent);
      letter-spacing: 0.02em;
    }
    @media (max-width: 640px) {
      body { padding: 12px; }
      .journal-shell { padding: 18px; }
      .page-header { flex-direction: column; }
      .grid { grid-template-columns: 1fr; }
    }
"""


def render_journal_index(
    days_root: Path,
    public_prefix: str = "/docs/days",
    api_prefix: str = "",
) -> str:
    days = _available_days(days_root)
    cards: List[str] = []

    for date_str in days:
        path = days_root / f"{date_str}.md"
        try:
            md_text = path.read_text(encoding="utf-8")
        except OSError:
            md_text = ""
        excerpt = html.escape(_excerpt(md_text))
        meta = html.escape(_file_meta(path))
        cards.append(
            f"""
            <article class="card">
              <div class="card-top">
                <div>
                  <div class="card-day">{html.escape(_date_label(date_str).split(" · ")[-1])}</div>
                  <div class="card-date"><a href="{public_prefix}/{date_str}">{date_str}</a></div>
                </div>
                <span class="badge">📅</span>
              </div>
              <p class="excerpt">{excerpt}</p>
              <div class="card-footer">
                <span>{meta}</span>
                <a class="raw-link" href="{public_prefix}/{date_str}/raw">Markdown ↓</a>
              </div>
            </article>"""
        )

    latest = f" · najnowsza {days[0]}" if days else ""
    body = "".join(cards) if cards else '<p class="empty">Brak dzienników w doc/days.</p>'

    return f"""<!DOCTYPE html>
<html lang="pl">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <meta name="journal-api-prefix" content="{html.escape(api_prefix)}">
  <title>Brain Docs — Dzienniki Dnia</title>
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com">
  <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=JetBrains+Mono:wght@400;600&display=swap" rel="stylesheet">
  <style>{_BASE_CSS}</style>
</head>
<body>
  <div class="container">
    <header class="page-header">
      <div>
        <h1>📅 Dzienniki Dnia</h1>
        <p class="subtitle">{len(days)} notatek{latest} · kliknij dzień, aby otworzyć pełną syntezę</p>
      </div>
      <a class="back-btn" href="http://maps">← Maps &amp; Telemetry</a>
    </header>
    <div class="grid">{body}</div>
  </div>
</body>
</html>"""


def render_journal_detail(
    days_root: Path,
    date_str: str,
    public_prefix: str = "/docs/days",
    api_prefix: str = "",
) -> str:
    path = _journal_path(days_root, date_str)
    md_text = path.read_text(encoding="utf-8")
    html_body = markdown.markdown(
        md_text, extensions=["tables", "fenced_code", "nl2br"]
    )
    html_body = _replace_mermaid_blocks(html_body)
    has_mermaid = 'class="mermaid"' in html_body

    days = _available_days(days_root)
    older: Optional[str] = None
    newer: Optional[str] = None
    if date_str in days:
        pos = days.index(date_str)
        newer = days[pos - 1] if pos > 0 else None
        older = days[pos + 1] if pos + 1 < len(days) else None

    older_link = (
        f'<a class="nav-btn" href="{public_prefix}/{older}">← {older}</a>'
        if older
        else '<span class="nav-spacer"></span>'
    )
    newer_link = (
        f'<a class="nav-btn" href="{public_prefix}/{newer}">{newer} →</a>'
        if newer
        else '<span class="nav-spacer"></span>'
    )

    return f"""<!DOCTYPE html>
<html lang="pl">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <meta name="journal-api-prefix" content="{html.escape(api_prefix)}">
  <title>Brain Journal — {date_str}</title>
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com">
  <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=JetBrains+Mono:wght@400;600&display=swap" rel="stylesheet">
  <style>{_BASE_CSS}</style>
</head>
<body>
  <div class="journal-shell">
    <header class="journal-header">
      <a href="{public_prefix}" class="back-btn">← Wszystkie dni</a>
      <span class="badge">📅 {date_str}</span>
    </header>
    <nav class="day-nav">
      {older_link}
      <a class="raw-link" href="{public_prefix}/{date_str}/raw">Markdown ↓</a>
      {newer_link}
    </nav>
    <main class="content">{html_body}</main>
  </div>
  {_MERMAID_SCRIPT if has_mermaid else ''}
</body>
</html>"""
