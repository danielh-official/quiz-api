"""MCP server: thin tools over the service layer. INSTRUCTIONS is the guide MCP clients read."""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, datetime
from typing import Annotated, Any, cast

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_access_token
from pydantic import Field, ValidationError
from sqlalchemy.orm import Session

from app import auth as auth_module
from app.auth import auth, resolve_user
from app.db import SessionLocal
from app.models import User
from app.schemas import (
    AnswerIn,
    CardUpdate,
    Confidence,
    DeckCreate,
    DeckUpdate,
    ExamCreate,
    ExamUpdate,
    OptionIn,
    QuestionIn,
    QuestionType,
    QuestionUpdate,
    SessionMode,
    SessionUpdate,
    SettingsUpdate,
    SqlAttempt,
    SqlDialect,
    SqlProblemCreate,
    SqlProblemUpdate,
    SqlTestCaseIn,
    SqlTopicCreate,
)
from app.services import Forbidden, Invalid, NotFound, content, exams, sql, stats, study
from app.services.content import ArchiveFilter

INSTRUCTIONS = """\
Quiz API is the user's spaced-repetition quiz app for multiple-choice questions.

- Decks nest; studying, searching and stats on a deck include its subdecks.
- Archive a deck with update-deck(archived=true): it and its subdecks leave normal list/study/search;
  list-decks(archived=true) shows directly archived decks; unarchive with archived=false (children
  archived on their own stay archived). Archived decks are read-only until unarchived (delete still works).
  get-deck defaults to active subdecks and non-suspended questions; archived_children=true lists directly
  archived child decks; suspended=true lists only suspended cards in that deck.
- Questions are "single" (1 correct), "select_two" (2 correct, 3+ options) or "multiple" (any number correct,
  choose all that apply), each with up to 10 options. A "multiple" question has pick null: don't say how many are
  correct. It is right only when exactly the correct set is picked. Text is Markdown.
  Options have stable ids; answers reference option ids.
- Answers carry a confidence: confident, educated_guess or complete_guess. FSRS scheduling:
  correct+confident = Good, correct+educated_guess = Hard, anything else = Again.
  A wrong answer given with confidence is a "misconception".

Studying: start-session, then loop next-question -> show the deck_path joined with " > ", "Question N of M",
the stem as bullets (one sentence each), a blank line, then the options as "A. ...", "B. ..." on separate lines,
wording and order exactly as returned, without hinting -> ask for the pick(s) and confidence -> submit-answer
(pass their reasoning as pre_answer_note when they gave one) -> present the result and explanations
-> update-session with the rewritten running summary (the user's reasoning, your read, anything worth remembering).
start-session takes mode: "mixed" (default: due first, then new), "new" (only unseen questions) or "due" (only reviews).
start-session returns recent summaries: use them. Stop when next-question says the session is finished. On first use, check the user's timezone (update-settings).
list-sessions shows past sessions. update-settings also sets session_retention_days / review_retention_days
(0 = keep forever): older sessions / answers get deleted; card scheduling is unaffected.

Writing questions: search-questions first to avoid duplicates; test understanding, not trivia; plausible
distractors of similar length; an explanation on every option plus an overall explanation.

Exams: named exams with optional starts_at, optional completed_at, and linked decks (a parent includes its
subdecks; do not link both a parent and a child). list-exams (upcoming=true filters incomplete future/undated),
get-exam, create-exam, update-exam (completed=true/false; clear_starts_at clears the time), delete-exam.
For readiness, get-performance with exam_id (uses the exam's decks and starts_at; exam_date still overrides).

SQL practice is separate from decks (no FSRS): flat topics hold problems; the user writes a query, checks it with
run-sql (visible test cases), then submit-sql (all cases, saved). Dialects: sqlite (default), mysql, mariadb, tsql
(SQL Server), postgres. SQLite runs natively; the others are translated to DuckDB, so syntax follows the dialect but
some behavior (integer division, case-insensitive collation) follows DuckDB. A problem is solved per dialect.
Writing problems: create-sql-topic, then create-sql-problem with engine-neutral tables (integer, number, text, date,
timestamp, boolean), a reference_query (expected output comes from it), and test cases as rows per table; the first
visible case is the example, hidden ones only run on submit. Don't show hidden cases or the reference query to the
user while they practice. After a failed submit, get-sql-submission shows the first failing hidden case;
update-sql-test-case(hidden=false) adds it to the user's visible cases.
"""

