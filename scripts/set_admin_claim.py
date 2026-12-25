#!/usr/bin/env python3
"""Owner-run: grant or remove the ``admin`` custom claim.

The admin panel API (``/api/v1/admin/*``) and ``/api/v1/metrics``
accept either this claim (exactly ``admin: true`` on the verified ID
token) or a uid listed in ``ADMIN_ALLOWED_UIDS`` /
``METRICS_ALLOWED_UIDS``. This script is how the claim gets set --
there is deliberately no API route for it, so a compromised student
account can never promote itself.

Safety:
- Credentials come from the environment exactly like the API
  (``FIREBASE_SERVICE_ACCOUNT_JSON`` or
  ``GOOGLE_APPLICATION_CREDENTIALS`` pointing outside the repo).
  No credential value is ever printed.
- Existing custom claims are preserved: granting merges
  ``admin: true`` into them, removing deletes only the ``admin``
  key. Other claims are never wiped.
- The claim lands in the user's ID token on their next token
  refresh (re-login, or within ~1h). Pass ``--revoke-sessions`` to
  also revoke their refresh tokens so every device must sign in
  again and picks the change up immediately.

Usage (from the backend repo root, with the venv active):
    python scripts/set_admin_claim.py --email owner@example.com
    python scripts/set_admin_claim.py --uid <firebase-uid>
    python scripts/set_admin_claim.py --uid <firebase-uid> --remove
    python scripts/set_admin_claim.py --email owner@example.com \\
        --revoke-sessions
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def set_admin_claim(auth_module, uid: str, grant: bool) -> dict:
    """Merge/remove the admin claim for ``uid``; return new claims.

    Split from main() so tests can drive it with a fake auth module.
    """
    user = auth_module.get_user(uid)
    claims = dict(getattr(user, "custom_claims", None) or {})
    if grant:
        claims["admin"] = True
    else:
        claims.pop("admin", None)
    auth_module.set_custom_user_claims(uid, claims)
    return claims


def resolve_uid(auth_module, uid: str | None, email: str | None) -> str:
    if uid:
        return uid
    return auth_module.get_user_by_email(email).uid


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--uid", help="Firebase uid of the account")
    target.add_argument("--email", help="email of the account")
    parser.add_argument(
        "--remove", action="store_true",
        help="remove the admin claim instead of granting it",
    )
    parser.add_argument(
        "--revoke-sessions", action="store_true",
        help="also revoke refresh tokens (forces re-login everywhere, "
             "so the claim change applies immediately)",
    )
    args = parser.parse_args()

    # Imported here so --help / tests never need Firebase configured.
    from dotenv import load_dotenv
    from firebase_admin import auth as firebase_auth

    from app.core.firebase_init import init_firebase

    load_dotenv()
    init_firebase()  # fail-closed on missing/invalid env credentials

    try:
        uid = resolve_uid(firebase_auth, args.uid, args.email)
    except Exception:
        # No account detail beyond what the owner typed themselves.
        print("No Firebase user found for that uid/email.",
              file=sys.stderr)
        return 1

    grant = not args.remove
    set_admin_claim(firebase_auth, uid, grant)
    action = "granted admin claim to" if grant else \
        "removed admin claim from"
    print(f"{action} uid {uid}.")
    if args.revoke_sessions:
        firebase_auth.revoke_refresh_tokens(uid)
        print("Refresh tokens revoked: the user must sign in again, "
              "and the new token carries the updated claim.")
    else:
        print("Takes effect on the user's next token refresh "
              "(re-login, or within about an hour).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
