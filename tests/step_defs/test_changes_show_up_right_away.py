"""Steps for changes_show_up_right_away.feature.

Every step goes through the real server tools (src/server), which call the real
CacheService on a real temporary SQLite cache, configured with the settings a
user runs with (src.config.Settings defaults). Only YNAB's HTTP API is faked:
FakeYNAB holds each plan's data, applies writes the way YNAB does, and answers
every read with what YNAB holds at that moment. A stale cache therefore shows the
old value, and every call that reaches YNAB is logged, so "comes fresh from YNAB"
is checked as "the read reached YNAB and showed YNAB's current value".

pytest-bdd steps are sync. Each scenario gets one event loop (the `run` fixture)
and every coroutine, including the SQLite engine's setup and teardown, runs on it.
"""

import asyncio
import itertools
import json

import pytest
from pytest_bdd import given, scenarios, then, when

import src.db.engine as db_engine
import src.server as tools
from src.cache.service import CacheService
from src.config import Settings
from src.db.engine import init_db
from src.models import (
    Account,
    Category,
    CategoryGroup,
    HybridTransaction,
    MoneyMovement,
    MoneyMovementGroup,
    MonthDetail,
    MonthSummary,
    Payee,
    PlanDetail,
    PlanSettings,
    ScheduledTransaction,
    Transaction,
)
from src.models.plan import CurrencyFormat, DateFormat
from src.server import _shared

scenarios("../features/changes_show_up_right_away.feature")

FAMILY = "plan-family"
BUSINESS = "plan-business"
DECEMBER = "2026-12-01"
MARCH = "2026-03-01"
APRIL = "2026-04-01"
# The month YNAB treats as current for category reads and the plan export.
CURRENT_MONTH = DECEMBER
# Names YNAB derives from other entities. Renaming a payee, category, group or
# account does not make YNAB re-send the entities that show the name in a delta
# reply (checked live: after a payee rename the transactions delta was empty),
# though a direct GET shows the new name.
DERIVED_NAMES = {"payee_name", "category_name", "account_name", "category_group_name"}


# ── Fake YNAB API ─────────────────────────────────────────────


class _Plan:
    def __init__(self, plan_id: str, name: str):
        self.id = plan_id
        self.name = name
        self.accounts: dict[str, dict] = {}
        self.groups: dict[str, dict] = {}
        self.categories: dict[str, dict] = {}
        self.assigned: dict[tuple[str, str], int] = {}  # (month, category_id) -> milliunits
        self.payees: dict[str, dict] = {}
        self.transactions: dict[str, dict] = {}
        self.scheduled: dict[str, dict] = {}
        self.movements: list[dict] = []  # assignments, as YNAB records them
        self.knowledge = 0
        self.changed_at: dict[tuple[str, str], int] = {}
        self.seen: dict[tuple[str, str], dict] = {}


