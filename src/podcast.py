import asyncio
import email.utils
import json
import logging
import os
import subprocess
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional
from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, HTMLResponse

logger = logging.getLogger("gtd-podcast")

DATA_DIR = Path.home() / ".local" / "share" / "brain-podcast"
EPISODES_DIR = DATA_DIR / "episodes"
EPISODES_DIR.mkdir(parents=True, exist_ok=True)
METADATA_FILE = DATA_DIR / "episodes_meta.json"
ARCHIVE_ROOT = Path(__file__).resolve().parent.parent.parent / "llm-archive"

PODCAST_SECRET_TOKEN = os.getenv("PODCAST_SECRET_TOKEN", "")

router = APIRouter(prefix="/podcast", tags=["podcast"])


def load_episodes() -> List[Dict[str, Any]]:
    if not METADATA_FILE.exists():
        return []
    try:
        loaded = json.loads(METADATA_FILE.read_text(encoding="utf-8"))
        return [e for e in loaded if isinstance(e, dict)]
    except Exception as e:
        logger.error(f"Failed to load podcast episodes: {e}")
        return []


def resolve_base_url(request: Request) -> str:
    """Resolves the external base URL, prioritizing X-Forwarded headers and Tailscale domain."""
    f_proto = request.headers.get("x-forwarded-proto")
    f_host = request.headers.get("x-forwarded-host") or request.headers.get("host")
    if f_host and "127.0.0.1" not in f_host and "localhost" not in f_host:
        proto = f_proto or ("https" if "ts.net" in f_host else "http")
        return f"{proto}://{f_host}".rstrip("/")
    return os.getenv("PODCAST_BASE_URL", "http://localhost:8777")


def generate_rss_xml(base_url: str, token: Optional[str] = None) -> str:
    episodes = load_episodes()

    rss = ET.Element("rss", {
        "version": "2.0",
        "xmlns:itunes": "http://www.itunes.com/dtds/podcast-1.0.dtd",
        "xmlns:content": "http://purl.org/rss/1.0/modules/content/"
    })
    channel = ET.SubElement(rss, "channel")

    ET.SubElement(channel, "title").text = "Brain Personal Audio Feed"
    ET.SubElement(channel, "link").text = f"{base_url}/podcast"
    ET.SubElement(channel, "language").text = "pl-PL"
    ET.SubElement(channel, "description").text = (
        "Autonomicznie generowany dzienny feed audio: architektura systemów, "
        "nowości open source, arXiv i Hacker News bez clickbaitu."
    )
    ET.SubElement(channel, "itunes:author").text = os.getenv("PODCAST_AUTHOR", "Brain OS")
    ET.SubElement(channel, "itunes:explicit").text = "no"

    owner = ET.SubElement(channel, "itunes:owner")
    ET.SubElement(owner, "itunes:name").text = os.getenv("PODCAST_OWNER_NAME", "Brain OS")
    ET.SubElement(owner, "itunes:email").text = os.getenv("PODCAST_OWNER_EMAIL", "podcast@example.com")

    category = ET.SubElement(channel, "itunes:category", {"text": "Technology"})
    ET.SubElement(category, "itunes:category", {"text": "Tech News"})

    for ep in episodes:
        item = ET.SubElement(channel, "item")
        ET.SubElement(item, "title").text = ep.get("title", "Odcinek")
        ET.SubElement(item, "guid", {"isPermaLink": "false"}).text = ep.get("id", "")

        pub_raw = ep.get("published_at", "")
        try:
            pub_dt = datetime.fromisoformat(pub_raw)
            pub_str = email.utils.format_datetime(pub_dt)
        except Exception:
            pub_str = pub_raw

        ET.SubElement(item, "pubDate").text = pub_str
        ET.SubElement(item, "itunes:duration").text = str(ep.get("duration_seconds", 0))

        summary = ep.get("summary_markdown", "")
        clean_desc = summary.replace("#", "").replace("*", "").strip()[:500]
        ET.SubElement(item, "description").text = clean_desc

        filename = ep.get("audio_filename", "")
        token_param = f"?token={token}" if token else ""
        enclosure_url = f"{base_url}/podcast/episodes/{filename}{token_param}"

        ET.SubElement(item, "enclosure", {
            "url": enclosure_url,
            "length": str(ep.get("file_size_bytes", 1048576)),
            "type": "audio/mpeg"
        })

    xml_bytes: bytes = ET.tostring(rss, encoding="utf-8", xml_declaration=True)
    return xml_bytes.decode("utf-8")


