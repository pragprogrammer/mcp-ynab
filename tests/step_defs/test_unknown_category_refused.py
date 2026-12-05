"""Steps for unknown_category_refused.feature.

Runs the real server tools and the real CacheService on a temporary SQLite
cache. Only YNAB's HTTP API is faked, through an httpx transport behind the real
YNABClient, so requests and replies go through production code. The fake applies
writes the way YNAB does (checked live 2026-12-04 on MCP Test): an unknown
category_id gets a success reply, a new transaction is saved Uncategorized, and
an updated one keeps its old category. "Nothing is sent to YNAB" means no write
request reached it; reading the category list to check the ids is expected.

pytest-bdd steps are sync and the code is async: each scenario gets its own
event loop, and every coroutine runs on it with loop.run_until_complete.
"""

import asyncio
import itertools
import json
from functools import partial

import httpx
import pytest
from pytest_bdd import given, parsers, scenarios, then, when

import src.db.engine as db_engine
from src.cache.service import ENDPOINT_CATEGORIES, CacheService
from src.config import Settings
from src.db.engine import init_db
from src.server import _shared
from src.server.categories import list_categories
from src.server.scheduled import create_scheduled_transaction, update_scheduled_transaction
from src.server.transactions import (
    create_transaction,
    create_transactions,
    update_transaction,
    update_transactions,
)
from src.ynab_client import YNABClient

scenarios("../features/unknown_category_refused.feature")

PLAN_ID = "plan-household"
ACCOUNT_ID = "acct-checking"

CATEGORY_IDS = {
    "Groceries": "cat-groceries",
    "Dining Out": "cat-dining",
    "Old Hobby": "cat-old-hobby",
    "a hidden category": "cat-vacation",
    "Ready to Assign": "cat-rta",
    "Gifts": "cat-gifts",
}


