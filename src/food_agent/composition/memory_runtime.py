"""Composition-layer runtime bridge for the B3 4-layer personalization system."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from contextlib import suppress
from datetime import UTC, datetime, timedelta
import hashlib
import inspect
import json
import logging
import os
import re
from typing import Any
import uuid
from uuid import uuid4

from food_agent.composition.adapters.memory_authority import MemoryAuthorityWriter
from food_agent.composition.adapters.memory_outbox import (
    MemoryOutboxProjector,
    MemoryOutboxReplayer,
)
from food_agent.composition.adapters.memory_repository import SQLAlchemyMemoryRepository
from food_agent.composition.adapters.memory_session_projection import (
    MemorySessionProjection,
)
from food_agent.config import get_settings
from food_agent.contracts import (
    ConsentBasis,
    ConsentStatus,
    ContextAssemblyRequest,
    ContextBudget,
    FeedbackAction,
    FeedbackIngestionRequest,
    MemoryAuthorityWrite,
    MemoryConsent,
    MemoryConversationTurn,
    MemoryLayer,
    MemoryOutboxEvent,
    MemoryRecord,
    MemoryStatus,
    MemorySubject,
    MemorySubjectKind,
    PersonalizationPolicy,
    PreferenceSnapshot,
    PublicCandidate,
    SourceCall,
    UserIsolationKey,
    canonical_subject_id,
    register_user_memory_runtime,
)
from food_agent.foundation.database import SQLAlchemyDatabase
from food_agent.foundation.redis import (
    RedisHotStateContract,
    RedisUserSessionWindow,
    create_redis_client,
)
from food_agent.personalization.context_assembler import ContextAssembler
from food_agent.personalization.feedback import FeedbackIngestor
from food_agent.personalization.reranker import PersonalizedReranker
from food_agent.personalization.resolver import PreferenceResolver
from food_agent.personalization.runtime_service import (
    POLICY_VERSION,
    extract_explicit_facts,
)
from food_agent.schemas import RestaurantRecommendation
from food_agent.services.session_manager import get_session_manager
from food_agent.services.user_storage import get_user_storage_service

logger = logging.getLogger(__name__)


def _try_parse_uuid(raw: str | None) -> str | None:
    text = str(raw or "").strip()
    if text.startswith("user:"):
        text = text[5:].strip()
    if not text:
        return None
    try:
        return str(uuid.UUID(text))
    except (ValueError, TypeError, AttributeError):
        return None


def _valid_dianping_rating(raw_rating: Any) -> float | None:
    if raw_rating is None or isinstance(raw_rating, bool):
        return None
    try:
        val = float(raw_rating)
    except (ValueError, TypeError):
        return None
    return round(val, 2) if 1.0 < val <= 5.0 else None


def _valid_price(raw_price: Any) -> float | None:
    if raw_price is None or isinstance(raw_price, bool):
        return None
    if isinstance(raw_price, str):
        m = re.search(r"(\d+(?:\.\d+)?)", raw_price)
        if not m:
            return None
        raw_price = m.group(1)
    try:
        val = float(raw_price)
    except (ValueError, TypeError):
        return None
    return val if val > 1.0 else None


class ComposedUserMemoryRuntime:
    """Orchestrates B3 repositories, session window projections, resolver, and reranker."""

    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._db: SQLAlchemyDatabase | None = None
        self._hot_client: Any = None
        self._repo: SQLAlchemyMemoryRepository | None = None
        self._session_projection: MemorySessionProjection | None = None
        self._outbox_projector: MemoryOutboxProjector | None = None
        self._outbox_replayer: MemoryOutboxReplayer | None = None
        self._authority_writer: MemoryAuthorityWriter | None = None
        self._feedback_ingestor: FeedbackIngestor | None = None
        self._resolver = PreferenceResolver()
        self._assembler = ContextAssembler()
        self._reranker = PersonalizedReranker()
        self._init_guard: asyncio.Lock | None = None

    async def ensure_ready(self) -> bool:
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            return False

        if self._loop is not running_loop:
            self._db = None
            self._hot_client = None
            self._repo = None
            self._session_projection = None
            self._outbox_projector = None
            self._outbox_replayer = None
            self._authority_writer = None
            self._feedback_ingestor = None
            self._loop = running_loop
            self._init_guard = asyncio.Lock()

        if self._repo is not None and self._authority_writer is not None:
            return True

        assert self._init_guard is not None
        async with self._init_guard:
            if self._repo is not None and self._authority_writer is not None:
                return True
            cfg = get_settings()
            db_url = (
                os.getenv("MODULAR_DATABASE_URL")
                or os.getenv("DATABASE_URL")
                or cfg.resolved_database_url()
            )
            cache_url = cfg.resolved_redis_url()
            if not db_url or not cache_url:
                return False
            if db_url.startswith("postgresql://"):
                db_url = db_url.replace("postgresql://", "postgresql+asyncpg://", 1)
            try:
                db = SQLAlchemyDatabase(db_url, enabled=True)
                db.start()
                hot_client = create_redis_client(cache_url, decode_responses=True)
                await hot_client.ping()
                contract = RedisHotStateContract()
                repo = SQLAlchemyMemoryRepository(db.unit_of_work)
                sess_win = RedisUserSessionWindow(hot_client, contract)
                session_proj = MemorySessionProjection(sess_win, repo)
                outbox_proj = MemoryOutboxProjector(session_proj, warmup_enabled=True)
                writer = MemoryAuthorityWriter(repo, outbox_proj)
                self._db = db
                self._hot_client = hot_client
                self._repo = repo
                self._session_projection = session_proj
                self._outbox_projector = outbox_proj
                self._outbox_replayer = MemoryOutboxReplayer(repo, outbox_proj)
                self._authority_writer = writer
                self._feedback_ingestor = FeedbackIngestor(repo)
                return True
            except Exception as exc:
                logger.warning("ComposedUserMemoryRuntime initialization skipped: %s", exc)
                return False

    async def _ack_outbox(self, outbox_id: str, now: datetime) -> None:
        if self._repo is None:
            return
        with suppress(Exception):
            await self._repo.mark_outbox_processed(outbox_id=outbox_id, processed_at=now)
        if self._outbox_replayer is not None:
            with suppress(Exception):
                await self._outbox_replayer.replay(available_at=now, limit=25)

    async def _resolve_subject_bundle(
        self,
        subject_ref: str | None,
        legacy_subject_refs: Sequence[str | None] = (),
        *,
        create_if_missing: bool = False,
    ) -> tuple[str, str | None, tuple[str, ...]]:
        """Return (primary_subject_id, resolved_user_uuid, compatible_read_subject_ids)."""
        raw_candidates: list[str] = []
        for item in (subject_ref, *legacy_subject_refs):
            cleaned = str(item or "").strip()
            if cleaned and cleaned not in raw_candidates:
                raw_candidates.append(cleaned)
                if cleaned.startswith("user:") and cleaned[5:].strip() not in raw_candidates:
                    raw_candidates.append(cleaned[5:].strip())

        resolved_uuid: str | None = None
        with suppress(Exception):
            storage = await get_user_storage_service()
            anon_id = getattr(storage, "ANONYMOUS_USER_ID", "00000000-0000-0000-0000-000000000000")
            if getattr(storage, "is_initialized", False):
                for cand in raw_candidates:
                    parsed_uuid = _try_parse_uuid(cand)
                    if parsed_uuid and parsed_uuid != anon_id:
                        u_obj = await storage.get_user(parsed_uuid)
                        if u_obj is not None:
                            resolved_uuid = str(u_obj.id)
                            break
                if resolved_uuid is None:
                    by_dev_fn = getattr(storage, "get_user_by_device_id", None)
                    for cand in raw_candidates:
                        if cand.casefold() in {"anonymous", "default"}:
                            continue
                        if callable(by_dev_fn):
                            u_obj = await by_dev_fn(cand)
                            if u_obj is not None and str(u_obj.id) != anon_id:
                                resolved_uuid = str(u_obj.id)
                                break
                        if resolved_uuid is None and create_if_missing:
                            u_obj = await storage.get_or_create_user(cand)
                            if u_obj is not None and str(u_obj.id) != anon_id:
                                resolved_uuid = str(u_obj.id)
                                break

        primary_raw = resolved_uuid or subject_ref
        primary_subject = canonical_subject_id(primary_raw)

        compat_subjects: list[str] = [primary_subject]
        for cand in raw_candidates:
            for variant in (cand, f"user:{cand}"):
                cid = canonical_subject_id(variant)
                if cid not in compat_subjects:
                    compat_subjects.append(cid)

        return primary_subject, resolved_uuid, tuple(compat_subjects)

    async def _load_merged_active_records(
        self,
        subject_ids: Sequence[str],
    ) -> tuple[MemoryRecord, ...]:
        if self._repo is None:
            return ()
        by_key: dict[str, MemoryRecord] = {}
        for sid in subject_ids:
            scope = UserIsolationKey(tenant_id="default", user_id=sid, session_id=None)
            recs = await self._repo.list_records(scope)
            for rec in recs:
                prev = by_key.get(rec.key)
                if prev is None or rec.updated_at > prev.updated_at:
                    by_key[rec.key] = rec
        ordered = sorted(by_key.values(), key=lambda r: r.updated_at, reverse=True)
        return tuple(ordered)

    async def _refresh_preference_snapshot(
        self,
        lt_scope: UserIsolationKey,
    ) -> PreferenceSnapshot | None:
        if self._repo is None:
            return None
        now = datetime.now(UTC)
        records = await self._repo.list_records(lt_scope)
        if not records:
            return None
        next_ver = await self._repo.next_preference_snapshot_version(lt_scope)
        snap = self._resolver.resolve(
            records,
            scope=lt_scope,
            snapshot_id=f"snap:{lt_scope.user_id[:16]}:v{next_ver}:{uuid4().hex[:6]}",
            snapshot_version=next_ver,
            policy_version=POLICY_VERSION,
            generated_at=now,
        )
        with suppress(Exception):
            await self._repo.save_preference_snapshot(snap)
        return snap

    async def record_turn_and_extract_memories(
        self,
        *,
        subject_ref: str | None,
        session_id: str,
        role: str,
        content: str,
        target_city: str = "",
        turn_index: int = 1,
        legacy_subject_refs: Sequence[str | None] = (),
    ) -> dict[str, Any]:
        text = str(content or "").strip()
        sid = str(session_id or "").strip()
        if not text or not sid or role not in {"user", "assistant"}:
            return {"committed": False}
        if not await self.ensure_ready():
            return {"committed": False}
        assert (
            self._repo is not None
            and self._authority_writer is not None
            and self._outbox_projector is not None
        )

        uid, _, _ = await self._resolve_subject_bundle(
            subject_ref,
            legacy_subject_refs,
            create_if_missing=False,
        )
        now = datetime.now(UTC)
        sess_scope = UserIsolationKey(tenant_id="default", user_id=uid, session_id=sid)
        lt_scope = UserIsolationKey(tenant_id="default", user_id=uid, session_id=None)

        turn_hash = hashlib.sha256(
            f"{sid}:{role}:{turn_index}:{text[:120]}".encode("utf-8")
        ).hexdigest()[:20]
        turn_id = f"turn:{sid[:12]}:{turn_index}:{role}:{turn_hash[:8]}"
        src_ev_id = f"ev:turn:{turn_hash}"

        turn_obj = MemoryConversationTurn(
            turn_id=turn_id,
            scope=sess_scope,
            role=role,  # type: ignore[arg-type]
            content=text[:4000],
            source_event_id=src_ev_id,
            occurred_at=now,
            idempotency_key=f"idem:{turn_id}",
            metadata={"turnIndex": turn_index, "targetCity": target_city},
        )
        session_record: MemoryRecord | None = None
        if role == "user" and target_city and not target_city.isdigit():
            session_record = MemoryRecord(
                record_id=f"mem:sess:{sid[:12]}:geo:{turn_hash[:8]}",
                tenant_id="default",
                subject=MemorySubject(kind=MemorySubjectKind.USER, id=uid),
                session_id=sid,
                layer=MemoryLayer.SESSION,
                key="active_geo",
                value={"kind": "geo", "value": target_city},
                confidence=None,
                source_event_ids=(src_ev_id,),
                consent=MemoryConsent(
                    basis=ConsentBasis.SERVICE_REQUIRED,
                    policy_version=POLICY_VERSION,
                    status=ConsentStatus.ACTIVE,
                    captured_at=now,
                ),
                valid_from=now,
                expires_at=now + timedelta(hours=24),
                status=MemoryStatus.ACTIVE,
                policy_version=POLICY_VERSION,
                created_at=now,
                updated_at=now,
            )

        outbox_turn = MemoryOutboxEvent(
            outbox_id=f"outbox:{turn_id}",
            scope=sess_scope,
            event_type="memory.session.warm",
            aggregate_id=turn_id,
            payload={
                "message": {
                    "turnId": turn_id,
                    "role": role,
                    "content": text[:1200],
                    "occurredAt": now.isoformat(),
                }
            },
            idempotency_key=f"idem:outbox:{turn_id}",
            available_at=now,
            authority_version=max(1, turn_index),
        )
        receipt = await self._authority_writer.write(
            MemoryAuthorityWrite(
                conversation_turn=turn_obj,
                record=session_record,
                outbox=outbox_turn,
            )
        )
        if receipt.projected:
            await self._ack_outbox(outbox_turn.outbox_id, now)

        saved_explicit_keys: list[str] = []
        if role == "user":
            explicit_facts = extract_explicit_facts(text)
            for mkey, mval in explicit_facts:
                fact_now = datetime.now(UTC)
                existing = await self._repo.find_active_record_by_key(lt_scope, mkey)
                if existing is not None and existing.value == mval:
                    merged_sources = tuple(dict.fromkeys((*existing.source_event_ids, src_ev_id)))
                    refreshed = existing.model_copy(
                        update={
                            "source_event_ids": merged_sources,
                            "updated_at": fact_now,
                        }
                    )
                    exp_outbox = MemoryOutboxEvent(
                        outbox_id=f"outbox:{existing.record_id}:{uuid4().hex[:6]}",
                        scope=lt_scope,
                        event_type="memory.session.invalidate",
                        aggregate_id=existing.record_id,
                        payload={"memoryKey": mkey},
                        idempotency_key=f"idem:outbox:{existing.record_id}:{fact_now.timestamp():.6f}",
                        available_at=fact_now,
                    )
                    await self._repo.refresh_active_record(refreshed, outbox_event=exp_outbox)
                    if await self._outbox_projector.project(exp_outbox):
                        await self._ack_outbox(exp_outbox.outbox_id, fact_now)
                    saved_explicit_keys.append(mkey)
                    continue

                salt = f"{fact_now.timestamp():.6f}:{uuid4().hex[:8]}"
                rec_hash = hashlib.sha256(
                    f"{uid}:{mkey}:{mval}:{salt}".encode("utf-8")
                ).hexdigest()[:16]
                rec_id = f"mem:exp:{rec_hash}"
                superseded_id = existing.record_id if existing is not None else None

                exp_record = MemoryRecord(
                    record_id=rec_id,
                    tenant_id="default",
                    subject=MemorySubject(kind=MemorySubjectKind.USER, id=uid),
                    session_id=None,
                    layer=MemoryLayer.EXPLICIT,
                    key=mkey,
                    value=mval,
                    confidence=None,
                    source_event_ids=(src_ev_id,),
                    consent=MemoryConsent(
                        basis=ConsentBasis.USER_DIRECTED,
                        policy_version=POLICY_VERSION,
                        status=ConsentStatus.ACTIVE,
                        captured_at=fact_now,
                    ),
                    valid_from=fact_now,
                    expires_at=None,
                    status=MemoryStatus.ACTIVE,
                    supersedes_record_id=superseded_id,
                    policy_version=POLICY_VERSION,
                    created_at=fact_now,
                    updated_at=fact_now,
                )
                exp_outbox = MemoryOutboxEvent(
                    outbox_id=f"outbox:{rec_id}:{uuid4().hex[:6]}",
                    scope=lt_scope,
                    event_type="memory.session.invalidate",
                    aggregate_id=rec_id,
                    payload={"memoryKey": mkey},
                    idempotency_key=f"idem:outbox:{rec_id}:{fact_now.timestamp():.6f}",
                    available_at=fact_now,
                )
                if existing is not None:
                    await self._repo.replace_active_record(
                        scope=lt_scope,
                        previous_record_id=existing.record_id,
                        replacement=exp_record,
                        outbox_event=exp_outbox,
                    )
                    if await self._outbox_projector.project(exp_outbox):
                        await self._ack_outbox(exp_outbox.outbox_id, fact_now)
                else:
                    exp_receipt = await self._authority_writer.write(
                        MemoryAuthorityWrite(record=exp_record, outbox=exp_outbox)
                    )
                    if exp_receipt.projected:
                        await self._ack_outbox(exp_outbox.outbox_id, fact_now)
                saved_explicit_keys.append(mkey)

            if saved_explicit_keys:
                await self._refresh_preference_snapshot(lt_scope)

        return {"committed": True, "explicit_keys": saved_explicit_keys}

    async def ingest_favorite_feedback(
        self,
        *,
        subject_ref: str | None,
        restaurant: Mapping[str, Any],
        action: FeedbackAction = FeedbackAction.FAVORITE,
        legacy_subject_refs: Sequence[str | None] = (),
    ) -> dict[str, Any]:
        if not await self.ensure_ready():
            return {"committed": False}
        assert (
            self._repo is not None
            and self._feedback_ingestor is not None
            and self._authority_writer is not None
            and self._outbox_projector is not None
        )

        uid, _, _ = await self._resolve_subject_bundle(
            subject_ref,
            legacy_subject_refs,
            create_if_missing=False,
        )
        lt_scope = UserIsolationKey(tenant_id="default", user_id=uid, session_id=None)
        now = datetime.now(UTC)
        rest_id = str(restaurant.get("id") or restaurant.get("restaurantId") or "unknown")
        rest_name = str(restaurant.get("name") or "").strip()
        rest_cat = str(restaurant.get("category") or restaurant.get("cuisine") or "").strip()
        rest_city = str(restaurant.get("city") or "").strip()
        if rest_city.isdigit():
            rest_city = ""

        fb_id = f"fb:{action.value}:{uid[:10]}:{rest_id[:16]}"
        idem_key = f"{fb_id}:{int(now.timestamp())}:{uuid4().hex[:6]}"
        fb_req = FeedbackIngestionRequest(
            feedback_id=fb_id,
            scope=lt_scope,
            action=action,
            target_id=rest_id,
            payload={"name": rest_name, "category": rest_cat, "city": rest_city},
            consent=MemoryConsent(
                basis=ConsentBasis.FEEDBACK_PERSONALIZATION_OPT_IN,
                policy_version=POLICY_VERSION,
                status=ConsentStatus.ACTIVE,
                captured_at=now,
            ),
            policy_version=POLICY_VERSION,
            occurred_at=now,
            idempotency_key=idem_key,
        )
        fb_receipt = await self._feedback_ingestor.ingest(fb_req, authorized_scope=lt_scope)
        await self._ack_outbox(fb_receipt.outbox_id, now)

        if rest_cat or rest_name:
            inf_key = f"inferred:fav_cuisine:{rest_cat or rest_name}"
            inf_now = datetime.now(UTC)
            existing = await self._repo.find_active_record_by_key(lt_scope, inf_key)
            inf_val = {
                "kind": "affinity" if action is FeedbackAction.FAVORITE else "avoidance",
                "value": rest_cat or rest_name,
                "shopName": rest_name,
                "city": rest_city,
                "supportEventIds": [fb_receipt.event_id],
            }
            if existing is not None and existing.value.get("shopName") == rest_name and existing.value.get("kind") == inf_val["kind"]:
                merged_ev = tuple(dict.fromkeys((*existing.source_event_ids, fb_receipt.event_id)))
                refreshed_inf = existing.model_copy(
                    update={
                        "source_event_ids": merged_ev,
                        "expires_at": inf_now + timedelta(days=180),
                        "updated_at": inf_now,
                    }
                )
                inf_outbox = MemoryOutboxEvent(
                    outbox_id=f"outbox:{existing.record_id}:{uuid4().hex[:6]}",
                    scope=lt_scope,
                    event_type="memory.session.invalidate",
                    aggregate_id=existing.record_id,
                    payload={"memoryKey": inf_key},
                    idempotency_key=f"idem:outbox:{existing.record_id}:{inf_now.timestamp():.6f}",
                    available_at=inf_now,
                )
                await self._repo.refresh_active_record(refreshed_inf, outbox_event=inf_outbox)
                if await self._outbox_projector.project(inf_outbox):
                    await self._ack_outbox(inf_outbox.outbox_id, inf_now)
            else:
                inf_id = (
                    f"mem:inf:{hashlib.sha256(f'{uid}:{inf_key}:{fb_receipt.event_id}:{uuid4().hex[:6]}'.encode()).hexdigest()[:16]}"
                )
                superseded_id = existing.record_id if existing is not None else None
                inf_rec = MemoryRecord(
                    record_id=inf_id,
                    tenant_id="default",
                    subject=MemorySubject(kind=MemorySubjectKind.USER, id=uid),
                    session_id=None,
                    layer=MemoryLayer.INFERRED,
                    key=inf_key,
                    value=inf_val,
                    confidence=0.86,
                    source_event_ids=(fb_receipt.event_id,),
                    consent=MemoryConsent(
                        basis=ConsentBasis.PERSONALIZATION_OPT_IN,
                        policy_version=POLICY_VERSION,
                        status=ConsentStatus.ACTIVE,
                        captured_at=inf_now,
                    ),
                    valid_from=inf_now,
                    expires_at=inf_now + timedelta(days=180),
                    status=MemoryStatus.ACTIVE,
                    supersedes_record_id=superseded_id,
                    policy_version=POLICY_VERSION,
                    created_at=inf_now,
                    updated_at=inf_now,
                )
                inf_outbox = MemoryOutboxEvent(
                    outbox_id=f"outbox:{inf_id}",
                    scope=lt_scope,
                    event_type="memory.session.invalidate",
                    aggregate_id=inf_id,
                    payload={"memoryKey": inf_key},
                    idempotency_key=f"idem:outbox:{inf_id}",
                    available_at=inf_now,
                )
                if existing is not None:
                    await self._repo.replace_active_record(
                        scope=lt_scope,
                        previous_record_id=existing.record_id,
                        replacement=inf_rec,
                        outbox_event=inf_outbox,
                    )
                    if await self._outbox_projector.project(inf_outbox):
                        await self._ack_outbox(inf_outbox.outbox_id, inf_now)
                else:
                    inf_receipt = await self._authority_writer.write(
                        MemoryAuthorityWrite(record=inf_rec, outbox=inf_outbox)
                    )
                    if inf_receipt.projected:
                        await self._ack_outbox(inf_outbox.outbox_id, inf_now)
            await self._refresh_preference_snapshot(lt_scope)

        return {"committed": True, "event_id": fb_receipt.event_id}

    async def revoke_favorite_feedback(
        self,
        *,
        subject_ref: str | None,
        restaurant_id: str,
        restaurant: Mapping[str, Any] | None = None,
        legacy_subject_refs: Sequence[str | None] = (),
    ) -> dict[str, Any]:
        """Revoke inferred affinity records upon DELETE /v1/favorites/{restaurant_id}."""
        if not await self.ensure_ready():
            return {"committed": False, "revoked_ids": ()}
        assert (
            self._repo is not None
            and self._feedback_ingestor is not None
            and self._outbox_projector is not None
        )

        uid, _, compat_subjects = await self._resolve_subject_bundle(
            subject_ref,
            legacy_subject_refs,
            create_if_missing=False,
        )
        now = datetime.now(UTC)
        rest_map = restaurant or {}
        rest_name = str(rest_map.get("name") or "").strip()
        rest_cat = str(rest_map.get("category") or rest_map.get("cuisine") or "").strip()

        lt_scope = UserIsolationKey(tenant_id="default", user_id=uid, session_id=None)
        fb_id = f"fb:unfavorite:{uid[:10]}:{restaurant_id[:16]}"
        idem_key = f"{fb_id}:{int(now.timestamp())}:{uuid4().hex[:6]}"
        fb_req = FeedbackIngestionRequest(
            feedback_id=fb_id,
            scope=lt_scope,
            action=FeedbackAction.RESULT_FEEDBACK,
            target_id=restaurant_id,
            payload={"event": "unfavorite", "name": rest_name, "category": rest_cat},
            consent=MemoryConsent(
                basis=ConsentBasis.FEEDBACK_PERSONALIZATION_OPT_IN,
                policy_version=POLICY_VERSION,
                status=ConsentStatus.ACTIVE,
                captured_at=now,
            ),
            policy_version=POLICY_VERSION,
            occurred_at=now,
            idempotency_key=idem_key,
        )
        fb_receipt = await self._feedback_ingestor.ingest(fb_req, authorized_scope=lt_scope)
        await self._ack_outbox(fb_receipt.outbox_id, now)

        revoked_all: list[str] = []
        for sid in compat_subjects:
            cand_scope = UserIsolationKey(tenant_id="default", user_id=sid, session_id=None)
            revoked = await self._repo.tombstone_inferred_records_for_favorite(
                scope=cand_scope,
                restaurant_id=restaurant_id,
                shop_name=rest_name,
                category=rest_cat,
                now=now,
            )
            if revoked:
                revoked_all.extend(revoked)
                inv_outbox = MemoryOutboxEvent(
                    outbox_id=f"outbox:unfav:{sid[:10]}:{uuid4().hex[:8]}",
                    scope=cand_scope,
                    event_type="memory.session.invalidate",
                    aggregate_id=revoked[0],
                    payload={"revokedRecordIds": list(revoked)},
                    idempotency_key=f"idem:unfav:{sid[:10]}:{now.timestamp():.6f}",
                    available_at=now,
                )
                await self._repo.enqueue_outbox(
                    outbox_id=inv_outbox.outbox_id,
                    scope=cand_scope,
                    event_type=inv_outbox.event_type,
                    aggregate_id=inv_outbox.aggregate_id,
                    payload=inv_outbox.payload,
                    idempotency_key=inv_outbox.idempotency_key,
                    available_at=now,
                )
                if await self._outbox_projector.project(inv_outbox):
                    await self._ack_outbox(inv_outbox.outbox_id, now)
                await self._refresh_preference_snapshot(cand_scope)

        return {
            "committed": True,
            "revoked": len(revoked_all),
            "revoked_ids": tuple(revoked_all),
        }

    async def load_user_memory_context(
        self,
        subject_ref: str | None,
        *,
        session_id: str | None = None,
        raw_user_id_for_favorites: str | None = None,
        legacy_subject_refs: Sequence[str | None] = (),
    ) -> dict[str, Any]:
        if not await self.ensure_ready():
            return {"available": False}
        assert self._repo is not None

        uid, resolved_uuid, compat_subjects = await self._resolve_subject_bundle(
            subject_ref,
            (raw_user_id_for_favorites, *legacy_subject_refs),
            create_if_missing=False,
        )
        lt_scope = UserIsolationKey(tenant_id="default", user_id=uid, session_id=None)
        raw_lt_records = await self._load_merged_active_records(compat_subjects)
        lt_records = tuple(
            rec
            if rec.subject.id == uid
            else rec.model_copy(update={"subject": MemorySubject(kind=MemorySubjectKind.USER, id=uid)})
            for rec in raw_lt_records
        )

        recent_turns: tuple[Any, ...] = ()
        session_city = ""
        if session_id and self._session_projection is not None:
            sess_scope = UserIsolationKey(tenant_id="default", user_id=uid, session_id=session_id)
            with suppress(Exception):
                recent_turns = await self._repo.list_conversation_turns(sess_scope, limit=6)
                for t_item in reversed(recent_turns):
                    meta = getattr(t_item, "metadata", None)
                    t_city = str(meta.get("targetCity") or "").strip() if isinstance(meta, Mapping) else ""
                    if t_city and not t_city.isdigit():
                        session_city = t_city
                        break
            if not session_city:
                with suppress(Exception):
                    sess_records = await self._repo.list_active_records(sess_scope)
                    for s_rec in reversed(sess_records):
                        if getattr(s_rec, "key", "") == "active_geo" and isinstance(getattr(s_rec, "value", None), Mapping):
                            g_val = str(s_rec.value.get("value") or "").strip()
                            if g_val and not g_val.isdigit():
                                session_city = g_val
                                break

        fav_shops: list[dict[str, Any]] = []
        with suppress(Exception):
            storage = await get_user_storage_service()
            target_fav_uid = resolved_uuid or _try_parse_uuid(raw_user_id_for_favorites)
            if target_fav_uid:
                favs = await storage.get_favorites(target_fav_uid)
                for f in favs[:8]:
                    fd = f.to_dict()
                    fav_shops.append(
                        {
                            "name": fd.get("name"),
                            "category": fd.get("category"),
                            "city": fd.get("city"),
                            "location": fd.get("location") or fd.get("address"),
                        }
                    )

        if not lt_records and not fav_shops and not session_city:
            return {"available": False}

        now = datetime.now(UTC)
        snapshot = self._resolver.resolve(
            lt_records,
            scope=lt_scope,
            snapshot_id=f"ephemeral:{uid[:12]}",
            snapshot_version=1,
            policy_version=POLICY_VERSION,
            generated_at=now,
        )

        assembly = self._assembler.assemble(
            ContextAssemblyRequest(
                assembly_id=f"asm:{uid[:12]}",
                policy_version=POLICY_VERSION,
                scope=lt_scope,
                request_constraints=self._resolver.effective_constraints(snapshot),
                memories=lt_records,
                budget=ContextBudget(
                    request_constraints_tokens=256,
                    recent_messages_tokens=256,
                    versioned_summary_tokens=128,
                    related_memory_tokens=384,
                    related_evidence_tokens=128,
                ),
            )
        )
        assembled_lines: list[str] = [
            frag.text for sec in assembly.sections for frag in sec.fragments
        ]

        hard_constraints: list[str] = []
        taste_preferences: list[str] = []
        home_city = ""
        home_area = ""
        budget_limit: int | None = None
        inferred_affinities: list[str] = []

        for _, val in snapshot.explicit_hard_constraints.items():
            if isinstance(val, Mapping) and val.get("value"):
                hard_constraints.append(str(val["value"]))
        for key, val in snapshot.stable_explicit_preferences.items():
            if not isinstance(val, Mapping):
                continue
            if key == "profile:home_location":
                home_area = str(val.get("value") or "")
                home_city = str(val.get("city") or "")
            elif val.get("kind") == "budget" and isinstance(val.get("value"), (int, float)):
                budget_limit = int(val["value"])
            elif val.get("value"):
                taste_preferences.append(str(val["value"]))
        for _, val in snapshot.inferred_preferences.items():
            if isinstance(val, Mapping) and val.get("value"):
                shop_part = f"（曾收藏 {val['shopName']}）" if val.get("shopName") else ""
                inferred_affinities.append(f"{val['value']}{shop_part}")

        return {
            "available": True,
            "session_city": session_city,
            "home_city": home_city,
            "home_area": home_area,
            "hard_constraints": hard_constraints,
            "taste_preferences": taste_preferences,
            "habitual_budget_max": budget_limit,
            "inferred_affinities": inferred_affinities,
            "favorite_shops": fav_shops,
            "recent_persisted_turns": len(recent_turns),
            "assembled_memory_tokens": assembly.estimated_tokens,
            "assembled_fragments": assembled_lines[:10],
            "usage_rule": (
                "此为当前用户的跨会话长期记忆：硬性忌口（hard_constraints）必须在筛选与最终推荐中严格遵守；"
                "当用户本轮未指定明确口味/城市时，可自然参考其常驻地（home_city）与长期口味偏好（taste_preferences / inferred_affinities）；"
                "若本轮用户明确提出了相反的新尝试（如平时吃辣但今天点名要清淡养胃），以本轮当前明确指令为准。"
            ),
        }

    async def execute_user_memory_search_tool(
        self,
        arguments: Mapping[str, Any],
        *,
        subject_ref: str | None,
        current_session_id: str = "",
        legacy_subject_refs: Sequence[str | None] = (),
    ) -> tuple[SourceCall, list[dict[str, Any]]]:
        """Execute tenant-isolated ``user.memory_search`` with strict rating > 1.0 hygiene."""
        query = str(arguments.get("query") or "").strip()
        tokens = [t for t in re.split(r"[\s，,。！？!?]+", query) if len(t) >= 2]
        matched_comments: list[dict[str, Any]] = []
        matched_profiles: list[dict[str, Any]] = []

        resolved_uuid: str | None = None
        compat_subjects: tuple[str, ...] = (canonical_subject_id(subject_ref),)

        if await self.ensure_ready() and self._repo is not None:
            _, resolved_uuid, compat_subjects = await self._resolve_subject_bundle(
                subject_ref,
                legacy_subject_refs,
                create_if_missing=False,
            )
            recs = await self._load_merged_active_records(compat_subjects)
            for idx, rec in enumerate(recs, 1):
                v_str = str(rec.value)
                if not tokens or any(tok in v_str or tok in rec.key for tok in tokens):
                    matched_comments.append(
                        {
                            "id": f"lt_mem_{idx}",
                            "comment_id": f"lt_mem_{idx}",
                            "note_id": "corpus_user_memory",
                            "note_title": "用户长期饮食偏好档案",
                            "content": f"用户历史记忆（{rec.layer.value}）：{rec.key} = {rec.value.get('value')}",
                            "likes": 1,
                        }
                    )
        else:
            _, resolved_uuid, _ = await self._resolve_subject_bundle(
                subject_ref,
                legacy_subject_refs,
                create_if_missing=False,
            )

        # Strictly tenant-isolated favorites + past search_results lookup (NEVER scan without sh.user_id)
        if resolved_uuid is not None:
            with suppress(Exception):
                storage = await get_user_storage_service()
                if storage.is_initialized and storage.pool is not None:
                    favs = await storage.get_favorites(resolved_uuid)
                    for f_idx, fav in enumerate(favs[:10], 1):
                        fd = fav.to_dict()
                        fname = str(fd.get("name") or "").strip()
                        if not fname:
                            continue
                        frating = _valid_dianping_rating(fd.get("rating"))
                        fprice = _valid_price(fd.get("averagePrice") or fd.get("price"))
                        floc = str(fd.get("location") or fd.get("address") or "")
                        fcat = str(fd.get("category") or "")
                        fblob = f"收藏 {fname} {fcat} {floc}"
                        if not tokens or any(tok in fblob for tok in tokens):
                            rating_txt = f"{frating}分" if frating is not None else "暂无评分"
                            matched_comments.append(
                                {
                                    "id": f"fav_shop_{f_idx}",
                                    "comment_id": f"fav_shop_{f_idx}",
                                    "note_id": "corpus_user_favorites",
                                    "note_title": "用户个人收藏夹",
                                    "content": f"用户已收藏餐厅：{fname}（品类：{fcat or '美食'}，位置：{floc or '未知'}，评分：{rating_txt}）",
                                    "likes": 3,
                                    "mentioned_shops": [fname],
                                }
                            )
                            if frating is not None:
                                matched_profiles.append(
                                    {
                                        "provider_id": str(fd.get("id") or f"fav:{fname}"),
                                        "name": fname,
                                        "rating": frating,
                                        "average_price": fprice,
                                        "address": floc or None,
                                        "category": fcat or None,
                                        "recommended_dishes": fd.get("recommendedDishes") or fd.get("features") or [],
                                        "source": "dianping",
                                    }
                                )

                    user_uuid_obj = uuid.UUID(resolved_uuid)
                    curr_sid = current_session_id if _try_parse_uuid(current_session_id) else ""
                    async with storage.pool.acquire() as conn:
                        rows = await conn.fetch(
                            """
                            SELECT sr.session_id::text AS sid, sr.query, sr.restaurants, sr.summary, sr.created_at
                            FROM search_results sr
                            INNER JOIN search_history sh ON sh.session_id = sr.session_id
                            WHERE ($1 = '' OR sr.session_id::text != $1)
                              AND sh.user_id = $2
                            ORDER BY sr.created_at DESC
                            LIMIT 15
                            """,
                            curr_sid,
                            user_uuid_obj,
                        )
                    for r_idx, row in enumerate(rows, 1):
                        rest_list = (
                            json.loads(row["restaurants"])
                            if isinstance(row["restaurants"], str)
                            else (row["restaurants"] or [])
                        )
                        q_hist = str(row["query"] or "")
                        for s_idx, rdict in enumerate(rest_list[:6], 1):
                            if not isinstance(rdict, Mapping):
                                continue
                            rname = str(rdict.get("name") or "").strip()
                            if not rname:
                                continue
                            valid_rating = _valid_dianping_rating(rdict.get("rating"))
                            valid_price = _valid_price(rdict.get("averagePrice") or rdict.get("price"))
                            rblob = (
                                f"{q_hist} {rname} {rdict.get('category', '')} "
                                f"{rdict.get('location', '')} "
                                f"{' '.join(str(x) for x in (rdict.get('pros') or ()))}"
                            )
                            if not tokens or any(tok in rblob for tok in tokens):
                                rating_label = f"{valid_rating}分" if valid_rating is not None else "待核验"
                                matched_comments.append(
                                    {
                                        "id": f"hist_sr_{r_idx}_{s_idx}",
                                        "comment_id": f"hist_sr_{r_idx}_{s_idx}",
                                        "note_id": "corpus_past_session",
                                        "note_title": f"历史探店记录《{q_hist[:18]}》",
                                        "content": f"历史会话曾为您核验推荐：{rname}（位置：{rdict.get('location') or '未知'}，评分：{rating_label}）",
                                        "likes": 2,
                                        "mentioned_shops": [rname],
                                    }
                                )
                                sp_meta = rdict.get("shopProfile") if isinstance(rdict.get("shopProfile"), Mapping) else {}
                                has_real_dianping = (
                                    valid_rating is not None
                                    or (valid_price is not None and sp_meta.get("source") == "dianping")
                                )
                                if has_real_dianping:
                                    matched_profiles.append(
                                        {
                                            "provider_id": str(rdict.get("id") or f"hist:{rname}"),
                                            "name": rname,
                                            "rating": valid_rating,
                                            "average_price": valid_price,
                                            "address": rdict.get("location") or rdict.get("address"),
                                            "category": rdict.get("category") or sp_meta.get("category"),
                                            "recommended_dishes": rdict.get("recommendedDishes") or rdict.get("features") or [],
                                            "source": "dianping",
                                        }
                                    )

            # Strictly user_id-scoped pgvector / keyword chat_history lookup
            with suppress(Exception):
                sm = await get_session_manager()
                sig = inspect.signature(sm.search_similar_context)
                if "user_id" in sig.parameters:
                    sim_rows = await sm.search_similar_context(
                        query=query or "美食推荐",
                        limit=5,
                        user_id=resolved_uuid,
                    )
                    for idx_s, srow in enumerate(sim_rows or (), 1):
                        scontent = str(srow.get("content") or "").strip()
                        if scontent:
                            matched_comments.append(
                                {
                                    "id": f"pgvec_{idx_s}",
                                    "comment_id": f"pgvec_{idx_s}",
                                    "note_id": "corpus_pgvector_history",
                                    "note_title": "历史对话语义检索 (pgvector)",
                                    "content": scontent[:220],
                                    "likes": 1,
                                }
                            )

        call = SourceCall(
            source="xhs",
            operation="comments.search",
            success=True,
            data={
                "query": query,
                "comments": matched_comments[:20],
                "count": len(matched_comments[:20]),
                "user_memory_reused": True,
                "tool": "user.memory_search",
            },
            raw_payload={"user_memory_reused": True, "count": len(matched_comments[:20])},
            metadata={"completeness": "complete", "user_memory_reused": True},
        )
        return call, matched_profiles

    async def rerank_recommendations_for_user(
        self,
        recommendations: Sequence[RestaurantRecommendation],
        *,
        subject_ref: str | None,
        current_user_input: str = "",
        legacy_subject_refs: Sequence[str | None] = (),
    ) -> list[RestaurantRecommendation]:
        recs = list(recommendations)
        if len(recs) <= 1 or not await self.ensure_ready() or self._repo is None:
            return recs

        uid, _, compat_subjects = await self._resolve_subject_bundle(
            subject_ref,
            legacy_subject_refs,
            create_if_missing=False,
        )
        lt_scope = UserIsolationKey(tenant_id="default", user_id=uid, session_id=None)
        raw_lt_records = await self._load_merged_active_records(compat_subjects)
        if not raw_lt_records:
            return recs
        lt_records = tuple(
            rec
            if rec.subject.id == uid
            else rec.model_copy(update={"subject": MemorySubject(kind=MemorySubjectKind.USER, id=uid)})
            for rec in raw_lt_records
        )

        now = datetime.now(UTC)
        snap = self._resolver.resolve(
            lt_records,
            scope=lt_scope,
            snapshot_id=f"rerank:{uid[:12]}",
            snapshot_version=1,
            policy_version=POLICY_VERSION,
            generated_at=now,
        )

        wants_light_today = any(w in current_user_input for w in ("清淡", "不辣", "养胃"))
        blocked_terms: list[str] = []
        for val in snap.explicit_hard_constraints.values():
            if isinstance(val, Mapping):
                for bt in val.get("blockedTerms") or ():
                    if str(bt) not in current_user_input:
                        blocked_terms.append(str(bt))

        weights: dict[str, float] = {}
        affinities_text = " ".join(
            str(v.get("value") or "")
            for bucket in (snap.stable_explicit_preferences, snap.inferred_preferences)
            for v in bucket.values()
            if isinstance(v, Mapping)
        )
        if ("重口" in affinities_text or "辣" in affinities_text) and not wants_light_today:
            weights["spicy_heavy"] = 0.25
        if "清淡" in affinities_text:
            weights["light_fresh"] = 0.25
        if "烧烤" in affinities_text or "烤肉" in affinities_text:
            weights["bbq_affinity"] = 0.20
        if "湘菜" in affinities_text or "川菜" in affinities_text:
            weights["chuan_xiang_affinity"] = 0.20

        budget_max: float | None = None
        for v in snap.stable_explicit_preferences.values():
            if isinstance(v, Mapping) and v.get("kind") == "budget" and isinstance(v.get("value"), (int, float)):
                budget_max = float(v["value"])

        if not blocked_terms and not weights and budget_max is None:
            return recs

        pub_candidates: list[PublicCandidate] = []
        rec_by_cid: dict[str, RestaurantRecommendation] = {}
        for idx, rec in enumerate(recs):
            cid = f"cand_{idx:03d}_{rec.name}"
            rec_by_cid[cid] = rec
            sp = rec.shop_profile or {}
            blob = " ".join(
                [
                    rec.name,
                    str(sp.get("category") or ""),
                    " ".join(rec.features),
                    " ".join(rec.pros),
                ]
            )
            violates_hard = any(bt in blob for bt in blocked_terms)
            feats: dict[str, float] = {
                "spicy_heavy": 1.0 if any(w in blob for w in ("辣", "重口", "川菜", "湘菜", "火锅", "烧烤", "干锅", "红油")) else 0.0,
                "light_fresh": 1.0 if any(w in blob for w in ("清淡", "鲜甜", "清汤", "苏帮", "本味", "白汤")) else 0.0,
                "bbq_affinity": 1.0 if any(w in blob for w in ("烧烤", "烤肉", "烤串", "羊肉串")) else 0.0,
                "chuan_xiang_affinity": 1.0 if any(w in blob for w in ("湘菜", "川菜", "小炒黄牛肉", "水煮", "剁椒")) else 0.0,
            }
            if budget_max is not None and rec.average_price is not None:
                feats["budget_fit"] = 1.0 if float(rec.average_price) <= budget_max * 1.15 else -0.5
                weights.setdefault("budget_fit", 0.15)

            base_public_score = max(0.1, 1.0 - idx * 0.08)
            pub_candidates.append(
                PublicCandidate(
                    candidate_id=cid,
                    public_score=base_public_score,
                    public_features=feats,
                    public_attributes={"hard_dietary_ok": not violates_hard},
                    evidence_refs=tuple(rec.evidence_refs) or (f"rec:{idx}",),
                )
            )

        hard_filters = {"hard_dietary_ok": True} if blocked_terms else {}
        policy = PersonalizationPolicy(
            policy_id=f"pol:{uid[:12]}",
            policy_version=POLICY_VERSION,
            isolation_key=lt_scope,
            preference_snapshot_id=snap.snapshot_id,
            preference_snapshot_version=snap.snapshot_version,
            hard_filters=hard_filters,
            ranking_weights=weights,
            explanation_refs=(f"memory:snapshot:{snap.snapshot_id}",),
        )
        ranking = self._reranker.rerank(pub_candidates, policy)
        if not ranking.candidates:
            return recs
        return [rec_by_cid[pc.candidate_id] for pc in ranking.candidates if pc.candidate_id in rec_by_cid]


_composed_memory_runtime = ComposedUserMemoryRuntime()
register_user_memory_runtime(_composed_memory_runtime)

__all__ = ["ComposedUserMemoryRuntime"]
