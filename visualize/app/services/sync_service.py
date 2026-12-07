"""One background sync per panel. The browser can reconnect independently of the databases."""

import fcntl
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from base64 import b64encode
from contextlib import closing
from pathlib import Path
from urllib.parse import unquote, urlsplit

import psycopg2

from app.config import load_dbinfo
from app.services.stats_service import clear_cache
from manage import database_backup as db

PROBES = ("7.150.2.73", "10.69.193.99")
NAMES = {"postgres16": "production_env", "postgres16_testenv": "test_env"}
DEFAULT_RESTORE_PROXY = "http://szxmwg12-ga.huawei.com:8080"


def obs_config(ak, sk):
    cfg = db.load_obs_config(db.ROOT / ".env", require_keys=False, consume_env=False)
    if bool(ak) != bool(sk):
        raise ValueError("请同时填写临时 AK 和 SK")
    if ak:
        cfg.update(OBS_AK=ak, OBS_SK=sk)
    if not cfg["OBS_AK"] or not cfg["OBS_SK"]:
        raise ValueError("请填写本次操作的 OBS 凭据")
    return cfg


def environment_proxy():
    for key in ("https_proxy", "HTTPS_PROXY", "http_proxy", "HTTP_PROXY"):
        try:
            url = urlsplit(os.getenv(key, ""))
            if (
                url.scheme == "http"
                and url.hostname
                and url.username
                and url.password
                and url.path in ("", "/")
                and not url.query
                and not url.fragment
            ):
                return (
                    url.hostname,
                    url.port or 80,
                    unquote(url.username),
                    unquote(url.password),
                )
        except ValueError:
            continue
    return None


def proxy_address(proxy):
    host, port = proxy[:2]
    return f"http://[{host}]:{port}" if ":" in host else f"http://{host}:{port}"


def restore_proxy(address, username, password):
    saved = environment_proxy()
    if address is None:
        address = proxy_address(saved) if saved else DEFAULT_RESTORE_PROXY
    try:
        url = urlsplit(address)
        host, port = url.hostname, url.port
    except ValueError:
        raise ValueError("HTTP 代理地址或端口无效") from None
    if (
        url.scheme != "http"
        or not host
        or port == 0
        or url.username is not None
        or url.path not in ("", "/")
        or any(c in address for c in "?#\\")
        or any(c.isspace() or ord(c) < 32 for c in address)
    ):
        raise ValueError("请填写 HTTP 代理地址，用户名和密码请分别填写")
    if not username and not password and saved and saved[:2] == (host, port or 80):
        username, password = saved[2:]
    if not username.strip() or not password:
        raise ValueError("请填写代理用户名和密码")
    if ":" in username:
        raise ValueError("HTTP Basic 代理用户名不能包含冒号")
    return host, port or 80, username, password


def detect_zone():
    results = {}
    for host in PROBES:
        result = subprocess.run(
            ["ping", "-n", "-c", "1", "-W", "1", host],
            capture_output=True,
            timeout=4,
            check=False,
        )
        results[host] = {0: True, 1: False}.get(result.returncode)
    if not any(results.values()) and None in results.values():
        raise RuntimeError("无法完成区域探测，请检查服务器的 ping 和 ICMP 权限")
    return {"zone": "yellow" if any(results.values()) else "blue", "probes": results}


