"""Document version merge pointer + persistent question links."""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0006_merge_and_question_links"
down_revision = "0005_report_error_json"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("documents", schema=None) as batch_op:
        batch_op.add_column(sa.Column("merged_into", sa.String(length=40), nullable=True))
        batch_op.create_index(batch_op.f("ix_documents_merged_into"), ["merged_into"], unique=False)
    op.create_table(
        "question_links",
        sa.Column("id", sa.String(length=40), nullable=False),
        sa.Column("question_id", sa.String(length=40), nullable=False),
        sa.Column("target_type", sa.String(length=20), nullable=False),
        sa.Column("target_id", sa.String(length=120), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["question_id"], ["questions.id"], name=op.f("fk_question_links_question_id_questions")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_question_links")),
    )
    with op.batch_alter_table("question_links", schema=None) as batch_op:
        batch_op.create_index(batch_op.f("ix_question_links_question_id"), ["question_id"], unique=False)
        batch_op.create_unique_constraint("uq_question_link_target", ["question_id", "target_type", "target_id"])


def downgrade() -> None:
    op.drop_table("question_links")
    with op.batch_alter_table("documents", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_documents_merged_into"))
        batch_op.drop_column("merged_into")
