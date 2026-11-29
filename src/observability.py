"""Raportowanie błędów (Bugsink, protokół Sentry) — jedno miejsce decyzji.

Zasada: **brak `SENTRY_DSN` = zero ruchu sieciowego**. Instalacja klienta, który nie
ma własnego konta, działa dokładnie tak jak przedtem; nikt nie wysyła nic „przy okazji”.

Prywatność: silnik GTD przetwarza notatki głosowe i telemetrię, więc nie wysyłamy ani
danych osobowych (`send_default_pii=False`), ani ciał żądań (`max_request_body_size="never"`).
Zostaje wyjątek, stacktrace i tagi usługi — tyle wystarcza do diagnozy.
"""

import logging
import os

logger = logging.getLogger("gtd-observability")


def init_error_reporting(service: str = "gtd-engine") -> bool:
    """Uruchamia SDK Sentry, jeśli DSN jest ustawiony. Zwraca True, gdy raportowanie działa."""
    dsn = os.getenv("SENTRY_DSN", "").strip()
    if not dsn:
        logger.info("SENTRY_DSN nie ustawiony — raportowanie błędów wyłączone.")
        return False

    import sentry_sdk

    try:
        traces_sample_rate = float(os.getenv("SENTRY_TRACES_SAMPLE_RATE", "0") or 0)
    except ValueError:
        logger.warning("SENTRY_TRACES_SAMPLE_RATE nie jest liczbą — ustawiam 0.")
        traces_sample_rate = 0.0

    sentry_sdk.init(
        dsn=dsn,
        environment=os.getenv("SENTRY_ENVIRONMENT", "production"),
        release=os.getenv("SENTRY_RELEASE") or None,
        traces_sample_rate=traces_sample_rate,
        send_default_pii=False,
        max_request_body_size="never",
    )
    sentry_sdk.set_tag("service", service)
    logger.info(f"Raportowanie błędów aktywne (Bugsink), usługa: {service}.")
    return True