@router.get("/feed")
@router.get("/feed.xml")
@router.head("/feed")
@router.head("/feed.xml")
def get_podcast_feed(request: Request, token: Optional[str] = Query(None)):
    """Standard RSS 2.0 with iTunes extensions for podcast players."""
    base_url = resolve_base_url(request)
    xml_str = generate_rss_xml(base_url, token)
    return Response(content=xml_str, media_type="application/rss+xml")


@router.get("/episodes/{filename}")
@router.head("/episodes/{filename}")
def stream_podcast_file(filename: str):
    """Streams the requested MP3 episode file."""
    path = EPISODES_DIR / filename
    if not path.exists():
        raise HTTPException(status_code=404, detail="Plik odcinka nie istnieje")
    return FileResponse(path, media_type="audio/mpeg", filename=filename)


@router.post("/generate")
async def trigger_generate_podcast():
    """Triggers podcast generation in the background."""
    cmd = [
        str(Path.home() / ".local" / "bin" / "uv"),
        "run",
        "python",
        "-m",
        "src.audio_feed.rss_server",
        "--generate-daily"
    ]
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=str(ARCHIVE_ROOT),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE
    )
    return {"status": "started", "message": "Generowanie nowego odcinka podcastu uruchomione w tle."}


@router.get("", response_class=HTMLResponse)
@router.get("/", response_class=HTMLResponse)
def get_podcast_page(request: Request):
    """Web interface with player and RSS subscribe instructions."""
    base_url = resolve_base_url(request)
    episodes = load_episodes()
    rss_url = f"{base_url}/podcast/feed"

    episodes_cards = ""
    for ep in episodes:
        audio_src = f"/podcast/episodes/{ep.get('audio_filename')}"
        duration_min = round(ep.get("duration_seconds", 0) / 60, 1)
        size_mb = round(ep.get("file_size_bytes", 0) / (1024 * 1024), 2)
        pub = ep.get("published_at", "")[:10]

        episodes_cards += f"""
        <div class="card">
            <div class="card-header">
                <div>
                    <span class="badge">Odcinek #{ep.get('episode_number')}</span>
                    <span class="meta-tag">{pub}</span>
                    <span class="meta-tag">⏱️ {duration_min} min</span>
                    <span class="meta-tag">📦 {size_mb} MB</span>
                </div>
            </div>
            <h2>{ep.get('title')}</h2>
            <audio controls preload="none" style="width: 100%; margin: 15px 0;">
                <source src="{audio_src}" type="audio/mpeg">
                Twoja przeglądarka nie wspiera odtwarzacza audio.
            </audio>
            <details>
                <summary style="cursor: pointer; color: #38bdf8; font-weight: 500;">Pokaż transkrypcję i skrypt odcinka ▾</summary>
                <div class="script-body" style="margin-top: 10px; background: #090d16; padding: 15px; border-radius: 8px; font-size: 0.9em; white-space: pre-wrap;">
{ep.get('summary_markdown', '')}
                </div>
            </details>
        </div>
        """

    return f"""<!DOCTYPE html>
<html lang="pl">
<head>
  <meta charset="UTF-8">
  <title>Brain Audio Feed 🎙️ — Twój Prywatny Podcast Technologiczny</title>
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&display=swap" rel="stylesheet">
  <style>
    :root {{
      --bg: #0b0f19;
      --card-bg: #111827;
      --accent: #38bdf8;
      --text: #f1f5f9;
      --text-muted: #94a3b8;
      --border: #1e293b;
    }}
    * {{ box-sizing: border-box; margin: 0; padding: 0; }}
    body {{
      font-family: 'Inter', sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.6;
      padding: 30px 20px;
    }}
    .container {{
      max-width: 900px;
      margin: 0 auto;
    }}
    header {{
      margin-bottom: 30px;
      border-bottom: 1px solid var(--border);
      padding-bottom: 20px;
    }}
    h1 {{
      font-size: 2em;
      color: #fff;
      display: flex;
      align-items: center;
      gap: 12px;
    }}
    .rss-box {{
      background: #1e293b;
      padding: 16px;
      border-radius: 8px;
      margin: 20px 0;
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      border-left: 4px solid var(--accent);
    }}
    .rss-box input {{
      flex: 1;
      min-width: 250px;
      background: #0f172a;
      border: 1px solid #334155;
      padding: 8px 12px;
      border-radius: 6px;
      color: #38bdf8;
      font-family: monospace;
    }}
    button {{
      background: var(--accent);
      color: #0f172a;
      border: none;
      padding: 8px 16px;
      border-radius: 6px;
      font-weight: 600;
      cursor: pointer;
      transition: all 0.2s;
    }}
    button:hover {{
      background: #7dd3fc;
    }}
    .card {{
      background: var(--card-bg);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 24px;
      margin-bottom: 24px;
      box-shadow: 0 4px 6px -1px rgba(0, 0, 0, 0.2);
    }}
    .badge {{
      background: rgba(56, 189, 248, 0.15);
      color: var(--accent);
      padding: 4px 10px;
      border-radius: 9999px;
      font-size: 0.8em;
      font-weight: 600;
    }}
    .meta-tag {{
      color: var(--text-muted);
      font-size: 0.85em;
      margin-left: 10px;
    }}
    h2 {{
      font-size: 1.3em;
      margin-top: 10px;
      color: #fff;
    }}
  </style>
</head>
<body>
  <div class="container">
    <header>
      <h1>🎙️ Brain Audio Feed</h1>
      <p style="color: var(--text-muted); margin-top: 6px;">
        Zastępca algorytmów YouTube — codzienna syntetyczna audycja inżynieryjna (Hacker News, arXiv, GitHub releases) czytana przez lokalny model Piper TTS.
      </p>
    </header>

    <div class="rss-box">
      <div>
        <strong>Link do subskrypcji w telefonie (RSS):</strong>
        <p style="font-size: 0.85em; color: var(--text-muted);">Dodaj ten link w Pocket Casts, AntennaPod lub dowolnym odtwarzaczu podcastów:</p>
      </div>
      <input type="text" id="rssLink" value="{rss_url}" readonly>
      <button onclick="copyRss()">Kopiuj URL</button>
    </div>

    <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 20px;">
      <h3 style="color: #fff;">Odcinki ({len(episodes)}):</h3>
      <button onclick="triggerGen()" style="background: #334155; color: #fff;">⚡ Wygeneruj Nowy Odcinek</button>
    </div>

    {episodes_cards}

  </div>

  <script>
    function copyRss() {{
      const copyText = document.getElementById("rssLink");
      copyText.select();
      navigator.clipboard.writeText(copyText.value);
      alert("Skopiowano link do schowka: " + copyText.value);
    }}

    async function triggerGen() {{
      if (!confirm("Czy chcesz uruchomić generację nowego odcinka audio w tle?")) return;
      try {{
        const res = await fetch("/podcast/generate", {{ method: "POST" }});
        const data = await res.json();
        alert(data.message || "Zadanie uruchomione!");
      }} catch (e) {{
        alert("Błąd: " + e);
      }}
    }}
  </script>
</body>
</html>"""
