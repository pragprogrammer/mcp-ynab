import json

from src.models.category import Category, CategoryGroup
from src.models.common import milliunits_to_dollars
from src.server import _shared
from src.server._shared import (
    check_exclude_fields,
    dollars_to_milliunits,
    error_details,
    resolve_month,
    serialize,
    serialize_list,
)

_FIELDS_DOC = (
    "Optional list of field names to exclude from the response. "
    "If omitted, the model's default exclude list is used (see FIELDS.md). "
    "Pass [] to return all fields. Pass a custom list to override the default."
)


@_shared.mcp.tool()
@_shared.handle_errors
async def list_categories(
    plan_id: str, exclude_fields: list[str] | None = None
) -> str:
    """List all categories grouped by category group.

    Args:
        plan_id: The plan ID (use list_plans to find available IDs)
        exclude_fields: Optional list of field names to exclude from each category group.
            If omitted, the model's default exclude list is used (see FIELDS.md).
            Pass [] to return all fields. Pass a custom list to override the default.
    """
    groups = await _shared.cache.get_categories(plan_id)
    return serialize_list(groups, CategoryGroup, exclude_fields=exclude_fields)


@_shared.mcp.tool()
@_shared.handle_errors
async def get_category(
    category_id: str, plan_id: str, exclude_fields: list[str] | None = None
) -> str:
    """Get a single category. Amounts are specific to the current plan month (UTC).

    For the local current month use get_category_for_month with month='current'.

    Args:
        category_id: The category ID
        plan_id: The plan ID (use list_plans to find available IDs)
        exclude_fields: Optional list of field names to exclude from the response.
            If omitted, the model's default exclude list is used (see FIELDS.md).
            Pass [] to return all fields. Pass a custom list to override the default.
    """
    cat = await _shared.cache.get_category(category_id, plan_id)
    return serialize(cat, exclude_fields=exclude_fields)


@_shared.mcp.tool()
@_shared.handle_errors
async def create_category(
    plan_id: str,
    category_group_id: str,
    name: str,
    note: str | None = None,
    goal_target: float | None = None,
    goal_target_date: str | None = None,
    exclude_fields: list[str] | None = None,
) -> str:
    """Create a new category in a category group.

    Args:
        plan_id: The plan ID (use list_plans to find available IDs)
        category_group_id: The category group ID to create the category in
        name: The name of the new category
        note: Optional note for the category
        goal_target: Optional goal target amount in dollars. If specified and no goal exists, a monthly 'Needed for Spending' goal will be created.
        goal_target_date: Optional goal target date in ISO format (e.g. '2026-12-01')
        exclude_fields: Optional list of field names to exclude from the response.
            If omitted, the model's default exclude list is used (see FIELDS.md).
            Pass [] to return all fields. Pass a custom list to override the default.
    """
    check_exclude_fields(Category, exclude_fields)
    category: dict = {
        "category_group_id": category_group_id,
        "name": name,
    }
    if note is not None:
        category["note"] = note
    if goal_target is not None:
        category["goal_target"] = dollars_to_milliunits(goal_target)
    if goal_target_date is not None:
        category["goal_target_date"] = goal_target_date

    cat = await _shared.cache.create_category(category, plan_id)
    return serialize(cat, exclude_fields=exclude_fields)


@_shared.mcp.tool()
@_shared.handle_errors
async def update_category(
    plan_id: str,
    category_id: str,
    name: str | None = None,
    note: str | None = None,
    category_group_id: str | None = None,
    goal_target: float | None = None,
    goal_target_date: str | None = None,
    exclude_fields: list[str] | None = None,
) -> str:
    """Update a category. Only provide the fields you want to change.

    Args:
        plan_id: The plan ID (use list_plans to find available IDs)
        category_id: The category ID to update
        name: New name for the category
        note: New note for the category
        category_group_id: Move category to a different category group
        goal_target: Goal target amount in dollars. If specified and no goal exists, a monthly 'Needed for Spending' goal will be created.
        goal_target_date: Goal target date in ISO format (e.g. '2026-12-01')
        exclude_fields: Optional list of field names to exclude from the response.
            If omitted, the model's default exclude list is used (see FIELDS.md).
            Pass [] to return all fields. Pass a custom list to override the default.
    """
    check_exclude_fields(Category, exclude_fields)
    category: dict = {}
    if name is not None:
        category["name"] = name
    if note is not None:
        category["note"] = note
    if category_group_id is not None:
        category["category_group_id"] = category_group_id
    if goal_target is not None:
        category["goal_target"] = dollars_to_milliunits(goal_target)
    if goal_target_date is not None:
        category["goal_target_date"] = goal_target_date

    cat = await _shared.cache.update_category(category_id, category, plan_id)
    return serialize(cat, exclude_fields=exclude_fields)


