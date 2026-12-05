"""Steps for exclude_fields_reaches_categories.feature.

Runs the real server tools and the real CacheService on a temporary SQLite
cache. Only YNAB's HTTP API is faked, through an httpx transport behind the real
YNABClient, so replies are parsed exactly as in production. The fake answers
with every field YNAB sends, so "every category field" means every field of the
category as YNAB sent it, and it logs every request, so "nothing is sent to
YNAB" is checked against that log.

pytest-bdd steps are sync and the code is async: each scenario gets its own
event loop, and every coroutine runs on it with loop.run_until_complete.
"""

import asyncio
import json
from functools import partial

import httpx
import pytest
from pytest_bdd import given, parsers, scenarios, then, when

import src.db.engine as db_engine
from src.cache.service import CacheService
from src.config import Settings
from src.db.engine import init_db
from src.server import _shared
from src.server.accounts import get_account
from src.server.categories import list_categories, update_category_for_month
from src.server.months import get_month
from src.server.plans import get_plan
from src.server.scheduled import delete_scheduled_transaction, list_scheduled_transactions
from src.server.transactions import (
    create_transaction,
    get_transaction,
    list_transactions,
    update_transactions,
)
from src.ynab_client import YNABClient

scenarios("../features/exclude_fields_reaches_categories.feature")

PLAN_ID = "plan-household"
DECEMBER = "2026-12-01"

# Hidden by default, as FIELDS.md lists them for Category.
FIELDS_MD_CATEGORY_DEFAULT = {
    "original_category_group_id", "goal_target_month", "goal_creation_month",
    "goal_snoozed_at", "goal_needs_whole_amount", "goal_day", "goal_cadence",
    "goal_cadence_frequency", "deleted",
}

# The names each tool's reply can leave out, as FIELDS.md lists them.
MONTH_FIELDS = [
    "month", "note", "income", "budgeted", "activity", "to_be_budgeted",
    "age_of_money", "deleted", "categories",
]
CATEGORY_FIELDS = [
    "id", "category_group_id", "category_group_name", "name", "hidden", "internal",
    "original_category_group_id", "note", "budgeted", "activity", "balance",
    "goal_type", "goal_needs_whole_amount", "goal_day", "goal_cadence",
    "goal_cadence_frequency", "goal_creation_month", "goal_target", "goal_target_month",
    "goal_target_date", "goal_percentage_complete", "goal_months_to_budget",
    "goal_under_funded", "goal_overall_funded", "goal_overall_left", "goal_snoozed_at",
    "deleted",
]
GROUP_FIELDS = ["id", "name", "hidden", "internal", "deleted", "categories"]
ACCOUNT_FIELDS = [
    "id", "name", "type", "on_budget", "closed", "note", "balance", "cleared_balance",
    "uncleared_balance", "transfer_payee_id", "direct_import_linked",
    "direct_import_in_error", "last_reconciled_at", "debt_original_balance",
    "debt_interest_rates", "debt_minimum_payments", "debt_escrow_amounts", "deleted",
]
TRANSACTION_FIELDS = [
    "id", "date", "amount", "memo", "cleared", "approved", "flag_color", "flag_name",
    "account_id", "account_name", "payee_id", "payee_name", "category_id",
    "category_name", "transfer_account_id", "transfer_transaction_id",
    "matched_transaction_id", "import_id", "import_payee_name",
    "import_payee_name_original", "debt_transaction_type", "subtransactions", "deleted",
]
SUBTRANSACTION_FIELDS = [
    "id", "transaction_id", "amount", "memo", "payee_id", "payee_name", "category_id",
    "category_name", "transfer_account_id", "transfer_transaction_id", "deleted",
]
SCHEDULED_SUBTRANSACTION_FIELDS = [
    "id", "scheduled_transaction_id", "amount", "memo", "payee_id", "payee_name",
    "category_id", "category_name", "transfer_account_id", "deleted",
]
VALID_NAMES = {
    "get_month": sorted(set(MONTH_FIELDS) | set(CATEGORY_FIELDS)),
    "list_categories": sorted(set(GROUP_FIELDS) | set(CATEGORY_FIELDS)),
    "get_account": sorted(ACCOUNT_FIELDS),
    "list_transactions": sorted(set(TRANSACTION_FIELDS) | set(SUBTRANSACTION_FIELDS)),
}

