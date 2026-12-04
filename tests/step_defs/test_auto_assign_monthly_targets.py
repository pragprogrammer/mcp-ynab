"""Step definitions for auto_assign_monthly_targets.feature.

The real tool runs through the real CacheService, the real YNABClient and a
real temporary SQLite cache. Only YNAB's HTTP API is faked: FakeYNAB answers
the client's requests through httpx.MockTransport, holds each category's
budgeted and goal_under_funded for the month, and applies PATCHes the way YNAB
does. The Then steps check what the budget in FakeYNAB ends up holding, not
only what the tool returned.

pytest-bdd steps are sync and the code is async, so each scenario gets one
event loop and every coroutine (database setup included) runs on it. The
aiosqlite engine stays bound to that single loop for the whole scenario.
"""

import asyncio
import copy
import json
from datetime import date, datetime, timezone
from decimal import Decimal

import httpx
import pytest
from pytest_bdd import given, parsers, scenario, scenarios, then, when

import src.db.engine as db_engine
from src.cache.service import CacheService
from src.db.engine import init_db
from src.server import _shared
from src.server._shared import resolve_month
from src.server.categories import auto_assign_monthly_targets
from src.server.months import get_month
from src.ynab_client import YNABClient

FEATURE = "../features/auto_assign_monthly_targets.feature"


# The month can reach the confirm call two ways: the preview's month string, or
# 'current' (resolved from the local clock). Both must write to the previewed month.
@pytest.mark.parametrize("month_passed_as", ["preview month", "current"])
@scenario(FEATURE, "Confirming applies exactly what the preview showed, to the month it showed")
def test_confirming_applies_exactly_what_the_preview_showed_to_the_month_it_showed(
    month_passed_as,
):
    pass


# Binds every other scenario; the one bound above is left as it is.
scenarios(FEATURE)

PLAN_ID = "plan-1"
MONEY = r"\$[\d,]+"

# Target wording in the feature -> YNAB goal fields.
_TARGET_KINDS = {
    "weekly": {"goal_type": "NEED", "goal_cadence": 2, "goal_cadence_frequency": 1},
    "monthly": {"goal_type": "NEED", "goal_cadence": 1, "goal_cadence_frequency": 1},
    "yearly": {"goal_type": "NEED", "goal_cadence": 13, "goal_cadence_frequency": 1},
    "savings": {"goal_type": "TB", "goal_cadence": None, "goal_cadence_frequency": None},
}


def mu(text: str) -> int:
    """'$1,600' -> 1600000 milliunits."""
    return int(Decimal(text.replace("$", "").replace(",", "")) * 1000)


def dollars(milliunits: int) -> float:
    return milliunits / 1000


def mu_of(amount: float) -> int:
    """A dollar float from the tool's output -> milliunits."""
    return int(Decimal(str(amount)) * 1000)


def slug(name: str) -> str:
    return "".join(ch if ch.isalnum() else "-" for ch in name.lower()).strip("-")


# ── Fake YNAB ────────────────────────────────────────────────


