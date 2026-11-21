import re
import uuid
from datetime import UTC, datetime, timedelta, timezone

import pytest

from sentrel.blobs.keys import (
    ALLOWED_TYPES,
    device_prefix,
    key_in_tenant,
    mint_key,
    tenant_prefix,
)

TENANT = uuid.uuid4()
DEVICE = uuid.uuid4()
NOW = datetime(2026, 11, 21, 23, 30, 5, 123000, tzinfo=UTC)


def test_mint_key_shape_and_sortable() -> None:
    key = mint_key(TENANT, DEVICE, "image/jpeg", NOW)
    pattern = rf"^t/{TENANT}/d/{DEVICE}/2026/11/21/[0-9a-z]{{26}}\.jpg$"
    assert re.match(pattern, key)
    assert key.startswith(device_prefix(TENANT, DEVICE))
    assert key.startswith(tenant_prefix(TENANT))
    assert mint_key(TENANT, DEVICE, "image/png", NOW).endswith(".png")
    assert ALLOWED_TYPES == {"image/jpeg": "jpg", "image/png": "png"}

    ids = [
        mint_key(TENANT, DEVICE, "image/jpeg", NOW + timedelta(milliseconds=ms))
        .rsplit("/", 1)[1]
        .split(".")[0]
        for ms in (0, 1, 2, 500, 600)
    ]
    assert ids == sorted(ids)
    assert len(set(ids)) == len(ids)


def test_mint_key_date_is_utc() -> None:
    local = datetime(2026, 11, 22, 1, 0, tzinfo=timezone(timedelta(hours=8)))
    assert "/2026/11/21/" in mint_key(TENANT, DEVICE, "image/png", local)


def test_mint_key_refuses_unknown_type() -> None:
    with pytest.raises(ValueError):
        mint_key(TENANT, DEVICE, "image/gif", NOW)
    with pytest.raises(ValueError):
        mint_key(TENANT, DEVICE, "text/html", NOW)


@pytest.mark.parametrize(
    "key",
    [
        f"t/{uuid.uuid4()}/d/{DEVICE}/2026/11/21/x.jpg",  # another tenant
        f"t/{TENANT}x/d/{DEVICE}/x.jpg",  # prefix lookalike
        f"/t/{TENANT}/d/{DEVICE}/x.jpg",  # leading slash
        f"t/{TENANT}/../t/{TENANT}/x.jpg",  # traversal
        f"t/{TENANT}/d/{DEVICE}/../../x.jpg",
        f"t/{TENANT}/./x.jpg",
        f"t/{TENANT}//x.jpg",  # empty segment
        f"t/{TENANT}/d\\{DEVICE}/x.jpg",  # backslash
        f"t/{TENANT}/",  # empty tail
        "",
    ],
)
def test_key_in_tenant_refuses_other_tenant_and_traversal(key: str) -> None:
    assert not key_in_tenant(key, TENANT)


def test_key_in_tenant_accepts_minted_key() -> None:
    assert key_in_tenant(mint_key(TENANT, DEVICE, "image/jpeg", NOW), TENANT)