# Split line fields hidden by default, as FIELDS.md lists them.
FIELDS_MD_SPLIT_LINE_DEFAULT = {
    "get_transaction": {"transfer_account_id", "transfer_transaction_id", "deleted"},
    "list_transactions": {"transfer_account_id", "transfer_transaction_id", "deleted"},
    "list_scheduled_transactions": {"deleted"},
}
SPLIT_LINE_FIELDS = {
    "get_transaction": SUBTRANSACTION_FIELDS,
    "list_transactions": SUBTRANSACTION_FIELDS,
    "list_scheduled_transactions": SCHEDULED_SUBTRANSACTION_FIELDS,
}

# Every kind of item the plan export holds: its fields, and the ones FIELDS.md
# says it hides by default.
SCHEDULED_FIELDS = [
    "id", "date_first", "date_next", "frequency", "amount", "memo", "flag_color",
    "flag_name", "account_id", "account_name", "payee_id", "payee_name", "category_id",
    "category_name", "transfer_account_id", "subtransactions", "deleted",
]
EXPORT_KINDS = {
    "account": (ACCOUNT_FIELDS, {
        "direct_import_linked", "direct_import_in_error", "last_reconciled_at",
        "debt_original_balance", "debt_interest_rates", "debt_minimum_payments",
        "debt_escrow_amounts", "deleted"}),
    "payee": (["id", "name", "transfer_account_id", "deleted"], {"deleted"}),
    "payee_location": (["id", "payee_id", "latitude", "longitude", "deleted"], {"deleted"}),
    "category_group": (GROUP_FIELDS, {"deleted"}),
    "category": (CATEGORY_FIELDS, FIELDS_MD_CATEGORY_DEFAULT),
    "month": (MONTH_FIELDS, {"deleted"}),
    "transaction": (TRANSACTION_FIELDS, {
        "flag_name", "import_id", "import_payee_name", "import_payee_name_original",
        "matched_transaction_id", "transfer_transaction_id", "debt_transaction_type",
        "deleted"}),
    "subtransaction": (SUBTRANSACTION_FIELDS, {"transfer_account_id", "transfer_transaction_id", "deleted"}),
    "scheduled_transaction": (SCHEDULED_FIELDS, {"flag_name", "deleted"}),
    "scheduled_subtransaction": (SCHEDULED_SUBTRANSACTION_FIELDS, {"deleted"}),
}
# Where each kind sits: the export's own lists, and the lists inside its items.
EXPORT_LISTS = {
    "accounts": "account", "payees": "payee", "payee_locations": "payee_location",
    "category_groups": "category_group", "categories": "category", "months": "month",
    "transactions": "transaction", "subtransactions": "subtransaction",
    "scheduled_transactions": "scheduled_transaction",
    "scheduled_subtransactions": "scheduled_subtransaction",
}
NESTED_LISTS = {
    ("category_group", "categories"): "category",
    ("month", "categories"): "category",
    ("transaction", "subtransactions"): "subtransaction",
    ("scheduled_transaction", "subtransactions"): "scheduled_subtransaction",
}


def _category(cat_id: str, name: str, *, note: str | None) -> dict:
    """A category with a monthly target, with every field YNAB sends."""
    return {
        "id": cat_id,
        "category_group_id": "grp-everyday",
        "category_group_name": "Everyday",
        "name": name,
        "hidden": False,
        "internal": False,
        "original_category_group_id": None,
        "note": note,
        "budgeted": 400000,
        "activity": -125500,
        "balance": 274500,
        "goal_type": "NEED",
        "goal_needs_whole_amount": False,
        "goal_day": None,
        "goal_cadence": 1,
        "goal_cadence_frequency": 1,
        "goal_creation_month": "2026-01-01",
        "goal_target": 400000,
        "goal_target_month": None,
        "goal_target_date": None,
        "goal_percentage_complete": 100,
        "goal_months_to_budget": 1,
        "goal_under_funded": 0,
        "goal_overall_funded": 400000,
        "goal_overall_left": 0,
        "goal_snoozed_at": None,
        "deleted": False,
    }


