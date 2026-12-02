"""Authenticated subscription status, checkout binding, and native purchase restore."""

from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel, ConfigDict, StringConstraints

from .account_routes import Account, Database
from .services.billing import PurchaseOwnerConflict, account_binding, entitlement, verify_purchase
from .services.billing_providers import InvalidPurchase, StoreUnavailable, apple_client, apple_config, enabled_platforms, play_credentials

import os


router = APIRouter(prefix="/me/subscription", tags=["billing"])
Platform = Literal["android", "ios"]


class PurchaseProof(BaseModel):
    model_config = ConfigDict(extra="forbid")
    platform: Platform
    restore: bool = False
    proof: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=24000)]


@router.get("")
def subscription(db: Database, user: Account, response: Response):
    response.headers["Cache-Control"] = "private, no-store"
    return entitlement(db, user.id)


@router.get("/checkout/{platform}")
def checkout(platform: Platform, user: Account, response: Response):
    response.headers["Cache-Control"] = "private, no-store"
    if platform not in enabled_platforms():
        raise HTTPException(503, "Purchases are unavailable for this store.")
    try:
        if platform == "android":
            play_credentials(os.getenv("PLAY_BILLING_CREDENTIALS_FILE"))
        else:
            apple_client(apple_config(), os.getenv("APPLE_IAP_SANDBOX") == "1")
    except Exception:
        # Provider configuration can contain private key paths. Return a generic message.
        raise HTTPException(503, "Purchase verification is temporarily unavailable.") from None
    return {"account_token": account_binding(platform, user.id)}


@router.post("/verify")
def verify(payload: PurchaseProof, db: Database, user: Account, response: Response):
    response.headers["Cache-Control"] = "private, no-store"
    try:
        verify_purchase(db, user, payload.platform, payload.proof, restore=payload.restore)
    except InvalidPurchase as error:
        raise HTTPException(422, str(error)) from None
    except PurchaseOwnerConflict as error:
        raise HTTPException(409, str(error)) from None
    except StoreUnavailable as error:
        raise HTTPException(503, str(error)) from None
    return entitlement(db, user.id)

