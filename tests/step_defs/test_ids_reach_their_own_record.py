"""Steps for ids_reach_their_own_record.feature.

Runs the real server tools and the real CacheService on a temporary SQLite
cache. Only YNAB's HTTP API is faked, through an httpx transport behind the real
YNABClient, so every request goes through production code and is recorded as
httpx would send it. The fake answers list requests with empty lists and
everything else with YNAB's 404: these scenarios are about where a request
goes, not what comes back.

pytest-bdd steps are sync and the code is async: each scenario gets its own
event loop, and every coroutine runs on it with loop.run_until_complete.
"""

import asyncio
import json
from functools import partial

import httpx
import pytest
from pytest_bdd import parsers, scenarios, then, when

import src.db.engine as db_engine
from src.cache.service import CacheService
from src.config import Settings
from src.db.engine import init_db
from src.server import _shared
from src.server.accounts import get_account, list_accounts
from src.server.months import get_month
from src.server.payees import get_payee
from src.server.transactions import create_transaction, delete_transaction, get_transaction
from src.ynab_client import YNABClient

scenarios("../features/ids_reach_their_own_record.feature")

PLAN_ID = "plan-household"

# Each tool with every argument it needs; the scenario's id replaces one of them.
TOOLS = {
    "get_account": (get_account, {"plan_id": PLAN_ID, "account_id": "acct-checking"}),
    "get_transaction": (get_transaction, {"plan_id": PLAN_ID, "transaction_id": "txn-1"}),
    "delete_transaction": (delete_transaction, {"plan_id": PLAN_ID, "transaction_id": "txn-1"}),
    "get_payee": (get_payee, {"plan_id": PLAN_ID, "payee_id": "payee-1"}),
    "get_month": (get_month, {"plan_id": PLAN_ID, "month": "2026-12-01"}),
    "list_accounts": (list_accounts, {"plan_id": PLAN_ID}),
    "create_transaction": (create_transaction, {
        "plan_id": PLAN_ID, "account_id": "acct-checking", "date": "2026-12-02",
        "amount": -12.5, "category_id": "cat-groceries",
    }),
}

# What each list endpoint holds: nothing.
EMPTY_LISTS = {
    "accounts": "accounts", "transactions": "transactions", "payees": "payees",
    "categories": "category_groups", "months": "months",
}


class FakeYNAB:
    def __init__(self) -> None:
        self.requests: list[str] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.raw_path.decode().split("?", 1)[0]
        self.requests.append(path)
        parts = path.split("/")
        # /v1/plans/{plan}/{list}
        if request.method == "GET" and len(parts) == 5 and parts[4] in EMPTY_LISTS:
            return httpx.Response(200, json={"data": {
                EMPTY_LISTS[parts[4]]: [], "server_knowledge": 1,
            }})
        return httpx.Response(404, json={"error": {
            "id": "404.2", "name": "resource_not_found", "detail": "Resource not found",
        }})


# ── Harness ──────────────────────────────────────────────────


@pytest.fixture
def run():
    loop = asyncio.new_event_loop()
    yield loop.run_until_complete
    loop.close()


@pytest.fixture
def ynab() -> FakeYNAB:
    return FakeYNAB()


@pytest.fixture(autouse=True)
def server(run, ynab, tmp_path, monkeypatch):
    db_path = str(tmp_path / "cache.db")
    monkeypatch.setattr(db_engine, "_engine", None)
    monkeypatch.setattr(db_engine, "_session_factory", None)
    run(init_db(db_path))

    transport = httpx.MockTransport(ynab.handle)
    with monkeypatch.context() as m:
        m.setattr(httpx, "AsyncClient", partial(httpx.AsyncClient, transport=transport))
        client = YNABClient("test-token")

    settings = Settings(
        YNAB_API_KEY="test-token",
        cache_db_path=db_path,
        retry_base_delay=0,
        retry_max_delay=0,
    )
    monkeypatch.setattr(_shared, "cache", CacheService(client, settings))
    monkeypatch.setattr(_shared, "_db_initialized", True)
    yield
    run(client.close())
    run(db_engine._engine.dispose())


# ── Steps ────────────────────────────────────────────────────


@when(parsers.parse('I ask {tool} with the {kind} "{value}"'), target_fixture="reply")
def ask_tool(run, tool, kind, value):
    func, args = TOOLS[tool]
    return json.loads(run(func(**{**args, kind: value})))


@then(parsers.parse('I get an error naming "{value}"'))
def error_names(reply, value):
    assert isinstance(reply, dict) and "error" in reply, reply
    assert value in reply["error"]


@then("nothing is sent to YNAB")
def nothing_sent(ynab):
    assert ynab.requests == []


@then(parsers.parse('YNAB is asked for "{path}"'))
def asked_for(ynab, path):
    assert path in ynab.requests, ynab.requests