ACCOUNT = {
    "id": "acct-checking", "name": "Checking", "type": "checking", "on_budget": True,
    "closed": False, "note": None, "balance": 2500000, "cleared_balance": 2500000,
    "uncleared_balance": 0, "transfer_payee_id": "payee-transfer-checking",
    "direct_import_linked": False, "direct_import_in_error": False,
    "last_reconciled_at": None, "debt_original_balance": None, "debt_interest_rates": {},
    "debt_minimum_payments": {}, "debt_escrow_amounts": {}, "deleted": False,
}

TRANSACTION = {
    "id": "txn-1", "date": "2026-12-02", "amount": -125500, "memo": None,
    "cleared": "cleared", "approved": True, "flag_color": None, "flag_name": None,
    "account_id": "acct-checking", "account_name": "Checking", "payee_id": "payee-store",
    "payee_name": "Grocery Store", "category_id": "cat-groceries",
    "category_name": "Groceries", "transfer_account_id": None,
    "transfer_transaction_id": None, "matched_transaction_id": None, "import_id": None,
    "import_payee_name": None, "import_payee_name_original": None,
    "debt_transaction_type": None, "subtransactions": [], "deleted": False,
}

SCHEDULED = {
    "id": "sched-rent", "date_first": "2026-01-01", "date_next": "2027-01-01",
    "frequency": "monthly", "amount": -1500000, "memo": None, "flag_color": None,
    "flag_name": None, "account_id": "acct-checking", "account_name": "Checking",
    "payee_id": "payee-landlord", "payee_name": "Landlord", "category_id": "cat-rent",
    "category_name": "Rent", "transfer_account_id": None, "subtransactions": [],
    "deleted": True,
}

# A $150 split: $100 of groceries, and $50 moved to savings.
SPLIT_TRANSACTION = {
    **TRANSACTION, "id": "txn-split", "amount": -150000, "category_id": None,
    "category_name": "Split", "subtransactions": [
        {"id": "sub-1", "transaction_id": "txn-split", "amount": -100000, "memo": None,
         "payee_id": None, "payee_name": None, "category_id": "cat-groceries",
         "category_name": "Groceries", "transfer_account_id": None,
         "transfer_transaction_id": None, "deleted": False},
        {"id": "sub-2", "transaction_id": "txn-split", "amount": -50000, "memo": None,
         "payee_id": "payee-transfer-savings", "payee_name": "Transfer : Savings",
         "category_id": None, "category_name": None, "transfer_account_id": "acct-savings",
         "transfer_transaction_id": "txn-savings-in", "deleted": False},
    ],
}
SPLIT_SCHEDULED = {
    **SCHEDULED, "id": "sched-split", "amount": -150000, "category_id": None,
    "category_name": "Split", "deleted": False, "subtransactions": [
        {"id": "ssub-1", "scheduled_transaction_id": "sched-split", "amount": -100000,
         "memo": None, "payee_id": None, "payee_name": None, "category_id": "cat-groceries",
         "category_name": "Groceries", "transfer_account_id": None, "deleted": False},
        {"id": "ssub-2", "scheduled_transaction_id": "sched-split", "amount": -50000,
         "memo": None, "payee_id": "payee-transfer-savings", "payee_name": "Transfer : Savings",
         "category_id": None, "category_name": None, "transfer_account_id": "acct-savings",
         "deleted": False},
    ],
}


