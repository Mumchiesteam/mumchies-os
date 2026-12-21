"""Keep staff replies with their original support message."""
from alembic import op
import sqlalchemy as sa

revision = "20261221_01_replies"
down_revision = "20261220_01_support"
branch_labels = None
depends_on = None

def upgrade():
    for name, kind in (
        ("reply_state", sa.String(40)), ("reply_body", sa.Text()),
        ("reply_by", sa.String(150)), ("reply_at", sa.DateTime(timezone=True)),
        ("ack_at", sa.DateTime(timezone=True))
    ):
        op.add_column("support_messages", sa.Column(name, kind, nullable=True))

def downgrade():
    for name in ("reply_state","reply_body","reply_by","reply_at","ack_at"):
        op.drop_column("support_messages", name)
