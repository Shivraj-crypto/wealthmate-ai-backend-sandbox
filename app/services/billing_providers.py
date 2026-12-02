"""Verify native subscriptions against the issuing store."""

from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache
import os
from pathlib import Path
from urllib.parse import quote

import google.auth
import requests
from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import AuthorizedSession
from google.oauth2.service_account import Credentials


PRODUCTS = {f"com.wmv4.premium.{plan}": plan for plan in ("monthly", "yearly")}
PLAY_SCOPE = "https://www.googleapis.com/auth/androidpublisher"
PLAY_ACCESS = {"ACTIVE", "IN_GRACE_PERIOD", "CANCELED"}


class StoreUnavailable(Exception):
    pass


class InvalidPurchase(Exception):
    pass


@dataclass(frozen=True)
class PurchaseStatus:
    reference: str
    product: str
    state: str
    expires: datetime
    renews: bool
    grants_access: bool
    account: str | None = None
    replaced: str | None = None
    needs_ack: bool = False


def apple_config():
    return tuple(os.getenv(key, "") for key in (
        "APPLE_IAP_KEY_FILE", "APPLE_IAP_KEY_ID", "APPLE_IAP_ISSUER_ID",
        "APPLE_IAP_BUNDLE_ID", "APPLE_IAP_APP_ID", "APPLE_IAP_ROOT_CERTIFICATES",
    ))


def enabled_platforms():
    stores = []
    if os.getenv("PLAY_BILLING_ENABLED") == "1":
        stores.append("android")
    if all(apple_config()):
        stores.append("ios")
    return stores


@lru_cache(maxsize=2)
def play_credentials(path):
    if path:
        return Credentials.from_service_account_file(path, scopes=[PLAY_SCOPE])
    return google.auth.default(scopes=[PLAY_SCOPE])[0]


def play_request(method, path):
    package = quote(os.getenv("PLAY_BILLING_PACKAGE", "com.wmv4"), safe="")
    try:
        credentials = play_credentials(os.getenv("PLAY_BILLING_CREDENTIALS_FILE"))
        with AuthorizedSession(credentials) as session:
            result = session.request(method, f"https://androidpublisher.googleapis.com/androidpublisher/v3/applications/{package}/{path}",
                                     json={} if method == "POST" else None, timeout=(4, 8), allow_redirects=False)
        if method == "GET" and result.status_code in (400, 404, 410):
            raise InvalidPurchase("Google Play could not find this purchase.")
        if result.status_code != 200 and not (method == "POST" and result.status_code == 204):
            raise StoreUnavailable("Google Play verification is temporarily unavailable.")
        return result.json() if method == "GET" else None
    except (OSError, ValueError, GoogleAuthError, requests.RequestException):
        raise StoreUnavailable("Google Play verification is temporarily unavailable.") from None


def lookup_play(token):
    response = play_request("GET", f"purchases/subscriptionsv2/tokens/{quote(token, safe='')}")
    try:
        state = response["subscriptionState"].removeprefix("SUBSCRIPTION_STATE_")
        lines = [(datetime.fromisoformat(item["expiryTime"]), item)
                 for item in response["lineItems"] if item.get("productId") in PRODUCTS and item.get("expiryTime")]
        if not lines:
            raise InvalidPurchase("This purchase has no completed WealthMate AI subscription.")
        expires, item = max(lines, key=lambda line: line[0])
        identity = response.get("externalAccountIdentifiers", {}).get("obfuscatedExternalAccountId")
        return PurchaseStatus(
            token, item["productId"], state, expires, item.get("autoRenewingPlan", {}).get("autoRenewEnabled", False),
            state in PLAY_ACCESS, identity, response.get("linkedPurchaseToken"),
            response.get("acknowledgementState") == "ACKNOWLEDGEMENT_STATE_PENDING",
        )
    except (KeyError, AttributeError, TypeError, ValueError):
        raise StoreUnavailable("Google Play returned an incomplete subscription response.") from None


def acknowledge_play(status):
    if status.needs_ack:
        path = f"purchases/subscriptions/{status.product}/tokens/{quote(status.reference, safe='')}:acknowledge"
        try:
            play_request("POST", path)
        except StoreUnavailable:
            if lookup_play(status.reference).needs_ack:
                raise


@lru_cache(maxsize=4)
def apple_client(config, sandbox):
    from appstoreserverlibrary.api_client import AppStoreServerAPIClient
    from appstoreserverlibrary.models.Environment import Environment
    from appstoreserverlibrary.signed_data_verifier import SignedDataVerifier

    key_file, key_id, issuer, bundle, app_id, roots = config
    environment = Environment.SANDBOX if sandbox else Environment.PRODUCTION
    certificates = [Path(path.strip()).read_bytes() for path in roots.split(",") if path.strip()]
    if not certificates:
        raise ValueError("Apple root certificates are required")
    return (
        AppStoreServerAPIClient(Path(key_file).read_bytes(), key_id, issuer, bundle, environment),
        SignedDataVerifier(certificates, True, environment, bundle, int(app_id)),
    )


