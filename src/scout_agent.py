import json
import logging
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional
from agno.agent import Agent
from .profile import profile
from .config import DEEPSEEK_API_KEY, GROQ_API_KEY, PROJECTS_ROOT, TAVILY_API_KEY
from .google_calendar import (
    get_upcoming_schedule,
    check_calendar_slot,
    schedule_calendar_event,
    update_calendar_event,
)

logger = logging.getLogger("gtd-scout-agent")


def _safe_web_search_class():
    from agno.tools.duckduckgo import DuckDuckGoTools

    class SafeWebSearch(DuckDuckGoTools):
        """DuckDuckGo, które nie rzuca wyjątkami do agenta.

        Brak wyników, timeout czy pusta fraza to normalny wynik wyszukiwania, nie
        błąd aplikacji: model dostaje czytelny komunikat i szuka dalej, a Bugsink
        nie zbiera tysięcy `DDGSException` (2026-11-12: 1300 zdarzeń w 2,5 h).
        Bez `search_news` — model i tak mylił nazwę (`news_search`).
        """

        def __init__(self) -> None:
            super().__init__(enable_news=False)

        def web_search(self, query: str, max_results: int = 5) -> str:
            """Use this function to search the web for a query.

            Args:
                query(str): The query to search for.
                max_results (optional, default=5): The maximum number of results to return.

            Returns:
                The search results from the web.
            """
            if not (query or "").strip():
                return json.dumps({"error": "Puste zapytanie — podaj frazę do wyszukania."}, ensure_ascii=False)
            try:
                return str(super().web_search(query=query, max_results=max_results))
            except Exception as e:
                logger.warning(f"Web search failed for {query!r}: {type(e).__name__}: {e}")
                return json.dumps({"results": [], "note": f"Brak wyników ({type(e).__name__}). Spróbuj innej frazy."}, ensure_ascii=False)

    return SafeWebSearch


def SafeWebSearch():
    return _safe_web_search_class()()


def get_scout_agent() -> Agent:
    """Builds an Agno intelligence scout agent powered by DeepSeek-V3 and Tavily."""
    if DEEPSEEK_API_KEY:
        from agno.models.deepseek import DeepSeek
        model = DeepSeek(id="deepseek-chat", api_key=DEEPSEEK_API_KEY, max_tokens=2048)
        logger.info("Instantiated Agno Scout with DeepSeek-V3 (deepseek-chat)")
    elif GROQ_API_KEY:
        from agno.models.groq import Groq
        model = Groq(id="qwen/qwen3.8-27b", api_key=GROQ_API_KEY, max_tokens=1024)
        logger.info("Instantiated Agno Scout with Groq fallback (qwen3.8-27b)")
    else:
        raise ValueError("Neither DEEPSEEK_API_KEY nor GROQ_API_KEY is configured.")

    tools = []
    if TAVILY_API_KEY:
        from agno.tools.tavily import TavilyTools
        tools.append(TavilyTools(api_key=TAVILY_API_KEY))
        logger.info("Instantiated Agno Scout with TavilyTools")
    else:
        tools.append(SafeWebSearch())
        logger.info("Instantiated Agno Scout with DuckDuckGoTools fallback")

    # Narzędzia Kalendarza Google (Odczyt i Zapis ze scalonego modułu google_calendar)
    tools.extend([
        get_upcoming_schedule,
        check_calendar_slot,
        schedule_calendar_event,
        update_calendar_event,
    ])
    logger.info("Registered Google Calendar tools in Agno Scout")

    who = profile().owner_label()
    stations = profile().workstation_sentence()
    return Agent(
        model=model,
        description=(
            f"Jesteś zaawansowanym agentem zwiadowczym (Intelligence Scout) dla {who} w systemie Brain GTD. "
            "Twoim celem jest przeprowadzenie rzetelnego, inżynierskiego zwiadu (web search, analiza twardych faktów, synteza), "
            f"w oparciu o istniejącą wiedzę z dokumentacji projektów {who}, zebranie zweryfikowanych linków, weryfikację "
            "lub planowanie kalendarza (Google Calendar) oraz przygotowanie kompaktowego, wysokosygnałowego briefu "
            f"do sesji strategicznej dla {who} i asystenta kodującego. {stations}"
        ),
        instructions=[
            "ZAWSZE uwzględniaj istniejący kontekst projektu z README.md - nie sugeruj rzeczy sprzecznych z przyjętym stosem technologicznym.",
            "Przeszukaj internet dostępnym narzędziem wyszukiwania (wyłącznie funkcjami z listy narzędzi) jeśli zadanie wymaga zewnętrznych informacji, wersji bibliotek, ofert lub benchmarków. Brak wyników to nie błąd — zmień frazę albo kontynuuj bez wyszukiwania.",
            "Gdy zadanie dotyczy terminów, dostępności, planowania lub spotkań, sprawdź kalendarz za pomocą get_upcoming_schedule lub check_calendar_slot.",
            "Jeśli zadanie wyraźnie wymaga zaplanowania/zarezerwowania terminu (np. spotkanie, rozmowa), użyj schedule_calendar_event z poprawną datą i godziną.",
            "Zbieraj twarde fakty: konkretne wersje, biblioteki, oficjalne repozytoria GitHub, bezpośrednie linki markdown.",
            "Sformatuj odpowiedź po polsku w czystym, technicznym formacie Markdown.",
            f"Wypunktuj 2-4 kluczowe pytania lub decyzje strategiczne / architektoniczne, które {who} musi rozstrzygnąć.",
            "Sformułuj gotowy, konkretny prompt startowy dla asystenta kodującego, który pozwoli natychmiast rozpocząć kodowanie lub konfigurację."
        ],
        tools=tools,
        markdown=True
    )


