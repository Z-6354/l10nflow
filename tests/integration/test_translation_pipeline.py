import json
import time
from hashlib import sha256
from threading import Barrier, Event, Lock

import httpx
import pytest
from m2_fixtures import PREFIX, unit
from sqlalchemy import func, select

from l10n_platform.domain.errors import DomainError
from l10n_platform.storage.models import (
    CallAttempt,
    LeaseRecord,
    SourceUnit,
    TranslationHead,
    TranslationJob,
    UsageEvent,
    VaultSecret,
)
from l10n_platform.storage.transactions import write_transaction
from l10n_platform.translation.writer import emit_json_catalog


def units():
    return [
        unit("Settings", "navigation", "settings"),
        unit("Workspace", "navigation", "workspace"),
        unit("Hello {name}", "greeting", "greeting"),
    ]


def unit_id(app, project_id, source):
    with app.state.sessions() as db:
        return db.scalar(
            select(SourceUnit.id).where(
                SourceUnit.project_id == project_id, SourceUnit.source_text == source
            )
        )


@pytest.mark.parametrize("reports_usage", [False, True])
def test_quota_group_failover_and_zero_retranslation(app, m2, monkeypatch, reports_usage):
    original = m2["fake"].handle

    def handle(request):
        response = original(request)
        if reports_usage and response.status_code == 402:
            return httpx.Response(
                402,
                json={
                    **response.json(),
                    "usage": {"prompt_tokens": 3, "completion_tokens": 1},
                },
            )
        return response

    monkeypatch.setattr(m2["fake"], "handle", handle)
    service = app.state.translation_service
    pid = m2["project_id"]
    prepared = service.prepare(pid, units(), "fixture-extractor-1")
    assert len(prepared["unit_ids"]) == 3
    outcome = service.translate(pid, m2["pool"]["id"])
    assert outcome["state"] == "SUCCEEDED", outcome
    assert outcome["translated"] == 3
    assert len(m2["fake"].calls) == 2
    assert m2["fake"].calls[0].endswith("quota-key-123")
    assert m2["fake"].calls[1].endswith("good-key-1234")
    assert not any(call.endswith("same-group-key-1") for call in m2["fake"].calls)
    health = m2["admin"].get(f"{PREFIX}/resource-health").json()["data"]
    assert any(row["scope_type"] == "quota" and row["state"] == "ISOLATED" for row in health)
    with app.state.sessions() as db:
        events = db.scalars(select(UsageEvent)).all()
        assert len(events) == 2
        assert sorted((e.usage_status, e.input_tokens, e.output_tokens) for e in events) == (
            [("REAL", 3, 1), ("REAL", 10, 5)]
            if reports_usage
            else [("REAL", 10, 5), ("UNKNOWN", 0, 0)]
        )
        failed = db.scalar(select(CallAttempt).where(CallAttempt.state == "FAILED"))
        assert failed.error_class == "QUOTA"
        assert failed.usage["status"] == ("REAL" if reports_usage else "UNKNOWN")
        assert db.scalar(select(func.count()).select_from(CallAttempt)) == 2
        assert db.scalar(select(func.count()).select_from(TranslationHead)) == 3
    calls = len(m2["fake"].calls)
    again = service.translate(pid, m2["pool"]["id"])
    assert again["state"] == "NO_CHANGE"
    assert again["reused"] == 3 and again["translated"] == 0
    assert len(m2["fake"].calls) == calls


def test_single_item_failure_retries_only_failed_item(app, m2):
    service = app.state.translation_service
    pid = m2["project_id"]
    service.prepare(pid, units(), "fixture-extractor-1")
    missing = unit_id(app, pid, "Workspace")
    m2["fake"].missing_once = {missing}
    outcome = service.translate(pid, m2["pool"]["id"])
    assert outcome["state"] == "SUCCEEDED", outcome
    assert outcome["rounds"] == 2 and outcome["translated"] == 3
    assert missing not in outcome["rejected"]
    assert len(m2["fake"].calls) == 3  # quota fail, round 1 success, round 2 retry
    with app.state.sessions() as db:
        events = db.scalars(select(UsageEvent)).all()
        assert len({row.request_id for row in events}) == len(events) == 3
        assert sorted(row.usage_status for row in events) == ["REAL", "REAL", "UNKNOWN"]
    with app.state.sessions() as db:
        assert db.scalar(select(func.count()).select_from(TranslationHead)) == 3