mcp = FastMCP("Quiz API", instructions=INSTRUCTIONS, auth=auth)

READ = {"readOnlyHint": True}
WRITE = {"readOnlyHint": False, "destructiveHint": False}
IDEMPOTENT = {**WRITE, "idempotentHint": True}


def error_message(exc: ValidationError) -> str:
    return "; ".join(f"{'.'.join(map(str, e['loc'])) or 'input'}: {e['msg']}" for e in exc.errors())


@contextmanager
def caller() -> Iterator[tuple[Session, User]]:
    """DB session + the authenticated user; service errors become tool errors the model can act on."""
    token = get_access_token()
    if token is None and not auth_module.MOCK:
        raise ToolError("Not authenticated.")
    claims = token.claims if token is not None else auth_module.MOCK_CLAIMS
    with SessionLocal() as db:
        try:
            yield db, resolve_user(db, claims)
        except (NotFound, Invalid, Forbidden) as exc:
            raise ToolError(str(exc)) from exc
        except ValidationError as exc:
            raise ToolError(error_message(exc)) from exc


@mcp.tool(name="list-decks", annotations=READ)
def list_decks(
    archived: Annotated[
        bool, Field(description="If true, list directly archived decks only; default is the active tree.")
    ] = False,
) -> dict[str, Any]:
    """List decks as a tree (depth-first) with due/new/total question counts that include subdecks.
    Default: active decks only. archived=true: directly archived decks (to unarchive)."""
    with caller() as (db, user):
        return {"decks": content.list_decks(db, user, archived=archived)}


@mcp.tool(name="get-deck", annotations=READ)
def get_deck(
    deck_id: int,
    page: Annotated[int, Field(ge=1, description="Page of questions, from 1.")] = 1,
    suspended: Annotated[bool, Field(description="If true, list only suspended cards in this deck; default omits them.")] = False,
    archived_children: Annotated[
        bool, Field(description="If true, subdecks are directly archived children only; default omits them.")
    ] = False,
) -> dict[str, Any]:
    """Get a deck with its settings, path, direct subdecks and the questions stored directly in it
    (answers and explanations included), 50 per page. Default hides archived child decks and suspended cards."""
    with caller() as (db, user):
        return content.deck_detail(db, user, deck_id, page, suspended=suspended, archived_children=archived_children)


@mcp.tool(name="search-questions", annotations=READ)
def search_questions(
    query: Annotated[str, Field(min_length=2, max_length=200)],
    deck_id: Annotated[int | None, Field(description="Limit to this deck and its subdecks.")] = None,
    archived: Annotated[
        str,
        Field(description='"active" (default), "archived", or "all" — filter by whether the question\'s deck is archived.'),
    ] = "active",
) -> dict[str, Any]:
    """Case-insensitive substring search over stems, option texts and explanations (max 25 results).
    Use it before creating questions to avoid duplicates."""
    with caller() as (db, user):
        if archived not in ("active", "archived", "all"):
            raise ToolError('archived must be "active", "archived", or "all".')
        return content.search_questions(db, user, query, deck_id, archived=cast(ArchiveFilter, archived))


@mcp.tool(name="get-performance", annotations=READ)
def get_performance(
    deck_id: Annotated[int | None, Field(description="Deck to report on (with subdecks). Omit for all decks.")] = None,
    exam_date: Annotated[date | None, Field(description="Predict readiness for this day instead of now.")] = None,
    exam_id: Annotated[
        int | None,
        Field(description="Scope to this exam's linked decks (with subdecks). Uses starts_at as exam_date if omitted."),
    ] = None,
) -> dict[str, Any]:
    """The user's performance: due/new counts, calibration (accuracy per confidence level), recent misconceptions
    (wrong while confident), most-forgotten questions (leeches), the user's notes and readiness (coverage and
    FSRS-predicted recall, overall and per subdeck). Pass exam_id for an upcoming exam's scope."""
    with caller() as (db, user):
        return stats.performance(db, user, deck_id, exam_date, exam_id)


