"""Tests for CacheService transaction history handling and write invalidation.

YNAB returns only roughly the last year of transactions when no since_date is
sent, so the cache must always request full history explicitly. A failed delta
sync may serve cached data only when the failure is transient. A write must
drop every TTL response it makes stale, so the next read goes back to YNAB.
"""

from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select

import src.db.engine as db_engine
from src.cache.service import (
    ENDPOINT_TRANSACTIONS,
    FULL_HISTORY_SINCE,
    CacheService,
)
from src.db.engine import get_session, init_db
from src.db.tables import ResponseCache, ServerKnowledge
from src.models import (
    Account,
    Category,
    CategoryGroup,
    MonthDetail,
    MonthSummary,
    Payee,
    PayeeLocation,
    PlanDetail,
    PlanSettings,
    PlanSummary,
    ScheduledSubtransaction,
    ScheduledTransaction,
    Subtransaction,
    Transaction,
    User,
)
from src.ynab_client import YNABError


def _settings():
    s = MagicMock()
    s.delta_min_interval = 0
    s.retry_max_attempts = 1
    s.retry_base_delay = 0
    s.retry_max_delay = 0
    s.ttl_single_entity = 60
    s.ttl_month_detail = 120
    s.ttl_budgets = 300
    return s


def _txn(id: str, date: str) -> Transaction:
    return Transaction(id=id, date=date, amount=-1000)


def _cat(budgeted: int) -> Category:
    return Category(id="cat-1", category_group_id="group-1", name="Groceries", budgeted=budgeted)


def _month(month: str, budgeted: int) -> MonthDetail:
    return MonthDetail(month=month, budgeted=budgeted, categories=[_cat(budgeted)])


def _mock_writes(client) -> None:
    txn = _txn("txn-1", "2026-03-05")
    group = CategoryGroup(id="group-1", name="Food")
    scheduled = ScheduledTransaction(id="sched-1")
    client.create_transaction = AsyncMock(return_value=txn)
    client.create_transactions = AsyncMock(return_value=[txn])
    client.update_transaction = AsyncMock(return_value=txn)
    client.update_transactions = AsyncMock(return_value=[txn])
    client.delete_transaction = AsyncMock(return_value=txn)
    client.import_transactions = AsyncMock(return_value=["txn-1"])
    client.create_account = AsyncMock(
        return_value=Account(id="acct-1", name="Checking", type="checking")
    )
    client.create_category = AsyncMock(return_value=_cat(0))
    client.update_category = AsyncMock(return_value=_cat(0))
    client.update_category_for_month = AsyncMock(return_value=_cat(5000))
    client.update_category_group = AsyncMock(return_value=group)
    client.create_category_group = AsyncMock(return_value=group)
    client.create_payee = AsyncMock(return_value=Payee(id="payee-2", name="Bakery"))
    client.update_payee = AsyncMock(return_value=Payee(id="payee-1", name="Grocer"))
    client.create_scheduled_transaction = AsyncMock(return_value=scheduled)
    client.update_scheduled_transaction = AsyncMock(return_value=scheduled)
    client.delete_scheduled_transaction = AsyncMock(return_value=scheduled)


async def _cached_keys() -> set[str]:
    async with get_session() as session:
        result = await session.execute(select(ResponseCache.cache_key))
        return set(result.scalars().all())


@pytest_asyncio.fixture
async def db(tmp_path):
    db_engine._engine = None
    db_engine._session_factory = None
    await init_db(str(tmp_path / "cache.db"))
    yield
    await db_engine._engine.dispose()
    db_engine._engine = None
    db_engine._session_factory = None


@pytest.fixture
def client():
    c = MagicMock()
    c.get_transactions = AsyncMock(
        return_value=([_txn("old", "2023-05-01"), _txn("new", "2026-10-01")], 42)
    )
    c.get_transactions_by_payee = AsyncMock(return_value=[])
    c.get_transactions_by_category = AsyncMock(return_value=[])
    return c


