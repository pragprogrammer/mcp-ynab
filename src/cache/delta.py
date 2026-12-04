import logging
from collections.abc import Sequence
from datetime import datetime, timezone
from typing import TypeVar

from sqlalchemy import delete, select, update

from src.db.engine import get_session
from src.db.tables import CachedEntity, ServerKnowledge, entity_key
from src.models.common import YNABBaseModel

T = TypeVar("T", bound=YNABBaseModel)

logger = logging.getLogger(__name__)


def _with_payee_name(data: dict, payee_id: str, name: str) -> dict:
    renamed = dict(data)
    if renamed.get("payee_id") == payee_id:
        renamed["payee_name"] = name
    if "subtransactions" in renamed:
        renamed["subtransactions"] = [
            _with_payee_name(sub, payee_id, name) for sub in renamed["subtransactions"]
        ]
    return renamed


class DeltaSyncManager:
    def __init__(self, min_interval: int = 30):
        self.min_interval = min_interval

    async def should_sync(self, plan_id: str, endpoint: str) -> bool:
        async with get_session() as session:
            stmt = select(ServerKnowledge).where(
                ServerKnowledge.plan_id == plan_id,
                ServerKnowledge.endpoint == endpoint,
            )
            result = await session.execute(stmt)
            row = result.scalar_one_or_none()
            if row is None:
                return True
            elapsed = (datetime.now(timezone.utc) - row.last_synced_at.replace(tzinfo=timezone.utc)).total_seconds()
            return elapsed >= self.min_interval

    async def get_knowledge(self, plan_id: str, endpoint: str) -> int | None:
        async with get_session() as session:
            stmt = select(ServerKnowledge).where(
                ServerKnowledge.plan_id == plan_id,
                ServerKnowledge.endpoint == endpoint,
            )
            result = await session.execute(stmt)
            row = result.scalar_one_or_none()
            return row.knowledge if row else None

    async def update_knowledge(self, plan_id: str, endpoint: str, knowledge: int) -> None:
        async with get_session() as session:
            stmt = select(ServerKnowledge).where(
                ServerKnowledge.plan_id == plan_id,
                ServerKnowledge.endpoint == endpoint,
            )
            result = await session.execute(stmt)
            row = result.scalar_one_or_none()
            now = datetime.now(timezone.utc)
            if row:
                row.knowledge = knowledge
                row.last_synced_at = now
            else:
                session.add(ServerKnowledge(
                    plan_id=plan_id,
                    endpoint=endpoint,
                    knowledge=knowledge,
                    last_synced_at=now,
                ))
            await session.commit()

    async def upsert_entities(
        self,
        plan_id: str,
        entity_type: str,
        entities: Sequence[YNABBaseModel],
    ) -> None:
        if not entities:
            return
        async with get_session() as session:
            for entity in entities:
                entity_data = entity.model_dump()
                entity_id = entity_key(entity_data)

                stmt = select(CachedEntity).where(
                    CachedEntity.plan_id == plan_id,
                    CachedEntity.entity_type == entity_type,
                    CachedEntity.entity_id == entity_id,
                )
                result = await session.execute(stmt)
                row = result.scalar_one_or_none()

                if row:
                    row.update_from_model(entity)
                else:
                    session.add(CachedEntity.from_model(plan_id, entity_type, entity))
            await session.commit()

    async def replace_entities(
        self,
        plan_id: str,
        entities_by_type: dict[str, Sequence[YNABBaseModel]],
    ) -> None:
        """Make the cached rows of each entity type exactly match a full sync.

        A full response omits deleted records, so any row it leaves out is
        stale. One transaction, so a failure keeps the previous rows.
        """
        async with get_session() as session:
            for entity_type, entities in entities_by_type.items():
                await session.execute(delete(CachedEntity).where(
                    CachedEntity.plan_id == plan_id,
                    CachedEntity.entity_type == entity_type,
                ))
                session.add_all(
                    CachedEntity.from_model(plan_id, entity_type, e) for e in entities
                )
            await session.commit()

    async def get_cached_entities(
        self,
        plan_id: str,
        entity_type: str,
        model_class: type[T],
    ) -> list[T]:
        async with get_session() as session:
            stmt = select(CachedEntity).where(
                CachedEntity.plan_id == plan_id,
                CachedEntity.entity_type == entity_type,
                CachedEntity.is_deleted == False,  # noqa: E712
            )
            result = await session.execute(stmt)
            rows = result.scalars().all()
            return [row.to_model(model_class) for row in rows]

    async def has_cached_data(self, plan_id: str, endpoint: str) -> bool:
        knowledge = await self.get_knowledge(plan_id, endpoint)
        return knowledge is not None

    async def invalidate_knowledge(self, plan_id: str, endpoint: str) -> None:
        async with get_session() as session:
            stmt = select(ServerKnowledge).where(
                ServerKnowledge.plan_id == plan_id,
                ServerKnowledge.endpoint == endpoint,
            )
            result = await session.execute(stmt)
            row = result.scalar_one_or_none()
            if row:
                await session.delete(row)
                await session.commit()

    async def expire(self, plan_id: str, *endpoints: str) -> None:
        # Keeps knowledge, so the next read is a cheap delta request, not a full fetch.
        async with get_session() as session:
            stmt = (
                update(ServerKnowledge)
                .where(
                    ServerKnowledge.plan_id == plan_id,
                    ServerKnowledge.endpoint.in_(endpoints),
                )
                .values(last_synced_at=datetime(1970, 1, 1, tzinfo=timezone.utc))
            )
            await session.execute(stmt)
            await session.commit()

    async def rename_payee(
        self, plan_id: str, entity_types: Sequence[str], payee_id: str, name: str
    ) -> None:
        # YNAB's delta never re-sends an entity whose only change is its payee's name.
        async with get_session() as session:
            stmt = select(CachedEntity).where(
                CachedEntity.plan_id == plan_id,
                CachedEntity.entity_type.in_(entity_types),
            )
            result = await session.execute(stmt)
            for row in result.scalars():
                renamed = _with_payee_name(row.data, payee_id, name)
                if renamed != row.data:
                    row.data = renamed
            await session.commit()
