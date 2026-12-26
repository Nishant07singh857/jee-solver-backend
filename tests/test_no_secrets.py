"""Secret-leak guard (leak audit F4/F5): the tree stays clean.

The scanner (scripts/check_secrets.py, stdlib only) runs here so
every CI test run is a secret scan -- no workflow file needed.
Synthetic secret-shaped strings are built by concatenation at
runtime so this file itself never contains one.
"""

import importlib.util
import os
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]


def _load_scanner():
    spec = importlib.util.spec_from_file_location(
        "check_secrets", BACKEND_ROOT / "scripts" / "check_secrets.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


scanner = _load_scanner()


def test_repo_tree_has_no_secret_patterns():
    findings = scanner.scan_tree()
    # Path:line:rule only -- values are never printed, even here.
    assert findings == [], [
        f"{path}:{line}: {rule}" for path, line, rule in findings
    ]


def test_scanner_detects_synthetic_secrets(tmp_path):
    samples = {
        "pem-private-key": (
            "-----BEGIN " + "PRIVATE" + " KEY-----\n"
        ),
        "gcp-service-account": (
            '{"type": "' + "service" + '_account"}\n'
        ),
        "aws-access-key": "key = AKIA" + "A" * 16 + "\n",
        "github-token": "ghp_" + "a" * 40 + "\n",
        "google-api-key": "AIza" + "a" * 35 + "\n",
        "groq-api-key": "gsk_" + "a" * 30 + "\n",
        "nvidia-api-key": "nvapi-" + "a" * 30 + "\n",
        "jwt": (
            "eyJ" + "a" * 12 + "." + "b" * 12 + "." + "c" * 12 + "\n"
        ),
        "url-embedded-credentials": (
            "redis://user:" + "pass" + "word123@host:6379\n"
        ),
        "secret-assignment": (
            'SOME_' + 'API_KEY = "' + "x" * 20 + '"\n'
        ),
    }
    for rule, content in samples.items():
        path = tmp_path / f"{rule}.txt"
        path.write_text(content)
        rules = {r for _, _, r in scanner.scan_file(path)}
        assert rule in rules, rule


def test_credential_filenames_flagged(tmp_path):
    for name in (
        "serviceAccountKey.json",
        "myproj-firebase-adminsdk-abc123.json",
        "credentials.json",
        "id_rsa",
        "key.pem",
    ):
        path = tmp_path / name
        path.write_text("{}")
        rules = {r for _, _, r in scanner.scan_file(path)}
        assert "credential-filename" in rules, name


def test_allowlist_is_exact_path_and_rule_only(tmp_path):
    # Same synthetic marker that is allowlisted in conftest.py
    # must trip the scanner at any other path: no tests/** blanket.
    content = '{"type": "' + "service" + '_account"}\n'
    path = tmp_path / "conftest.py"
    path.write_text(content)
    rules = {r for _, _, r in scanner.scan_file(path)}
    assert "gcp-service-account" in rules
    for rel, rules_allowed in scanner.ALLOWLIST.items():
        assert "*" not in rel  # exact paths, never globs
        assert rules_allowed  # and exact rules, never all


def test_gitignore_and_dockerignore_cover_credential_names():
    for name in (".gitignore", ".dockerignore"):
        text = (BACKEND_ROOT / name).read_text()
        for pattern in (
            "*firebase-adminsdk*.json",
            "*service-account*.json",
            "credentials*.json",
            "id_rsa*",
            "id_ed25519*",
            "*.ppk",
        ):
            assert pattern in text, f"{name} missing {pattern}"


def test_pre_commit_hook_exists_and_is_executable():
    hook = BACKEND_ROOT / ".githooks" / "pre-commit"
    assert hook.is_file()
    assert os.access(hook, os.X_OK)
    assert "check_secrets.py" in hook.read_text()
    contributing = (BACKEND_ROOT / "CONTRIBUTING.md").read_text()
    assert "git config core.hooksPath .githooks" in contributing