class FakeYNAB:
    """Stands in for YNABClient. Reads return YNAB's current data; writes change it."""

    def __init__(self):
        self.plans: dict[str, _Plan] = {}
        self.reads: list[tuple[str, str]] = []  # (method, plan_id) of every read
        self.writes: list[tuple[str, str]] = []  # (method, plan_id) of every write
        self._ids = itertools.count(1)

    # Setup

    def add_plan(self, plan_id: str, name: str) -> _Plan:
        plan = _Plan(plan_id, name)
        self.plans[plan_id] = plan
        return plan

    def add_account(self, plan: _Plan, account_id: str, name: str, type: str) -> None:
        plan.accounts[account_id] = {"name": name, "type": type}
        plan.payees[f"transfer-{account_id}"] = {
            "name": f"Transfer : {name}", "transfer_account_id": account_id,
        }

    def add_transaction(self, plan: _Plan, txn_id: str, **fields) -> None:
        plan.transactions[txn_id] = {
            "date": None, "amount": 0, "memo": None, "cleared": "cleared",
            "approved": True, "account_id": None, "payee_id": None, "category_id": None,
            "transfer_account_id": None, "transfer_transaction_id": None,
            "import_id": None, "deleted": False, **fields,
        }

    def commit(self, plan: _Plan) -> None:
        """Advance server knowledge and stamp every entity whose data changed."""
        plan.knowledge += 1
        for kind, items in self._entities(plan).items():
            for entity_id, model in items.items():
                dump = {k: v for k, v in model.model_dump().items() if k not in DERIVED_NAMES}
                if plan.seen.get((kind, entity_id)) != dump:
                    plan.seen[(kind, entity_id)] = dump
                    plan.changed_at[(kind, entity_id)] = plan.knowledge

    def _new_id(self, prefix: str) -> str:
        return f"{prefix}-new-{next(self._ids)}"

    # What YNAB holds, derived the way YNAB derives it

    def _months(self, plan: _Plan) -> list[str]:
        months = {m for m, _ in plan.assigned} | {CURRENT_MONTH}
        months |= {t["date"][:7] + "-01" for t in plan.transactions.values()}
        return sorted(months)

    def _live_txns(self, plan: _Plan) -> list[dict]:
        return [{"id": i, **t} for i, t in plan.transactions.items() if not t["deleted"]]

    def account_model(self, plan: _Plan, account_id: str) -> Account:
        a = plan.accounts[account_id]
        balance = sum(t["amount"] for t in self._live_txns(plan) if t["account_id"] == account_id)
        return Account(
            id=account_id, name=a["name"], type=a["type"], on_budget=True,
            balance=balance, cleared_balance=balance, uncleared_balance=0,
            transfer_payee_id=f"transfer-{account_id}",
        )

    def category_model(self, plan: _Plan, category_id: str, month: str) -> Category:
        c = plan.categories[category_id]

        def activity_in(m: str) -> int:
            return sum(
                t["amount"] for t in self._live_txns(plan)
                if t["category_id"] == category_id and t["date"][:7] == m[:7]
            )

        # Available carries forward: every earlier month's assigned plus activity.
        balance = sum(
            plan.assigned.get((m, category_id), 0) + activity_in(m)
            for m in self._months(plan) if m <= month
        )
        return Category(
            id=category_id, category_group_id=c["group_id"],
            category_group_name=plan.groups[c["group_id"]]["name"], name=c["name"],
            hidden=False, internal=False, note=c.get("note"),
            budgeted=plan.assigned.get((month, category_id), 0),
            activity=activity_in(month), balance=balance,
        )

    def group_model(self, plan: _Plan, group_id: str, categories: list[Category]) -> CategoryGroup:
        return CategoryGroup(
            id=group_id, name=plan.groups[group_id]["name"], hidden=False,
            internal=False, deleted=False, categories=categories,
        )

    def payee_model(self, plan: _Plan, payee_id: str) -> Payee:
        p = plan.payees[payee_id]
        return Payee(id=payee_id, name=p["name"], transfer_account_id=p.get("transfer_account_id"))

    def _named(self, plan: _Plan, t: dict) -> dict:
        return {
            **t,
            "account_name": plan.accounts[t["account_id"]]["name"],
            "payee_name": plan.payees[t["payee_id"]]["name"] if t["payee_id"] else None,
            "category_name": (
                plan.categories[t["category_id"]]["name"] if t["category_id"] else None
            ),
        }

    def transaction_model(self, plan: _Plan, txn_id: str) -> Transaction:
        return Transaction(**self._named(plan, {"id": txn_id, **plan.transactions[txn_id]}))

    def hybrid_model(self, plan: _Plan, txn_id: str) -> HybridTransaction:
        t = self._named(plan, {"id": txn_id, **plan.transactions[txn_id]})
        return HybridTransaction(**t, type="transaction")

    def scheduled_model(self, plan: _Plan, sched_id: str) -> ScheduledTransaction:
        s = plan.scheduled[sched_id]
        return ScheduledTransaction(
            id=sched_id, date_first=s["date"], date_next=s["date"],
            frequency=s.get("frequency"), amount=s.get("amount", 0), memo=s.get("memo"),
            account_id=s["account_id"], account_name=plan.accounts[s["account_id"]]["name"],
            payee_id=s.get("payee_id"),
            payee_name=plan.payees[s["payee_id"]]["name"] if s.get("payee_id") else None,
            category_id=s.get("category_id"), deleted=s.get("deleted", False),
        )

    def month_model(self, plan: _Plan, month: str) -> MonthDetail:
        cats = [self.category_model(plan, c, month) for c in plan.categories]
        return MonthDetail(
            month=month,
            budgeted=sum(c.budgeted for c in cats),
            activity=sum(c.activity for c in cats),
            categories=cats,
        )

    def month_summary_model(self, plan: _Plan, month: str) -> MonthSummary:
        detail = self.month_model(plan, month)
        return MonthSummary(month=month, budgeted=detail.budgeted, activity=detail.activity)

    def movement_model(self, m: dict) -> MoneyMovement:
        return MoneyMovement(
            id=m["id"], month=m["month"], moved_at=m["moved_at"],
            money_movement_group_id=f"group-{m['id']}", to_category_id=m["category_id"],
            amount=m["amount"],
        )

    def movement_group_model(self, m: dict) -> MoneyMovementGroup:
        return MoneyMovementGroup(
            id=f"group-{m['id']}", group_created_at=m["moved_at"], month=m["month"],
        )

    def plan_model(self, plan: _Plan) -> PlanDetail:
        return PlanDetail(
            id=plan.id, name=plan.name,
            last_modified_on=f"2026-12-03T09:00:00.{plan.knowledge:03d}+00:00",
            first_month=self._months(plan)[0], last_month=self._months(plan)[-1],
            accounts=[self.account_model(plan, a) for a in plan.accounts],
            payees=[self.payee_model(plan, p) for p in plan.payees],
            category_groups=[self.group_model(plan, g, []) for g in plan.groups],
            categories=[self.category_model(plan, c, CURRENT_MONTH) for c in plan.categories],
            months=[self.month_model(plan, m) for m in self._months(plan)],
            transactions=[self.transaction_model(plan, t["id"]) for t in self._live_txns(plan)],
            scheduled_transactions=[
                self.scheduled_model(plan, s) for s, v in plan.scheduled.items()
                if not v.get("deleted")
            ],
        )

    def _entities(self, plan: _Plan) -> dict[str, dict]:
        return {
            "account": {a: self.account_model(plan, a) for a in plan.accounts},
            "group": {g: self.group_model(plan, g, []) for g in plan.groups},
            "category": {
                c: self.category_model(plan, c, CURRENT_MONTH) for c in plan.categories
            },
            "payee": {p: self.payee_model(plan, p) for p in plan.payees},
            "transaction": {t: self.transaction_model(plan, t) for t in plan.transactions},
            "scheduled": {s: self.scheduled_model(plan, s) for s in plan.scheduled},
            "month": {m: self.month_summary_model(plan, m) for m in self._months(plan)},
            "movement": {m["id"]: self.movement_model(m) for m in plan.movements},
            "movement_group": {
                f"group-{m['id']}": self.movement_group_model(m) for m in plan.movements
            },
        }

    def _since(self, plan: _Plan, kind: str, knowledge: int | None) -> list:
        """A full reply omits deleted entities; a delta reply has every change since."""
        items = self._entities(plan)[kind]
        if knowledge is None:
            return [m for m in items.values() if not getattr(m, "deleted", False)]
        return [m for i, m in items.items() if plan.changed_at[(kind, i)] > knowledge]

    def _read(self, method: str, plan_id: str) -> _Plan:
        self.reads.append((method, plan_id))
        return self.plans[plan_id]

    def _write(self, method: str, plan_id: str) -> _Plan:
        self.writes.append((method, plan_id))
        return self.plans[plan_id]

    # Reads (same signatures as YNABClient)

    async def get_plan(self, plan_id):
        return self.plan_model(self._read("get_plan", plan_id))

    async def get_plan_settings(self, plan_id):
        self._read("get_plan_settings", plan_id)
        return PlanSettings(
            date_format=DateFormat(format="MM/DD/YYYY"),
            currency_format=CurrencyFormat(
                iso_code="USD", example_format="123,456.78", decimal_digits=2,
                decimal_separator=".", symbol_first=True, group_separator=",",
                currency_symbol="$", display_symbol=True,
            ),
        )

    async def get_months(self, plan_id, *, last_knowledge_of_server=None):
        plan = self._read("get_months", plan_id)
        return self._since(plan, "month", last_knowledge_of_server), plan.knowledge

    async def get_money_movements(self, plan_id, *, last_knowledge_of_server=None):
        plan = self._read("get_money_movements", plan_id)
        return self._since(plan, "movement", last_knowledge_of_server), plan.knowledge

    async def get_money_movement_groups(self, plan_id, *, last_knowledge_of_server=None):
        plan = self._read("get_money_movement_groups", plan_id)
        return self._since(plan, "movement_group", last_knowledge_of_server), plan.knowledge

    async def get_month(self, month, plan_id):
        return self.month_model(self._read("get_month", plan_id), month)

    async def get_category_for_month(self, month, category_id, plan_id):
        return self.category_model(self._read("get_category_for_month", plan_id), category_id, month)

    async def get_category(self, category_id, plan_id):
        plan = self._read("get_category", plan_id)
        return self.category_model(plan, category_id, CURRENT_MONTH)

    async def get_categories(self, plan_id, *, last_knowledge_of_server=None):
        plan = self._read("get_categories", plan_id)
        cats = self._since(plan, "category", last_knowledge_of_server)
        group_ids = {g.id for g in self._since(plan, "group", last_knowledge_of_server)}
        group_ids |= {c.category_group_id for c in cats}
        groups = [
            self.group_model(plan, g, [c for c in cats if c.category_group_id == g])
            for g in plan.groups if g in group_ids
        ]
        return groups, plan.knowledge

    async def get_accounts(self, plan_id, *, last_knowledge_of_server=None):
        plan = self._read("get_accounts", plan_id)
        return self._since(plan, "account", last_knowledge_of_server), plan.knowledge

    async def get_account(self, account_id, plan_id):
        return self.account_model(self._read("get_account", plan_id), account_id)

    async def get_payees(self, plan_id, *, last_knowledge_of_server=None):
        plan = self._read("get_payees", plan_id)
        return self._since(plan, "payee", last_knowledge_of_server), plan.knowledge

    async def get_payee(self, payee_id, plan_id):
        return self.payee_model(self._read("get_payee", plan_id), payee_id)

    async def get_transactions(self, plan_id, since_date=None, type=None, *, last_knowledge_of_server=None):
        plan = self._read("get_transactions", plan_id)
        txns = self._since(plan, "transaction", last_knowledge_of_server)
        if since_date:
            txns = [t for t in txns if t.date >= since_date]
        return txns, plan.knowledge

    async def get_transaction(self, transaction_id, plan_id):
        return self.transaction_model(self._read("get_transaction", plan_id), transaction_id)

    async def get_transactions_by_month(self, month, plan_id, since_date=None, type=None):
        plan = self._read("get_transactions_by_month", plan_id)
        txns = [
            self.transaction_model(plan, t["id"]) for t in self._live_txns(plan)
            if t["date"][:7] == month[:7]
        ]
        return txns, plan.knowledge

    async def get_transactions_by_payee(self, payee_id, plan_id, since_date=None, type=None):
        plan = self._read("get_transactions_by_payee", plan_id)
        return [
            self.hybrid_model(plan, t["id"]) for t in self._live_txns(plan)
            if t["payee_id"] == payee_id and t["date"] >= (since_date or "")
        ]

    async def get_transactions_by_category(self, category_id, plan_id, since_date=None, type=None):
        plan = self._read("get_transactions_by_category", plan_id)
        return [
            self.hybrid_model(plan, t["id"]) for t in self._live_txns(plan)
            if t["category_id"] == category_id and t["date"] >= (since_date or "")
        ]

    async def get_scheduled_transactions(self, plan_id, *, last_knowledge_of_server=None):
        plan = self._read("get_scheduled_transactions", plan_id)
        return self._since(plan, "scheduled", last_knowledge_of_server), plan.knowledge

    async def get_scheduled_transaction(self, scheduled_transaction_id, plan_id):
        plan = self._read("get_scheduled_transaction", plan_id)
        return self.scheduled_model(plan, scheduled_transaction_id)

    # Writes (same signatures as YNABClient)

    def _store_transaction(self, plan: _Plan, txn: dict) -> str:
        txn_id = self._new_id("txn")
        if txn.get("payee_name") and not txn.get("payee_id"):
            payee_id = self._new_id("payee")
            plan.payees[payee_id] = {"name": txn["payee_name"]}
            txn = {**txn, "payee_id": payee_id}
        fields = {k: v for k, v in txn.items() if k not in ("payee_name", "subtransactions")}
        self.add_transaction(plan, txn_id, **fields)
        return txn_id

    def _apply_transaction_update(self, plan: _Plan, txn_id: str, changes: dict) -> None:
        txn = plan.transactions[txn_id]
        for key, value in changes.items():
            if key in txn and key != "id":
                txn[key] = value
        # YNAB keeps both sides of a transfer in step.
        other_id = txn["transfer_transaction_id"]
        if other_id:
            other = plan.transactions[other_id]
            if "amount" in changes:
                other["amount"] = -changes["amount"]
            if "date" in changes:
                other["date"] = changes["date"]

    async def create_account(self, account, plan_id):
        plan = self._write("create_account", plan_id)
        account_id = self._new_id("acct")
        self.add_account(plan, account_id, account["name"], account["type"])
        if account["balance"]:
            plan.payees.setdefault("payee-start", {"name": "Starting Balance"})
            self._store_transaction(plan, {
                "account_id": account_id, "date": "2026-12-03",
                "amount": account["balance"], "payee_id": "payee-start",
            })
        self.commit(plan)
        return self.account_model(plan, account_id)

    async def create_transaction(self, transaction, plan_id):
        plan = self._write("create_transaction", plan_id)
        txn_id = self._store_transaction(plan, transaction)
        self.commit(plan)
        return self.transaction_model(plan, txn_id)

    async def create_transactions(self, transactions, plan_id):
        plan = self._write("create_transactions", plan_id)
        ids = [self._store_transaction(plan, t) for t in transactions]
        self.commit(plan)
        return [self.transaction_model(plan, i) for i in ids]

    async def update_transaction(self, transaction_id, transaction, plan_id):
        plan = self._write("update_transaction", plan_id)
        self._apply_transaction_update(plan, transaction_id, transaction)
        self.commit(plan)
        return self.transaction_model(plan, transaction_id)

    async def update_transactions(self, transactions, plan_id):
        plan = self._write("update_transactions", plan_id)
        for t in transactions:
            self._apply_transaction_update(plan, t["id"], t)
        self.commit(plan)
        return [self.transaction_model(plan, t["id"]) for t in transactions]

    async def delete_transaction(self, transaction_id, plan_id):
        plan = self._write("delete_transaction", plan_id)
        txn = plan.transactions[transaction_id]
        txn["deleted"] = True
        if txn["transfer_transaction_id"]:
            plan.transactions[txn["transfer_transaction_id"]]["deleted"] = True
        self.commit(plan)
        return self.transaction_model(plan, transaction_id)

    async def import_transactions(self, plan_id):
        plan = self._write("import_transactions", plan_id)
        first_account = next(iter(plan.accounts))
        txn_id = self._store_transaction(plan, {
            "account_id": first_account, "date": "2026-12-03", "amount": -15000,
            "payee_name": "Bank Import", "cleared": "cleared", "approved": False,
        })
        self.commit(plan)
        return [txn_id]

    async def create_category(self, category, plan_id):
        plan = self._write("create_category", plan_id)
        category_id = self._new_id("cat")
        plan.categories[category_id] = {
            "name": category["name"], "group_id": category["category_group_id"],
            "note": category.get("note"),
        }
        self.commit(plan)
        return self.category_model(plan, category_id, CURRENT_MONTH)

    async def update_category(self, category_id, category, plan_id):
        plan = self._write("update_category", plan_id)
        c = plan.categories[category_id]
        if "name" in category:
            c["name"] = category["name"]
        if "note" in category:
            c["note"] = category["note"]
        if "category_group_id" in category:
            c["group_id"] = category["category_group_id"]
        self.commit(plan)
        return self.category_model(plan, category_id, CURRENT_MONTH)

    async def create_category_group(self, category_group, plan_id):
        plan = self._write("create_category_group", plan_id)
        group_id = self._new_id("grp")
        plan.groups[group_id] = {"name": category_group["name"]}
        self.commit(plan)
        return self.group_model(plan, group_id, [])

    async def update_category_group(self, category_group_id, category_group, plan_id):
        plan = self._write("update_category_group", plan_id)
        plan.groups[category_group_id]["name"] = category_group["name"]
        self.commit(plan)
        return self.group_model(plan, category_group_id, [])

    async def update_category_for_month(self, month, category_id, budgeted, plan_id):
        plan = self._write("update_category_for_month", plan_id)
        moved = budgeted - plan.assigned.get((month, category_id), 0)
        plan.assigned[(month, category_id)] = budgeted
        plan.movements.append({
            "id": self._new_id("move"), "month": month, "category_id": category_id,
            "amount": moved, "moved_at": "2026-12-03T09:30:00Z",
        })
        self.commit(plan)
        return self.category_model(plan, category_id, month)

    async def create_payee(self, payee, plan_id):
        plan = self._write("create_payee", plan_id)
        payee_id = self._new_id("payee")
        plan.payees[payee_id] = {"name": payee["name"]}
        self.commit(plan)
        return self.payee_model(plan, payee_id)

    async def update_payee(self, payee_id, payee, plan_id):
        plan = self._write("update_payee", plan_id)
        plan.payees[payee_id]["name"] = payee["name"]
        self.commit(plan)
        return self.payee_model(plan, payee_id)

    async def create_scheduled_transaction(self, scheduled_transaction, plan_id):
        plan = self._write("create_scheduled_transaction", plan_id)
        sched_id = self._new_id("sched")
        plan.scheduled[sched_id] = dict(scheduled_transaction)
        self.commit(plan)
        return self.scheduled_model(plan, sched_id)

    async def update_scheduled_transaction(self, scheduled_transaction_id, scheduled_transaction, plan_id):
        plan = self._write("update_scheduled_transaction", plan_id)
        plan.scheduled[scheduled_transaction_id].update(scheduled_transaction)
        self.commit(plan)
        return self.scheduled_model(plan, scheduled_transaction_id)

    async def delete_scheduled_transaction(self, scheduled_transaction_id, plan_id):
        plan = self._write("delete_scheduled_transaction", plan_id)
        plan.scheduled[scheduled_transaction_id]["deleted"] = True
        self.commit(plan)
        return self.scheduled_model(plan, scheduled_transaction_id)


