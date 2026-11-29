import asyncio
import json
import logging
import re
from typing import Any, Dict
import httpx
from .config import GROQ_API_KEY, TZ, TZ_NAME
from .profile import profile

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

GROQ_CHAT_URL = "https://api.groq.com/openai/v1/chat/completions"


def get_router_system_prompt() -> str:
    """Buduje prompt z aktualną datą i czasem w strefie instalacji (BRAIN_TZ)."""
    tz = TZ
    now = datetime.now(tz)
    now_str = now.strftime("%Y-%m-%d %H:%M (%A)")
    today_str = now.strftime("%Y-%m-%d")
    tomorrow = now + timedelta(days=1)
    tomorrow_str = tomorrow.strftime("%Y-%m-%d")

    try:
        from .projects import get_router_prompt_guidance
        projects_guidance = get_router_prompt_guidance()
    except Exception:
        projects_guidance = "AKTYWNE PROJEKTY: (rejestr niedostępny — nie podawaj 'clickup_list_name')"

    # Nazwy list do wyboru pochodzą z rejestru instalacji, nie z kodu: klient ma
    # swoje listy, więc zaszyta lista ("studia", "ksiazki", ...) kierowałaby jego
    # zadania na listę domyślną po cichu.
    try:
        from .clickup_lists import prompt_choices

        list_keys = [str(c["key"]) for c in prompt_choices()]
    except Exception:
        list_keys = []
    list_enum = " | ".join(f'"{k}"' for k in list_keys) or '"default"'

    # Personalizacja to dane instalacji (profil), nie kod — patrz src/profile.py.
    owner = profile().owner_label()
    return f"""Jesteś inteligentnym, strategicznym Routerem GTD (Getting Things Done) i Chief of Staff dla {owner}.
Twoim celem jest natychmiastowe przetworzenie surowej notatki głosowej lub przemyślenia na ustrukturyzowaną decyzję GTD w formacie JSON.

BIEŻĄCY CZAS SYSTEMOWY (strefa {TZ_NAME}):
- Aktualny czas i data: {now_str}
- "dzisiaj" = {today_str}
- "jutro" = {tomorrow_str}

{projects_guidance}

Zasady klasyfikacji GTD i parsowania czasu:
1. "type" (dokładnie jeden):
   - "calendar": Twarda rama dnia. Coś, co dzieje się o KONKRETNEJ godzinie lub w KONKRETNYM dniu (spotkanie, call, wizyta, zajęcia, dyżur, egzamin z ustaloną datą). Trafia TYLKO do Google Calendar, nie jest zadaniem do odhaczania.
   - "next_action": Jedna konkretna, fizyczna czynność do wykonania przy najbliższej okazji (np. "napisać maila do X", "kupić Y"). Może mieć termin wykonania (deadline), ale NIE ma godziny.
   - "project": Wynik wymagający więcej niż jednej czynności (np. "przygotować się do egzaminu", "znaleźć promotora"). ZAWSZE podaj "first_next_action": pierwszą konkretną czynność.
   - "waiting_for": Coś, na co czekam od innej osoby lub instytucji (np. "czekam na decyzję dziekanatu", "Jan ma mi odesłać umowę"). Podaj "waiting_on" (od kogo) i "suggested_due_date" = dzień, w którym trzeba sprawdzić/przypomnieć się (domyślnie za 7 dni).
   - "someday_maybe": Pomysł lub chęć bez zobowiązania ("kiedyś chciałbym...", "może warto...", "fajnie byłoby..."). Bez dat.
   - "note": Luźna myśl, insight, wiedza techniczna, spostrzeżenie do projektu.
   - "reference": Materiał referencyjny, link, cytat, dane kontaktowe.
2. "target":
   - "human": Zadanie wymagające fizycznej obecności, spotkania z ludźmi, nauki, decyzji strategicznej.
   - "ai_agent": Zadanie analizy danych, programistyczne, researchu w sieci, audytu kodu (tylko dla "next_action" i "project").
3. "project_slug":
   - Wybierz dokładnie jeden slug z listy aktywnych projektów powyżej (albo "general", jeśli nic nie pasuje).
4. "clickup_list_name":
   - Wybierz klucz listy z sekcji LISTY CLICKUP DO WYBORU powyżej (albo null, jeśli żadna nie pasuje).
5. Daty i godziny. ZASADA: termin wykonania (deadline) to NIE jest wydarzenie w kalendarzu.
   - Tylko dla "calendar": "calendar_needed": true, "start_datetime" i "end_datetime" w ISO-8601 w lokalnej strefie {TZ_NAME}.
     - Np. "dzisiaj o 19.30 spotkanie z klientem do 22.00" -> start "{today_str}T19:30:00", end "{today_str}T22:00:00".
     - Podano tylko start -> end = start + 60 min. Podano tylko dzień bez godziny -> start "YYYY-MM-DDT00:00:00", end null (wydarzenie całodniowe).
   - Dla wszystkich innych typów: "calendar_needed": false, "start_datetime": null, "end_datetime": null.
     - "na jutro", "do piątku", "przed egzaminem" -> tylko "suggested_due_date": "YYYY-MM-DD".
   - Brak daty -> "suggested_due_date": null.
6. Weryfikacja po wydarzeniu (tylko "calendar"):
   - Jeśli wydarzenie ma rezultat, który trzeba potem sprawdzić lub na który trzeba zareagować (decyzja promotora, wynik wizyty w urzędzie, ustalenia z rozmowy biznesowej), ustaw "followup_title": krótka czynność weryfikacyjna, np. "Spisać ustalenia i następny krok po spotkaniu z prof. X".
   - Dla wydarzeń towarzyskich, rutyn i zajęć bez rezultatu do sprawdzenia: "followup_title": null.

ODPOWIADAJ WYŁĄCZNIE CZYSTYM JSONEM (bez żadnych znaczników markdown typu ```json, tylko sam obiekt JSON).
Schemat JSON:
{{
  "type": "calendar" | "next_action" | "project" | "waiting_for" | "someday_maybe" | "note" | "reference",
  "project_slug": "nazwa-projektu",
  "project_title": "Czytelny Tytuł Projektu",
  "title": "Tytuł (czyste sedno, np. 'Spotkanie z klientem')",
  "target": "human" | "ai_agent",
  "calendar_needed": boolean,
  "start_datetime": "YYYY-MM-DDTHH:MM:SS" | null,
  "end_datetime": "YYYY-MM-DDTHH:MM:SS" | null,
  "suggested_due_date": "YYYY-MM-DD" | null,
  "first_next_action": "Pierwsza konkretna czynność (tylko project)" | null,
  "waiting_on": "Od kogo czekam (tylko waiting_for)" | null,
  "followup_title": "Czynność weryfikacyjna po wydarzeniu (tylko calendar)" | null,
  "clickup_list_name": {list_enum},
  "markdown_content": "Sformatowana treść notatki do dopisania do projektu w pliku README.md",
  "summary_notification": "Krótkie podsumowanie dla notyfikacji"
}}
"""


