"""Authenticate private API requests with Firebase ID tokens."""

import logging
import os
from datetime import datetime, timezone
from functools import partial
from threading import Lock, local
from typing import Annotated

import firebase_admin
import requests
from cachecontrol import CacheControl
from cachecontrol.cache import DictCache
from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from firebase_admin import auth
from firebase_admin.exceptions import FirebaseError
from google.auth.exceptions import DefaultCredentialsError, GoogleAuthError
from google.auth.transport.requests import Request
from google.oauth2.id_token import verify_firebase_token


logger = logging.getLogger(__name__)
bearer = HTTPBearer(auto_error=False)
initialization_lock = Lock()
certificate_cache = DictCache()
firebase_transport = local()


def firebase_http_request():
    transport = getattr(firebase_transport, "request", None)
    if transport is None:
        # Reuse connections per worker. The shared cache holds public GET responses
        # only, so account lookups still verify revocation for every request.
        session = CacheControl(requests.Session(), cache=certificate_cache)
        transport = Request(session=session)
        firebase_transport.request = transport
    return transport


def firebase_app():
    project = os.getenv("FIREBASE_PROJECT_ID")
    if not project:
        raise RuntimeError("FIREBASE_PROJECT_ID is missing")
    with initialization_lock:
        try:
            return firebase_admin.get_app(name="wealthmate-api")
        except ValueError:
            return firebase_admin.initialize_app(options={"projectId": project}, name="wealthmate-api")


def lookup_firebase_uid(token: str, project: str, api_key: str, auth_error: HTTPException) -> str:
    """Verify the token and its session using Firebase's user-scoped lookup API."""
    unavailable = HTTPException(503, "Authentication unavailable")
    if token.count(".") != 2:
        raise auth_error
    transport = firebase_http_request()
    try:
        claims = verify_firebase_token(token, partial(transport, timeout=5), audience=project)
    except ValueError as error:
        raise auth_error from error
    except (requests.RequestException, GoogleAuthError) as error:
        raise unavailable from error

    uid = claims.get("sub")
    auth_time = claims.get("auth_time")
    if (claims.get("iss") != f"https://securetoken.google.com/{project}"
            or not isinstance(uid, str) or not 0 < len(uid) <= 128
            or type(auth_time) is not int or not 0 < auth_time <= datetime.now(timezone.utc).timestamp()):
        raise auth_error

    try:
        response = transport.session.post(
            "https://identitytoolkit.googleapis.com/v1/accounts:lookup",
            headers={"X-Goog-Api-Key": api_key}, json={"idToken": token},
            timeout=(4, 6), allow_redirects=False,
        )
        payload = response.json()
        if response.status_code in (400, 401):
            reason = payload.get("error", {}).get("message", "").split(":")[0]
            if reason in {"INVALID_ID_TOKEN", "TOKEN_EXPIRED", "USER_NOT_FOUND", "USER_DISABLED", "CREDENTIAL_TOO_OLD_LOGIN_AGAIN"}:
                raise auth_error
        if response.status_code != 200:
            raise unavailable
        users = payload.get("users") or []
        if len(users) != 1 or users[0].get("localId") != uid or users[0].get("disabled", False):
            raise auth_error
        if auth_time < int(users[0].get("validSince", 0)):
            raise auth_error
    except (requests.RequestException, AttributeError, TypeError, ValueError) as error:
        raise unavailable from error
    return uid


def firebase_uid(credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]):
    auth_error = HTTPException(401, "Sign in to continue", headers={"WWW-Authenticate": "Bearer"})
    if credentials is None:
        raise auth_error
    try:
        claims = auth.verify_id_token(credentials.credentials, app=firebase_app(), check_revoked=True)
    except DefaultCredentialsError:
        project, api_key = os.getenv("FIREBASE_PROJECT_ID"), os.getenv("FIREBASE_WEB_API_KEY")
        if project and api_key and not os.getenv("GOOGLE_APPLICATION_CREDENTIALS"):
            return lookup_firebase_uid(credentials.credentials, project, api_key, auth_error)
        logger.warning("Firebase application credentials unavailable")
        raise HTTPException(503, "Authentication unavailable")
    except (auth.CertificateFetchError, GoogleAuthError, RuntimeError):
        logger.warning("Firebase authentication service unavailable", exc_info=True)
        raise HTTPException(503, "Authentication unavailable")
    except (auth.InvalidIdTokenError, auth.UserDisabledError, auth.UserNotFoundError, ValueError):
        raise auth_error
    except FirebaseError:
        logger.warning("Firebase authentication service unavailable", exc_info=True)
        raise HTTPException(503, "Authentication unavailable")
    return claims["uid"]


VerifiedUID = Annotated[str, Depends(firebase_uid)]
