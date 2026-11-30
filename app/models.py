from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from app.schemas import QuestionType


class Base(DeclarativeBase):
    type_annotation_map = {datetime: DateTime(timezone=True), int: BigInteger, str: Text}


def fk(target: str, ondelete: str = "CASCADE") -> ForeignKey:
    return ForeignKey(target, ondelete=ondelete)


class User(Base):
    __tablename__ = "users"
    __table_args__ = (
        UniqueConstraint("provider", "subject"),
        CheckConstraint("desired_retention BETWEEN 0.7 AND 0.99", name="desired_retention_range"),
        CheckConstraint("session_retention_days BETWEEN 0 AND 3650", name="session_retention_days_range"),
        CheckConstraint("review_retention_days BETWEEN 0 AND 3650", name="review_retention_days_range"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    provider: Mapped[str] = mapped_column(String(32))
    subject: Mapped[str] = mapped_column(String(255))
    login: Mapped[str] = mapped_column(String(255))
    name: Mapped[str | None]
    email: Mapped[str | None]
    timezone: Mapped[str] = mapped_column(String(64), server_default="UTC")
    desired_retention: Mapped[float] = mapped_column(Float, server_default="0.9")
    # Delete study sessions / reviews older than this many days; 0 keeps them forever.
    session_retention_days: Mapped[int] = mapped_column(SmallInteger, server_default="0")
    review_retention_days: Mapped[int] = mapped_column(SmallInteger, server_default="0")
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class Deck(Base):
    __tablename__ = "decks"
    __table_args__ = (
        CheckConstraint("session_size BETWEEN 1 AND 500", name="session_size_range"),
        CheckConstraint("new_per_day BETWEEN 0 AND 1000", name="new_per_day_range"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(fk("users.id"), index=True)
    parent_id: Mapped[int | None] = mapped_column(fk("decks.id"), index=True)
    name: Mapped[str] = mapped_column(String(255))
    description: Mapped[str | None]
    session_size: Mapped[int] = mapped_column(SmallInteger, server_default="20")
    new_per_day: Mapped[int] = mapped_column(SmallInteger, server_default="20")
    archived_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())

    # Default lazy load: joined would pull exam links on every deck fetch (study/list hot path).
    deck_exams: Mapped[list["DeckExam"]] = relationship("DeckExam", back_populates="deck", cascade="all, delete-orphan")


class Question(Base):
    __tablename__ = "questions"
    __table_args__ = (CheckConstraint("type IN ('single', 'select_two', 'multiple')", name="question_type"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    deck_id: Mapped[int] = mapped_column(fk("decks.id"), index=True)
    type: Mapped[QuestionType] = mapped_column(String(16))
    stem: Mapped[str]
    # [{id, text, correct, explanation?}] — option ids are stable across edits.
    options: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    explanation: Mapped[str | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())


class Card(Base):
    """One user's spaced-repetition state for one question. Created lazily."""

    __tablename__ = "cards"
    __table_args__ = (UniqueConstraint("user_id", "question_id"), Index("ix_cards_user_due", "user_id", "due_at"))

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(fk("users.id"))
    question_id: Mapped[int] = mapped_column(fk("questions.id"), index=True)
    stability: Mapped[float | None] = mapped_column(Float)
    difficulty: Mapped[float | None] = mapped_column(Float)
    due_at: Mapped[datetime | None]
    last_reviewed_at: Mapped[datetime | None]
    reps: Mapped[int] = mapped_column(Integer, server_default="0")
    lapses: Mapped[int] = mapped_column(Integer, server_default="0")
    suspended_at: Mapped[datetime | None]
    note: Mapped[str | None]


class StudySession(Base):
    __tablename__ = "study_sessions"

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(fk("users.id"), index=True)
    deck_id: Mapped[int] = mapped_column(fk("decks.id"))
    size: Mapped[int] = mapped_column(SmallInteger)
    mode: Mapped[str] = mapped_column(server_default="mixed")  # mixed | new | due: what next-question may serve
    answered: Mapped[int] = mapped_column(SmallInteger, server_default="0")
    summary: Mapped[str | None]  # running notes the AI rewrites after every answer, for the next session
    finished_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class Review(Base):
    """Append-only answer log (kept so an FSRS optimizer can be fitted later)."""

    __tablename__ = "reviews"
    __table_args__ = (Index("ix_reviews_user_reviewed", "user_id", "reviewed_at"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(fk("users.id"))
    question_id: Mapped[int] = mapped_column(fk("questions.id"), index=True)
    study_session_id: Mapped[int | None] = mapped_column(fk("study_sessions.id", "SET NULL"), index=True)
    selected: Mapped[list[str]] = mapped_column(JSONB)
    correct: Mapped[bool]
    confidence: Mapped[str] = mapped_column(String(16))
    rating: Mapped[int] = mapped_column(SmallInteger)
    pre_answer_note: Mapped[str | None]  # what the user wrote before seeing the answer, kept with this attempt
    was_new: Mapped[bool]
    reviewed_at: Mapped[datetime]


class Exam(Base):
    __tablename__ = "exams"
    __table_args__ = (Index("idx_exams_user_id", "user_id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(fk("users.id"))
    name: Mapped[str] = mapped_column(String(255))
    starts_at: Mapped[datetime | None]
    completed_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())

    deck_exams: Mapped[list["DeckExam"]] = relationship(
        "DeckExam", back_populates="exam", cascade="all, delete-orphan", lazy="selectin"
    )


class DeckExam(Base):
    __tablename__ = "deck_exams"

    exam_id: Mapped[int] = mapped_column(fk("exams.id"), primary_key=True)
    deck_id: Mapped[int] = mapped_column(fk("decks.id"), primary_key=True)

    exam: Mapped["Exam"] = relationship("Exam", back_populates="deck_exams")
    deck: Mapped["Deck"] = relationship("Deck", back_populates="deck_exams", lazy="joined")


class SqlTopic(Base):
    """A flat group of SQL practice problems (no nesting, unlike decks)."""

    __tablename__ = "sql_topics"
    __table_args__ = (UniqueConstraint("user_id", "slug"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(fk("users.id"), index=True)
    slug: Mapped[str] = mapped_column(String(80))
    name: Mapped[str] = mapped_column(String(255))
    description: Mapped[str | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class SqlProblem(Base):
    __tablename__ = "sql_problems"
    __table_args__ = (UniqueConstraint("topic_id", "slug"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    topic_id: Mapped[int] = mapped_column(fk("sql_topics.id"), index=True)
    slug: Mapped[str] = mapped_column(String(80))
    title: Mapped[str] = mapped_column(String(255))
    description: Mapped[str]  # Markdown: what the query should return
    # [{name, columns: [{name, type}]}]; types are engine-neutral (schemas.SqlColumnType).
    tables: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    reference_query: Mapped[str]
    reference_dialect: Mapped[str] = mapped_column(String(16), server_default="sqlite")
    order_matters: Mapped[bool] = mapped_column(server_default="false")
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())


class SqlTestCase(Base):
    __tablename__ = "sql_test_cases"

    id: Mapped[int] = mapped_column(primary_key=True)
    problem_id: Mapped[int] = mapped_column(fk("sql_problems.id"), index=True)
    data: Mapped[dict[str, list[list[Any]]]] = mapped_column(JSONB)  # {table: [row, ...]}, rows in column order
    hidden: Mapped[bool] = mapped_column(server_default="false")  # only run on submit, until a failure reveals it
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class SqlSubmission(Base):
    __tablename__ = "sql_submissions"
    __table_args__ = (Index("ix_sql_submissions_problem_created", "problem_id", "created_at"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    problem_id: Mapped[int] = mapped_column(fk("sql_problems.id"))
    dialect: Mapped[str] = mapped_column(String(16))
    query: Mapped[str]
    passed: Mapped[int] = mapped_column(Integer)
    total: Mapped[int] = mapped_column(Integer)
    results: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)  # per test case: id, passed, error, rows (truncated)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
