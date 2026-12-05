from pydantic import Field

from src.models.common import YNABBaseModel

SERVER_INFO_DEFAULT_EXCLUDE: set[str] = set()


class CacheSettings(YNABBaseModel):
    """The cache settings in effect. Names match the settings (and env vars) that set them."""

    cache_db_path: str = Field()
    ttl_budgets: int = Field(
        description="Seconds the user, plan list, plan settings, plan export and payee locations are served from cache"
    )
    ttl_month_detail: int = Field(
        description="Seconds a month's detail and a category's figures for a month are served from cache"
    )
    ttl_single_entity: int = Field(
        description="Seconds a single record, and transactions by category, month or payee, are served from cache"
    )
    delta_min_interval: int = Field(
        description="Least seconds between two checks with YNAB for changes to delta-synced data"
    )


class ServerInfo(YNABBaseModel):
    """What this MCP server is and how it caches. Not a YNAB API object."""

    name: str = Field()
    version: str = Field()
    cache: CacheSettings = Field()
