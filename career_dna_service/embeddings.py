from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ai_gateway import EmbeddingGateway
from memory import semantic as semantic_memory

from .graph.neo4j_client import run_write, run_query

_embedding_gateway = EmbeddingGateway()
logger = logging.getLogger("career_dna.embeddings")


async def embed_text(text: str) -> list[float] | None:
    """Generate an embedding, returning None when the provider is unavailable."""
    if not _embedding_gateway.is_configured():
        return None
    try:
        result = await _embedding_gateway.embed_with_metadata(text)
        formatted_cost = (
            f"{result.cost_usd:.8f}"
            if result.cost_usd is not None
            else "unavailable"
        )
        logger.info(
            "Embedding generated provider=%s model=%s input_tokens=%s "
            "cost_usd=%s retry_count=%s usage_source=%s",
            result.provider,
            result.model,
            result.input_tokens,
            formatted_cost,
            result.metadata.get("retry_count", 0),
            result.metadata.get("usage_source", "unknown"),
        )
        return result.vector
    except Exception as exc:
        logger.warning("Embedding generation failed: %s", exc)
        return None


async def embed_role(role_id: str, title: str) -> bool:
    """Generate and store embedding for a Role node."""
    vec = await embed_text(title)
    if vec is None:
        return False
    await run_write(
        "MATCH (r:Role {id: $id}) SET r.title_embedding = $vec",
        {"id": role_id, "vec": vec},
    )
    return True


async def embed_skill(skill_id: str, name: str) -> bool:
    """Generate and store embedding for a Skill node.

    Accepts the node id; rows written before skills stopped being keyed on
    the taxonomy still carry only canonical_id, so both resolve.
    """
    vec = await embed_text(name)
    if vec is None:
        return False
    await run_write(
        "MATCH (s:Skill) WHERE coalesce(s.id, s.canonical_id) = $id "
        "SET s.embedding = $vec",
        {"id": skill_id, "vec": vec},
    )
    return True


async def embed_person(person_id: str, summary_text: str) -> bool:
    """Generate and store embedding for a Person node from their career summary."""
    vec = await embed_text(summary_text)
    if vec is None:
        return False
    await run_write(
        "MATCH (p:Person {id: $id}) SET p.embedding = $vec",
        {"id": person_id, "vec": vec},
    )
    return True


@dataclass(frozen=True)
class _ProfileEmbeddingItem:
    item_type: str
    item_id: str | None
    text: str | None
    validation_failure: dict[str, str] | None = None


_PROFILE_EMBEDDING_QUERIES = {
    "person": (
        "MATCH (p:Person {id: $id}) "
        "SET p.embedding = $vec "
        "RETURN p.id AS id"
    ),
    "role": (
        "MATCH (r:Role {id: $id}) "
        "SET r.title_embedding = $vec "
        "RETURN r.id AS id"
    ),
    "skill": (
        "MATCH (s:Skill) WHERE coalesce(s.id, s.canonical_id) = $id "
        "SET s.embedding = $vec "
        "RETURN coalesce(s.id, s.canonical_id) AS id"
    ),
}

_ORDERED_PROFILE_EMBEDDING_QUERIES = {
    "person": (
        "MATCH (p:Person {id: $person_id}) "
        "WHERE p.current_resume_fingerprint = $resume_fingerprint "
        "AND p.current_resume_upload_order = $upload_order "
        "SET p.embedding = $vec "
        "RETURN p.id AS id"
    ),
    "role": (
        "MATCH (p:Person {id: $person_id})-[:HELD_ROLE]->(r:Role {id: $id}) "
        "WHERE p.current_resume_fingerprint = $resume_fingerprint "
        "AND p.current_resume_upload_order = $upload_order "
        "SET r.title_embedding = $vec "
        "RETURN r.id AS id"
    ),
    "skill": (
        "MATCH (p:Person {id: $person_id})-[:HAS_SKILL]->(s:Skill) "
        "WHERE coalesce(s.id, s.canonical_id) = $id "
        "AND p.current_resume_fingerprint = $resume_fingerprint "
        "AND p.current_resume_upload_order = $upload_order "
        "SET s.embedding = $vec "
        "RETURN coalesce(s.id, s.canonical_id) AS id"
    ),
}


async def _embedding_snapshot_is_current(
    *,
    person_id: str,
    resume_fingerprint: str,
    upload_order: int,
) -> bool:
    rows = await run_query(
        """
        MATCH (p:Person {id: $person_id})
        WHERE p.current_resume_fingerprint = $resume_fingerprint
          AND p.current_resume_upload_order = $upload_order
        RETURN true AS is_current
        """,
        {
            "person_id": person_id,
            "resume_fingerprint": resume_fingerprint,
            "upload_order": upload_order,
        },
    )
    return any(row.get("is_current") is True for row in rows)


