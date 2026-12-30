import logging
import math
from typing import Any, Optional
import uuid

from qdrant_client import AsyncQdrantClient, models

from app.config.settings import Settings, settings as global_settings
from app.schemas.knowledge import KnowledgeQdrantPayload

logger = logging.getLogger(__name__)


class KnowledgeRepositoryError(Exception):
    """Base exception for Qdrant knowledge repository operations."""
    pass


class KnowledgeRepositoryDimensionMismatchError(KnowledgeRepositoryError):
    """Raised when existing collection vector dimension or distance metric does not match configured embedding."""
    pass


def get_qdrant_client(
    settings: Optional[Settings] = None,
    location: Optional[str] = None,
) -> AsyncQdrantClient:
    """
    Factory for instantiating an AsyncQdrantClient.
    Supports in-memory location (e.g. location=":memory:") for hermetic tests.
    """
    if location is not None:
        return AsyncQdrantClient(location=location)

    active_settings = settings or global_settings
    return AsyncQdrantClient(
        host=active_settings.qdrant_host,
        port=active_settings.qdrant_port,
        api_key=active_settings.qdrant_api_key,
        timeout=active_settings.qdrant_timeout_seconds,
        check_compatibility=False,
    )


def _extract_vector_params(info: Any) -> tuple[Optional[int], Optional[models.Distance]]:
    vectors_config = info.config.params.vectors
    existing_size: Optional[int] = None
    existing_distance: Optional[models.Distance] = None
    if hasattr(vectors_config, "size"):
        existing_size = int(vectors_config.size)
        existing_distance = getattr(vectors_config, "distance", None)
    elif isinstance(vectors_config, dict) and "size" in vectors_config:
        existing_size = int(vectors_config["size"])
        existing_distance = vectors_config.get("distance")
    return existing_size, existing_distance


def _normalize_distance(distance: str | models.Distance) -> models.Distance:
    if isinstance(distance, models.Distance):
        return distance
    normalized = str(distance).strip().upper()
    if not hasattr(models.Distance, normalized):
        raise ValueError(f"Unsupported Qdrant distance metric: {distance!r}")
    return getattr(models.Distance, normalized)


def _serialize_payload(payload: KnowledgeQdrantPayload | dict[str, Any]) -> dict[str, Any]:
    if isinstance(payload, KnowledgeQdrantPayload):
        return payload.model_dump(mode="json")
    if hasattr(payload, "model_dump"):
        return payload.model_dump(mode="json")
    return dict(payload)