def load_project_context(project_slug: str) -> str:
    """Reads existing project documentation to ground the scout in reality."""
    proj_dir = PROJECTS_ROOT / project_slug
    readme_file = proj_dir / "README.md"
    if not readme_file.exists():
        return ""
    try:
        content = readme_file.read_text(encoding="utf-8").strip()
        if len(content) > 3500:
            return content[:3500] + "\n...[obcięto dalszą część historii projektu]"
        return content
    except Exception as e:
        logger.warning(f"Could not read existing project context for {project_slug}: {e}")
        return ""


def run_reconnaissance(project_slug: str, task_text: str, context: Optional[str] = None) -> Dict[str, Any]:
    """Runs the DeepSeek Agno agent to research a topic, grounded in project docs, updates README and SESSION_BRIEF.md."""
    logger.info(f"Running DeepSeek Agno reconnaissance for project '{project_slug}': {task_text[:100]}...")

    existing_docs = load_project_context(project_slug)

    agent = get_scout_agent()
    query_parts = [
        f"ZADANIE ZWIADOWCZE DLA PROJEKTU: #{project_slug}",
        f"TREŚĆ ZADANIA: {task_text}"
    ]

    if context and context.strip():
        query_parts.append(f"KONTEKST ZADANIA / TRANSKRYPCJI:\n{context.strip()}")

    if existing_docs:
        query_parts.append(f"ISTNIEJĄCA WIEDZA O PROJEKCIE (z README.md):\n```markdown\n{existing_docs}\n```")

    query_parts.append(
        "\nProszę o przygotowanie kompletnego raportu zwiadowczego w formacie:\n"
        "## 🎯 Cel & Zakres Zwiadu\n"
        "## 🔍 Zebrane Dane, Wnioski & Linki Źródłowe\n"
        "## ❓ Decyzje do podjęcia podczas sesji roboczej\n"
        "## 💡 Rekomendowany Prompt Inicjalizacyjny dla asystenta kodującego\n"
    )

    full_query = "\n\n".join(query_parts)
    resp = agent.run(full_query)
    report_content = resp.content if hasattr(resp, "content") else str(resp)

    # 1. Save or overwrite SESSION_BRIEF.md in project folder
    proj_dir = PROJECTS_ROOT / project_slug
    proj_dir.mkdir(parents=True, exist_ok=True)
    brief_file = proj_dir / "SESSION_BRIEF.md"

    timestamp_str = datetime.now().strftime("%Y-%m-%d %H:%M")
    full_brief = f"""# 🚀 SESSION BRIEF: #{project_slug}

> **Wygenerowano przez DeepSeek Agno Scout:** {timestamp_str}  
> **Polecenie do uruchomienia sesji:**  
> ```bash
> brain session {project_slug}
> ```

---

{report_content}

---
*Plik wygenerowany autonomicznie przez DeepSeek Agno Worker w systemie Brain GTD.*
"""
    with open(brief_file, "w", encoding="utf-8") as f:
        f.write(full_brief)
    logger.info(f"Updated session brief: {brief_file}")

    # 2. Append reconnaissance summary to project README.md
    readme_file = proj_dir / "README.md"
    readme_entry = f"""
### 🤖 Raport Zwiadowczy DeepSeek Agno ({timestamp_str})
🔗 **Plik briefu sesji:** [`SESSION_BRIEF.md`](SESSION_BRIEF.md)  
💻 **Komenda:** `brain session {project_slug}`

{report_content}

---
"""
    if readme_file.exists():
        with open(readme_file, "a", encoding="utf-8") as f:
            f.write(readme_entry)
    else:
        with open(readme_file, "w", encoding="utf-8") as f:
            f.write(f"# 🚀 Projekt: #{project_slug}\n\n{readme_entry}")

    return {
        "status": "success",
        "project_slug": project_slug,
        "brief_path": str(brief_file),
        "readme_path": str(readme_file),
        "report": report_content
    }
