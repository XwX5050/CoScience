"""Add the trigram FTS index over evidence text.

The trigram tokenizer is required for Chinese substring search. Queries shorter
than 3 characters cannot use it and fall back to a bounded LIKE scan in the
retrieval service (documented limitation of SQLite FTS5 trigram).
"""
from __future__ import annotations

from alembic import op

revision = "0002_fts_trigram"
down_revision = "63aab30f26c6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "CREATE VIRTUAL TABLE IF NOT EXISTS evidence_fts USING fts5("
        "evidence_id UNINDEXED, project_id UNINDEXED, document_id UNINDEXED, "
        "page_index UNINDEXED, body, tokenize='trigram')"
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS evidence_fts")
