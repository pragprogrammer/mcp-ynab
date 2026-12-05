"""Steps for server_info.feature.

Runs the real get_server_info tool against a real CacheService built from real
Settings, read from the environment the way the server reads them at startup.
No YNAB request is made. The installed version comes from the package
metadata; the "installed" step stands in for that lookup with a given version
for this package's name, and nothing else.

pytest-bdd steps are sync and the tool is async: each scenario gets its own
event loop, and the tool runs on it with loop.run_until_complete.
"""

import asyncio
import json
from importlib.metadata import PackageNotFoundError

import pytest
from pytest_bdd import given, parsers, scenarios, then, when

import src.server.server_info as server_info
from src.cache.service import CacheService
from src.config import Settings
from src.server import _shared
from src.ynab_client import YNABClient

scenarios("../features/server_info.feature")

API_KEY = "ynab-secret-key-7f3a9c"

# The production defaults in src/config.py.
DEFAULT_CACHE_TIMES = {
    "ttl_budgets": 300,
    "ttl_month_detail": 120,
    "ttl_single_entity": 60,
    "delta_min_interval": 30,
}


@pytest.fixture
def run():
    loop = asyncio.new_event_loop()
    yield loop.run_until_complete
    loop.close()


@pytest.fixture(autouse=True)
def state(tmp_path, monkeypatch) -> dict:
    # Only what a scenario sets may reach Settings: no stray env vars or .env.local.
    for name in ("YNAB_API_KEY", "CACHE_DB_PATH", *(n.upper() for n in DEFAULT_CACHE_TIMES)):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("YNAB_API_KEY", API_KEY)
    monkeypatch.setenv("CACHE_DB_PATH", str(tmp_path / "cache.db"))
    monkeypatch.setattr(_shared, "_db_initialized", True)
    return {"db_path": str(tmp_path / "cache.db")}


# ── Steps ────────────────────────────────────────────────────


@given(parsers.parse("version {installed} of the server is installed"))
def installed_version(monkeypatch, installed):
    def version(package: str) -> str:
        if package == "mcp-ynab":
            return installed
        raise PackageNotFoundError(package)

    monkeypatch.setattr(server_info, "version", version)


@given("the server runs with its default settings")
def default_settings():
    pass  # The state fixture sets only the API key and the cache file location.


@given(parsers.parse("I set the month detail cache time to {seconds:d} seconds"))
def set_month_detail_time(monkeypatch, seconds):
    monkeypatch.setenv("TTL_MONTH_DETAIL", str(seconds))


@when("I ask for the server info", target_fixture="reply")
def ask_server_info(run, monkeypatch, state):
    # The server reads its settings once, at startup, and builds the cache from them.
    settings = Settings()  # type: ignore[call-arg]
    client = YNABClient(settings.ynab_api_key)
    monkeypatch.setattr(_shared, "cache", CacheService(client, settings))
    try:
        text = run(server_info.get_server_info())
    finally:
        run(client.close())
    return {"text": text, "json": json.loads(text)}


@then(parsers.parse("it says version {expected}"))
def says_version(reply, expected):
    assert reply["json"]["version"] == expected


@then("it shows where the cache file is")
def shows_cache_file(reply, state):
    assert reply["json"]["cache"]["cache_db_path"] == state["db_path"]


@then("it shows every cache time in seconds, exactly as set")
def shows_cache_times(reply):
    cache = dict(reply["json"]["cache"])
    cache.pop("cache_db_path")
    assert cache == DEFAULT_CACHE_TIMES


@then(parsers.parse("it shows the month detail cache time as {seconds:d} seconds"))
def shows_month_detail_time(reply, seconds):
    assert reply["json"]["cache"]["ttl_month_detail"] == seconds


@then("my YNAB API key appears nowhere in the reply")
def key_not_shown(reply):
    assert API_KEY not in reply["text"]