@mcp.tool(name="create-deck", annotations=WRITE)
def create_deck(
    name: str,
    description: str | None = None,
    parent_id: Annotated[int | None, Field(description="Deck to nest this one under.")] = None,
    session_size: Annotated[int, Field(description="Default questions per session (1-500).")] = 20,
    new_per_day: Annotated[int, Field(description="New questions introduced per day (0-1000).")] = 20,
) -> dict[str, Any]:
    """Create a deck, optionally nested under another deck."""
    with caller() as (db, user):
        data = DeckCreate(
            name=name, description=description, parent_id=parent_id, session_size=session_size, new_per_day=new_per_day
        )
        return {"deck": content.deck_dict(content.create_deck(db, user, data))}


@mcp.tool(name="update-deck", annotations=IDEMPOTENT)
def update_deck(
    deck_id: int,
    name: str | None = None,
    description: str | None = None,
    parent_id: Annotated[int | None, Field(description="New parent deck, or 0 to make it top-level.")] = None,
    session_size: int | None = None,
    new_per_day: int | None = None,
    archived: Annotated[
        bool | None, Field(description="true to archive, false to unarchive. Archived decks are hidden and read-only.")
    ] = None,
) -> dict[str, Any]:
    """Rename, re-describe, move, archive/unarchive or change the study settings of a deck.
    Omitted fields stay unchanged. Other edits on an archived deck require unarchiving first (same call is fine)."""
    with caller() as (db, user):
        given = {"name": name, "description": description, "session_size": session_size, "new_per_day": new_per_day}
        changes: dict[str, Any] = {k: v for k, v in given.items() if v is not None}
        if parent_id is not None:
            changes["parent_id"] = parent_id or None
        if archived is not None:
            changes["archived"] = archived
        return {"deck": content.deck_dict(content.update_deck(db, user, deck_id, DeckUpdate(**changes)))}


@mcp.tool(name="create-questions", annotations=WRITE)
def create_questions(deck_id: int, questions: Annotated[list[QuestionIn], Field(min_length=1, max_length=50)]) -> dict[str, Any]:
    """Add 1-50 questions to a deck. All are validated first; if any is invalid, none are created."""
    with caller() as (db, user):
        return {"questions": [content.describe(q) for q in content.create_questions(db, user, deck_id, questions)]}


@mcp.tool(name="update-question", annotations={"readOnlyHint": False})
def update_question(
    question_id: int,
    type: QuestionType | None = None,
    stem: str | None = None,
    options: Annotated[
        list[OptionIn] | None, Field(description="Replaces all options. Pass back an option's id to keep its identity.")
    ] = None,
    explanation: str | None = None,
    deck_id: Annotated[int | None, Field(description="Move the question to this deck.")] = None,
    reset_progress: Annotated[
        bool, Field(description="Restart review progress on this question. Use only when what it tests or its answer changed.")
    ] = False,
) -> dict[str, Any]:
    """Edit a question or move it to another deck. Omitted fields stay unchanged."""
    with caller() as (db, user):
        given = {"type": type, "stem": stem, "options": options, "explanation": explanation, "deck_id": deck_id}
        data = QuestionUpdate(reset_progress=reset_progress, **{k: v for k, v in given.items() if v is not None})
        return {"question": content.describe(content.update_question(db, user, question_id, data))}


@mcp.tool(name="start-session", annotations=WRITE)
def start_session(
    deck_id: int,
    size: Annotated[int | None, Field(ge=1, le=500, description="Max questions; defaults to the deck's setting.")] = None,
    mode: Annotated[
        SessionMode,
        Field(description="mixed (default): due first, then new. new: only never-seen questions. due: only reviews."),
    ] = "mixed",
) -> dict[str, Any]:
    """Start a study session on a deck (with subdecks): due questions first, then new ones within the daily
    limits. Pass mode "new" to skip reviews and see only unseen questions, or "due" for reviews only.
    Also returns the latest session summaries (any deck): read them before the first question.
    Follow with next-question."""
    with caller() as (db, user):
        return study.start_session(db, user, deck_id, size, mode)