class TestFullHistorySync:
    @pytest.mark.asyncio
    async def test_initial_sync_requests_full_history(self, db, client):
        cache = CacheService(client, _settings())

        txns = await cache.get_transactions("plan-1")

        client.get_transactions.assert_called_once_with(
            "plan-1", since_date=FULL_HISTORY_SINCE, last_knowledge_of_server=None
        )
        assert {t.id for t in txns} == {"old", "new"}

    @pytest.mark.asyncio
    async def test_old_since_date_returns_old_transactions(self, db, client):
        cache = CacheService(client, _settings())

        txns = await cache.get_transactions("plan-1", since_date="2022-01-01")
        assert {t.id for t in txns} == {"old", "new"}

        txns = await cache.get_transactions("plan-1", since_date="2026-01-01")
        assert {t.id for t in txns} == {"new"}

    @pytest.mark.asyncio
    async def test_delta_sync_keeps_full_history_param(self, db, client):
        cache = CacheService(client, _settings())
        await cache.get_transactions("plan-1")
        client.get_transactions.return_value = ([], 43)

        await cache.get_transactions("plan-1")

        assert client.get_transactions.call_args.kwargs == {
            "since_date": FULL_HISTORY_SINCE,
            "last_knowledge_of_server": 42,
        }

    @pytest.mark.asyncio
    async def test_legacy_one_year_cache_is_rebuilt(self, db, client):
        # A cache written before this fix tracked knowledge under "transactions".
        async with get_session() as session:
            session.add(ServerKnowledge(
                plan_id="plan-1", endpoint="transactions", knowledge=999,
                last_synced_at=datetime.now(timezone.utc),
            ))
            await session.commit()
        assert ENDPOINT_TRANSACTIONS != "transactions"
        cache = CacheService(client, _settings())

        await cache.get_transactions("plan-1")

        # Full fetch, not a delta from the legacy knowledge.
        assert client.get_transactions.call_args.kwargs["last_knowledge_of_server"] is None


class TestDirectTransactionEndpoints:
    @pytest.mark.asyncio
    async def test_by_payee_defaults_to_full_history(self, db, client):
        cache = CacheService(client, _settings())
        await cache.get_transactions_by_payee("payee-1", "plan-1")
        client.get_transactions_by_payee.assert_called_once_with(
            "payee-1", "plan-1", since_date=FULL_HISTORY_SINCE, type=None
        )

    @pytest.mark.asyncio
    async def test_by_payee_respects_caller_since_date(self, db, client):
        cache = CacheService(client, _settings())
        await cache.get_transactions_by_payee("payee-1", "plan-1", since_date="2026-01-01")
        client.get_transactions_by_payee.assert_called_once_with(
            "payee-1", "plan-1", since_date="2026-01-01", type=None
        )

    @pytest.mark.asyncio
    async def test_by_category_defaults_to_full_history(self, db, client):
        cache = CacheService(client, _settings())
        await cache.get_transactions_by_category("cat-1", "plan-1")
        client.get_transactions_by_category.assert_called_once_with(
            "cat-1", "plan-1", since_date=FULL_HISTORY_SINCE, type=None
        )


class TestDeltaSyncFallback:
    """A failed delta sync may fall back to cached data only when the failure is
    transient. Anything else (e.g. a revoked or wrong API key) must surface:
    otherwise every read keeps silently returning the last good sync."""

    @pytest_asyncio.fixture
    async def warm_cache(self, db, client):
        cache = CacheService(client, _settings())
        await cache.get_transactions("plan-1")  # first sync fills the cache
        return cache

    @pytest.mark.asyncio
    async def test_auth_error_is_raised_despite_cached_data(self, warm_cache, client):
        client.get_transactions.side_effect = YNABError(401, "401", "Unauthorized")

        with pytest.raises(YNABError) as exc_info:
            await warm_cache.get_transactions("plan-1")
        assert exc_info.value.status_code == 401

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [403, 404])
    async def test_other_client_errors_are_raised(self, warm_cache, client, status):
        client.get_transactions.side_effect = YNABError(status, str(status), "nope")

        with pytest.raises(YNABError):
            await warm_cache.get_transactions("plan-1")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("exc", [
        YNABError(503, "503", "Service Unavailable"),
        YNABError(429, "429", "Too Many Requests"),
        httpx.ConnectError("offline"),
    ])
    async def test_transient_error_falls_back_to_cache(self, warm_cache, client, exc):
        client.get_transactions.side_effect = exc

        txns = await warm_cache.get_transactions("plan-1")

        assert {t.id for t in txns} == {"old", "new"}

    @pytest.mark.asyncio
    async def test_category_auth_error_is_raised_despite_cached_data(self, db, client):
        client.get_categories = AsyncMock(return_value=([], 7))
        cache = CacheService(client, _settings())
        await cache.get_categories("plan-1")
        client.get_categories.side_effect = YNABError(401, "401", "Unauthorized")

        with pytest.raises(YNABError):
            await cache.get_categories("plan-1")

    @pytest.mark.asyncio
    async def test_category_transient_error_falls_back_to_cache(self, db, client):
        client.get_categories = AsyncMock(return_value=([], 7))
        cache = CacheService(client, _settings())
        await cache.get_categories("plan-1")
        client.get_categories.side_effect = httpx.ConnectError("offline")

        assert await cache.get_categories("plan-1") == []


