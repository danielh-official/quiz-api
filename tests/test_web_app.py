from collections.abc import Iterator

import pytest
from conftest import make_deck, make_questions, question_in
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app import auth as auth_module
from app.main import app
from app.models import Review, StudySession, User
from app.schemas import CardUpdate, DeckUpdate, QuestionUpdate
from app.services import content, study
from app.web_app import web_claims


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(app, follow_redirects=False) as c:
        yield c
    app.dependency_overrides.clear()


def login_web(user: User | None = None, login: str = "alice", sub: str = "1", name: str = "Alice") -> None:
    if user is not None:
        login, sub, name = user.login, user.subject, user.name or user.login
    app.dependency_overrides[web_claims] = lambda: {"sub": sub, "login": login, "name": name, "email": None}


def test_app_stylesheet_is_served(client: TestClient) -> None:
    css = client.get("/static/app.css")
    assert css.status_code == 200
    assert "text/css" in css.headers["content-type"]
    assert "bg-accent" in css.text or "--color-accent" in css.text


def test_app_requires_auth_when_not_mocked(client: TestClient) -> None:
    response = client.get("/app")
    assert response.status_code == 303
    assert response.headers["location"].startswith("/app/login")


def test_app_mocked_needs_no_cookie(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(auth_module, "MOCK", True)
    page = client.get("/app")
    assert page.status_code == 200
    assert "Decks" in page.text
    assert "dev" in page.text


def test_login_mocked_redirects_to_app(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(auth_module, "MOCK", True)
    response = client.get("/app/login")
    assert response.status_code == 303
    assert response.headers["location"] == "/app"


def test_decks_and_detail(client: TestClient, db: Session, user: User) -> None:
    login_web(user)
    parent = make_deck(db, user, "AWS")
    child = make_deck(db, user, "S3", parent_id=parent.id)
    make_questions(db, user, child, n=2, prefix="Q")

    decks = client.get("/app")
    assert decks.status_code == 200
    assert "AWS" in decks.text and "S3" not in decks.text  # subdecks live on the parent's page
    assert "1 subdeck ›" in decks.text
    assert ">New</th>" in decks.text and ">2</td>" in decks.text
    assert ">Total</th>" in decks.text

    detail = client.get(f"/app/decks/{parent.id}")
    assert detail.status_code == 200
    assert "Start session" in detail.text
    assert "S3" in detail.text
    assert "Performance" in detail.text

    child_detail = client.get(f"/app/decks/{child.id}")
    assert child_detail.status_code == 200
    assert f'href="/app/decks/{parent.id}"' in child_detail.text
    assert "AWS" in child_detail.text
    assert "Single" in child_detail.text
    assert "0/0" in child_detail.text
    assert "Never" in child_detail.text


def test_decks_index_shows_total(client: TestClient, db: Session, user: User) -> None:
    login_web(user)
    deck = make_deck(db, user, "Capped", new_per_day=1)
    make_questions(db, user, deck, n=3)

    row = client.get("/app").text.split("Capped", 1)[1].split("</tr>", 1)[0]
    assert [cell.rsplit(">", 1)[1] for cell in row.split("</td>")[1:4]] == ["0", "1", "3"]  # due, new, total


def test_markdown_renders_on_question_detail(client: TestClient, db: Session, user: User) -> None:
    login_web(user)
    deck = make_deck(db, user, "AWS")
    question = content.create_questions(db, user, deck.id, [question_in("stem")])[0]
    content.update_question(
        db,
        user,
        question.id,
        QuestionUpdate(stem="What is **S3**?\n\n- object storage"),
    )

    page = client.get(f"/app/questions/{question.id}")
    assert page.status_code == 200
    assert "<strong>S3</strong>" in page.text
    assert "<li>object storage</li>" in page.text

    content.update_question(db, user, question.id, QuestionUpdate(stem="What is **S3**?\n\n<script>alert(1)</script>"))
    xss = client.get(f"/app/questions/{question.id}")
    assert "<strong>S3</strong>" in xss.text
    assert "<script>alert(1)</script>" not in xss.text
    assert "&lt;script&gt;" in xss.text


def test_markdown_tables_render(client: TestClient, db: Session, user: User) -> None:
    login_web(user)
    deck = make_deck(db, user, "Finance")
    question = content.create_questions(db, user, deck.id, [question_in("stem")])[0]
    stem = (
        "A company's $200,000 annual budget is split as follows:\n\n"
        "| Category | Share |\n|---|--:|\n| Salaries | 40% |\n| Rent | 35% |\n| Marketing | 15% |\n| Other | 10% |\n\n"
        "How much more is spent on salaries than on marketing?"
    )
    content.update_question(db, user, question.id, QuestionUpdate(stem=stem))

    page = client.get(f"/app/questions/{question.id}")
    assert page.status_code == 200
    assert "<table>" in page.text
    assert "<th>Category</th>" in page.text
    assert '<td style="text-align:right">15%</td>' in page.text


def test_study_loop_over_html(client: TestClient, db: Session, user: User) -> None:
    login_web(user)
    deck = make_deck(db, user, "AWS", session_size=1)
    questions = make_questions(db, user, deck, n=1, prefix="S3")
    question = questions[0]

    started = client.post(f"/app/decks/{deck.id}/sessions")
    assert started.status_code == 303
    session_path = started.headers["location"]
    assert session_path.startswith(f"/app/decks/{deck.id}/sessions/")

    page = client.get(session_path)
    assert page.status_code == 200
    assert "Question 1 of 1" in page.text
    assert "S30" in page.text  # stem prefix from make_questions

    correct = [o["id"] for o in question.options if o["correct"]]
    result = client.post(
        f"{session_path}/answers",
        data={"question_id": str(question.id), "selected": correct, "confidence": "confident"},
    )
    assert result.status_code == 200
    assert "Correct" in result.text
    assert "Next" in result.text

    finished = client.get(f"{session_path}/next")
    assert finished.status_code == 200
    assert "Session finished" in finished.text
    assert "answered" in finished.text


def test_study_shows_deck_path(client: TestClient, db: Session, user: User) -> None:
    login_web(user)
    root = make_deck(db, user, "Math", session_size=1)
    calculus = make_deck(db, user, "Calculus", parent_id=root.id)
    leaf = make_deck(db, user, "Differential", parent_id=calculus.id)
    question = make_questions(db, user, leaf, n=1)[0]
    session_path = client.post(f"/app/decks/{root.id}/sessions").headers["location"]

    assert "Math &gt; Calculus &gt; Differential" in client.get(session_path).text
    correct = [o["id"] for o in question.options if o["correct"]]
    result = client.post(
        f"{session_path}/answers", data={"question_id": str(question.id), "selected": correct, "confidence": "confident"}
    )
    assert "Math &gt; Calculus &gt; Differential" in result.text


def test_study_htmx_partials(client: TestClient, db: Session, user: User) -> None:
    login_web(user)
    deck = make_deck(db, user, "AWS", session_size=1)
    question = make_questions(db, user, deck, n=1)[0]
    session_id = client.post(f"/app/decks/{deck.id}/sessions").headers["location"].rsplit("/", 1)[-1]
    correct = [o["id"] for o in question.options if o["correct"]]

    result = client.post(
        f"/app/decks/{deck.id}/sessions/{session_id}/answers",
        data={"question_id": str(question.id), "selected": correct, "confidence": "educated_guess"},
        headers={"HX-Request": "true"},
    )
    assert result.status_code == 200
    assert "<html" not in result.text.lower()
    assert "Correct" in result.text

    nxt = client.get(f"/app/decks/{deck.id}/sessions/{session_id}/next", headers={"HX-Request": "true"})
    assert nxt.status_code == 200
    assert "<html" not in nxt.text.lower()
    assert "Session finished" in nxt.text


def test_wrong_pick_count_redisplays_question(client: TestClient, db: Session, user: User) -> None:
    login_web(user)
    deck = make_deck(db, user, "AWS", session_size=1)
    question = make_questions(db, user, deck, n=1, type="select_two")[0]
    session_id = client.post(f"/app/decks/{deck.id}/sessions").headers["location"].rsplit("/", 1)[-1]

    bad = client.post(
        f"/app/decks/{deck.id}/sessions/{session_id}/answers",
        data={"question_id": str(question.id), "selected": question.options[0]["id"], "confidence": "confident"},
        headers={"HX-Request": "true"},
    )
    assert bad.status_code == 422
    assert "Pick exactly" in bad.text


def test_pre_answer_note_saved_and_kept_on_error(client: TestClient, db: Session, user: User) -> None:
    login_web(user)
    deck = make_deck(db, user, "AWS", session_size=1)
    question = make_questions(db, user, deck, n=1, type="select_two")[0]
    session_path = client.post(f"/app/decks/{deck.id}/sessions").headers["location"]
    assert 'name="pre_answer_note"' in client.get(session_path).text

    note = "Torn between <b>A</b> and C"
    bad = client.post(
        f"{session_path}/answers",
        data={"question_id": str(question.id), "selected": question.options[0]["id"], "pre_answer_note": note},
    )
    assert bad.status_code == 422 and "Torn between &lt;b&gt;A&lt;/b&gt; and C</textarea>" in bad.text

    correct = [o["id"] for o in question.options if o["correct"]]
    result = client.post(
        f"{session_path}/answers", data={"question_id": str(question.id), "selected": correct, "pre_answer_note": note}
    )
    assert "Your pre-answer notes" in result.text and "Torn between &lt;b&gt;A&lt;/b&gt; and C" in result.text
    assert db.query(Review).one().pre_answer_note == note


def test_session_size_from_form(client: TestClient, db: Session, user: User) -> None:
    login_web(user)
    deck = make_deck(db, user, "AWS", session_size=20)
    questions = {q.id: q for q in make_questions(db, user, deck, n=3)}
    form = client.get(f"/app/decks/{deck.id}").text
    assert 'name="size"' in form and 'max="3"' in form and 'value="3"' in form  # capped at the deck's 3 questions

    session_path = client.post(f"/app/decks/{deck.id}/sessions", data={"size": "2"}).headers["location"]
    for _ in range(2):
        page = client.get(session_path).text
        question = next(q for qid, q in questions.items() if f'name="question_id" value="{qid}"' in page)
        selected = [o["id"] for o in question.options if o["correct"]]
        client.post(f"{session_path}/answers", data={"question_id": str(question.id), "selected": selected})
    finished = client.get(session_path).text
    assert "Session finished" in finished and f'href="/app/decks/{deck.id}"' in finished and "Back to decks" not in finished

    junk = client.post(f"/app/decks/{deck.id}/sessions", data={"size": "lots"})
    assert junk.status_code == 303  # falls back to the deck default

    too_many = client.post(f"/app/decks/{deck.id}/sessions", data={"size": "50"}).headers["location"]
    assert "of 3" in client.get(too_many).text  # clamped to the deck's question count

    other = make_deck(db, user, "GCP")
    assert client.get(session_path.replace(f"/decks/{deck.id}/", f"/decks/{other.id}/")).status_code == 404


def test_answer_keeps_shown_option_order(client: TestClient, db: Session, user: User) -> None:
    login_web(user)
    deck = make_deck(db, user, "AWS", session_size=1)
    question = make_questions(db, user, deck, n=1, type="select_two")[0]
    session_path = client.post(f"/app/decks/{deck.id}/sessions").headers["location"]
    shown = [o["id"] for o in reversed(question.options)]
    texts = [o["text"] for o in reversed(question.options)]

    def positions(html: str) -> list[int]:
        return [html.index(text) for text in texts]

    bad = client.post(
        f"{session_path}/answers",
        data={"question_id": str(question.id), "selected": shown[0], "order": shown, "confidence": "confident"},
    )
    assert bad.status_code == 422 and positions(bad.text) == sorted(positions(bad.text))

    correct = [o["id"] for o in question.options if o["correct"]]
    result = client.post(
        f"{session_path}/answers",
        data={"question_id": str(question.id), "selected": correct, "order": shown, "confidence": "confident"},
    )
    assert result.status_code == 200 and positions(result.text) == sorted(positions(result.text))


def test_deck_questions_paginate(client: TestClient, db: Session, user: User) -> None:
    login_web(user)
    deck = make_deck(db, user, "Big")
    make_questions(db, user, deck, n=12, prefix="Stem")

    first = client.get(f"/app/decks/{deck.id}").text
    assert "Page 1 of 2" in first and 'href="?page=2"' in first and "Previous" not in first
    assert "Stem10" not in first

    second = client.get(f"/app/decks/{deck.id}?page=2").text
    assert "Page 2 of 2" in second and 'href="?page=1"' in second and "Next" not in second
    assert "Stem10" in second and "Stem11" in second

    assert client.get(f"/app/decks/{deck.id}?page=0").status_code == 422


def test_deck_question_search(client: TestClient, db: Session, user: User) -> None:
    login_web(user)
    deck = make_deck(db, user, "Big")
    make_questions(db, user, deck, n=11, prefix="Lambda")
    make_questions(db, user, deck, n=1, prefix="Glacier")

    found = client.get(f"/app/decks/{deck.id}", params={"q": "glacier0 option 3"}).text  # matches option text
    assert "Glacier0" in found and "Lambda0" not in found and 'value="glacier0 option 3"' in found

    paged = client.get(f"/app/decks/{deck.id}", params={"q": "lambda"}).text
    assert "Page 1 of 2" in paged and 'href="?q=lambda&amp;page=2"' in paged

    none = client.get(f"/app/decks/{deck.id}", params={"q": "nothing like this"}).text
    assert "No questions match" in none and 'name="q"' in none


def test_other_users_deck_is_404_html(client: TestClient, db: Session, user: User, other: User) -> None:
    login_web(user)
    deck = make_deck(db, other, "Secret")
    response = client.get(f"/app/decks/{deck.id}")
    assert response.status_code == 404
    assert "Not found" in response.text


def test_question_and_card_crud(client: TestClient, db: Session, user: User) -> None:
    login_web(user)
    deck = make_deck(db, user, "AWS")

    form = client.get(f"/app/decks/{deck.id}/questions/new")
    assert form.status_code == 200
    assert "New question" in form.text

    created = client.post(
        f"/app/decks/{deck.id}/questions/new",
        data={
            "type": "single",
            "stem": "What is S3?",
            "explanation": "Object storage",
            "correct": "0",
            "option_text_0": "Object storage",
            "option_explanation_0": "Yes",
            "option_text_1": "A database",
            "option_explanation_1": "No",
            "option_text_2": "A CDN",
            "option_explanation_2": "No",
            "option_text_3": "A VPC",
            "option_explanation_3": "No",
        },
    )
    assert created.status_code == 303
    question_path = created.headers["location"]
    assert question_path.startswith("/app/questions/")
    question_id = int(question_path.rsplit("/", 1)[-1])

    detail = client.get(question_path)
    assert detail.status_code == 200
    assert "What is S3?" in detail.text
    assert "Object storage" in detail.text
    assert "Card" in detail.text

    deck_page = client.get(f"/app/decks/{deck.id}")
    assert "What is S3?" in deck_page.text
    assert f"/app/questions/{question_id}" in deck_page.text
    assert "Add question" in deck_page.text

    edited = client.post(
        f"/app/questions/{question_id}/edit",
        data={
            "type": "single",
            "deck_id": str(deck.id),
            "stem": "What is Amazon S3?",
            "explanation": "Object storage",
            "correct": "0",
            "option_id_0": "",
            "option_text_0": "Object storage",
            "option_text_1": "A database",
            "option_text_2": "A CDN",
            "option_text_3": "A VPC",
        },
    )
    assert edited.status_code == 303
    assert "What is Amazon S3?" in client.get(question_path).text

    card = client.post(
        f"/app/questions/{question_id}/card",
        data={"note": "Remember buckets", "suspended": "on"},
    )
    assert card.status_code == 303
    saved = client.get(question_path)
    assert "Remember buckets" in saved.text
    assert "suspended" in saved.text

    deleted = client.post(f"/app/questions/{question_id}/delete")
    assert deleted.status_code == 303
    assert deleted.headers["location"] == f"/app/decks/{deck.id}"
    assert client.get(question_path).status_code == 404


def test_multiple_question_form_and_study(client: TestClient, db: Session, user: User) -> None:
    login_web(user)
    deck = make_deck(db, user, "A11y")
    data = {
        "type": "multiple",
        "stem": "Pick any",
        "correct": ["0", "4"],
        "option_text_0": "one",
        "option_text_2": "two",  # row 1 was removed in the browser
        "option_text_4": "three",
    }
    created = client.post(f"/app/decks/{deck.id}/questions/new", data=data)
    assert created.status_code == 303
    question = content.get_question(db, user, int(created.headers["location"].rsplit("/", 1)[-1]))
    assert {o["text"]: o["correct"] for o in question.options} == {"one": True, "two": False, "three": True}
    assert "pick all that apply" in client.get(created.headers["location"]).text
    assert client.get(f"/app/questions/{question.id}/edit").text.count("data-option>") == 3
    assert "Multiple" in client.get(f"/app/decks/{deck.id}").text

    session_path = client.post(f"/app/decks/{deck.id}/sessions", data={}).headers["location"]
    page = client.get(session_path).text
    assert "Pick all that apply" in page and 'type="checkbox"' in page


def test_archived_and_suspended_pages(client: TestClient, db: Session, user: User) -> None:
    login_web(user)
    parent = make_deck(db, user, "Parent")
    child = make_deck(db, user, "Child", parent_id=parent.id)
    content.update_deck(db, user, child.id, DeckUpdate(archived=True))
    active, paused = make_questions(db, user, parent, n=2, prefix="P")
    content.update_card(db, user, paused.id, CardUpdate(suspended=True))

    index = client.get("/app")
    assert index.status_code == 200
    assert "Archived" in index.text
    assert "Parent" in index.text
    assert "Child" not in index.text

    archived = client.get("/app/archived")
    assert archived.status_code == 200
    assert "Child" in archived.text

    parent_page = client.get(f"/app/decks/{parent.id}")
    assert parent_page.status_code == 200
    assert "Archived subdecks (1)" in parent_page.text
    assert "Suspended (1)" in parent_page.text
    assert "P0" in parent_page.text  # active stem prefix
    assert f"/app/questions/{paused.id}" not in parent_page.text

    kids = client.get(f"/app/decks/{parent.id}/archived")
    assert kids.status_code == 200
    assert "Child" in kids.text
    assert f'href="/app/decks/{child.id}"' in kids.text

    suspended = client.get(f"/app/decks/{parent.id}/suspended")
    assert suspended.status_code == 200
    assert f'href="/app/questions/{paused.id}"' in suspended.text
    assert f'href="/app/questions/{active.id}"' not in suspended.text

    # Deep links still work.
    assert client.get(f"/app/decks/{child.id}").status_code == 200
    assert "Archived" in client.get(f"/app/decks/{child.id}").text
    assert client.get(f"/app/questions/{paused.id}").status_code == 200


def test_deck_crud(client: TestClient, db: Session, user: User) -> None:
    login_web(user)
    assert db is not None  # rolled-back transaction fixture wraps the HTTP calls
    form = client.get("/app/decks/new")
    assert form.status_code == 200
    assert "New deck" in form.text

    created = client.post(
        "/app/decks/new",
        data={"name": "AWS", "description": "Cloud", "parent_id": "", "session_size": "10", "new_per_day": "5"},
    )
    assert created.status_code == 303
    deck_path = created.headers["location"]
    assert deck_path.startswith("/app/decks/")
    deck_id = int(deck_path.rsplit("/", 1)[-1])

    detail = client.get(deck_path)
    assert detail.status_code == 200
    assert "AWS" in detail.text
    assert "Edit deck" in detail.text

    edited = client.post(
        f"/app/decks/{deck_id}/edit",
        data={
            "name": "AWS Certified",
            "description": "Cloud",
            "parent_id": "",
            "session_size": "15",
            "new_per_day": "5",
        },
    )
    assert edited.status_code == 303
    assert "AWS Certified" in client.get(deck_path).text

    deleted = client.post(f"/app/decks/{deck_id}/delete")
    assert deleted.status_code == 303
    assert deleted.headers["location"] == "/app"
    assert client.get(deck_path).status_code == 404


def test_safe_next_rejects_external(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(auth_module, "MOCK", True)
    response = client.get("/app/login", params={"next": "https://evil.example/"})
    assert response.status_code == 303
    assert response.headers["location"] == "/app"


def test_options_without_explanations_render(client: TestClient, db: Session, user: User) -> None:
    login_web(user)
    deck = make_deck(db, user, "Bare", session_size=1)
    bare = question_in("Bare").model_copy(update={"explanation": None})
    bare.options = [o.model_copy(update={"explanation": None}) for o in bare.options]
    (question,) = content.create_questions(db, user, deck.id, [bare])

    assert client.get(f"/app/questions/{question.id}/edit").status_code == 200
    session_path = client.post(f"/app/decks/{deck.id}/sessions").headers["location"]
    correct = [o["id"] for o in question.options if o["correct"]]
    result = client.post(
        f"{session_path}/answers", data={"question_id": str(question.id), "selected": correct, "confidence": "confident"}
    )
    assert result.status_code == 200


def test_note_after_answer(client: TestClient, db: Session, user: User) -> None:
    login_web(user)
    deck = make_deck(db, user, "AWS", session_size=2)
    question = make_questions(db, user, deck, n=2)[0]
    session_path = client.post(f"/app/decks/{deck.id}/sessions").headers["location"]
    correct = [o["id"] for o in question.options if o["correct"]]
    result = client.post(
        f"{session_path}/answers",
        data={"question_id": str(question.id), "selected": correct, "confidence": "confident"},
        headers={"HX-Request": "true"},
    )
    assert 'name="note"' in result.text and "Save note" in result.text

    saved = client.post(
        f"{session_path}/note",
        data={"question_id": str(question.id), "note": " Mixed up S3 and EFS "},
        headers={"HX-Request": "true"},
    )
    assert saved.status_code == 200 and "Saved" in saved.text and ">Mixed up S3 and EFS</textarea>" in saved.text
    assert client.get(f"/app/questions/{question.id}").text.count("Mixed up S3 and EFS") == 1

    plain = client.post(f"{session_path}/note", data={"question_id": str(question.id), "note": ""})
    assert plain.status_code == 303 and plain.headers["location"] == session_path
    assert "Mixed up S3 and EFS" not in client.get(f"/app/questions/{question.id}").text

    too_long = client.post(
        f"{session_path}/note", data={"question_id": str(question.id), "note": "x" * 10001}, headers={"HX-Request": "true"}
    )
    assert too_long.status_code == 422 and "at most 10000" in too_long.text

    other = make_deck(db, user, "GCP")
    wrong_deck = session_path.replace(f"/decks/{deck.id}/", f"/decks/{other.id}/")
    assert client.post(f"{wrong_deck}/note", data={"question_id": str(question.id), "note": "x"}).status_code == 404


def test_deck_detail_subdeck_stats(client: TestClient, db: Session, user: User) -> None:
    login_web(user)
    parent = make_deck(db, user, "Parent")
    child = make_deck(db, user, "Child", parent_id=parent.id, new_per_day=1)
    make_questions(db, user, child, n=3)

    page = client.get(f"/app/decks/{parent.id}").text
    for header in ("Due", "New", "Total", "Load · 7 days", "Retention"):
        assert f">{header}</th>" in page
    row = page.split(f'href="/app/decks/{child.id}">Child</a>', 1)[1].split("</tr>", 1)[0]
    cells = [cell.rsplit(">", 1)[1].strip() for cell in row.split("</td>")[1:-1]]
    assert cells[:3] == ["0", "1", "3"]  # due, new, total
    assert 'aria-label="Due over the next 7 days: 0, 0, 0, 0, 0, 0, 0"' in row
    assert cells[-1] == "—"  # no reviews yet


def test_sessions_page_lists_sessions(client: TestClient, db: Session, user: User) -> None:
    login_web(user)
    deck = make_deck(db, user, "AWS")
    make_questions(db, user, deck, n=2)
    assert "No sessions yet." in client.get("/app/sessions").text
    session_id = study.start_session(db, user, deck.id)["session_id"]

    page = client.get("/app/sessions")
    assert page.status_code == 200
    assert f'href="/app/decks/{deck.id}/sessions/{session_id}"' in page.text
    assert "in progress" in page.text and "kept forever" in page.text

    db.add_all(StudySession(user_id=user.id, deck_id=deck.id, size=1) for _ in range(study.SESSIONS_PER_PAGE))
    db.commit()
    first, second = client.get("/app/sessions"), client.get("/app/sessions?page=2")
    assert first.status_code == 200 and "Page 1 of 2" in first.text and 'href="?page=2"' in first.text
    assert second.status_code == 200 and 'href="?page=1"' in second.text


def test_settings_save_retention(client: TestClient, db: Session, user: User) -> None:
    login_web(user)
    assert 'name="session_action"' in client.get("/app/settings").text
    form = {
        "timezone": "Europe/Paris",
        "desired_retention": "0.85",
        "session_action": "delete",
        "session_days": "30",
        "review_action": "keep",
        "review_days": "90",  # ignored while keeping
    }
    saved = client.post("/app/settings", data=form)
    assert saved.status_code == 303 and saved.headers["location"] == "/app/settings?saved=1"
    db.refresh(user)
    assert (user.timezone, user.desired_retention) == ("Europe/Paris", 0.85)
    assert (user.session_retention_days, user.review_retention_days) == (30, 0)
    assert "Sessions older than 30 days are deleted" in client.get("/app/sessions").text

    missing_days = client.post("/app/settings", data={**form, "review_action": "delete", "review_days": ""})
    assert missing_days.status_code == 422 and "how many days of review history" in missing_days.text
    bad_tz = client.post("/app/settings", data={**form, "timezone": "Mars/Base"})
    assert bad_tz.status_code == 422 and "Unknown IANA timezone" in bad_tz.text
