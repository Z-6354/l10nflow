import time
from threading import Event
from types import SimpleNamespace

import anyio
import httpx
import pytest

from l10n_platform.domain.errors import DomainError
from l10n_platform.network.client import NetworkClient
from l10n_platform.storage.models import LeaseRecord
from l10n_platform.storage.transactions import write_transaction
from l10n_platform.translation.executor import Executor


@pytest.mark.parametrize("reason", ["lease_lost", "deadline"])
@pytest.mark.parametrize("stage", ["headers", "body"])
def test_model_post_aborts_while_request_is_active(app, monkeypatch, reason, stage):
    executor = Executor(app.state.sessions, None)
    started, closed = Event(), Event()

    class SlowBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            started.set()
            while True:
                yield b"x"
                await anyio.sleep(0.02)

        async def aclose(self):
            await anyio.sleep(0)
            closed.set()

    async def handle(request):
        if stage == "headers":
            started.set()
            try:
                await anyio.sleep_forever()
            finally:
                closed.set()
        return httpx.Response(200, stream=SlowBody())

    def client_factory(**options):
        return httpx.AsyncClient(transport=httpx.MockTransport(handle), **options)

    network = NetworkClient(None, None, {}, async_client_factory=client_factory)
    monkeypatch.setattr(network, "egresses", lambda: [SimpleNamespace(proxy=None)])

    def lose_lease(keys, owner, ttl):
        assert started.is_set()
        return False

    if reason == "lease_lost":
        monkeypatch.setattr(executor, "_renew_quota", lose_lease)
    with write_transaction(app.state.sessions) as db:
        slots = executor._reserve_quota(db, "shared", "project", "worker", 30)

    with executor._hold_quota(slots, "worker", ttl=3) as lost:
        deadline = time.monotonic() + (8 if reason == "lease_lost" else 0.5)
        with pytest.raises(DomainError) as caught:
            network.request_model(
                "https://model.example/v1/chat/completions",
                headers={},
                json={},
                allowed_hosts={"model.example"},
                maximum_bytes=1024,
                timeout=10,
                deadline=deadline,
                lease_lost=lost,
            )
        assert caught.value.code == (
            "MODEL_SLOT_LOST" if reason == "lease_lost" else "NETWORK_UNAVAILABLE"
        )
        assert started.is_set() and closed.is_set()
        with app.state.sessions() as db:
            assert all(db.get(LeaseRecord, key).owner == "worker" for key in slots)
    with app.state.sessions() as db:
        assert all(db.get(LeaseRecord, key) is None for key in slots)