class TestMonthWriteInvalidation:
    """update_category_for_month must drop cached month reads, or get_month and
    get_category_for_month keep returning the old budgeted amount for the TTL."""

    @pytest.fixture
    def month_client(self, client):
        client.get_month = AsyncMock(return_value=_month("2026-03-01", 1000))
        client.get_category_for_month = AsyncMock(return_value=_cat(1000))
        client.update_category_for_month = AsyncMock(return_value=_cat(5000))
        return client

    @pytest.mark.asyncio
    async def test_get_month_refetches_after_write(self, db, month_client):
        cache = CacheService(month_client, _settings())
        await cache.get_month("2026-03-01", "plan-1")
        await cache.get_month("2026-03-01", "plan-1")
        assert month_client.get_month.call_count == 1
        month_client.get_month.return_value = _month("2026-03-01", 5000)

        await cache.update_category_for_month("2026-03-01", "cat-1", 5000000, "plan-1")
        m = await cache.get_month("2026-03-01", "plan-1")

        assert month_client.get_month.call_count == 2
        month_client.get_month.assert_called_with("2026-03-01", "plan-1")
        assert m.budgeted == 5000
        assert m.categories[0].budgeted == 5000

    @pytest.mark.asyncio
    async def test_get_category_for_month_refetches_after_write(self, db, month_client):
        cache = CacheService(month_client, _settings())
        await cache.get_category_for_month("2026-03-01", "cat-1", "plan-1")
        await cache.get_category_for_month("2026-03-01", "cat-1", "plan-1")
        assert month_client.get_category_for_month.call_count == 1
        month_client.get_category_for_month.return_value = _cat(5000)

        await cache.update_category_for_month("2026-03-01", "cat-1", 5000000, "plan-1")
        cat = await cache.get_category_for_month("2026-03-01", "cat-1", "plan-1")

        assert month_client.get_category_for_month.call_count == 2
        month_client.get_category_for_month.assert_called_with("2026-03-01", "cat-1", "plan-1")
        assert cat.budgeted == 5000

    @pytest.mark.asyncio
    @pytest.mark.parametrize("write_month", ["current", "2026-03-01"])
    async def test_current_alias_and_explicit_date_are_both_dropped(
        self, db, month_client, write_month
    ):
        cache = CacheService(month_client, _settings())
        await cache.get_month("current", "plan-1")
        await cache.get_month("2026-03-01", "plan-1")
        await cache.get_category_for_month("current", "cat-1", "plan-1")
        await cache.get_category_for_month("2026-03-01", "cat-1", "plan-1")
        assert await _cached_keys() == {
            "month_detail:plan-1:current",
            "month_detail:plan-1:2026-03-01",
            "category_month:plan-1:current:cat-1",
            "category_month:plan-1:2026-03-01:cat-1",
        }

        await cache.update_category_for_month(write_month, "cat-1", 5000000, "plan-1")

        assert await _cached_keys() == set()

    @pytest.mark.asyncio
    async def test_later_months_and_other_categories_are_dropped(self, db, month_client):
        # Balances carry forward, so a March write changes April too.
        cache = CacheService(month_client, _settings())
        await cache.get_month("2026-04-01", "plan-1")
        await cache.get_category_for_month("2026-04-01", "cat-1", "plan-1")
        await cache.get_category_for_month("2026-03-01", "cat-2", "plan-1")

        await cache.update_category_for_month("2026-03-01", "cat-1", 5000000, "plan-1")

        assert await _cached_keys() == set()

    @pytest.mark.asyncio
    async def test_other_plans_stay_cached(self, db, month_client):
        cache = CacheService(month_client, _settings())
        await cache.get_month("2026-03-01", "plan-10")
        await cache.get_category_for_month("2026-03-01", "cat-1", "plan-10")

        await cache.update_category_for_month("2026-03-01", "cat-1", 5000000, "plan-1")

        assert await _cached_keys() == {
            "month_detail:plan-10:2026-03-01",
            "category_month:plan-10:2026-03-01:cat-1",
        }