# ── Plan data ─────────────────────────────────────────────────

# Ids each plan uses, so the same writes and reads run against either plan.
IDS = {
    FAMILY: {
        "account": "acct-checking", "group": "grp-food", "category": "cat-groceries",
        "payee": "payee-grocer", "transaction": "txn-market", "scheduled": "sched-allowance",
    },
    BUSINESS: {
        "account": "acct-operating", "group": "grp-operations", "category": "cat-supplies",
        "payee": "payee-paper", "transaction": "txn-paper", "scheduled": "sched-software",
    },
}


def _seed_family(ynab: FakeYNAB) -> None:
    plan = ynab.add_plan(FAMILY, "Family")
    ynab.add_account(plan, "acct-checking", "Checking", "checking")
    ynab.add_account(plan, "acct-savings", "Savings", "savings")
    plan.groups["grp-food"] = {"name": "Food"}
    plan.categories["cat-groceries"] = {"name": "Groceries", "group_id": "grp-food"}
    plan.categories["cat-dining"] = {"name": "Dining Out", "group_id": "grp-food"}
    plan.payees["payee-grocer"] = {"name": "Corner Grocer"}
    plan.payees["payee-start"] = {"name": "Starting Balance"}
    plan.assigned[(MARCH, "cat-groceries")] = 100000
    plan.assigned[(APRIL, "cat-groceries")] = 100000
    plan.movements += [
        {"id": "move-march", "month": MARCH, "category_id": "cat-groceries",
         "amount": 100000, "moved_at": "2026-03-01T08:00:00Z"},
        {"id": "move-april", "month": APRIL, "category_id": "cat-groceries",
         "amount": 100000, "moved_at": "2026-04-01T08:00:00Z"},
    ]
    ynab.add_transaction(plan, "txn-start", date="2026-01-01", amount=1500000,
                         account_id="acct-checking", payee_id="payee-start")
    ynab.add_transaction(plan, "txn-march", date="2026-03-10", amount=-60000,
                         account_id="acct-checking", payee_id="payee-grocer",
                         category_id="cat-groceries")
    ynab.add_transaction(plan, "txn-market", date="2026-12-01", amount=-32000,
                         account_id="acct-checking", payee_id="payee-grocer",
                         category_id="cat-groceries")
    ynab.add_transaction(plan, "tr-out", date="2026-12-01", amount=-200000,
                         account_id="acct-checking", payee_id="transfer-acct-savings",
                         transfer_account_id="acct-savings", transfer_transaction_id="tr-in")
    ynab.add_transaction(plan, "tr-in", date="2026-12-01", amount=200000,
                         account_id="acct-savings", payee_id="transfer-acct-checking",
                         transfer_account_id="acct-checking", transfer_transaction_id="tr-out")
    plan.scheduled["sched-allowance"] = {
        "account_id": "acct-checking", "date": "2027-01-01", "amount": -20000,
        "frequency": "weekly", "payee_id": "payee-grocer", "category_id": "cat-groceries",
    }
    ynab.commit(plan)


