import os
import sys
from zoneinfo import ZoneInfo
from pathlib import Path
from dotenv import load_dotenv
from pydantic import BaseModel, Field, ValidationError

# Load root .env if present
root_env = Path(__file__).resolve().parent.parent.parent.parent / ".env"
if root_env.exists():
    load_dotenv(root_env)
else:
    load_dotenv()


class EngineConfig(BaseModel):
    """Strict schema validation for Brain GTD Engine configuration.
    Fails loudly on startup if any required environment variable is missing or malformed.
    """
    DATABASE_URL: str = Field(..., min_length=10, description="PostgreSQL database URL (brain_knowledge)")
    DEEPSEEK_API_KEY: str = Field(..., min_length=10, description="DeepSeek API Key for AI synthesis and routing")
    # Optional: an installation without ClickUp runs with the integration off (every
    # ClickUp call is guarded by `if not CLICKUP_API_TOKEN`), see apps/docs/sites.md.
    CLICKUP_API_TOKEN: str = Field("", description="ClickUp personal API token (empty = integration off)")
    CLICKHOUSE_URL: str = Field("http://events:8123", description="ClickHouse HTTP endpoint")
    CLICKHOUSE_USER: str = Field("brain_apps", description="ClickHouse user")
    CLICKHOUSE_PASSWORD: str = Field("", description="ClickHouse password")
    CLICKHOUSE_DB: str = Field("brain_events", description="ClickHouse database")
    GROQ_API_KEY: str = Field("", description="Optional Groq API key for L1 fast inference")
    # Workspace jest per instalacja (klient ma własny) — nie ma bezpiecznej wartości
    # domyślnej, więc pusty = integracja ClickUp wyłączona, zamiast strzelać w cudzy team.
    CLICKUP_WORKSPACE_ID: str = Field("", description="ClickUp Workspace ID (per installation)")
    # Konto, na które trafiają zadania. Puste = bez przypisania (poprawnie dla
    # każdej instalacji, która nie chce przypisywać do konkretnej osoby).
    # Wcześniej ID właściciela było zaszyte w kodzie i każdy klient
    # przypisywałby swoje zadania do niego.
    CLICKUP_ASSIGNEE_ID: str = Field("", description="ClickUp user ID dla assignees (puste = bez przypisania)")
    # Personalizacja (imię, stacje, kolory) NIE jest tutaj: mieszka w profilu
    # instalacji (src/profile.py + GTD_PROFILE_FILE). Env to sekrety i ścieżki.
    PORT: int = Field(8777, description="GTD Engine HTTP server port")
    BRAIN_TZ: str = Field("Europe/Warsaw", description="Brain timezone")
    BRAIN_API_TOKEN: str = Field("", description="Token for internal ingest API")
    MAPS_API_KEY: str = Field("", description="Optional Google Maps API key")
    TAVILY_API_KEY: str = Field("", description="Optional Tavily API Key for autonomous web reconnaissance")
    ENABLE_SCOUT_WORKER: bool = Field(True, description="Enable background Agno scout worker loop")
    SCOUT_POLL_INTERVAL: int = Field(30, description="Polling interval in seconds for ClickUp tasks")

    class Config:
        extra = "ignore"