def apple_lookup(reference, *, signed_transaction=None):
    try:
        from appstoreserverlibrary.api_client import APIException
        from appstoreserverlibrary.signed_data_verifier import VerificationException
    except ImportError:
        raise StoreUnavailable("App Store verification is unavailable.") from None

    sandbox = reference.startswith("sandbox:") or os.getenv("APPLE_IAP_SANDBOX") == "1"
    try:
        client, verifier = apple_client(apple_config(), sandbox)
    except (OSError, ValueError, ImportError):
        raise StoreUnavailable("App Store verification is unavailable.") from None

    try:
        if signed_transaction:
            proof = verifier.verify_and_decode_signed_transaction(signed_transaction)
            if proof.productId not in PRODUCTS or not proof.originalTransactionId:
                raise InvalidPurchase("The purchase is outside the WealthMate AI subscription catalog.")
            transaction = proof.originalTransactionId
        else:
            transaction = reference.removeprefix("sandbox:")
        data = client.get_all_subscription_statuses(transaction)
        for group in data.data or []:
            for item in group.lastTransactions or []:
                if item.originalTransactionId != transaction:
                    continue
                purchase = verifier.verify_and_decode_signed_transaction(item.signedTransactionInfo)
                if purchase.productId not in PRODUCTS or not purchase.expiresDate:
                    continue
                renewal = verifier.verify_and_decode_renewal_info(item.signedRenewalInfo) if item.signedRenewalInfo else None
                raw_state = item.rawStatus
                grace_expiry = renewal.gracePeriodExpiresDate if renewal and raw_state == 4 else None
                expires = datetime.fromtimestamp(max(purchase.expiresDate, grace_expiry or 0) / 1000, timezone.utc)
                state = {1: "ACTIVE", 2: "EXPIRED", 3: "BILLING_RETRY", 4: "IN_GRACE_PERIOD", 5: "REVOKED"}.get(raw_state, "UNKNOWN")
                renews = bool(renewal and renewal.rawAutoRenewStatus == 1)
                if state == "ACTIVE" and not renews:
                    state = "CANCELED"
                return PurchaseStatus(
                    f"sandbox:{transaction}" if sandbox else transaction, purchase.productId, state, expires, renews,
                    raw_state in (1, 4) and not purchase.revocationDate,
                    str(purchase.appAccountToken) if purchase.appAccountToken else None,
                )
    except APIException as error:
        if error.http_status_code in (400, 404):
            raise InvalidPurchase("The App Store could not find this subscription.") from None
        raise StoreUnavailable("App Store verification is temporarily unavailable.") from None
    except VerificationException as error:
        if getattr(getattr(error, "status", None), "name", None) == "RETRYABLE_VERIFICATION_FAILURE":
            raise StoreUnavailable("App Store verification is temporarily unavailable.") from None
        raise InvalidPurchase("The App Store purchase signature could not be verified.") from None
    except (requests.RequestException, ValueError, AttributeError, TypeError, OverflowError):
        raise StoreUnavailable("App Store verification is temporarily unavailable.") from None
    raise InvalidPurchase("The App Store could not find a WealthMate AI subscription.")


def razorpay_config():
    return tuple(os.getenv(key, "") for key in (
        "RAZORPAY_KEY_ID", "RAZORPAY_KEY_SECRET", "RAZORPAY_MONTHLY_PLAN_ID", "RAZORPAY_YEARLY_PLAN_ID",
    ))


def lookup_razorpay(reference):
    key_id, key_secret, monthly, yearly = razorpay_config()
    if not key_id.startswith("rzp_live_") or not all((key_secret, monthly, yearly)) or monthly == yearly:
        raise StoreUnavailable("Legacy Razorpay billing is unavailable.")
    try:
        response = requests.get(f"https://api.razorpay.com/v1/subscriptions/{quote(reference, safe='')}",
                                auth=(key_id, key_secret), timeout=(4, 8), allow_redirects=False)
        if response.status_code in (400, 404):
            raise InvalidPurchase("Razorpay could not find this subscription.")
        if not response.ok:
            raise StoreUnavailable("Razorpay verification is temporarily unavailable.")
        data = response.json()
        plan = {monthly: "monthly", yearly: "yearly"}.get(data.get("plan_id"))
        if not plan or data.get("id") != reference:
            raise InvalidPurchase("The Razorpay subscription is outside the WealthMate AI catalog.")
        state = data["status"].upper()
        expires = datetime.fromtimestamp(data.get("current_end") or 0, timezone.utc)
        scheduled_cancel = data.get("schedule_change_at") == "cycle_end" and data.get("has_scheduled_changes")
        renews = state == "ACTIVE" and not scheduled_cancel
        notes = data.get("notes")
        uid = notes.get("uid") if isinstance(notes, dict) else None
        return PurchaseStatus(reference, f"com.wmv4.premium.{plan}", state, expires, renews,
                              state in ("ACTIVE", "CANCELLED", "COMPLETED") and data.get("paid_count", 0) > 0, uid)
    except (requests.RequestException, ValueError, AttributeError, KeyError, TypeError, OverflowError):
        raise StoreUnavailable("Razorpay verification is temporarily unavailable.") from None


def read_store(platform, reference, *, signed_transaction=None):
    if platform == "razorpay":
        return lookup_razorpay(reference)
    if platform not in enabled_platforms():
        raise StoreUnavailable("Subscription verification is unavailable for this store.")
    if platform == "android":
        return lookup_play(reference)
    return apple_lookup(reference, signed_transaction=signed_transaction)