def test_invalid_placeholder_is_quality_blocked_without_partial_overwrite(app, m2):
    service = app.state.translation_service
    pid = m2["project_id"]
    service.prepare(pid, units(), "fixture-extractor-1")
    bad = unit_id(app, pid, "Hello {name}")
    m2["fake"].invalid_always = {bad}
    outcome = service.translate(pid, m2["pool"]["id"])
    assert outcome["state"] == "QUALITY_BLOCKED", outcome
    assert outcome["rounds"] == 3
    assert "PLACEHOLDER_MISMATCH" in outcome["rejected"][bad]
    with app.state.sessions() as db:
        heads = db.scalar(select(func.count()).select_from(TranslationHead))
        assert heads == 2
        assert (
            db.scalar(select(TranslationHead.translation_id).where(TranslationHead.unit_id == bad))
            is None
        )


def test_credentials_never_echo_secret(app, m2):
    listing = m2["admin"].get(f"{PREFIX}/credentials")
    assert listing.status_code == 200
    assert "good-key-1234" not in listing.text and "quota-key-123" not in listing.text
    with app.state.sessions() as db:
        rows = list(db.scalars(select(VaultSecret)))
        assert rows
        assert all("good-key-1234" not in row.ciphertext for row in rows)


def test_provider_rejects_unknown_network_profile(app, m2):
    response = m2["admin"].post(
        f"{PREFIX}/providers",
        json={
            "name": "Bad profile",
            "protocol": "openai_chat",
            "endpoint": "https://bad.example.com/v1",
            "network_profile_ref": "missing-profile@1",
        },
    )
    assert response.status_code == 503


def test_pool_revision_is_idempotent(app, m2):
    admin = m2["admin"]
    pool = m2["pool"]
    body = {"name": pool["name"], "routes": pool["routes"]}
    first = admin.post(
        f"{PREFIX}/resource-pools/{pool['id']}/revisions",
        headers={"If-Match": '"1"', "Idempotency-Key": "pool-key"},
        json=body,
    )
    assert first.status_code == 201, first.text
    again = admin.post(
        f"{PREFIX}/resource-pools/{pool['id']}/revisions",
        headers={"If-Match": '"1"', "Idempotency-Key": "pool-key"},
        json=body,
    )
    assert again.status_code == 201
    assert again.json()["data"] == first.json()["data"]


def test_pool_rejects_account_from_other_provider(app, m2):
    admin = m2["admin"]
    other = admin.post(
        f"{PREFIX}/providers",
        json={
            "name": "Other",
            "protocol": "openai_chat",
            "endpoint": "https://other.example.com/v1",
            "network_profile_ref": m2["provider"]["network_profile_ref"],
        },
    ).json()["data"]
    account = admin.post(
        f"{PREFIX}/accounts",
        json={
            "provider_id": other["id"],
            "label": "other",
            "quota_group": "group-c",
        },
    ).json()["data"]
    response = admin.post(
        f"{PREFIX}/resource-pools",
        json={
            "name": "invalid",
            "routes": [
                {"priority": 1, "model_ref": m2["model"]["id"], "account_refs": [account["id"]]},
            ],
        },
    )
    assert response.status_code == 422


