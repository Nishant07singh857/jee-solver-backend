"""Test setup: everything external is mocked.

- Firebase credential env is a fake-but-valid-shaped JSON document.
- ``firebase_admin.initialize_app`` / ``credentials.Certificate`` are
  mocked, so no real key is ever parsed or used.
- ``auth.verify_id_token`` is mocked: only two known test tokens verify.
- Firestore is an in-memory fake.
- LLM calls are mocked per-test where needed; placeholder API keys only.
No test makes a real Firebase/Nemotron/Groq call.
"""

import json
import os
import sys
from pathlib import Path
from unittest import mock

# --- Environment must be set before importing main/app modules. ---
os.environ["FIREBASE_SERVICE_ACCOUNT_JSON"] = json.dumps(
    {
        "type": "service_account",
        "project_id": "test-project",
        "private_key_id": "test-key-id",
        "private_key": "fake-test-private-key-not-a-real-credential",
        "client_email": "test@test-project.iam.gserviceaccount.com",
        "client_id": "1234567890",
        "auth_uri": "https://accounts.google.com/o/oauth2/auth",
        "token_uri": "https://oauth2.googleapis.com/token",
    }
)
os.environ.pop("GOOGLE_APPLICATION_CREDENTIALS", None)
os.environ["NVIDIA_API_KEY"] = "test-placeholder-nvidia-key"
os.environ["GROQ_API_KEY"] = "test-placeholder-groq-key"
os.environ.pop("LLM_RATE_LIMIT_MAX_REQUESTS", None)
os.environ.pop("LLM_RATE_LIMIT_WINDOW_SECONDS", None)

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

import firebase_admin  # noqa: E402
import firebase_admin.auth  # noqa: E402,F401
import firebase_admin.credentials  # noqa: E402,F401
import firebase_admin.firestore  # noqa: E402,F401
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

USER1_TOKEN = "valid-token-user1"
USER2_TOKEN = "valid-token-user2"
_TOKENS = {
    USER1_TOKEN: {"uid": "user1", "email": "user1@example.com"},
    USER2_TOKEN: {"uid": "user2", "email": "user2@example.com"},
}


def fake_verify_id_token(token, check_revoked=False):
    if token in _TOKENS:
        return dict(_TOKENS[token])
    raise ValueError("internal verification detail that must not leak")


# ---------------- In-memory fake Firestore ----------------

class FakeSnapshot:
    def __init__(self, doc_id, data):
        self.id = doc_id
        self._data = data

    @property
    def exists(self):
        return self._data is not None

    def to_dict(self):
        return dict(self._data) if self._data is not None else None


class FakeDocRef:
    def __init__(self, db, collection, doc_id):
        self._db = db
        self._collection = collection
        self.id = doc_id

    def get(self, field_paths=None):
        data = self._db.store.get(self._collection, {}).get(self.id)
        if data is not None and field_paths:
            data = {k: data[k] for k in field_paths if k in data}
        return FakeSnapshot(self.id, dict(data) if data is not None else None)

    def set(self, data, merge=False):
        col = self._db.store.setdefault(self._collection, {})
        # firestore.DELETE_FIELD removes the key on a merge write
        # (real Firestore semantics; the sentinel class name is the
        # stable signal available without importing the SDK here).
        deletes = [
            k for k, v in data.items()
            if str(v).startswith("Sentinel: Value used to delete")
        ]
        clean = {k: v for k, v in data.items() if k not in deletes}
        if merge and self.id in col:
            col[self.id].update(clean)
            for key in deletes:
                col[self.id].pop(key, None)
        else:
            col[self.id] = dict(clean)

    def update(self, data):
        col = self._db.store.setdefault(self._collection, {})
        col.setdefault(self.id, {}).update(data)


class FakeQuery:
    def __init__(self, db, collection, filters=None, order=None,
                 limit_n=None, select_fields=None, cursor_id=None,
                 offset_n=0):
        self._db = db
        self._collection = collection
        self._filters = filters or []
        self._order = order
        self._limit_n = limit_n
        self._select_fields = select_fields
        self._cursor_id = cursor_id
        self._offset_n = offset_n

    def _clone(self, **changes):
        state = {
            "filters": self._filters, "order": self._order,
            "limit_n": self._limit_n,
            "select_fields": self._select_fields,
            "cursor_id": self._cursor_id, "offset_n": self._offset_n,
        }
        state.update(changes)
        return FakeQuery(self._db, self._collection, **state)

    def where(self, field, op, value):
        return self._clone(
            filters=self._filters + [(field, op, value)])

    def order_by(self, field, direction=None):
        return self._clone(order=(field, direction))

    def limit(self, n):
        return self._clone(limit_n=n)

    def offset(self, n):
        return self._clone(offset_n=n)

    def select(self, fields):
        return self._clone(select_fields=list(fields))

    def start_after(self, snapshot):
        # Real SDK also accepts a list of order-field values; for
        # __name__ order that value is a document reference.
        if isinstance(snapshot, (list, tuple)):
            snapshot = snapshot[0]
        return self._clone(cursor_id=snapshot.id)

    def stream(self):
        docs = list(self._db.store.get(self._collection, {}).items())
        for field, op, value in self._filters:
            if op == "==":
                docs = [(i, d) for i, d in docs if d.get(field) == value]
            elif op == "<":
                docs = [(i, d) for i, d in docs
                        if isinstance(d.get(field), (int, float))
                        and d.get(field) < value]
            elif op == ">":
                docs = [(i, d) for i, d in docs
                        if isinstance(d.get(field), (int, float))
                        and d.get(field) > value]
        if self._order:
            field, direction = self._order
            # firestore.Query.DESCENDING == "DESCENDING"
            reverse = str(direction).upper().endswith("DESCENDING")
            if field == "__name__":
                docs.sort(key=lambda item: item[0], reverse=reverse)
            else:
                docs = [(i, d) for i, d in docs if field in d]
                docs.sort(
                    key=lambda item: item[1].get(field, 0),
                    reverse=reverse,
                )
        if self._cursor_id is not None:
            ids = [i for i, _ in docs]
            if self._cursor_id in ids:
                docs = docs[ids.index(self._cursor_id) + 1:]
            else:
                docs = []
        if self._offset_n:
            docs = docs[self._offset_n:]
        if self._limit_n is not None:
            docs = docs[: self._limit_n]
        out = []
        for doc_id, data in docs:
            if self._select_fields is not None:
                data = {
                    k: data[k] for k in self._select_fields if k in data
                }
            out.append(FakeSnapshot(doc_id, dict(data)))
        return out


