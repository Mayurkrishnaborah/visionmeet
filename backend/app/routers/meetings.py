from typing import List, Optional

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    HTTPException,
    UploadFile,
    status,
)
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.dependencies import get_current_user, get_db
from app.llm import MeetingAnalysisError, extract_tasks
from app.models import Meeting, Task, User
from app.retries import provider_error_status
from app.schemas import (
    MeetingCreate,
    MeetingDetailResponse,
    MeetingResponse,
    MeetingUpdate,
    TaskResponse,
    UserSimple,
)
from app.storage import delete_file_if_exists, save_uploaded_file
from app.transcription import transcribe_audio

router = APIRouter(prefix="/meetings", tags=["meetings"])


def _task_deduplication_key(description: str, evidence_quote: Optional[str]) -> str:
    quote = " ".join((evidence_quote or "").casefold().split())
    task_description = " ".join(description.casefold().split())
    return f"{quote}\x1f{task_description}" if quote else task_description


def _to_meeting_response(meeting: Meeting, db: Session) -> MeetingResponse:
    """Helper to compute task counts for list response."""
    task_count = (
        db.query(func.count(Task.id))
        .filter(Task.meeting_id == meeting.id)
        .scalar()
        or 0
    )
    needs_review_count = (
        db.query(func.count(Task.id))
        .filter(Task.meeting_id == meeting.id, Task.needs_review == True)
        .scalar()
        or 0
    )

    creator_simple = None
    if meeting.creator:
        creator_simple = UserSimple.model_validate(meeting.creator)

    return MeetingResponse(
        id=meeting.id,
        title=meeting.title,
        platform=meeting.platform,
        status=meeting.status,
        meeting_date=meeting.meeting_date,
        created_at=meeting.created_at,
        created_by=meeting.created_by,
        creator=creator_simple,
        audio_path=meeting.audio_path,
        task_count=task_count,
        needs_review_count=needs_review_count,
    )