@mcp.tool(name="list-sessions", annotations=READ)
def list_sessions(page: Annotated[int, Field(ge=1)] = 1) -> dict[str, Any]:
    """List the user's study sessions, newest first (25 a page): deck path, mode, answered / size, correct count,
    whether it finished, and its summary. Older ones may be gone if the user set session_retention_days."""
    with caller() as (db, user):
        return study.list_sessions(db, user, page)


@mcp.tool(name="next-question", annotations=WRITE)
def next_question(session_id: int) -> dict[str, Any]:
    """Next question of a session, without its answer, options shuffled. Show them as given, ask for the pick(s)
    and confidence, then call submit-answer with the option ids. Returns a summary when the session is finished."""
    with caller() as (db, user):
        return study.next_question(db, user, session_id)


@mcp.tool(name="submit-answer", annotations=WRITE)
def submit_answer(
    session_id: int,
    question_id: int,
    selected: Annotated[
        list[str], Field(description='Option ids picked: one for "single", two for "select_two", one or more for "multiple".')
    ],
    confidence: Annotated[Confidence, Field(description="How sure the user was before seeing the answer.")],
    pre_answer_note: Annotated[
        str | None, Field(description="The user's reasoning before seeing the answer, saved with this attempt.")
    ] = None,
) -> dict[str, Any]:
    """Grade the user's answer. Returns whether it was right, the full question with correct options and
    explanations, the user's note, their pre-answer note and when the question comes back."""
    with caller() as (db, user):
        answer = AnswerIn(question_id=question_id, selected=selected, confidence=confidence, pre_answer_note=pre_answer_note)
        return study.submit_answer(db, user, session_id, answer)


@mcp.tool(name="update-session", annotations=IDEMPOTENT)
def update_session(
    session_id: int,
    summary: Annotated[
        str,
        Field(
            description="The whole summary so far, replacing the previous one: the user's reasoning, your read of how "
            "the session is going, and anything to remember next session. Empty string clears it."
        ),
    ],
) -> dict[str, Any]:
    """Save the session's running summary. Call after every answer's result, rewriting the whole summary so it
    survives the user leaving mid-session; later sessions get it back from start-session."""
    with caller() as (db, user):
        return study.update_session(db, user, session_id, SessionUpdate(summary=summary))


@mcp.tool(name="update-card", annotations=IDEMPOTENT)
def update_card(
    question_id: int,
    note: Annotated[str | None, Field(description="Replace the user's private note; empty string deletes it.")] = None,
    suspended: Annotated[bool | None, Field(description="Suspend (skip in study) or unsuspend the question.")] = None,
) -> dict[str, Any]:
    """Save the user's private note on a question (typically their reasoning) and/or suspend it."""
    with caller() as (db, user):
        given = {"note": note, "suspended": suspended}
        return content.update_card(db, user, question_id, CardUpdate(**{k: v for k, v in given.items() if v is not None}))


@mcp.tool(name="update-settings", annotations=IDEMPOTENT)
def update_settings(
    timezone: Annotated[str | None, Field(description="IANA timezone, e.g. America/New_York.")] = None,
    desired_retention: Annotated[float | None, Field(description="Target recall probability, 0.70-0.99.")] = None,
    session_retention_days: Annotated[
        int | None, Field(ge=0, le=3650, description="Delete study sessions older than this many days; 0 keeps them.")
    ] = None,
    review_retention_days: Annotated[
        int | None, Field(ge=0, le=3650, description="Delete answer history older than this many days; 0 keeps it.")
    ] = None,
) -> dict[str, Any]:
    """Show the user's settings, or change them. The study day (and daily new-question limits) rolls over at
    4am in this timezone. Retention deletes old sessions / answer history on save and on every session start;
    scheduling is unaffected, but stats and per-question history only cover what is kept.
    Call with no arguments to read the current settings."""
    with caller() as (db, user):
        given = {
            "timezone": timezone,
            "desired_retention": desired_retention,
            "session_retention_days": session_retention_days,
            "review_retention_days": review_retention_days,
        }
        return content.update_settings(db, user, SettingsUpdate(**{k: v for k, v in given.items() if v is not None}))