# Groq on_demand counts the requested max_tokens (not the generated ones) against a
# 1000 output-tokens/minute limit, so the budget is sized to the transcript length.
# Measured 2026-10-02 on 16 notes (10-5000 chars): completion ~ 265 + 0.046*chars, noise +-120.
# The model summarizes rather than copies, so output barely grows with the transcript.
# Limit = worst short note (331) + ~100 margin; two short notes now fit in one minute.
MAX_TOKENS_FLOOR = 430
MAX_TOKENS_CEIL = 1000
TOKENS_BASE = 430
TOKENS_PER_CHAR = 0.05


def router_max_tokens(raw_text: str) -> int:
    estimate = TOKENS_BASE + TOKENS_PER_CHAR * len(raw_text)
    return int(min(MAX_TOKENS_CEIL, max(MAX_TOKENS_FLOOR, estimate)))


async def route_gtd_thought(raw_text: str) -> Dict[str, Any]:
    """Analyzes raw thought using Groq Qwen/Llama and returns structured GTD decision."""
    if not GROQ_API_KEY:
        raise ValueError("GROQ_API_KEY is not set.")

    headers = {
        "Authorization": f"Bearer {GROQ_API_KEY}",
        "Content-Type": "application/json",
        "User-Agent": "BrainGTD/1.0",
    }

    system_prompt = get_router_system_prompt()
    payload: Dict[str, Any] = {
        "model": "qwen/qwen3.8-27b",
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": f"Oto moja surowa notatka:\n\n{raw_text}"}
        ],
        "temperature": 0.1,
        "max_tokens": router_max_tokens(raw_text)
    }


    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.post(GROQ_CHAT_URL, headers=headers, json=payload)
        # Two notes within a minute exceed the output-token limit: wait for the window and retry once.
        if resp.status_code == 429:
            wait_s = min(float(resp.headers.get("retry-after", "30")), 65.0)
            logger.warning(f"Groq rate limit hit, retrying router call in {wait_s:.0f}s")
            await asyncio.sleep(wait_s)
            resp = await client.post(GROQ_CHAT_URL, headers=headers, json=payload)
        if resp.status_code != 200:
            logger.error(f"Groq Chat error {resp.status_code}: {resp.text}")
            resp.raise_for_status()

        data = resp.json()
        # Truncated JSON would lose the whole note: retry once with the full budget.
        if data["choices"][0].get("finish_reason") == "length" and payload["max_tokens"] < MAX_TOKENS_CEIL:
            logger.warning(f"Router output truncated at {payload['max_tokens']} tokens, retrying with {MAX_TOKENS_CEIL}")
            payload["max_tokens"] = MAX_TOKENS_CEIL
            await asyncio.sleep(61)
            resp = await client.post(GROQ_CHAT_URL, headers=headers, json=payload)
            resp.raise_for_status()
            data = resp.json()
        usage = {
            "completion_tokens": data.get("usage", {}).get("completion_tokens"),
            "max_tokens": payload["max_tokens"],
        }
        content = data["choices"][0]["message"]["content"].strip()

        # Clean any accidental markdown code fence
        content = re.sub(r"^```json\s*", "", content)
        content = re.sub(r"^```\s*", "", content)
        content = re.sub(r"\s*```$", "", content)

        try:
            parsed: Dict[str, Any] = json.loads(content)
            parsed["_usage"] = usage
            return parsed
        except json.JSONDecodeError as e:
            logger.warning(f"Failed to parse JSON directly ({e}). Raw content: {content}")
            # Fallback extraction
            match = re.search(r"\{.*\}", content, re.DOTALL)
            if match:
                parsed = json.loads(match.group(0))
                parsed["_usage"] = usage
                return parsed
            raise
