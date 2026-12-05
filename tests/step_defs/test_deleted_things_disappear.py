"""Steps for deleted_things_disappear.feature.

Runs the real MCP tools, the real CacheService and DeltaSyncManager, on a
temporary SQLite cache. Only YNAB's HTTP API is faked, through an httpx
transport behind the real YNABClient, so responses are parsed exactly as in
production. Settings are the production defaults (a sync at most every 30
seconds) except that retries do not sleep.

pytest-bdd steps are sync and the code is async: each scenario gets its own
event loop, and every coroutine (database setup, tool calls, teardown) runs on
it with loop.run_until_complete, so the aiosqlite engine never crosses loops.
"""

import asyncio
import json
import sqlite3
from functools import partial

import httpx
import pytest
from pytest_bdd import given, parsers, scenario, scenarios, then, when
from sqlalchemy import event

import src.db.engine as db_engine
from src.cache.service import ENDPOINT_ACCOUNTS, CacheService
from src.config import Settings
from src.db.engine import init_db
from src.models import Account
from src.server import _shared
from src.server._shared import serialize_list
from src.server.accounts import list_accounts
from src.server.payees import list_payees, update_payee
from src.server.scheduled import delete_scheduled_transaction, list_scheduled_transactions
from src.server.transactions import import_transactions, list_transactions
from src.ynab_client import YNABClient

FEATURE = "../features/deleted_things_disappear.feature"


# A refresh can break off mid-download from YNAB or mid-write to the cache;
# the scenario must hold for both.
@pytest.mark.parametrize("failure_point", ["download", "save"])
@scenario(FEATURE, "A failed refresh says so clearly")
def test_a_failed_refresh_says_so_clearly(failure_point):
    pass


scenarios(FEATURE)

PLAN_ID = "plan-household"
FAMILY_PLAN = "plan-family"
BUSINESS_PLAN = "plan-business"