def test_write_back_is_atomic_and_conflicts_block(app, m2):
    service = app.state.translation_service
    pid = m2["project_id"]
    service.prepare(pid, units(), "fixture-extractor-1")
    assert service.translate(pid, m2["pool"]["id"])["state"] == "SUCCEEDED"
    result = service.write_files(pid, "web")
    root = app.state.settings.workspace_root / pid / "generated" / "web"
    written = json.loads((root / result["path"]).read_text(encoding="utf-8"))
    assert written["settings"] == "中文：Settings"
    assert written["greeting"] == "中文：Hello {name}"
    with pytest.raises(DomainError) as error:
        emit_json_catalog(root, "web", "zh-CN", [("same", "a"), ("same", "b")])
    assert error.value.code == "SOURCE_CONFLICT"


def test_batches_really_run_concurrently(app, m2):
    import threading

    admin = m2["admin"]
    assert (
        admin.post(
            f"{PREFIX}/configs/translation/revisions",
            headers={"If-Match": '"0"'},
            json={"schema_version": 1, "content": {"max_items": 1, "concurrency": 2}},
        ).status_code
        == 201
    )
    pool = admin.post(
        f"{PREFIX}/resource-pools",
        json={
            "name": "concurrent",
            "routes": [
                {
                    "priority": 1,
                    "model_ref": m2["model"]["id"],
                    "account_refs": [m2["account_b"]["id"]],
                },
            ],
        },
    ).json()["data"]
    m2["fake"].barrier = threading.Barrier(2, timeout=5)
    service = app.state.translation_service
    pid = m2["project_id"]
    service.prepare(
        pid, [unit("One", "nav", "one"), unit("Two", "nav", "two")], "fixture-extractor-1"
    )
    outcome = service.translate(pid, pool["id"])
    assert outcome["state"] == "SUCCEEDED", outcome
    assert m2["fake"].concurrent_hits == 2
    rows = admin.get(f"{PREFIX}/stats/usage/breakdown", params={"project_id": pid}).json()["data"]
    assert len(rows) == 1
    assert (rows[0]["calls"], rows[0]["input_tokens"], rows[0]["total_tokens"]) == (2, 20, 30)
    assert service.translate(pid, pool["id"])["state"] == "NO_CHANGE"
    assert (
        admin.get(f"{PREFIX}/stats/usage/breakdown", params={"project_id": pid}).json()["data"]
        == rows
    )


def single_account_pool(m2):
    admin = m2["admin"]
    response = admin.post(
        f"{PREFIX}/resource-pools",
        json={
            "name": "one-account",
            "routes": [
                {
                    "priority": 1,
                    "model_ref": m2["model"]["id"],
                    "account_refs": [m2["account_b"]["id"]],
                }
            ],
        },
    )
    assert response.status_code == 201, response.text
    return response.json()["data"]["id"]


def test_omitted_project_concurrency_runs_eight_batches_at_once(app, m2):
    pid = m2["project_id"]
    response = m2["admin"].post(
        f"{PREFIX}/projects/{pid}/configs/translation/revisions",
        headers={"If-Match": '"0"'},
        json={"schema_version": 1, "content": {"max_items": 1}},
    )
    assert response.status_code == 201, response.text
    assert response.json()["data"]["content"]["concurrency"] == 8
    pool_id = single_account_pool(m2)
    fake = m2["fake"]
    fake.barrier = Barrier(8, timeout=8)
    service = app.state.translation_service
    service.prepare(
        pid, [unit(f"Source {i}", "nav", f"item-{i}") for i in range(8)], "fixture-extractor-1"
    )
    outcome = service.translate(pid, pool_id)
    assert outcome["state"] == "SUCCEEDED", outcome
    assert outcome["translated"] == fake.concurrent_hits == 8


