from sqlalchemy import DateTime, Index, String, Text
from sqlalchemy.orm import mapped_column
from app.db.base import Base

class SupportMessage(Base):
    __tablename__ = "support_messages"
    __table_args__ = (Index("ix_support_messages_provider_remote", "provider", "remote_id"),)
    id = mapped_column(String(64), primary_key=True)
    provider = mapped_column(String(16), nullable=False)
    remote_id = mapped_column(String(128), nullable=False)
    thread_id = mapped_column(String(128), nullable=False)
    mailbox = mapped_column(String(200), nullable=False)
    sender = mapped_column(String(320))
    subject = mapped_column(String(500))
    excerpt = mapped_column(Text)
    order_number = mapped_column(String(64))
    reason = mapped_column(String(100), nullable=False)
    status = mapped_column(String(32), nullable=False, index=True)
    created_at = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    updated_at = mapped_column(DateTime(timezone=True), nullable=False)
    resolved_by = mapped_column(String(150))
    resolution = mapped_column(Text)

class SupportState(Base):
    __tablename__ = "support_state"
    key = mapped_column(String(64), primary_key=True)
    value = mapped_column(String(250), nullable=False)
    updated_at = mapped_column(DateTime(timezone=True), nullable=False)