@_shared.mcp.tool()
@_shared.handle_errors
async def create_category_group(
    plan_id: str,
    name: str,
    exclude_fields: list[str] | None = None,
) -> str:
    """Create a new category group.

    Args:
        plan_id: The plan ID (use list_plans to find available IDs)
        name: The name of the category group (max 50 characters)
        exclude_fields: Optional list of field names to exclude from the response.
            If omitted, the model's default exclude list is used (see FIELDS.md).
            Pass [] to return all fields. Pass a custom list to override the default.
    """
    check_exclude_fields(CategoryGroup, exclude_fields)
    group = await _shared.cache.create_category_group({"name": name}, plan_id)
    return serialize(group, exclude_fields=exclude_fields)


@_shared.mcp.tool()
@_shared.handle_errors
async def update_category_group(
    plan_id: str,
    category_group_id: str,
    name: str,
    exclude_fields: list[str] | None = None,
) -> str:
    """Update a category group.

    Args:
        plan_id: The plan ID (use list_plans to find available IDs)
        category_group_id: The category group ID to update
        name: New name for the category group (max 50 characters)
        exclude_fields: Optional list of field names to exclude from the response.
            If omitted, the model's default exclude list is used (see FIELDS.md).
            Pass [] to return all fields. Pass a custom list to override the default.
    """
    check_exclude_fields(CategoryGroup, exclude_fields)
    group = await _shared.cache.update_category_group(
        category_group_id, {"name": name}, plan_id
    )
    return serialize(group, exclude_fields=exclude_fields)


@_shared.mcp.tool()
@_shared.handle_errors
async def get_category_for_month(
    category_id: str,
    month: str,
    plan_id: str,
    exclude_fields: list[str] | None = None,
) -> str:
    """Get category details for a specific month.

    Args:
        category_id: The category ID
        month: Month in YYYY-MM-DD format (use first of month, e.g. '2026-03-01') or
            'current' for the current month (local time)
        plan_id: The plan ID (use list_plans to find available IDs)
        exclude_fields: Optional list of field names to exclude from the response.
            If omitted, the model's default exclude list is used (see FIELDS.md).
            Pass [] to return all fields. Pass a custom list to override the default.
    """
    cat = await _shared.cache.get_category_for_month(resolve_month(month), category_id, plan_id)
    return serialize(cat, exclude_fields=exclude_fields)


@_shared.mcp.tool()
@_shared.handle_errors
async def update_category_for_month(
    category_id: str,
    month: str,
    budgeted: float,
    plan_id: str,
    exclude_fields: list[str] | None = None,
) -> str:
    """Update the budgeted amount for a category in a specific month.

    Args:
        category_id: The category ID
        month: Month in YYYY-MM-DD format (use first of month, e.g. '2026-03-01') or
            'current' for the current month (local time)
        budgeted: Budgeted amount in dollars (e.g. 500.00)
        plan_id: The plan ID (use list_plans to find available IDs)
        exclude_fields: Optional list of field names to exclude from the response.
            If omitted, the model's default exclude list is used (see FIELDS.md).
            Pass [] to return all fields. Pass a custom list to override the default.
    """
    check_exclude_fields(Category, exclude_fields)
    cat = await _shared.cache.update_category_for_month(
        resolve_month(month), category_id, dollars_to_milliunits(budgeted), plan_id
    )
    return serialize(cat, exclude_fields=exclude_fields)


def _is_underfunded(cat: Category, hidden_group_ids: set[str]) -> bool:
    """True when YNAB's Auto-Assign > Underfunded would fund this category."""
    return (
        not cat.hidden
        and not cat.deleted
        and cat.category_group_id not in hidden_group_ids
        and not cat.internal
        and cat.goal_snoozed_at is None
        and cat.goal_under_funded is not None
        and cat.goal_under_funded > 0
    )