MONTH_KEYS = {
    "month_detail:plan-1:current",
    "category_month:plan-1:current:cat-1",
}
TRANSACTION_LIST_KEYS = {
    "transactions:month:plan-1:current:none:none",
    "transactions:category:plan-1:cat-1:none:none",
    "transactions:payee:plan-1:payee-1:none:none",
}
PLAN_KEY = {"plan:plan-1"}
BALANCE_KEYS = MONTH_KEYS | {"account:plan-1:acct-1", "category:plan-1:cat-1"}
# txn-2 stands in for the other side of a transfer.
TRANSACTION_KEYS = TRANSACTION_LIST_KEYS | {
    "transaction:plan-1:txn-1",
    "transaction:plan-1:txn-2",
}
PAYEE_KEY = {"payee:plan-1:payee-1"}
SCHEDULED_KEY = {"scheduled_transaction:plan-1:sched-1"}
MONEY_KEYS = PLAN_KEY | BALANCE_KEYS | TRANSACTION_KEYS
PLAN_1_KEYS = MONEY_KEYS | PAYEE_KEY | SCHEDULED_KEY | {
    "plan_settings:plan-1",
    "payee_locations:plan-1",
    "payee_location:plan-1:loc-1",
    "scheduled_transaction:plan-1:sched-10",
}
ALL_KEYS = (
    {"user", "plans"}
    | PLAN_1_KEYS
    | {key.replace("plan-1", "plan-10") for key in PLAN_1_KEYS}
)

WRITES = {
    "create_transaction": lambda c: c.create_transaction({}, "plan-1"),
    "create_transactions": lambda c: c.create_transactions([{}], "plan-1"),
    "update_transaction": lambda c: c.update_transaction("txn-1", {}, "plan-1"),
    "update_transactions": lambda c: c.update_transactions([{}], "plan-1"),
    "delete_transaction": lambda c: c.delete_transaction("txn-1", "plan-1"),
    "import_transactions": lambda c: c.import_transactions("plan-1"),
    "create_account": lambda c: c.create_account({}, "plan-1"),
    "create_category": lambda c: c.create_category({}, "plan-1"),
    "update_category": lambda c: c.update_category("cat-1", {}, "plan-1"),
    "update_category_for_month": lambda c: c.update_category_for_month(
        "2026-03-01", "cat-1", 5000000, "plan-1"
    ),
    "update_category_group": lambda c: c.update_category_group("group-1", {}, "plan-1"),
    "create_category_group": lambda c: c.create_category_group({}, "plan-1"),
    "create_payee": lambda c: c.create_payee({}, "plan-1"),
    "update_payee": lambda c: c.update_payee("payee-1", {}, "plan-1"),
    "create_scheduled_transaction": lambda c: c.create_scheduled_transaction({}, "plan-1"),
    "update_scheduled_transaction": lambda c: c.update_scheduled_transaction(
        "sched-1", {}, "plan-1"
    ),
    "delete_scheduled_transaction": lambda c: c.delete_scheduled_transaction("sched-1", "plan-1"),
}


