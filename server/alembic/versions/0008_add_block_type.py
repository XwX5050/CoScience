"""Structural block type for the tiered PDF parser.

Additive only: ``block_type`` is nullable and historical rows are left NULL.
Legacy pdfplumber/adapter-3 parses, archive restores and the reader's old
rendering path keep working without a data backfill.
"""
from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0008_add_block_type"
down_revision = "0007_ai_runtime_ledger"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("blocks", schema=None) as batch_op:
        batch_op.add_column(sa.Column("block_type", sa.String(length=24), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("blocks", schema=None) as batch_op:
        batch_op.drop_column("block_type")
