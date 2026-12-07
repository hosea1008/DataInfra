import time
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from app.services import sync_service as sync


@pytest.mark.parametrize(
    ("responses", "zone"), [([1, 1], "blue"), ([1, 0], "yellow"), ([0, 1], "yellow")]
)
def test_detect_zone(monkeypatch, responses, zone):
    results = iter(responses)
    monkeypatch.setattr(
        sync.subprocess,
        "run",
        lambda *a, **k: SimpleNamespace(returncode=next(results)),
    )
    assert sync.detect_zone()["zone"] == zone


def test_unavailable_ping_is_not_a_blue_backup(monkeypatch):
    monkeypatch.setattr(
        sync.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=2)
    )
    with pytest.raises(RuntimeError):
        sync.detect_zone()


@pytest.mark.parametrize("zone", ["blue", "yellow"])
def test_web_job_survives_refresh(client, monkeypatch, tmp_path, zone):
    monkeypatch.setattr(
        sync,
        "detect_zone",
        lambda: {"zone": zone, "probes": {ip: zone == "yellow" for ip in sync.PROBES}},
    )
    monkeypatch.setattr(sync.db, "ROOT", tmp_path)
    monkeypatch.setattr(sync.db, "TARGET_PARENT", tmp_path)
    monkeypatch.setenv("DATAINFRA_LOCK_DIR", str(tmp_path))
    monkeypatch.setenv("DB_BACKUP_WORK_DIR", str(tmp_path))
    for key in ("OBS_AK", "OBS_SK", "OBS_BUCKET", "OBS_ENDPOINT"):
        monkeypatch.delenv(key, raising=False)
    secret = "very-private-fixture"
    (tmp_path / ".env").write_text("OBS_AK=fixture-file-key\nOBS_SK=" + secret)
    jobs = client.app.state.sync_jobs
    jobs.checked = 0
    monkeypatch.setattr(jobs, "job", None)
    started, finish = Event(), Event()
    cfg = []

    class Store:
        prefix = "DataInfraDataBase/"

        def __init__(self, config):
            cfg.append(config)
            self.client = Mock()

    monkeypatch.setattr(sync.db, "Store", Store)

    def transfer(*args, **kwargs):
        if zone == "yellow":
            kwargs["panel_hook"]("preflight")
        with sync.db.Progress("test copy") as stage:
            stage.update(5, 10)
            started.set()
            assert finish.wait(timeout=4)
        if zone == "yellow":
            kwargs["panel_hook"]("start")

    monkeypatch.setattr(sync, "load_dbinfo", dict)
    monkeypatch.setattr(sync.db, "publish_backup", transfer)
    monkeypatch.setattr(sync.db, "restore", transfer)
    monkeypatch.setattr(
        jobs.pools, "health_check", lambda env: not jobs.pools._maintenance
    )
    data = client.get("/api/sync/status")
    assert (
        data.json()["configured"]
        and secret not in data.text
        and "fixture-file-key" not in data.text
    )
    action = "backup" if zone == "blue" else "restore"
    assert (
        client.post(
            "/api/sync/start",
            json={
                "action": "restore" if zone == "blue" else "backup",
                "confirmed": True,
            },
        ).status_code
        == 400
    )
    if zone == "yellow":
        assert (
            client.post("/api/sync/start", json={"action": action}).status_code == 400
        )
    payload = {
        "action": action,
        "confirmed": zone == "yellow",
        "ak": "temporary-key",
        "sk": "temporary-secret",
    }
    assert (
        client.post(
            "/api/sync/start", headers={"Origin": "https://other.invalid"}, json=payload
        ).status_code
        == 403
    )
    try:
        assert client.post("/api/sync/start", json=payload).status_code == 202
        assert started.wait(timeout=2)
        for _ in range(2):
            report = client.get("/api/sync/status").json()
            assert (
                report["job"]["state"] == "running" and report["job"]["percent"] == 50
            )
        assert client.post("/api/sync/start", json=payload).status_code == 409
        assert all(client.get("/api/health").json()["envs"].values()) == (
            zone == "blue"
        )
    finally:
        finish.set()

    for _ in range(100):
        data = client.get("/api/sync/status")
        if data.json()["job"]["state"] != "running":
            break
        time.sleep(0.01)
    assert data.json()["job"]["state"] == "success"
    assert all(client.get("/api/health").json()["envs"].values())
    assert secret not in data.text and "temporary-secret" not in data.text
    assert cfg[0]["OBS_SK"] == "temporary-secret" and (
        tmp_path / ".env"
    ).read_text().endswith(secret)
