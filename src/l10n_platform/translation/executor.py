import logging
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from dataclasses import dataclass, field
from hashlib import sha256
from threading import Event, Thread
from uuid import uuid4

from sqlalchemy.exc import IntegrityError, OperationalError

from l10n_platform.adapters.transports.base import TransportError, build_transport
from l10n_platform.domain.errors import DomainError
from l10n_platform.domain.failure import UnexpectedBatches
from l10n_platform.network.client import NetworkClient
from l10n_platform.settings import Settings
from l10n_platform.storage.models import LeaseRecord
from l10n_platform.storage.transactions import write_transaction
from l10n_platform.translation import health, memory, selector, usage
from l10n_platform.translation.batcher import batches, to_items
from l10n_platform.translation.prompts import TranslationPrompt, load_prompt, user_prompt
from l10n_platform.translation.validator import validate

logger = logging.getLogger(__name__)


class ResourceExhausted(Exception):
    def __init__(self, retry_after=None, reason="NO_AVAILABLE_RESOURCE"):
        self.retry_after = retry_after
        self.reason = reason
        super().__init__(reason)


class QualityBlocked(Exception):
    def __init__(self, rejected, rounds):
        self.rejected = rejected
        self.rounds = rounds
        super().__init__("QUALITY_BLOCKED")


@dataclass
class JobContext:
    project_id: str
    locale: str
    pool_id: str
    pool_revision: int
    glossary_revision: str
    glossary_entries: list
    max_items: int
    max_input_tokens: int
    max_output_tokens: int
    quality_attempts: int
    concurrency: int
    job_id: str
    prompt: TranslationPrompt | None = None


@dataclass
class Outcome:
    translated: dict = field(default_factory=dict)
    rejected: dict = field(default_factory=dict)
    rounds: int = 0
    concurrent_texts: dict = field(default_factory=dict)


