"""Steps for current_month_is_local.feature.

Each ask drives the real MCP tool, through the real CacheService and a
temporary SQLite cache. Only the YNAB HTTP client is fake: it records every
call, so the steps check the month that would actually be requested from YNAB.

The clock is faked as a whole, not just the one call the code makes today.
Every date, datetime and time source the process could read, local or UTC,
reports one instant: 11 PM on 2026-11-30 at UTC-6, which is 05:00 on
2026-12-01 in UTC. Code that took the month from UTC would pick December.

Steps are sync and the code is async. Each ask runs in its own asyncio.run,
which opens a fresh SQLite cache, calls the tool and disposes the engine, so
the async engine never crosses event loops.
"""

import asyncio
import calendar
import datetime as dt
import json
import sys
import time
from dataclasses import dataclass, field

import pytest
from pytest_bdd import given, parsers, scenarios, then, when

import src.db.engine as db_engine
import src.server  # noqa: F401  registers every tool on the MCP server
from src.cache.service import CacheService
from src.models import (
    Category,
    CategoryGroup,
    MoneyMovement,
    MoneyMovementGroup,
    MonthDetail,
    Transaction,
)
from src.server import _shared

scenarios("../features/current_month_is_local.feature")

PLAN_ID = "plan-1"
CATEGORY_ID = "cat-1"
NOVEMBER_2026 = "2026-11-01"
MARCH_2026 = "2026-03-01"
CURRENT = "current"

MONTH_TOOLS = [
    "get_month",
    "get_money_flow",
    "get_spending_by_category",
    "get_money_movements_for_month",
    "get_money_movement_groups_for_month",
    "get_transactions_by_month",
    "get_category_for_month",
    "update_category_for_month",
    "auto_assign_monthly_targets",
]

# YNAB has no per-month request behind these two: the plan's whole list is
# fetched and filtered by month. The month used shows in what gets listed.
LISTING_TOOLS = {"get_money_movements_for_month", "get_money_movement_groups_for_month"}

# These tools say in their answer which month they used.
MONTH_IN_OUTPUT = {
    "get_month",
    "get_money_flow",
    "get_spending_by_category",
    "auto_assign_monthly_targets",
}


# ── The clock ────────────────────────────────────────────────

_REAL_DATE = dt.date
_REAL_DATETIME = dt.datetime
_REAL_TIME = time.time
_REAL_TIME_NS = time.time_ns
_REAL_GMTIME = time.gmtime
_REAL_LOCALTIME = time.localtime
_REAL_MKTIME = time.mktime
_REAL_STRFTIME = time.strftime
_REAL_CTIME = time.ctime
_REAL_ASCTIME = time.asctime
_EPOCH = _REAL_DATETIME(1970, 1, 1)


@dataclass(frozen=True)
class Clock:
    utc: dt.datetime  # aware, in UTC
    local_offset: dt.timedelta

    def local_tz(self) -> dt.timezone:
        return dt.timezone(self.local_offset, "LOCAL")

    def local_now(self) -> "FakeDatetime":
        return _as_fake((self.utc + self.local_offset).replace(tzinfo=None))

    def local_from_timestamp(self, t: float) -> "FakeDatetime":
        return _as_fake(_EPOCH + dt.timedelta(seconds=t) + self.local_offset)

    def utc_first_of_month(self) -> str:
        return self.utc.date().replace(day=1).isoformat()


def _clock(local: dt.datetime, utc_offset_hours: int) -> Clock:
    offset = dt.timedelta(hours=utc_offset_hours)
    return Clock(utc=(local - offset).replace(tzinfo=dt.timezone.utc), local_offset=offset)


# 11 PM on November 30, 2026 at UTC-6: already 05:00 on December 1 in UTC.
EDGE_CLOCK = _clock(_REAL_DATETIME(2026, 11, 30, 23, 0), -6)

# 00:30 on July 1, 2027 at UTC+9: still June 30 in UTC. Asked after the edge
# clock, it shows 'current' is worked out on every ask, never remembered.
JULY_CLOCK = _clock(_REAL_DATETIME(2027, 7, 1, 0, 30), 9)
JULY_2027 = "2027-07-01"

# Other days, for "whatever today's date is".
OTHER_CLOCKS = [
    EDGE_CLOCK,
    _clock(_REAL_DATETIME(2026, 3, 15, 12, 0), -6),
    JULY_CLOCK,
]