class FakeYNAB:
    """A small stateful YNAB: one plan, one month, category groups and categories."""

    def __init__(self, month: str):
        self.month = month
        self.to_be_budgeted = 0
        self.groups: dict[str, dict] = {}
        self.categories: dict[str, dict] = {}  # insertion order = YNAB's order
        self.knowledge = 1
        self.patches: list[dict] = []  # every PATCH attempt, failed ones included
        self.fail_patch_number: int | None = None
        self.fail_reason = "Too many requests"
        # YNAB resolves a literal 'current' month by its own UTC clock.
        self.utc_current_month = datetime.now(timezone.utc).date().replace(day=1).isoformat()
        self.add_group("Everyday Expenses")

    # Setup helpers

    def add_group(self, name: str, *, hidden=False, deleted=False, internal=False) -> str:
        group_id = f"grp-{slug(name)}"
        self.groups[group_id] = {
            "id": group_id, "name": name, "hidden": hidden,
            "deleted": deleted, "internal": internal,
        }
        return group_id

    def add_category(
        self, name: str, *, needed: int, budgeted: int = 0,
        group: str = "Everyday Expenses", goal_target: int | None = None,
        target_kind: str = "monthly", **flags,
    ) -> dict:
        group_id = f"grp-{slug(group)}"
        goal = _TARGET_KINDS[target_kind]
        cat = {
            "id": f"cat-{slug(name)}",
            "category_group_id": group_id,
            "category_group_name": self.groups[group_id]["name"],
            "name": name,
            "hidden": False,
            "internal": False,
            "original_category_group_id": None,
            "note": None,
            "budgeted": budgeted,
            "activity": 0,
            "balance": budgeted,
            "goal_type": goal["goal_type"],
            "goal_needs_whole_amount": None,
            "goal_day": None,
            "goal_cadence": goal["goal_cadence"],
            "goal_cadence_frequency": goal["goal_cadence_frequency"],
            "goal_creation_month": "2026-01-01",
            "goal_target": goal_target if goal_target is not None else budgeted + needed,
            "goal_target_month": None,
            "goal_target_date": None,
            "goal_percentage_complete": None,
            "goal_months_to_budget": None,
            "goal_under_funded": needed,
            "goal_overall_funded": budgeted,
            "goal_overall_left": needed,
            "goal_snoozed_at": None,
            "deleted": False,
        }
        cat.update(flags)
        self.categories[cat["id"]] = cat
        self.knowledge += 1
        return cat

    def change_in_app(self, category_id: str, budgeted: int) -> None:
        """What happens when the user assigns money in the YNAB app."""
        self._apply(self.categories[category_id], budgeted)

    def by_name(self, name: str) -> dict:
        matches = [c for c in self.categories.values() if c["name"] == name]
        assert len(matches) == 1, f"expected one category named {name!r}, got {len(matches)}"
        return matches[0]

    def snapshot(self) -> dict:
        return {
            "to_be_budgeted": self.to_be_budgeted,
            "categories": copy.deepcopy(self.categories),
        }

    # YNAB behaviour

    def _apply(self, cat: dict, budgeted: int) -> None:
        delta = budgeted - cat["budgeted"]
        cat["budgeted"] = budgeted
        cat["balance"] += delta
        cat["goal_overall_funded"] += delta
        if cat["goal_under_funded"] is not None:
            cat["goal_under_funded"] = max(0, cat["goal_under_funded"] - delta)
            cat["goal_overall_left"] = cat["goal_under_funded"]
        self.to_be_budgeted -= delta
        self.knowledge += 1

    def _month_json(self) -> dict:
        return {
            "month": self.month,
            "note": None,
            "income": 0,
            "budgeted": sum(c["budgeted"] for c in self.categories.values()),
            "activity": 0,
            "to_be_budgeted": self.to_be_budgeted,
            "age_of_money": None,
            "deleted": False,
            "categories": [dict(c) for c in self.categories.values()],
        }

    def _groups_json(self) -> list[dict]:
        return [
            {**g, "categories": [
                dict(c) for c in self.categories.values() if c["category_group_id"] == g["id"]
            ]}
            for g in self.groups.values()
        ]

    @staticmethod
    def _error(status: int, error_id: str, name: str, detail: str) -> httpx.Response:
        return httpx.Response(status, json={"error": {"id": error_id, "name": name, "detail": detail}})

    def _resolve(self, month: str) -> str:
        return self.utc_current_month if month == "current" else month

    def handle(self, request: httpx.Request) -> httpx.Response:
        parts = request.url.path.split("/")  # ['', 'v1', 'plans', plan, ...]
        assert parts[1:4] == ["v1", "plans", PLAN_ID], f"unexpected request {request.url}"
        rest = parts[4:]

        if request.method == "GET" and rest == ["categories"]:
            return httpx.Response(200, json={"data": {
                "category_groups": self._groups_json(), "server_knowledge": self.knowledge,
            }})

        if request.method == "GET" and len(rest) == 2 and rest[0] == "months":
            if self._resolve(rest[1]) != self.month:
                return self._error(404, "404.2", "resource_not_found", "Resource not found")
            return httpx.Response(200, json={"data": {"month": self._month_json()}})

        if (request.method == "PATCH" and len(rest) == 4
                and rest[0] == "months" and rest[2] == "categories"):
            month, category_id = rest[1], rest[3]
            budgeted = json.loads(request.content)["category"]["budgeted"]
            self.patches.append({"month": month, "category_id": category_id, "budgeted": budgeted})
            if len(self.patches) == self.fail_patch_number:
                return self._error(429, "429", "too_many_requests", self.fail_reason)
            if self._resolve(month) != self.month or category_id not in self.categories:
                return self._error(404, "404.2", "resource_not_found", "Resource not found")
            cat = self.categories[category_id]
            self._apply(cat, budgeted)
            return httpx.Response(200, json={"data": {
                "category": dict(cat), "server_knowledge": self.knowledge,
            }})

        raise AssertionError(f"FakeYNAB got an unexpected request: {request.method} {request.url}")


