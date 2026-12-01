"""Authenticate private API requests with Firebase ID tokens."""

import logging
import os
from threading import Lock
from typing import Annotated

import firebase_admin
from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from firebase_admin import auth
from firebase_admin.exceptions import FirebaseError
from google.auth.exceptions import GoogleAuthError


logger = logging.getLogger(__name__)
bearer = HTTPBearer(auto_error=False)
initialization_lock = Lock()


def firebase_app():
    project = os.getenv("FIREBASE_PROJECT_ID")
    if not project:
        raise RuntimeError("FIREBASE_PROJECT_ID is missing")
    with initialization_lock:
        try:
            return firebase_admin.get_app(name="wealthmate-api")
        except ValueError:
            return firebase_admin.initialize_app(options={"projectId": project}, name="wealthmate-api")


def firebase_uid(credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]):
    auth_error = HTTPException(401, "Sign in to continue", headers={"WWW-Authenticate": "Bearer"})
    if credentials is None:
        raise auth_error
    try:
        claims = auth.verify_id_token(credentials.credentials, app=firebase_app(), check_revoked=True)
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