_active_clock: Clock | None = None


def _now() -> Clock:
    assert _active_clock is not None, "the fake clock is not installed"
    return _active_clock


class _FakeDateMeta(type):
    def __instancecheck__(cls, obj):
        return isinstance(obj, _REAL_DATE)

    def __subclasscheck__(cls, sub):
        return issubclass(sub, _REAL_DATE)


class _FakeDatetimeMeta(type):
    def __instancecheck__(cls, obj):
        return isinstance(obj, _REAL_DATETIME)

    def __subclasscheck__(cls, sub):
        return issubclass(sub, _REAL_DATETIME)


class FakeDate(_REAL_DATE, metaclass=_FakeDateMeta):
    @classmethod
    def today(cls):
        return _now().local_now().date()

    @classmethod
    def fromtimestamp(cls, t):
        return _now().local_from_timestamp(t).date()


class FakeDatetime(_REAL_DATETIME, metaclass=_FakeDatetimeMeta):
    """A datetime whose naive values are local time on the fake clock, not the machine's."""

    @classmethod
    def now(cls, tz=None):
        if tz is None:
            return _now().local_now()
        return _as_fake(_now().utc.astimezone(tz))

    @classmethod
    def today(cls):
        return _now().local_now()

    @classmethod
    def utcnow(cls):
        return _as_fake(_now().utc.replace(tzinfo=None))

    @classmethod
    def fromtimestamp(cls, t, tz=None):
        if tz is None:
            return _now().local_from_timestamp(t)
        return _as_fake(_REAL_DATETIME.fromtimestamp(t, tz))

    def astimezone(self, tz=None):
        local_tz = _now().local_tz()
        aware = self if self.tzinfo is not None else self.replace(tzinfo=local_tz)
        return _as_fake(_REAL_DATETIME.astimezone(aware, tz or local_tz))

    def timestamp(self):
        if self.tzinfo is not None:
            return _REAL_DATETIME.timestamp(self)
        naive = _REAL_DATETIME(*self.timetuple()[:6], self.microsecond)
        return (naive - _now().local_offset - _EPOCH).total_seconds()


def _as_fake(value: dt.datetime) -> FakeDatetime:
    return FakeDatetime(
        value.year, value.month, value.day, value.hour, value.minute, value.second,
        value.microsecond, value.tzinfo, fold=value.fold,
    )


def _offset_seconds() -> int:
    return int(_now().local_offset.total_seconds())


def _fake_time() -> float:
    return _now().utc.timestamp()


def _fake_time_ns() -> int:
    return round(_fake_time() * 1_000_000_000)


def _fake_gmtime(secs=None):
    return _REAL_GMTIME(_fake_time() if secs is None else secs)


def _fake_localtime(secs=None):
    t = _fake_time() if secs is None else secs
    off = _offset_seconds()
    return time.struct_time((*_REAL_GMTIME(t + off)[:9], "LOCAL", off))


def _fake_mktime(t):
    return float(calendar.timegm(tuple(t)[:9]) - _offset_seconds())


def _fake_strftime(fmt, t=None):
    return _REAL_STRFTIME(fmt, _fake_localtime() if t is None else t)


def _fake_ctime(secs=None):
    return _REAL_ASCTIME(_fake_localtime(secs))


def _fake_asctime(t=None):
    return _REAL_ASCTIME(_fake_localtime() if t is None else t)


_TIME_FAKES = {
    "time": (_REAL_TIME, _fake_time),
    "time_ns": (_REAL_TIME_NS, _fake_time_ns),
    "gmtime": (_REAL_GMTIME, _fake_gmtime),
    "localtime": (_REAL_LOCALTIME, _fake_localtime),
    "mktime": (_REAL_MKTIME, _fake_mktime),
    "strftime": (_REAL_STRFTIME, _fake_strftime),
    "ctime": (_REAL_CTIME, _fake_ctime),
    "asctime": (_REAL_ASCTIME, _fake_asctime),
}

_FAKES = {
    id(_REAL_DATE): FakeDate,
    id(_REAL_DATETIME): FakeDatetime,
    **{id(real): fake for real, fake in _TIME_FAKES.values()},
}