class TestWriteInvalidation:
    """Each write drops exactly the TTL reads whose data it changes, and every
    other TTL read survives. Every write changes the plan export; money moves
    change every balance and every cached transaction; renames change names shown
    on transactions; an updated or deleted entity loses its fallback entry.
    Nothing outside the written plan is touched."""

    @pytest_asyncio.fixture
    async def warm_cache(self, db, client):
        txn = _txn("txn-1", "2026-03-05")
        scheduled = ScheduledTransaction(id="sched-1")
        client.get_user = AsyncMock(return_value=User(id="user-1"))
        client.get_plans = AsyncMock(return_value=[PlanSummary(id="plan-1", name="Home")])
        client.get_plan = AsyncMock(return_value=PlanDetail(id="plan-1", name="Home"))
        client.get_plan_settings = AsyncMock(return_value=PlanSettings())
        client.get_accounts = AsyncMock(return_value=([], 1))
        client.get_account = AsyncMock(
            return_value=Account(id="acct-1", name="Checking", type="checking")
        )
        client.get_payee_locations = AsyncMock(return_value=[])
        client.get_payee_location = AsyncMock(return_value=PayeeLocation(
            id="loc-1", payee_id="payee-1", latitude="0", longitude="0",
        ))
        client.get_month = AsyncMock(return_value=_month("2026-03-01", 1000))
        client.get_category_for_month = AsyncMock(return_value=_cat(1000))
        client.get_transactions_by_month = AsyncMock(return_value=([], 1))
        client.get_transaction = AsyncMock(return_value=txn)
        client.get_categories = AsyncMock(return_value=([], 1))
        client.get_category = AsyncMock(return_value=_cat(1000))
        client.get_payees = AsyncMock(return_value=([], 1))
        client.get_payee = AsyncMock(return_value=Payee(id="payee-1", name="Grocer"))
        client.get_scheduled_transactions = AsyncMock(return_value=([], 1))
        client.get_scheduled_transaction = AsyncMock(return_value=scheduled)
        _mock_writes(client)

        cache = CacheService(client, _settings())
        await cache.get_user()
        await cache.get_plans()
        for plan_id in ("plan-1", "plan-10"):
            await cache.get_plan(plan_id)
            await cache.get_plan_settings(plan_id)
            await cache.get_payee_locations(plan_id)
            await cache.get_month("current", plan_id)
            await cache.get_category_for_month("current", "cat-1", plan_id)
            await cache.get_transactions_by_month("current", plan_id)
            await cache.get_transactions_by_category("cat-1", plan_id)
            await cache.get_transactions_by_payee("payee-1", plan_id)
            # Not in the delta caches, so these reads go through the fallback.
            await cache.get_account("acct-1", plan_id)
            await cache.get_transaction("txn-1", plan_id)
            await cache.get_transaction("txn-2", plan_id)
            await cache.get_category("cat-1", plan_id)
            await cache.get_payee("payee-1", plan_id)
            await cache.get_payee_location("loc-1", plan_id)
            await cache.get_scheduled_transaction("sched-1", plan_id)
            await cache.get_scheduled_transaction("sched-10", plan_id)
        return cache

    @pytest.mark.asyncio
    @pytest.mark.parametrize("write, dropped", [
        ("create_transaction", MONEY_KEYS),
        ("create_transactions", MONEY_KEYS),
        ("update_transaction", MONEY_KEYS),
        ("update_transactions", MONEY_KEYS),
        ("delete_transaction", MONEY_KEYS),
        ("import_transactions", MONEY_KEYS),
        ("create_account", MONEY_KEYS),
        ("update_category", MONEY_KEYS),
        ("update_category_for_month", PLAN_KEY | BALANCE_KEYS),
        ("create_category", PLAN_KEY | BALANCE_KEYS),
        ("update_category_group", PLAN_KEY | BALANCE_KEYS),
        ("update_payee", PLAN_KEY | TRANSACTION_KEYS | PAYEE_KEY | {
            "scheduled_transaction:plan-1:sched-1",
            "scheduled_transaction:plan-1:sched-10",
        }),
        ("create_category_group", PLAN_KEY),
        ("create_payee", PLAN_KEY),
        ("create_scheduled_transaction", PLAN_KEY),
        ("update_scheduled_transaction", PLAN_KEY | SCHEDULED_KEY),
        ("delete_scheduled_transaction", PLAN_KEY | SCHEDULED_KEY),
    ])
    async def test_write_drops_stale_reads(self, warm_cache, write, dropped):
        before = await _cached_keys()
        assert before == ALL_KEYS

        await WRITES[write](warm_cache)

        assert await _cached_keys() == before - dropped

    def test_every_write_is_covered(self):
        writes = {
            name for name in vars(CacheService)
            if name.startswith(("create_", "update_", "delete_", "import_"))
        }
        assert writes == set(WRITES)

    @pytest.mark.asyncio
    async def test_entity_key_is_matched_exactly(self, warm_cache):
        await warm_cache.delete_scheduled_transaction("sched-1", "plan-1")

        assert "scheduled_transaction:plan-1:sched-10" in await _cached_keys()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("plan_id", ["plan_1", "%"])
    async def test_like_wildcards_in_ids_match_literally(self, warm_cache, plan_id):
        # Unescaped, "plan_1" would match "plan-1" and "%" would match every plan.
        before = await _cached_keys()

        await warm_cache.update_transaction("txn-1", {}, plan_id)

        assert await _cached_keys() == before

    @pytest.mark.asyncio
    async def test_month_read_after_transaction_returns_new_activity(self, warm_cache, client):
        client.get_month.return_value = MonthDetail(month="2026-03-01", activity=-1000)
        calls_before = client.get_month.call_count

        await warm_cache.create_transaction({}, "plan-1")
        m = await warm_cache.get_month("current", "plan-1")

        assert client.get_month.call_count == calls_before + 1
        client.get_month.assert_called_with("current", "plan-1")
        assert m.activity == -1000

    @pytest.mark.asyncio
    async def test_deleted_transaction_is_not_served_from_cache(self, warm_cache, client):
        deleted = Transaction(id="txn-1", date="2026-03-05", amount=-1000, deleted=True)
        client.delete_transaction.return_value = deleted
        client.get_transaction.return_value = deleted
        calls_before = client.get_transaction.call_count

        await warm_cache.delete_transaction("txn-1", "plan-1")
        txn = await warm_cache.get_transaction("txn-1", "plan-1")

        assert client.get_transaction.call_count == calls_before + 1
        client.get_transaction.assert_called_with("txn-1", "plan-1")
        assert txn.deleted is True


