"""Keep store-verified entitlements available between provider checks."""

from datetime import datetime, timedelta, timezone
from hashlib import sha256
import logging
import os

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert

from ..billing_models import NativeSubscription
from ..database import SessionLocal
from .billing_providers import PRODUCTS, InvalidPurchase, StoreUnavailable, acknowledge_play, enabled_platforms, razorpay_config, read_store


logger = logging.getLogger(__name__)
REFRESH = timedelta(minutes=30)
RETRY = timedelta(minutes=5)


class PurchaseOwnerConflict(Exception):
    pass


def purchase_key(reference):
    return sha256(reference.encode()).hexdigest()


def account_binding(platform, user_id):
    return purchase_key(str(user_id)) if platform == "android" else str(user_id)


def store_values(status, now):
    retry_at = now + REFRESH
    if status.grants_access and now < status.expires < retry_at:
        retry_at = status.expires
    # Keep expired subscriptions recoverable for a grace window, without polling old records forever.
    if status.expires <= now - timedelta(days=7):
        retry_at = None
    return dict(product=status.product, state=status.state, expires_at=status.expires,
                renews=status.renews, grants_access=status.grants_access, checked_at=now, refresh_at=retry_at)


def verify_purchase(db, user, platform, proof, *, restore=False):
    observed_at = datetime.now(timezone.utc)
    status = read_store(platform, proof if platform != "ios" else "",
                        signed_transaction=proof if platform == "ios" else None)
    expected_account = user.firebase_uid if platform == "razorpay" else account_binding(platform, user.id)
    actual_account = status.account.lower() if status.account and platform != "razorpay" else status.account
    if actual_account and actual_account != expected_account:
        raise PurchaseOwnerConflict("This purchase belongs to a different WealthMate AI account.")
    if not status.grants_access or status.expires <= observed_at:
        raise InvalidPurchase("This purchase does not have active subscription access.")

    key = purchase_key(status.reference)
    linked_key = purchase_key(status.replaced) if status.replaced else None
    keys = sorted({key, linked_key} - {None})
    # Lock per store purchase before assigning ownership. Linked tokens share the same lock order.
    # The lock also covers tokens with no record yet.
    for item in keys:
        db.execute(select(func.pg_advisory_xact_lock(int(item[:15], 16))))
    prior_rows = db.scalars(select(NativeSubscription).where(
        NativeSubscription.platform == platform, NativeSubscription.purchase_key.in_(keys),
    ).order_by(NativeSubscription.purchase_key).with_for_update()).all()
    if any(row.user_id != user.id for row in prior_rows):
        raise PurchaseOwnerConflict("This purchase belongs to a different WealthMate AI account.")
    if not status.account and not prior_rows and not restore:
        raise InvalidPurchase("Restore this purchase from the subscription screen.")
    if any(row.purchase_key == key and row.state == "REPLACED" for row in prior_rows):
        raise InvalidPurchase("This purchase was replaced by a newer subscription.")

    if platform == "android":
        acknowledge_play(status)
    values = store_values(status, observed_at)
    statement = insert(NativeSubscription).values(platform=platform, purchase_key=key, user_id=user.id,
                                                   store_reference=status.reference, **values)
    db.execute(statement.on_conflict_do_update(
        index_elements=["platform", "purchase_key"], set_=values,
        where=NativeSubscription.checked_at <= observed_at,
    ))
    if linked_key and linked_key != key:
        linked = next((row for row in prior_rows if row.purchase_key == linked_key), None)
        retired = dict(state="REPLACED", grants_access=False, renews=False, refresh_at=None, checked_at=observed_at)
        if linked:
            for field, value in retired.items():
                setattr(linked, field, value)
        else:
            db.execute(insert(NativeSubscription).values(
                platform=platform, purchase_key=linked_key, user_id=user.id, store_reference=status.replaced,
                product=status.product, expires_at=status.expires, **retired,
            ))
    db.commit()


def entitlement(db, user_id):
    now = datetime.now(timezone.utc)
    row = db.scalar(select(NativeSubscription).where(
        NativeSubscription.user_id == user_id, NativeSubscription.grants_access.is_(True),
        NativeSubscription.expires_at > now,
        (~NativeSubscription.store_reference.startswith("sandbox:") if os.getenv("APPLE_IAP_SANDBOX") != "1" else True),
    ).order_by(NativeSubscription.renews.desc(), NativeSubscription.expires_at.desc()).limit(1))
    return {
        "plan": PRODUCTS[row.product] if row else None,
        "expires_at": row.expires_at if row else None,
        "will_renew": bool(row and row.renews),
        "state": row.state if row else None,
        "platform": row.platform if row else None,
        "available_stores": enabled_platforms(),
    }


def refresh_subscriptions():
    platform_filter = enabled_platforms()
    if all(razorpay_config()):
        platform_filter.append("razorpay")
    if not platform_filter:
        return
    now = datetime.now(timezone.utc)
    with SessionLocal() as db:
        due = db.execute(select(
            NativeSubscription.platform, NativeSubscription.purchase_key, NativeSubscription.store_reference,
            NativeSubscription.checked_at,
        ).where(
            NativeSubscription.platform.in_(platform_filter), NativeSubscription.refresh_at <= now,
        ).order_by(NativeSubscription.refresh_at).limit(24)).all()

    for platform, key, reference, checked_at in due:
        observed_at = datetime.now(timezone.utc)
        try:
            status = read_store(platform, reference)
            if status.reference != reference:
                raise StoreUnavailable("Subscription reference changed.")
            changes = store_values(status, observed_at)
        except InvalidPurchase:
            if platform in ("android", "razorpay"):
                changes = dict(state="EXPIRED", grants_access=False, renews=False, refresh_at=None, checked_at=observed_at)
            else:
                changes = dict(refresh_at=observed_at + RETRY)
        except StoreUnavailable:
            logger.warning("Subscription refresh unavailable for %s", platform)
            changes = dict(refresh_at=observed_at + RETRY)
        with SessionLocal.begin() as db:
            db.execute(update(NativeSubscription).where(
                NativeSubscription.platform == platform, NativeSubscription.purchase_key == key,
                NativeSubscription.checked_at == checked_at, NativeSubscription.state != "REPLACED",
            ).values(**changes))