class FakeCollection(FakeQuery):
    _counter = 0

    def document(self, doc_id=None):
        if doc_id is None:
            FakeCollection._counter += 1
            doc_id = f"auto-{FakeCollection._counter}"
        return FakeDocRef(self._db, self._collection, doc_id)


class FakeBatch:
    def __init__(self, db):
        self._db = db
        self._ops = []

    def set(self, ref, data, merge=False):
        self._ops.append((ref, data, merge))

    def commit(self):
        for ref, data, merge in self._ops:
            ref.set(data, merge=merge)


class FakeTransaction:
    """Minimal stand-in for a Firestore transaction (single-threaded).

    Real Firestore ``Transaction.get(ref)`` returns a *generator* that
    yields one snapshot -- it does NOT return the snapshot itself.
    Returning ``ref.get()`` here hid a live 500 (``'generator' object
    has no attribute 'exists'``) behind green tests, so this fake now
    mirrors the real SDK exactly.
    """

    def get(self, ref):
        yield ref.get()

    def set(self, ref, data, merge=False):
        ref.set(data, merge=merge)

    def update(self, ref, data):
        ref.update(data)


class FakeFirestore:
    def __init__(self):
        self.store = {}

    def transaction(self):
        return FakeTransaction()

    def collection(self, name):
        return FakeCollection(self, name)

    def batch(self):
        return FakeBatch(self)

    def seed(self):
        self.store = {
            "users": {
                "user1": {"jeeCoins": 100, "displayName": "User One", "streak": 3},
                "user2": {"jeeCoins": 50, "displayName": "User Two", "streak": 1},
            },
            "questions": {},
            # Finished battles for server-verified coin awards:
            # user1 beat user2 in battle-win, tied in battle-tie,
            # lost in battle-loss.
            "battles": {
                "battle-win": {
                    "status": "finished",
                    "serverScored": True,
                    "player1": {"uid": "user1", "score": 100, "answered": True},
                    "player2": {"uid": "user2", "score": 40, "answered": True},
                },
                "battle-tie": {
                    "status": "finished",
                    "serverScored": True,
                    "player1": {"uid": "user1", "score": 60, "answered": True},
                    "player2": {"uid": "user2", "score": 60, "answered": True},
                },
                "battle-loss": {
                    "status": "finished",
                    "serverScored": True,
                    "player1": {"uid": "user1", "score": 10, "answered": True},
                    "player2": {"uid": "user2", "score": 90, "answered": True},
                },
            },
            "coinAwards": {},
        }


fake_db = FakeFirestore()
fake_db.seed()

# --- Patch Firebase before importing the app. ---
_patchers = [
    mock.patch.object(
        firebase_admin, "initialize_app", return_value=mock.MagicMock()
    ),
    mock.patch.object(
        firebase_admin.credentials, "Certificate",
        return_value=mock.MagicMock(),
    ),
    mock.patch.object(
        firebase_admin.firestore, "client", lambda: fake_db
    ),
    mock.patch.object(
        firebase_admin.auth, "verify_id_token", fake_verify_id_token
    ),
    # Real @firestore.transactional needs a real transaction object;
    # the fake transaction above just runs the function directly.
    mock.patch.object(
        firebase_admin.firestore,
        "transactional",
        lambda fn: (lambda transaction: fn(transaction)),
    ),
]
for _p in _patchers:
    _p.start()

import main  # noqa: E402
from app.core.cache import reset_cache  # noqa: E402
from app.core.rate_limit import reset_rate_limits  # noqa: E402


@pytest.fixture(autouse=True)
def _reset_state():
    fake_db.seed()
    reset_rate_limits()
    reset_cache()
    main._ready_cache.update({"at": 0.0, "status": 200, "body": None})
    main._ready_hits.clear()
    yield
    reset_rate_limits()
    reset_cache()


@pytest.fixture()
def client():
    return TestClient(main.app, raise_server_exceptions=False)


@pytest.fixture()
def db():
    return fake_db


def auth_header(token):
    return {"Authorization": f"Bearer {token}"}