async def embed_profile_batch(
    person_id: str,
    summary_text: str | None,
    roles: Sequence[Mapping[str, Any]],
    skills: Sequence[Mapping[str, Any]],
    *,
    expected_resume_fingerprint: str | None = None,
    expected_upload_order: int | None = None,
    expected_identity_epoch: int | None = None,
) -> dict[str, Any]:
    """Embed and store a Career DNA profile with one provider batch call."""
    items = _prepare_profile_embedding_items(
        person_id=person_id,
        summary_text=summary_text,
        roles=roles,
        skills=skills,
    )
    valid_items = [item for item in items if item.validation_failure is None]
    statuses = {
        index: _item_status(item, success=False, failure=item.validation_failure)
        for index, item in enumerate(items)
        if item.validation_failure is not None
    }

    def mark_valid_items_failed(failure: dict[str, str]) -> None:
        for index, item in enumerate(items):
            if item.validation_failure is None:
                statuses[index] = _item_status(
                    item,
                    success=False,
                    failure=failure,
                )

    provider, model = _configured_embedding_identity()
    ordered_snapshot = (
        bool(expected_resume_fingerprint)
        and type(expected_upload_order) is int
        and expected_upload_order >= 1
    )

    if not valid_items:
        logger.warning(
            "Profile embedding skipped person_id=%s reason=no_valid_items "
            "item_count=%d",
            person_id,
            len(items),
        )
        return _profile_embedding_summary(
            provider=provider,
            model=model,
            input_tokens=0,
            cost_usd=0.0,
            usage_source="not_applicable",
            call_count=0,
            statuses=[statuses[index] for index in sorted(statuses)],
        )

    # The resume fingerprint and upload order are reset when a deleted account
    # is deliberately reactivated, so they cannot distinguish an old worker
    # from work accepted by the fresh identity.  Check the retained Postgres
    # generation before paying the provider and again while graph writes land.
    if expected_identity_epoch is not None:
        try:
            async with semantic_memory.person_ingestion_guard(
                person_id,
                expected_identity_epoch=expected_identity_epoch,
            ):
                pass
        except semantic_memory.PersonErasedError:
            mark_valid_items_failed({
                "stage": "snapshot",
                "code": "snapshot_superseded",
            })
            return _profile_embedding_summary(
                provider=provider,
                model=model,
                input_tokens=0,
                cost_usd=0.0,
                usage_source="not_attempted_superseded",
                call_count=0,
                statuses=[statuses[index] for index in sorted(statuses)],
            )

    if ordered_snapshot and not await _embedding_snapshot_is_current(
        person_id=person_id,
        resume_fingerprint=str(expected_resume_fingerprint),
        upload_order=int(expected_upload_order),
    ):
        logger.warning(
            "Profile embedding skipped person_id=%s reason=snapshot_superseded "
            "resume_fingerprint=%s upload_order=%s",
            person_id,
            expected_resume_fingerprint,
            expected_upload_order,
        )
        failure = {"stage": "snapshot", "code": "snapshot_superseded"}
        for index, item in enumerate(items):
            if item.validation_failure is None:
                statuses[index] = _item_status(
                    item,
                    success=False,
                    failure=failure,
                )
        return _profile_embedding_summary(
            provider=provider,
            model=model,
            input_tokens=0,
            cost_usd=0.0,
            usage_source="not_attempted_superseded",
            call_count=0,
            statuses=[statuses[index] for index in sorted(statuses)],
        )

    if not _embedding_gateway.is_configured():
        logger.warning(
            "Profile embedding skipped person_id=%s reason=provider_unavailable "
            "provider=%s model=%s",
            person_id,
            provider,
            model,
        )
        failure = {
            "stage": "provider",
            "code": "provider_unavailable",
        }
        for index, item in enumerate(items):
            if item.validation_failure is None:
                statuses[index] = _item_status(
                    item,
                    success=False,
                    failure=failure,
                )
        return _profile_embedding_summary(
            provider=provider,
            model=model,
            input_tokens=0,
            cost_usd=0.0,
            usage_source="unavailable",
            call_count=0,
            statuses=[statuses[index] for index in sorted(statuses)],
        )

    try:
        result = await _embedding_gateway.embed_batch_with_metadata(
            [item.text for item in valid_items if item.text is not None]
        )
    except Exception as exc:
        logger.warning(
            "Profile embedding batch failed provider=%s model=%s error_type=%s",
            provider,
            model,
            type(exc).__name__,
        )
        failure = {
            "stage": "provider",
            "code": "embedding_failed",
            "error_type": type(exc).__name__,
        }
        for index, item in enumerate(items):
            if item.validation_failure is None:
                statuses[index] = _item_status(
                    item,
                    success=False,
                    failure=failure,
                )
        return _profile_embedding_summary(
            provider=provider,
            model=model,
            input_tokens=None,
            cost_usd=None,
            usage_source="unavailable",
            call_count=_provider_call_count(exc),
            statuses=[statuses[index] for index in sorted(statuses)],
        )

    async def store_vectors() -> None:
        valid_index = 0
        for index, item in enumerate(items):
            if item.validation_failure is not None:
                continue
            vector = result.vectors[valid_index]
            valid_index += 1
            try:
                parameters = {"id": item.item_id, "vec": vector}
                query = _PROFILE_EMBEDDING_QUERIES[item.item_type]
                if ordered_snapshot:
                    query = _ORDERED_PROFILE_EMBEDDING_QUERIES[item.item_type]
                    parameters.update({
                        "person_id": person_id,
                        "resume_fingerprint": expected_resume_fingerprint,
                        "upload_order": expected_upload_order,
                    })
                rows = await run_write(query, parameters)
                if rows == []:
                    if ordered_snapshot:
                        statuses[index] = _item_status(
                            item,
                            success=False,
                            failure={
                                "stage": "snapshot",
                                "code": "snapshot_superseded",
                            },
                        )
                        continue
                    raise LookupError(
                        f"{item.item_type} embedding target was not found"
                    )
            except Exception as exc:
                logger.warning(
                    "Profile embedding storage failed item_type=%s item_id=%s "
                    "error_type=%s",
                    item.item_type,
                    item.item_id,
                    type(exc).__name__,
                )
                statuses[index] = _item_status(
                    item,
                    success=False,
                    failure={
                        "stage": "storage",
                        "code": "storage_failed",
                        "error_type": type(exc).__name__,
                    },
                )
            else:
                statuses[index] = _item_status(item, success=True, failure=None)

    if ordered_snapshot or expected_identity_epoch is not None:
        try:
            guard = (
                semantic_memory.person_ingestion_guard(person_id)
                if expected_identity_epoch is None
                else semantic_memory.person_ingestion_guard(
                    person_id,
                    expected_identity_epoch=expected_identity_epoch,
                )
            )
            async with guard:
                if not ordered_snapshot or await _embedding_snapshot_is_current(
                    person_id=person_id,
                    resume_fingerprint=str(expected_resume_fingerprint),
                    upload_order=int(expected_upload_order),
                ):
                    await store_vectors()
                else:
                    mark_valid_items_failed({
                        "stage": "snapshot",
                        "code": "snapshot_superseded",
                    })
        except semantic_memory.PersonErasedError:
            mark_valid_items_failed({
                "stage": "snapshot",
                "code": "snapshot_superseded",
            })
        except Exception as exc:
            logger.warning(
                "Profile embedding guard failed person_id=%s error_type=%s",
                person_id,
                type(exc).__name__,
            )
            mark_valid_items_failed({
                "stage": "storage",
                "code": "storage_failed",
                "error_type": type(exc).__name__,
            })
    else:
        await store_vectors()

    usage_source = str(result.metadata.get("usage_source") or "unavailable")
    call_count = result.metadata.get("call_count")
    if isinstance(call_count, bool) or not isinstance(call_count, int):
        retry_count = result.metadata.get("retry_count", 0)
        call_count = retry_count + 1 if isinstance(retry_count, int) else 1
    summary = _profile_embedding_summary(
        provider=result.provider,
        model=result.model,
        input_tokens=result.input_tokens,
        cost_usd=result.cost_usd,
        usage_source=usage_source,
        call_count=max(call_count, 1),
        statuses=[statuses[index] for index in sorted(statuses)],
    )
    logger.info(
        "Profile embedding batch completed provider=%s model=%s "
        "input_tokens=%s cost_usd=%s usage_source=%s call_count=%d "
        "item_count=%d success_count=%d failure_count=%d",
        summary["provider"],
        summary["model"],
        summary["input_tokens"],
        summary["cost_usd"],
        summary["usage_source"],
        summary["call_count"],
        summary["item_count"],
        summary["success_count"],
        summary["failure_count"],
    )
    return summary