# Delta-synced reads; each calls the client fetch of the same name.
DELTA_FETCHES = (
    "get_accounts",
    "get_categories",
    "get_months",
    "get_payees",
    "get_transactions",
    "get_scheduled_transactions",
    "get_money_movements",
    "get_money_movement_groups",
)
TRANSACTION_RESYNCS = {
    ("get_accounts", "plan-1", 50),
    ("get_categories", "plan-1", 50),
    ("get_months", "plan-1", 50),
    ("get_payees", "plan-1", 50),
    ("get_transactions", "plan-1", 50),
}
# Fetches the next reads make after each write, as (fetch, plan, knowledge sent).
# 50 is a cheap delta request; None is a full fetch after invalidated knowledge.
RESYNCS = {
    "create_transaction": TRANSACTION_RESYNCS,
    "create_transactions": TRANSACTION_RESYNCS,
    "update_transaction": TRANSACTION_RESYNCS,
    "update_transactions": TRANSACTION_RESYNCS,
    "delete_transaction": TRANSACTION_RESYNCS,
    "import_transactions": {
        ("get_accounts", "plan-1", 50),
        ("get_categories", "plan-1", 50),
        ("get_months", "plan-1", 50),
        ("get_payees", "plan-1", 50),
        ("get_transactions", "plan-1", None),
    },
    "create_account": {
        ("get_accounts", "plan-1", None),
        ("get_categories", "plan-1", 50),
        ("get_months", "plan-1", 50),
        ("get_payees", "plan-1", 50),
        ("get_transactions", "plan-1", 50),
    },
    "create_category": {("get_categories", "plan-1", None)},
    "update_category": {("get_categories", "plan-1", None)},
    "update_category_for_month": {
        ("get_categories", "plan-1", None),
        ("get_months", "plan-1", None),
        ("get_money_movements", "plan-1", 50),
        ("get_money_movement_groups", "plan-1", 50),
    },
    "update_category_group": {("get_categories", "plan-1", None)},
    "create_category_group": {("get_categories", "plan-1", None)},
    "create_payee": {("get_payees", "plan-1", None)},
    "update_payee": {("get_payees", "plan-1", None)},
    "create_scheduled_transaction": {
        ("get_payees", "plan-1", 50),
        ("get_scheduled_transactions", "plan-1", None),
    },
    "update_scheduled_transaction": {
        ("get_payees", "plan-1", 50),
        ("get_scheduled_transactions", "plan-1", None),
    },
    "delete_scheduled_transaction": {("get_scheduled_transactions", "plan-1", None)},
}