# ── Fixtures ─────────────────────────────────────────────────


class Ctx:
    """Per-scenario state shared between steps."""

    def __init__(self, fake: FakeYNAB, run):
        self.fake = fake
        self.run = run
        self.last: dict | None = None  # category the last Given created
        self.before: dict | None = None  # FakeYNAB snapshot taken before the When
        self.preview: dict | None = None
        self.result: dict | None = None
        self.confirm_month: str | None = None

    def call(self, **kwargs) -> dict:
        out = json.loads(self.run(auto_assign_monthly_targets(plan_id=PLAN_ID, **kwargs)))
        assert "error" not in out, f"tool returned an error: {out}"
        return out

    def run_preview(self, month: str = "current") -> dict:
        self.preview = self.call(month=month)
        assert self.preview["dry_run"] is True
        return self.preview

    def run_confirm(self, month: str | None = None) -> dict:
        """Confirm, passing the preview's month unless told otherwise."""
        self.result = self.call(month=month or self.preview["month"], dry_run=False)
        assert self.result["dry_run"] is False
        return self.result

    def run_and_confirm(self) -> dict:
        self.run_preview()
        return self.run_confirm()


@pytest.fixture
def ctx(tmp_path, monkeypatch):
    loop = asyncio.new_event_loop()
    fake = FakeYNAB(resolve_month("current"))

    client = YNABClient("dummy")
    loop.run_until_complete(client._client.aclose())
    client._client = httpx.AsyncClient(
        base_url=YNABClient.BASE_URL, transport=httpx.MockTransport(fake.handle),
    )

    db_engine._engine = None
    db_engine._session_factory = None
    loop.run_until_complete(init_db(str(tmp_path / "cache.db")))

    monkeypatch.setattr(_shared, "cache", CacheService(client, _shared.settings))
    monkeypatch.setattr(_shared, "_db_initialized", True)

    yield Ctx(fake, loop.run_until_complete)

    loop.run_until_complete(client._client.aclose())
    loop.run_until_complete(db_engine._engine.dispose())
    db_engine._engine = None
    db_engine._session_factory = None
    loop.close()


# A visible, underfunded category placed after the one under test, so a tool
# that stops, or funds nothing, once it meets a skipped category is caught.
CONTROL = "Utilities"
CONTROL_NEEDS = "$75"


def add_control(ctx, group: str = "Everyday Expenses") -> None:
    ctx.fake.add_category(CONTROL, needed=mu(CONTROL_NEEDS), budgeted=mu("$25"), group=group)


def assert_only_control_funded(ctx) -> None:
    control = ctx.fake.by_name(CONTROL)
    before = ctx.before["categories"][control["id"]]["budgeted"]
    assert control["budgeted"] - before == mu(CONTROL_NEEDS)
    assert [p["category_id"] for p in ctx.fake.patches] == [control["id"]]


# ── Rule: adds exactly what YNAB says each category still needs ─


@given(parsers.re(
    rf'"(?P<category>[^"]+)" has a (?P<target>{MONEY}) (?P<kind>\w+) target '
    rf"and YNAB says it needs (?P<needed>{MONEY}) more this month"
))
def category_with_target(ctx, category, target, kind, needed):
    ctx.last = ctx.fake.add_category(
        category, needed=mu(needed), goal_target=mu(target), target_kind=kind,
    )


