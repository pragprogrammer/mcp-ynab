import inspect
import json
import sys
from datetime import date
from functools import wraps

import httpx
from mcp.server.mcpserver import MCPServer
from sqlalchemy.exc import DBAPIError

from src.cache.service import CacheService
from src.config import Settings
from src.db.engine import init_db
from src.models.account import ACCOUNT_DEFAULT_EXCLUDE, Account
from src.models.category import (
    CATEGORY_DEFAULT_EXCLUDE,
    CATEGORY_GROUP_DEFAULT_EXCLUDE,
    Category,
    CategoryGroup,
)
from src.models.common import YNABBaseModel
from src.models.money_movement import (
    MONEY_MOVEMENT_DEFAULT_EXCLUDE,
    MONEY_MOVEMENT_GROUP_DEFAULT_EXCLUDE,
    MoneyMovement,
    MoneyMovementGroup,
)
from src.models.month import MONTH_DEFAULT_EXCLUDE, MonthDetail, MonthSummary
from src.models.payee import PAYEE_DEFAULT_EXCLUDE, Payee
from src.models.payee_location import PAYEE_LOCATION_DEFAULT_EXCLUDE, PayeeLocation
from src.models.plan import PLAN_DEFAULT_EXCLUDE, PlanDetail, PlanSettings, PlanSummary
from src.models.scheduled_transaction import (
    SCHEDULED_SUBTRANSACTION_DEFAULT_EXCLUDE,
    SCHEDULED_TRANSACTION_DEFAULT_EXCLUDE,
    ScheduledSubtransaction,
    ScheduledTransaction,
)
from src.models.transaction import (
    SUBTRANSACTION_DEFAULT_EXCLUDE,
    TRANSACTION_DEFAULT_EXCLUDE,
    HybridTransaction,
    Subtransaction,
    Transaction,
)
from src.models.server_info import SERVER_INFO_DEFAULT_EXCLUDE, ServerInfo
from src.models.user import User
from src.ynab_client import InvalidIdError, YNABClient, YNABError, check_id

try:
    settings = Settings()  # type: ignore[call-arg]
except Exception as e:
    print(f"ERROR: {e}", file=sys.stderr)
    sys.exit(1)

mcp = MCPServer("ynab")
client = YNABClient(settings.ynab_api_key, timeout=settings.http_timeout)
cache = CacheService(client, settings)

_db_initialized = False


# Default exclude sets per model. Used when a tool is called without an explicit
# `exclude_fields` argument. See FIELDS.md for the full list per model.
DEFAULT_EXCLUDES: dict[type[YNABBaseModel], set[str]] = {
    Account: ACCOUNT_DEFAULT_EXCLUDE,
    Category: CATEGORY_DEFAULT_EXCLUDE,
    CategoryGroup: CATEGORY_GROUP_DEFAULT_EXCLUDE,
    HybridTransaction: TRANSACTION_DEFAULT_EXCLUDE,
    MoneyMovement: MONEY_MOVEMENT_DEFAULT_EXCLUDE,
    MoneyMovementGroup: MONEY_MOVEMENT_GROUP_DEFAULT_EXCLUDE,
    MonthDetail: MONTH_DEFAULT_EXCLUDE,
    MonthSummary: MONTH_DEFAULT_EXCLUDE,
    Payee: PAYEE_DEFAULT_EXCLUDE,
    PayeeLocation: PAYEE_LOCATION_DEFAULT_EXCLUDE,
    PlanDetail: PLAN_DEFAULT_EXCLUDE,
    PlanSettings: set(),
    PlanSummary: PLAN_DEFAULT_EXCLUDE,
    ScheduledSubtransaction: SCHEDULED_SUBTRANSACTION_DEFAULT_EXCLUDE,
    ScheduledTransaction: SCHEDULED_TRANSACTION_DEFAULT_EXCLUDE,
    ServerInfo: SERVER_INFO_DEFAULT_EXCLUDE,
    Subtransaction: SUBTRANSACTION_DEFAULT_EXCLUDE,
    Transaction: TRANSACTION_DEFAULT_EXCLUDE,
    User: set(),
}


def dollars_to_milliunits(amount: float) -> int:
    """Convert a dollar amount to YNAB milliunits (1000 = $1.00)."""
    return round(amount * 1000)


