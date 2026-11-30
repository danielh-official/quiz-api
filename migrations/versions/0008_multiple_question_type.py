"""multiple question type

Revision ID: 0008
Revises: 0007
"""

# pylint: disable=invalid-name  # alembic: revision ids
from alembic import op

revision = "0008"
down_revision = "0007"

NAME = "question_type"


def _allow(types: str) -> None:
    op.drop_constraint(op.f(NAME), "questions", type_="check")
    op.create_check_constraint(op.f(NAME), "questions", f"type IN ({types})")


def upgrade() -> None:
    _allow("'single', 'select_two', 'multiple'")


def downgrade() -> None:
    # Fails while "multiple" questions exist, on purpose: there is no lossless way to turn them into another type.
    _allow("'single', 'select_two'")
