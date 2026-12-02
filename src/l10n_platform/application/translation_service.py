import json
import re
import time
from functools import partial

from sqlalchemy import select, text

from l10n_platform.application.config_service import effective_config, translation_locale
from l10n_platform.builtin_resources import resource_path
from l10n_platform.domain.config import TranslationConfig, digest
from l10n_platform.domain.errors import DomainError
from l10n_platform.network.client import NetworkClient
from l10n_platform.network.resolver import freeze_route, profile_revision
from l10n_platform.policies import LOCALE_PATTERN, LOCALIZATION, T3
from l10n_platform.storage.models import (
    CatalogSnapshot,
    GlossaryRevision,
    Occurrence,
    Project,
    SourceUnit,
    Translation,
    TranslationHead,
    TranslationJob,
    TranslationProvenance,
)
from l10n_platform.storage.transactions import write_transaction
from l10n_platform.translation import catalog_builder, memory, planner, selector
from l10n_platform.translation.executor import (
    Executor,
    JobContext,
    QualityBlocked,
    ResourceExhausted,
)
from l10n_platform.translation.prompts import load_prompt
from l10n_platform.translation.token_estimator import estimate_tokens
from l10n_platform.translation.validator import VALIDATION_REVISION
from l10n_platform.translation.writer import emit_json_catalog