def _prepare_profile_embedding_items(
    *,
    person_id: str,
    summary_text: str | None,
    roles: Sequence[Mapping[str, Any]],
    skills: Sequence[Mapping[str, Any]],
) -> list[_ProfileEmbeddingItem]:
    items: list[_ProfileEmbeddingItem] = []
    normalized_person_id = _nonempty_string(person_id)
    if summary_text is not None:
        items.append(_prepare_profile_embedding_item(
            item_type="person",
            item_id=normalized_person_id,
            text=_nonempty_string(summary_text),
        ))

    for role in roles:
        if not isinstance(role, Mapping):
            items.append(_invalid_profile_embedding_item("role", "invalid_item"))
            continue
        items.append(_prepare_profile_embedding_item(
            item_type="role",
            item_id=_nonempty_string(role.get("id")),
            text=_first_nonempty_string(
                role.get("canonical"),
                role.get("title_canonical"),
                role.get("title"),
            ),
        ))

    for skill in skills:
        if not isinstance(skill, Mapping):
            items.append(_invalid_profile_embedding_item("skill", "invalid_item"))
            continue
        items.append(_prepare_profile_embedding_item(
            item_type="skill",
            item_id=_first_nonempty_string(
                skill.get("id"),
                skill.get("canonical_id"),
            ),
            text=_first_nonempty_string(
                skill.get("name"),
                skill.get("display_name"),
            ),
        ))
    return items


