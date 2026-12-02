"""Personal data owned by the FastAPI account, with no Firestore imports."""

from sqlalchemy import CheckConstraint, Column, DateTime, ForeignKey, Index, Integer, Numeric, String, Uuid, func
from sqlalchemy.dialects.postgresql import JSONB

from .database import Base


class AccountRecord(Base):
    __tablename__ = "account_records"

    user_id = Column(Uuid, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    collection = Column(String(20), primary_key=True)
    record_id = Column(String(128), primary_key=True)
    data = Column(JSONB, nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (
        CheckConstraint("collection IN ('chats','learning','notes','alerts')", name="ck_account_record_type"),
        Index("ix_account_records_history", "user_id", "collection", "updated_at"),
    )


class AccountHolding(Base):
    __tablename__ = "account_holdings"

    user_id = Column(Uuid, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    asset_id = Column(Integer, ForeignKey("assets.id", ondelete="RESTRICT"), primary_key=True)
    quantity = Column(Numeric(28, 10), nullable=False)
    avg_price = Column(Numeric(28, 10), nullable=False)
    currency = Column(String(10), nullable=False)

    __table_args__ = (CheckConstraint("quantity > 0 AND avg_price > 0", name="ck_account_holding_positive"),)


class ChatUsage(Base):
    __tablename__ = "chat_prompt_usage"

    user_id = Column(Uuid, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    window_start = Column(DateTime(timezone=True), nullable=False)
    count = Column(Integer, nullable=False)

    __table_args__ = (CheckConstraint("count >= 0", name="ck_chat_prompt_usage_nonnegative"),)
