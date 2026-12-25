"""Firebase Admin initialisation from environment credentials only.

Credential sources, in order:
1. ``FIREBASE_SERVICE_ACCOUNT_JSON`` — the whole service-account JSON
   document supplied through the environment / hosting secret store.
2. ``GOOGLE_APPLICATION_CREDENTIALS`` — path to a credential file that
   lives *outside* this repository.
3. Hosting secret file ``/etc/secrets/serviceAccountKey.json``
   (Render secret files mount there; outside the repo).

A credential file inside the repository is never loaded. If no valid
credential is available the process fails closed with a clear error that
never contains any secret value.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import firebase_admin
from firebase_admin import credentials

# backend/ directory (this file is backend/app/core/firebase_init.py)
_REPO_ROOT = Path(__file__).resolve().parents[2]

_REQUIRED_FIELDS = ("type", "project_id", "private_key", "client_email")

_SETUP_HINT = (
    "Set FIREBASE_SERVICE_ACCOUNT_JSON to the Firebase service-account JSON "
    "(via your hosting secret/env store), or set "
    "GOOGLE_APPLICATION_CREDENTIALS to the path of a credential file located "
    "outside the repository. Never commit a service-account key file."
)


class FirebaseConfigError(RuntimeError):
    """Raised when Firebase credentials are missing or invalid.

    Messages are deliberately generic and never include credential values.
    """


def _validate_service_account(data: object) -> dict:
    if not isinstance(data, dict):
        raise FirebaseConfigError(
            "FIREBASE_SERVICE_ACCOUNT_JSON is not a JSON object. " + _SETUP_HINT
        )
    missing = [f for f in _REQUIRED_FIELDS if not data.get(f)]
    if missing or data.get("type") != "service_account":
        raise FirebaseConfigError(
            "FIREBASE_SERVICE_ACCOUNT_JSON is not a valid Firebase "
            "service-account document (missing/invalid fields: "
            + ", ".join(missing or ["type"])
            + "). "
            + _SETUP_HINT
        )
    return data


def _load_credential() -> credentials.Certificate:
    raw_json = os.getenv("FIREBASE_SERVICE_ACCOUNT_JSON", "").strip()
    if raw_json:
        try:
            parsed = json.loads(raw_json)
        except (ValueError, TypeError):
            raise FirebaseConfigError(
                "FIREBASE_SERVICE_ACCOUNT_JSON is not valid JSON. " + _SETUP_HINT
            ) from None
        service_account = _validate_service_account(parsed)
        try:
            return credentials.Certificate(service_account)
        except Exception:
            raise FirebaseConfigError(
                "FIREBASE_SERVICE_ACCOUNT_JSON was rejected by the Firebase "
                "Admin SDK. " + _SETUP_HINT
            ) from None

    cred_path = os.getenv("GOOGLE_APPLICATION_CREDENTIALS", "").strip()
    if cred_path:
        resolved = Path(cred_path).expanduser().resolve()
        if resolved == _REPO_ROOT or _REPO_ROOT in resolved.parents:
            raise FirebaseConfigError(
                "GOOGLE_APPLICATION_CREDENTIALS points inside the repository; "
                "credential files inside the repo are never loaded. "
                + _SETUP_HINT
            )
        if not resolved.is_file():
            raise FirebaseConfigError(
                "GOOGLE_APPLICATION_CREDENTIALS does not point to an existing "
                "file. " + _SETUP_HINT
            )
        try:
            return credentials.Certificate(str(resolved))
        except Exception:
            raise FirebaseConfigError(
                "The credential file referenced by "
                "GOOGLE_APPLICATION_CREDENTIALS was rejected by the Firebase "
                "Admin SDK. " + _SETUP_HINT
            ) from None

    # Render secret files mount at /etc/secrets/<name> (outside repo).
    secret_file = Path("/etc/secrets/serviceAccountKey.json")
    if secret_file.is_file():
        try:
            return credentials.Certificate(str(secret_file))
        except Exception:
            raise FirebaseConfigError(
                "The hosting secret file serviceAccountKey.json was "
                "rejected by the Firebase Admin SDK. " + _SETUP_HINT
            ) from None

    raise FirebaseConfigError(
        "Firebase credentials are not configured. " + _SETUP_HINT
    )


def init_firebase():
    """Initialise the default Firebase Admin app, or fail closed.

    Idempotent: if the default app already exists it is returned as-is.
    Raises :class:`FirebaseConfigError` (without any secret value) when
    credentials are missing or invalid, so callers must not continue
    running without Firebase.
    """
    if firebase_admin._apps:
        return firebase_admin.get_app()
    cred = _load_credential()
    try:
        return firebase_admin.initialize_app(cred)
    except Exception:
        raise FirebaseConfigError(
            "Firebase Admin SDK initialisation failed. " + _SETUP_HINT
        ) from None