def _prepare_profile_embedding_item(
    *,
    item_type: str,
    item_id: str | None,
    text: str | None,
) -> _ProfileEmbeddingItem:
    if item_id is None:
        return _ProfileEmbeddingItem(
            item_type=item_type,
            item_id=None,
            text=text,
            validation_failure={
                "stage": "validation",
                "code": "missing_identifier",
            },
        )
    if text is None:
        return _ProfileEmbeddingItem(
            item_type=item_type,
            item_id=item_id,
            text=None,
            validation_failure={
                "stage": "validation",
                "code": "missing_text",
            },
        )
    return _ProfileEmbeddingItem(item_type=item_type, item_id=item_id, text=text)


def _invalid_profile_embedding_item(
    item_type: str,
    code: str,
) -> _ProfileEmbeddingItem:
    return _ProfileEmbeddingItem(
        item_type=item_type,
        item_id=None,
        text=None,
        validation_failure={"stage": "validation", "code": code},
    )


def _item_status(
    item: _ProfileEmbeddingItem,
    *,
    success: bool,
    failure: dict[str, str] | None,
) -> dict[str, Any]:
    return {
        "item_type": item.item_type,
        "item_id": item.item_id,
        "success": success,
        "failure": dict(failure) if failure is not None else None,
    }


def _profile_embedding_summary(
    *,
    provider: str,
    model: str,
    input_tokens: int | None,
    cost_usd: float | None,
    usage_source: str,
    call_count: int,
    statuses: list[dict[str, Any]],
) -> dict[str, Any]:
    success_count = sum(1 for item in statuses if item["success"])
    failure_count = len(statuses) - success_count
    if not statuses:
        status = "noop"
    elif failure_count == 0:
        status = "ok"
    elif success_count == 0:
        status = "failed"
    else:
        status = "partial"
    return {
        "status": status,
        "provider": provider,
        "model": model,
        "input_tokens": input_tokens,
        "cost_usd": cost_usd,
        "usage_source": usage_source,
        "call_count": call_count,
        "item_count": len(statuses),
        "success_count": success_count,
        "failure_count": failure_count,
        "items": statuses,
    }


def _configured_embedding_identity() -> tuple[str, str]:
    config = getattr(_embedding_gateway, "config", None)
    return (
        str(getattr(config, "embedding_provider", "unknown")),
        str(getattr(config, "embedding_model", "unknown")),
    )


def _provider_call_count(exc: Exception) -> int:
    attempts = getattr(exc, "attempts", 1)
    if isinstance(attempts, bool) or not isinstance(attempts, int):
        return 1
    return max(attempts, 1)


def _nonempty_string(value: Any) -> str | None:
    if value is None:
        return None
    normalized = str(value).strip()
    return normalized or None


def _first_nonempty_string(*values: Any) -> str | None:
    for value in values:
        if (normalized := _nonempty_string(value)) is not None:
            return normalized
    return None


async def backfill_role_embeddings(limit: int = 100) -> dict[str, int]:
    """Backfill embeddings for Role nodes that don't have one yet."""
    rows = await run_query(
        """
        MATCH (r:Role)
        WHERE r.title_embedding IS NULL AND r.title_canonical IS NOT NULL
        RETURN r.id AS id, r.title_canonical AS title
        LIMIT $limit
        """,
        {"limit": limit},
    )
    done = 0
    failed = 0
    for row in rows:
        ok = await embed_role(row["id"], row["title"])
        if ok:
            done += 1
        else:
            failed += 1
    return {"embedded": done, "failed": failed, "total_attempted": len(rows)}
