"""Strażnik: kod silnika nie może zawierać danych właściciela instalacji.

Ten test jest mechanizmem, który zastępuje „pamiętanie o prywatności".
Jeśli ktoś (człowiek albo agent) wpisze do `src/` nazwisko właściciela,
nazwę jego klienta, stację roboczą albo prywatne repozytorium — CI pada
i pokazuje, gdzie dokładnie.

Wyjątki muszą być **uzasadnione i wąskie** (np. nazwa produktu), dlatego
lista `ALLOWED_PATHS` jest pusta: wszystko idzie do profilu instalacji.
"""

from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parent.parent / "src"

# Wzorce prywatnych danych. Każdy trafiony = wyciek do publicznego obrazu.
# Tu są tylko ogólne wzorce autora. Konkretne prywatne nazwy (klienci, projekty,
# stacje) siedzą w `publish/denylist.txt` monorepo — ten plik nie jest
# publikowany, bo sama lista byłaby wyciekiem. W publicznym repozytorium test
# sprawdza więc tylko wzorce ogólne; pełną listę egzekwuje też `publish/gates.sh`.
FORBIDDEN = [
    "Daniel",
    "Gustaw",
    "gustawdaniel",
]


def _private_denylist() -> list[str]:
    env = __import__("os").environ.get("BRAIN_PRIVACY_DENYLIST")
    candidates = [Path(env)] if env else [
        p / "publish" / "denylist.txt" for p in Path(__file__).resolve().parents
    ]
    for c in candidates:
        if c.is_file():
            return [
                line.strip() for line in c.read_text(encoding="utf-8").splitlines()
                if line.strip() and not line.lstrip().startswith("#")
            ]
    return []


FORBIDDEN += _private_denylist()

# Pliki, w których wolno szukać nazw produktów (np. „Antigravity" jako nazwa IDE).
ALLOWED_PATHS: set = set()


def _sources() -> list[Path]:
    return sorted(p for p in SRC.rglob("*.py") if p.is_file())


def test_no_personal_data_in_engine_code():
    hits = []
    for path in _sources():
        rel = path.relative_to(SRC.parent).as_posix()
        if rel in ALLOWED_PATHS:
            continue
        text = path.read_text(encoding="utf-8")
        for needle in FORBIDDEN:
            if needle in text:
                line_no = next(
                    (i for i, line in enumerate(text.splitlines(), 1) if needle in line),
                    0,
                )
                hits.append(f"{rel}:{line_no}: {needle!r}")
    assert not hits, (
        "Dane właściciela instalacji w kodzie silnika. Przenieś je do profilu "
        "(src/profile.py + GTD_PROFILE_FILE) albo do pliku instalacji:\n  " + "\n  ".join(hits)
    )


def test_profile_default_has_no_personal_data():
    """Siatka domyślna z obrazu też musi być neutralna."""
    default = Path(__file__).resolve().parent.parent / "config" / "profile.default.json"
    text = default.read_text(encoding="utf-8")
    for needle in FORBIDDEN:
        assert needle not in text, f"{needle!r} w {default.name}"


def test_templates_do_not_hardcode_owner():
    """Szablony HTML (main.py) potrafią wyciekać nazwy — sprawdzamy osobno."""
    main = (SRC / "main.py").read_text(encoding="utf-8")
    for needle in ("Daniel", "Gustaw"):
        assert needle not in main, f"{needle!r} w src/main.py"


# Numery telefonów (PL, format „600 100 200” / „+48 600100200”). Wcześniej mapa
# telefonów SMS z numerami właściciela siedziała w src/sms.py; teraz jest w
# pliku instalacji (GTD_SMS_DEVICES_FILE), a ten test pilnuje, żeby nie wróciła.
PHONE = __import__("re").compile(r"(?<![\d.])(?:\+48[ -]?)?[5-8]\d{2}[ -]\d{3}[ -]\d{3}(?![\d.])")


def test_no_phone_numbers_in_engine_code():
    hits = []
    for path in _sources():
        for i, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if PHONE.search(line):
                hits.append(f"{path.relative_to(SRC.parent).as_posix()}:{i}: {PHONE.search(line).group(0)!r}")
    assert not hits, "Numery telefonów w kodzie silnika — przenieś je do pliku instalacji:\n  " + "\n  ".join(hits)