def load_and_validate_config() -> EngineConfig:
    is_testing = "pytest" in sys.modules or os.getenv("TESTING", "").lower() in ("1", "true")
    raw_env = {
        "DATABASE_URL": os.getenv("DATABASE_URL", "postgresql://test:test@localhost:5432/test" if is_testing else ""),
        "DEEPSEEK_API_KEY": os.getenv("DEEPSEEK_API_KEY", "sk-test-test-test" if is_testing else ""),
        "CLICKUP_API_TOKEN": os.getenv("CLICKUP_API_TOKEN", "pk_test_test_test" if is_testing else ""),
        "CLICKHOUSE_URL": os.getenv("CLICKHOUSE_URL", "http://events:8123"),
        "CLICKHOUSE_USER": os.getenv("CLICKHOUSE_USER", "brain_apps"),
        "CLICKHOUSE_PASSWORD": os.getenv("CLICKHOUSE_PASSWORD", ""),
        "CLICKHOUSE_DB": os.getenv("CLICKHOUSE_DB", "brain_events"),
        "GROQ_API_KEY": os.getenv("GROQ_API_KEY", ""),
        "CLICKUP_WORKSPACE_ID": os.getenv("CLICKUP_WORKSPACE_ID", ""),
        "CLICKUP_ASSIGNEE_ID": os.getenv("CLICKUP_ASSIGNEE_ID", "").strip(),
        "PORT": int(os.getenv("GTD_ENGINE_PORT", os.getenv("PORT", "8777"))),
        "BRAIN_TZ": os.getenv("BRAIN_TZ", "Europe/Warsaw"),
        "BRAIN_API_TOKEN": os.getenv("BRAIN_API_TOKEN", ""),
        "MAPS_API_KEY": os.getenv("MAPS_API_KEY", ""),
        "TAVILY_API_KEY": os.getenv("TAVILY_API_KEY", ""),
        "ENABLE_SCOUT_WORKER": os.getenv("ENABLE_SCOUT_WORKER", "true").lower() in ("true", "1", "yes"),
        "SCOUT_POLL_INTERVAL": int(os.getenv("SCOUT_POLL_INTERVAL", "30")),
    }

    try:
        return EngineConfig(**raw_env)
    except ValidationError as err:
        missing = [f"- {e['loc'][0]}: {e['msg']}" for e in err.errors()]
        msg = (
            "\n💥 [CRITICAL CONFIG ERROR] GTD Engine failed strict environment validation:\n"
            + "\n".join(missing)
            + "\nUstaw wymagane klucze w /etc/brain/secrets lub .env i zrestartuj serwis.\n"
        )
        sys.stderr.write(msg)
        raise RuntimeError(msg) from err


CONFIG = load_and_validate_config()

GROQ_API_KEY = CONFIG.GROQ_API_KEY
DEEPSEEK_API_KEY = CONFIG.DEEPSEEK_API_KEY
CLICKUP_API_TOKEN = CONFIG.CLICKUP_API_TOKEN
CLICKUP_WORKSPACE_ID = CONFIG.CLICKUP_WORKSPACE_ID
CLICKUP_ASSIGNEE_ID = CONFIG.CLICKUP_ASSIGNEE_ID

# Strefa instalacji w jednym miejscu. Wcześniej `BRAIN_TZ` było w konfiguracji
# i w provisioningu, ale kod miał zaszytą Warszawę — czyli zmienna nic nie robiła,
# a klient w innym TZ dostawał przesunięte terminy i złe granice dnia.
TZ_NAME = CONFIG.BRAIN_TZ
TZ = ZoneInfo(TZ_NAME)
DATABASE_URL = CONFIG.DATABASE_URL
CLICKHOUSE_URL = CONFIG.CLICKHOUSE_URL
PORT = CONFIG.PORT
TAVILY_API_KEY = CONFIG.TAVILY_API_KEY
ENABLE_SCOUT_WORKER = CONFIG.ENABLE_SCOUT_WORKER
SCOUT_POLL_INTERVAL = CONFIG.SCOUT_POLL_INTERVAL

def resolve_doc_root(env_value: str, brain_doc_exists: bool) -> Path:
    """Katalog dokumentacji: env → /brain/doc (kontener) → katalog repo (praca lokalna).

    Wydzielone jako czysta funkcja, żeby test mógł sprawdzić wszystkie trzy
    przypadki bez udawania systemu plików (patrz `tests/test_install_paths.py`).
    """
    if env_value:
        return Path(env_value)
    if brain_doc_exists:
        return Path("/brain/doc")
    return Path(__file__).resolve().parent.parent.parent.parent / "doc"


DOC_ROOT = resolve_doc_root((os.getenv("DOC_ROOT") or "").strip(), Path("/brain/doc").exists())

PROJECTS_ROOT = DOC_ROOT / "projects"

# Mapowanie "skąd wziąć listę ClickUp" mieszka w src/clickup_lists.py:
# plik instalacji (per workspace) + generyczna siatka z obrazu + karty projektów.
# W kodzie nie ma już żadnych ID list ani nazw projektów klientów.
# Ścieżkę pliku czyta bezpośrednio clickup_lists.config_path() (env
# GTD_CLICKUP_LISTS_FILE) — nie duplikujemy jej tutaj jako stałej.