@given(parsers.re(rf"it already has (?P<assigned>{MONEY}) assigned"))
def already_assigned(ctx, assigned):
    ctx.last["budgeted"] = mu(assigned)
    ctx.last["balance"] = mu(assigned)
    ctx.last["goal_overall_funded"] = mu(assigned)


@when("I run auto-assign and confirm")
def run_and_confirm(ctx):
    ctx.before = ctx.fake.snapshot()
    ctx.run_and_confirm()


@then(parsers.re(rf'"(?P<category>[^"]+)" ends up with (?P<result>{MONEY}) assigned'))
def ends_up_with(ctx, category, result):
    assert ctx.fake.by_name(category)["budgeted"] == mu(result)


# ── Rule: only ever adds money ──────────────────────────────


@given(parsers.re(
    rf"Rent has a (?P<target>{MONEY}) target and I assigned (?P<assigned>{MONEY}) by hand"
))
def rent_over_target(ctx, target, assigned):
    # Assigned above the target, so YNAB reports nothing underfunded.
    ctx.fake.add_category("Rent", needed=0, budgeted=mu(assigned), goal_target=mu(target))
    add_control(ctx)


@then(parsers.re(rf"Rent still has (?P<amount>{MONEY}) assigned"))
def rent_still_has(ctx, amount):
    rent = ctx.fake.by_name("Rent")
    assert rent["budgeted"] == mu(amount)
    assert [p for p in ctx.fake.patches if p["category_id"] == rent["id"]] == []
    assert_only_control_funded(ctx)


# ── Rule: skips what YNAB's button skips ────────────────────


@given(parsers.re(rf'"(?P<category>[^"]+)" is underfunded by (?P<amount>{MONEY})'))
def category_underfunded(ctx, category, amount):
    ctx.last = ctx.fake.add_category(category, needed=mu(amount))


@given(parsers.re(r"it is (?P<reason>.+)"))
def category_is(ctx, reason):
    cat = ctx.last
    if reason == "a snoozed target":
        cat["goal_snoozed_at"] = "2026-11-20T10:00:00Z"
    elif reason == "hidden":
        cat["hidden"] = True
    elif reason == "in a hidden group":
        group_id = ctx.fake.add_group("Old Stuff", hidden=True)
        cat["category_group_id"] = group_id
        cat["category_group_name"] = "Old Stuff"
    elif reason == "deleted":
        cat["deleted"] = True
    elif reason == "marked internal by YNAB":
        group_id = ctx.fake.add_group("Internal Master Category", internal=True)
        cat["category_group_id"] = group_id
        cat["category_group_name"] = "Internal Master Category"
        cat["internal"] = True
    else:
        raise AssertionError(f"no setup for reason {reason!r}")
    # Same group as the skipped category, except a hidden group, whose
    # categories are all skipped.
    group = ctx.fake.groups[cat["category_group_id"]]
    add_control(ctx, group="Everyday Expenses" if group["hidden"] else group["name"])


@then(parsers.re(r'"(?P<category>[^"]+)" is not changed'))
def category_not_changed(ctx, category):
    cat = ctx.fake.by_name(category)
    assert ctx.result["failed"] == []
    assert [p for p in ctx.fake.patches if p["category_id"] == cat["id"]] == []
    assert cat == ctx.before["categories"][cat["id"]]
    assert_only_control_funded(ctx)


@given(parsers.re(rf"my Visa payment category is underfunded by (?P<amount>{MONEY})"))
def visa_underfunded(ctx, amount):
    # YNAB's flag does not inherit: the Credit Card Payments group is internal,
    # its payment categories are not.
    ctx.fake.add_group("Credit Card Payments", internal=True)
    ctx.fake.add_category(
        "Visa", needed=mu(amount), budgeted=mu("$40"), group="Credit Card Payments",
    )


@then(parsers.re(rf"the Visa payment category gets (?P<amount>{MONEY}) more"))
def visa_gets_more(ctx, amount):
    visa = ctx.fake.by_name("Visa")
    before = ctx.before["categories"][visa["id"]]["budgeted"]
    assert visa["budgeted"] - before == mu(amount)


# ── Rule: nothing changes until I confirm ───────────────────


