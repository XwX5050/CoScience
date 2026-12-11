"""AI runtime ledger columns on model_calls.

Additive only: every new column has a default/null so rows written by the old
adapter remain readable. ``provider`` is widened because Tauri provider profile
ids (``provider-<uuid>``) are longer than the old 40-char column.
"""
from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "0007_ai_runtime_ledger"
down_revision = "0006_merge_and_question_links"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("model_calls", schema=None) as batch_op:
        batch_op.alter_column(
            "provider",
            existing_type=sa.String(length=40),
            type_=sa.String(length=120),
            existing_nullable=False,
        )
        batch_op.add_column(sa.Column("contract_version", sa.String(length=40), nullable=False, server_default=""))
        batch_op.add_column(sa.Column("group_key", sa.String(length=120), nullable=False, server_default=""))
        batch_op.add_column(sa.Column("config_revision", sa.String(length=40), nullable=False, server_default=""))
        batch_op.add_column(sa.Column("ai_request_id", sa.String(length=64), nullable=False, server_default=""))
        batch_op.add_column(sa.Column("requested_model", sa.String(length=120), nullable=False, server_default=""))
        batch_op.add_column(sa.Column("attempt_count", sa.Integer(), nullable=False, server_default=sa.text("0")))
        batch_op.add_column(sa.Column("agent_steps", sa.Integer(), nullable=False, server_default=sa.text("0")))
        batch_op.add_column(sa.Column("stop_reason", sa.String(length=20), nullable=False, server_default=""))
        batch_op.add_column(sa.Column("provider_status", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("cost_usd", sa.Float(), nullable=True))
        batch_op.add_column(sa.Column("cache_read_tokens", sa.Integer(), nullable=False, server_default=sa.text("0")))
        batch_op.add_column(sa.Column("cache_write_tokens", sa.Integer(), nullable=False, server_default=sa.text("0")))
        batch_op.add_column(sa.Column("reasoning_tokens", sa.Integer(), nullable=False, server_default=sa.text("0")))
        batch_op.add_column(
            sa.Column("request_attempted", sa.Boolean(), nullable=False, server_default=sa.false())
        )
        batch_op.add_column(sa.Column("degraded", sa.String(length=20), nullable=False, server_default=""))
        batch_op.create_index("ix_model_calls_ai_request_id", ["ai_request_id"], unique=False)
        batch_op.create_index("ix_model_calls_stage_created", ["stage", "created_at"], unique=False)


def downgrade() -> None:
    with op.batch_alter_table("model_calls", schema=None) as batch_op:
        batch_op.drop_index("ix_model_calls_stage_created")
        batch_op.drop_index("ix_model_calls_ai_request_id")
        batch_op.drop_column("degraded")
        batch_op.drop_column("request_attempted")
        batch_op.drop_column("reasoning_tokens")
        batch_op.drop_column("cache_write_tokens")
        batch_op.drop_column("cache_read_tokens")
        batch_op.drop_column("cost_usd")
        batch_op.drop_column("provider_status")
        batch_op.drop_column("stop_reason")
        batch_op.drop_column("agent_steps")
        batch_op.drop_column("attempt_count")
        batch_op.drop_column("requested_model")
        batch_op.drop_column("ai_request_id")
        batch_op.drop_column("config_revision")
        batch_op.drop_column("group_key")
        batch_op.drop_column("contract_version")
        batch_op.alter_column(
            "provider",
            existing_type=sa.String(length=120),
            type_=sa.String(length=40),
            existing_nullable=False,
        )
