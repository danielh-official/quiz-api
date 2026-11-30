from datetime import UTC, datetime, timedelta

import pytest
from conftest import answer, make_deck, make_questions

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Card, Deck, Question, Review, StudySession, User
from app.schemas import AnswerIn, CardUpdate, OptionIn, QuestionIn, QuestionUpdate, SessionUpdate, SettingsUpdate
from app.services import Invalid, NotFound, content, study


def start(db: Session, user: User, deck: Deck, size: int | None = None) -> int:
    return int(study.start_session(db, user, deck.id, size)["session_id"])


def test_rating_from_confidence() -> None:
    assert study.rating_for(False, "confident").name == "Again"
    assert study.rating_for(True, "confident").name == "Good"
    assert study.rating_for(True, "educated_guess").name == "Hard"
    assert study.rating_for(True, "complete_guess").name == "Again"


def test_answer_creates_card_and_review(db: Session, user: User) -> None:
    deck = make_deck(db, user)
    [q] = make_questions(db, user, deck)
    result = answer(db, user, start(db, user, deck), q)

    card = db.query(Card).one()
    assert result["correct"] and result["rating"] == "good"
    assert card.reps == 1 and card.lapses == 0
    assert card.due_at is not None and card.due_at > datetime.now(UTC) + timedelta(hours=12)
    assert db.query(Review).one().was_new


def test_pre_answer_note_saved_with_the_attempt(db: Session, user: User) -> None:
    deck = make_deck(db, user)
    q, other = make_questions(db, user, deck, 2)
    session_id = start(db, user, deck)
    first = answer(db, user, session_id, q, pre_answer_note="  Ruled out B.  ")
    second = answer(db, user, session_id, other)

    assert first["pre_answer_note"] == "Ruled out B." and second["pre_answer_note"] is None
    assert [r.pre_answer_note for r in db.query(Review).order_by(Review.id)] == ["Ruled out B.", None]
    assert all(c.note is None for c in db.query(Card))


def test_confident_wrong_on_reviewed_card_is_a_lapse(db: Session, user: User) -> None:
    deck = make_deck(db, user)
    [q] = make_questions(db, user, deck)
    answer(db, user, start(db, user, deck), q, right=False)
    assert db.query(Card).one().lapses == 0  # new cards don't lapse

    result = answer(db, user, start(db, user, deck), q, right=False)
    assert result["misconception"]
    assert db.query(Card).one().lapses == 1


def make_due(db: Session, user: User, question: Question, stability: float, days_overdue: int = 1) -> None:
    now = datetime.now(UTC)
    db.add(
        Card(
            user_id=user.id,
            question_id=question.id,
            stability=stability,
            difficulty=5.0,
            due_at=now - timedelta(days=days_overdue),
            last_reviewed_at=now - timedelta(days=10),
            reps=1,
            lapses=0,
        )
    )
    db.commit()


def test_due_before_new_most_forgotten_first(db: Session, user: User) -> None:
    deck = make_deck(db, user)
    new, strong, weak = make_questions(db, user, deck, 3)
    make_due(db, user, strong, stability=30)
    make_due(db, user, weak, stability=2)
    session = start(db, user, deck)

    order = []
    for _ in range(3):
        nxt = study.next_question(db, user, session)
        q = content.get_question(db, user, nxt["question"]["id"])
        order.append(q.id)
        answer(db, user, session, q)
    assert order == [weak.id, strong.id, new.id]


def test_subdecks_included_suspended_skipped(db: Session, user: User) -> None:
    root = make_deck(db, user, "Root")
    child = make_deck(db, user, "Child", parent_id=root.id)
    [skip] = make_questions(db, user, root, prefix="R")
    [q] = make_questions(db, user, child, prefix="C")
    content.update_card(db, user, skip.id, CardUpdate(suspended=True))

    session = start(db, user, root)
    assert study.next_question(db, user, session)["question"]["id"] == q.id
    answer(db, user, session, q)
    assert study.next_question(db, user, session)["finished"]


