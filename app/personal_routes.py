"""Authenticated storage for chats, holdings, and learning data."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from json import dumps
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Path, Response
from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator
from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert

from .account_routes import Account, AccountProfile, AssetID, Database, watchlist_symbols
from .models import Asset, User
from .personal_models import AccountHolding, AccountRecord, ChatUsage
from .services.billing import entitlement

router = APIRouter(prefix="/me", tags=["personal data"])
Collection = Literal["chats", "learning", "notes", "alerts"]
RecordID = Annotated[str, Path(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")]
Amount = Annotated[Decimal, Field(gt=0, max_digits=28, decimal_places=10)]
CHAT_QUOTAS = {"free": (5, 48), "purple": (10, 24)}
MAX_SAVED_CHATS = 20


class RecordContent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    data: dict[str, JsonValue]

    @model_validator(mode="after")
    def bound_payload(self):
        if len(dumps(self.data, ensure_ascii=False).encode("utf-8")) > 2_000_000:
            raise ValueError("Record is too large")
        return self


class HoldingInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    quantity: Amount
    avgPrice: Amount


class TradeInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    symbol: AssetID
    type: Literal["BUY", "SELL"]
    quantity: Amount


def serialize_record(record):
    return {"id": record.record_id, "data": record.data, "createdAt": record.created_at, "updatedAt": record.updated_at}


def record_key(user, collection, record_id):
    return {"user_id": user.id, "collection": collection, "record_id": record_id}


def require_chat_history(db, user):
    if not entitlement(db, user.id)["plan"]:
        raise HTTPException(403, "Upgrade to Purple to keep your chat history.")


@router.get("/records/{collection}")
def list_records(collection: Collection, db: Database, user: Account):
    limit = 1000
    if collection == "chats":
        require_chat_history(db, user)
        limit = MAX_SAVED_CHATS
    rows = db.scalars(select(AccountRecord).where(
        AccountRecord.user_id == user.id, AccountRecord.collection == collection,
    ).order_by(AccountRecord.updated_at.desc(), AccountRecord.record_id).limit(limit))
    return [serialize_record(record) for record in rows]


@router.get("/records/{collection}/{record_id}")
def get_record(collection: Collection, record_id: RecordID, db: Database, user: Account):
    if collection == "chats":
        require_chat_history(db, user)
    row = db.get(AccountRecord, record_key(user, collection, record_id))
    return serialize_record(row) if row is not None else None


def write_record(db, user, collection, record_id, data, *, merge):
    key = record_key(user, collection, record_id)
    if collection == "chats":
        lock_user(db, user)
        require_chat_history(db, user)
        existing_id = db.scalar(select(AccountRecord.record_id).filter_by(**key))
        if existing_id is None:
            saved_count = db.scalar(select(func.count()).select_from(AccountRecord).where(
                AccountRecord.user_id == user.id, AccountRecord.collection == collection,
            ))
            if saved_count >= MAX_SAVED_CHATS:
                raise HTTPException(409, f"You can save up to {MAX_SAVED_CHATS} chats. Delete one to make room.")
    now = datetime.now(timezone.utc)
    statement = insert(AccountRecord).values(**key, data=data, updated_at=now)
    if merge:
        updated_data = AccountRecord.data.op("||")(statement.excluded.data)
    else:
        updated_data = statement.excluded.data
    row = db.scalars(statement.on_conflict_do_update(
        index_elements=["user_id", "collection", "record_id"],
        set_={"data": updated_data, "updated_at": now},
    ).returning(AccountRecord)).one()
    payload = serialize_record(row)
    db.commit()
    return payload


@router.put("/records/{collection}/{record_id}")
def put_record(collection: Collection, record_id: RecordID, payload: RecordContent, db: Database, user: Account):
    return write_record(db, user, collection, record_id, payload.data, merge=False)


@router.patch("/records/{collection}/{record_id}")
def patch_record(collection: Collection, record_id: RecordID, payload: RecordContent, db: Database, user: Account):
    return write_record(db, user, collection, record_id, payload.data, merge=True)


@router.delete("/records/{collection}/{record_id}", status_code=204)
def remove_record(collection: Collection, record_id: RecordID, db: Database, user: Account):
    if collection == "chats":
        lock_user(db, user)
    db.execute(delete(AccountRecord).filter_by(**record_key(user, collection, record_id)))
    db.commit()
    return Response(status_code=204)


@router.delete("/records/{collection}", status_code=204)
def clear_records(collection: Collection, db: Database, user: Account):
    if collection != "chats":
        raise HTTPException(405, "This collection cannot be cleared")
    lock_user(db, user)
    db.execute(delete(AccountRecord).filter_by(user_id=user.id, collection=collection))
    db.commit()
    return Response(status_code=204)


def holding_asset(db, symbol):
    asset = db.scalar(select(Asset).where(Asset.public_id == symbol, Asset.is_listed.is_(True)))
    if asset is None:
        raise HTTPException(404, "Asset unavailable")
    return asset


def holdings_for_user(db, user):
    rows = db.execute(
        select(Asset.public_id, AccountHolding.quantity, AccountHolding.avg_price, AccountHolding.currency)
        .join_from(AccountHolding, Asset, AccountHolding.asset_id == Asset.id)
        .where(AccountHolding.user_id == user.id).order_by(Asset.public_id)
    )
    return {symbol: {"quantity": float(quantity), "avgPrice": float(avg_price), "currency": currency}
            for symbol, quantity, avg_price, currency in rows}


@router.get("/holdings")
def list_holdings(db: Database, user: Account):
    return holdings_for_user(db, user)


def lock_user(db, user):
    db.execute(select(User.id).where(User.id == user.id).with_for_update()).scalar_one()


@router.get("/bootstrap")
def account_bootstrap(db: Database, user: Account, response: Response):
    response.headers["Cache-Control"] = "private, no-store"
    return {
        "profile": AccountProfile.model_validate(user, from_attributes=True),
        "watchlist": watchlist_symbols(db, user),
        "holdings": holdings_for_user(db, user),
        "subscription": entitlement(db, user.id),
        "learningProgress": get_record("learning", "progress", db, user),
    }


@router.put("/holdings/{symbol}")
def set_holding(symbol: AssetID, payload: HoldingInput, db: Database, user: Account):
    asset = holding_asset(db, symbol)
    lock_user(db, user)
    values = {"quantity": payload.quantity, "avg_price": payload.avgPrice, "currency": asset.currency}
    db.execute(insert(AccountHolding).values(user_id=user.id, asset_id=asset.id, **values)
               .on_conflict_do_update(index_elements=["user_id", "asset_id"], set_=values))
    db.commit()
    return {"quantity": float(payload.quantity), "avgPrice": float(payload.avgPrice), "currency": asset.currency}


@router.delete("/holdings/{symbol}", status_code=204)
def remove_holding(symbol: AssetID, db: Database, user: Account):
    asset_id = db.scalar(select(Asset.id).where(Asset.public_id == symbol))
    if asset_id is not None:
        lock_user(db, user)
        db.execute(delete(AccountHolding).filter_by(user_id=user.id, asset_id=asset_id))
        db.commit()
    return Response(status_code=204)


@router.post("/portfolio/trades")
def record_trade(payload: TradeInput, db: Database, user: Account):
    asset = holding_asset(db, payload.symbol)
    if asset.currency != "USD" or asset.current_price is None or asset.current_price <= 0:
        raise HTTPException(422, "A stored USD quote is required for chat portfolio updates")
    lock_user(db, user)
    holding = db.get(AccountHolding, (user.id, asset.id))
    prior_quantity = holding.quantity if holding else Decimal(0)
    price = asset.current_price
    if payload.type == "BUY":
        quantity = prior_quantity + payload.quantity
        avg_price = ((prior_quantity * holding.avg_price if holding else 0) + payload.quantity * price) / quantity
        if holding:
            holding.quantity, holding.avg_price = quantity, avg_price
        else:
            db.add(AccountHolding(user_id=user.id, asset_id=asset.id, quantity=quantity, avg_price=avg_price, currency=asset.currency))
    else:
        if not holding or payload.quantity > prior_quantity:
            raise HTTPException(422, "The portfolio does not have enough units")
        quantity = prior_quantity - payload.quantity
        avg_price = holding.avg_price
        if quantity == 0:
            db.delete(holding)
        else:
            holding.quantity = quantity
    db.commit()
    return {
        "success": True, "symbol": payload.symbol, "type": payload.type, "quantity": float(payload.quantity),
        "price": float(price), "newTotalQuantity": float(quantity), "newAvgPrice": float(avg_price),
        "removedFromPortfolio": quantity == 0,
    }


def usage_snapshot(db, user, *, consume=False):
    if consume:
        lock_user(db, user)
    plan = "purple" if entitlement(db, user.id)["plan"] else "free"
    limit, window_hours = CHAT_QUOTAS[plan]
    window = timedelta(hours=window_hours)
    now = datetime.now(timezone.utc)
    row = db.get(ChatUsage, user.id)
    count = row.count if row and now < row.window_start + window else 0
    start = row.window_start if count else now
    allowed = count < limit
    if consume and allowed:
        count += 1
        if row is None:
            db.add(ChatUsage(user_id=user.id, window_start=start, count=count))
        else:
            row.window_start, row.count = start, count
        db.commit()
    return {"allowed": allowed, "plan": plan, "limit": limit, "windowHours": window_hours,
            "remainingMessages": max(limit - count, 0),
            "remainingMs": max(int((start + window - now).total_seconds() * 1000), 0)}


@router.get("/chat-usage")
def read_usage(db: Database, user: Account, response: Response):
    response.headers["Cache-Control"] = "private, no-store"
    return usage_snapshot(db, user)


@router.post("/chat-usage")
def check_legacy_usage(db: Database, user: Account):
    # Older apps check before sending. Generation now consumes the message itself.
    usage = usage_snapshot(db, user)
    return {**usage, "remainingMessages": usage["remainingMessages"] - int(usage["allowed"])}
