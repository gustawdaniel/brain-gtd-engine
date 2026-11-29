import os
import json
import logging
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional
import httpx

from .profile import profile
from .config import GROQ_API_KEY

logger = logging.getLogger("gtd-rag")

ARCHIVE_API_URL = os.getenv("ARCHIVE_API_URL", "http://brain-db:8080/api/v1/search")
WINDOWS_DB_PATH = Path.home() / ".local" / "share" / "window-tracker" / "windows.db"
GROQ_CHAT_URL = "https://api.groq.com/openai/v1/chat/completions"


async def search_llm_archive(query: str, limit: int = 5) -> List[Dict[str, Any]]:
    """Performs hybrid semantic search on the central Brain LLM Archive (58k+ messages)."""
    headers = {"Content-Type": "application/json"}
    payload = {"query": query, "limit": limit}

    async with httpx.AsyncClient(timeout=15.0) as client:
        try:
            resp = await client.post(ARCHIVE_API_URL, headers=headers, json=payload)
            if resp.status_code == 200:
                data = resp.json()
                # `resp.json()` jest `Any`, więc filtrujemy po typie: odpowiedź
                # archiwum ma być listą obiektów, cokolwiek innego odrzucamy.
                results = data.get("results") or []
                return [r for r in results if isinstance(r, dict)]
            else:
                logger.warning(f"Archive search failed ({resp.status_code}): {resp.text}")
        except Exception as e:
            logger.error(f"Error querying LLM Archive: {e}")
    return []


def search_window_history(query: str, limit: int = 5) -> List[Dict[str, Any]]:
    """Finds correlated window/app focus blocks matching the query."""
    if not WINDOWS_DB_PATH.exists():
        return []

    try:
        with sqlite3.connect(WINDOWS_DB_PATH) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute("""
                SELECT 
                    datetime(ts_start/1000, 'unixepoch', 'localtime') as start_time,
                    app_class,
                    window_title,
                    round(duration_ms/1000.0/60.0, 1) as minutes,
                    category
                FROM window_activity
                WHERE window_title LIKE ? OR app_class LIKE ?
                ORDER BY id DESC
                LIMIT ?
            """, (f"%{query}%", f"%{query}%", limit)).fetchall()
            return [dict(r) for r in rows]
    except Exception as e:
        logger.error(f"Error reading window history: {e}")
        return []


async def ask_infinite_memory(question: str) -> Dict[str, Any]:
    """RAG pipeline po całej pamięci cyfrowej właściciela instalacji (LLM Archive + okna)."""
    # 1. Retrieve knowledge chunks
    archive_results = await search_llm_archive(question, limit=5)

    # 2. Correlate with window tracker
    # Extract keywords from question
    keywords = [w for w in question.split() if len(w) > 4]
    window_results = []
    if keywords:
        window_results = search_window_history(keywords[0], limit=4)

    # 3. Format context for Groq LLM
    context_chunks = []
    sources = []

    for idx, res in enumerate(archive_results, start=1):
        cid = res.get("conversation_id", "")
        platform = res.get("platform", "unknown")
        title = res.get("title", "Bez tytułu")
        date_str = res.get("started_at", "")[:10]
        text = res.get("chunk_text", "").strip()

        context_chunks.append(
            f"--- ŹRÓDŁO [{idx}] ---\n"
            f"Platforma: {platform.upper()} | Data: {date_str} | Rozmowa: \"{title}\" (ID: {cid})\n"
            f"Treść:\n{text}\n"
        )
        sources.append({
            "index": idx,
            "conversation_id": cid,
            "platform": platform,
            "title": title,
            "date": date_str,
            "archive_url": f"http://archive/conversations/{cid}" if cid else None
        })

    window_context_str = ""
    if window_results:
        window_context_str = "\nPowiązana aktywność w oknach na komputerze (Window Tracker):\n"
        for w in window_results:
            window_context_str += f"- [{w['start_time']}] Aplikacja: {w['app_class']} | Okno: {w['window_title']} ({w['minutes']} min)\n"

    full_context = "\n".join(context_chunks) + window_context_str

    if not full_context.strip():
        return {
            "question": question,
            "answer": "Nie znaleziono w archiwum wystarczających informacji na ten temat. Sprawdź pisownię lub zapytaj o inny aspekt.",
            "sources": []
        }

    # 4. Generate answer via Groq Qwen
    owner = profile().owner_label()
    system_prompt = (
        f"Jesteś {profile().assistant_role} i wyszukiwarką pamięci cyfrowej {owner} (Infinite Memory Q&A). "
        f"Twoim zadaniem jest odpowiedzieć na pytanie {owner} w języku polskim, bazując WYŁĄCZNIE na dostarczonych fragmentach "
        "przeszłych rozmów z LLM-ami (ChatGPT, Claude, Antigravity, DeepSeek) oraz aktywności w oknach.\n\n"
        "Zasady:\n"
        "1. Bądź precyzyjny, konkretny i rzeczowy. Przytaczaj daty, podjęte decyzje, nazwy technologii i argumenty.\n"
        "2. W tekście odwołuj się do źródeł za pomocą znaczników [1], [2] itp.\n"
        "3. Jeśli w źródłach są sprzeczne lub zmieniające się w czasie decyzje, wskaż chronologię (co ustalono wcześniej, a co później).\n"
        "4. Jeśli źródła nie dają pełnej odpowiedzi, jasno to napisz, nie zmyślaj faktów."
    )

    headers = {
        "Authorization": f"Bearer {GROQ_API_KEY}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": "qwen/qwen3.8-27b",
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": f"Pytanie {owner}: {question}\n\nOdnaleziony kontekst z pamięci cyfrowej:\n{full_context}"}
        ],
        "temperature": 0.2,
        "max_tokens": 850,
    }

    async with httpx.AsyncClient(timeout=30.0) as client:
        try:
            resp = await client.post(GROQ_CHAT_URL, headers=headers, json=payload)
            if resp.status_code == 200:
                data = resp.json()
                answer = data["choices"][0]["message"]["content"].strip()
                return {
                    "question": question,
                    "answer": answer,
                    "sources": sources
                }
            else:
                logger.error(f"Groq API error ({resp.status_code}): {resp.text}")
                return {
                    "question": question,
                    "answer": f"Błąd modelu AI ({resp.status_code}).",
                    "sources": sources
                }
        except Exception as e:
            logger.error(f"Failed to query Groq: {e}")
            return {
                "question": question,
                "answer": f"Błąd komunikacji z modelem AI: {e}",
                "sources": sources
            }