@router.post(
    "",
    response_model=MeetingResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_meeting(
    payload: MeetingCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> MeetingResponse:
    """Create a new meeting session."""
    meeting = Meeting(
        title=payload.title,
        platform=payload.platform,
        created_by=current_user.id,
        status="ready",
    )
    if payload.meeting_date:
        meeting.meeting_date = payload.meeting_date

    db.add(meeting)
    db.commit()
    db.refresh(meeting)
    return _to_meeting_response(meeting, db)


@router.get("", response_model=List[MeetingResponse])
def list_meetings(
    skip: int = 0,
    limit: int = 50,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> List[MeetingResponse]:
    """List meetings created by or accessible in the workspace."""
    meetings = (
        db.query(Meeting)
        .order_by(Meeting.created_at.desc())
        .offset(skip)
        .limit(limit)
        .all()
    )
    return [_to_meeting_response(m, db) for m in meetings]


@router.get("/{meeting_id}", response_model=MeetingDetailResponse)
def get_meeting(
    meeting_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> Meeting:
    """Get full details of a meeting including transcript and extracted tasks."""
    meeting = db.query(Meeting).filter(Meeting.id == meeting_id).first()
    if not meeting:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Meeting not found",
        )
    return meeting


@router.patch("/{meeting_id}", response_model=MeetingDetailResponse)
def update_meeting(
    meeting_id: int,
    payload: MeetingUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> Meeting:
    """Update meeting metadata."""
    meeting = db.query(Meeting).filter(Meeting.id == meeting_id).first()
    if not meeting:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Meeting not found",
        )

    update_data = payload.model_dump(exclude_unset=True)
    for field, val in update_data.items():
        setattr(meeting, field, val)

    db.commit()
    db.refresh(meeting)
    return meeting


@router.delete("/{meeting_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_meeting(
    meeting_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> None:
    """Delete a meeting and its associated audio file."""
    meeting = db.query(Meeting).filter(Meeting.id == meeting_id).first()
    if not meeting:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Meeting not found",
        )

    if meeting.audio_path:
        delete_file_if_exists(meeting.audio_path)

    db.delete(meeting)
    db.commit()


@router.post("/{meeting_id}/upload-audio", response_model=MeetingDetailResponse)
async def upload_meeting_audio(
    meeting_id: int,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> Meeting:
    """Upload recorded audio for a meeting."""
    meeting = db.query(Meeting).filter(Meeting.id == meeting_id).first()
    if not meeting:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Meeting not found",
        )

    previous_audio_path = meeting.audio_path
    try:
        stored_path = await save_uploaded_file(file, meeting_id=meeting_id)
    except ValueError as exc:
        detail = str(exc)
        error_status = (
            status.HTTP_413_CONTENT_TOO_LARGE
            if "size limit" in detail
            else status.HTTP_400_BAD_REQUEST
        )
        raise HTTPException(status_code=error_status, detail=detail) from exc

    meeting.audio_path = stored_path
    meeting.transcript = None
    meeting.summary = None
    meeting.key_points = None
    meeting.decisions = None
    meeting.processing_error = None
    meeting.status = "audio_uploaded"
    db.query(Task).filter(
        Task.meeting_id == meeting.id,
        Task.status == "extracted",
    ).delete(synchronize_session=False)
    db.commit()
    db.refresh(meeting)
    if previous_audio_path:
        delete_file_if_exists(previous_audio_path)
    return meeting


def _process_pipeline(meeting_id: int) -> None:
    """Background or inline execution of transcription and task extraction."""
    from app.database import SessionLocal
    import logging
    logger = logging.getLogger(__name__)

    db = SessionLocal()
    stage = "transcribing"
    try:
        meeting = db.query(Meeting).filter(Meeting.id == meeting_id).first()
        if not meeting or not meeting.audio_path:
            return

        # Reuse a saved transcript when retrying task extraction after a provider error.
        if not meeting.transcript or not meeting.transcript.strip():
            meeting.status = "transcribing"
            db.commit()

            transcription_result = transcribe_audio(
                meeting.audio_path,
                model_size=None,
            )
            if not transcription_result["text"].strip():
                raise RuntimeError(
                    "Transcription provider returned an empty transcript."
                )
            meeting.transcript = transcription_result["text"]
            db.commit()

        # Step 2: Extract tasks via LLM
        stage = "extracting"
        meeting.status = "extracting"
        db.commit()

        extraction = extract_tasks(meeting.transcript)
        meeting.summary = extraction.summary
        meeting.key_points = extraction.key_points
        meeting.decisions = extraction.decisions

        # Match assigner/assignee names to existing users if possible
        all_users = db.query(User).all()
        name_to_user = {u.name.lower(): u for u in all_users}
        db.query(Task).filter(
            Task.meeting_id == meeting.id,
            Task.status == "extracted",
        ).delete(synchronize_session=False)
        db.flush()
        existing_task_keys = {
            _task_deduplication_key(task.description, task.evidence_quote)
            for task in db.query(Task).filter(Task.meeting_id == meeting.id).all()
        }

        for item in extraction.tasks:
            deduplication_key = _task_deduplication_key(
                item.description, item.evidence_quote
            )
            if deduplication_key in existing_task_keys:
                continue
            existing_task_keys.add(deduplication_key)

            assignee_user = None
            if item.assignee:
                assignee_user = name_to_user.get(item.assignee.lower())

            assigner_user = None
            if item.assigner:
                assigner_user = name_to_user.get(item.assigner.lower())

            needs_review = item.confidence < 0.75

            task = Task(
                meeting_id=meeting.id,
                description=item.description,
                assigner_id=assigner_user.id if assigner_user else None,
                assignee_id=assignee_user.id if assignee_user else None,
                assigner_name=item.assigner,
                assignee_name=item.assignee,
                evidence_quote=item.evidence_quote,
                evidence_timestamp=item.evidence_timestamp,
                deadline_suggestion=item.deadline_suggestion,
                confidence=item.confidence,
                needs_review=needs_review,
                status="extracted",
            )
            db.add(task)

        meeting.status = "completed"
        meeting.processing_error = None
        db.commit()
    except Exception as exc:
        root_cause = exc
        while root_cause.__cause__ is not None:
            root_cause = root_cause.__cause__
        logger.error(
            "Meeting pipeline failed meeting_id=%s stage=%s error=%s cause=%s provider_status=%s",
            meeting_id,
            stage,
            type(exc).__name__,
            type(root_cause).__name__,
            provider_error_status(root_cause),
        )
        db.rollback()
        meeting = db.query(Meeting).filter(Meeting.id == meeting_id).first()
        if meeting:
            meeting.status = "failed"
            if isinstance(exc, MeetingAnalysisError):
                meeting.processing_error = str(exc)
            elif stage == "extracting":
                meeting.processing_error = (
                    "Meeting analysis failed. The saved transcript is available "
                    "for another analysis attempt."
                )
            else:
                meeting.processing_error = (
                    "Audio transcription failed. The uploaded recording is retained "
                    "for another processing attempt."
                )
            db.commit()
    finally:
        db.close()


@router.post("/{meeting_id}/process", response_model=MeetingDetailResponse)
def process_meeting(
    meeting_id: int,
    background_tasks: BackgroundTasks,
    force: bool = False,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> Meeting:
    """Trigger the transcription and task extraction pipeline."""
    meeting = db.query(Meeting).filter(Meeting.id == meeting_id).first()
    if not meeting:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Meeting not found",
        )
    if not meeting.audio_path:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Meeting has no audio uploaded",
        )
    if meeting.status == "completed" and not force:
        return meeting
    if meeting.status in {"processing", "transcribing", "extracting"}:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Meeting processing is already in progress",
        )

    # Run processing pipeline
    meeting.status = "processing"
    meeting.processing_error = None
    db.commit()
    db.refresh(meeting)
    background_tasks.add_task(_process_pipeline, meeting_id=meeting.id)
    return meeting