def _install_clock(monkeypatch, clock: Clock) -> None:
    """Make every clock the process could read report `clock`.

    Patches the datetime and time modules themselves, including time's zone
    constants, and every name in the app's own modules bound to one of their
    clocks by `from ... import`. The machine's own time zone plays no part.
    """
    global _active_clock
    _active_clock = clock
    off = _offset_seconds()
    monkeypatch.setattr(dt, "date", FakeDate)
    monkeypatch.setattr(dt, "datetime", FakeDatetime)
    for name, (_real, fake) in _TIME_FAKES.items():
        monkeypatch.setattr(time, name, fake)
    monkeypatch.setattr(time, "timezone", -off)
    monkeypatch.setattr(time, "altzone", -off)
    monkeypatch.setattr(time, "daylight", 0)
    monkeypatch.setattr(time, "tzname", ("LOCAL", "LOCAL"))
    for name, module in list(sys.modules.items()):
        if module is None or not (name == "src" or name.startswith("src.")):
            continue
        for attr, value in list(vars(module).items()):
            fake = _FAKES.get(id(value))
            if fake is not None and value is not fake:
                monkeypatch.setattr(module, attr, fake)


# ── The fake YNAB client ─────────────────────────────────────


def _category(budgeted: int = 100_000) -> Category:
    return Category(
        id=CATEGORY_ID,
        category_group_id="group-1",
        category_group_name="Everyday",
        name="Groceries",
        budgeted=budgeted,
        activity=-50_000,
        balance=50_000,
        goal_under_funded=25_000,
    )


MOVEMENTS = [
    MoneyMovement(id="mm-oct", month="2026-10-01", from_category_id="cat-a", to_category_id="cat-b", amount=10_000),
    MoneyMovement(id="mm-nov-1", month="2026-11-01", from_category_id="cat-a", to_category_id="cat-b", amount=20_000),
    MoneyMovement(id="mm-nov-2", month="2026-11-01", from_category_id="cat-b", to_category_id="cat-c", amount=5_000),
    MoneyMovement(id="mm-dec", month="2026-12-01", from_category_id="cat-a", to_category_id="cat-c", amount=30_000),
    MoneyMovement(id="mm-mar", month="2026-03-01", from_category_id="cat-c", to_category_id="cat-a", amount=7_000),
    MoneyMovement(id="mm-jun", month="2027-06-01", from_category_id="cat-a", to_category_id="cat-b", amount=8_000),
    MoneyMovement(id="mm-jul", month="2027-07-01", from_category_id="cat-b", to_category_id="cat-a", amount=9_000),
]

GROUPS = [
    MoneyMovementGroup(id="mg-oct", group_created_at="2026-10-05T10:00:00Z", month="2026-10-01"),
    MoneyMovementGroup(id="mg-nov", group_created_at="2026-11-05T10:00:00Z", month="2026-11-01"),
    MoneyMovementGroup(id="mg-dec", group_created_at="2026-11-29T10:00:00Z", month="2026-12-01"),
    MoneyMovementGroup(id="mg-mar", group_created_at="2026-03-05T10:00:00Z", month="2026-03-01"),
    MoneyMovementGroup(id="mg-jun", group_created_at="2027-06-05T10:00:00Z", month="2027-06-01"),
    MoneyMovementGroup(id="mg-jul", group_created_at="2027-06-30T10:00:00Z", month="2027-07-01"),
]


@dataclass
class Call:
    name: str
    args: tuple
    kwargs: dict
    month: str | None = None