@given(parsers.re(
    rf"two categories are underfunded by (?P<first>{MONEY}) and (?P<second>{MONEY}) "
    rf"and Ready to Assign is (?P<rta>{MONEY})"
))
def two_underfunded(ctx, first, second, rta):
    # Rent needs nothing and comes first in YNAB's order.
    ctx.fake.add_category("Rent", needed=0, budgeted=mu("$1,500"))
    ctx.fake.add_category("Groceries", needed=mu(first), budgeted=mu("$300"))
    ctx.fake.add_category("Phone", needed=mu(second), budgeted=mu("$30"))
    ctx.fake.to_be_budgeted = mu(rta)


@when("I run auto-assign without confirming")
def run_without_confirming(ctx):
    ctx.before = ctx.fake.snapshot()
    ctx.run_preview()


@then("nothing in my budget changes")
def nothing_changes(ctx):
    assert ctx.fake.patches == []
    assert ctx.fake.snapshot() == ctx.before


@then(parsers.re(
    rf"I see both categories with their amounts, a total of (?P<total>{MONEY}), "
    rf"and Ready to Assign going from (?P<before>{MONEY}) to (?P<after>{MONEY})"
))
def see_preview(ctx, total, before, after):
    shown = sorted((c["name"], c["to_add"]) for c in ctx.preview["categories"])
    assert shown == [("Groceries", 100.0), ("Phone", 50.0)]
    assert ctx.preview["total_to_add"] == dollars(mu(total))
    assert ctx.preview["ready_to_assign_before"] == dollars(mu(before))
    assert ctx.preview["ready_to_assign_after"] == dollars(mu(after))


def pin_local_clock(monkeypatch, now: datetime) -> None:
    class _PinnedDate(date):
        @classmethod
        def today(cls):
            return now.date()

    monkeypatch.setattr(_shared, "date", _PinnedDate)


@given("the preview was for December 2026")
def preview_for_december(ctx, monkeypatch, month_passed_as):
    ctx.fake.month = "2026-12-01"
    if month_passed_as == "preview month":
        # Local clock already in January 2027, so a write that ignored the
        # preview's month would land in the wrong month, whatever day the suite runs.
        pin_local_clock(monkeypatch, datetime(2027, 1, 4, 9, 0))
        ctx.fake.utc_current_month = "2027-01-01"
        ctx.confirm_month = None  # the preview's month string
        preview_month = "2026-12-01"
    else:
        # 11 PM on Dec 31, 2026 locally, already January 2027 in UTC.
        pin_local_clock(monkeypatch, datetime(2026, 12, 31, 23, 0))
        ctx.fake.utc_current_month = "2027-01-01"
        ctx.confirm_month = "current"
        preview_month = "current"
    ctx.fake.to_be_budgeted = mu("$2,000")
    ctx.fake.add_category("Groceries", needed=mu("$1,600"), goal_target=mu("$400"),
                          target_kind="weekly")
    ctx.fake.add_category("Car insurance", needed=mu("$100"), goal_target=mu("$1,200"),
                          target_kind="yearly")
    ctx.fake.add_category("Phone", needed=mu("$30"), budgeted=mu("$50"))
    ctx.run_preview(month=preview_month)
    assert ctx.preview["month"] == "2026-12-01"
    assert len(ctx.preview["categories"]) == 3


@when("I confirm")
def confirm(ctx):
    ctx.before = ctx.fake.snapshot()
    ctx.run_confirm(month=ctx.confirm_month)


@then("exactly the previewed amounts are added, in December 2026")
def previewed_amounts_added(ctx):
    assert [p["month"] for p in ctx.fake.patches] == ["2026-12-01"] * 3
    expected = [
        {"month": "2026-12-01", "category_id": c["category_id"],
         "budgeted": mu_of(c["new_budgeted"])}
        for c in ctx.preview["categories"]
    ]
    assert ctx.fake.patches == expected
    assert ctx.result["failed"] == []
    for c in ctx.preview["categories"]:
        before = ctx.before["categories"][c["category_id"]]["budgeted"]
        after = ctx.fake.categories[c["category_id"]]["budgeted"]
        assert after - before == mu_of(c["to_add"])


