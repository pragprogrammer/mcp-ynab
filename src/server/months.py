from src.models import MonthSummary
from src.server import _shared
from src.server._shared import resolve_month, serialize, serialize_list


@_shared.mcp.tool()
@_shared.handle_errors
async def list_months(
    plan_id: str, exclude_fields: list[str] | None = None
) -> str:
    """List all plan months.

    Args:
        plan_id: The plan ID (use list_plans to find available IDs)
        exclude_fields: Optional list of field names to exclude from each month.
            If omitted, the model's default exclude list is used (see FIELDS.md).
            Pass [] to return all fields. Pass a custom list to override the default.
    """
    months = await _shared.cache.get_months(plan_id)
    return serialize_list(months, MonthSummary, exclude_fields=exclude_fields)


@_shared.mcp.tool()
@_shared.handle_errors
async def get_month(
    month: str, plan_id: str, exclude_fields: list[str] | None = None
) -> str:
    """Get detailed plan month summary including all categories.

    Args:
        month: Month in YYYY-MM-DD format (first of month) or 'current' for the current
            month (local time)
        plan_id: The plan ID (use list_plans to find available IDs)
        exclude_fields: Optional list of field names to exclude from the response.
            If omitted, the model's default exclude list is used (see FIELDS.md).
            Pass [] to return all fields. Pass a custom list to override the default.
    """
    m = await _shared.cache.get_month(resolve_month(month), plan_id)
    return serialize(m, exclude_fields=exclude_fields)