@pytest.mark.parametrize("project_limit", [8, 0])
def test_single_account_runs_eight_batches_and_queues_the_ninth(
    app, m2, monkeypatch, project_limit
):
    settings = app.state.settings
    settings.model_quota_group_concurrency = 8
    settings.model_project_concurrency = project_limit
    settings.model_slot_wait_timeout_seconds = 8
    settings.model_slot_poll_interval_seconds = 0.05
    admin = m2["admin"]
    response = admin.post(
        f"{PREFIX}/configs/translation/revisions",
        headers={"If-Match": '"0"'},
        json={"schema_version": 1, "content": {"max_items": 1, "concurrency": 9}},
    )
    assert response.status_code == 201, response.text
    pool_id = single_account_pool(m2)
    fake = m2["fake"]
    original = fake.handle
    queued, all_in_flight = Event(), Event()
    lock = Lock()
    active = peak = 0

    def handle(request):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
            if active == 8:
                all_in_flight.set()
        try:
            assert queued.wait(8), "the ninth batch did not encounter eight occupied slots"
            return original(request)
        finally:
            with lock:
                active -= 1

    def guard(db):
        if not all_in_flight.is_set():
            return
        leased = db.scalar(
            select(func.count())
            .select_from(LeaseRecord)
            .where(LeaseRecord.resource_key.startswith("model-slot:"))
        )
        if leased == (16 if project_limit else 8):
            # The guard holds the same writer lock as the reservation. Even if the model
            # calls return immediately, their leases cannot be released until it exits.
            queued.set()

    monkeypatch.setattr(fake, "handle", handle)
    service = app.state.translation_service
    pid = m2["project_id"]
    service.prepare(
        pid, [unit(f"Source {i}", "nav", f"item-{i}") for i in range(9)], "fixture-extractor-1"
    )
    outcome = service.translate(pid, pool_id, guard=guard)
    assert outcome["state"] == "SUCCEEDED", outcome
    assert outcome["translated"] == 9
    assert peak == 8
    assert len(fake.calls) == 9
    with app.state.sessions() as db:
        assert db.get(TranslationJob, outcome["job_id"]).state == "SUCCEEDED"
        assert db.scalar(select(func.count()).select_from(UsageEvent)) == 9


@pytest.mark.parametrize("cancel_in_queue", [False, True])
def test_held_model_slot_obeys_wait_budget_and_guard(app, m2, cancel_in_queue):
    settings = app.state.settings
    settings.model_quota_group_concurrency = 1
    settings.model_slot_wait_timeout_seconds = 0.4
    settings.model_slot_poll_interval_seconds = 0.05
    settings.model_saturated_retry_after_seconds = 17
    group_hash = sha256(m2["account_b"]["quota_group"].encode()).hexdigest()
    with write_transaction(app.state.sessions) as db:
        db.add(
            LeaseRecord(
                resource_key=f"model-slot:{group_hash}:0",
                owner="another-worker",
                token=1,
                expires_at=int(time.time()) + 60,
            )
        )
    pool_id = single_account_pool(m2)
    service = app.state.translation_service
    pid = m2["project_id"]
    service.prepare(pid, [unit("Source", "nav", "item")], "fixture-extractor-1")

    def guard(db):
        # Only the guard inside the wait reads through a plain Session. The existing
        # authorization checks are inside explicit write transactions.
        if cancel_in_queue and not db.connection().connection.driver_connection.in_transaction:
            raise DomainError("RUN_CANCELLED", 409, "Test run cancelled")

    if cancel_in_queue:
        with pytest.raises(DomainError) as error:
            service.translate(pid, pool_id, guard=guard)
        assert error.value.code == "RUN_CANCELLED"
    else:
        start = time.monotonic()
        result = service.translate(pid, pool_id)
        assert time.monotonic() - start >= settings.model_slot_wait_timeout_seconds
        assert (result["state"], result["retry_after"]) == ("WAITING_RESOURCE", 17)
    assert m2["fake"].calls == []
    with app.state.sessions() as db:
        assert db.scalar(select(func.count()).select_from(UsageEvent)) == 0


def test_configured_concurrency_translates_disjoint_batches(app, m2):
    admin = m2["admin"]
    response = admin.post(
        f"{PREFIX}/configs/translation/revisions",
        headers={"If-Match": '"0"'},
        json={"schema_version": 1, "content": {"max_items": 1, "concurrency": 2}},
    )
    assert response.status_code == 201, response.text
    service = app.state.translation_service
    pid = m2["project_id"]
    service.prepare(pid, units(), "fixture-extractor-1")
    outcome = service.translate(pid, m2["pool"]["id"])
    assert outcome["state"] == "SUCCEEDED", outcome
    assert outcome["translated"] == 3
    with app.state.sessions() as db:
        assert db.scalar(select(func.count()).select_from(TranslationHead)) == 3
        assert db.scalar(select(func.count()).select_from(SourceUnit)) == 3


