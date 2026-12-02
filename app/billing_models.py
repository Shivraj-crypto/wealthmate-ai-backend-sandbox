from sqlalchemy import Boolean, Column, DateTime, ForeignKey, Index, String, Text, Uuid

from .database import Base


class NativeSubscription(Base):
    __tablename__ = "native_subscriptions"

    platform = Column(String(10), primary_key=True)
    purchase_key = Column(String(64), primary_key=True)
    user_id = Column(Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    store_reference = Column(Text, nullable=False)
    product = Column(String(100), nullable=False)
    state = Column(String(32), nullable=False)
    expires_at = Column(DateTime(timezone=True), nullable=False)
    renews = Column(Boolean, nullable=False)
    grants_access = Column(Boolean, nullable=False)
    checked_at = Column(DateTime(timezone=True), nullable=False)
    refresh_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (Index("ix_native_subscriptions_refresh", "refresh_at"),)