@dataclass
class FakeYNAB:
    """Stands in for YNABClient. Records every call; serves fixed plan data."""

    movements: list[MoneyMovement] = field(default_factory=lambda: list(MOVEMENTS))
    groups: list[MoneyMovementGroup] = field(default_factory=lambda: list(GROUPS))
    calls: list[Call] = field(default_factory=list)

    def _record(self, name, *args, month=None, **kwargs):
        self.calls.append(Call(name, args, kwargs, month))

    @staticmethod
    def _ynab_month(month: str) -> str:
        # YNAB itself resolves 'current' in UTC.
        return _now().utc_first_of_month() if month == CURRENT else month

    async def get_month(self, month, plan_id):
        self._record("get_month", month, plan_id, month=month)
        return MonthDetail(
            month=self._ynab_month(month), income=400_000, to_be_budgeted=60_000,
            categories=[_category()],
        )

    async def get_categories(self, plan_id, *, last_knowledge_of_server=None):
        self._record("get_categories", plan_id, last_knowledge_of_server=last_knowledge_of_server)
        group = CategoryGroup(
            id="group-1", name="Everyday", hidden=False, internal=False, deleted=False,
            categories=[_category()],
        )
        return [group], 1

    async def get_transactions_by_month(self, month, plan_id, *, since_date=None, type=None):
        self._record(
            "get_transactions_by_month", month, plan_id, month=month,
            since_date=since_date, type=type,
        )
        day = self._ynab_month(month)[:8] + "15"
        return [Transaction(id="txn-1", date=day, amount=-12_000)], 1

    async def get_category_for_month(self, month, category_id, plan_id):
        self._record("get_category_for_month", month, category_id, plan_id, month=month)
        return _category()

    async def update_category_for_month(self, month, category_id, budgeted, plan_id):
        self._record(
            "update_category_for_month", month, category_id, budgeted, plan_id, month=month,
        )
        return _category(budgeted)

    async def get_money_movements(self, plan_id, *, last_knowledge_of_server=None):
        self._record("get_money_movements", plan_id, last_knowledge_of_server=last_knowledge_of_server)
        return list(self.movements), 1

    async def get_money_movement_groups(self, plan_id, *, last_knowledge_of_server=None):
        self._record(
            "get_money_movement_groups", plan_id, last_knowledge_of_server=last_knowledge_of_server,
        )
        return list(self.groups), 1

    async def get_money_movements_for_month(self, month, plan_id):
        self._record("get_money_movements_for_month", month, plan_id, month=month)
        return [m for m in self.movements if m.month == self._ynab_month(month)]

    async def get_money_movement_groups_for_month(self, month, plan_id):
        self._record("get_money_movement_groups_for_month", month, plan_id, month=month)
        return [g for g in self.groups if g.month == self._ynab_month(month)]


# ── Running a tool ───────────────────────────────────────────


def _argument_sets(tool: str, month: str) -> list[dict]:
    """The calls that make one ask. Auto-assign is asked as a preview and for real."""
    args = {"plan_id": PLAN_ID, "month": month}
    if tool in ("get_category_for_month", "update_category_for_month"):
        args["category_id"] = CATEGORY_ID
    if tool == "update_category_for_month":
        args["budgeted"] = 150.0
    if tool == "auto_assign_monthly_targets":
        return [{**args, "dry_run": True}, {**args, "dry_run": False}]
    return [args]


@dataclass
class Ask:
    tool: str
    month: str
    arguments: dict
    clock: Clock | None
    fake: FakeYNAB
    output: str

    def listed_ids(self) -> list[str]:
        return sorted(item["id"] for item in json.loads(self.output))

    def months_sent(self) -> list[str]:
        return [c.month for c in self.fake.calls if c.month is not None]

    def every_value_sent(self) -> list:
        values = []
        for c in self.fake.calls:
            values.extend(c.args)
            values.extend(c.kwargs.values())
        return values


async def _call_tool(db_path: str, tool: str, args: dict):
    db_engine._engine = None
    db_engine._session_factory = None
    await db_engine.init_db(db_path)
    try:
        return await _shared.mcp.call_tool(tool, args)
    finally:
        await db_engine._engine.dispose()
        db_engine._engine = None
        db_engine._session_factory = None


class World:
    def __init__(self, monkeypatch, tmp_path):
        self._monkeypatch = monkeypatch
        self._tmp_path = tmp_path
        self._runs = 0
        self.clock: Clock | None = None
        self.fake_data = FakeYNAB()
        self.asks: list[Ask] = []
        # Keep the app off the real cache database.
        monkeypatch.setattr(db_engine, "_engine", None)
        monkeypatch.setattr(db_engine, "_session_factory", None)
        monkeypatch.setattr(_shared, "_db_initialized", True)

    def set_clock(self, clock: Clock) -> None:
        self.clock = clock
        _install_clock(self._monkeypatch, clock)

    def ask(self, tool: str, month: str) -> list[Ask]:
        """Call the real tool, each time on a fresh cache, with only YNAB faked."""
        asks = []
        for arguments in _argument_sets(tool, month):
            fake = FakeYNAB(movements=list(self.fake_data.movements), groups=list(self.fake_data.groups))
            self._monkeypatch.setattr(_shared, "cache", CacheService(fake, _shared.settings))
            self._runs += 1
            db_path = str(self._tmp_path / f"cache-{self._runs}.db")
            result = asyncio.run(_call_tool(db_path, tool, arguments))
            assert not result.is_error, f"{tool} failed: {result.content}"
            output = result.content[0].text
            assert not (output.startswith("{") and "error" in json.loads(output)), output
            asks.append(Ask(tool, month, arguments, self.clock, fake, output))
        self.asks.extend(asks)
        return asks