def native_copy(name, work, params):
    env = {
        **os.environ,
        "PGHOST": str(params["host"]),
        "PGPORT": str(params["port"]),
        "PGUSER": params["user"],
        "PGPASSWORD": params["password"],
        "PGCONNECT_TIMEOUT": "5",
    }
    with (
        closing(psycopg2.connect(**{**params, "connect_timeout": 5})) as conn,
        conn.cursor() as cur,
    ):
        cur.execute("""SELECT current_setting('server_version_num')::int,version(),
            current_setting('data_directory'),current_user,pg_is_in_recovery(),
            EXISTS (SELECT FROM pg_tablespace WHERE pg_tablespace_location(oid)<>''),
            (SELECT sum(pg_database_size(datname)) FROM pg_database),
            current_setting('config_file'),current_setting('hba_file'),current_setting('ident_file')""")
        ver, build, data, role, standby, external, size, *configs = cur.fetchone()
    path = Path(data)
    relative = path.relative_to(db.MOUNT)
    if (
        standby
        or external
        or not relative.parts
        or any(not Path(c).is_relative_to(path) for c in configs)
    ):
        raise ValueError(f"{name} 的主库、表空间或配置文件布局不支持物理恢复")
    arch = re.search(r" on (aarch64|x86_64)-", build)
    if not arch:
        raise ValueError(f"{name} 的 CPU 架构无法识别")
    for binary in ("pg_basebackup", "pg_verifybackup", "pg_waldump"):
        version = db.capture(binary, "--version")
        if not re.search(rf"\b{ver // 10000}\.", version):
            raise RuntimeError(f"{binary} 需要 PostgreSQL {ver // 10000} 版本")
    if shutil.disk_usage(work).free < 2 * size + (128 << 20):
        raise ValueError(f"{name} 备份暂存空间不足")
    folder = work / name
    db.run(
        f"{name} 在线物理备份",
        "pg_basebackup",
        "-D",
        str(folder),
        "-w",
        "-Fp",
        "-X",
        "stream",
        "--checkpoint=spread",
        "--max-rate=" + os.getenv("DB_BACKUP_MAX_RATE", "32M"),
        "--progress",
        "--manifest-checksums=SHA256",
        env=env,
    )
    db.run(f"{name} 校验文件与 WAL", "pg_verifybackup", "--progress", str(folder))
    return {
        "name": name,
        "user": role,
        "version": str(ver),
        "pgdata": str(relative),
        "image": f"postgres:{ver // 10000}.{ver % 10000}",
        "architecture": {"aarch64": "arm64", "x86_64": "amd64"}[arch[1]],
    }


