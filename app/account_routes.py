"""Account profiles and bookmarks scoped to the verified Firebase identity."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert

from .auth import VerifiedUID
from .models import Asset, User, UserAssetBookmark
from .routes import db_dependency_injection as Database

router = APIRouter(prefix="/me", tags=["account"])

AssetID = Annotated[str, StringConstraints(strip_whitespace=True, to_upper=True, min_length=1, max_length=160)]


class AccountProfile(BaseModel):
    display_name: str | None
    email: str | None
    photo_url: str | None
    email_verified: bool


class ProfileUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    display_name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=150)]


class BookmarkList(BaseModel):
    model_config = ConfigDict(extra="forbid")
    symbols: list[AssetID] = Field(max_length=1000)


def account(db: Database, uid: VerifiedUID):
    user = db.scalar(select(User).where(User.firebase_uid == uid))
    if user is None:
        db.execute(insert(User).values(firebase_uid=uid).on_conflict_do_nothing(index_elements=["firebase_uid"]))
        db.commit()
        user = db.scalar(select(User).where(User.firebase_uid == uid))
    if user is None or not user.is_active:
        raise HTTPException(403, "Account unavailable")
    return user


Account = Annotated[User, Depends(account)]


@router.get("", response_model=AccountProfile)
def get_profile(user: Account, response: Response):
    response.headers["Cache-Control"] = "private, no-store"
    return user


@router.patch("", response_model=AccountProfile)
def update_profile(payload: ProfileUpdate, db: Database, user: Account, response: Response):
    user.display_name = payload.display_name
    db.commit()
    response.headers["Cache-Control"] = "private, no-store"
    return user


def watchlist_symbols(db, user):
    return db.scalars(
        select(Asset.public_id)
        .join(UserAssetBookmark, UserAssetBookmark.asset_id == Asset.id)
        .where(UserAssetBookmark.user_id == user.id, Asset.is_listed.is_(True))
        .order_by(UserAssetBookmark.position)
    ).all()


@router.get("/watchlist", response_model=BookmarkList)
def get_watchlist(db: Database, user: Account, response: Response):
    response.headers["Cache-Control"] = "private, no-store"
    return {"symbols": watchlist_symbols(db, user)}


@router.put("/watchlist", response_model=BookmarkList)
def replace_watchlist(payload: BookmarkList, db: Database, user: Account, response: Response):
    symbols = list(dict.fromkeys(payload.symbols))
    assets = dict(db.execute(
        select(Asset.public_id, Asset.id).where(Asset.public_id.in_(symbols), Asset.is_listed.is_(True))
    ).all())
    if any(symbol not in assets for symbol in symbols):
        raise HTTPException(422, "The watchlist contains a symbol outside the catalog.")
    db.execute(select(User.id).where(User.id == user.id).with_for_update()).scalar_one()
    db.execute(delete(UserAssetBookmark).where(UserAssetBookmark.user_id == user.id))
    if symbols:
        db.execute(insert(UserAssetBookmark), [
            {"user_id": user.id, "asset_id": assets[symbol], "position": position}
            for position, symbol in enumerate(symbols)
        ])
    db.commit()
    response.headers["Cache-Control"] = "private, no-store"
    return {"symbols": symbols}


class BookmarkUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    saved: bool


@router.put("/watchlist/{symbol}", status_code=204)
def update_bookmark(symbol: AssetID, payload: BookmarkUpdate, db: Database, user: Account):
    asset = db.scalar(select(Asset).where(Asset.public_id == symbol))
    if asset is None or (payload.saved and not asset.is_listed):
        if not payload.saved:
            return Response(status_code=204)
        raise HTTPException(404, "Asset unavailable")
    db.execute(select(User.id).where(User.id == user.id).with_for_update()).scalar_one()
    key = (user.id, asset.id)
    current = db.get(UserAssetBookmark, key)
    if payload.saved and current is None:
        total, position = db.execute(select(func.count(), func.max(UserAssetBookmark.position))
                                     .where(UserAssetBookmark.user_id == user.id)).one()
        if total >= 1000:
            raise HTTPException(409, "Watchlist is full")
        db.add(UserAssetBookmark(user_id=user.id, asset_id=asset.id, position=0 if position is None else position + 1))
    elif not payload.saved and current is not None:
        db.delete(current)
    db.commit()
    return Response(status_code=204)
