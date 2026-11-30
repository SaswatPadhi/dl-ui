from fastapi.testclient import TestClient

from dlui.app import create_app
from dlui.config import Settings


def test_health(tmp_path):
    settings = Settings(config_dir=tmp_path / "config", download_dir=tmp_path / "downloads")
    with TestClient(create_app(settings)) as client:
        res = client.get("/api/health")
    assert res.status_code == 200
    assert res.json()["ok"] is True
