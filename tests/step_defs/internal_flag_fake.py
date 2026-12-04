"""Fake YNAB API for internal_categories_by_flag.feature, plus a restarted-server run.

Kept out of the step module because scenarios() needs a pytest config, so a
child process cannot import the step module.
"""

import asyncio
from pathlib import Path

import httpx

import src.db.engine as db_engine
from src.cache.service import CacheService
from src.config import Settings
from src.db.engine import init_db
from src.server import _shared
from src.server.categories import list_categories
from src.ynab_client import YNABClient

PLAN_ID = "plan-1"
REPO_ROOT = Path(__file__).resolve().parents[2]


class FakeYNAB:
    """YNAB's categories and month endpoints, answering like the real API.

    Full category reads (no last_knowledge_of_server) omit deleted records.
    Delta reads return only groups and categories changed since the given
    knowledge, deleted ones included with deleted=true.
    """

    def __init__(self) -> None:
        self.knowledge = 0
        self.groups: dict[str, dict] = {}
        self.categories: dict[str, dict] = {}
        self.changed_at: dict[str, int] = {}
        self.months: dict[str, dict] = {}
        # last_knowledge_of_server of every categories request; None is a full refresh.
        self.category_requests: list[int | None] = []

    def state(self) -> dict:
        """Everything YNAB holds, as JSON-ready data, without the request log."""
        return {k: v for k, v in vars(self).items() if k != "category_requests"}

    @classmethod
    def from_state(cls, state: dict) -> "FakeYNAB":
        fake = cls()
        vars(fake).update(state)
        return fake

    def touch(self, entity_id: str) -> None:
        """Record a change to an entity, so the next delta read returns it."""
        self.knowledge += 1
        self.changed_at[entity_id] = self.knowledge

    def add_group(self, group_id: str, name: str, *, internal: bool) -> None:
        self.groups[group_id] = {
            "id": group_id,
            "name": name,
            "hidden": False,
            "internal": internal,
            "deleted": False,
        }
        self.touch(group_id)

    def add_category(self, category_id: str, group_id: str, name: str, *, internal: bool) -> None:
        self.categories[category_id] = {
            "id": category_id,
            "category_group_id": group_id,
            "category_group_name": self.groups[group_id]["name"],
            "name": name,
            "hidden": False,
            "internal": internal,
            "budgeted": 0,
            "activity": 0,
            "balance": 0,
            "deleted": False,
        }
        self.touch(category_id)

    def delete_category(self, category_id: str) -> None:
        self.categories[category_id]["deleted"] = True
        self.touch(category_id)

    def set_month_activity(self, month: str, category_id: str, activity: int) -> None:
        """Record a category's activity (milliunits) in a month's detail."""
        category = dict(self.categories[category_id], activity=activity, balance=activity)
        self.months.setdefault(month, {
            "month": month,
            "note": None,
            "income": 0,
            "budgeted": 0,
            "activity": 0,
            "to_be_budgeted": 0,
            "age_of_money": None,
            "deleted": False,
            "categories": [],
        })
        self.months[month]["categories"].append(category)
        self.months[month]["activity"] += activity

    def _category_groups(self, since: int | None) -> list[dict]:
        def changed(entity_id: str) -> bool:
            return since is None or self.changed_at[entity_id] > since

        result = []
        for group_id, group in self.groups.items():
            cats = [
                c for c in self.categories.values()
                if c["category_group_id"] == group_id
                and changed(c["id"])
                and (since is not None or not c["deleted"])
            ]
            if since is None or changed(group_id) or cats:
                result.append(dict(group, categories=cats))
        return result

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == f"/v1/plans/{PLAN_ID}/categories":
            raw = request.url.params.get("last_knowledge_of_server")
            since = int(raw) if raw is not None else None
            self.category_requests.append(since)
            return httpx.Response(200, json={"data": {
                "category_groups": self._category_groups(since),
                "server_knowledge": self.knowledge,
            }})
        prefix = f"/v1/plans/{PLAN_ID}/months/"
        if path.startswith(prefix) and path[len(prefix):] in self.months:
            return httpx.Response(200, json={"data": {"month": self.months[path[len(prefix):]]}})
        return httpx.Response(404, json={"error": {
            "id": "404.2", "name": "resource_not_found", "detail": f"No fake for {path}",
        }})


def build_cache(fake: FakeYNAB, db_path: str) -> CacheService:
    """A real CacheService whose YNABClient talks to the fake over httpx."""
    settings = Settings(
        YNAB_API_KEY="dummy",
        cache_db_path=db_path,
        delta_min_interval=0,
        retry_max_attempts=1,
        retry_base_delay=0,
        retry_max_delay=0,
    )
    client = YNABClient("dummy")
    client._client = httpx.AsyncClient(
        base_url=YNABClient.BASE_URL, transport=httpx.MockTransport(fake.handler)
    )
    return CacheService(client, settings)


def restarted_server_list_categories(db_path: str, state: dict) -> list[int | None]:
    """Start a fresh server on an existing cache file, list categories once.

    Meant to run in its own Python process, so nothing the test process held
    in memory survives. Returns the categories requests made to YNAB.
    """
    fake = FakeYNAB.from_state(state)
    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(init_db(db_path))
        _shared.cache = build_cache(fake, db_path)
        _shared._db_initialized = True
        loop.run_until_complete(list_categories(plan_id=PLAN_ID))
        loop.run_until_complete(_shared.cache.client._client.aclose())
        loop.run_until_complete(db_engine._engine.dispose())
    finally:
        loop.close()
    return fake.category_requests