class FakeYNAB:
    """YNAB's category, transaction and scheduled transaction endpoints."""

    def __init__(self) -> None:
        self.knowledge = 100
        self.groups = {
            "grp-everyday": {"name": "Everyday", "hidden": False, "internal": False},
            "grp-internal": {"name": "Internal Master Category", "hidden": False, "internal": True},
        }
        self.categories: dict[str, dict] = {}
        self.changed_at: dict[str, int] = {}
        self.add_category("cat-groceries", "Groceries", "grp-everyday")
        self.add_category("cat-dining", "Dining Out", "grp-everyday")
        self.add_category("cat-old-hobby", "Old Hobby", "grp-everyday")
        self.add_category("cat-vacation", "Vacation", "grp-everyday", hidden=True)
        self.add_category("cat-rta", "Inflow: Ready to Assign", "grp-internal")
        self.transactions = {
            f"txn-{i}": {"date": "2026-12-02", "amount": -20000 * i, "memo": None,
                         "category_id": "cat-groceries", "subtransactions": []}
            for i in (1, 2, 3)
        }
        self.scheduled = {
            "sched-1": {"date": "2027-01-01", "amount": -1500000, "memo": None,
                        "category_id": "cat-groceries"},
        }
        self.writes: list[tuple[str, str]] = []
        self._ids = itertools.count(1)

    # Setup, as a user would in the YNAB app

    def add_category(self, cat_id: str, name: str, group_id: str, *, hidden: bool = False) -> None:
        self.knowledge += 1
        self.categories[cat_id] = {"name": name, "group_id": group_id, "hidden": hidden, "deleted": False}
        self.changed_at[cat_id] = self.knowledge

    def delete_category(self, cat_id: str) -> None:
        self.knowledge += 1
        self.categories[cat_id]["deleted"] = True
        self.changed_at[cat_id] = self.knowledge

    def is_live(self, cat_id: str | None) -> bool:
        return cat_id in self.categories and not self.categories[cat_id]["deleted"]

    # Replies

    def category_json(self, cat_id: str) -> dict:
        c = self.categories[cat_id]
        group = self.groups[c["group_id"]]
        return {
            "id": cat_id, "category_group_id": c["group_id"], "category_group_name": group["name"],
            "name": c["name"], "hidden": c["hidden"], "internal": False, "note": None,
            "budgeted": 0, "activity": 0, "balance": 0, "deleted": c["deleted"],
        }

    def transaction_json(self, txn_id: str) -> dict:
        t = self.transactions[txn_id]
        cat = t["category_id"]
        return {
            "id": txn_id, "date": t["date"], "amount": t["amount"], "memo": t["memo"],
            "cleared": "uncleared", "approved": False, "account_id": ACCOUNT_ID,
            "account_name": "Checking", "category_id": cat,
            "category_name": self.categories[cat]["name"] if cat else "Uncategorized",
            "subtransactions": [
                {"id": f"{txn_id}-sub-{i}", "transaction_id": txn_id, **s, "deleted": False}
                for i, s in enumerate(t["subtransactions"], 1)
            ],
            "deleted": False,
        }

    def scheduled_json(self, sched_id: str) -> dict:
        s = self.scheduled[sched_id]
        return {
            "id": sched_id, "date_first": s["date"], "date_next": s["date"],
            "frequency": "monthly", "amount": s["amount"], "memo": s["memo"],
            "account_id": ACCOUNT_ID, "category_id": s["category_id"],
            "subtransactions": [], "deleted": False,
        }

    # How YNAB applies writes

    def _create(self, body: dict) -> str:
        txn_id = f"txn-new-{next(self._ids)}"
        self.transactions[txn_id] = {
            "date": body["date"], "amount": body["amount"], "memo": body.get("memo"),
            # Unknown category: saved Uncategorized, with a success reply.
            "category_id": body.get("category_id") if self.is_live(body.get("category_id")) else None,
            "subtransactions": [
                {"amount": s["amount"],
                 "category_id": s.get("category_id") if self.is_live(s.get("category_id")) else None}
                for s in body.get("subtransactions", [])
            ],
        }
        return txn_id

    def _update(self, txn_id: str, body: dict) -> None:
        t = self.transactions[txn_id]
        for key in ("date", "amount", "memo"):
            if key in body:
                t[key] = body[key]
        # Unknown category: left as it was, with a success reply.
        if "category_id" in body and (body["category_id"] is None or self.is_live(body["category_id"])):
            t["category_id"] = body["category_id"]

    def handle(self, request: httpx.Request) -> httpx.Response:
        base = f"/v1/plans/{PLAN_ID}"
        path, method = request.url.path, request.method
        if method != "GET":
            self.writes.append((method, path))
        body = json.loads(request.content) if request.content else {}

        if (method, path) == ("GET", f"{base}/categories"):
            params = request.url.params
            if "last_knowledge_of_server" in params:
                since = int(params["last_knowledge_of_server"])
                ids = [c for c in self.categories if self.changed_at[c] > since]
            else:
                ids = [c for c in self.categories if not self.categories[c]["deleted"]]
            groups = [
                {"id": gid, **g, "deleted": False,
                 "categories": [self.category_json(c) for c in ids
                                if self.categories[c]["group_id"] == gid]}
                for gid, g in self.groups.items()
            ]
            return self._ok({"category_groups": groups, "server_knowledge": self.knowledge})

        if (method, path) == ("POST", f"{base}/transactions"):
            self.knowledge += 1
            if "transaction" in body:
                txn_id = self._create(body["transaction"])
                return self._ok({"transaction": self.transaction_json(txn_id),
                                 "transaction_ids": [txn_id], "server_knowledge": self.knowledge})
            ids = [self._create(t) for t in body["transactions"]]
            return self._ok({"transactions": [self.transaction_json(i) for i in ids],
                             "transaction_ids": ids, "duplicate_import_ids": [],
                             "server_knowledge": self.knowledge})

        if method == "PUT" and path.startswith(f"{base}/transactions/"):
            self.knowledge += 1
            txn_id = path.rsplit("/", 1)[1]
            self._update(txn_id, body["transaction"])
            return self._ok({"transaction": self.transaction_json(txn_id),
                             "server_knowledge": self.knowledge})

        if (method, path) == ("PATCH", f"{base}/transactions"):
            self.knowledge += 1
            ids = []
            for t in body["transactions"]:
                self._update(t["id"], t)
                ids.append(t["id"])
            return self._ok({"transactions": [self.transaction_json(i) for i in ids],
                             "transaction_ids": ids, "server_knowledge": self.knowledge})

        if (method, path) == ("POST", f"{base}/scheduled_transactions"):
            s = body["scheduled_transaction"]
            sched_id = f"sched-new-{next(self._ids)}"
            cat = s.get("category_id")
            self.scheduled[sched_id] = {"date": s["date"], "amount": s.get("amount", 0),
                                        "memo": s.get("memo"),
                                        "category_id": cat if self.is_live(cat) else None}
            return self._ok({"scheduled_transaction": self.scheduled_json(sched_id)})

        if method == "PUT" and path.startswith(f"{base}/scheduled_transactions/"):
            sched_id = path.rsplit("/", 1)[1]
            s = body["scheduled_transaction"]
            if "category_id" in s and self.is_live(s["category_id"]):
                self.scheduled[sched_id]["category_id"] = s["category_id"]
            return self._ok({"scheduled_transaction": self.scheduled_json(sched_id)})

        return httpx.Response(404, json={"error": {
            "id": "404.2", "name": "resource_not_found", "detail": "Resource not found",
        }})

    @staticmethod
    def _ok(data: dict) -> httpx.Response:
        return httpx.Response(200, json={"data": data})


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


