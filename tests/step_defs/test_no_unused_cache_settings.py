"""Steps for no_unused_cache_settings.feature.

"The server starts" runs the server's real startup in a child process: importing
src.server reads Settings from the environment and exits with status 1 if they
are invalid. No YNAB request is made at startup.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest
from pytest_bdd import given, parsers, scenarios, then, when

from src.config import Settings

scenarios("../features/no_unused_cache_settings.feature")

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def env(tmp_path) -> dict:
    return {
        **os.environ,
        "YNAB_API_KEY": "test-token",
        "CACHE_DB_PATH": str(tmp_path / "cache.db"),
    }


@when("I look at the settings the server offers", target_fixture="offered")
def settings_offered() -> set[str]:
    return set(Settings.model_fields)


@then(
    "there is no scheduled transaction cache time, because scheduled transactions "
    "are refreshed by asking YNAB for changes"
)
def no_scheduled_ttl(offered):
    assert "ttl_scheduled_transactions" not in offered


@given(parsers.parse(
    "my settings still set the scheduled transaction cache time to {seconds:d} seconds "
    "from an older version"
))
def old_setting(env, tmp_path, seconds):
    # Both places a user sets it: the environment (Claude Desktop's config) and
    # .env.local in the folder the server starts in.
    env["TTL_SCHEDULED_TRANSACTIONS"] = str(seconds)
    (tmp_path / ".env.local").write_text(f"TTL_SCHEDULED_TRANSACTIONS={seconds}\n", encoding="utf-8")


@when("the server starts", target_fixture="started")
def server_starts(env, tmp_path) -> subprocess.CompletedProcess:
    # Started from tmp_path, so its .env.local is the one read.
    return subprocess.run(
        [sys.executable, "-c", "import src.server"],
        cwd=tmp_path, env={**env, "PYTHONPATH": str(REPO_ROOT)},
        capture_output=True, text=True, timeout=60,
    )


@then("it starts normally")
def starts_normally(started):
    assert started.returncode == 0, started.stderr
