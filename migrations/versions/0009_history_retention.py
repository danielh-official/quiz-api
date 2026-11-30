"""history retention settings

Revision ID: 0009
Revises: 0008
"""

# pylint: disable=invalid-name  # alembic: revision ids
import sqlalchemy as sa
from alembic import op

revision = "0009"
down_revision = "0008"


def upgrade() -> None:
    for column in ("session_retention_days", "review_retention_days"):
        op.add_column("users", sa.Column(column, sa.SmallInteger(), server_default="0", nullable=False))
        op.create_check_constraint(f"{column}_range", "users", f"{column} BETWEEN 0 AND 3650")


def downgrade() -> None:
    for column in ("session_retention_days", "review_retention_days"):
        op.drop_constraint(f"{column}_range", "users", type_="check")
        op.drop_column("users", column)
