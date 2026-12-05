from app.db import SessionLocal, engine
from app.models import Base, MediaRequest, MediaType, RequestStatus
from app.services.read_tools import request_status


def test_request_status_is_owner_scoped_and_title_filtered() -> None:
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    with SessionLocal() as db:
        db.add_all([
            MediaRequest(
                requester_telegram_id=42,
                chat_id=9,
                media_id="tvdb:1",
                media_type=MediaType.TV,
                title="Band of Brothers",
                status=RequestStatus.SUBMITTED,
                confirmation_token="a" * 24,
                automation_id="tv:3",
            ),
            MediaRequest(
                requester_telegram_id=99,
                chat_id=10,
                media_id="tmdb:2",
                media_type=MediaType.MOVIE,
                title="Arrival",
                status=RequestStatus.NOTIFIED,
                confirmation_token="b" * 24,
                automation_id="movie:2",
            ),
        ])
        db.commit()
        result = request_status(db, requester_id=42, query="brothers")

    assert len(result.data) == 1
    assert result.data[0]["title"] == "Band of Brothers"
    assert result.data[0]["stage"] == "submitted"
    assert result.data[0]["submitted_to"] == "sonarr"