@pytest.fixture
def state() -> dict:
    return {}


def _reply(run, coro) -> dict | list:
    return json.loads(run(coro))


def _time_passes(run) -> None:
    """The server's minimum sync interval passes, so its next category read asks YNAB."""
    run(_shared.cache.delta.expire(PLAN_ID, ENDPOINT_CATEGORIES))


# ── Steps ────────────────────────────────────────────────────


@given(parsers.parse('my plan has no category with the id "{cat_id}"'))
def no_such_category(ynab, cat_id):
    assert cat_id not in ynab.categories


@given(parsers.parse('I deleted the category "{name}" in the YNAB app'))
def deleted_in_app(run, ynab, name):
    run(list_categories(plan_id=PLAN_ID))
    ynab.delete_category(CATEGORY_IDS[name])
    _time_passes(run)


@given("three transactions to recategorize, and the third goes to a deleted category")
def three_to_recategorize(run, ynab, state):
    run(list_categories(plan_id=PLAN_ID))
    ynab.delete_category("cat-old-hobby")
    _time_passes(run)
    state["before"] = json.loads(json.dumps(ynab.transactions))
    state["batch"] = [
        {"id": "txn-1", "category_id": "cat-dining"},
        {"id": "txn-2", "category_id": "cat-dining"},
        {"id": "txn-3", "category_id": "cat-old-hobby"},
    ]


@given("the server has listed my categories")
def server_listed_categories(run):
    listed = _reply(run, list_categories(plan_id=PLAN_ID))
    assert "cat-gifts" not in {c["id"] for g in listed for c in g["categories"]}


@given(parsers.parse('I then create the category "{name}" in the YNAB app'))
def created_in_app(ynab, name):
    ynab.add_category(CATEGORY_IDS[name], name, "grp-everyday")


@when(parsers.parse('I {change} with the category "{cat_id}"'), target_fixture="reply")
def change_with_category(run, change, cat_id):
    groceries = "cat-groceries"
    calls = {
        "create a transaction": lambda: create_transaction(
            plan_id=PLAN_ID, account_id=ACCOUNT_ID, date="2026-12-02", amount=-12.5,
            category_id=cat_id),
        "create a batch of transactions": lambda: create_transactions(
            plan_id=PLAN_ID, account_id=ACCOUNT_ID, transactions=[
                {"date": "2026-12-02", "amount": -10, "category_id": groceries},
                {"date": "2026-12-02", "amount": -12.5, "category_id": cat_id},
            ]),
        "update a transaction": lambda: update_transaction(
            plan_id=PLAN_ID, transaction_id="txn-1", category_id=cat_id),
        "update a batch of transactions": lambda: update_transactions(
            plan_id=PLAN_ID, transactions=[
                {"id": "txn-1", "category_id": groceries},
                {"id": "txn-2", "category_id": cat_id},
            ]),
        "create a scheduled transaction": lambda: create_scheduled_transaction(
            plan_id=PLAN_ID, account_id=ACCOUNT_ID, date="2027-01-15", amount=-50,
            category_id=cat_id),
        "update a scheduled transaction": lambda: update_scheduled_transaction(
            plan_id=PLAN_ID, scheduled_transaction_id="sched-1", account_id=ACCOUNT_ID,
            date="2027-01-01", category_id=cat_id),
        "create a split transaction, on its second line": lambda: create_transaction(
            plan_id=PLAN_ID, account_id=ACCOUNT_ID, date="2026-12-02", amount=-15,
            subtransactions=[
                {"amount": -10, "category_id": groceries},
                {"amount": -5, "category_id": cat_id},
            ]),
    }
    return _reply(run, calls[change]())