class FakeYNAB:
    """YNAB's API for the endpoints these scenarios use, answering like the real one.

    Every change bumps the plan's server_knowledge. A delta read
    (last_knowledge_of_server given) returns only records changed since that
    knowledge, deleted ones included with deleted=true. A full read omits
    deleted records entirely.
    """

    def __init__(self) -> None:
        self.knowledge: dict[str, int] = {}
        # (plan_id, collection) -> record id -> record, deleted ones kept as YNAB does.
        self.records: dict[tuple[str, str], dict[str, dict]] = {}
        self.changed_at: dict[tuple[str, str, str], int] = {}
        # (plan_id, collection, last_knowledge_of_server) of every list read.
        self.list_reads: list[tuple[str, str, int | None]] = []
        # Collection whose list downloads break off partway, while set.
        self.broken_downloads: str | None = None

    def _touch(self, plan_id: str, collection: str, record_id: str) -> int:
        self.knowledge[plan_id] = self.knowledge.get(plan_id, 100) + 1
        self.changed_at[(plan_id, collection, record_id)] = self.knowledge[plan_id]
        return self.knowledge[plan_id]

    def add(self, plan_id: str, collection: str, record: dict) -> None:
        record = {**record, "deleted": False}
        self.records.setdefault((plan_id, collection), {})[record["id"]] = record
        self._touch(plan_id, collection, record["id"])

    def delete(self, plan_id: str, collection: str, record_id: str) -> dict:
        record = self.records[(plan_id, collection)][record_id]
        record["deleted"] = True
        self._touch(plan_id, collection, record_id)
        return record

    def update(self, plan_id: str, collection: str, record_id: str, **changes) -> None:
        self.records[(plan_id, collection)][record_id].update(changes)
        self._touch(plan_id, collection, record_id)

    def find(self, plan_id: str, collection: str, field: str, value: str) -> dict:
        matches = [
            r for r in self.records[(plan_id, collection)].values() if r[field] == value
        ]
        assert len(matches) == 1, f"expected one {collection} record with {field}={value!r}"
        return matches[0]

    def live(self, plan_id: str, collection: str) -> list[dict]:
        return [r for r in self.records[(plan_id, collection)].values() if not r["deleted"]]

    def handle(self, request: httpx.Request) -> httpx.Response:
        # Paths look like /v1/plans/{plan_id}/{collection}[/{id or action}]
        parts = request.url.path.split("/")
        plan_id, collection, rest = parts[3], parts[4], parts[5:]
        knowledge = self.knowledge.get(plan_id, 100)

        if request.method == "GET" and not rest:
            return self._list(request, plan_id, collection)

        if request.method == "DELETE" and collection == "scheduled_transactions":
            record = self.delete(plan_id, collection, rest[0])
            return httpx.Response(200, json={"data": {
                "scheduled_transaction": record,
                "server_knowledge": self.knowledge[plan_id],
            }})

        if request.method == "PATCH" and collection == "payees":
            record = self.records[(plan_id, collection)][rest[0]]
            record.update(json.loads(request.content)["payee"])
            self._touch(plan_id, collection, record["id"])
            return httpx.Response(200, json={"data": {
                "payee": record,
                "server_knowledge": self.knowledge[plan_id],
            }})

        if request.method == "POST" and collection == "transactions" and rest == ["import"]:
            # Nothing new at the bank: YNAB imports no transactions.
            return httpx.Response(200, json={"data": {
                "transaction_ids": [],
                "server_knowledge": knowledge,
            }})

        return httpx.Response(404, json={"error": {
            "id": "404.2", "name": "resource_not_found", "detail": "Resource not found",
        }})

    def _list(self, request: httpx.Request, plan_id: str, collection: str) -> httpx.Response:
        params = request.url.params
        since_knowledge = (
            int(params["last_knowledge_of_server"])
            if "last_knowledge_of_server" in params else None
        )
        self.list_reads.append((plan_id, collection, since_knowledge))

        if self.broken_downloads == collection:
            raise httpx.RemoteProtocolError(
                "peer closed connection without sending complete message body",
                request=request,
            )

        records = self.records.get((plan_id, collection), {}).values()
        if since_knowledge is None:
            records = [r for r in records if not r["deleted"]]
        else:
            records = [
                r for r in records
                if self.changed_at[(plan_id, collection, r["id"])] > since_knowledge
            ]
        if "since_date" in params:
            records = [r for r in records if r["date"] >= params["since_date"]]
        return httpx.Response(200, json={"data": {
            collection: list(records),
            "server_knowledge": self.knowledge.get(plan_id, 100),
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


@pytest.fixture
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


@pytest.fixture
def state() -> dict:
    return {}


def _names(result: str, field: str) -> list[str]:
    items = json.loads(result)
    assert isinstance(items, list), f"expected a list, got {result}"
    return [item[field] for item in items]


# ── Scenario: A scheduled transaction deleted through the server disappears right away


@given(parsers.parse('my scheduled transactions include "{payee}"'))
def scheduled_include(run, ynab, server, payee):
    ynab.add(PLAN_ID, "scheduled_transactions", {
        "id": "st-netflix", "date_first": "2026-01-15", "date_next": "2026-12-15",
        "frequency": "monthly", "amount": -15490, "payee_name": payee,
        "account_id": "acct-checking", "account_name": "Checking",
    })
    ynab.add(PLAN_ID, "scheduled_transactions", {
        "id": "st-rent", "date_first": "2026-01-01", "date_next": "2027-01-01",
        "frequency": "monthly", "amount": -1850000, "payee_name": "Riverside Apartments",
        "account_id": "acct-checking", "account_name": "Checking",
    })
    listed = _names(run(list_scheduled_transactions(plan_id=PLAN_ID)), "payee_name")
    assert payee in listed


@when(parsers.parse('I delete "{payee}" through the server'))
def delete_through_server(run, ynab, payee):
    record = ynab.find(PLAN_ID, "scheduled_transactions", "payee_name", payee)
    result = json.loads(run(delete_scheduled_transaction(
        scheduled_transaction_id=record["id"], plan_id=PLAN_ID,
    )))
    assert result.get("id") == record["id"], f"delete failed: {result}"


@then(parsers.parse('my scheduled transactions no longer include "{payee}"'))
def scheduled_exclude(run, ynab, payee):
    listed = _names(run(list_scheduled_transactions(plan_id=PLAN_ID)), "payee_name")
    assert payee not in listed
    assert listed == [r["payee_name"] for r in ynab.live(PLAN_ID, "scheduled_transactions")]


# ── Scenario: Something deleted in the YNAB app disappears even after a full refresh


@given(parsers.parse('the server has listed the payee "{name}"'))
def listed_payee(run, ynab, server, name):
    ynab.add(PLAN_ID, "payees", {"id": "payee-old-gym", "name": name})
    ynab.add(PLAN_ID, "payees", {"id": "payee-corner-cafe", "name": "Corner Cafe"})
    ynab.add(PLAN_ID, "payees", {"id": "payee-hardware", "name": "Main Street Hardware"})
    assert name in _names(run(list_payees(plan_id=PLAN_ID)), "name")


@given(parsers.parse('"{name}" is deleted in the YNAB app'))
def deleted_in_app(ynab, name):
    record = ynab.find(PLAN_ID, "payees", "name", name)
    ynab.delete(PLAN_ID, "payees", record["id"])


@when("the server next refreshes payees from scratch")
def payees_refresh_from_scratch(run, ynab):
    # A payee write through the server drops the stored knowledge, so the
    # next read is a full refresh.
    renamed = json.loads(run(update_payee(
        plan_id=PLAN_ID, payee_id="payee-corner-cafe", name="Corner Coffee",
    )))
    assert renamed.get("name") == "Corner Coffee", f"rename failed: {renamed}"
    ynab.list_reads.clear()
    run(list_payees(plan_id=PLAN_ID))
    assert ynab.list_reads == [(PLAN_ID, "payees", None)], "the refresh was not from scratch"


@then(parsers.parse('"{name}" is no longer listed'))
def payee_not_listed(run, ynab, name):
    listed = _names(run(list_payees(plan_id=PLAN_ID)), "name")
    assert name not in listed
    assert listed == [r["name"] for r in ynab.live(PLAN_ID, "payees")]


# ── Scenario: A failed refresh says so clearly


@given("the server has listed my accounts")
def listed_accounts(run, ynab, server, state):
    ynab.add(PLAN_ID, "accounts", {
        "id": "acct-checking", "name": "Everyday Checking", "type": "checking",
        "on_budget": True, "balance": 2450120, "cleared_balance": 2450120,
    })
    ynab.add(PLAN_ID, "accounts", {
        "id": "acct-savings", "name": "Rainy Day Savings", "type": "savings",
        "on_budget": True, "balance": 10000000, "cleared_balance": 10000000,
    })
    ynab.add(PLAN_ID, "accounts", {
        "id": "acct-visa", "name": "Visa Signature", "type": "creditCard",
        "on_budget": True, "balance": -342075, "cleared_balance": -342075,
    })
    accounts = json.loads(run(list_accounts(plan_id=PLAN_ID)))
    assert [a["name"] for a in accounts] == [
        "Everyday Checking", "Rainy Day Savings", "Visa Signature",
    ]
    state["accounts_before"] = accounts


def _break_cache_writes():
    """Let the first write to the cached rows through, then fail every later one.

    Whatever statements the refresh uses (delete then insert, or updates), it
    breaks off after its first write, with the disk full from then on. The
    driver raises sqlite3's error from where it executes statements, so
    SQLAlchemy wraps it exactly as it would a real full disk.
    """
    writes = ("INSERT INTO CACHED_ENTITY", "UPDATE CACHED_ENTITY", "DELETE FROM CACHED_ENTITY")
    seen = []

    def fail_after_first_write(cursor, statement, *args):
        if statement.lstrip().upper().startswith(writes):
            seen.append(statement)
            if len(seen) > 1:
                raise sqlite3.OperationalError("database or disk is full")
        return None  # run the statement as normal

    engine = db_engine._engine.sync_engine
    hooks = ("do_execute", "do_executemany", "do_execute_no_params")
    for hook in hooks:
        event.listen(engine, hook, fail_after_first_write)

    def repair() -> None:
        for hook in hooks:
            event.remove(engine, hook, fail_after_first_write)

    return repair


def _list_accounts_outcome(run) -> object:
    try:
        return json.loads(run(list_accounts(plan_id=PLAN_ID)))
    except Exception as exc:  # the outcome is checked by the Then step
        return f"{type(exc).__name__}: {exc}"


CLEAR_ERRORS = {
    "download": {"error": "Request failed: peer closed connection without sending complete message body"},
    "save": {"error": "Local cache error: could not read or write the cache database"},
}


@when("a refresh from scratch fails partway")
def refresh_fails_partway(run, ynab, state, failure_point):
    # A card payment cleared in YNAB since the last list.
    ynab.update(PLAN_ID, "accounts", "acct-checking", balance=2210120, cleared_balance=2210120)
    # No public tool drops the accounts knowledge without also changing the
    # accounts (create_account adds one), so drop it the way that write does.
    run(_shared.cache.delta.invalidate_knowledge(PLAN_ID, ENDPOINT_ACCOUNTS))
    if failure_point == "download":
        ynab.broken_downloads = "accounts"

        def repair() -> None:
            ynab.broken_downloads = None
    else:
        repair = _break_cache_writes()
    state["repair"] = repair
    ynab.list_reads.clear()
    state["refresh_outcome"] = _list_accounts_outcome(run)
    assert ynab.list_reads and all(
        read == (PLAN_ID, "accounts", None) for read in ynab.list_reads
    ), "the refresh was not from scratch"


@then("I get a clear error saying the refresh failed")
def clear_error(state, failure_point):
    # The tool's normal JSON error object, no escaped exception, no SQL or driver text.
    assert state["refresh_outcome"] == CLEAR_ERRORS[failure_point]


@then("once YNAB answers again, my accounts are listed exactly as YNAB has them")
def listed_as_ynab_has_them(run, ynab, state):
    state["repair"]()
    expected = json.loads(serialize_list(
        [Account.model_validate(r) for r in ynab.live(PLAN_ID, "accounts")], Account,
    ))
    listed = _list_accounts_outcome(run)
    assert listed == expected
    assert listed != state["accounts_before"]


# ── Scenario: Refreshing one plan never empties another


@given("the server has listed transactions in my family plan and my business plan")
def listed_two_plans(run, ynab, server, state):
    for txn in (
        {"id": "txn-kroger", "date": "2026-11-28", "amount": -86420, "payee_name": "Kroger"},
        {"id": "txn-shell", "date": "2026-11-30", "amount": -45100, "payee_name": "Shell"},
        {"id": "txn-pediatrics", "date": "2026-12-01", "amount": -35000,
         "payee_name": "Lakeside Pediatrics"},
    ):
        ynab.add(FAMILY_PLAN, "transactions", {**txn, "account_id": "acct-family-checking"})
    for txn in (
        {"id": "txn-adobe", "date": "2026-11-15", "amount": -59990, "payee_name": "Adobe"},
        {"id": "txn-office-depot", "date": "2026-11-22", "amount": -124350,
         "payee_name": "Office Depot"},
    ):
        ynab.add(BUSINESS_PLAN, "transactions", {**txn, "account_id": "acct-business-checking"})

    family = json.loads(run(list_transactions(plan_id=FAMILY_PLAN)))
    business = json.loads(run(list_transactions(plan_id=BUSINESS_PLAN)))
    assert sorted(t["payee_name"] for t in family) == ["Kroger", "Lakeside Pediatrics", "Shell"]
    assert sorted(t["payee_name"] for t in business) == ["Adobe", "Office Depot"]
    state["family_before"] = family


@when("the business plan is refreshed from scratch")
def business_refresh_from_scratch(run, ynab):
    # An import through the server drops the business plan's transaction
    # knowledge, so its next read is a full refresh.
    imported = json.loads(run(import_transactions(plan_id=BUSINESS_PLAN)))
    assert imported == {"transaction_ids": []}, f"import failed: {imported}"
    ynab.list_reads.clear()
    business = json.loads(run(list_transactions(plan_id=BUSINESS_PLAN)))
    assert ynab.list_reads == [(BUSINESS_PLAN, "transactions", None)], (
        "the refresh was not from scratch"
    )
    assert sorted(t["payee_name"] for t in business) == ["Adobe", "Office Depot"]


@then("my family plan's transactions are all still listed")
def family_still_listed(run, state):
    assert json.loads(run(list_transactions(plan_id=FAMILY_PLAN))) == state["family_before"]