def _planned_assignment(cat: Category) -> dict:
    return {
        "category_id": cat.id,
        "name": cat.name,
        "group": cat.category_group_name,
        "budgeted": milliunits_to_dollars(cat.budgeted),
        "to_add": milliunits_to_dollars(cat.goal_under_funded),
        "new_budgeted": milliunits_to_dollars(cat.budgeted + cat.goal_under_funded),
    }


@_shared.mcp.tool()
@_shared.handle_errors
async def auto_assign_monthly_targets(
    plan_id: str, month: str = "current", dry_run: bool = True
) -> str:
    """Fund every underfunded target for a month, like YNAB's Auto-Assign > Underfunded button.

    Adds each category's Underfunded amount (goal_under_funded) to what is already
    assigned. Never lowers an assigned amount. Skips hidden, deleted and internal
    categories, categories in hidden groups, snoozed targets, and categories
    already at or above their target.
    Credit card payment categories are funded like any other. Overspent categories
    (negative Available) are not covered, same as YNAB's button.

    For a future month, YNAB's API can report a smaller Underfunded amount than the
    app shows for 'Needed for Spending' targets, so the preview may differ from
    what the app's button would assign. Tell the user when the month is in the future.

    Always call with dry_run=True first and show the user the preview: each
    category, the amount to add, the totals, and Ready to Assign before and after
    (which goes negative if the targets need more than is available). Only call
    again with dry_run=False after the user confirms, passing the `month` from the
    preview result (e.g. '2026-03-01'), not 'current', so the preview and the
    write cannot land in different months.

    With dry_run=False, categories are updated one at a time, with no retries,
    stopping at the first error. Show the user all of `assigned`, `failed` and
    `not_attempted`. A failed category may still have been updated if the error
    was a timeout; check it with get_category_for_month before retrying.
    The live result's ready_to_assign_after is an estimate (Ready to Assign before
    minus what was assigned), not a fresh read; use get_month for the exact figure.

    Args:
        plan_id: The plan ID (use list_plans to find available IDs)
        month: Month in YYYY-MM-DD format (first of month, e.g. '2026-03-01') or
            'current' for the current month (local time)
        dry_run: True (default) returns the plan and changes nothing. False assigns the money.
    """
    # Every write below uses the month this read returns.
    month_detail = await _shared.cache.get_month(resolve_month(month), plan_id, fresh=True)
    # Month detail has no group flags; a visible category can sit in a hidden group.
    groups = await _shared.cache.get_categories(plan_id)
    hidden_group_ids = {g.id for g in groups if g.hidden or g.deleted}
    to_fund = [
        cat for cat in month_detail.categories if _is_underfunded(cat, hidden_group_ids)
    ]
    ready_before_mu = month_detail.to_be_budgeted

    if dry_run:
        total_to_add_mu = sum(cat.goal_under_funded for cat in to_fund)
        result = {
            "month": month_detail.month,
            "dry_run": True,
            "categories": [_planned_assignment(cat) for cat in to_fund],
            "total_to_add": milliunits_to_dollars(total_to_add_mu),
            "ready_to_assign_before": milliunits_to_dollars(ready_before_mu),
            "ready_to_assign_after": milliunits_to_dollars(ready_before_mu - total_to_add_mu),
        }
        return json.dumps(result, indent=2)

    assigned = []
    failed = []
    not_attempted = []
    assigned_mu = 0
    for i, cat in enumerate(to_fund):
        try:
            updated = await _shared.cache.update_category_for_month(
                month_detail.month, cat.id, cat.budgeted + cat.goal_under_funded, plan_id
            )
        except Exception as e:
            # Catch everything: the writes before this one happened and must still be reported.
            failed.append({**_planned_assignment(cat), **error_details(e)})
            not_attempted = [_planned_assignment(c) for c in to_fund[i + 1:]]
            break
        assigned_mu += updated.budgeted - cat.budgeted
        assigned.append({
            "category_id": cat.id,
            "name": cat.name,
            "group": cat.category_group_name,
            "budgeted_before": milliunits_to_dollars(cat.budgeted),
            "budgeted_after": milliunits_to_dollars(updated.budgeted),
        })

    result = {
        "month": month_detail.month,
        "dry_run": False,
        "assigned": assigned,
        "failed": failed,
        "not_attempted": not_attempted,
        "total_assigned": milliunits_to_dollars(assigned_mu),
        "ready_to_assign_before": milliunits_to_dollars(ready_before_mu),
        "ready_to_assign_after": milliunits_to_dollars(ready_before_mu - assigned_mu),
    }
    return json.dumps(result, indent=2)