def _seed_business(ynab: FakeYNAB) -> None:
    plan = ynab.add_plan(BUSINESS, "Business")
    ynab.add_account(plan, "acct-operating", "Operating", "checking")
    plan.groups["grp-operations"] = {"name": "Operations"}
    plan.categories["cat-supplies"] = {"name": "Office Supplies", "group_id": "grp-operations"}
    plan.payees["payee-paper"] = {"name": "Paper Supply Co"}
    plan.payees["payee-start"] = {"name": "Starting Balance"}
    plan.assigned[(DECEMBER, "cat-supplies")] = 250000
    plan.movements.append({"id": "move-supplies", "month": DECEMBER, "category_id": "cat-supplies",
                           "amount": 250000, "moved_at": "2026-12-01T08:00:00Z"})
    ynab.add_transaction(plan, "txn-opening", date="2026-01-01", amount=5000000,
                         account_id="acct-operating", payee_id="payee-start")
    ynab.add_transaction(plan, "txn-paper", date="2026-12-01", amount=-48000,
                         account_id="acct-operating", payee_id="payee-paper",
                         category_id="cat-supplies")
    plan.scheduled["sched-software"] = {
        "account_id": "acct-operating", "date": "2027-01-01", "amount": -99000,
        "frequency": "monthly", "payee_id": "payee-paper", "category_id": "cat-supplies",
    }
    ynab.commit(plan)


