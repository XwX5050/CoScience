"""Diagnosable failure info for on-demand reports."""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0005_report_error_json"
down_revision = "0004_evidence_vectors"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("reports", schema=None) as batch_op:
        batch_op.add_column(sa.Column("error_json", sa.JSON(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("reports", schema=None) as batch_op:
        batch_op.drop_column("error_json")