def _plan_export() -> dict:
    """A plan export with one or more of every kind of item, with every field YNAB sends."""
    groceries = _category("cat-groceries", "Groceries", note="Costco run counts here")
    group = {"id": "grp-everyday", "name": "Everyday", "hidden": False, "internal": False,
             "deleted": False, "categories": []}
    return {
        "id": PLAN_ID, "name": "Household", "last_modified_on": "2026-12-04T18:00:00+00:00",
        "first_month": "2026-01-01", "last_month": "2027-01-01",
        "date_format": None, "currency_format": None,
        "accounts": [ACCOUNT],
        "payees": [{"id": "payee-store", "name": "Grocery Store",
                    "transfer_account_id": None, "deleted": False}],
        "payee_locations": [{"id": "loc-1", "payee_id": "payee-store", "latitude": "43.6",
                             "longitude": "-116.2", "deleted": False}],
        "category_groups": [group],
        "categories": [groceries],
        "months": [{"month": DECEMBER, "note": "Holiday month", "income": 6200000,
                    "budgeted": 800000, "activity": -251000, "to_be_budgeted": 5400000,
                    "age_of_money": 41, "deleted": False, "categories": [groceries]}],
        "transactions": [SPLIT_TRANSACTION],
        "subtransactions": SPLIT_TRANSACTION["subtransactions"],
        "scheduled_transactions": [SPLIT_SCHEDULED],
        "scheduled_subtransactions": SPLIT_SCHEDULED["subtransactions"],
    }


