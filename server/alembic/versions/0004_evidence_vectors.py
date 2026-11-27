"""Optional local embedding cache keyed by quote hash + model version."""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0004_evidence_vectors"
down_revision = "0003_versioned_pages"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "evidence_vectors",
        sa.Column("evidence_id", sa.String(length=120), nullable=False),
        sa.Column("quote_hash", sa.String(length=64), nullable=False),
        sa.Column("model", sa.String(length=120), nullable=False),
        sa.Column("dim", sa.Integer(), nullable=False),
        sa.Column("vector_json", sa.JSON(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["evidence_id"], ["evidence.id"], name=op.f("fk_evidence_vectors_evidence_id_evidence")),
        sa.PrimaryKeyConstraint("evidence_id", name=op.f("pk_evidence_vectors")),
    )
    with op.batch_alter_table("evidence_vectors", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_evidence_vectors_quote_hash"), ["quote_hash"], unique=False)


def downgrade() -> None:
    op.drop_table("evidence_vectors")