@mcp.tool(name="list-exams", annotations=READ)
def list_exams(
    upcoming: Annotated[bool, Field(description="If true, only incomplete exams with no start or a future starts_at.")] = False,
) -> dict[str, Any]:
    """List the user's exams (soonest starts_at first; undated last), each with linked decks (id + name)."""
    with caller() as (db, user):
        return {"exams": [exams.exam_dict(e) for e in exams.list_exams(db, user, upcoming=upcoming)]}


@mcp.tool(name="get-exam", annotations=READ)
def get_exam(exam_id: int) -> dict[str, Any]:
    """Get one exam: name, starts_at, completed_at, and linked decks (id + name)."""
    with caller() as (db, user):
        return {"exam": exams.exam_dict(exams.get_exam(db, user, exam_id))}


@mcp.tool(name="create-exam", annotations=WRITE)
def create_exam(
    name: str,
    starts_at: Annotated[datetime | None, Field(description="When the exam begins (timezone-aware datetime).")] = None,
    deck_ids: Annotated[
        list[int] | None,
        Field(description="Decks to link; a parent includes its subdecks. Do not also link a child. Omit or [] for none."),
    ] = None,
) -> dict[str, Any]:
    """Create an exam. Prefer get-performance(exam_id=...) for readiness afterward."""
    with caller() as (db, user):
        data = ExamCreate(name=name, starts_at=starts_at, deck_ids=deck_ids)
        return {"exam": exams.exam_dict(exams.create_exam(db, user, data))}


@mcp.tool(name="update-exam", annotations=IDEMPOTENT)
def update_exam(
    exam_id: int,
    name: str | None = None,
    starts_at: Annotated[datetime | None, Field(description="New start time. Omit to leave unchanged.")] = None,
    clear_starts_at: Annotated[bool, Field(description="If true, clear starts_at.")] = False,
    completed: Annotated[bool | None, Field(description="True marks done; false reopens. Omit to leave unchanged.")] = None,
    deck_ids: Annotated[
        list[int] | None,
        Field(description="Replace linked decks ([] clears). Omit to leave links unchanged."),
    ] = None,
) -> dict[str, Any]:
    """Rename, reschedule, complete, or replace an exam's deck links. Omitted fields stay unchanged."""
    with caller() as (db, user):
        changes: dict[str, Any] = {k: v for k, v in {"name": name, "starts_at": starts_at}.items() if v is not None}
        if clear_starts_at:
            changes["starts_at"] = None
        if completed is not None:
            changes["completed"] = completed
        if deck_ids is not None:
            changes["deck_ids"] = deck_ids
        return {"exam": exams.exam_dict(exams.update_exam(db, user, exam_id, ExamUpdate(**changes)))}


@mcp.tool(name="delete-exam", annotations={"readOnlyHint": False, "destructiveHint": True})
def delete_exam(exam_id: int) -> dict[str, Any]:
    """Hard-delete an exam and its deck links. Does not delete the decks or questions."""
    with caller() as (db, user):
        exams.delete_exam(db, user, exam_id)
        return {"ok": True}


@mcp.tool(name="list-sql-topics", annotations=READ)
def list_sql_topics() -> dict[str, Any]:
    """List SQL practice topics with their problem and solved counts."""
    with caller() as (db, user):
        return {"topics": sql.list_topics(db, user)}


@mcp.tool(name="create-sql-topic", annotations=WRITE)
def create_sql_topic(
    name: str,
    slug: Annotated[str | None, Field(description="URL name (lowercase-with-dashes); derived from name if omitted.")] = None,
    description: str | None = None,
) -> dict[str, Any]:
    """Create a SQL practice topic (e.g. Joins, Window functions). Topics are a flat list."""
    with caller() as (db, user):
        return {
            "topic": sql.topic_dict(sql.create_topic(db, user, SqlTopicCreate(name=name, slug=slug, description=description)))
        }


