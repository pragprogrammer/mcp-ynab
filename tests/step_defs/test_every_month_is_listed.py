"""Steps for every_month_is_listed.feature.

Runs the real list_months tool and the real CacheService and DeltaSyncManager
on a temporary SQLite cache. Only YNAB's HTTP API is faked, through an httpx
transport behind the real YNABClient, so responses are parsed exactly as in
production. Settings are the production defaults except that retries do not
sleep.

pytest-bdd steps are sync and the code is async: each scenario gets its own
event loop, and every coroutine (database setup, tool calls, teardown) runs on
it with loop.run_until_complete, so the aiosqlite engine never crosses loops.
"""

import asyncio
import json
from datetime import datetime, timedelta, timezone
from functools import partial

import httpx
import pytest
from pytest_bdd import given, scenarios, then, when

import src.db.engine as db_engine
from src.cache.service import CacheService
from src.config import Settings
from src.db.engine import get_session, init_db
from src.db.tables import CachedEntity, ServerKnowledge
from src.models import MonthSummary
from src.server import _shared
from src.server.months import list_months
from src.ynab_client import YNABClient

scenarios("../features/every_month_is_listed.feature")

PLAN_ID = "plan-household"

# March 2026 through January 2027, oldest first.
ELEVEN_MONTHS = [
    "2026-03-01", "2026-04-01", "2026-05-01", "2026-06-01", "2026-07-01", "2026-08-01",
    "2026-09-01", "2026-10-01", "2026-11-01", "2026-12-01", "2027-01-01",
]


class FakeYNAB:
    """YNAB's months endpoint, answering like the real API.

    YNAB returns oldest first today (checked live 2026-12-03) but the spec
    promises no order; this fake answers newest first so the server's own sort
    is what's tested. Every change bumps server_knowledge; a delta read
    (last_knowledge_of_server given) returns only months changed since that
    knowledge, a full read returns every month that is not deleted.
    """

    def __init__(self) -> None:
        self.knowledge = 100
        self.months: dict[str, dict] = {}
        self.changed_at: dict[str, int] = {}

    def set_month(self, month: str, *, income: int, budgeted: int, activity: int) -> None:
        self.knowledge += 1
        self.months[month] = {
            "month": month,
            "note": None,
            "income": income,
            "budgeted": budgeted,
            "activity": activity,
            "to_be_budgeted": income - budgeted,
            "age_of_money": 41,
            "deleted": False,
        }
        self.changed_at[month] = self.knowledge

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.method != "GET" or request.url.path != f"/v1/plans/{PLAN_ID}/months":
            return httpx.Response(404, json={"error": {
                "id": "404.2", "name": "resource_not_found", "detail": "Resource not found",
            }})
        params = request.url.params
        months = [self.months[m] for m in sorted(self.months, reverse=True)]
        if "last_knowledge_of_server" in params:
            since = int(params["last_knowledge_of_server"])
            months = [m for m in months if self.changed_at[m["month"]] > since]
        else:
            months = [m for m in months if not m["deleted"]]
        return httpx.Response(200, json={"data": {
            "months": months,
            "server_knowledge": self.knowledge,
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


def _fill_plan(ynab: FakeYNAB) -> None:
    for i, month in enumerate(ELEVEN_MONTHS):
        ynab.set_month(
            month, income=6200000, budgeted=5800000 + i * 10000, activity=-5650000 - i * 7500,
        )


# ── Steps ────────────────────────────────────────────────────


@given("my plan has months from March 2026 through January 2027")
def plan_has_eleven_months(ynab, server):
    _fill_plan(ynab)


@given("the server has cached my months from before this fix")
def cached_before_fix(run, ynab, server):
    _fill_plan(ynab)
    # The old code keyed cached rows on `id`, which months lack, so every month
    # a sync returned overwrote one row stored under "", and only the last
    # month written survived. Here its last sync was a delta that returned
    # January 2027 alone, so that row holds January 2027 as it was then. Its
    # knowledge was stored under the endpoint name "months".
    old_knowledge = ynab.knowledge
    last_month = MonthSummary.model_validate(ynab.months["2027-01-01"]).model_dump()
    synced_at = datetime.now(timezone.utc) - timedelta(hours=1)

    async def seed() -> None:
        async with get_session() as session:
            session.add(CachedEntity(
                plan_id=PLAN_ID, entity_type="month", entity_id="",
                data=last_month, is_deleted=False, cached_at=synced_at,
            ))
            session.add(ServerKnowledge(
                plan_id=PLAN_ID, endpoint="months",
                knowledge=old_knowledge, last_synced_at=synced_at,
            ))
            await session.commit()

    run(seed())
    # Since then, spending in December 2026 changed that month in YNAB.
    ynab.set_month("2026-12-01", income=6200000, budgeted=5890000, activity=-5801250)
    # And January 2027, the month the old cache holds, changed too.
    ynab.set_month("2027-01-01", income=6450000, budgeted=6010000, activity=-1204300)


@when("I list the months", target_fixture="listed")
def list_the_months(run) -> list:
    result = json.loads(run(list_months(plan_id=PLAN_ID)))
    assert isinstance(result, list), f"expected a list of months, got {result}"
    return result


@then("I get all 11 months, March 2026 first and January 2027 last")
def all_eleven_oldest_first(listed):
    months = [m["month"] for m in listed]
    assert len(months) == 11
    assert months[0] == "2026-03-01"
    assert months[-1] == "2027-01-01"
    assert months == ELEVEN_MONTHS


@then("I get every month, with no duplicates and no blank entry")
def every_month_once(listed, ynab):
    months = [m.get("month") for m in listed]
    assert all(months), f"blank entry in {listed}"
    assert len(months) == len(set(months)), f"duplicates in {months}"
    assert sorted(months) == ELEVEN_MONTHS
    # Every month as YNAB has it now, not as the old cache had it. The tool
    # reports milliunits as dollars.
    for m in listed:
        now = ynab.months[m["month"]]
        assert (m["income"], m["budgeted"], m["activity"]) == (
            now["income"] / 1000, now["budgeted"] / 1000, now["activity"] / 1000,
        ), f"{m['month']} is stale: {m}"
