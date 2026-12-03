from sqlalchemy import JSON, Text, create_engine, inspect, text
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from app.config import settings

db_url = settings.get_database_url()

connect_args = {}
if db_url.startswith("sqlite"):
    connect_args["check_same_thread"] = False

engine = create_engine(db_url, connect_args=connect_args)

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


class Base(DeclarativeBase):
    """Base class for all ORM models."""

    pass


def apply_additive_schema_migrations(database_engine=engine) -> None:
    """Add nullable analysis columns to databases created by earlier versions."""
    additions = {
        "meetings": {
            "key_points": JSON(),
            "decisions": JSON(),
            "processing_error": Text(),
        },
        "tasks": {"deadline_suggestion": Text()},
    }
    inspector = inspect(database_engine)
    existing_tables = set(inspector.get_table_names())
    preparer = database_engine.dialect.identifier_preparer

    with database_engine.begin() as connection:
        for table_name, columns in additions.items():
            if table_name not in existing_tables:
                continue
            existing_columns = {
                column["name"] for column in inspector.get_columns(table_name)
            }
            quoted_table = preparer.quote(table_name)
            for column_name, column_type in columns.items():
                if column_name in existing_columns:
                    continue
                quoted_column = preparer.quote(column_name)
                compiled_type = column_type.compile(dialect=database_engine.dialect)
                connection.execute(
                    text(
                        f"ALTER TABLE {quoted_table} "
                        f"ADD COLUMN {quoted_column} {compiled_type}"
                    )
                )
