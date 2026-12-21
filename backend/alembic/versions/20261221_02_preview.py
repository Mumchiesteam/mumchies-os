"""Retain confirmed automatic responses with their ten-day support record."""
from alembic import op
import sqlalchemy as sa

revision = "20261221_02_preview"
down_revision = "20261221_01_replies"
branch_labels = None
depends_on = None

def upgrade():
    op.add_column("support_messages", sa.Column("auto_reply_body", sa.Text(), nullable=True))

def downgrade():
    op.drop_column("support_messages", "auto_reply_body")