# Every CacheService write, made through its server tool. Each changes YNAB's data.
WRITES = {
    "create_account": lambda p, ids: tools.create_account(
        plan_id=p, name="Petty Cash", type="cash", balance=50.0),
    "create_transaction": lambda p, ids: tools.create_transaction(
        plan_id=p, account_id=ids["account"], date="2026-12-02", amount=-12.0,
        payee_id=ids["payee"], category_id=ids["category"]),
    "create_transactions": lambda p, ids: tools.create_transactions(
        plan_id=p, account_id=ids["account"], transactions=[{
            "date": "2026-12-02", "amount": -8.0, "payee_id": ids["payee"],
            "category_id": ids["category"],
        }]),
    "update_transaction": lambda p, ids: tools.update_transaction(
        plan_id=p, transaction_id=ids["transaction"], memo="weekly shop"),
    "update_transactions": lambda p, ids: tools.update_transactions(
        plan_id=p, transactions=[{"id": ids["transaction"], "amount": -35.0}]),
    "import_transactions": lambda p, ids: tools.import_transactions(plan_id=p),
    "create_category": lambda p, ids: tools.create_category(
        plan_id=p, category_group_id=ids["group"], name="Gifts"),
    "update_category": lambda p, ids: tools.update_category(
        plan_id=p, category_id=ids["category"], note="Every week"),
    "create_category_group": lambda p, ids: tools.create_category_group(
        plan_id=p, name="Savings Goals"),
    "update_category_group": lambda p, ids: tools.update_category_group(
        plan_id=p, category_group_id=ids["group"], name="Household"),
    "update_category_for_month": lambda p, ids: tools.update_category_for_month(
        category_id=ids["category"], month=DECEMBER, budgeted=80.0, plan_id=p),
    "create_payee": lambda p, ids: tools.create_payee(plan_id=p, name="Farmers Market"),
    "update_payee": lambda p, ids: tools.update_payee(
        plan_id=p, payee_id=ids["payee"], name="Neighborhood Market"),
    "create_scheduled_transaction": lambda p, ids: tools.create_scheduled_transaction(
        plan_id=p, account_id=ids["account"], date="2027-01-15", amount=-25.0,
        payee_id=ids["payee"], category_id=ids["category"], frequency="monthly"),
    "update_scheduled_transaction": lambda p, ids: tools.update_scheduled_transaction(
        plan_id=p, scheduled_transaction_id=ids["scheduled"], account_id=ids["account"],
        date="2027-01-01", amount=-30.0),
    "delete_scheduled_transaction": lambda p, ids: tools.delete_scheduled_transaction(
        scheduled_transaction_id=ids["scheduled"], plan_id=p),
    "delete_transaction": lambda p, ids: tools.delete_transaction(
        transaction_id=ids["transaction"], plan_id=p),
}