def resolve_month(month: str) -> str:
    """Turn 'current' into the local first-of-month date; pass anything else through.

    YNAB resolves 'current' in UTC, so we never send it.
    """
    if month == "current":
        return date.today().replace(day=1).isoformat()
    return month


# Lists of nested models that exclude_fields reaches. Pydantic's
# model_dump(exclude=set) only handles top-level fields, so names belonging to
# a nested model are routed to it explicitly. Nesting can go deeper: the plan
# export holds months, which hold categories.
NESTED_MODELS: dict[type[YNABBaseModel], dict[str, type[YNABBaseModel]]] = {
    CategoryGroup: {"categories": Category},
    MonthDetail: {"categories": Category},
    PlanDetail: {
        "accounts": Account,
        "payees": Payee,
        "payee_locations": PayeeLocation,
        "category_groups": CategoryGroup,
        "categories": Category,
        "months": MonthDetail,
        "transactions": Transaction,
        "subtransactions": Subtransaction,
        "scheduled_transactions": ScheduledTransaction,
        "scheduled_subtransactions": ScheduledSubtransaction,
    },
    PlanSummary: {"accounts": Account},
    ScheduledTransaction: {"subtransactions": ScheduledSubtransaction},
    Transaction: {"subtransactions": Subtransaction},
}


def _field_names(model_class: type[YNABBaseModel]) -> set[str]:
    """Every field name in a model_class reply, at every nesting level."""
    names = set(model_class.model_fields)
    for nested_class in NESTED_MODELS.get(model_class, {}).values():
        names |= _field_names(nested_class)
    return names


class UnknownFieldsError(ValueError):
    """exclude_fields named a field the reply doesn't have."""

    def __init__(self, unknown: list[str], valid: list[str]):
        self.unknown = unknown
        self.valid = valid
        super().__init__(
            f"Unknown field name(s) in exclude_fields: {', '.join(unknown)}. "
            f"Valid names: {', '.join(valid)}"
        )


def check_exclude_fields(
    model_class: type[YNABBaseModel], exclude_fields: list[str] | None
) -> None:
    """Raise UnknownFieldsError if exclude_fields names a field model_class's reply lacks.

    Write tools call this before writing: the reply is built after YNAB has
    saved the change, too late to refuse it.
    """
    if not exclude_fields:
        return
    valid = _field_names(model_class)
    unknown = sorted(set(exclude_fields) - valid)
    if unknown:
        raise UnknownFieldsError(unknown, sorted(valid))


def _resolve_exclude(
    model_class: type[YNABBaseModel], exclude_fields: list[str] | None
) -> set[str] | dict[str, object]:
    """Pick the exclude for a model.

    None: the model's default, and each nested model's own default, at every
    level (FIELDS.md). A list (empty included) replaces every default. Each name
    applies to every level that has it.
    """
    if exclude_fields is not None:
        check_exclude_fields(model_class, exclude_fields)
    return _exclude_for(model_class, exclude_fields)


def _exclude_for(
    model_class: type[YNABBaseModel], exclude_fields: list[str] | None
) -> set[str] | dict[str, object]:
    if exclude_fields is None:
        top_level: set[str] = DEFAULT_EXCLUDES.get(model_class, set())
    else:
        top_level = set(exclude_fields) & set(model_class.model_fields)

    nested = NESTED_MODELS.get(model_class, {})
    if not nested:
        return top_level

    exclude: dict[str, object] = {f: True for f in top_level}
    for field_name, nested_class in nested.items():
        # A nested list excluded whole needs no per-item exclude.
        if field_name in exclude:
            continue
        item_exclude = _exclude_for(nested_class, exclude_fields)
        if item_exclude:
            exclude[field_name] = {"__all__": item_exclude}
    return exclude


def serialize(model, *, exclude_fields: list[str] | None = None) -> str:
    """Serialize a Pydantic model to a JSON string.

    By default, excludes the model's standard noisy/rarely-used fields. Pass
    `exclude_fields=[]` to return all fields, or a custom list to override.
    """
    exclude = _resolve_exclude(type(model), exclude_fields)
    return json.dumps(
        model.model_dump(by_alias=True, mode="json", exclude=exclude), indent=2
    )


