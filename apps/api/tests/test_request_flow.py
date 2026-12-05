from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.db import SessionLocal, engine
from app.main import app
from app.models import Base, MediaRequest, PendingNotification
from app.routes import automation_id_from_arr_event, grab_details_from_arr_event
from app.services.chat_history import load_history
from app.worker import deliver_pending_notifications


pytestmark = pytest.mark.usefixtures("fake_request_automation")


def reset_database() -> None:
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)


def test_allowlisted_user_can_create_and_confirm_request() -> None:
    reset_database()
    with TestClient(app) as client:
        created = client.post(
            "/v1/telegram/updates",
            json={"telegram_user_id": 101, "chat_id": 555, "text": "/movie Arrival"},
        )
        assert created.status_code == 200
        body = created.json()
        assert body["status"] == "pending_confirmation"
        confirmed = client.post(
            f"/v1/requests/{body['id']}/confirm",
            json={"telegram_user_id": 101, "confirmation_token": body["confirmation_token"]},
        )
    assert confirmed.status_code == 200
    assert confirmed.json()["status"] == "submitted"


def test_non_household_user_is_rejected() -> None:
    reset_database()
    with TestClient(app) as client:
        response = client.post(
            "/v1/telegram/updates",
            json={"telegram_user_id": 999, "chat_id": 555, "text": "/tv Severance"},
        )
    assert response.status_code == 403


def test_duplicate_pending_request_reuses_confirmation() -> None:
    reset_database()
    with TestClient(app) as client:
        first = client.post(
            "/v1/telegram/updates",
            json={"telegram_user_id": 101, "chat_id": 555, "text": "/tv Severance"},
        ).json()
        second = client.post(
            "/v1/telegram/updates",
            json={"telegram_user_id": 101, "chat_id": 555, "text": "/tv Severance"},
        ).json()

    assert second["id"] == first["id"]
    assert second["confirmation_token"] == first["confirmation_token"]


def test_mismatched_request_id_does_not_submit() -> None:
    reset_database()
    with TestClient(app) as client:
        created = client.post(
            "/v1/telegram/updates",
            json={"telegram_user_id": 101, "chat_id": 555, "text": "/movie Arrival"},
        ).json()
        mismatch = client.post(
            "/v1/requests/not-the-request/confirm",
            json={"telegram_user_id": 101, "confirmation_token": created["confirmation_token"]},
        )
        confirmed = client.post(
            f"/v1/requests/{created['id']}/confirm",
            json={"telegram_user_id": 101, "confirmation_token": created["confirmation_token"]},
        )

    assert mismatch.status_code == 409
    assert confirmed.status_code == 200
    assert confirmed.json()["status"] == "submitted"


def test_import_event_is_idempotent_and_delivery_retries(monkeypatch) -> None:
    reset_database()
    with TestClient(app) as client:
        created = client.post(
            "/v1/telegram/updates",
            json={"telegram_user_id": 101, "chat_id": 555, "text": "/movie Arrival"},
        ).json()
        client.post(
            f"/v1/requests/{created['id']}/confirm",
            json={"telegram_user_id": 101, "confirmation_token": created["confirmation_token"]},
        )
        with SessionLocal() as db:
            automation_id = db.get(MediaRequest, created["id"]).automation_id
        headers = {"X-Automation-Token": "test-webhook-token"}
        first = client.post("/v1/automation/events/imported", json={"automation_id": automation_id}, headers=headers)
        second = client.post("/v1/automation/events/imported", json={"automation_id": automation_id}, headers=headers)
    assert first.status_code == 200
    assert second.status_code == 200
    assert second.json()["status"] == "imported"

    # Reconnect to the same file as a restarted worker would.
    engine.dispose()
    monkeypatch.setattr("app.worker.refresh_library", lambda: None)

    class Telegram:
        attempts = 0

        def send_message(self, chat_id, message):
            self.attempts += 1
            assert chat_id == 555
            assert message == "Arrival is ready to watch in Jellyfin."
            if self.attempts == 1:
                raise OSError("connection failed")

    telegram = Telegram()
    deliver_pending_notifications(telegram)
    with SessionLocal() as db:
        notification = db.scalars(select(PendingNotification)).one()
        assert notification.request_id == created["id"]
        assert db.get(MediaRequest, created["id"]).status == "imported"
        assert load_history(db, 555) == []
        notification.available_at = datetime.now(UTC)
        db.commit()

    deliver_pending_notifications(telegram)
    deliver_pending_notifications(telegram)
    assert telegram.attempts == 2
    with SessionLocal() as db:
        assert db.scalars(select(PendingNotification)).all() == []
        assert db.get(MediaRequest, created["id"]).status == "notified"
        assert load_history(db, 555) == [("assistant", "Arrival is ready to watch in Jellyfin.")]


