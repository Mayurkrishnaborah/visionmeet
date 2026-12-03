from sqlalchemy import create_engine, inspect, text

from app.database import apply_additive_schema_migrations


def test_additive_migration_adds_analysis_fields_to_existing_tables() -> None:
    engine = create_engine("sqlite://")
    try:
        with engine.begin() as connection:
            connection.execute(text("CREATE TABLE meetings (id INTEGER PRIMARY KEY)"))
            connection.execute(text("CREATE TABLE tasks (id INTEGER PRIMARY KEY)"))

        apply_additive_schema_migrations(engine)

        inspector = inspect(engine)
        meeting_columns = {column["name"] for column in inspector.get_columns("meetings")}
        task_columns = {column["name"] for column in inspector.get_columns("tasks")}
        assert {"key_points", "decisions", "processing_error"} <= meeting_columns
        assert "deadline_suggestion" in task_columns
        apply_additive_schema_migrations(engine)
    finally:
        engine.dispose()
