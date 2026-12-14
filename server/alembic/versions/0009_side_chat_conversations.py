"""Document-bound reader side-chat conversations.

Adds nullable ``conversations.document_id`` with a foreign key to
``documents.id`` and a unique index ``ux_conversations_document_id``.
SQLite allows multiple NULLs in a unique index, so existing main conversations
remain ``document_id=NULL`` without any backfill.
"""
from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0009_side_chat_conversations"
down_revision = "0008_add_block_type"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("conversations", schema=None) as batch_op:
        batch_op.add_column(sa.Column("document_id", sa.String(length=40), nullable=True))
        batch_op.create_foreign_key(
            "fk_conversations_document_id",
            "documents",
            ["document_id"],
            ["id"],
        )
        batch_op.create_index("ux_conversations_document_id", ["document_id"], unique=True)


def downgrade() -> None:
    with op.batch_alter_table("conversations", schema=None) as batch_op:
        batch_op.drop_index("ux_conversations_document_id")
        batch_op.drop_constraint("fk_conversations_document_id", type_="foreignkey")
        batch_op.drop_column("document_id")
