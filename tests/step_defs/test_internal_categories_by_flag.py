"""Steps for internal_categories_by_flag.feature.

Runs the real tools and the real CacheService on a temporary SQLite cache. Only
YNAB's HTTP API is faked, through an httpx transport behind the real
YNABClient, so responses are parsed exactly as in production.

pytest-bdd steps are sync and the code is async: each scenario gets its own
event loop, and every coroutine (database setup, tool calls, teardown) runs on
it with loop.run_until_complete, so the aiosqlite engine never crosses loops.
"""

import asyncio
import json
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone

import pytest
from pytest_bdd import given, parsers, scenarios, then, when

import src.db.engine as db_engine
from src.db.engine import get_session, init_db
from src.db.tables import CachedEntity, ServerKnowledge
from src.models import Category, CategoryGroup
from src.server import _shared
from src.server.analytics import get_money_flow, get_spending_by_category
from src.server.categories import list_categories
from tests.step_defs.internal_flag_fake import PLAN_ID, REPO_ROOT, FakeYNAB, build_cache

scenarios("../features/internal_categories_by_flag.feature")

# Runs in a separate Python process: a restarted server on the same cache file.
RESTARTED_SERVER = (
    "import json, sys\n"
    "from tests.step_defs.internal_flag_fake import restarted_server_list_categories\n"
    "print(json.dumps(restarted_server_list_categories(sys.argv[1], json.load(sys.stdin))))\n"
)

MARCH_2026 = "2026-03-01"


def _this_month() -> str:
    return date.today().replace(day=1).isoformat()


def _run_on(loop: asyncio.AbstractEventLoop):
    return loop.run_until_complete


@pytest.fixture
def fake_ynab() -> FakeYNAB:
    return FakeYNAB()


@pytest.fixture
def run(tmp_path, monkeypatch, fake_ynab):
    """Run a coroutine on this scenario's loop, with the tools wired to a real cache."""
    loop = asyncio.new_event_loop()
    run = _run_on(loop)
    db_engine._engine = None
    db_engine._session_factory = None
    db_path = str(tmp_path / "cache.db")
    run(init_db(db_path))
    cache = build_cache(fake_ynab, db_path)
    monkeypatch.setattr(_shared, "cache", cache)
    monkeypatch.setattr(_shared, "_db_initialized", True)

    yield run

    run(cache.client._client.aclose())
    run(db_engine._engine.dispose())
    db_engine._engine = None
    db_engine._session_factory = None
    loop.close()


@pytest.fixture
def context() -> dict:
    return {}


def _ask_both(run, month: str) -> tuple[dict, dict]:
    flow = json.loads(run(get_money_flow(plan_id=PLAN_ID, month=month)))
    spending = json.loads(run(get_spending_by_category(plan_id=PLAN_ID, month=month)))
    return flow, spending


def _assert_nothing_counted(flow: dict, spending: dict, month: str) -> None:
    assert flow == {
        "month": month,
        "total_income": 0.0,
        "total_spent": 0.0,
        "nodes": [{"name": "Income"}],
        "links": [],
    }
    assert spending == {"month": month, "total_spent": 0.0, "categories": []}


# ── Scenario Outline: internal groups whatever their name ───────────


@given(parsers.parse('YNAB marks the group "{group}" as internal'))
def ynab_marks_group_internal(fake_ynab, context, group):
    # The flag is on the group only: its categories are internal=false, as
    # YNAB sends the Credit Card Payments group.
    fake_ynab.add_group("grp-flagged", group, internal=True)
    fake_ynab.add_category("cat-flagged", "grp-flagged", "Visa", internal=False)
    context["category_id"] = "cat-flagged"


@given(parsers.parse("it has ${amount:d} of activity this month"))
def activity_this_month(fake_ynab, context, amount):
    fake_ynab.set_month_activity(_this_month(), context["category_id"], -amount * 1000)


@when("I ask for money flow or spending by category")
def ask_money_flow_and_spending(run, context):
    context["month"] = _this_month()
    context["flow"], context["spending"] = _ask_both(run, "current")


@then("that $200 is not counted as spending")
def two_hundred_not_counted(context):
    _assert_nothing_counted(context["flow"], context["spending"], context["month"])


# ── Scenario: my own look-alike group is counted ────────────────────


@given(parsers.parse('I made my own group called "{group}" for card fees'))
def my_own_group(fake_ynab, context, group):
    # YNAB's own Credit Card Payments group shares the name, as in a real plan.
    fake_ynab.add_group("grp-ccp", "Credit Card Payments", internal=True)
    fake_ynab.add_category("cat-visa", "grp-ccp", "Visa", internal=False)
    fake_ynab.set_month_activity(_this_month(), "cat-visa", -50_000)
    context["group_name"] = group
    context["group_id"] = "grp-mine"
    fake_ynab.add_group("grp-mine", group, internal=False)


@given("YNAB does not mark it as internal")
def ynab_does_not_mark_internal(fake_ynab, context):
    assert fake_ynab.groups[context["group_id"]]["internal"] is False
    fake_ynab.add_category("cat-fees", context["group_id"], "Card fees", internal=False)
    context["category_id"] = "cat-fees"