class FakeYNAB:
    """Answers the endpoints these scenarios use, like the real API, and logs every request."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, str]] = []
        self.month_note: str | None = None
        self.category_note: str | None = None
        self.transactions: list[dict] = [TRANSACTION]
        self.scheduled: list[dict] = []
        self.plan: dict | None = None

    def categories(self) -> list[dict]:
        return [
            _category("cat-groceries", "Groceries", note=self.category_note),
            _category("cat-dining", "Dining Out", note=self.category_note),
        ]

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append((request.method, request.url.path))
        base = f"/v1/plans/{PLAN_ID}"
        route = (request.method, request.url.path)
        if route == ("GET", f"{base}/months/{DECEMBER}"):
            return self._ok({"month": {
                "month": DECEMBER, "note": self.month_note, "income": 6200000,
                "budgeted": 800000, "activity": -251000, "to_be_budgeted": 5400000,
                "age_of_money": 41, "deleted": False, "categories": self.categories(),
            }})
        if route == ("GET", f"{base}/categories"):
            return self._ok({"category_groups": [{
                "id": "grp-everyday", "name": "Everyday", "hidden": False,
                "internal": False, "deleted": False, "categories": self.categories(),
            }], "server_knowledge": 10})
        if route == ("GET", f"{base}/accounts"):
            return self._ok({"accounts": [ACCOUNT], "server_knowledge": 10})
        if route == ("GET", f"{base}/transactions"):
            return self._ok({"transactions": self.transactions, "server_knowledge": 10})
        if route == ("GET", base) and self.plan is not None:
            return self._ok({"plan": self.plan, "server_knowledge": 10})
        if route == ("GET", f"{base}/scheduled_transactions"):
            return self._ok({"scheduled_transactions": self.scheduled, "server_knowledge": 10})
        # Writes succeed, as YNAB would, so a change sent despite a bad name lands.
        if route == ("PATCH", f"{base}/months/{DECEMBER}/categories/cat-groceries"):
            return self._ok({"category": _category("cat-groceries", "Groceries", note=None),
                             "server_knowledge": 11})
        if route == ("POST", f"{base}/transactions"):
            return self._ok({"transaction": TRANSACTION, "transaction_ids": ["txn-1"],
                             "duplicate_import_ids": [], "server_knowledge": 11})
        if route == ("PATCH", f"{base}/transactions"):
            return self._ok({"transactions": [TRANSACTION], "transaction_ids": ["txn-1"],
                             "server_knowledge": 11})
        if route == ("DELETE", f"{base}/scheduled_transactions/sched-rent"):
            return self._ok({"scheduled_transaction": SCHEDULED})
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


def _ask(run, tool: str, exclude_fields):
    calls = {
        "get_month": lambda: get_month(month=DECEMBER, plan_id=PLAN_ID, exclude_fields=exclude_fields),
        "list_categories": lambda: list_categories(plan_id=PLAN_ID, exclude_fields=exclude_fields),
        "get_account": lambda: get_account(
            account_id="acct-checking", plan_id=PLAN_ID, exclude_fields=exclude_fields),
        "list_transactions": lambda: list_transactions(plan_id=PLAN_ID, exclude_fields=exclude_fields),
        "get_transaction": lambda: get_transaction(
            transaction_id="txn-split", plan_id=PLAN_ID, exclude_fields=exclude_fields),
        "list_scheduled_transactions": lambda: list_scheduled_transactions(
            plan_id=PLAN_ID, exclude_fields=exclude_fields),
        "get_plan": lambda: get_plan(plan_id=PLAN_ID, exclude_fields=exclude_fields),
    }
    return {"tool": tool, "reply": json.loads(run(calls[tool]()))}


def _export_items(asked: dict) -> list[tuple[str, dict]]:
    """Every item in the plan export reply, at every level, with its kind."""
    reply = asked["reply"]
    assert isinstance(reply, dict) and "error" not in reply, f"expected the export, got {reply}"
    items: list[tuple[str, dict]] = []

    def walk(kind: str, item: dict) -> None:
        items.append((kind, item))
        for (parent, field), child in NESTED_LISTS.items():
            if parent == kind and field in item:
                for sub in item[field]:
                    walk(child, sub)

    for field, kind in EXPORT_LISTS.items():
        for item in reply[field]:
            walk(kind, item)
    # Every kind is there, so every kind is checked.
    assert {kind for kind, _ in items} == set(EXPORT_KINDS)
    return items


def _split_lines(asked: dict) -> list[dict]:
    reply = asked["reply"]
    if asked["tool"] == "get_transaction":
        split = reply
    else:
        split = next(t for t in reply if t["id"] in ("txn-split", "sched-split"))
    lines = split["subtransactions"]
    assert len(lines) == 2, f"expected both split lines, got {split}"
    return lines


def _categories(asked: dict) -> list[dict]:
    reply = asked["reply"]
    if asked["tool"] == "get_month":
        cats = reply["categories"]
    else:
        cats = [c for group in reply for c in group["categories"]]
    assert len(cats) == 2, f"expected both categories, got {reply}"
    return cats


# ── Steps ────────────────────────────────────────────────────


@given("my plan has categories with targets")
def categories_with_targets():
    pass  # FakeYNAB's categories carry monthly targets.


@given("my plan has categories with notes")
def categories_with_notes(ynab):
    ynab.month_note = "Holiday month"
    ynab.category_note = "Costco run counts here"


@given("my plan has no transactions")
def no_transactions(ynab):
    ynab.transactions = []


@given(
    "my plan export holds accounts, payees, payee locations, category groups, categories, "
    "a month with its categories, a split transaction and a split scheduled transaction"
)
def plan_export(ynab):
    ynab.plan = _plan_export()


@given("my plan has a split transaction whose second line is a transfer")
def split_with_transfer(ynab):
    ynab.transactions = [TRANSACTION, SPLIT_TRANSACTION]
    ynab.scheduled = [SPLIT_SCHEDULED]


@when(parsers.parse('I ask {tool} to leave out "{name}"'), target_fixture="asked")
def ask_leaving_out(run, tool, name):
    return _ask(run, tool, [name])


@when(parsers.parse("I ask {tool} with an empty list of fields to leave out"), target_fixture="asked")
def ask_empty_list(run, tool):
    return _ask(run, tool, [])


@when(parsers.parse("I ask {tool} without a list of fields to leave out"), target_fixture="asked")
def ask_without_list(run, tool):
    return _ask(run, tool, None)


@when(parsers.parse('I {change} and ask to leave out "{name}"'), target_fixture="asked")
def change_leaving_out(run, change, name):
    exclude = [name]
    calls = {
        "assign $80 to Groceries for December 2026": lambda: update_category_for_month(
            plan_id=PLAN_ID, month=DECEMBER, category_id="cat-groceries", budgeted=80,
            exclude_fields=exclude),
        "create a transaction": lambda: create_transaction(
            plan_id=PLAN_ID, account_id="acct-checking", date="2026-12-02", amount=-125.50,
            payee_name="Grocery Store", category_id="cat-groceries", exclude_fields=exclude),
        "update a batch of transactions": lambda: update_transactions(
            plan_id=PLAN_ID, transactions=[{"id": "txn-1", "memo": "weekly shop"}],
            exclude_fields=exclude),
        "delete a scheduled transaction": lambda: delete_scheduled_transaction(
            scheduled_transaction_id="sched-rent", plan_id=PLAN_ID, exclude_fields=exclude),
    }
    return {"tool": change, "reply": json.loads(run(calls[change]()))}


@then(parsers.parse('no category in the reply has "{name}"'))
def no_category_has(asked, name):
    for cat in _categories(asked):
        assert name not in cat, f"{name} still in {cat}"


@then("every other category field is in the reply")
def every_other_category_field(asked):
    for cat in _categories(asked):
        assert set(cat) == set(CATEGORY_FIELDS) - {"goal_type"}


@then(
    "every split line in the reply has every split line field except the ones "
    "FIELDS.md says are hidden by default"
)
def every_split_line_field_but_defaults(asked):
    tool = asked["tool"]
    for line in _split_lines(asked):
        assert set(line) == set(SPLIT_LINE_FIELDS[tool]) - FIELDS_MD_SPLIT_LINE_DEFAULT[tool]


@then(parsers.parse('no split line in the reply has "{name}"'))
def no_split_line_has(asked, name):
    for line in _split_lines(asked):
        assert name not in line, f"{name} still in {line}"


@then("every other split line field is in the reply")
def every_other_split_line_field(asked):
    for line in _split_lines(asked):
        assert set(line) == set(SPLIT_LINE_FIELDS[asked["tool"]]) - {"category_name"}


@then("every split line in the reply has every split line field")
def every_split_line_field(asked):
    sent = {s["id"]: s for s in SPLIT_TRANSACTION["subtransactions"]}
    for line in _split_lines(asked):
        assert set(line) == set(sent[line["id"]])


@then("every item in the export hides exactly the fields FIELDS.md says its kind hides by default")
def export_hides_defaults(asked):
    for kind, item in _export_items(asked):
        fields, hidden = EXPORT_KINDS[kind]
        assert set(item) == set(fields) - hidden, f"{kind}: {item}"


@then(parsers.parse('no item at any level of the export has "{name}"'))
def export_lacks(asked, name):
    for kind, item in _export_items(asked):
        assert name not in item, f"{name} still on {kind}: {item}"


@then("every item in the export has every other field")
def export_has_every_other_field(asked):
    for kind, item in _export_items(asked):
        assert set(item) == set(EXPORT_KINDS[kind][0]) - {"memo"}, f"{kind}: {item}"


@then("every item in the export has every field YNAB sent")
def export_has_every_field(asked):
    for kind, item in _export_items(asked):
        assert set(item) == set(EXPORT_KINDS[kind][0]), f"{kind}: {item}"


@then("the second split line shows the account the money moves to")
def transfer_line_shows_account(asked):
    assert _split_lines(asked)[1]["transfer_account_id"] == "acct-savings"


@then(parsers.parse('neither the month nor any category in the reply has "{name}"'))
def month_and_categories_lack(asked, name):
    reply = asked["reply"]
    assert name not in reply, f"{name} still on the month: {reply}"
    for cat in _categories(asked):
        assert name not in cat, f"{name} still in {cat}"
    # Only "note" was left out: the month's other fields are all there.
    assert set(reply) == set(MONTH_FIELDS) - {"note"}


@then("every category in the reply has every category field")
def every_category_field(asked, ynab):
    sent = {c["id"]: c for c in ynab.categories()}
    for cat in _categories(asked):
        assert set(cat) == set(sent[cat["id"]]), f"missing {set(sent[cat['id']]) - set(cat)}"


@then(
    "every category in the reply has every category field except the ones "
    "FIELDS.md says are hidden by default"
)
def every_category_field_but_defaults(asked):
    for cat in _categories(asked):
        assert set(cat) == set(CATEGORY_FIELDS) - FIELDS_MD_CATEGORY_DEFAULT


@then(parsers.parse('I get an error naming "{name}"'))
def error_naming(asked, name):
    reply = asked["reply"]
    assert isinstance(reply, dict) and "error" in reply, f"expected an error, got {reply}"
    assert name in reply["error"]
    assert reply["unknown_fields"] == [name]


@then("the error lists the field names I can use")
def error_lists_valid_names(asked):
    assert asked["reply"]["valid_fields"] == VALID_NAMES[asked["tool"]]


@then("nothing is sent to YNAB")
def nothing_sent(ynab):
    assert ynab.requests == []
