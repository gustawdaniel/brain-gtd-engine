# AGENTS.md: brain-gtd-engine

Silnik GTD Brain OS (FastAPI, Python 3.12). Na serwerze działa jako kontener
`gtd-engine` (obraz `ghcr.io/gustawdaniel/brain-gtd-engine`) w instancji `apps`, port 8777.

## Co gdzie jest

| Plik | Odpowiada za |
|---|---|
| `src/main.py` | endpointy API (`/api/v1/...`), start aplikacji |
| `src/router.py` | klasyfikacja notatki: zadanie / projekt / wydarzenie / notatka |
| `src/stt.py` | transkrypcja nagrań |
| `src/clickup.py`, `src/clickup_lists.py` | zadania i rejestr list ClickUp (ID z pliku instalacji) |
| `src/google_calendar.py`, `src/calendar_feed.py` | zapis i odczyt wydarzeń Google Calendar |
| `src/journal.py`, `src/journal_web.py` | dziennik dnia |
| `src/location.py` | telemetria GPS (Traccar, GPSLogger) |
| `src/profile.py` | profil instalacji (imię, stacje, kategorie kalendarza) |
| `src/db.py` | warstwa danych: SQLite lokalnie, Postgres na serwerze (ten sam kontrakt) |
| `src/scout_worker.py`, `src/scout_agent.py` | worker zadań w tle (research, agenci) |
| `config/*.default.json` | neutralne wartości domyślne w obrazie, bez danych właściciela |

Zmienne konfiguracji (pełna lista: `brain-docs/sites.md`): `DATABASE_URL`,
`CLICKUP_API_TOKEN`, `CLICKUP_WORKSPACE_ID`, `GOOGLE_APPLICATION_CREDENTIALS`,
`GOOGLE_CALENDAR_ID`, `BRAIN_TZ`, `GTD_PROFILE_FILE`, `GTD_CLICKUP_LISTS_FILE`.

## Uruchomienie i testy

```bash
uv sync                      # zależności z uv.lock
uv run pytest                # testy (SQLite); Postgres: patrz tests/conftest.py
uvx mypy@2.4.1               # typowanie, ta sama konfiguracja co w CI
uv run uvicorn src.main:app --port 8777 --reload   # lokalnie
```

`tests/test_no_personal_data.py` pilnuje, żeby w kodzie nie było danych właściciela.
Jeśli nie przechodzi, przenieś daną do profilu lub pliku instalacji, zamiast osłabiać test.

Logi na serwerze: `docker logs gtd-engine` w instancji `apps`.

## Zanim cokolwiek zmienisz: diagnoza

Najpierw ustal, czy to błąd w kodzie, czy w konfiguracji instalacji. Większość problemów
to konfiguracja, a tę naprawia się bez PR:

- `brain doctor`: Tailscale, usługi, sekrety (bez wartości), Google Calendar
- `brain status`: czy silnik GTD odpowiada i ma bazę
- `brain secrets status`: które klucze są ustawione
- panel `http://<host>/setup`: stan usług, ClickUp, profil

Instrukcje konfiguracji są w dokumentacji (`../brain-docs`, jeśli używasz
`brain-workspace`): `client-onboarding.md`, `google-calendar.md`, `self-service.md`.
Nie zgaduj ustawień serwera. Jeśli dokumentacja czegoś nie mówi, to też jest błąd
i należy go zgłosić (PR do `brain-docs`).

## Jak wysłać zmianę (Pull Request)

To repozytorium jest **lustrem** monorepo operatora. PR jest przyjmowany do monorepo
(z zachowaniem autorstwa), CI buduje z niego obraz, a serwer właściciela pobiera go
przy aktualizacji. Nie buduj i nie wdrażaj obrazów samodzielnie.

```bash
gh repo fork --remote                  # raz; origin = fork, upstream = oryginał
git fetch upstream && git switch -c <typ>/<krótki-opis> upstream/main
# zmiana + test
git commit -s -m "<typ>(<obszar>): <co i po co>"   # -s = DCO, wymagane
git push -u origin HEAD
gh pr create --repo gustawdaniel/brain-gtd-engine --fill
```

- Jeden PR = jedna sprawa. Typy: `fix`, `feat`, `docs`, `test`, `refactor`.
- W opisie PR: objaw, przyczyna, jak sprawdzone (polecenie i wynik).
- Zmiana zachowania widoczna dla użytkownika = aktualizacja `brain-docs` w osobnym PR.
- Nie edytuj `.release-manifest.json` (generuje go wydanie).
- Szablony instancji i provisioning nie są w tym repo. Potrzebna zmiana w nich =
  issue w `gustawdaniel/brain-workspace` z opisem i propozycją.

## Twarde zasady

- **Zero danych instalacji w kodzie.** Imiona, ID list ClickUp, adresy serwera, tokeny
  i klucze należą do plików instalacji (`~/brain/gtd/*.json` na serwerze) i do
  `brain secrets`. Kod czyta je ze zmiennych środowiskowych lub tych plików.
- **Nigdy nie commituj sekretów** (`.env`, JSON konta serwisowego, tokeny).
- **Bez cichych błędów.** Żadnych pustych `except: pass` i żadnego `return []` udającego
  sukces. Błąd ma być widoczny w logu z kontekstem.
- **Zrobione = sprawdzone.** Testy przechodzą, a zmiana jest sprawdzona na działającej
  instalacji, zanim napiszesz, że działa.
