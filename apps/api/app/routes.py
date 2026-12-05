from fastapi import APIRouter, Depends, Header, HTTPException, status
import re
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.config import settings
from app.db import get_db
from app.models import MediaType
from app.schemas import (
    ConfirmRequestIn,
    ImportedEventIn,
    MediaRequestOut,
    TelegramUpdateIn,
)
from app.services.automation import get_automation_client
from app.services.llm import get_intent_provider
from app.services.requests import RequestError, confirm_request, create_pending_request, mark_downloading, mark_imported

router = APIRouter()


def require_household_user(telegram_user_id: int) -> None:
    if telegram_user_id not in settings.telegram_allowed_user_ids:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Telegram user is not allowed")


def parse_request_text(text: str) -> tuple[MediaType, str, int | None]:
    try:
        intent = get_intent_provider().extract_media_intent(text)
        return intent.media_type, intent.title, intent.year
    except RequestError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def request_out(request, include_token: bool = False) -> MediaRequestOut:
    return MediaRequestOut(
        id=request.id,
        title=request.title,
        year=request.year,
        media_type=request.media_type,
        status=request.status,
        confirmation_token=request.confirmation_token if include_token else None,
    )


@router.get("/")
def root():
    return {"message": "Home Media API is running"}


@router.get("/healthz")
def healthz():
    return {"status": "ok"}


@router.get("/readyz")
def readyz(db: Session = Depends(get_db)):
    try:
        db.scalar(text("SELECT 1"))
    except Exception as exc:
        raise HTTPException(status_code=503, detail="database unavailable") from exc
    return {"status": "ready"}


@router.post("/v1/telegram/updates", response_model=MediaRequestOut)
def receive_telegram_update(update: TelegramUpdateIn, db: Session = Depends(get_db)):
    require_household_user(update.telegram_user_id)
    media_type, title, year = parse_request_text(update.text)
    try:
        request = create_pending_request(
            db,
            get_automation_client(),
            requester_id=update.telegram_user_id,
            chat_id=update.chat_id,
            title=title,
            media_type=media_type,
            year=year,
        )
    except RequestError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return request_out(request, include_token=True)


@router.post("/v1/requests/{request_id}/confirm", response_model=MediaRequestOut)
def confirm_media_request(request_id: str, body: ConfirmRequestIn, db: Session = Depends(get_db)):
    require_household_user(body.telegram_user_id)
    try:
        request = confirm_request(
            db,
            get_automation_client(),
            requester_id=body.telegram_user_id,
            confirmation_token=body.confirmation_token,
            expected_request_id=request_id,
        )
    except RequestError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return request_out(request)


@router.post("/v1/automation/events/imported", response_model=MediaRequestOut)
def imported_event(
    event: ImportedEventIn,
    x_automation_token: str = Header(default=""),
    db: Session = Depends(get_db),
):
    if not secrets_equal(x_automation_token, settings.automation_webhook_token):
        raise HTTPException(status_code=401, detail="Invalid automation token")
    try:
        request = mark_imported(db, automation_id=event.automation_id)
    except RequestError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return request_out(request)


def automation_id_from_arr_event(event: dict) -> str | None:
    """Translate native Radarr/Sonarr webhooks to our stable ID."""
    event_type = str(event.get("eventType", "")).lower()
    if event_type == "test":
        return None
    if event_type not in {"grab", "download"}:
        raise RequestError("Only grab and completed-download events are accepted")
    mappings = (
        ("movie", "movie"),
        ("series", "tv"),
    )
    for object_name, prefix in mappings:
        item = event.get(object_name)
        if isinstance(item, dict) and isinstance(item.get("id"), int):
            return f"{prefix}:{item['id']}"
    raise RequestError("The automation event has no supported media identifier")


def grab_details_from_arr_event(event: dict) -> tuple[str | None, int | None]:
    release = event.get("release") if isinstance(event.get("release"), dict) else {}
    title = str(release.get("releaseTitle") or event.get("releaseTitle") or "")
    quality = release.get("quality") or event.get("quality")
    quality_text = str(quality or "")
    if isinstance(quality, dict):
        nested = quality.get("quality") if isinstance(quality.get("quality"), dict) else quality
        resolution = nested.get("resolution")
        name = nested.get("name")
        quality_text = f"{name or ''} {resolution or ''}{'p' if resolution else ''}"
    match = re.search(r"\b(2160p|1080p|720p|576p|480p)\b", f"{quality_text} {title}", re.I)
    size = release.get("size") or event.get("size")
    resolution = match.group(1).lower() if match else None
    size_bytes = int(size) if type(size) in (int, float) and 0 < size < 2**63 else None
    return resolution, size_bytes


@router.post("/v1/automation/events/arr")
def arr_event(
    event: dict,
    x_automation_token: str = Header(default=""),
    db: Session = Depends(get_db),
):
    """Accept the native JSON body sent by Arr webhook connections."""
    if not secrets_equal(x_automation_token, settings.automation_webhook_token):
        raise HTTPException(status_code=401, detail="Invalid automation token")
    try:
        automation_id = automation_id_from_arr_event(event)
        if automation_id is None:
            return {"status": "ok", "event": "test"}
        try:
            event_type = str(event.get("eventType", "")).lower()
            if event_type == "grab":
                resolution, size_bytes = grab_details_from_arr_event(event)
                request = mark_downloading(
                    db, automation_id=automation_id, resolution=resolution, size_bytes=size_bytes,
                )
            else:
                request = mark_imported(db, automation_id=automation_id)
        except RequestError as exc:
            if str(exc) == "No request is associated with this automation event":
                return {"status": "ignored", "automation_id": automation_id}
            raise
    except RequestError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"status": "ok", "request": request_out(request).model_dump(mode="json")}


def secrets_equal(left: str, right: str) -> bool:
    import hmac

    return hmac.compare_digest(left, right)