class KnowledgeRepository:
    """
    Data access layer for managing persistent AI knowledge points and vector representations in Qdrant.
    Encapsulates collection lifecycle, alias-based blue-green operations, required payload indexing,
    bounded scanning/verification, and deterministic upsert/retrieval primitives.
    """

    # Only create payload indexes for fields with known filtering/authorization/retrieval requirements
    REQUIRED_PAYLOAD_INDEXES: list[tuple[str, models.PayloadSchemaType]] = [
        ("merchant_id", models.PayloadSchemaType.KEYWORD),
        ("access_scope", models.PayloadSchemaType.KEYWORD),
        ("knowledge_type", models.PayloadSchemaType.KEYWORD),
        ("entity_id", models.PayloadSchemaType.KEYWORD),
        ("is_current", models.PayloadSchemaType.BOOL),
    ]

    def __init__(
        self,
        client: AsyncQdrantClient,
        collection_name: Optional[str] = None,
        settings: Optional[Settings] = None,
    ):
        self.client = client
        active_settings = settings or global_settings
        self.collection_name = collection_name or active_settings.qdrant_collection_name

    async def _ensure_payload_indexes(self, collection_name: str) -> None:
        for field_name, schema_type in self.REQUIRED_PAYLOAD_INDEXES:
            try:
                await self.client.create_payload_index(
                    collection_name=collection_name,
                    field_name=field_name,
                    field_schema=schema_type,
                )
            except Exception as exc:
                logger.debug("Payload index for '%s' on '%s' returned: %s", field_name, collection_name, exc)

    async def get_alias_target(self, alias_name: Optional[str] = None) -> Optional[str]:
        """Return target physical collection name if alias_name is registered as a Qdrant alias."""
        target_alias = alias_name or self.collection_name
        aliases_resp = await self.client.get_aliases()
        for desc in getattr(aliases_resp, "aliases", []) or []:
            if desc.alias_name == target_alias:
                return desc.collection_name
        return None

    async def is_physical_collection(self, collection_name: Optional[str] = None) -> bool:
        """Return True when collection_name exists directly as a physical collection (not an alias)."""
        target = collection_name or self.collection_name
        if not await self.client.collection_exists(target):
            return False
        return (await self.get_alias_target(target)) is None

    async def get_collection_spec(
        self, collection_name: Optional[str] = None
    ) -> Optional[tuple[int, str]]:
        """Return (vector_size, distance_name) for an existing collection or alias, else None."""
        target = collection_name or self.collection_name
        if not await self.client.collection_exists(target):
            return None
        info = await self.client.get_collection(target)
        size, distance = _extract_vector_params(info)
        if size is None or distance is None:
            return None
        dist_str = distance.value if hasattr(distance, "value") else str(distance)
        return size, dist_str

    async def ensure_physical_collection(
        self,
        collection_name: str,
        *,
        vector_size: int,
        distance: str | models.Distance = "Cosine",
    ) -> None:
        """Idempotently ensure a physical Qdrant collection exists with matching dimension & metric."""
        dist_enum = _normalize_distance(distance)
        exists = await self.client.collection_exists(collection_name)

        if exists:
            info = await self.client.get_collection(collection_name)
            existing_size, existing_distance = _extract_vector_params(info)

            if existing_size is not None and existing_size != vector_size:
                raise KnowledgeRepositoryDimensionMismatchError(
                    f"Collection '{collection_name}' has vector dimension {existing_size}, "
                    f"but configured dimension is {vector_size}. "
                    "Model or dimension changes require explicit collection recreation/re-indexing."
                )
            if existing_distance is not None and existing_distance != dist_enum:
                raise KnowledgeRepositoryDimensionMismatchError(
                    f"Collection '{collection_name}' has distance metric {existing_distance}, "
                    f"but configured metric is {dist_enum}."
                )
        else:
            await self.client.create_collection(
                collection_name=collection_name,
                vectors_config=models.VectorParams(size=vector_size, distance=dist_enum),
            )
            logger.info("Created Qdrant collection '%s' with dimension %d.", collection_name, vector_size)

        await self._ensure_payload_indexes(collection_name)

    async def ensure_collection(self, vector_size: int, distance: str = "Cosine") -> None:
        """Idempotently ensure the configured collection (or alias) exists with compatible schema."""
        await self.ensure_physical_collection(
            self.collection_name,
            vector_size=vector_size,
            distance=distance,
        )

    async def ensure_aliased_collection(
        self,
        *,
        vector_size: int,
        distance: str = "Cosine",
        initial_physical_name: Optional[str] = None,
    ) -> str:
        """Create a versioned physical collection + alias on fresh instances, or validate existing."""
        if await self.client.collection_exists(self.collection_name):
            await self.ensure_collection(vector_size=vector_size, distance=distance)
            alias_target = await self.get_alias_target(self.collection_name)
            return alias_target or self.collection_name

        physical_name = initial_physical_name or f"{self.collection_name}__v1"
        await self.ensure_physical_collection(
            physical_name,
            vector_size=vector_size,
            distance=distance,
        )
        await self.set_collection_alias(target_collection=physical_name, alias_name=self.collection_name)
        return physical_name

    async def set_collection_alias(
        self,
        *,
        target_collection: str,
        alias_name: Optional[str] = None,
    ) -> None:
        """Atomically assign or reassign an alias to target_collection."""
        target_alias = alias_name or self.collection_name
        existing_target = await self.get_alias_target(target_alias)
        if existing_target == target_collection:
            return
        if existing_target is None and await self.client.collection_exists(target_alias):
            raise KnowledgeRepositoryError(
                f"Cannot bind alias '{target_alias}' because physical collection '{target_alias}' already exists."
            )

        ops: list[Any] = []
        if existing_target is not None:
            ops.append(
                models.DeleteAliasOperation(
                    delete_alias=models.DeleteAlias(alias_name=target_alias)
                )
            )
        ops.append(
            models.CreateAliasOperation(
                create_alias=models.CreateAlias(
                    collection_name=target_collection,
                    alias_name=target_alias,
                )
            )
        )
        await self.client.update_collection_aliases(change_aliases_operations=ops)

    async def count_knowledge_points(
        self, collection_name: Optional[str] = None
    ) -> int:
        target = collection_name or self.collection_name
        if not await self.client.collection_exists(target):
            return 0
        resp = await self.client.count(collection_name=target, exact=True)
        return int(resp.count)

    async def scroll_knowledge_points(
        self,
        *,
        collection_name: Optional[str] = None,
        limit: int = 100,
        offset: Optional[Any] = None,
        with_payload: bool = True,
        with_vectors: bool = False,
    ) -> tuple[list[dict[str, Any]], Optional[Any]]:
        target = collection_name or self.collection_name
        if not await self.client.collection_exists(target):
            return [], None
        records, next_offset = await self.client.scroll(
            collection_name=target,
            limit=limit,
            offset=offset,
            with_payload=with_payload,
            with_vectors=with_vectors,
        )
        items = [
            {
                "point_id": str(rec.id),
                "payload": rec.payload,
                "vector": rec.vector,
            }
            for rec in records
        ]
        return items, next_offset

    async def retrieve_knowledge_points_batch(
        self,
        point_ids: list[uuid.UUID | str],
        *,
        collection_name: Optional[str] = None,
        with_payload: bool = True,
        with_vectors: bool = False,
    ) -> dict[str, dict[str, Any]]:
        if not point_ids:
            return {}
        target = collection_name or self.collection_name
        if not await self.client.collection_exists(target):
            return {}
        records = await self.client.retrieve(
            collection_name=target,
            ids=[str(pid) for pid in point_ids],
            with_payload=with_payload,
            with_vectors=with_vectors,
        )
        return {
            str(rec.id): {
                "point_id": str(rec.id),
                "payload": rec.payload,
                "vector": rec.vector,
            }
            for rec in records
        }

    async def upsert_knowledge_points_batch(
        self,
        points: list[tuple[uuid.UUID | str, list[float], KnowledgeQdrantPayload | dict[str, Any]]],
        *,
        collection_name: Optional[str] = None,
    ) -> None:
        if not points:
            return
        target = collection_name or self.collection_name
        structs = [
            models.PointStruct(
                id=str(pid),
                vector=vec,
                payload=_serialize_payload(pl),
            )
            for pid, vec, pl in points
        ]
        try:
            await self.client.upsert(
                collection_name=target,
                points=structs,
                wait=True,
            )
        except Exception as exc:
            raise KnowledgeRepositoryError(
                f"Failed to upsert {len(structs)} point(s) to collection '{target}': {exc}"
            ) from exc

    async def upsert_knowledge_point(
        self,
        point_id: uuid.UUID | str,
        vector: list[float],
        payload: KnowledgeQdrantPayload | dict[str, Any],
        *,
        collection_name: Optional[str] = None,
    ) -> None:
        """Deterministically upsert one knowledge point with wait=True before PostgreSQL commit."""
        await self.upsert_knowledge_points_batch(
            [(point_id, vector, payload)],
            collection_name=collection_name,
        )

    async def get_knowledge_point(
        self,
        point_id: uuid.UUID | str,
        *,
        collection_name: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        """Retrieve a knowledge point by deterministic ID."""
        try:
            found = await self.retrieve_knowledge_points_batch(
                [point_id],
                collection_name=collection_name,
                with_payload=True,
                with_vectors=True,
            )
            return found.get(str(point_id))
        except Exception as exc:
            target = collection_name or self.collection_name
            raise KnowledgeRepositoryError(
                f"Failed to retrieve knowledge point '{point_id}' from collection '{target}': {exc}"
            ) from exc

    async def delete_knowledge_points_batch(
        self,
        point_ids: list[uuid.UUID | str],
        *,
        collection_name: Optional[str] = None,
    ) -> int:
        if not point_ids:
            return 0
        target = collection_name or self.collection_name
        if not await self.client.collection_exists(target):
            return 0
        try:
            await self.client.delete(
                collection_name=target,
                points_selector=models.PointIdsList(points=[str(pid) for pid in point_ids]),
                wait=True,
            )
            return len(point_ids)
        except Exception as exc:
            raise KnowledgeRepositoryError(
                f"Failed to delete {len(point_ids)} point(s) from collection '{target}': {exc}"
            ) from exc

    async def delete_knowledge_point(
        self,
        point_id: uuid.UUID | str,
        *,
        collection_name: Optional[str] = None,
    ) -> bool:
        deleted = await self.delete_knowledge_points_batch([point_id], collection_name=collection_name)
        return deleted > 0

    async def copy_collection_with_integrity_verification(
        self,
        *,
        source_collection: str,
        backup_collection: str,
        page_size: int = 100,
    ) -> dict[str, Any]:
        """Copy physical source_collection into backup_collection and verify config, count, IDs, vectors, and payloads."""
        spec = await self.get_collection_spec(source_collection)
        if spec is None:
            raise KnowledgeRepositoryError(
                f"Cannot create backup from missing or unconfigured collection '{source_collection}'."
            )
        vector_size, distance_name = spec

        await self.ensure_physical_collection(
            backup_collection,
            vector_size=vector_size,
            distance=distance_name,
        )

        copied_total = 0
        offset: Optional[Any] = None
        while True:
            page, next_offset = await self.scroll_knowledge_points(
                collection_name=source_collection,
                limit=page_size,
                offset=offset,
                with_payload=True,
                with_vectors=True,
            )
            if page:
                await self.upsert_knowledge_points_batch(
                    [(item["point_id"], item["vector"], item["payload"]) for item in page],
                    collection_name=backup_collection,
                )
                copied_total += len(page)
            if next_offset is None or not page:
                break
            offset = next_offset

        # Verify backup schema, count, and page-by-page point/vector/payload parity + retrieval
        backup_spec = await self.get_collection_spec(backup_collection)
        if backup_spec != spec:
            raise KnowledgeRepositoryError(
                f"Backup collection '{backup_collection}' config {backup_spec} does not match source {spec}."
            )

        src_count = await self.count_knowledge_points(source_collection)
        bak_count = await self.count_knowledge_points(backup_collection)
        if src_count != bak_count or src_count != copied_total:
            raise KnowledgeRepositoryError(
                f"Backup count mismatch for '{backup_collection}': source={src_count}, copied={copied_total}, backup={bak_count}."
            )

        verified_points = 0
        offset = None
        while True:
            page, next_offset = await self.scroll_knowledge_points(
                collection_name=source_collection,
                limit=page_size,
                offset=offset,
                with_payload=True,
                with_vectors=True,
            )
            if page:
                ids = [item["point_id"] for item in page]
                bak_map = await self.retrieve_knowledge_points_batch(
                    ids,
                    collection_name=backup_collection,
                    with_payload=True,
                    with_vectors=True,
                )
                for src_item in page:
                    pid = src_item["point_id"]
                    bak_item = bak_map.get(pid)
                    if bak_item is None:
                        raise KnowledgeRepositoryError(
                            f"Backup verification failed: missing point '{pid}' in '{backup_collection}'."
                        )
                    if bak_item["payload"] != src_item["payload"]:
                        raise KnowledgeRepositoryError(
                            f"Backup verification failed: payload mismatch for point '{pid}'."
                        )
                    src_vec = src_item["vector"] or []
                    bak_vec = bak_item["vector"] or []
                    if len(src_vec) != len(bak_vec) or any(
                        not math.isclose(float(a), float(b), rel_tol=1e-5, abs_tol=1e-5)
                        for a, b in zip(src_vec, bak_vec)
                    ):
                        raise KnowledgeRepositoryError(
                            f"Backup verification failed: vector mismatch for point '{pid}'."
                        )
                    verified_points += 1
            if next_offset is None or not page:
                break
            offset = next_offset

        return {
            "source_collection": source_collection,
            "backup_collection": backup_collection,
            "vector_size": vector_size,
            "distance_metric": distance_name,
            "verified_points": verified_points,
        }

    async def delete_collection_by_name(self, collection_name: str) -> None:
        """Delete a specified Qdrant collection."""
        try:
            if await self.client.collection_exists(collection_name):
                await self.client.delete_collection(collection_name)
        except Exception as exc:
            raise KnowledgeRepositoryError(
                f"Failed to delete collection '{collection_name}': {exc}"
            ) from exc

    async def delete_collection(self) -> None:
        """Delete the repository's configured collection."""
        await self.delete_collection_by_name(self.collection_name)
