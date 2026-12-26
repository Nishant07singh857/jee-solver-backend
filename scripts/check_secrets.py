#!/usr/bin/env python3
"""Stdlib-only secret-pattern scanner (leak audit F5).

Layers of defence, in order of strength: GitHub push protection
(owner setting) > this scanner in the test suite (CI, every run)
> the .githooks/pre-commit hook (early local feedback) >
.gitignore filename patterns. This script is the shared engine
for the test-suite guard and the hook; it needs no dependency
and no workflow file.

Usage:
    python scripts/check_secrets.py            # scan the repo tree
    python scripts/check_secrets.py FILE...    # scan named files
                                               # (pre-commit: staged)

Findings print ONLY ``path:line: rule-id`` -- never the matched
value. Exit code 1 when anything is found.

Allowlist policy: exact path + exact rule id, for synthetic test
fixtures only. Never a directory blanket (``tests/**``): a real
key dropped into the test folder tomorrow must still trip this.
"""

from __future__ import annotations

import fnmatch
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

# Pattern fragments are concatenated so this file does not match
# its own rules when the tree scan reaches it.
_RULES = [
    (
        "pem-private-key",
        re.compile(
            r"-----BEGIN (?:RSA |EC |OPENSSH |PGP |DSA )?"
            + "PRIVATE" + r" KEY-----"
        ),
    ),
    (
        "gcp-service-account",
        re.compile(r'"type"\s*:\s*"' + "service" + r'_account"'),
    ),
    (
        "gcp-private-key-field",
        re.compile(r'"private' + r'_key"\s*:\s*"[^"]{16,}"'),
    ),
    ("aws-access-key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    (
        "github-token",
        re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}"
                   r"|github_pat_[A-Za-z0-9_]{40,})\b"),
    ),
    ("google-api-key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("groq-api-key", re.compile(r"\bgsk_[A-Za-z0-9]{24,}\b")),
    ("nvidia-api-key", re.compile(r"\bnvapi-[A-Za-z0-9_-]{24,}\b")),
    (
        "openai-style-key",
        re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{32,}\b"),
    ),
    ("slack-token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
    ("stripe-live-key", re.compile(r"\b[sr]k_live_[A-Za-z0-9]{16,}\b")),
    ("razorpay-key", re.compile(r"\brzp_(?:live|test)_[A-Za-z0-9]{10,}\b")),
    (
        "jwt",
        re.compile(
            r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"
            r"\.[A-Za-z0-9_-]{10,}\b"
        ),
    ),
    (
        "url-embedded-credentials",
        re.compile(r"://[^\s/:@]+:[^\s/@]{4,}@"),
    ),
    (
        "bearer-literal",
        re.compile(r"Bearer\s+[A-Za-z0-9._-]{24,}"),
    ),
    (
        "secret-assignment",
        re.compile(
            r"(?i)\b[A-Z0-9_]*(?:API_KEY|SECRET|PASSWORD|TOKEN"
            r"|PRIVATE_KEY)\b\s*[:=]\s*[\"'][^\"'\s]{12,}[\"']"
        ),
    ),
]

# Synthetic fixtures that intentionally carry secret-shaped
# markers (leak audit F3). Exact path + rule only.
ALLOWLIST = {
    "tests/conftest.py": {
        "gcp-service-account",
        "gcp-private-key-field",
        "secret-assignment",
    },
    "tests/test_button_endpoint_fixes.py": {"secret-assignment"},
    "tests/test_p1_security.py": {"secret-assignment"},
    "tests/test_p2_migration_ratelimit.py": {"secret-assignment"},
}

# Credential filenames that must never be in the tree / staged,
# whatever their content (mirrors .gitignore/.dockerignore).
_CREDENTIAL_FILENAMES = (
    "serviceAccountKey.json",
    "*serviceAccount*.json",
    "*firebase-adminsdk*.json",
    "*service-account*.json",
    "credentials*.json",
    "*.pem",
    "*.key",
    "*.p12",
    "*.pfx",
    "*.ppk",
    "id_rsa*",
    "id_ed25519*",
)

_SKIP_DIRS = {
    ".git", "__pycache__", "node_modules", ".next", "venv",
    ".venv", ".pytest_cache", "htmlcov", "faiss_index",
    "knowledge_base",
}
_SKIP_SUFFIXES = {
    ".pyc", ".pyo", ".pdf", ".png", ".jpg", ".jpeg", ".gif",
    ".webp", ".ico", ".woff", ".woff2", ".zip", ".gz", ".mp3",
    ".mp4", ".lock",
}
_MAX_FILE_BYTES = 2_000_000


def _is_credential_filename(name: str) -> bool:
    return any(
        fnmatch.fnmatch(name, pattern)
        for pattern in _CREDENTIAL_FILENAMES
    )


def _rel(path: Path) -> str:
    try:
        return path.resolve().relative_to(REPO_ROOT).as_posix()
    except ValueError:
        return path.as_posix()


def scan_file(path: Path) -> list[tuple[str, int, str]]:
    """(relative path, line, rule id) findings for one file."""
    rel = _rel(path)
    findings: list[tuple[str, int, str]] = []
    if _is_credential_filename(path.name):
        findings.append((rel, 0, "credential-filename"))
    if path.suffix.lower() in _SKIP_SUFFIXES:
        return findings
    try:
        if path.stat().st_size > _MAX_FILE_BYTES:
            return findings
        text = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return findings
    allowed = ALLOWLIST.get(rel, set())
    for lineno, line in enumerate(text.splitlines(), start=1):
        for rule_id, pattern in _RULES:
            if rule_id in allowed:
                continue
            if pattern.search(line):
                findings.append((rel, lineno, rule_id))
    return findings


def scan_tree(root: Path = REPO_ROOT) -> list[tuple[str, int, str]]:
    findings: list[tuple[str, int, str]] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        parts = set(path.relative_to(root).parts)
        if parts & _SKIP_DIRS:
            continue
        # Local env files are gitignored and legitimately hold
        # secrets on a dev machine; the committed template
        # (.env.example) IS scanned. A staged .env is caught by
        # the explicit-path mode below.
        if path.name == ".env" or (
            path.name.startswith(".env.")
            and path.name != ".env.example"
        ):
            continue
        findings.extend(scan_file(path))
    return findings


def main(argv: list[str]) -> int:
    if argv:
        findings: list[tuple[str, int, str]] = []
        for name in argv:
            path = Path(name)
            if not path.is_absolute():
                path = REPO_ROOT / name
            if path.name == ".env" or (
                path.name.startswith(".env.")
                and path.name != ".env.example"
            ):
                findings.append((_rel(path), 0, "env-file-staged"))
                continue
            if path.is_file():
                findings.extend(scan_file(path))
    else:
        findings = scan_tree()
    for rel, lineno, rule_id in findings:
        print(f"{rel}:{lineno}: {rule_id}")
    if findings:
        print(
            f"check_secrets: {len(findings)} finding(s); "
            "values are never printed. Remove the credential, "
            "rotate it if it was real, and see DEPLOYMENT.md S1.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
