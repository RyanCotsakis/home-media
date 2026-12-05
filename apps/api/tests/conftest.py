import os
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import pytest


cache_dir = Path(__file__).resolve().parents[1] / ".pytest_cache"
cache_dir.mkdir(exist_ok=True)
test_state = TemporaryDirectory(prefix="home-media-", dir=cache_dir)
os.environ["DATABASE_URL"] = f"sqlite:///{test_state.name}/home_media.db"
os.environ["TELEGRAM_ALLOWED_USER_IDS"] = "101,202"
os.environ["AUTOMATION_WEBHOOK_TOKEN"] = "test-webhook-token"
os.environ["GEMINI_API_KEY"] = ""


def pytest_sessionfinish():
    from app.db import engine

    engine.dispose()
    test_state.cleanup()


@pytest.fixture
def fake_request_automation(monkeypatch):
    from app.services.automation import MediaCandidate

    class FakeAutomation:
        def search_media(self, title, media_type, year=None):
            return [MediaCandidate(f"{media_type}:{title.casefold()}", title, media_type, year)]

        def submit_request(self, *args, **kwargs):
            return f"test-{uuid4()}"

    monkeypatch.setattr("app.routes.get_automation_client", FakeAutomation)
    monkeypatch.setattr("app.services.telegram.get_automation_client", FakeAutomation)
