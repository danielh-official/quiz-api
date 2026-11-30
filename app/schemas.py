from datetime import datetime
from typing import Any, Literal, Self
from zoneinfo import available_timezones

from pydantic import BaseModel, Field, field_validator, model_validator

QuestionType = Literal["single", "select_two", "multiple"]
Confidence = Literal["confident", "educated_guess", "complete_guess"]
SessionMode = Literal["mixed", "new", "due"]

MAX_OPTIONS = 10
# (fewest options, correct count) per question type; None = any number of correct options, at least one
QUESTION_SHAPES: dict[str, tuple[int, int | None]] = {"single": (2, 1), "select_two": (3, 2), "multiple": (2, None)}
QUESTION_TYPE_HELP = (
    f'"single" = 1 correct. "select_two" = 2 correct (3+ options). "multiple" = any number correct, '
    f"choose all that apply. 2-{MAX_OPTIONS} options."
)


class DeckCreate(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    description: str | None = Field(default=None, max_length=5000)
    parent_id: int | None = None
    session_size: int = Field(default=20, ge=1, le=500)
    new_per_day: int = Field(default=20, ge=0, le=1000)


class DeckUpdate(BaseModel):
    """Partial update: only fields present in the payload change. parent_id null = top level."""

    name: str | None = Field(default=None, min_length=1, max_length=255)
    description: str | None = Field(default=None, max_length=5000)
    parent_id: int | None = None
    session_size: int | None = Field(default=None, ge=1, le=500)
    new_per_day: int | None = Field(default=None, ge=0, le=1000)
    archived: bool | None = Field(
        default=None,
        description="Archive or unarchive this deck. Archiving hides it and its subdecks from normal view.",
    )


class OptionIn(BaseModel):
    id: str | None = Field(default=None, description="Existing option id to keep (updates only). Omit for new options.")
    text: str = Field(min_length=1, max_length=1000)
    correct: bool = False
    explanation: str | None = Field(default=None, max_length=2000, description="Why this option is right or wrong.")


class QuestionIn(BaseModel):
    type: QuestionType = Field(description=QUESTION_TYPE_HELP)
    stem: str = Field(min_length=1, max_length=5000, description="The question, Markdown.")
    options: list[OptionIn]
    explanation: str | None = Field(default=None, max_length=5000, description="Overall explanation, Markdown.")

    @model_validator(mode="after")
    def check_shape(self) -> Self:
        fewest, correct_count = QUESTION_SHAPES[self.type]
        if not fewest <= len(self.options) <= MAX_OPTIONS:
            raise ValueError(f"A {self.type} question needs {fewest}-{MAX_OPTIONS} options.")
        correct = sum(o.correct for o in self.options)
        if correct_count is None and not correct:
            raise ValueError(f"A {self.type} question needs at least 1 correct option.")
        if correct_count is not None and correct != correct_count:
            raise ValueError(f"A {self.type} question needs exactly {correct_count} correct option(s).")
        if len({o.text.strip().lower() for o in self.options}) != len(self.options):
            raise ValueError("Option texts must be distinct.")
        return self


class QuestionUpdate(BaseModel):
    """Partial update. options, when given, replace all options (pass back ids to keep them)."""

    type: QuestionType | None = None
    stem: str | None = None
    options: list[OptionIn] | None = None
    explanation: str | None = None
    deck_id: int | None = None
    reset_progress: bool = False


class CardUpdate(BaseModel):
    note: str | None = Field(default=None, max_length=10000, description="Private note; empty string deletes it.")
    suspended: bool | None = None


class SessionCreate(BaseModel):
    size: int | None = Field(default=None, ge=1, le=500)
    mode: SessionMode = Field(
        default="mixed",
        description="mixed: due questions first, then new ones. new: only never-seen questions. due: only reviews.",
    )


class SessionUpdate(BaseModel):
    summary: str = Field(
        max_length=10000,
        description="The whole running summary (replaces the previous one): the user's reasoning, how the session is "
        "going and anything to remember next session. Empty string clears it.",
    )


class AnswerIn(BaseModel):
    question_id: int
    selected: list[str] = Field(min_length=1, max_length=MAX_OPTIONS, description="Option ids the user picked.")
    confidence: Confidence
    pre_answer_note: str | None = Field(
        default=None, max_length=10000, description="The user's thinking before seeing the answer, saved with this attempt."
    )


class SettingsUpdate(BaseModel):
    timezone: str | None = None
    desired_retention: float | None = Field(default=None, ge=0.7, le=0.99)
    session_retention_days: int | None = Field(
        default=None, ge=0, le=3650, description="Delete study sessions older than this many days; 0 keeps them forever."
    )
    review_retention_days: int | None = Field(
        default=None, ge=0, le=3650, description="Delete answer history older than this many days; 0 keeps it forever."
    )

    @field_validator("timezone")
    @classmethod
    def known_timezone(cls, value: str | None) -> str | None:
        if value is not None and value not in available_timezones():
            raise ValueError("Unknown IANA timezone, e.g. America/New_York.")
        return value


def _dedupe_deck_ids(value: list[int] | None) -> list[int] | None:
    if value is None:
        return None
    return sorted(set(value))


class ExamCreate(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    starts_at: datetime | None = None
    deck_ids: list[int] | None = Field(
        default=None,
        description="Omit to add no decks. When set, adds the given decks ([] = none). Do not link both a parent and its child.",
    )

    @field_validator("deck_ids")
    @classmethod
    def deduplicate_deck_ids(cls, value: list[int] | None) -> list[int] | None:
        return _dedupe_deck_ids(value)

    @model_validator(mode="after")
    def deck_ids_must_be_list_when_set(self) -> Self:
        if "deck_ids" in self.model_fields_set and self.deck_ids is None:
            raise ValueError("deck_ids cannot be null; omit the field or pass a list.")
        return self


class ExamUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=255)
    starts_at: datetime | None = None
    completed: bool | None = Field(
        default=None,
        description="True marks the exam done (sets completed_at); false clears completed_at.",
    )
    deck_ids: list[int] | None = Field(
        default=None,
        description="Omit to leave the decks unchanged. When set, replaces the full set ([] clears).",
    )

    @field_validator("deck_ids")
    @classmethod
    def deduplicate_deck_ids(cls, value: list[int] | None) -> list[int] | None:
        return _dedupe_deck_ids(value)

    @model_validator(mode="after")
    def deck_ids_must_be_list_when_set(self) -> Self:
        if "deck_ids" in self.model_fields_set and self.deck_ids is None:
            raise ValueError("deck_ids cannot be null; omit the field or pass a list.")
        return self


SqlDialect = Literal["sqlite", "mysql", "mariadb", "tsql", "postgres"]
SqlColumnType = Literal["integer", "number", "text", "date", "timestamp", "boolean"]
SQL_IDENTIFIER = r"^[A-Za-z_][A-Za-z0-9_]*$"
SLUG = r"^[a-z0-9]+(?:-[a-z0-9]+)*$"


class SqlColumn(BaseModel):
    name: str = Field(max_length=63, pattern=SQL_IDENTIFIER)
    type: SqlColumnType


class SqlTable(BaseModel):
    name: str = Field(max_length=63, pattern=SQL_IDENTIFIER)
    columns: list[SqlColumn] = Field(min_length=1, max_length=20)


class SqlTestCaseIn(BaseModel):
    data: dict[str, list[list[Any]]] = Field(
        description="Rows per table, each row a list of values in column order. Dates as 'YYYY-MM-DD', timestamps as "
        "'YYYY-MM-DD HH:MM:SS'. Tables left out are empty."
    )
    hidden: bool = Field(default=False, description="Hidden cases only run on submit, until a failed submit reveals one.")


class SqlTestCaseUpdate(BaseModel):
    hidden: bool = Field(description="False shows the case on the problem page and runs it with Run tests.")


class SqlTopicCreate(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    slug: str | None = Field(default=None, max_length=80, pattern=SLUG, description="URL name; derived from name if omitted.")
    description: str | None = Field(default=None, max_length=5000)


class SqlProblemCreate(BaseModel):
    title: str = Field(min_length=1, max_length=255)
    slug: str | None = Field(default=None, max_length=80, pattern=SLUG, description="URL name; derived from title if omitted.")
    description: str = Field(min_length=1, max_length=20000, description="Markdown: what the query should return.")
    tables: list[SqlTable] = Field(min_length=1, max_length=10)
    reference_query: str = Field(min_length=1, max_length=20000, description="A correct answer; expected output comes from it.")
    reference_dialect: SqlDialect = "sqlite"
    order_matters: bool = Field(default=False, description="Compare rows in order (the problem asks for a sort).")
    test_cases: list[SqlTestCaseIn] = Field(min_length=1, max_length=20, description="The first visible case is the example.")

    @model_validator(mode="after")
    def unique_table_names(self) -> Self:
        names = [t.name.lower() for t in self.tables]
        if len(set(names)) != len(names):
            raise ValueError("Table names must be distinct.")
        for table in self.tables:
            columns = [c.name.lower() for c in table.columns]
            if len(set(columns)) != len(columns):
                raise ValueError(f"Column names in {table.name} must be distinct.")
        return self


class SqlProblemUpdate(BaseModel):
    """Partial update. Tables can't change: existing test cases are shaped by them."""

    title: str | None = Field(default=None, min_length=1, max_length=255)
    description: str | None = Field(default=None, min_length=1, max_length=20000)
    reference_query: str | None = Field(default=None, min_length=1, max_length=20000)
    reference_dialect: SqlDialect | None = None
    order_matters: bool | None = None


class SqlAttempt(BaseModel):
    query: str = Field(min_length=1, max_length=20000)
    dialect: SqlDialect = "sqlite"