class SyncJobs:
    def __init__(self, pools):
        self.pools = pools
        db.LOG.setLevel(logging.INFO)
        self.lock = threading.RLock()
        self.probe_lock = threading.Lock()
        self.diagnostic_lock = threading.Lock()
        self.zone = {}
        self.checked = 0
        self.job = None

    def location(self, refresh=False):
        with self.probe_lock:
            if refresh or time.monotonic() - self.checked > 30 or not self.zone:
                self.zone = detect_zone()
                self.checked = time.monotonic()
            return self.zone

    def status(self):
        cfg = db.load_obs_config(
            db.ROOT / ".env", require_keys=False, consume_env=False
        )
        location = self.location()
        saved = environment_proxy() if location["zone"] == "yellow" else None
        default_proxy = proxy_address(saved) if saved else DEFAULT_RESTORE_PROXY
        with self.lock:
            job = {**self.job, "logs": list(self.job["logs"])} if self.job else None
        return {
            **location,
            "proxy_credentials_configured": bool(saved),
            "default_proxy_url": default_proxy
            if location["zone"] == "yellow"
            else None,
            "bucket": cfg["OBS_BUCKET"],
            "prefix": db.Store.prefix,
            "endpoint": cfg["OBS_ENDPOINT"],
            "configured": bool(cfg["OBS_AK"] and cfg["OBS_SK"]),
            "ak_suffix": cfg["OBS_AK"][-4:] if len(cfg["OBS_AK"]) > 4 else "",
            "job": job,
        }

    def start(
        self,
        action,
        ak,
        sk,
        confirmed,
        proxy_url=None,
        proxy_username="",
        proxy_password="",
    ):
        location = self.location(refresh=True)
        allowed = "backup" if location["zone"] == "blue" else "restore"
        if action != allowed:
            raise ValueError("当前区域不允许此操作")
        if action == "restore" and not confirmed:
            raise ValueError("请先确认替换黄区的两个数据库")
        proxy = None
        if action == "restore":
            proxy = restore_proxy(
                proxy_url,
                proxy_username,
                proxy_password,
            )
        elif proxy_url is not None or proxy_username or proxy_password:
            raise ValueError("蓝区备份直连 OBS，请移除代理设置")
        cfg = obs_config(ak, sk)
        with self.lock:
            if self.job and self.job["state"] == "running":
                raise BlockingIOError("已有同步任务进行中")
            self.job = {
                "action": action,
                "state": "running",
                "stage": "准备",
                "percent": None,
                "started": int(time.time()),
                "ended": None,
                "logs": [],
            }
            threading.Thread(
                target=self.execute, args=(action, cfg, proxy), daemon=True
            ).start()

    def diagnose(self, ak, sk, proxy_url, proxy_username, proxy_password):
        if self.location(refresh=True)["zone"] != "yellow":
            raise ValueError("仅黄区支持代理连通性诊断")
        proxy = restore_proxy(
            proxy_url,
            proxy_username,
            proxy_password,
        )
        cfg = obs_config(ak, sk)
        if not self.diagnostic_lock.acquire(blocking=False):
            raise BlockingIOError("已有 OBS 诊断进行中")
        try:
            # A process deadline also bounds DNS resolution and SDK negotiation.
            result = subprocess.run(
                [sys.executable, "-m", "manage.obs_diagnostic"],
                cwd=db.ROOT,
                input=json.dumps((cfg, proxy)).encode(),
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=25,
                check=False,
            )
            lines = result.stdout.decode(errors="replace").splitlines()
            if not lines:
                lines.append("诊断程序未返回结果，请检查面板部署和 Python 依赖")
            return {"ok": result.returncode == 0, "logs": lines}
        except subprocess.TimeoutExpired as exc:
            lines = (exc.stdout or b"").decode(errors="replace").splitlines()
            return {
                "ok": False,
                "logs": [*lines, "达到诊断总时限 25 秒，已终止本次检查"],
            }
        finally:
            self.diagnostic_lock.release()

    def progress(self, label, percent):
        with self.lock:
            if self.job["stage"] != label:
                self.job["stage_started"] = int(time.time())
            self.job.update(stage=label, percent=percent)

    def execute(self, action, cfg, proxy):
        secrets = [cfg["OBS_AK"], cfg["OBS_SK"]]
        if proxy:
            username, password = proxy[2:]
            basic_token = b64encode(f"{username}:{password}".encode()).decode()
            secrets.extend((username, password, basic_token))
        secrets.sort(key=len, reverse=True)

        def message(text):
            for secret in secrets:
                if secret:
                    text = text.replace(secret, "••••")
            with self.lock:
                self.job["logs"].append(time.strftime("%H:%M:%S ") + text)
                self.job["logs"] = self.job["logs"][-100:]

        class JobLog(logging.Handler):
            def emit(self, record):
                message(record.getMessage())

        handler = JobLog()
        db.LOG.addHandler(handler)
        token = db.progress_observer.set(self.progress)
        state = "failed"
        try:
            work_dir = Path(os.getenv("DB_BACKUP_WORK_DIR", "/var/tmp"))
            lock_dir = (
                db.TARGET_PARENT
                if action == "restore"
                else Path(os.getenv("DATAINFRA_LOCK_DIR", "/run/lock"))
            )
            if action == "restore":
                db.report_stage("打开黄区存储目录并获取恢复锁")
            with (lock_dir / ".datainfra-database.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if action == "restore":
                    db.report_stage("初始化 OBS 客户端、代理和 CA 证书包")
                store = db.Store(cfg, proxy=proxy)
                try:
                    if action == "restore":
                        db.report_stage("创建本次恢复的本地临时目录")
                    with tempfile.TemporaryDirectory(
                        dir=work_dir, prefix="datainfra-"
                    ) as tmp:
                        if action == "backup":
                            params = load_dbinfo()
                            db.publish_backup(
                                store,
                                Path(tmp),
                                lambda n: native_copy(n, Path(tmp), params[NAMES[n]]),
                            )
                        else:
                            db.restore(store, Path(tmp), panel_hook=self.panel_hook)
                finally:
                    store.close()
            state = "success"
        except Exception as exc:  # noqa: BLE001 -- report worker failures to the initiating panel
            message(f"同步失败：{exc}")
        finally:
            if action == "restore":
                self.pools.set_maintenance(False)
                clear_cache()
            db.progress_observer.reset(token)
            db.LOG.removeHandler(handler)
            with self.lock:
                self.job.update(state=state, ended=int(time.time()), percent=None)

    def panel_hook(self, phase):
        if phase == "preflight":
            self.pools.set_maintenance(True)
        else:
            self.pools.set_maintenance(False)
            if phase == "resume":
                clear_cache()
                return
            for _ in range(10):
                if all(self.pools.health_check(env) for env in ("production", "test")):
                    clear_cache()
                    db.LOG.info("面板已重新连接生产库和测试库")
                    return
                time.sleep(1)
            raise RuntimeError("面板未能重新连接两个数据库，回退本次恢复")