def test_pool_from_another_project_is_rejected(app, m2):
    admin = m2["admin"]
    other = admin.post(
        f"{PREFIX}/projects",
        json={
            "name": "Other project",
            "slug": "other-project",
            "owner": "test-owner",
            "upstream_url": "https://github.com/example/other",
        },
    ).json()["data"]["project_id"]
    pool = admin.post(
        f"{PREFIX}/resource-pools",
        json={
            "name": "other pool",
            "project_id": other,
            "routes": [
                {
                    "priority": 1,
                    "model_ref": m2["model"]["id"],
                    "account_refs": [m2["account_b"]["id"]],
                }
            ],
        },
    ).json()["data"]
    service = app.state.translation_service
    service.prepare(m2["project_id"], [unit("One", "nav", "one")], "fixture-extractor-1")
    with pytest.raises(DomainError) as error:
        service.translate(m2["project_id"], pool["id"])
    assert error.value.code == "CONFIG_INVALID"


def test_transport_error_classification_is_not_blanket_403_quota():
    from l10n_platform.adapters.transports.base import classify

    assert classify(400, '{"error":{"message":"Insufficient Balance"}}') == "QUOTA"
    assert classify(403, '{"error":{"message":"quota exceeded"}}') == "QUOTA"
    assert classify(403, '{"error":{"message":"forbidden"}}') == "AUTH"
    assert classify(429, "") == "RATE_LIMIT"
    assert classify(503, "") == "SERVER"


def test_glossary_invalidation_retranslates_and_promotes_head(app, m2):
    import time

    from l10n_platform.storage.models import GlossaryRevision, Translation, TranslationHead
    from l10n_platform.storage.transactions import write_transaction

    service = app.state.translation_service
    pid = m2["project_id"]
    service.prepare(pid, [unit("Settings", "navigation", "settings")], "fixture-extractor-1")
    with write_transaction(app.state.sessions) as db:
        first = GlossaryRevision(
            project_id=pid,
            scope=pid,
            revision=1,
            digest="sha256:g1",
            entries=[{"term": "Settings", "translation": "设置"}],
            created_at=int(time.time()),
        )
        db.add(first)
        db.flush()
        first_id = first.id
    outcome = service.translate(pid, m2["pool"]["id"])
    assert outcome["state"] == "SUCCEEDED" and outcome["translated"] == 1
    with app.state.sessions() as db:
        head = db.get(
            TranslationHead,
            (
                pid,
                outcome
                and db.scalar(
                    select(TranslationHead.unit_id).where(TranslationHead.project_id == pid)
                ),
                "zh-CN",
            ),
        )
        assert head.row_version == 1
        translation = db.get(Translation, head.translation_id)
        assert translation.glossary_revision == f"glossary:{first_id}"
    with write_transaction(app.state.sessions) as db:
        second = GlossaryRevision(
            project_id=pid,
            scope=pid,
            revision=2,
            digest="sha256:g2",
            entries=[{"term": "Settings", "translation": "设定"}],
            created_at=int(time.time()),
        )
        db.add(second)
        db.flush()
        second_id = second.id
    again = service.translate(pid, m2["pool"]["id"])
    assert again["state"] == "SUCCEEDED" and again["translated"] == 1, again
    with app.state.sessions() as db:
        head = db.get(TranslationHead, (pid, head.unit_id, "zh-CN"))
        assert head.row_version == 2
        assert db.get(Translation, head.translation_id).glossary_revision == f"glossary:{second_id}"