def test_native_arr_download_webhook_marks_tv_request_imported() -> None:
    reset_database()
    with TestClient(app) as client:
        created = client.post(
            "/v1/telegram/updates",
            json={"telegram_user_id": 101, "chat_id": 555, "text": "/tv Severance"},
        ).json()
        client.post(
            f"/v1/requests/{created['id']}/confirm",
            json={"telegram_user_id": 101, "confirmation_token": created["confirmation_token"]},
        )

        with SessionLocal() as db:
            request = db.get(MediaRequest, created["id"])
            request.automation_id = "tv:27"
            db.commit()
        response = client.post(
            "/v1/automation/events/arr",
            json={"eventType": "Download", "series": {"id": 27, "title": "Severance"}},
            headers={"X-Automation-Token": "test-webhook-token"},
        )

    assert response.status_code == 200
    assert response.json()["request"]["status"] == "imported"


def test_native_arr_grab_webhook_marks_request_downloading() -> None:
    reset_database()
    with TestClient(app) as client:
        created = client.post(
            "/v1/telegram/updates",
            json={"telegram_user_id": 101, "chat_id": 555, "text": "/tv Severance"},
        ).json()
        client.post(
            f"/v1/requests/{created['id']}/confirm",
            json={"telegram_user_id": 101, "confirmation_token": created["confirmation_token"]},
        )

        with SessionLocal() as db:
            request = db.get(MediaRequest, created["id"])
            request.automation_id = "tv:27"
            db.commit()
        response = client.post(
            "/v1/automation/events/arr",
            json={"eventType": "Grab", "series": {"id": 27, "title": "Severance"}},
            headers={"X-Automation-Token": "test-webhook-token"},
        )

    assert response.status_code == 200
    assert response.json()["request"]["status"] == "downloading"
    with SessionLocal() as db:
        notification = db.query(PendingNotification).one()
        assert (notification.stage, notification.request_id) == ("downloading", created["id"])


def test_native_arr_test_webhook_is_accepted() -> None:
    reset_database()
    with TestClient(app) as client:
        response = client.post(
            "/v1/automation/events/arr",
            json={"eventType": "Test"},
            headers={"X-Automation-Token": "test-webhook-token"},
        )
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "event": "test"}


def test_untracked_arr_download_webhook_is_ignored() -> None:
    reset_database()
    with TestClient(app) as client:
        response = client.post(
            "/v1/automation/events/arr",
            json={"eventType": "Download", "movie": {"id": 999}},
            headers={"X-Automation-Token": "test-webhook-token"},
        )

    assert response.status_code == 200
    assert response.json() == {"status": "ignored", "automation_id": "movie:999"}


def test_arr_webhook_id_mapping() -> None:
    assert automation_id_from_arr_event({"eventType": "Download", "movie": {"id": 4}}) == "movie:4"
    assert automation_id_from_arr_event({"eventType": "Download", "series": {"id": 5}}) == "tv:5"
    assert automation_id_from_arr_event({"eventType": "Grab", "series": {"id": 5}}) == "tv:5"


def test_arr_grab_details_include_resolution_and_size() -> None:
    assert grab_details_from_arr_event({
        "release": {
            "releaseTitle": "Band.of.Brothers.S01.1080p.BluRay.x265",
            "quality": "Bluray-1080p",
            "size": 12_345_678_901,
        }
    }) == ("1080p", 12_345_678_901)
