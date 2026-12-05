import io
import wave
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import settings
from app.database import Base
from app.llm import MeetingAnalysisError
from app.models import Meeting, Task, User
from app.routers import meetings as meetings_router
from app.schemas import ExtractionResult


def _wav_bytes() -> bytes:
    output = io.BytesIO()
    with wave.open(output, "wb") as audio_file:
        audio_file.setnchannels(1)
        audio_file.setsampwidth(2)
        audio_file.setframerate(16000)
        audio_file.writeframes(b"\x00\x00" * 16000)
    return output.getvalue()


class TestMeetings:
    """Tests for meeting CRUD operations."""

    def test_create_meeting(
        self, client: TestClient, auth_headers: dict
    ) -> None:
        payload = {"title": "Q3 Planning Sync", "platform": "google_meet"}
        response = client.post("/meetings", json=payload, headers=auth_headers)
        assert response.status_code == 201
        data = response.json()
        assert data["title"] == "Q3 Planning Sync"
        assert data["platform"] == "google_meet"
        assert data["status"] == "ready"
        assert data["task_count"] == 0

    def test_list_meetings(
        self, client: TestClient, auth_headers: dict
    ) -> None:
        client.post(
            "/meetings",
            json={"title": "Meeting A", "platform": "zoom"},
            headers=auth_headers,
        )
        client.post(
            "/meetings",
            json={"title": "Meeting B", "platform": "teams"},
            headers=auth_headers,
        )

        response = client.get("/meetings", headers=auth_headers)
        assert response.status_code == 200
        data = response.json()
        assert len(data) >= 2

    def test_get_meeting_detail(
        self, client: TestClient, auth_headers: dict
    ) -> None:
        create_res = client.post(
            "/meetings",
            json={"title": "Detail Test", "platform": "browser"},
            headers=auth_headers,
        )
        meeting_id = create_res.json()["id"]

        detail_res = client.get(
            f"/meetings/{meeting_id}", headers=auth_headers
        )
        assert detail_res.status_code == 200
        data = detail_res.json()
        assert data["title"] == "Detail Test"
        assert "tasks" in data
        assert data["key_points"] == []
        assert data["decisions"] == []
        assert data["processing_error"] is None

    def test_update_meeting(
        self, client: TestClient, auth_headers: dict
    ) -> None:
        create_res = client.post(
            "/meetings",
            json={"title": "Original Title", "platform": "zoom"},
            headers=auth_headers,
        )
        meeting_id = create_res.json()["id"]

        patch_res = client.patch(
            f"/meetings/{meeting_id}",
            json={"title": "Updated Title"},
            headers=auth_headers,
        )
        assert patch_res.status_code == 200
        assert patch_res.json()["title"] == "Updated Title"

    def test_delete_meeting(
        self, client: TestClient, auth_headers: dict
    ) -> None:
        create_res = client.post(
            "/meetings",
            json={"title": "To Delete", "platform": "zoom"},
            headers=auth_headers,
        )
        meeting_id = create_res.json()["id"]

        del_res = client.delete(
            f"/meetings/{meeting_id}", headers=auth_headers
        )
        assert del_res.status_code == 204

        get_res = client.get(f"/meetings/{meeting_id}", headers=auth_headers)
        assert get_res.status_code == 404

    def test_upload_rejects_non_audio_files(
        self, client: TestClient, auth_headers: dict, monkeypatch, tmp_path
    ) -> None:
        monkeypatch.setattr(settings, "upload_dir", str(tmp_path))
        meeting_id = client.post(
            "/meetings",
            json={"title": "Invalid audio", "platform": "browser"},
            headers=auth_headers,
        ).json()["id"]

        response = client.post(
            f"/meetings/{meeting_id}/upload-audio",
            headers=auth_headers,
            files={"file": ("meeting.webm", b"not audio", "audio/webm")},
        )

        assert response.status_code == 400
        assert not list(tmp_path.iterdir())

    def test_replacing_audio_clears_old_transcript_and_summary(
        self, client: TestClient, auth_headers: dict, monkeypatch, tmp_path
    ) -> None:
        monkeypatch.setattr(settings, "upload_dir", str(tmp_path))
        meeting_id = client.post(
            "/meetings",
            json={"title": "Replace recording", "platform": "browser"},
            headers=auth_headers,
        ).json()["id"]
        first_upload = client.post(
            f"/meetings/{meeting_id}/upload-audio",
            headers=auth_headers,
            files={"file": ("first.wav", _wav_bytes(), "audio/wav")},
        )
        old_audio_path = first_upload.json()["audio_path"]
        client.patch(
            f"/meetings/{meeting_id}",
            json={
                "transcript": "old transcript",
                "summary": "old summary",
                "key_points": ["old point"],
                "decisions": ["old decision"],
            },
            headers=auth_headers,
        )

        replacement = client.post(
            f"/meetings/{meeting_id}/upload-audio",
            headers=auth_headers,
            files={"file": ("replacement.wav", _wav_bytes(), "audio/wav")},
        )

        assert replacement.status_code == 200
        assert replacement.json()["transcript"] is None
        assert replacement.json()["summary"] is None
        assert replacement.json()["key_points"] == []
        assert replacement.json()["decisions"] == []
        assert replacement.json()["status"] == "audio_uploaded"
        assert not Path(old_audio_path).exists()

    def test_upload_rejects_files_over_configured_limit(
        self, client: TestClient, auth_headers: dict, monkeypatch, tmp_path
    ) -> None:
        monkeypatch.setattr(settings, "upload_dir", str(tmp_path))
        monkeypatch.setattr(settings, "max_audio_upload_bytes", 100)
        meeting_id = client.post(
            "/meetings",
            json={"title": "Oversized audio", "platform": "browser"},
            headers=auth_headers,
        ).json()["id"]

        response = client.post(
            f"/meetings/{meeting_id}/upload-audio",
            headers=auth_headers,
            files={"file": ("meeting.wav", _wav_bytes(), "audio/wav")},
        )

        assert response.status_code == 413
        assert not list(tmp_path.iterdir())

    def test_process_endpoint_rejects_duplicate_active_processing(
        self, client: TestClient, auth_headers: dict, monkeypatch, tmp_path
    ) -> None:
        monkeypatch.setattr(settings, "upload_dir", str(tmp_path))
        meeting_id = client.post(
            "/meetings",
            json={"title": "Duplicate process", "platform": "browser"},
            headers=auth_headers,
        ).json()["id"]
        monkeypatch.setattr(meetings_router, "_process_pipeline", lambda **_: None)
        upload_response = client.post(
            f"/meetings/{meeting_id}/upload-audio",
            headers=auth_headers,
            files={"file": ("meeting.wav", _wav_bytes(), "audio/wav")},
        )
        assert upload_response.status_code == 200

        first_response = client.post(
            f"/meetings/{meeting_id}/process", headers=auth_headers
        )
        second_response = client.post(
            f"/meetings/{meeting_id}/process", headers=auth_headers
        )

        assert first_response.status_code == 200
        assert second_response.status_code == 409

        client.patch(
            f"/meetings/{meeting_id}",
            json={"status": "completed"},
            headers=auth_headers,
        )
        completed_response = client.post(
            f"/meetings/{meeting_id}/process", headers=auth_headers
        )
        forced_response = client.post(
            f"/meetings/{meeting_id}/process?force=true", headers=auth_headers
        )

        assert completed_response.json()["status"] == "completed"
        assert forced_response.json()["status"] == "processing"

    def test_pipeline_reuses_saved_transcript_for_extraction_retry(
        self, monkeypatch
    ) -> None:
        engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(bind=engine)
        test_session = sessionmaker(bind=engine)
        with test_session() as db:
            user = User(
                email="retry@example.com",
                name="Retry User",
                password_hash="hashed-password",
            )
            db.add(user)
            db.flush()
            meeting = Meeting(
                created_by=user.id,
                title="Retry extraction",
                platform="browser",
                audio_path="already-uploaded.wav",
                transcript="[00:01] Existing transcript",
                status="failed",
            )
            db.add(meeting)
            db.commit()
            meeting_id = meeting.id
            db.add(
                Task(
                    meeting_id=meeting_id,
                    description="Follow up with the team",
                    evidence_quote="I will follow up with the team by Friday.",
                    status="confirmed",
                )
            )
            db.commit()

        monkeypatch.setattr("app.database.SessionLocal", test_session)
        monkeypatch.setattr(
            meetings_router,
            "transcribe_audio",
            lambda *_args, **_kwargs: pytest.fail(
                "saved transcript should be reused"
            ),
        )
        monkeypatch.setattr(
            meetings_router,
            "extract_tasks",
            lambda transcript: ExtractionResult(
                summary="Recovered summary",
                key_points=["Budget review"],
                decisions=["Keep the current project scope"],
                tasks=[
                    {
                        "description": "Follow up with the team",
                        "evidence_quote": "I will follow up with the team by Friday.",
                        "deadline_suggestion": "by Friday",
                    },
                    {
                        "description": "Send the final notes",
                        "evidence_quote": "I will send the final notes by Monday.",
                        "deadline_suggestion": "by Monday",
                    },
                ],
            ),
        )

        try:
            meetings_router._process_pipeline(meeting_id)
            with test_session() as db:
                meeting = db.get(Meeting, meeting_id)
                assert meeting.status == "completed"
                assert meeting.transcript == "[00:01] Existing transcript"
                assert meeting.summary == "Recovered summary"
                assert meeting.key_points == ["Budget review"]
                assert meeting.decisions == ["Keep the current project scope"]
                tasks = db.query(Task).filter(Task.meeting_id == meeting_id).all()
                assert len(tasks) == 2
                assert sum(task.status == "confirmed" for task in tasks) == 1
                extracted = next(task for task in tasks if task.status == "extracted")
                assert extracted.deadline_suggestion == "by Monday"
        finally:
            engine.dispose()

    def test_pipeline_persists_transcript_and_analysis_results(
        self, monkeypatch
    ) -> None:
        engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(bind=engine)
        test_session = sessionmaker(bind=engine)
        with test_session() as db:
            user = User(
                email="pipeline@example.com",
                name="Pipeline User",
                password_hash="hashed-password",
            )
            db.add(user)
            db.flush()
            meeting = Meeting(
                created_by=user.id,
                title="Pipeline integration",
                platform="browser",
                audio_path="meeting.wav",
                status="audio_uploaded",
            )
            db.add(meeting)
            db.commit()
            meeting_id = meeting.id

        transcript = "[00:05] I will send the release notes by Friday."
        monkeypatch.setattr("app.database.SessionLocal", test_session)
        monkeypatch.setattr(
            meetings_router,
            "transcribe_audio",
            lambda *_args, **_kwargs: {
                "text": transcript,
                "segments": [
                    {"start": 5.0, "end": 7.0, "text": "I will send the release notes by Friday."}
                ],
            },
        )

        def fake_extract(saved_transcript):
            assert saved_transcript == transcript
            return ExtractionResult(
                summary="Release notes were assigned.",
                key_points=["The release notes are due Friday."],
                decisions=["The team agreed to publish release notes."],
                tasks=[
                    {
                        "description": "Send the release notes",
                        "assigner": None,
                        "assignee": None,
                        "evidence_quote": "I will send the release notes by Friday.",
                        "evidence_timestamp": "00:05",
                        "deadline_suggestion": "by Friday",
                        "confidence": 0.9,
                    }
                ],
            )

        monkeypatch.setattr(meetings_router, "extract_tasks", fake_extract)

        try:
            meetings_router._process_pipeline(meeting_id)
            with test_session() as db:
                meeting = db.get(Meeting, meeting_id)
                task = db.query(Task).filter(Task.meeting_id == meeting_id).one()
                assert meeting.status == "completed"
                assert meeting.transcript == transcript
                assert meeting.summary == "Release notes were assigned."
                assert meeting.key_points == ["The release notes are due Friday."]
                assert meeting.decisions == [
                    "The team agreed to publish release notes."
                ]
                assert task.assignee_name is None
                assert task.deadline_suggestion == "by Friday"
                assert task.evidence_timestamp == "00:05"
        finally:
            engine.dispose()

    def test_analysis_failure_keeps_transcript_and_user_facing_error(
        self, monkeypatch
    ) -> None:
        engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(bind=engine)
        test_session = sessionmaker(bind=engine)
        with test_session() as db:
            user = User(
                email="failure@example.com",
                name="Failure User",
                password_hash="hashed-password",
            )
            db.add(user)
            db.flush()
            meeting = Meeting(
                created_by=user.id,
                title="Analysis outage",
                platform="browser",
                audio_path="meeting.wav",
                transcript="[00:01] Existing transcript",
                status="failed",
            )
            db.add(meeting)
            db.commit()
            meeting_id = meeting.id

        monkeypatch.setattr("app.database.SessionLocal", test_session)
        monkeypatch.setattr(
            meetings_router,
            "transcribe_audio",
            lambda *_args, **_kwargs: pytest.fail(
                "saved transcript should be reused after analysis failure"
            ),
        )

        def fail_analysis(_transcript):
            raise MeetingAnalysisError(
                "Ollama is not reachable; transcript is saved for retry."
            )

        monkeypatch.setattr(
            meetings_router,
            "extract_tasks",
            fail_analysis,
        )

        try:
            meetings_router._process_pipeline(meeting_id)
            with test_session() as db:
                meeting = db.get(Meeting, meeting_id)
                assert meeting.status == "failed"
                assert meeting.transcript == "[00:01] Existing transcript"
                assert "Ollama is not reachable" in meeting.processing_error
        finally:
            engine.dispose()
