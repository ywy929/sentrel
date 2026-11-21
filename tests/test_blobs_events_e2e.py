"""Blobs and events end to end: a snapshot from announcement to a readable URL.

The broker test starts EMQX with the in-process simulator (``e2e``). The MinIO test needs only
a container: the same flow over REST, with the S3 store.
"""

import asyncio
import time
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from starlette.types import ASGIApp

from sentrel import simulator
from sentrel.simulator import TINY_PNG, SimChannel, SimDevice, SimGateway, SimulatorConfig
from tests.conftest import auth_headers
from tests.emqx import Broker, settle_receptions
from tests.factories import (
    make_device,
    make_device_type,
    make_service_key,
    make_site,
    make_tenant,
    make_user,
    make_zone,
)
from tests.test_blob_s3 import store as s3_store  # noqa: F401  (module-scoped MinIO fixture)

API = "/api/v1"
PNG = "image/png"
POLL_TIMEOUT_S = 10
CHANNELS: list[dict[str, object]] = [{"key": "camera.online", "dataType": "boolean"}]


@pytest.mark.e2e
async def test_e2e_snapshot_over_broker_then_read(
    broker: Broker, client: httpx.AsyncClient
) -> None:
    tenant = await make_tenant("acme")
    zone = await make_zone(await make_site(tenant))
    device_type = await make_device_type(tenant, "Door camera", CHANNELS, decoder="passthrough")
    device = await make_device(zone, device_type, "cam-1")  # self-reporting
    _, service_key = await make_service_key(tenant, scopes=("blobs:write", "events:write"))
    admin = await make_user("admin@acme.example", tenant=tenant, role="admin")
    headers = auth_headers(admin, tenant)
    password = (
        await client.post(f"{API}/gateways/{device.gateway_id}/broker-credentials", headers=headers)
    ).json()["password"]
    config = SimulatorConfig(
        broker_url=broker.url,
        gateways=[
            SimGateway(
                gateway_id=device.gateway_id,
                kind="self_reporting",
                password=password,
                devices=[
                    SimDevice(
                        external_id="cam-1",
                        decoder="passthrough",
                        channels=[SimChannel(key="camera.online", data_type="boolean")],
                        device_id=device.id,
                        snapshot_every=1,
                    )
                ],
            )
        ],
    )

    # One tick: mint, upload to the local store, publish the snapshot; the forwarder stores it.
    await simulator.run(config, once=True, seed=3, api_url=broker.api_url, service_key=service_key)
    await settle_receptions()

    async with httpx.AsyncClient(base_url=broker.api_url, headers=headers) as api:
        deadline = time.monotonic() + POLL_TIMEOUT_S
        while (read := await api.get(f"{API}/devices/{device.id}/snapshot")).status_code != 200:
            assert read.status_code == 404, read.text
            assert time.monotonic() < deadline, "the snapshot never arrived"
            await asyncio.sleep(0.2)
        snapshot = read.json()
        assert snapshot["contentType"] == PNG
        assert snapshot["size"] == len(TINY_PNG)
        assert snapshot["key"].startswith(f"t/{tenant.id}/d/{device.id}/")
        got = await api.get(snapshot["url"], headers={})
        assert got.status_code == 200
        assert got.content == TINY_PNG


async def test_e2e_rest_snapshot_on_minio(
    app: ASGIApp,
    client: httpx.AsyncClient,
    s3_store: Any,  # noqa: F811
) -> None:
    inner = app.app  # type: ignore[attr-defined]
    assert isinstance(inner, FastAPI)
    inner.state.blob_store = s3_store
    tenant = await make_tenant("acme")
    zone = await make_zone(await make_site(tenant))
    device = await make_device(zone, await make_device_type(tenant))
    _, key = await make_service_key(
        tenant, scopes=("blobs:write", "events:write", "telemetry:read")
    )
    headers = {"Authorization": f"Bearer {key}"}
    data = TINY_PNG

    minted = await client.post(
        f"{API}/devices/{device.id}/uploads",
        json={"contentType": PNG, "size": len(data)},
        headers=headers,
    )
    assert minted.status_code == 201, minted.text
    target = minted.json()["upload"]
    assert target["method"] == "POST"
    async with httpx.AsyncClient() as store:  # straight to the bucket, not through the API
        sent = await store.post(
            target["url"], data=target["fields"], files={"file": ("snap.png", data)}
        )
        assert sent.status_code == 204, sent.text

    pushed = await client.post(
        f"{API}/devices/{device.id}/events",
        json={
            "events": [
                {
                    "type": "snapshot",
                    "ts": datetime.now(UTC).isoformat(),
                    "body": {"key": minted.json()["key"], "contentType": PNG, "size": len(data)},
                }
            ]
        },
        headers=headers,
    )
    assert pushed.status_code == 200, pushed.text
    assert pushed.json()["inserted"] == 1

    read = await client.get(f"{API}/devices/{device.id}/snapshot", headers=headers)
    assert read.status_code == 200, read.text
    async with httpx.AsyncClient() as store:
        got = await store.get(read.json()["url"])
    assert got.status_code == 200
    assert got.content == data
