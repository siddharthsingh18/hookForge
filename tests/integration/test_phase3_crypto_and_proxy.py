import base64
import uuid
from datetime import UTC, datetime

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from relay.core.config import DEV_ENCRYPTION_KEY
from relay.core.crypto import SecretBox
from relay.db.models import EndpointSecret
from relay.db.session import create_session_factory
from relay.services import endpoints as endpoint_service
from relay.services.reencrypt import reencrypt_endpoint_secrets
from tests.integration.helpers import create_endpoint, register

pytestmark = pytest.mark.integration

KEY_K2 = base64.b64encode(b"2" * 32).decode()
KEY_K3 = base64.b64encode(b"3" * 32).decode()


async def test_reencrypt_endpoint_secrets_is_resumable_and_idempotent(
    client: AsyncClient,
    session: AsyncSession,
    engine: AsyncEngine,
) -> None:
    sessions = create_session_factory(engine)
    await register(client)
    secrets_by_endpoint: dict[uuid.UUID, str] = {}
    for idx in range(5):
        ep = await create_endpoint(client, description=f"ep-{idx}")
        secrets_by_endpoint[uuid.UUID(ep["id"])] = ep["secret"]

    stored_before = list(await session.scalars(select(EndpointSecret.secret_encrypted)))
    assert all(token.startswith("v1:") for token in stored_before)

    box_k2 = SecretBox(KEY_K2, primary_key_id="k2", keys={"v1": DEV_ENCRYPTION_KEY, "k2": KEY_K2})

    # Dry run must inspect and count without modifying stored ciphertexts.
    dry = await reencrypt_endpoint_secrets(sessions, box_k2, batch_size=2, dry_run=True)
    assert dry.dry_run is True
    assert dry.reencrypted == 5
    session.expire_all()
    assert all(
        token.startswith("v1:")
        for token in await session.scalars(select(EndpointSecret.secret_encrypted))
    )

    # First partial run: stops after 1 batch of 2 rows and reports last_id.
    part1 = await reencrypt_endpoint_secrets(sessions, box_k2, batch_size=2, max_batches=1)
    assert part1.reencrypted == 2
    assert part1.last_id is not None

    # Resuming explicitly with after_id completes the next batch.
    part2 = await reencrypt_endpoint_secrets(
        sessions, box_k2, batch_size=2, after_id=uuid.UUID(part1.last_id), max_batches=1
    )
    assert part2.reencrypted == 2

    # Resuming without after_id automatically skips already-reencrypted v2:k2 rows.
    remainder = await reencrypt_endpoint_secrets(sessions, box_k2, batch_size=2)
    assert remainder.reencrypted == 1

    # Re-running is a complete no-op and all endpoint secrets decrypt identically.
    noop = await reencrypt_endpoint_secrets(sessions, box_k2, batch_size=2)
    assert noop.scanned == 0
    assert noop.reencrypted == 0

    session.expire_all()
    now = datetime.now(UTC)
    for ep_id, plaintext in secrets_by_endpoint.items():
        active = await endpoint_service.active_secrets(session, ep_id, box_k2, now=now)
        assert active == [plaintext]

    stored_k2 = list(await session.scalars(select(EndpointSecret.secret_encrypted)))
    assert all(token.startswith("v2:k2:") for token in stored_k2)

    # Rotate from k2 -> k3 cleanly while omitting legacy DEV_ENCRYPTION_KEY.
    box_k3 = SecretBox(keys={"k2": KEY_K2, "k3": KEY_K3}, primary_key_id="k3")
    report_k3 = await reencrypt_endpoint_secrets(sessions, box_k3, batch_size=3)
    assert report_k3.reencrypted == 5
    session.expire_all()
    for ep_id, plaintext in secrets_by_endpoint.items():
        assert await endpoint_service.active_secrets(session, ep_id, box_k3, now=now) == [plaintext]