@then("that $300 is counted as spending")
def three_hundred_counted(context):
    month = context["month"]
    group = context["group_name"]
    assert context["flow"] == {
        "month": month,
        "total_income": 0.0,
        "total_spent": 300.0,
        "nodes": [{"name": "Income"}, {"name": group}],
        "links": [{"source": 0, "target": 1, "value": 300.0}],
    }
    assert context["spending"] == {
        "month": month,
        "total_spent": 300.0,
        "categories": [{
            "group": group,
            "name": "Card fees",
            "budgeted": 0.0,
            "spent": 300.0,
            "balance": -300.0,
            "pct_of_total": 100.0,
        }],
    }


# ── Scenario: old months after a category is deleted ────────────────


@given("a credit card payment category had activity in March 2026 and was deleted since")
def deleted_card_payment_category(run, fake_ynab):
    fake_ynab.add_group("grp-ccp", "Credit Card Payments", internal=True)
    fake_ynab.add_category("cat-visa", "grp-ccp", "Visa", internal=False)
    fake_ynab.set_month_activity(MARCH_2026, "cat-visa", -150_000)

    # The server saw the category while it existed, then YNAB deleted it.
    groups = run(_shared.cache.get_categories(PLAN_ID))
    assert [[c.id for c in g.categories] for g in groups] == [["cat-visa"]]
    fake_ynab.delete_category("cat-visa")

    groups = run(_shared.cache.get_categories(PLAN_ID))
    assert [(g.id, g.internal, g.categories) for g in groups] == [("grp-ccp", True, [])]
    assert fake_ynab.months[MARCH_2026]["categories"][0]["category_group_id"] == "grp-ccp"


@when("I ask for spending in March 2026")
def ask_spending_march(run, context):
    context["month"] = MARCH_2026
    context["flow"], context["spending"] = _ask_both(run, MARCH_2026)


@then("that activity is still left out")
def activity_still_left_out(context):
    _assert_nothing_counted(context["flow"], context["spending"], context["month"])


# ── Scenario: existing installs pick up the flag ────────────────────


def _as_old_code_stored(model) -> dict:
    """model_dump() of a model as it was before `internal` was added."""
    data = model.model_dump()
    del data["internal"]
    return data


async def _seed_pre_flag_cache(knowledge: int) -> None:
    # Keys as the pre-flag release wrote them, not the current constants.
    groups = [
        CategoryGroup(id="grp-ccp", name="Credit Card Payments"),
        CategoryGroup(id="grp-everyday", name="Everyday"),
    ]
    categories = [
        Category(id="cat-visa", category_group_id="grp-ccp", name="Visa"),
        Category(id="cat-groceries", category_group_id="grp-everyday", name="Groceries"),
    ]
    synced_at = datetime.now(timezone.utc) - timedelta(hours=1)
    async with get_session() as session:
        for entity_type, models in (("category_group", groups), ("category", categories)):
            for model in models:
                session.add(CachedEntity(
                    plan_id=PLAN_ID,
                    entity_type=entity_type,
                    entity_id=model.id,
                    data=_as_old_code_stored(model),
                    is_deleted=False,
                    cached_at=synced_at,
                ))
        session.add(ServerKnowledge(
            plan_id=PLAN_ID,
            endpoint="categories",
            knowledge=knowledge,
            last_synced_at=synced_at,
        ))
        await session.commit()


@given("the server cached my categories before it knew about YNAB's flag")
def cached_before_flag(run, fake_ynab):
    fake_ynab.add_group("grp-ccp", "Credit Card Payments", internal=True)
    fake_ynab.add_category("cat-visa", "grp-ccp", "Visa", internal=False)
    fake_ynab.add_group("grp-everyday", "Everyday", internal=False)
    fake_ynab.add_category("cat-groceries", "grp-everyday", "Groceries", internal=False)
    run(_seed_pre_flag_cache(knowledge=fake_ynab.knowledge))
    # One group changed in YNAB since, so the first delta read fills in the
    # flag for that group only and leaves the other without it.
    fake_ynab.touch("grp-everyday")


@when("I list categories for the first time after updating")
def list_categories_first_time(run, fake_ynab, context):
    context["listed"] = json.loads(run(list_categories(plan_id=PLAN_ID)))
    context["first_call_requests"] = list(fake_ynab.category_requests)


@then("the server refreshes them from scratch once")
def refreshed_from_scratch_once(context):
    assert context["first_call_requests"].count(None) == 1
    assert [(g["id"], g["internal"]) for g in context["listed"]] == [
        ("grp-ccp", True),
        ("grp-everyday", False),
    ]


@then("never again after that")
def never_again(run, fake_ynab, context, tmp_path):
    # Same process: the next call makes no full refresh.
    run(list_categories(plan_id=PLAN_ID))
    later_requests = fake_ynab.category_requests[len(context["first_call_requests"]):]
    assert later_requests.count(None) == 0

    # Restarted server, in its own process on the same cache file and the same
    # YNAB: one delta read from the stored knowledge, no full refresh.
    child = subprocess.run(
        [sys.executable, "-c", RESTARTED_SERVER, str(tmp_path / "cache.db")],
        input=json.dumps(fake_ynab.state()),
        capture_output=True, text=True, cwd=REPO_ROOT, check=True,
    )
    assert json.loads(child.stdout.strip().splitlines()[-1]) == [fake_ynab.knowledge]