@mcp.tool(name="get-sql-topic", annotations=READ)
def get_sql_topic(topic: Annotated[str, Field(description="Topic slug.")]) -> dict[str, Any]:
    """A topic and its problems, each with the dialects it has been solved in."""
    with caller() as (db, user):
        return sql.topic_detail(db, user, topic)


@mcp.tool(name="create-sql-problem", annotations=WRITE)
def create_sql_problem(topic: Annotated[str, Field(description="Topic slug.")], problem: SqlProblemCreate) -> dict[str, Any]:
    """Add a SQL problem to a topic. The reference query must run on every test case (in reference_dialect), or
    nothing is created."""
    with caller() as (db, user):
        created = sql.create_problem(db, user, topic, problem)
        return {"problem": sql.problem_detail(db, user, topic, created.slug)}


@mcp.tool(name="get-sql-problem", annotations=READ)
def get_sql_problem(topic: str, problem: Annotated[str, Field(description="Problem slug.")]) -> dict[str, Any]:
    """A problem: description, tables, the example, visible test cases with expected output, the number of hidden
    cases, dialects solved in, and recent submissions."""
    with caller() as (db, user):
        return {"problem": sql.problem_detail(db, user, topic, problem)}


@mcp.tool(name="update-sql-problem", annotations=IDEMPOTENT)
def update_sql_problem(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    topic: str,
    problem: str,
    title: str | None = None,
    description: str | None = None,
    reference_query: str | None = None,
    reference_dialect: SqlDialect | None = None,
    order_matters: bool | None = None,
) -> dict[str, Any]:
    """Edit a problem. Omitted fields stay unchanged; tables can't change (add a new problem instead)."""
    with caller() as (db, user):
        given = {
            "title": title,
            "description": description,
            "reference_query": reference_query,
            "reference_dialect": reference_dialect,
            "order_matters": order_matters,
        }
        sql.update_problem(db, user, topic, problem, SqlProblemUpdate(**{k: v for k, v in given.items() if v is not None}))
        return {"problem": sql.problem_detail(db, user, topic, problem)}


@mcp.tool(name="add-sql-test-case", annotations=WRITE)
def add_sql_test_case(topic: str, problem: str, test_case: SqlTestCaseIn) -> dict[str, Any]:
    """Add a test case (rows per table). The reference query must answer it."""
    with caller() as (db, user):
        case = sql.add_test_case(db, user, topic, problem, test_case)
        return {"test_case": sql.case_view(sql.get_problem(db, user, topic, problem)[1], case)}


@mcp.tool(name="update-sql-test-case", annotations=IDEMPOTENT)
def update_sql_test_case(topic: str, problem: str, case_id: int, hidden: bool) -> dict[str, Any]:
    """Hide or show a test case. hidden=false adds a case a submit failed on to the cases run-sql checks."""
    with caller() as (db, user):
        case = sql.set_test_case_hidden(db, user, topic, problem, case_id, hidden)
        return {"test_case": sql.case_view(sql.get_problem(db, user, topic, problem)[1], case)}


@mcp.tool(name="run-sql", annotations=READ)
def run_sql(topic: str, problem: str, query: str, dialect: SqlDialect = "sqlite") -> dict[str, Any]:
    """Check the user's query against the visible test cases. Nothing is saved."""
    with caller() as (db, user):
        return sql.run_tests(db, user, topic, problem, SqlAttempt(query=query, dialect=dialect))


@mcp.tool(name="submit-sql", annotations=WRITE)
def submit_sql(topic: str, problem: str, query: str, dialect: SqlDialect = "sqlite") -> dict[str, Any]:
    """Run the user's query against every test case, hidden ones included, and save the submission."""
    with caller() as (db, user):
        submission = sql.submit(db, user, topic, problem, SqlAttempt(query=query, dialect=dialect))
        return {"submission": sql.get_submission(db, user, topic, problem, submission.id)}


@mcp.tool(name="get-sql-submission", annotations=READ)
def get_sql_submission(topic: str, problem: str, submission_id: int) -> dict[str, Any]:
    """A saved submission with each case's outcome; the first failing hidden case shows its data."""
    with caller() as (db, user):
        return {"submission": sql.get_submission(db, user, topic, problem, submission_id)}
