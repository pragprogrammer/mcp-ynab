from importlib.metadata import PackageNotFoundError, version

from src.models.server_info import CacheSettings, ServerInfo
from src.server import _shared
from src.server._shared import serialize

PACKAGE_NAME = "mcp-ynab"


def server_version() -> str:
    """The installed package's version."""
    try:
        return version(PACKAGE_NAME)
    except PackageNotFoundError:
        return "unknown (not installed as a package)"


@_shared.mcp.tool()
@_shared.handle_errors
async def get_server_info(exclude_fields: list[str] | None = None) -> str:
    """Show which version of this YNAB MCP server is running, and its cache settings.

    Use it to check the installed version (for example in Claude Desktop, where the
    server runs out of sight), or to see how long cached data is served before
    YNAB is asked again. Times are in seconds. The API key is never included.

    Args:
        exclude_fields: Optional list of field names to exclude from the response.
            If omitted, the model's default exclude list is used (see FIELDS.md).
            Pass [] to return all fields. Pass a custom list to override the default.
    """
    # The settings the cache was built with: the ones in effect.
    s = _shared.cache.settings
    info = ServerInfo(
        name=PACKAGE_NAME,
        version=server_version(),
        cache=CacheSettings(
            cache_db_path=s.cache_db_path,
            ttl_budgets=s.ttl_budgets,
            ttl_month_detail=s.ttl_month_detail,
            ttl_single_entity=s.ttl_single_entity,
            delta_min_interval=s.delta_min_interval,
        ),
    )
    return serialize(info, exclude_fields=exclude_fields)