def test_translate_and_write_use_the_same_snapshot(app, m2):
    service = app.state.translation_service
    pid = m2["project_id"]
    first = service.prepare(pid, [unit("Settings", "nav", "settings")], "extractor-1")
    assert service.translate(pid, m2["pool"]["id"])["state"] == "SUCCEEDED"
    root = app.state.settings.workspace_root / pid / "generated" / "web"
    service.write_files(pid, "web", snapshot_id=first["snapshot_id"])
    assert json.loads((root / "locales/zh-CN.json").read_text()) == {"settings": "中文：Settings"}

    second = service.prepare(pid, [unit("Preferences", "nav", "settings")], "extractor-2")
    outcome = service.translate(pid, m2["pool"]["id"])
    assert outcome["snapshot_id"] == second["snapshot_id"]
    assert outcome["translated"] == 1
    service.write_files(pid, "web", snapshot_id=second["snapshot_id"])
    assert json.loads((root / "locales/zh-CN.json").read_text()) == {
        "settings": "中文：Preferences"
    }

    third = service.prepare(pid, [unit("Appearance", "nav", "appearance")], "extractor-3")
    assert service.translate(pid, m2["pool"]["id"])["translated"] == 1
    service.write_files(pid, "web", snapshot_id=third["snapshot_id"])
    assert json.loads((root / "locales/zh-CN.json").read_text()) == {
        "appearance": "中文：Appearance"
    }


def test_effective_output_limit_is_sent_to_provider(app, m2):
    admin = m2["admin"]
    assert (
        admin.post(
            f"{PREFIX}/configs/translation/revisions",
            headers={"If-Match": '"0"'},
            json={"schema_version": 1, "content": {"max_output_tokens": 128}},
        ).status_code
        == 201
    )
    service = app.state.translation_service
    service.prepare(m2["project_id"], [unit("One", "nav", "one")], "fixture-extractor-1")
    assert service.translate(m2["project_id"], m2["pool"]["id"])["state"] == "SUCCEEDED"
    assert m2["fake"].bodies[-1]["max_tokens"] == 128


def test_cached_translation_failing_current_rules_is_retranslated(app, m2):
    from l10n_platform.storage.models import Translation, new_id
    from l10n_platform.storage.transactions import write_transaction

    service = app.state.translation_service
    pid = m2["project_id"]
    prepared = service.prepare(pid, [unit("<b>Hello</b>", "nav", "key")], "extractor-1")
    unit_id_value = prepared["unit_ids"][0]
    with write_transaction(app.state.sessions) as db:
        stale = Translation(
            id=new_id(),
            project_id=pid,
            unit_id=unit_id_value,
            locale="zh-CN",
            variant_revision=1,
            text="<b>你好<b>",
            origin="model",
            locked=False,
            validation_revision="validator-1",
            glossary_revision="zh-CN.v1",
            created_at=1,
        )
        db.add(stale)
        db.flush()
        db.add(
            TranslationHead(
                project_id=pid,
                unit_id=unit_id_value,
                locale="zh-CN",
                translation_id=stale.id,
                row_version=1,
            )
        )
    outcome = service.translate(pid, m2["pool"]["id"])
    assert outcome["state"] == "SUCCEEDED" and outcome["translated"] == 1
    with app.state.sessions() as db:
        head = db.get(TranslationHead, (pid, unit_id_value, "zh-CN"))
        assert head.row_version == 2
        assert db.get(Translation, head.translation_id).text == "中文：<b>Hello</b>"


def test_chat_transport_passes_provider_timeout_to_network():
    from types import SimpleNamespace

    import httpx

    from l10n_platform.adapters.transports.base import ChatTransport

    captured = {}

    class Network:
        def request(self, method, url, **kwargs):
            captured["timeout"] = kwargs.get("timeout")
            return httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": '{"translations":[]}'}}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1},
                },
            )

    provider = SimpleNamespace(endpoint="https://magpie.example", timeout_seconds=180)
    model = SimpleNamespace(api_model_id="gpt-min", max_output_tokens=8, capabilities={})
    ChatTransport(Network(), provider, model, 180, max_output=8).translate("key", "prompt")
    assert captured["timeout"] == 180