def serialize_list(
    models, model_class: type[YNABBaseModel], *, exclude_fields: list[str] | None = None
) -> str:
    """Serialize a list of model_class models to a JSON string.

    By default, excludes the model's standard noisy/rarely-used fields. Pass
    `exclude_fields=[]` to return all fields, or a custom list to override.
    model_class is given, not read off the first item, so exclude_fields is
    checked even when the list is empty.
    """
    exclude = _resolve_exclude(model_class, exclude_fields)
    return json.dumps(
        [m.model_dump(by_alias=True, mode="json", exclude=exclude) for m in models],
        indent=2,
    )


async def _ensure_db():
    global _db_initialized
    if not _db_initialized:
        await init_db(settings.cache_db_path)
        _db_initialized = True


CACHE_DB_ERROR = "Local cache error: could not read or write the cache database"


class UnknownCategoryError(ValueError):
    """A write named a category_id that is not a live category in the plan."""

    def __init__(self, unknown: list[dict[str, str]]):
        self.unknown = unknown
        named = "; ".join(f"{u['category_id']} (used by {u['used_by']})" for u in unknown)
        super().__init__(
            f"Unknown category_id: {named}. No category with that id exists in this plan, "
            "or it was deleted. Nothing was sent to YNAB; use list_categories for valid ids."
        )


def category_uses(txn: dict, label: str) -> list[tuple[str | None, str]]:
    """Each category_id a transaction payload names, with where it is used."""
    uses = [(txn.get("category_id"), label)]
    for i, sub in enumerate(txn.get("subtransactions") or [], 1):
        uses.append((sub.get("category_id"), f"subtransaction {i} of {label}"))
    return uses


async def check_category_ids(plan_id: str, uses: list[tuple[str | None, str]]) -> None:
    """Raise UnknownCategoryError if any category_id in uses is not a live category.

    Call before a write: YNAB answers success to an unknown category_id, saving a
    new transaction as Uncategorized and leaving an updated one as it was.
    """
    unknown = await cache.find_unknown_category_ids(plan_id, {cid for cid, _ in uses if cid})
    if unknown:
        raise UnknownCategoryError(
            [{"category_id": cid, "used_by": where} for cid, where in uses if cid in unknown]
        )


def error_details(e: Exception) -> dict:
    """Describe an error as the dict tools return for it."""
    if isinstance(e, YNABError):
        return {"error": e.message, "error_id": e.error_id, "status_code": e.status_code}
    if isinstance(e, httpx.HTTPStatusError):
        return {"error": f"HTTP {e.response.status_code}: {e.response.text}"}
    if isinstance(e, httpx.RequestError):
        return {"error": f"Request failed: {e}"}
    if isinstance(e, DBAPIError):
        # SQLAlchemy's text carries the SQL and driver detail; keep it out.
        return {"error": CACHE_DB_ERROR}
    if isinstance(e, UnknownFieldsError):
        return {"error": str(e), "unknown_fields": e.unknown, "valid_fields": e.valid}
    if isinstance(e, UnknownCategoryError):
        return {"error": str(e), "unknown_categories": e.unknown}
    if isinstance(e, InvalidIdError):
        return {"error": str(e)}
    return {"error": f"{type(e).__name__}: {e}"}


# Tool parameters that hold a YNAB id or month. Checked on every tool before it
# runs, so a bad one is refused before even a cache read asks YNAB for a list.
# import_id is not here: it is free text YNAB stores, never part of a URL.
ID_PARAMS = {
    "plan_id", "account_id", "category_id", "category_group_id", "payee_id",
    "payee_location_id", "scheduled_transaction_id", "transaction_id", "month",
}


def handle_errors(func):
    """Decorator that checks id arguments, then catches YNAB, HTTP, cache database, exclude_fields, unknown category and invalid id errors and returns friendly messages."""
    signature = inspect.signature(func)

    @wraps(func)
    async def wrapper(*args, **kwargs):
        try:
            for name, value in signature.bind_partial(*args, **kwargs).arguments.items():
                if name in ID_PARAMS and value is not None:
                    check_id(value, name)
            await _ensure_db()
            return await func(*args, **kwargs)
        except (
            YNABError, httpx.HTTPStatusError, httpx.RequestError, DBAPIError,
            UnknownFieldsError, UnknownCategoryError, InvalidIdError,
        ) as e:
            return json.dumps(error_details(e))

    return wrapper