@given("I ran auto-assign and confirmed")
def ran_and_confirmed(ctx):
    ctx.fake.to_be_budgeted = mu("$3,000")
    ctx.fake.add_category("Groceries", needed=mu("$1,600"), goal_target=mu("$400"),
                          target_kind="weekly")
    ctx.fake.add_category("Phone", needed=mu("$30"), budgeted=mu("$50"))
    ctx.run_and_confirm()
    assert len(ctx.result["assigned"]) == 2
    assert ctx.result["failed"] == []


@when("I run it again")
def run_again(ctx):
    ctx.run_preview()


@then("the preview shows nothing to add")
def preview_shows_nothing(ctx):
    assert ctx.preview["categories"] == []
    assert ctx.preview["total_to_add"] == 0


@given(parsers.re(rf"I assigned (?P<amount>{MONEY}) to Groceries in the YNAB app a moment ago"))
def assigned_in_app(ctx, amount):
    ctx.fake.to_be_budgeted = mu("$1,000")
    groceries = ctx.fake.add_category("Groceries", needed=mu("$400"))
    # The server has already seen the month, with Groceries at $0 ...
    seen = json.loads(ctx.run(get_month(month="current", plan_id=PLAN_ID)))
    assert [c["budgeted"] for c in seen["categories"] if c["name"] == "Groceries"] == [0.0]
    # ... and then the user assigned money in the app.
    ctx.fake.change_in_app(groceries["id"], mu(amount))


@when("I run auto-assign")
def run_auto_assign(ctx):
    ctx.run_preview()


@then(parsers.re(rf"the preview starts from Groceries at (?P<amount>{MONEY}), not an older figure"))
def preview_starts_from(ctx, amount):
    groceries = [c for c in ctx.preview["categories"] if c["name"] == "Groceries"]
    assert len(groceries) == 1
    assert groceries[0]["budgeted"] == dollars(mu(amount))
    # YNAB's need after the app change is $400 - $100.
    assert groceries[0]["to_add"] == 300.0
    assert groceries[0]["new_budgeted"] == 400.0


# ── Rule: if something fails, I know exactly what happened ───


@given("three categories need money")
def three_need_money(ctx):
    ctx.fake.to_be_budgeted = mu("$1,000")
    ctx.fake.add_category("Groceries", needed=mu("$100"), budgeted=mu("$300"))
    ctx.fake.add_category("Phone", needed=mu("$30"), budgeted=mu("$50"))
    ctx.fake.add_category("Car insurance", needed=mu("$100"))


@when("the second one fails to save")
def second_fails(ctx):
    ctx.fake.fail_patch_number = 2
    ctx.before = ctx.fake.snapshot()
    ctx.run_and_confirm()


@then("the first is reported as assigned with its before and after amounts")
def first_assigned(ctx):
    assert ctx.result["assigned"] == [{
        "category_id": "cat-groceries",
        "name": "Groceries",
        "group": "Everyday Expenses",
        "budgeted_before": 300.0,
        "budgeted_after": 400.0,
    }]
    assert ctx.fake.categories["cat-groceries"]["budgeted"] == mu("$400")
    assert ctx.result["total_assigned"] == 100.0
    assert ctx.result["ready_to_assign_before"] == 1000.0
    assert ctx.result["ready_to_assign_after"] == 900.0


@then("the second is reported as failed, with the reason")
def second_failed(ctx):
    failed = ctx.result["failed"]
    assert len(failed) == 1
    assert failed[0]["category_id"] == "cat-phone"
    assert failed[0]["name"] == "Phone"
    assert failed[0]["error"] == "Too many requests"
    assert failed[0]["status_code"] == 429
    assert ctx.fake.categories["cat-phone"] == ctx.before["categories"]["cat-phone"]


@then("the third is reported as not attempted")
def third_not_attempted(ctx):
    not_attempted = ctx.result["not_attempted"]
    assert [c["category_id"] for c in not_attempted] == ["cat-car-insurance"]
    assert [c["name"] for c in not_attempted] == ["Car insurance"]


@then("nothing after the failure is tried")
def nothing_after_failure(ctx):
    assert [p["category_id"] for p in ctx.fake.patches] == ["cat-groceries", "cat-phone"]
    assert ctx.fake.categories["cat-car-insurance"] == ctx.before["categories"]["cat-car-insurance"]
