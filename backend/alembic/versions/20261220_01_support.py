"""customer support inbox and escalation queue

Revision ID: 20261220_01_support
Revises: 20261019_01_reliability_state
"""
from alembic import op
import sqlalchemy as sa

revision = "20261220_01_support"
down_revision = "20261019_01_reliability_state"
branch_labels = None
depends_on = None

def upgrade():
    op.create_table("support_messages",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("provider", sa.String(16), nullable=False),
        sa.Column("remote_id", sa.String(128), nullable=False),
        sa.Column("thread_id", sa.String(128), nullable=False),
        sa.Column("mailbox", sa.String(200), nullable=False),
        sa.Column("sender", sa.String(320)),
        sa.Column("subject", sa.String(500)),
        sa.Column("excerpt", sa.Text()),
        sa.Column("order_number", sa.String(64)),
        sa.Column("reason", sa.String(100), nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("resolved_by", sa.String(150)),
        sa.Column("resolution", sa.Text()))
    op.create_index("ix_support_messages_provider_remote", "support_messages", ["provider","remote_id"])
    op.create_index("ix_support_messages_status", "support_messages", ["status"])
    op.create_index("ix_support_messages_created_at", "support_messages", ["created_at"])
    op.create_table("support_state",
        sa.Column("key", sa.String(64), primary_key=True),
        sa.Column("value", sa.String(250), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False))

def downgrade():
    op.drop_table("support_state")
    op.drop_index("ix_support_messages_created_at", table_name="support_messages")
    op.drop_index("ix_support_messages_provider_remote", table_name="support_messages")
    op.drop_index("ix_support_messages_status", table_name="support_messages")
    op.drop_table("support_messages")