def test_new_allowance_resets_at_4am_local(db: Session, user: User) -> None:
    user.timezone = "America/New_York"
    deck = make_deck(db, user, new_per_day=1)
    old, q = make_questions(db, user, deck, 2)
    day_start = study.study_day_start(user, datetime.now(UTC))
    db.add(
        Review(
            user_id=user.id,
            question_id=old.id,
            selected=[],
            correct=True,
            confidence="confident",
            rating=3,
            was_new=True,
            reviewed_at=day_start - timedelta(minutes=1),
        )
    )
    db.commit()
    assert study.next_question(db, user, start(db, user, deck))["question"]["id"] in (old.id, q.id)

    db.add(
        Review(
            user_id=user.id,
            question_id=old.id,
            selected=[],
            correct=True,
            confidence="confident",
            rating=3,
            was_new=True,
            reviewed_at=day_start + timedelta(seconds=1),
        )
    )
    db.commit()
    assert study.next_question(db, user, start(db, user, deck))["finished"]


def test_session_size_caps_and_summary_groups_by_confidence(db: Session, user: User) -> None:
    deck = make_deck(db, user)
    qs = make_questions(db, user, deck, 3)
    session = start(db, user, deck, size=2)
    answer(db, user, session, qs[0], confidence="confident")
    answer(db, user, session, qs[1], right=False, confidence="complete_guess")

    done = study.next_question(db, user, session)
    assert done["finished"]
    assert done["summary"]["answered"] == 2 and done["summary"]["correct"] == 1
    assert done["summary"]["by_confidence"]["complete_guess"] == {"answered": 1, "correct": 0}
    with pytest.raises(Invalid, match="finished"):
        answer(db, user, session, qs[2])


def test_next_question_hides_answers(db: Session, user: User) -> None:
    deck = make_deck(db, user)
    make_questions(db, user, deck, type="select_two")
    q = study.next_question(db, user, start(db, user, deck))["question"]
    assert q["pick"] == 2 and "explanation" not in q
    assert all(set(o) == {"id", "text"} for o in q["options"])


def test_select_two_needs_two_picks(db: Session, user: User) -> None:
    deck = make_deck(db, user)
    [q] = make_questions(db, user, deck, type="select_two")
    with pytest.raises(Invalid, match="exactly 2"):
        study.submit_answer(
            db, user, start(db, user, deck), AnswerIn(question_id=q.id, selected=[q.options[0]["id"]], confidence="confident")
        )


@pytest.mark.parametrize(("picks", "right"), [(3, True), (2, False), (4, False)])
def test_multiple_needs_exactly_the_correct_set(db: Session, user: User, picks: int, right: bool) -> None:
    deck = make_deck(db, user)
    options = [OptionIn(text=f"o{i}", correct=i < 3) for i in range(4)]
    [q] = content.create_questions(db, user, deck.id, [QuestionIn(type="multiple", stem="S", options=options)])
    session = start(db, user, deck)
    assert study.next_question(db, user, session)["question"]["pick"] is None
    selected = [o["id"] for o in sorted(q.options, key=lambda o: not o["correct"])][:picks]
    result = study.submit_answer(db, user, session, AnswerIn(question_id=q.id, selected=selected, confidence="confident"))
    assert result["correct"] is right


def test_foreign_sessions_and_questions_rejected(db: Session, user: User, other: User) -> None:
    deck = make_deck(db, user)
    elsewhere = make_deck(db, user, "Elsewhere")
    [outside] = make_questions(db, user, elsewhere)
    session = start(db, user, deck)
    with pytest.raises(Invalid, match="not part"):
        answer(db, user, session, outside)
    with pytest.raises(NotFound):
        study.next_question(db, other, session)


def test_reset_progress_keeps_note_and_suspension(db: Session, user: User) -> None:
    deck = make_deck(db, user)
    [q] = make_questions(db, user, deck)
    answer(db, user, start(db, user, deck), q)
    content.update_card(db, user, q.id, CardUpdate(note="mine", suspended=True))
    content.update_question(db, user, q.id, QuestionUpdate(reset_progress=True))

    card = db.query(Card).one()
    db.refresh(card)
    assert card.last_reviewed_at is None and card.reps == 0
    assert card.note == "mine" and card.suspended_at is not None


def test_next_question_puts_answer_in_every_position(db: Session, user: User) -> None:
    deck = make_deck(db, user)
    [q] = make_questions(db, user, deck)
    correct = next(o["id"] for o in q.options if o["correct"])
    session = start(db, user, deck)
    seen = {[o["id"] for o in study.next_question(db, user, session)["question"]["options"]].index(correct) for _ in range(200)}
    assert seen == {0, 1, 2, 3}


