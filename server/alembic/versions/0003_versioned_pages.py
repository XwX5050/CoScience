"""Allow multiple parse runs to keep their own page rows.

Re-parsing must never delete historical pages/blocks/evidence because messages,
annotations and notes reference them. The old unique constraint on
(document_id, pdf_page_index) made that impossible, so pages are now unique per
parse run instead.

Revision ID: 0003_versioned_pages
Revises: 0002_fts_trigram
"""
from __future__ import annotations

from alembic import op

revision = "0003_versioned_pages"
down_revision = "0002_fts_trigram"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("pages", recreate="always") as batch:
        batch.drop_constraint("uq_pages_doc_index", type_="unique")
        batch.create_unique_constraint("uq_pages_run_page", ["parse_run_id", "pdf_page_index"])


def downgrade() -> None:
    # Downgrade is only safe when every document has a single parse run.
    with op.batch_alter_table("pages", recreate="always") as batch:
        batch.drop_constraint("uq_pages_run_page", type_="unique")
        batch.create_unique_constraint("uq_pages_doc_index", ["document_id", "pdf_page_index"])