# Reads covering every kind of cached data: TTL responses and delta-synced lists.
PLAN_READS = [
    lambda p, ids: tools.get_plan(plan_id=p),
    lambda p, ids: tools.get_month(month=DECEMBER, plan_id=p),
    lambda p, ids: tools.get_category_for_month(
        category_id=ids["category"], month=DECEMBER, plan_id=p),
    lambda p, ids: tools.get_transactions_by_month(month=DECEMBER, plan_id=p),
    lambda p, ids: tools.get_transactions_by_payee(payee_id=ids["payee"], plan_id=p),
    lambda p, ids: tools.get_transactions_by_category(category_id=ids["category"], plan_id=p),
    lambda p, ids: tools.list_accounts(plan_id=p),
    lambda p, ids: tools.get_account(account_id=ids["account"], plan_id=p),
    lambda p, ids: tools.list_categories(plan_id=p),
    lambda p, ids: tools.get_category(category_id=ids["category"], plan_id=p),
    lambda p, ids: tools.list_transactions(plan_id=p),
    lambda p, ids: tools.get_transaction(transaction_id=ids["transaction"], plan_id=p),
    lambda p, ids: tools.list_payees(plan_id=p),
    lambda p, ids: tools.list_scheduled_transactions(plan_id=p),
    lambda p, ids: tools.list_months(plan_id=p),
    lambda p, ids: tools.get_plan_settings(plan_id=p),
    lambda p, ids: tools.list_money_movements(plan_id=p),
    lambda p, ids: tools.list_money_movement_groups(plan_id=p),
    lambda p, ids: tools.get_money_movements_for_month(month=DECEMBER, plan_id=p),
    lambda p, ids: tools.get_money_movement_groups_for_month(month=DECEMBER, plan_id=p),
]


# ── Fixtures and helpers ──────────────────────────────────────


@pytest.fixture
def run():
    """One event loop per scenario; returns a function that runs a coroutine on it."""
    loop = asyncio.new_event_loop()
    yield loop.run_until_complete
    loop.close()


@pytest.fixture
def ynab(run, tmp_path, monkeypatch):
    """The fake YNAB, wired to the real server tools through a real CacheService."""
    db_path = str(tmp_path / "cache.db")
    db_engine._engine = None
    db_engine._session_factory = None
    run(init_db(db_path))
    fake = FakeYNAB()
    _seed_family(fake)
    _seed_business(fake)
    # The settings users run with; no .env.local, so nothing overrides the defaults.
    settings = Settings(_env_file=None, YNAB_API_KEY="dummy", cache_db_path=db_path)
    monkeypatch.setattr(_shared, "cache", CacheService(fake, settings))
    monkeypatch.setattr(_shared, "_db_initialized", True)
    yield fake
    run(db_engine._engine.dispose())
    db_engine._engine = None
    db_engine._session_factory = None


@pytest.fixture
def ctx():
    return {}


def _call(run, ynab: FakeYNAB, coro):
    """Run one tool call; return its parsed result and the YNAB reads it made."""
    before = len(ynab.reads)
    result = json.loads(run(coro))
    assert not (isinstance(result, dict) and "error" in result), result
    return result, ynab.reads[before:]


def _groceries(month: dict) -> dict:
    [groceries] = [c for c in month["categories"] if c["name"] == "Groceries"]
    return groceries


def _assert_fresh(reads, plan_id: str, methods: set[str]) -> None:
    """The read reached YNAB for this data, rather than being served from the cache."""
    assert any(m in methods and p == plan_id for m, p in reads), (
        f"expected a YNAB call to one of {sorted(methods)} for {plan_id}, got {reads}"
    )


# ── Scenario: A new assigned amount shows up immediately ──────


@given("the server has already shown December 2026 with Groceries at $0 assigned")
def shown_december(run, ynab):
    month, reads = _call(run, ynab, tools.get_month(month=DECEMBER, plan_id=FAMILY))
    groceries, _ = _call(run, ynab, tools.get_category_for_month(
        category_id="cat-groceries", month=DECEMBER, plan_id=FAMILY))
    assert reads == [("get_month", FAMILY)]
    assert _groceries(month)["budgeted"] == 0.0
    assert groceries["budgeted"] == 0.0


@when("I assign $80 to Groceries for December 2026 through the server")
def assign_80(run, ynab):
    _call(run, ynab, tools.update_category_for_month(
        category_id="cat-groceries", month=DECEMBER, budgeted=80.0, plan_id=FAMILY))
    assert ynab.plans[FAMILY].assigned[(DECEMBER, "cat-groceries")] == 80000


@then("the next read of December 2026 shows Groceries at $80 assigned")
def december_shows_80(run, ynab):
    month, _ = _call(run, ynab, tools.get_month(month=DECEMBER, plan_id=FAMILY))
    groceries, _ = _call(run, ynab, tools.get_category_for_month(
        category_id="cat-groceries", month=DECEMBER, plan_id=FAMILY))
    assert month["month"] == DECEMBER
    assert _groceries(month)["budgeted"] == 80.0
    assert groceries["id"] == "cat-groceries"
    assert groceries["budgeted"] == 80.0


