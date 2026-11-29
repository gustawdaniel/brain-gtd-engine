# syntax=docker/dockerfile:1
# Etap 1: środowisko Pythona (uv). Wszystkie zależności mają gotowe wheele, więc
# kompilator (build-essential, ~300 MB) nie jest potrzebny ani tu, ani w obrazie.
FROM python:3.12-slim-bookworm AS builder
WORKDIR /app
# Wersja uv przypięta: pływający `:latest` bywał przyczyną obrazów,
# w których `uv sync` instalował tylko część zależności (brak `agno`).
COPY --from=ghcr.io/astral-sh/uv:0.13.1 /uv /bin/
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy
COPY pyproject.toml uv.lock ./
# `uv sync --frozen` bierze wyłącznie to, co jest w uv.lock — dryf wobec
# pyproject.toml kończył się brakiem modułu dopiero w runtime (np. `agno`).
RUN uv lock --check
RUN --mount=type=cache,target=/root/.cache/uv uv sync --frozen --no-dev
# googleapiclient niesie ~100 MB opisów wszystkich API Google; silnik używa tylko Kalendarza.
RUN find /app/.venv -path '*googleapiclient/discovery_cache/documents/*.json' ! -name 'calendar.v3.json' -delete

# Etap 2: obraz uruchomieniowy — Python, venv, kod. `git` zostaje: dziennik liczy commity.
FROM python:3.12-slim-bookworm
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends git && rm -rf /var/lib/apt/lists/*
COPY --from=builder /app/.venv /app/.venv
COPY src/ src/
# Generyczna siatka list ClickUp (bez ID — te są per workspace i żyją w pliku
# instalacji montowanym z dysku instancji, patrz src/clickup_lists.py).
COPY config/ config/
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1 PORT=8777
# Bramka: obraz bez działającej aplikacji nie może opuścić CI (brak modułu
# objawiał się wcześniej dopiero pętlą restartów kontenera u klienta).
RUN python -c "import agno, openai, groq, googleapiclient, tavily, ddgs, psycopg2; from googleapiclient.discovery import build; print('deps ok')"
EXPOSE 8777
CMD ["uvicorn", "src.main:app", "--host", "0.0.0.0", "--port", "8777"]
