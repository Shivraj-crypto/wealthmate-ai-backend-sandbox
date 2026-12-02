"""Authenticated reads for migrated account profiles and bookmarks."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel
from sqlalchemy import select

from .auth import VerifiedUID
from .models import Asset, User, UserAssetBookmark
from .routes import db_dependency_injection as Database


router = APIRouter(prefix="/me")


class AccountProfile(BaseModel):
    display_name: str | None
    email: str | None
    photo_url: str | None
    email_verified: bool


class BookmarkList(BaseModel):
    symbols: list[str]


def account(db: Database, uid: VerifiedUID):
    user = db.scalar(select(User).where(User.firebase_uid == uid, User.is_active.is_(True)))
    if user is None:
        raise HTTPException(404, "Account profile unavailable")
    return user


Account = Annotated[User, Depends(account)]


@router.get("", response_model=AccountProfile)
def get_profile(user: Account, response: Response):
    response.headers["Cache-Control"] = "private, no-store"
    return user


@router.get("/watchlist", response_model=BookmarkList)
def get_watchlist(db: Database, user: Account, response: Response):
    response.headers["Cache-Control"] = "private, no-store"
    symbols = db.scalars(
        select(Asset.public_id)
        .join(UserAssetBookmark, UserAssetBookmark.asset_id == Asset.id)
        .where(UserAssetBookmark.user_id == user.id, Asset.is_listed.is_(True))
        .order_by(UserAssetBookmark.position)
    ).all()
    return {"symbols": symbols}