# ── Scenario: Changing one month refreshes the other months too ──


@given("the server has already shown March and April 2026")
def shown_march_april(run, ynab):
    march, _ = _call(run, ynab, tools.get_month(month=MARCH, plan_id=FAMILY))
    april, _ = _call(run, ynab, tools.get_month(month=APRIL, plan_id=FAMILY))
    april_groceries, _ = _call(run, ynab, tools.get_category_for_month(
        category_id="cat-groceries", month=APRIL, plan_id=FAMILY))
    assert _groceries(march)["balance"] == 40.0
    assert _groceries(april)["balance"] == 140.0
    assert april_groceries["balance"] == 140.0


@when("I change an assigned amount in March 2026")
def change_march(run, ynab):
    _call(run, ynab, tools.update_category_for_month(
        category_id="cat-groceries", month=MARCH, budgeted=120.0, plan_id=FAMILY))


@then("the next read of April 2026 comes fresh from YNAB, because balances carry forward")
def april_fresh(run, ynab):
    april, month_reads = _call(run, ynab, tools.get_month(month=APRIL, plan_id=FAMILY))
    april_groceries, category_reads = _call(run, ynab, tools.get_category_for_month(
        category_id="cat-groceries", month=APRIL, plan_id=FAMILY))
    _assert_fresh(month_reads, FAMILY, {"get_month"})
    _assert_fresh(category_reads, FAMILY, {"get_category_for_month"})
    # March now leaves 120 - 60 = 60 available, carried into April's 100.
    assert _groceries(april)["budgeted"] == 100.0
    assert _groceries(april)["balance"] == 160.0
    assert april_groceries["budgeted"] == 100.0
    assert april_groceries["balance"] == 160.0


# ── Scenario: A new transaction shows up in every list and balance right away ──

# Every transaction list the server offers, each listing December's Groceries spending.
TRANSACTION_LISTS = {
    "by month": lambda: tools.get_transactions_by_month(month=DECEMBER, plan_id=FAMILY),
    "by category": lambda: tools.get_transactions_by_category(
        category_id="cat-groceries", plan_id=FAMILY),
    "by payee": lambda: tools.get_transactions_by_payee(payee_id="payee-grocer", plan_id=FAMILY),
    "by account": lambda: tools.get_transactions_by_account(
        account_id="acct-checking", plan_id=FAMILY),
    "all": lambda: tools.list_transactions(plan_id=FAMILY),
}
LISTED_BEFORE = {
    "by month": ["tr-in", "tr-out", "txn-market"],
    "by category": ["txn-march", "txn-market"],
    "by payee": ["txn-march", "txn-market"],
    "by account": ["tr-out", "txn-march", "txn-market", "txn-start"],
    "all": ["tr-in", "tr-out", "txn-march", "txn-market", "txn-start"],
}


@given("the server has already shown the month's transactions, an account and a category")
def shown_month_account_category(run, ynab):
    for name, read in TRANSACTION_LISTS.items():
        txns, _ = _call(run, ynab, read())
        assert sorted(t["id"] for t in txns) == LISTED_BEFORE[name], name
    account, _ = _call(run, ynab, tools.get_account(account_id="acct-checking", plan_id=FAMILY))
    category, _ = _call(run, ynab, tools.get_category(category_id="cat-groceries", plan_id=FAMILY))
    month, _ = _call(run, ynab, tools.get_month(month=DECEMBER, plan_id=FAMILY))
    category_month, _ = _call(run, ynab, tools.get_category_for_month(
        category_id="cat-groceries", month=DECEMBER, plan_id=FAMILY))
    assert account["balance"] == 1208.0
    assert category["activity"] == -32.0
    assert _groceries(month)["activity"] == -32.0
    assert category_month["activity"] == -32.0


@when("I create a transaction in that account and category")
def create_in_account_and_category(run, ynab, ctx):
    created, _ = _call(run, ynab, tools.create_transaction(
        plan_id=FAMILY, account_id="acct-checking", date="2026-12-02", amount=-45.5,
        payee_id="payee-grocer", category_id="cat-groceries"))
    ctx["created_id"] = created["id"]


@then("the month's transaction list includes it")
def month_list_includes_it(run, ynab, ctx):
    for name, read in TRANSACTION_LISTS.items():
        txns, _ = _call(run, ynab, read())
        assert sorted(t["id"] for t in txns) == sorted(LISTED_BEFORE[name] + [ctx["created_id"]]), name
        [created] = [t for t in txns if t["id"] == ctx["created_id"]]
        assert created["date"] == "2026-12-02", name
        assert created["amount"] == -45.5, name
        assert created["account_id"] == "acct-checking", name
        assert created["category_id"] == "cat-groceries", name
        assert created["payee_name"] == "Corner Grocer", name


@then("the account balance and the category activity come fresh from YNAB")
def balance_and_activity_fresh(run, ynab):
    account, account_reads = _call(
        run, ynab, tools.get_account(account_id="acct-checking", plan_id=FAMILY))
    category, category_reads = _call(
        run, ynab, tools.get_category(category_id="cat-groceries", plan_id=FAMILY))
    month, month_reads = _call(run, ynab, tools.get_month(month=DECEMBER, plan_id=FAMILY))
    category_month, category_month_reads = _call(run, ynab, tools.get_category_for_month(
        category_id="cat-groceries", month=DECEMBER, plan_id=FAMILY))
    # 1500 - 60 - 32 - 200 - 45.50
    assert account["balance"] == 1162.5
    _assert_fresh(account_reads, FAMILY, {"get_accounts", "get_account"})
    # -32 - 45.50 in December
    assert category["activity"] == -77.5
    _assert_fresh(category_reads, FAMILY, {"get_categories", "get_category"})
    assert _groceries(month)["activity"] == -77.5
    _assert_fresh(month_reads, FAMILY, {"get_month"})
    assert category_month["activity"] == -77.5
    _assert_fresh(category_month_reads, FAMILY, {"get_category_for_month"})