class TestDeltaResyncAfterWrite:
    """A write whose side effects land in other delta caches makes their next read
    sync at once, as a delta request from the kept knowledge. Without it, reads
    serve the old balances for up to delta_min_interval. Other plans are untouched."""

    @pytest_asyncio.fixture
    async def synced_cache(self, db, client):
        settings = _settings()
        settings.delta_min_interval = 30
        client.get_accounts = AsyncMock(return_value=(
            [Account(id="acct-1", name="Checking", type="checking", balance=1000)], 50,
        ))
        client.get_categories = AsyncMock(return_value=(
            [CategoryGroup(id="group-1", name="Food", categories=[_cat(1000)])], 50,
        ))
        client.get_months = AsyncMock(return_value=([MonthSummary(month="2026-03-01")], 50))
        client.get_payees = AsyncMock(return_value=([Payee(id="payee-1", name="Grocer")], 50))
        client.get_transactions = AsyncMock(return_value=(
            [_txn("txn-1", "2026-03-05"), Transaction(id="txn-2", date="2026-03-05", amount=1000)],
            50,
        ))
        client.get_scheduled_transactions = AsyncMock(return_value=([], 50))
        client.get_money_movements = AsyncMock(return_value=([], 50))
        client.get_money_movement_groups = AsyncMock(return_value=([], 50))
        _mock_writes(client)

        cache = CacheService(client, settings)
        await self._read_all(cache)
        for fetch in DELTA_FETCHES:
            getattr(client, fetch).reset_mock()
        return cache

    @staticmethod
    async def _read_all(cache) -> None:
        for plan_id in ("plan-1", "plan-10"):
            for read in DELTA_FETCHES:
                await getattr(cache, read)(plan_id)

    async def _fetches_on_next_read(self, cache, client) -> set:
        await self._read_all(cache)
        return {
            (fetch, call.args[0], call.kwargs["last_knowledge_of_server"])
            for fetch in DELTA_FETCHES
            for call in getattr(client, fetch).call_args_list
        }

    @pytest.mark.asyncio
    async def test_reads_stay_cached_without_a_write(self, synced_cache, client):
        assert await self._fetches_on_next_read(synced_cache, client) == set()

    def test_every_write_is_covered(self):
        assert set(RESYNCS) == set(WRITES)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("write", RESYNCS)
    async def test_write_resyncs_changed_endpoints(self, synced_cache, client, write):
        await WRITES[write](synced_cache)

        assert await self._fetches_on_next_read(synced_cache, client) == RESYNCS[write]

    @pytest.mark.asyncio
    async def test_account_and_category_show_new_amounts_after_transaction(
        self, synced_cache, client
    ):
        client.get_accounts.return_value = (
            [Account(id="acct-1", name="Checking", type="checking", balance=500)], 51,
        )
        moved = Category(
            id="cat-1", category_group_id="group-1", name="Groceries",
            budgeted=1000, activity=-500, balance=500,
        )
        client.get_categories.return_value = (
            [CategoryGroup(id="group-1", name="Food", categories=[moved])], 51,
        )

        await synced_cache.create_transaction({}, "plan-1")
        account = await synced_cache.get_account("acct-1", "plan-1")
        category = await synced_cache.get_category("cat-1", "plan-1")

        client.get_accounts.assert_called_once_with("plan-1", last_knowledge_of_server=50)
        client.get_categories.assert_called_once_with("plan-1", last_knowledge_of_server=50)
        assert account.balance == 500
        assert category.activity == -500
        assert category.balance == 500

    @pytest.mark.asyncio
    async def test_transfer_counterpart_shows_new_amount(self, synced_cache, client):
        client.update_transaction.return_value = Transaction(
            id="txn-1", date="2026-03-05", amount=-2000,
        )
        client.get_transactions.return_value = (
            [
                Transaction(id="txn-1", date="2026-03-05", amount=-2000),
                Transaction(id="txn-2", date="2026-03-05", amount=2000),
            ],
            51,
        )

        await synced_cache.update_transaction("txn-1", {}, "plan-1")
        counterpart = await synced_cache.get_transaction("txn-2", "plan-1")

        client.get_transactions.assert_called_once_with(
            "plan-1", since_date=FULL_HISTORY_SINCE, last_knowledge_of_server=50
        )
        assert counterpart.amount == 2000


def _payee_names(entities) -> dict:
    return {
        e.id: (e.payee_name, [sub.payee_name for sub in e.subtransactions])
        for e in entities
    }