class Executor:
    def __init__(self, sessions, vault, network_factory=NetworkClient, *, settings=None):
        self.sessions, self.vault, self.network_factory = sessions, vault, network_factory
        self.settings = settings if settings is not None else Settings()

    def _candidates(self, ctx):
        with self.sessions() as db:
            return selector.candidates(db, ctx.pool_id, ctx.pool_revision)

    def _secret(self, candidate):
        with self.sessions() as db:
            return self.vault.resolve(
                db,
                candidate.credential.vault_secret_id,
                purpose="translation",
                target=candidate.credential.id,
            )["api_key"]

    def _failure(self, ctx, candidate, kind, retry_after=None, *, event_id=None, reported=None):
        now = int(time.time())
        with write_transaction(self.sessions) as db:
            if event_id is not None:
                usage.finish_usage(db, event_id, reported or {})
            usage.record_attempt(
                db,
                project_id=ctx.project_id,
                job_id=ctx.job_id,
                candidate=candidate,
                state="FAILED",
                error_class=kind,
                usage=reported,
            )
            if kind == "QUOTA":
                health.mark(
                    db,
                    health.quota_key(candidate.account.quota_group),
                    "quota",
                    candidate.account.quota_group,
                    "ISOLATED",
                    kind,
                    now + self.settings.model_quota_isolation_seconds,
                )
            elif kind == "AUTH":
                health.mark(
                    db,
                    health.credential_key(candidate.credential.id),
                    "credential",
                    candidate.credential.id,
                    "ISOLATED",
                    kind,
                    now + self.settings.model_auth_isolation_seconds,
                )
            else:
                cooldown = retry_after or (
                    self.settings.model_rate_limit_cooldown_seconds
                    if kind == "RATE_LIMIT"
                    else self.settings.model_error_cooldown_seconds
                )
                health.mark(
                    db,
                    health.provider_key(candidate.provider.id),
                    "provider",
                    candidate.provider.id,
                    "COOLDOWN",
                    kind,
                    now + cooldown,
                )

    def _reserve_quota(self, db, group, project_id, owner, timeout):
        now = int(time.time())
        prefix = f"model-slot:{sha256(group.encode()).hexdigest()}:"
        keys = []
        capacities = [("", self.settings.model_quota_group_concurrency)]
        if self.settings.model_project_concurrency:
            capacities.append((f"{project_id}:", self.settings.model_project_concurrency))
        for scope, capacity in capacities:
            for index in range(capacity):
                key = f"{prefix}{scope}{index}"
                slot = db.get(LeaseRecord, key)
                if slot is None or slot.expires_at <= now:
                    keys.append(key)
                    break
            else:
                return []
        for key in keys:
            db.merge(
                LeaseRecord(
                    resource_key=key,
                    owner=owner,
                    token=1,
                    expires_at=now + timeout + self.settings.model_lease_grace_seconds,
                )
            )
        return keys

    def _release_quota(self, keys, owner):
        with write_transaction(self.sessions) as db:
            for key in keys:
                slot = db.get(LeaseRecord, key)
                if slot is not None and slot.owner == owner:
                    db.delete(slot)

    def _renew_quota(self, keys, owner, ttl):
        with write_transaction(self.sessions) as db:
            now = int(time.time())
            slots = [db.get(LeaseRecord, key) for key in keys]
            if any(slot is None or slot.owner != owner or slot.expires_at <= now for slot in slots):
                return False
            for slot in slots:
                slot.expires_at = now + ttl
            return True

    @contextmanager
    def _hold_quota(self, keys, owner, ttl):
        stop, lease_lost = Event(), Event()
        interval = max(1, ttl // self.settings.model_lease_heartbeat_divisor)

        def renew():
            delay = interval
            while not stop.wait(delay):
                try:
                    if not self._renew_quota(keys, owner, ttl):
                        lease_lost.set()
                        logger.warning("Model quota lease expired while request was in flight")
                        return
                    delay = interval
                except OperationalError:
                    delay = self.settings.model_lease_retry_delay_seconds

        heartbeat = Thread(target=renew, daemon=True)
        heartbeat.start()
        try:
            yield lease_lost
        finally:
            stop.set()
            heartbeat.join()
            self._release_quota(keys, owner)

    def _call_batch(self, ctx, batch, snapshot_for_provider, guard=None):
        items = to_items(batch)
        prompt = user_prompt(
            [item.model_dump() for item in items], ctx.glossary_entries, template=ctx.prompt.user
        )
        last_retry = wait_deadline = None
        attempted = set()
        retry_after_slot = self.settings.model_saturated_retry_after_seconds
        lost_slot = False
        while True:
            # Guard the wait even if every candidate becomes unavailable during a poll interval.
            if wait_deadline is not None:
                if guard is not None:
                    with self.sessions() as db:
                        guard(db)
                if time.monotonic() >= wait_deadline:
                    raise ResourceExhausted(last_retry or retry_after_slot)
            saturated = False
            for candidate in self._candidates(ctx):
                identity = (candidate.model.id, candidate.credential.id)
                if identity in attempted:
                    continue
                # Quota isolation covers the shared group, so re-check before every attempt.
                with self.sessions() as db:
                    if not health.available(db, candidate.health_keys):
                        continue
                try:
                    secret = self._secret(candidate)
                except DomainError:
                    attempted.add(identity)
                    self._failure(ctx, candidate, "AUTH")
                    continue
                network = self.network_factory(
                    self.sessions, self.vault, snapshot_for_provider(candidate.provider)
                )
                timeout = candidate.provider.timeout_seconds
                transport = build_transport(
                    network,
                    candidate.provider,
                    candidate.model,
                    timeout,
                    max_output=min(ctx.max_output_tokens, candidate.model.max_output_tokens),
                    settings=self.settings,
                    system_prompt=ctx.prompt.system,
                )
                owner = str(uuid4())
                with write_transaction(self.sessions) as db:
                    if guard is not None:
                        guard(db)
                    if not health.available(db, candidate.health_keys):
                        continue
                    now = time.monotonic()
                    if wait_deadline is not None and now >= wait_deadline:
                        raise ResourceExhausted(last_retry or retry_after_slot)
                    # Give each request its own budget once it is about to acquire quota.
                    deadline = now + timeout
                    slots = self._reserve_quota(
                        db, candidate.account.quota_group, ctx.project_id, owner, timeout
                    )
                    if not slots:
                        saturated = True
                        if wait_deadline is None:
                            wait_deadline = now + self.settings.model_slot_wait_timeout_seconds
                        continue
                    event_id = usage.begin_usage(
                        db, project_id=ctx.project_id, job_id=ctx.job_id, candidate=candidate
                    )
                attempted.add(identity)
                ttl = timeout + self.settings.model_lease_grace_seconds
                with self._hold_quota(slots, owner, ttl) as lost:
                    try:
                        payload, usage_info, external_id = transport.translate(
                            secret, prompt, quota=(deadline, lost)
                        )
                    except TransportError as error:
                        last_retry = error.retry_after
                        self._failure(
                            ctx,
                            candidate,
                            error.kind,
                            error.retry_after,
                            event_id=event_id,
                            reported=error.usage,
                        )
                        continue
                    except DomainError as error:
                        if error.code == "MODEL_SLOT_LOST":
                            lost_slot = True
                            continue
                        self._failure(ctx, candidate, "NETWORK", event_id=event_id)
                        continue
                    with write_transaction(self.sessions) as db:
                        usage.record_attempt(
                            db,
                            project_id=ctx.project_id,
                            job_id=ctx.job_id,
                            candidate=candidate,
                            state="SUCCEEDED",
                            usage=usage_info,
                            external_request_id=external_id,
                        )
                        usage.finish_usage(db, event_id, usage_info)
                        health.clear(db, candidate.health_keys)
                    accepted, rejected = validate(items, payload)
                    return accepted, rejected, candidate
            if not saturated:
                raise ResourceExhausted(last_retry or (retry_after_slot if lost_slot else None))
            remaining = wait_deadline - time.monotonic()
            if remaining > 0:
                time.sleep(min(self.settings.model_slot_poll_interval_seconds, remaining))

    def _heads(self, ctx, unit_ids):
        with self.sessions() as db:
            return {
                unit_id: memory.head_version(db, ctx.project_id, unit_id, ctx.locale)
                for unit_id in unit_ids
            }

    def _persist(self, ctx, accepted, candidate, expected, guard=None):
        persisted, conflicts = {}, []
        with write_transaction(self.sessions) as db:
            if guard is not None:
                guard(db)
            for unit_id, text in accepted.items():
                try:
                    with db.begin_nested():
                        memory.append_and_promote(
                            db,
                            ctx.project_id,
                            unit_id,
                            ctx.locale,
                            text,
                            origin="model",
                            glossary_revision=ctx.glossary_revision,
                            model_ref=f"{candidate.provider.id}/{candidate.model.api_model_id}",
                            request_id=ctx.job_id,
                            expected_head=expected.get(unit_id, 0),
                        )
                    persisted[unit_id] = text
                except DomainError as exc:
                    if exc.code != "PRECONDITION_FAILED":
                        raise
                    conflicts.append(unit_id)
                except IntegrityError:
                    conflicts.append(unit_id)
        return persisted, conflicts

    def _satisfied(self, ctx, unit_ids):
        terms = [entry.get("term") for entry in ctx.glossary_entries if entry.get("term")]
        with self.sessions() as db:
            reused, _ = memory.resolve(
                db, ctx.project_id, unit_ids, ctx.locale, ctx.glossary_revision, terms
            )
        return reused

    def _process_batch(self, ctx, batch_units, snapshot_for_provider, expected, guard=None):
        accepted, rejected, candidate = self._call_batch(
            ctx, batch_units, snapshot_for_provider, guard
        )
        persisted, conflicts = {}, []
        if accepted:
            persisted, conflicts = self._persist(ctx, accepted, candidate, expected, guard)
        return persisted, rejected, conflicts

    def run(self, ctx, units, snapshot_for_provider, guard=None):
        if ctx.prompt is None:
            ctx.prompt = load_prompt(ctx.locale, directory=self.settings.translation_prompts_dir)
        pending = {unit.id: unit for unit in units}
        outcome = Outcome()
        for round_index in range(1, ctx.quality_attempts + 1):
            if not pending:
                break
            outcome.rounds = round_index
            ordered = sorted(
                pending.values(), key=lambda row: (row.semantic_context, row.source_digest, row.id)
            )
            available = self._candidates(ctx)
            if not available:
                raise ResourceExhausted(reason="NO_AVAILABLE_RESOURCE")
            plan = batches(
                ordered,
                max_items=ctx.max_items,
                max_input_tokens=ctx.max_input_tokens,
                max_output_tokens=ctx.max_output_tokens,
                model_context=min(item.model.context_tokens for item in available),
                model_output=min(item.model.max_output_tokens for item in available),
                settings=self.settings,
                prompt=ctx.prompt,
            )
            expected = self._heads(ctx, pending)
            work = [
                (
                    [pending[item.id] for item in batch],
                    {item.id: expected[item.id] for item in batch},
                )
                for batch in plan
            ]
            workers = max(1, min(ctx.concurrency, len(work)))
            results, failures = [], []
            if workers == 1:
                for index, (batch_units, batch_expected) in enumerate(work, 1):
                    try:
                        results.append(
                            self._process_batch(
                                ctx, batch_units, snapshot_for_provider, batch_expected, guard
                            )
                        )
                    except (DomainError, ResourceExhausted):
                        raise
                    except Exception as error:
                        raise UnexpectedBatches(round_index, [(index, error)]) from error
            else:
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    futures = {
                        pool.submit(
                            self._process_batch,
                            ctx,
                            batch_units,
                            snapshot_for_provider,
                            batch_expected,
                            guard,
                        ): index
                        for index, (batch_units, batch_expected) in enumerate(work, 1)
                    }
                    for future in as_completed(futures):
                        try:
                            results.append(future.result())
                        except Exception as error:
                            failures.append((futures[future], error))
                failures.sort(key=lambda failure: failure[0])
                unexpected = [
                    (index, error)
                    for index, error in failures
                    if not isinstance(error, (DomainError, ResourceExhausted))
                ]
                if unexpected:
                    raise UnexpectedBatches(round_index, unexpected) from unexpected[0][1]
                if failures:
                    raise failures[0][1]
            for persisted, rejected, conflicts in results:
                outcome.translated.update(persisted)
                for unit_id in persisted:
                    pending.pop(unit_id, None)
                    outcome.rejected.pop(unit_id, None)
                if conflicts:
                    satisfied = self._satisfied(ctx, conflicts)
                    for unit_id in conflicts:
                        if unit_id in satisfied:
                            pending.pop(unit_id, None)
                            outcome.rejected.pop(unit_id, None)
                            outcome.concurrent_texts[unit_id] = satisfied[unit_id]
                        else:
                            outcome.rejected[unit_id] = ["CONCURRENT_CONFLICT"]
                outcome.rejected.update(rejected)
        if pending:
            raise QualityBlocked(
                {uid: outcome.rejected.get(uid, ["UNRESOLVED"]) for uid in pending}, outcome.rounds
            )
        return outcome