def test_session_summary_replaced_and_returned_by_later_sessions(db: Session, user: User, other: User) -> None:
    deck = make_deck(db, user, "AWS")
    first = start(db, user, deck)
    study.update_session(db, user, first, SessionUpdate(summary="Mixed up S3 tiers."))
    saved = study.update_session(db, user, first, SessionUpdate(summary="S3 tiers fixed; RDS replicas shaky."))
    assert saved["summary"] == "S3 tiers fixed; RDS replicas shaky."  # replaced, not appended

    later = study.start_session(db, user, make_deck(db, user, "Other").id)
    assert [s["summary"] for s in later["recent_summaries"]] == ["S3 tiers fixed; RDS replicas shaky."]
    assert later["recent_summaries"][0]["deck"] == "AWS"
    assert study.start_session(db, other, make_deck(db, other).id)["recent_summaries"] == []  # never another user's

    study.update_session(db, user, first, SessionUpdate(summary=""))
    assert study.start_session(db, user, deck.id)["recent_summaries"] == []
    with pytest.raises(NotFound):
        study.update_session(db, other, first, SessionUpdate(summary="x"))


def test_new_mode_skips_due_and_due_mode_skips_new(db: Session, user: User) -> None:
    deck = make_deck(db, user)
    new, reviewed = make_questions(db, user, deck, 2)
    make_due(db, user, reviewed, stability=5)

    only_new = study.start_session(db, user, deck.id, mode="new")
    assert only_new["mode"] == "new" and only_new["size"] == 1  # capped at what the mode can serve
    assert study.next_question(db, user, only_new["session_id"])["question"]["id"] == new.id
    answer(db, user, only_new["session_id"], new)
    assert study.next_question(db, user, only_new["session_id"])["finished"]  # the due card is never offered

    only_due = study.start_session(db, user, deck.id, mode="due")
    assert only_due["mode"] == "due" and only_due["size"] == 1
    assert study.next_question(db, user, only_due["session_id"])["question"]["id"] == reviewed.id


def test_mixed_is_the_default_mode(db: Session, user: User) -> None:
    deck = make_deck(db, user)
    make_questions(db, user, deck, 1)
    assert study.start_session(db, user, deck.id)["mode"] == "mixed"


def test_list_sessions_counts_correct_answers(db: Session, user: User) -> None:
    deck = make_deck(db, user, "AWS")
    q1, q2 = make_questions(db, user, deck, n=2)
    session_id = start(db, user, deck, size=2)
    answer(db, user, session_id, q1, right=True)
    answer(db, user, session_id, q2, right=False)
    study.update_session(db, user, session_id, SessionUpdate(summary="Mixed up S3 classes."))

    listed = study.list_sessions(db, user)
    assert listed["total"] == 1 and listed["pages"] == 1
    s = listed["sessions"][0]
    assert (s["deck_path"], s["answered"], s["correct"], s["finished"]) == (["AWS"], 2, 1, True)
    assert s["summary"] == "Mixed up S3 classes."


def test_retention_deletes_old_sessions_and_reviews(db: Session, user: User) -> None:
    deck = make_deck(db, user)
    question = make_questions(db, user, deck)[0]
    old = start(db, user, deck)
    answer(db, user, old, question)
    long_ago = datetime.now(UTC) - timedelta(days=40)
    db.get(StudySession, old).created_at = long_ago  # type: ignore[union-attr]
    db.scalars(select(Review)).one().reviewed_at = long_ago
    db.commit()

    content.update_settings(db, user, SettingsUpdate(session_retention_days=30))  # saving prunes sessions now
    assert db.get(StudySession, old) is None
    review = db.scalars(select(Review)).one()
    assert review.study_session_id is None  # the answer outlives its session

    content.update_settings(db, user, SettingsUpdate(review_retention_days=60))
    assert db.scalars(select(Review)).all() == [review]  # 40 days old: within 60
    user.review_retention_days = 30
    start(db, user, deck)  # starting a session prunes too
    assert db.scalars(select(Review)).all() == []
    assert db.scalars(select(Card)).one().reps == 1  # cards (scheduling) are untouched


def test_retention_zero_keeps_everything(db: Session, user: User) -> None:
    deck = make_deck(db, user)
    question = make_questions(db, user, deck)[0]
    session_id = start(db, user, deck)
    answer(db, user, session_id, question)
    db.get(StudySession, session_id).created_at = datetime.now(UTC) - timedelta(days=4000)  # type: ignore[union-attr]
    db.commit()
    content.update_settings(db, user, SettingsUpdate(session_retention_days=0, review_retention_days=0))
    assert db.get(StudySession, session_id) is not None