class TestPayeeRename:
    """YNAB's delta never re-sends a transaction whose only change is its payee's
    name, so a rename rewrites the name on that plan's cached transactions and
    scheduled transactions, splits included. Other payees and plans are untouched."""

    @pytest_asyncio.fixture
    async def synced_cache(self, db, client):
        settings = _settings()
        settings.delta_min_interval = 30
        grocer = {"payee_id": "payee-1", "payee_name": "Grocer"}
        bakery = {"payee_id": "payee-2", "payee_name": "Bakery"}
        client.get_transactions = AsyncMock(return_value=([
            Transaction(id="txn-1", date="2026-03-05", amount=-1000, **grocer),
            Transaction(id="txn-2", date="2026-03-05", amount=-1000, **bakery),
            Transaction(
                id="txn-3", date="2026-03-05", amount=-2000, **bakery,
                subtransactions=[
                    Subtransaction(id="sub-1", transaction_id="txn-3", amount=-1000, **grocer),
                    Subtransaction(id="sub-2", transaction_id="txn-3", amount=-1000, **bakery),
                ],
            ),
        ], 70))
        client.get_scheduled_transactions = AsyncMock(return_value=([
            ScheduledTransaction(id="sched-1", **grocer),
            ScheduledTransaction(
                id="sched-2", **bakery,
                subtransactions=[
                    ScheduledSubtransaction(
                        id="ssub-1", scheduled_transaction_id="sched-2", **grocer
                    ),
                ],
            ),
        ], 70))
        client.get_transactions_by_month = AsyncMock(return_value=(
            [Transaction(id="txn-1", date="2026-03-05", amount=-1000, **grocer)], 70,
        ))
        _mock_writes(client)
        client.update_payee.return_value = Payee(id="payee-1", name="Corner Shop")

        cache = CacheService(client, settings)
        for plan_id in ("plan-1", "plan-10"):
            await cache.get_transactions(plan_id)
            await cache.get_scheduled_transactions(plan_id)
            await cache.get_transactions_by_month("2026-03-01", plan_id)
        client.get_transactions.reset_mock()
        client.get_scheduled_transactions.reset_mock()
        return cache

    @pytest.mark.asyncio
    async def test_get_transaction_shows_new_name(self, synced_cache, client):
        await synced_cache.update_payee("payee-1", {"name": "Corner Shop"}, "plan-1")
        txn = await synced_cache.get_transaction("txn-1", "plan-1")

        client.get_transactions.assert_not_called()
        assert txn.payee_name == "Corner Shop"

    @pytest.mark.asyncio
    async def test_transaction_list_shows_new_name_on_payee_and_splits(self, synced_cache, client):
        await synced_cache.update_payee("payee-1", {"name": "Corner Shop"}, "plan-1")

        assert _payee_names(await synced_cache.get_transactions("plan-1")) == {
            "txn-1": ("Corner Shop", []),
            "txn-2": ("Bakery", []),
            "txn-3": ("Bakery", ["Corner Shop", "Bakery"]),
        }
        client.get_transactions.assert_not_called()

    @pytest.mark.asyncio
    async def test_scheduled_list_shows_new_name_on_payee_and_splits(self, synced_cache, client):
        await synced_cache.update_payee("payee-1", {"name": "Corner Shop"}, "plan-1")

        assert _payee_names(await synced_cache.get_scheduled_transactions("plan-1")) == {
            "sched-1": ("Corner Shop", []),
            "sched-2": ("Bakery", ["Corner Shop"]),
        }
        client.get_scheduled_transactions.assert_not_called()

    @pytest.mark.asyncio
    async def test_month_list_refetches_with_new_name(self, synced_cache, client):
        client.get_transactions_by_month.return_value = ([Transaction(
            id="txn-1", date="2026-03-05", amount=-1000,
            payee_id="payee-1", payee_name="Corner Shop",
        )], 71)
        calls_before = client.get_transactions_by_month.call_count

        await synced_cache.update_payee("payee-1", {"name": "Corner Shop"}, "plan-1")
        txns = await synced_cache.get_transactions_by_month("2026-03-01", "plan-1")

        assert client.get_transactions_by_month.call_count == calls_before + 1
        assert _payee_names(txns) == {"txn-1": ("Corner Shop", [])}

    @pytest.mark.asyncio
    async def test_other_plan_keeps_old_name(self, synced_cache):
        await synced_cache.update_payee("payee-1", {"name": "Corner Shop"}, "plan-1")

        assert _payee_names(await synced_cache.get_transactions("plan-10")) == {
            "txn-1": ("Grocer", []),
            "txn-2": ("Bakery", []),
            "txn-3": ("Bakery", ["Grocer", "Bakery"]),
        }
        assert _payee_names(await synced_cache.get_scheduled_transactions("plan-10")) == {
            "sched-1": ("Grocer", []),
            "sched-2": ("Bakery", ["Grocer"]),
        }
