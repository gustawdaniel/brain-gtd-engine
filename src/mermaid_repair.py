"""Mermaid syntax repair via DeepSeek with a small on-disk cache.

The browser is the component that actually compiles Mermaid. When its parser
rejects a diagram, the journal page posts the failing source plus the parser
error here. We ask DeepSeek for a corrected diagram and cache the result so a
page refresh does not trigger another LLM call.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, Tuple

import httpx

from .config import DEEPSEEK_API_KEY

logger = logging.getLogger("gtd-mermaid")

DEEPSEEK_CHAT_URL = "https://api.deepseek.com/chat/completions"
CACHE_PATH = Path(
    os.getenv("BRAIN_CACHE_DIR", str(Path.home() / ".cache" / "brain"))
) / "mermaid_fixes.json"
MAX_CACHE_ENTRIES = 500

_SYSTEM_PROMPT = """You repair Mermaid.js diagrams. You return only the corrected Mermaid source.
Do not add Markdown fences, explanations, or comments about your changes.
Preserve the original structure, node ids, labels, and meaning.
Pay special attention to labels containing parentheses, brackets, braces, quotes,
colons, commas, hashes, angle brackets, ampersands, or pipes: wrap the whole label
in double quotes. The result must compile in Mermaid 11."""

_MERMAID_KEYWORDS = (
    "graph",
    "flowchart",
    "sequencediagram",
    "classdiagram",
    "statediagram",
    "erdiagram",
    "gantt",
    "pie",
    "journey",
    "gitgraph",
    "mindmap",
    "timeline",
    "quadrantchart",
    "xychart",
    "block",
    "packet",
    "architecture",
    "kanban",
    "radar",
    "treemap",
    "sankey",
    "c4",
)


def _cache_key(code: str, error: str) -> str:
    return hashlib.sha256((code + "\n---\n" + error).encode("utf-8")).hexdigest()


def _load_cache() -> Dict[str, Dict[str, Any]]:
    if not CACHE_PATH.exists():
        return {}
    try:
        data = json.loads(CACHE_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError) as exc:
        logger.warning(f"Could not read Mermaid repair cache {CACHE_PATH}: {exc}")
        return {}


def _save_cache(cache: Dict[str, Dict[str, Any]]) -> None:
    try:
        CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        if len(cache) > MAX_CACHE_ENTRIES:
            newest = sorted(
                cache.items(), key=lambda item: item[1].get("created_at", 0), reverse=True
            )[:MAX_CACHE_ENTRIES]
            cache = dict(newest)
        tmp_path = CACHE_PATH.with_suffix(".tmp")
        tmp_path.write_text(
            json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        tmp_path.replace(CACHE_PATH)
    except OSError as exc:
        logger.error(f"Could not write Mermaid repair cache {CACHE_PATH}: {exc}")


def _clean_response(text: str) -> str:
    text = text.strip()
    fenced = re.search(r"```(?:mermaid)?\s*(.*?)```", text, re.S | re.I)
    if fenced:
        text = fenced.group(1).strip()
    else:
        lines = text.splitlines()
        if lines and lines[0].strip().lower() in ("mermaid", "```mermaid"):
            lines = lines[1:]
        text = "\n".join(lines).strip()
        text = re.sub(r"^```(?:mermaid)?\s*", "", text, flags=re.I)
        text = re.sub(r"\s*```$", "", text)
    return text.strip()


def _looks_like_mermaid(text: str) -> bool:
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("%%"):
            continue
        lowered = line.lower()
        return any(lowered.startswith(keyword) for keyword in _MERMAID_KEYWORDS)
    return False


async def repair_mermaid_diagram(code: str, error: str) -> Tuple[str, str, str]:
    """Return ``(fixed_code, source, detail)`` for a broken Mermaid diagram.

    ``source`` is one of ``cache``, ``llm``, ``no-key``, ``no-change`` or
    ``error``. The original code is returned unchanged when no safe repair is
    available, so the caller can surface the parser error instead of silently
    rendering something wrong.
    """
    code = code.strip()
    error = error.strip()
    if not code:
        return code, "no-change", "Puste źródło diagramu."

    key = _cache_key(code, error)
    cache = _load_cache()
    cached = cache.get(key)
    if cached and cached.get("fixed"):
        return str(cached["fixed"]), "cache", ""

    if not DEEPSEEK_API_KEY:
        logger.warning("DEEPSEEK_API_KEY is not configured; cannot repair Mermaid")
        return code, "no-key", "Brak DEEPSEEK_API_KEY w środowisku GTD Engine."

    user_prompt = (
        "The diagram below failed to compile in Mermaid 11.\n\n"
        f"Parser error:\n{error[:4000] or '(no parser message)'}\n\n"
        "Diagram source:\n"
        f"```mermaid\n{code[:16000]}\n```\n\n"
        "Return the complete corrected diagram source only."
    )

    try:
        async with httpx.AsyncClient(timeout=60.0) as client:
            response = await client.post(
                DEEPSEEK_CHAT_URL,
                headers={
                    "Authorization": f"Bearer {DEEPSEEK_API_KEY}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": "deepseek-chat",
                    "messages": [
                        {"role": "system", "content": _SYSTEM_PROMPT},
                        {"role": "user", "content": user_prompt},
                    ],
                    "temperature": 0,
                    "max_tokens": 2500,
                },
            )
    except httpx.HTTPError as exc:
        logger.error(f"DeepSeek Mermaid repair request failed: {exc}")
        return code, "error", f"Błąd połączenia z DeepSeek: {exc}"

    if response.status_code != 200:
        detail = response.text[:500]
        logger.error(f"DeepSeek Mermaid repair HTTP {response.status_code}: {detail}")
        return code, "error", f"DeepSeek HTTP {response.status_code}: {detail}"

    try:
        payload = response.json()
        fixed = payload["choices"][0]["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        logger.error(f"Unexpected DeepSeek Mermaid response: {exc}")
        return code, "error", "Nieoczekiwana odpowiedź DeepSeek."

    fixed = _clean_response(str(fixed))
    if not fixed or fixed == code:
        return code, "no-change", "LLM nie zmienił diagramu."
    if not _looks_like_mermaid(fixed):
        return code, "no-change", "Odpowiedź LLM nie wygląda na diagram Mermaid."

    cache[key] = {
        "fixed": fixed,
        "error": error[:500],
        "created_at": time.time(),
    }
    _save_cache(cache)
    logger.info(f"Repaired Mermaid diagram via DeepSeek ({len(code)} -> {len(fixed)} chars)")
    return fixed, "llm", ""