@pytest.fixture
def world(monkeypatch, tmp_path):
    global _active_clock
    yield World(monkeypatch, tmp_path)
    _active_clock = None


def _check_month_used(ask: Ask, expected: str) -> None:
    where = f"{ask.tool}({ask.arguments}) at {ask.clock}"
    assert CURRENT not in ask.every_value_sent(), f"{where}: sent 'current' to YNAB"
    sent = ask.months_sent()
    assert all(m == expected for m in sent), f"{where}: months sent to YNAB {sent}"
    if ask.tool in LISTING_TOOLS:
        assert ask.listed_ids() == _listing_for(expected)[ask.tool], f"{where}: listed {ask.output}"
    else:
        assert sent, f"{where}: no month was sent to YNAB"
    if ask.tool in MONTH_IN_OUTPUT:
        assert json.loads(ask.output)["month"] == expected, f"{where}: answered {ask.output}"
    if ask.arguments.get("dry_run") is False:
        # The real run must have made its write, or the months above say nothing about it.
        writes = [c for c in ask.fake.calls if c.name == "update_category_for_month"]
        assert writes, f"{where}: the real run wrote nothing"
        assert json.loads(ask.output)["failed"] == [], f"{where}: answered {ask.output}"


def _listing_for(month: str) -> dict[str, list[str]]:
    return {
        "get_money_movements_for_month": sorted(m.id for m in MOVEMENTS if m.month == month),
        "get_money_movement_groups_for_month": sorted(g.id for g in GROUPS if g.month == month),
    }


# ── Steps ────────────────────────────────────────────────────


@given("it is 11 PM on November 30, 2026 on my computer, which is already December in UTC")
def edge_of_month(world):
    world.set_clock(EDGE_CLOCK)
    assert dt.date.today() == _REAL_DATE(2026, 11, 30)
    assert dt.datetime.now().hour == 23
    assert dt.datetime.now(dt.timezone.utc).date() == _REAL_DATE(2026, 12, 1)
    assert dt.datetime.now().astimezone(dt.timezone.utc).date() == _REAL_DATE(2026, 12, 1)
    assert time.gmtime().tm_mday == 1 and time.localtime().tm_mday == 30


@when(parsers.parse("I ask {tool} for the current month"))
def ask_tool_for_current(world, tool):
    assert tool in MONTH_TOOLS, f"unknown tool {tool}"
    world.tool = tool
    world.ask(tool, CURRENT)


@then("it uses November 2026")
def uses_november(world):
    assert world.asks
    for ask in world.asks:
        _check_month_used(ask, NOVEMBER_2026)
    # November must come from the clock at the time of asking, not from a month
    # worked out once and kept: ask again on another day, expect that day's month.
    world.set_clock(JULY_CLOCK)
    for ask in world.ask(world.tool, CURRENT):
        _check_month_used(ask, JULY_2027)


@when("I ask for March 2026")
def ask_for_march(world):
    for clock in OTHER_CLOCKS:
        world.set_clock(clock)
        for tool in MONTH_TOOLS:
            world.ask(tool, MARCH_2026)


@then("March 2026 is used, whatever today's date is")
def march_is_used(world):
    expected_asks = len(OTHER_CLOCKS) * sum(len(_argument_sets(t, MARCH_2026)) for t in MONTH_TOOLS)
    assert len(world.asks) == expected_asks
    for ask in world.asks:
        _check_month_used(ask, MARCH_2026)


@given("I moved money between categories this month")
def moved_money_this_month(world):
    # "This month" at the edge: November locally, December already in UTC.
    world.set_clock(EDGE_CLOCK)
    world.moved_this_month = ["mm-nov-1", "mm-nov-2"]
    this_month = [m for m in world.fake_data.movements if m.month == NOVEMBER_2026]
    assert sorted(m.id for m in this_month) == world.moved_this_month


@when("I ask for the current month's money movements")
def ask_for_current_movements(world):
    world.ask("get_money_movements_for_month", CURRENT)


@then("those movements are listed")
def those_movements_listed(world):
    (ask,) = world.asks
    assert ask.listed_ids() == world.moved_this_month