@when(parsers.parse('I move a transaction to "{name}"'), target_fixture="reply")
def move_transaction(run, name):
    return _reply(run, update_transaction(
        plan_id=PLAN_ID, transaction_id="txn-1", category_id=CATEGORY_IDS[name]))


@when("I update all three in one batch", target_fixture="reply")
def update_all_three(run, state):
    return _reply(run, update_transactions(plan_id=PLAN_ID, transactions=state["batch"]))


@when(parsers.parse("I create a transaction in {name}"), target_fixture="reply")
def create_in(run, name):
    return _reply(run, create_transaction(
        plan_id=PLAN_ID, account_id=ACCOUNT_ID, date="2026-12-02", amount=-12.5,
        category_id=CATEGORY_IDS[name.strip('"')]))


@when("I change only a transaction's memo", target_fixture="memo_reply")
def change_memo(run):
    return _reply(run, update_transaction(plan_id=PLAN_ID, transaction_id="txn-1", memo="weekly shop"))


@when("I clear another transaction's category", target_fixture="clear_reply")
def clear_category(run):
    return _reply(run, update_transactions(
        plan_id=PLAN_ID, transactions=[{"id": "txn-2", "category_id": None}]))


def _unknown_ids(reply) -> list[str]:
    assert isinstance(reply, dict) and "error" in reply, f"expected an error, got {reply}"
    return [u["category_id"] for u in reply["unknown_categories"]]


@then(parsers.parse('I get an error naming "{cat_id}"'))
def error_naming(reply, cat_id):
    assert _unknown_ids(reply) == [cat_id]
    assert cat_id in reply["error"]


@then(parsers.parse("I get an error naming \"{name}\"'s id"))
def error_naming_id_of(reply, name):
    assert _unknown_ids(reply) == [CATEGORY_IDS[name]]
    assert CATEGORY_IDS[name] in reply["error"]


@then("I get an error naming that category and the third transaction")
def error_naming_category_and_txn(reply):
    assert reply["unknown_categories"] == [
        {"category_id": "cat-old-hobby", "used_by": "transaction txn-3"},
    ]
    assert "cat-old-hobby" in reply["error"]
    assert "txn-3" in reply["error"]


@then("nothing is sent to YNAB")
def nothing_sent(ynab):
    assert ynab.writes == []


@then("none of the three is changed")
def none_changed(ynab, state):
    assert ynab.writes == []
    assert ynab.transactions == state["before"]


@then(parsers.parse("the transaction is saved in {name}"))
def saved_in(reply, ynab, name):
    cat_id = CATEGORY_IDS[name.strip('"')]
    assert isinstance(reply, dict) and "error" not in reply, f"expected the transaction, got {reply}"
    assert reply["category_id"] == cat_id
    assert ynab.transactions[reply["id"]]["category_id"] == cat_id


@then("both changes are saved")
def both_saved(memo_reply, clear_reply, ynab):
    assert memo_reply["memo"] == "weekly shop"
    assert ynab.transactions["txn-1"]["memo"] == "weekly shop"
    assert ynab.transactions["txn-1"]["category_id"] == "cat-groceries"
    assert clear_reply[0]["category_id"] is None
    assert ynab.transactions["txn-2"]["category_id"] is None
