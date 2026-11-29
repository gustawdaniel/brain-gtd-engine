"""An installation without ClickUp (empty token and workspace) must start: the
integration is off, the rest of the engine works (apps/docs/sites.md)."""

from src.config import load_and_validate_config


def test_config_loads_without_clickup(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@db:5432/brain_knowledge")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test-0123456789")  # gitleaks:allow (fikcyjny klucz testowy)
    monkeypatch.setenv("CLICKUP_API_TOKEN", "")
    monkeypatch.setenv("CLICKUP_WORKSPACE_ID", "")
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("TESTING", raising=False)

    cfg = load_and_validate_config()

    assert cfg.CLICKUP_API_TOKEN == ""
    assert cfg.CLICKUP_WORKSPACE_ID == ""
