import time
from base64 import b64encode
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Event, Thread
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

        def __init__(self, config, *, proxy):
            cfg.append((config, proxy))
            self.client = Mock()

        def close(self):
            self.client.close()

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
    credentials = {"proxy_username": "proxy-tester", "proxy_password": "p@ss:/%?# 密"}
    if zone == "yellow":
        assert data.json()["default_proxy_url"] == sync.DEFAULT_RESTORE_PROXY
        for invalid in (
            {},
            {"proxy_username": "tester"},
            {**credentials, "proxy_url": "http://user:secret@localhost/"},
        ):
            assert (
                client.post("/api/sync/start", json={**payload, **invalid}).status_code
                == 400
            )
        payload.update(credentials)
    else:
        assert (
            client.post("/api/sync/start", json={**payload, **credentials}).status_code
            == 400
        )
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
    config, proxy = cfg[0]
    if zone == "yellow":
        assert proxy == ("szxmwg12-ga.huawei.com", 8080, *credentials.values())
        assert all(value not in data.text for value in credentials.values())
    else:
        assert proxy is None
    assert config["OBS_SK"] == "temporary-secret" and (
        tmp_path / ".env"
    ).read_text().endswith(secret)


def test_obs_sends_authenticated_connect_to_custom_proxy():
    from obs.loadtoken import OIDC

    tunnels = []

    class Proxy(BaseHTTPRequestHandler):
        def do_CONNECT(self):
            tunnels.append((self.path, self.headers.get("Proxy-Authorization")))
            self.send_error(407)

        def log_message(self, *args):
            pass

    with HTTPServer(("127.0.0.1", 0), Proxy) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        password = "p@ss:/%?# 密"
        proxy = sync.restore_proxy(
            f"http://127.0.0.1:{server.server_port}", "user", password
        )
        config = {
            "OBS_BUCKET": "fixture",
            "OBS_ENDPOINT": "https://obs.invalid",
            "OBS_AK": "fixture-ak",
            "OBS_SK": "fixture-sk",
        }
        store = sync.db.Store(config, proxy=proxy)
        try:
            assert store.client.ssl_verify is False
            assert (store.client.timeout, store.client.max_retry_count) == (30, 1)
            store.client.max_retry_count = 0
            with pytest.raises(Exception, match="407"):
                store.latest()
        finally:
            store.close()
            server.shutdown()
            worker.join()
    expected = "Basic " + b64encode(f"user:{password}".encode()).decode()
    assert tunnels and all(
        target.endswith("obs.invalid:443") and auth == expected
        for target, auth in tunnels
    )
    assert OIDC._proxy_password != password


def test_yellow_diagnostic_during_restore(client, monkeypatch):
    jobs = client.app.state.sync_jobs
    monkeypatch.setattr(jobs, "location", lambda **kwargs: {"zone": "yellow"})
    running = {"state": "running", "action": "restore"}
    monkeypatch.setattr(jobs, "job", running)
    payload = {
        "ak": "fixture-ak",
        "sk": "fixture-sk",
        "proxy_username": "tester",
        "proxy_password": "p@ss",
    }
    route = "/api/sync/diagnose"
    assert (
        client.post(
            route, json=payload, headers={"sec-fetch-site": "cross-site"}
        ).status_code
        == 403
    )

    class Proxy(BaseHTTPRequestHandler):
        def do_CONNECT(self):
            self.send_error(407)

        def log_message(self, *args):
            pass

    with HTTPServer(("127.0.0.1", 0), Proxy) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            payload["proxy_url"] = f"http://127.0.0.1:{server.server_port}"
            result = client.post(route, json=payload)
        finally:
            server.shutdown()
            worker.join()
    assert result.status_code == 200 and not result.json()["ok"]
    assert "407" in result.text and "使用恢复客户端列举" in result.text
    assert all(secret not in result.text for secret in list(payload.values())[:4])
    assert jobs.job is running
    monkeypatch.setattr(jobs, "location", lambda **kwargs: {"zone": "blue"})
    assert client.post(route, json=payload).status_code == 400


def test_diagnostic_deadline_preserves_stage_and_releases_lock(monkeypatch):
    jobs = sync.SyncJobs(Mock())
    monkeypatch.setattr(jobs, "location", lambda **kwargs: {"zone": "yellow"})

    def stall(args, **kwargs):
        raise sync.subprocess.TimeoutExpired(args, kwargs["timeout"], output=b"TLS\n")

    monkeypatch.setattr(sync.subprocess, "run", stall)
    report = jobs.diagnose("ak", "sk", None, "user", "pw")
    assert not report["ok"] and report["logs"][0] == "TLS"
    assert "75 秒" in report["logs"][-1] and not jobs.diagnostic_lock.locked()


def test_authenticated_proxy_from_http_env(client, monkeypatch):
    jobs = client.app.state.sync_jobs
    monkeypatch.setattr(jobs, "location", lambda **kw: {"zone": "yellow"})
    for key in ("https_proxy", "HTTPS_PROXY", "http_proxy"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HTTP_PROXY", "http://test-user:a%40b%2F%25@proxy.invalid:3128")
    result = client.get("/api/sync/status")
    address = result.json()["default_proxy_url"]
    assert address == "http://proxy.invalid:3128"
    assert (
        result.json()["proxy_credentials_configured"] and "test-user" not in result.text
    )
    assert sync.restore_proxy(address, "", "") == (
        "proxy.invalid",
        3128,
        "test-user",
        "a@b/%",
    )
    with pytest.raises(ValueError):
        sync.restore_proxy("http://other.invalid:3128", "", "")
    assert sync.restore_proxy(address, "override", "pw")[2:] == ("override", "pw")