# ── Scenario: Changing one side of a transfer refreshes the other side ──


@given("the server has already shown both sides of a transfer")
def shown_transfer(run, ynab):
    out, _ = _call(run, ynab, tools.get_transaction(transaction_id="tr-out", plan_id=FAMILY))
    into, _ = _call(run, ynab, tools.get_transaction(transaction_id="tr-in", plan_id=FAMILY))
    assert (out["account_id"], out["amount"]) == ("acct-checking", -200.0)
    assert (into["account_id"], into["amount"]) == ("acct-savings", 200.0)


@when("I change one side")
def change_one_side(run, ynab):
    _call(run, ynab, tools.update_transaction(
        plan_id=FAMILY, transaction_id="tr-out", amount=-250.0))


@then("the next read of the other side comes fresh from YNAB")
def other_side_fresh(run, ynab):
    into, reads = _call(run, ynab, tools.get_transaction(transaction_id="tr-in", plan_id=FAMILY))
    _assert_fresh(reads, FAMILY, {"get_transactions", "get_transaction"})
    assert into["id"] == "tr-in"
    assert into["amount"] == 250.0


# ── Scenario: Renaming a payee refreshes the transactions that show its name ──


@given("the server has already shown transactions for a payee")
def shown_payee_transactions(run, ynab):
    by_payee, _ = _call(run, ynab, tools.get_transactions_by_payee(
        payee_id="payee-grocer", plan_id=FAMILY))
    one, _ = _call(run, ynab, tools.get_transaction(transaction_id="txn-market", plan_id=FAMILY))
    every, _ = _call(run, ynab, tools.list_transactions(plan_id=FAMILY))
    assert sorted(t["id"] for t in by_payee) == ["txn-march", "txn-market"]
    assert {t["payee_name"] for t in by_payee} == {"Corner Grocer"}
    assert one["payee_name"] == "Corner Grocer"
    assert {t["payee_name"] for t in every if t["payee_id"] == "payee-grocer"} == {"Corner Grocer"}


@when("I rename that payee through the server")
def rename_payee(run, ynab, ctx):
    _call(run, ynab, tools.update_payee(
        plan_id=FAMILY, payee_id="payee-grocer", name="Neighborhood Market"))
    ctx["reads_at_rename"] = len(ynab.reads)


@then("the next read of those transactions shows the new name")
def payee_transactions_renamed(run, ynab):
    # Every read the Given showed. No YNAB call is required: YNAB's delta does
    # not re-send renamed transactions, so the server rewrites cached names.
    by_payee, _ = _call(run, ynab, tools.get_transactions_by_payee(
        payee_id="payee-grocer", plan_id=FAMILY))
    assert sorted(t["id"] for t in by_payee) == ["txn-march", "txn-market"]
    assert {t["payee_name"] for t in by_payee} == {"Neighborhood Market"}
    one, _ = _call(
        run, ynab, tools.get_transaction(transaction_id="txn-market", plan_id=FAMILY))
    assert one["payee_name"] == "Neighborhood Market"
    every, _ = _call(run, ynab, tools.list_transactions(plan_id=FAMILY))
    assert sorted(t["id"] for t in every if t["payee_id"] == "payee-grocer") == [
        "txn-march", "txn-market"]
    assert {t["payee_name"] for t in every if t["payee_id"] == "payee-grocer"} == {
        "Neighborhood Market"}


# ── Scenario: The full plan export is refreshed after any change ──


@given("the server has already shown the full plan export")
def shown_plan_export(run, ynab):
    export, _ = _call(run, ynab, tools.get_plan(plan_id=FAMILY))
    assert export["name"] == "Family"


@when("I make any change through the server")
def make_every_change(run, ynab, ctx):
    # "Any change": every kind of write, each followed by its next export read.
    assert set(WRITES) == {
        name for name in vars(CacheService)
        if name.startswith(("create_", "update_", "delete_", "import_"))
    }
    ctx["export_reads"] = []
    for name, write in WRITES.items():
        _call(run, ynab, write(FAMILY, IDS[FAMILY]))
        assert ynab.writes[-1] == (name, FAMILY)
        expected = json.loads(_shared.serialize(ynab.plan_model(ynab.plans[FAMILY])))
        export, reads = _call(run, ynab, tools.get_plan(plan_id=FAMILY))
        ctx["export_reads"].append((name, export, reads, expected))


@then("the next plan export comes fresh from YNAB")
def plan_export_fresh(ctx):
    assert len(ctx["export_reads"]) == len(WRITES)
    for name, export, reads, expected in ctx["export_reads"]:
        assert reads == [("get_plan", FAMILY)], f"after {name}: {reads}"
        assert export == expected, f"after {name}, the export is not YNAB's current one"


# ── Scenario: A change to one plan never clears another plan ──


@given("the server has already shown data for my family plan and my business plan")
def shown_both_plans(run, ynab, ctx):
    ctx["family_shown"] = []
    for plan_id in (FAMILY, BUSINESS):
        for read in PLAN_READS:
            result, _ = _call(run, ynab, read(plan_id, IDS[plan_id]))
            if plan_id == FAMILY:
                ctx["family_shown"].append(result)


@when("I make a change in the business plan")
def change_business(run, ynab):
    for name, write in WRITES.items():
        _call(run, ynab, write(BUSINESS, IDS[BUSINESS]))
        assert ynab.writes[-1] == (name, BUSINESS)


@then("the family plan's data is still served without asking YNAB again")
def family_still_cached(run, ynab, ctx):
    before = len(ynab.reads)
    shown_again = [
        _call(run, ynab, read(FAMILY, IDS[FAMILY]))[0] for read in PLAN_READS
    ]
    assert ynab.reads[before:] == []
    assert shown_again == ctx["family_shown"]