class TranslationService:
    def __init__(self, sessions, vault, settings, *, network_factory=None):
        self.sessions, self.vault, self.settings = sessions, vault, settings
        self.executor = Executor(
            sessions,
            vault,
            network_factory or partial(NetworkClient, settings=settings),
            settings=settings,
        )

    def prepare(self, project_id, units, extractor_revision, source_lock_id=None, *, guard=None):
        with write_transaction(self.sessions) as db:
            if guard is not None:
                guard(db)
            if db.get(Project, project_id) is None:
                raise DomainError("NOT_FOUND", 404, "项目不存在")
            return catalog_builder.build(db, project_id, units, extractor_revision, source_lock_id)

    def glossary(self, project_id=None, locale=LOCALIZATION.default_locale):
        if project_id:
            with self.sessions() as db:
                row = db.scalar(
                    select(GlossaryRevision)
                    .where(GlossaryRevision.project_id == project_id)
                    .order_by(GlossaryRevision.revision.desc())
                )
                if row:
                    return f"glossary:{row.id}", row.entries
        revision = f"{locale}.v1"
        path = resource_path(f"builtin/glossaries/{revision}.json")
        if path.is_file():
            entries = json.loads(path.read_text(encoding="utf-8"))
            return revision, entries
        return revision, []

    def snapshot_for_provider(self, project_id, provider):
        with self.sessions() as db:
            if provider.network_profile_ref:
                profile, row = profile_revision(db, provider.network_profile_ref)
                return {
                    "mode": "proxy_required",
                    "profiles": [{"id": profile.id, "revision": row.revision}],
                }
            effective = effective_config(db, project_id)["network"]
            if not effective["content"]:
                raise DomainError("CONFIG_BLOCKED", 409, "请先保存模型 API 的网络出口策略")
            return freeze_route(db, effective["content"], "models")

    def _snapshot(self, db, project_id, snapshot_id=None):
        if snapshot_id:
            row = db.get(CatalogSnapshot, snapshot_id)
            if row is None or row.project_id != project_id:
                raise DomainError("NOT_FOUND", 404, "提取目录不存在")
            return row
        row = db.scalar(
            select(CatalogSnapshot)
            .where(CatalogSnapshot.project_id == project_id)
            .order_by(text("catalog_snapshots.rowid DESC"))
            .limit(1)
        )
        if row is None:
            raise DomainError("SOURCE_INVALID", 409, "没有可用的提取目录")
        return row

    def _config(self, project_id):
        with self.sessions() as db:
            effective = effective_config(db, project_id)["translation"]
            project = db.get(Project, project_id)
            locale = translation_locale(project, effective)
        return {
            **TranslationConfig().model_dump(),
            **(effective["content"] or {}),
            "locale": locale,
        }

    def translate(
        self,
        project_id,
        pool_id,
        locale=None,
        unit_ids=None,
        glossary_revision=None,
        glossary_entries=None,
        snapshot_id=None,
        run_id=None,
        guard=None,
        capture_accepted=False,
    ):
        config = self._config(project_id)
        locale = _validated_locale(locale if locale is not None else config["locale"])
        prompt = load_prompt(locale, directory=self.settings.translation_prompts_dir)
        terms = [entry.get("term") for entry in (glossary_entries or []) if entry.get("term")]
        if glossary_revision is None:
            glossary_revision, builtin = self.glossary(project_id, locale)
            if glossary_entries is None:
                glossary_entries = builtin
                terms = [entry.get("term") for entry in builtin if entry.get("term")]
        with self.sessions() as db:
            if db.get(Project, project_id) is None:
                raise DomainError("NOT_FOUND", 404, "项目不存在")
            snapshot_id = self._snapshot(db, project_id, snapshot_id).id
            in_snapshot = set(
                db.scalars(
                    select(Occurrence.unit_id).where(
                        Occurrence.project_id == project_id,
                        Occurrence.snapshot_id == snapshot_id,
                    )
                )
            )
            if unit_ids is None:
                unit_ids = sorted(in_snapshot)
            elif not set(unit_ids) <= in_snapshot:
                raise DomainError("SOURCE_INVALID", 409, "待翻译文本不属于当前提取目录")
            reused, missing = memory.resolve(
                db, project_id, unit_ids, locale, glossary_revision, terms
            )
            reuse_stats = {}
            if run_id is not None:
                own_units = set(
                    db.scalars(
                        select(TranslationHead.unit_id)
                        .join(
                            TranslationProvenance,
                            (TranslationProvenance.project_id == project_id)
                            & (
                                TranslationProvenance.translation_id
                                == TranslationHead.translation_id
                            ),
                        )
                        .join(TranslationJob, TranslationJob.id == TranslationProvenance.request_id)
                        .where(
                            TranslationHead.project_id == project_id,
                            TranslationHead.locale == locale,
                            TranslationJob.project_id == project_id,
                            TranslationJob.run_id == run_id,
                        )
                    )
                )
                saved = reused.keys() - own_units
                sources = (
                    db.scalars(
                        select(SourceUnit.source_text).where(
                            SourceUnit.project_id == project_id, SourceUnit.id.in_(saved)
                        )
                    )
                    if saved
                    else ()
                )
                reuse_stats = {
                    "reuse_units": len(saved),
                    "estimated_saved_input_tokens": sum(
                        estimate_tokens(source, settings=self.settings) for source in sources
                    ),
                    "estimated_saved_output_tokens": sum(
                        estimate_tokens(reused[k], settings=self.settings) for k in saved
                    ),
                }
            pool, revision = selector.pool_revision(db, pool_id)
            if pool.project_id not in (None, project_id):
                raise DomainError("CONFIG_INVALID", 422, "资源池不属于此项目")
            units = planner.plan(db, project_id, missing)
            revision_number = revision.revision

        def accepted_inputs(texts):
            if not capture_accepted:
                return {}
            return {
                "accepted_inputs": {
                    "snapshot_id": snapshot_id,
                    "locale": locale,
                    "policy": {
                        "glossary": glossary_revision,
                        "validator": VALIDATION_REVISION,
                        "prompt": prompt.version,
                        "pool": pool_id,
                        "pool_revision": revision_number,
                    },
                    "texts": texts,
                }
            }

        if not missing:
            return {
                "state": "NO_CHANGE",
                "reused": len(reused),
                "translated": 0,
                "rejected": {},
                "job_id": None,
                "rounds": 0,
                "snapshot_id": snapshot_id,
                **accepted_inputs(reused),
                **reuse_stats,
            }
        request_hash = digest(
            {
                "project": project_id,
                "run": run_id,
                "locale": locale,
                "pool": pool_id,
                "revision": revision_number,
                "glossary": glossary_revision,
                "units": sorted(missing),
                "prompt": prompt.version,
                "validator": VALIDATION_REVISION,
            }
        )
        now = int(time.time())
        with write_transaction(self.sessions) as db:
            if guard is not None:
                guard(db)
            job = db.scalar(
                select(TranslationJob).where(
                    TranslationJob.project_id == project_id,
                    TranslationJob.request_hash == request_hash,
                )
            )
            if job is None:
                job = TranslationJob(
                    project_id=project_id,
                    run_id=run_id,
                    unit_set_digest=digest(sorted(missing)),
                    request_hash=request_hash,
                    state="RUNNING",
                    locale=locale,
                    created_at=now,
                    updated_at=now,
                )
                db.add(job)
                db.flush()
            else:
                job.state, job.updated_at = "RUNNING", now
                job.retry_epoch += 1
                if run_id is not None:
                    job.run_id = run_id
            job_id = job.id
        ctx = JobContext(
            project_id=project_id,
            locale=locale,
            pool_id=pool_id,
            pool_revision=revision_number,
            glossary_revision=glossary_revision,
            glossary_entries=glossary_entries or [],
            job_id=job_id,
            prompt=prompt,
            max_items=config["max_items"],
            max_input_tokens=config["max_input_tokens"],
            max_output_tokens=config["max_output_tokens"],
            quality_attempts=config["quality_attempts"],
            concurrency=config["concurrency"],
        )
        try:
            outcome = self.executor.run(
                ctx,
                units,
                lambda provider: self.snapshot_for_provider(project_id, provider),
                guard=guard,
            )
        except ResourceExhausted as error:
            self._finish(job_id, "WAITING_RESOURCE", guard)
            return {
                "state": "WAITING_RESOURCE",
                "reused": len(reused),
                "translated": 0,
                "rejected": {},
                "job_id": job_id,
                "rounds": 0,
                "retry_after": error.retry_after,
                "reason": error.reason,
                "snapshot_id": snapshot_id,
            }
        except QualityBlocked as error:
            self._finish(job_id, "QUALITY_BLOCKED", guard)
            return {
                "state": "QUALITY_BLOCKED",
                "reused": len(reused),
                "translated": 0,
                "rejected": error.rejected,
                "job_id": job_id,
                "rounds": error.rounds,
                "snapshot_id": snapshot_id,
            }
        except DomainError as error:
            self._finish(
                job_id,
                "CONFIG_BLOCKED"
                if error.code in {"CONFIG_BLOCKED", "CAPABILITY_MISSING", "CONFIG_INVALID"}
                else "FAILED",
                guard,
            )
            raise
        except Exception:
            self._finish(job_id, "FAILED", guard)
            raise
        self._finish(job_id, "SUCCEEDED", guard)
        captured = (
            accepted_inputs({**reused, **outcome.concurrent_texts, **outcome.translated})
            if capture_accepted
            else {}
        )
        return {
            "state": "SUCCEEDED",
            "reused": len(reused),
            "translated": len(outcome.translated),
            "concurrent_satisfied": len(outcome.concurrent_texts),
            "rejected": outcome.rejected,
            "job_id": job_id,
            "rounds": outcome.rounds,
            "snapshot_id": snapshot_id,
            **captured,
            **reuse_stats,
        }

    def _finish(self, job_id, state, guard=None):
        with write_transaction(self.sessions) as db:
            if guard is not None:
                try:
                    guard(db)
                except DomainError:
                    return
            job = db.get(TranslationJob, job_id)
            if job:
                job.state, job.updated_at = state, int(time.time())

    def freeze_candidate_catalogs(
        self, db, project_id, snapshot_id, source_sha, locale, accepted, *, allowed_paths=None
    ):
        from l10n_platform.application.candidate_commit import CATALOGS

        snapshot = self._snapshot(db, project_id, snapshot_id)
        if snapshot.source_lock_id != source_sha or (allowed_paths is None and locale != T3.locale):
            raise DomainError("SOURCE_CONFLICT", 409, "译文快照与本轮发行锁不匹配")
        if (
            not accepted
            or accepted.get("snapshot_id") != snapshot_id
            or accepted.get("locale") != locale
        ):
            raise DomainError("QUALITY_BLOCKED", 409, "缺少本轮已验收的译文集合")
        texts = accepted["texts"]
        rows = db.execute(
            select(Occurrence.path, Occurrence.runtime_key, Occurrence.unit_id).where(
                Occurrence.project_id == project_id, Occurrence.snapshot_id == snapshot_id
            )
        )
        catalogs = {}
        seen_units = set()
        for path, key, unit_id in rows:
            seen_units.add(unit_id)
            translated = texts.get(unit_id)
            if path not in (CATALOGS if allowed_paths is None else allowed_paths):
                raise DomainError("SOURCE_INVALID", 409, "发行目录不在适配器允许范围内")
            if not isinstance(translated, str) or not translated.strip():
                raise DomainError("QUALITY_BLOCKED", 409, "发行快照还有未验收的译文")
            previous = catalogs.setdefault(path, {}).setdefault(key, translated)
            if previous != translated:
                raise DomainError("SOURCE_CONFLICT", 409, "同一目录的运行时 key 对应不同译文")
        if not catalogs or seen_units != texts.keys():
            raise DomainError("QUALITY_BLOCKED", 409, "已验收译文集合与发行快照不一致")
        return catalogs

    def write_files(self, project_id, platform, locale=None, snapshot_id=None, *, guard=None):
        locale = _validated_locale(
            locale if locale is not None else self._config(project_id)["locale"]
        )
        with self.sessions() as db:
            snapshot_id = self._snapshot(db, project_id, snapshot_id).id
            rows = db.execute(
                select(Occurrence.runtime_key, Translation.text)
                .join(
                    TranslationHead,
                    (TranslationHead.project_id == Occurrence.project_id)
                    & (TranslationHead.unit_id == Occurrence.unit_id)
                    & (TranslationHead.locale == locale),
                )
                .join(
                    Translation,
                    (Translation.project_id == TranslationHead.project_id)
                    & (Translation.unit_id == TranslationHead.unit_id)
                    & (Translation.locale == TranslationHead.locale)
                    & (Translation.id == TranslationHead.translation_id),
                )
                .where(
                    Occurrence.project_id == project_id,
                    Occurrence.snapshot_id == snapshot_id,
                    Occurrence.platform == platform,
                )
            ).all()
        if not rows:
            raise DomainError("NOT_FOUND", 404, "没有可写回的已验收译文")
        root = self.settings.workspace_root / project_id / "generated" / platform
        # Publish under the writer's write transaction so cancellation and the
        # final file replace cannot interleave.
        with write_transaction(self.sessions) as db:
            if guard is not None:
                guard(db)
            return emit_json_catalog(root, platform, locale, rows)


def _validated_locale(locale):
    if len(locale) > 63 or not re.fullmatch(LOCALE_PATTERN, locale):
        raise DomainError("CONFIG_INVALID", 422, "目标语言无效")
    return locale
