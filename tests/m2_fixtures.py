import json

import httpx
import pytest

from l10n_platform.domain.catalog import ExtractedUnit, OccurrenceInput
from l10n_platform.network.client import NetworkClient

PREFIX = "/api/admin/v1"


class FakeModel:
    def __init__(self):
        self.calls = []
        self.bodies = []
        self.barrier = None
        self.concurrent_hits = 0
        self.missing_once = set()
        self.invalid_always = set()

    def factory(self, sessions, vault, snapshot):
        return NetworkClient(sessions, vault, snapshot, async_client_factory=self.client)

    def client(self, **kwargs):
        kwargs.pop("proxy")
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handle), **kwargs)

    def handle(self, request):
        body = json.loads(request.content)
        self.bodies.append(body)
        items = json.loads(body["messages"][1]["content"])["items"]
        authorization = request.headers.get("authorization", "")
        self.calls.append(authorization)
        if self.barrier is not None:
            self.barrier.wait()
            self.concurrent_hits += 1
        if authorization.endswith("quota-key-123"):
            return httpx.Response(402, json={"error": {"message": "insufficient balance"}})
        translations = []
        for item in items:
            if item["id"] in self.missing_once:
                self.missing_once.discard(item["id"])
                continue
            text = "中文：" + item["source"]
            if item["id"] in self.invalid_always:
                text = text.replace("{", "").replace("}", "")
            translations.append({"id": item["id"], "text": text})
        return httpx.Response(
            200,
            json={
                "id": "fake-request",
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {"schema_version": 1, "translations": translations}
                            )
                        }
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            },
        )


def unit(source, context, key, path="src/locales/en.json", platform="web"):
    return ExtractedUnit(
        source=source,
        context=context,
        format="icu" if "{" in source else "plain",
        occurrences=[OccurrenceInput(platform=platform, path=path, runtime_key=key)],
    )


@pytest.fixture
def m2(app, admin, m1):
    fake = FakeModel()
    provider = admin.post(
        f"{PREFIX}/providers",
        json={
            "name": "Fake provider",
            "protocol": "openai_chat",
            "endpoint": "https://api.example.com/v1",
            "network_profile_ref": m1["profile"]["ref"],
            "timeout_seconds": 30,
        },
    )
    assert provider.status_code == 201, provider.text
    provider = provider.json()["data"]
    model = admin.post(
        f"{PREFIX}/models",
        json={
            "provider_id": provider["id"],
            "label": "fake-model",
            "api_model_id": "fake-1",
            "context_tokens": 8192,
            "max_output_tokens": 2048,
            "capabilities": {"json_mode": True},
        },
    )
    assert model.status_code == 201, model.text
    model = model.json()["data"]
    account_a = admin.post(
        f"{PREFIX}/accounts",
        json={
            "provider_id": provider["id"],
            "label": "quota",
            "quota_group": "group-a",
        },
    ).json()["data"]
    account_b = admin.post(
        f"{PREFIX}/accounts",
        json={
            "provider_id": provider["id"],
            "label": "good",
            "quota_group": "group-b",
        },
    ).json()["data"]
    quota = admin.post(
        f"{PREFIX}/credentials",
        json={
            "account_id": account_a["id"],
            "secret": "quota-key-123",
            "priority": 1,
        },
    )
    assert quota.status_code == 201, quota.text
    same_group = admin.post(
        f"{PREFIX}/credentials",
        json={
            "account_id": account_a["id"],
            "secret": "same-group-key-1",
            "priority": 2,
        },
    )
    assert same_group.status_code == 201, same_group.text
    good = admin.post(
        f"{PREFIX}/credentials",
        json={
            "account_id": account_b["id"],
            "secret": "good-key-1234",
            "priority": 1,
        },
    )
    assert good.status_code == 201, good.text
    pool = admin.post(
        f"{PREFIX}/resource-pools",
        json={
            "name": "default",
            "project_id": m1["project"]["project_id"],
            "routes": [
                {"priority": 1, "model_ref": model["id"], "account_refs": [account_a["id"]]},
                {"priority": 2, "model_ref": model["id"], "account_refs": [account_b["id"]]},
            ],
        },
    )
    assert pool.status_code == 201, pool.text
    app.state.translation_service.executor.network_factory = fake.factory
    return {
        "fake": fake,
        "provider": provider,
        "model": model,
        "pool": pool.json()["data"],
        "project_id": m1["project"]["project_id"],
        "admin": admin,
        "account_b": account_b,
    }
