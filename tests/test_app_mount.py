from pathlib import Path

import httpx

from sentrel.main import create_app
from sentrel.settings import Settings


def _client(settings: Settings) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(settings)), base_url="http://test"
    )


async def test_app_mount_serves_index_when_built_and_rest_404_unchanged(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_text("<!doctype html><title>sentrel ui</title>")
    async with _client(Settings(ui_dist_dir=str(tmp_path))) as client:
        page = await client.get("/app/")
        assert page.status_code == 200 and "sentrel ui" in page.text
        missing = await client.get("/api/v1/nope")
        assert missing.status_code == 404
        assert missing.json()["error"]["code"] == "not_found"
        root = await client.get("/nope")
        assert root.status_code == 404
        assert root.json()["error"]["code"] == "not_found"


async def test_app_not_mounted_without_a_build(tmp_path: Path) -> None:
    async with _client(Settings(ui_dist_dir=str(tmp_path / "absent"))) as client:
        missing = await client.get("/app/")
        assert missing.status_code == 404
        assert missing.json()["error"]["code"] == "not_found"
