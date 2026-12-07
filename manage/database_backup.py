"""Host-side DataInfra physical backup and restore (called by the two .sh launchers)."""

import argparse
import fcntl
import hashlib
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import uuid
from collections import deque
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
INSTANCES = {"postgres16": 5432, "postgres16_testenv": 5433}
MOUNT = "/var/lib/postgresql"
LOG = logging.getLogger("datainfra")


progress_observer = ContextVar("progress_observer", default=None)


def report_stage(label):
    if observer := progress_observer.get():
        observer(label, None)
    LOG.info("%s", label)


class Progress:
    """Render live frames only on a terminal and log one result per step."""

    def __init__(self, label):
        self.label = label
        self.percent = None
        self.observe = progress_observer.get()
        self.stop = threading.Event()
        self.thread = None

    def update(self, done, total, elapsed=None):
        if total and total > 0:
            value = min(100, max(0, int(100 * done / total)))
            if self.observe and self.percent != value:
                self.observe(self.label, value)
            self.percent = value

    def __enter__(self):
        self.start = time.monotonic()
        if self.observe:
            self.observe(self.label, None)
        fd = os.environ.get("DATAINFRA_PROGRESS_FD")
        self.fd = (
            int(fd) if fd else (sys.stderr.fileno() if sys.stderr.isatty() else None)
        )
        if self.fd is not None and os.isatty(self.fd):
            self.draw()
            self.thread = threading.Thread(target=self.animate, daemon=True)
            self.thread.start()
        return self

    def draw(self):
        elapsed = time.monotonic() - self.start
        pct = self.percent
        if pct is None:
            indicator = "|/-\\"[int(elapsed * 4) % 4]
        else:
            filled = pct // 10
            indicator = f"[{'#' * filled}{'-' * (10 - filled)}] {pct:3d}%"
        suffix = f"  {indicator}  {int(elapsed) // 60:02}:{int(elapsed) % 60:02}"
        columns = os.get_terminal_size(self.fd).columns or 80
        budget = columns - len(suffix) - 1
        label = ""
        for char in self.label:
            budget -= 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1
            if budget < 0:
                break
            label += char
        os.write(self.fd, ("\r\033[2K" + (label + suffix)[: columns - 1]).encode())

    def animate(self):
        while not self.stop.wait(0.25):
            self.draw()

    def __exit__(self, exc_type, exc, tb):
        if self.thread:
            self.stop.set()
            self.thread.join()
            os.write(self.fd, b"\r\033[2K")
        log = LOG.info if exc_type is None else LOG.error
        log(
            "%s %s（%.1f 秒）",
            self.label,
            "完成" if exc_type is None else "失败",
            time.monotonic() - self.start,
        )


def capture(*args):
    return subprocess.check_output(args, text=True).strip()


def run(label, *args, env=None):
    tail = deque(maxlen=5)
    warnings = deque(maxlen=5)
    with (
        Progress(label) as progress,
        subprocess.Popen(
            args,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
        ) as proc,
    ):
        try:
            for line in proc.stdout:
                line = line.strip()
                match = re.search(r"\((\d+)%\)", line)
                if match:
                    progress.update(int(match[1]), 100)
                elif line:
                    tail.append(line[:500])
                    if (
                        re.search(r"\bwarning\s*:", line, re.IGNORECASE)
                        and line not in warnings
                    ):
                        warnings.append(line[:500])
            code = proc.wait()
            if code:
                detail = "\n".join(tail)
                raise RuntimeError(
                    f"{label} 退出码 {code}" + (f"\n{detail}" if detail else "")
                )
        except BaseException:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
            raise
    for warning in warnings:
        LOG.warning("%s", warning)


def digest(path):
    h = hashlib.sha256()
    size = path.stat().st_size
    done = 0
    with Progress(f"{path.name} SHA-256") as progress, path.open("rb") as f:
        for block in iter(lambda: f.read(4 << 20), b""):
            h.update(block)
            done += len(block)
            progress.update(done, size)
    return h.hexdigest()


def docker_info(name):
    return json.loads(capture("docker", "inspect", name))[0]


def helper(image, directory, *args, options=(), env=None, label):
    # --mount fails closed if the host bind path doesn't exist.
    run(
        label,
        "docker",
        "run",
        "--rm",
        *options,
        "--mount",
        f"type=bind,src={directory},dst=/backup",
        "--entrypoint",
        args[0],
        image,
        *args[1:],
        env=env,
    )


def online_backup(name, work, rate):
    info = docker_info(name)
    settings = dict(v.split("=", 1) for v in info["Config"]["Env"] if "=" in v)
    user = settings.get("POSTGRES_USER", "postgres")

    def sql(query):
        return capture(
            "docker",
            "exec",
            "--user",
            "postgres",
            name,
            "psql",
            "-XAtw",
            "-v",
            "ON_ERROR_STOP=1",
            "-U",
            user,
            "-d",
            "postgres",
            "-c",
            query,
        )

    pgdata = Path(sql("SHOW data_directory"))
    mounts = info["Mounts"]
    if not any(m["Type"] == "bind" and m["Destination"] == MOUNT for m in mounts):
        raise ValueError(f"{name} 未使用预期的 {MOUNT} 绑定挂载")
    relative = pgdata.relative_to(MOUNT)
    if not relative.parts or ".." in relative.parts:
        raise ValueError(f"不支持的 PGDATA 路径 {pgdata}")
    if sql("SELECT spcname FROM pg_tablespace WHERE pg_tablespace_location(oid) <> ''"):
        raise ValueError(f"{name} 有额外表空间，需要指定恢复挂载")
    for key in ("config_file", "hba_file", "ident_file"):
        Path(sql("SHOW " + key)).relative_to(pgdata)
    if sql("SELECT pg_is_in_recovery()") != "f":
        raise ValueError(f"{name} 不是主实例")
    version = sql("SHOW server_version_num")
    image = docker_info(info["Image"])
    image_ref = next(iter(image.get("RepoDigests") or []), info["Config"]["Image"])
    LOG.info(
        "%s 镜像 %s，PGDATA %s，数据库在线复制限速 %s/s", name, image_ref, pgdata, rate
    )
    approx = int(sql("SELECT sum(pg_database_size(datname)) FROM pg_database"))
    free = shutil.disk_usage(work).free
    if free < 2 * approx + (128 << 20):
        raise ValueError(f"{work} 可用空间不足，请指定空间充足的 --work-dir")
    folder = work / name
    folder.mkdir()
    # The helper writes only into the separate scratch bind, never into the live PGDATA.
    options = ["--network", "container:" + name, "-e", "PGPASSWORD"]
    helper(
        info["Image"],
        folder,
        "pg_basebackup",
        "-D",
        "/backup",
        "-h",
        "127.0.0.1",
        "-p",
        sql("SHOW port"),
        "-U",
        user,
        "-w",
        "-Fp",
        "-X",
        "stream",
        "--checkpoint=spread",
        "--max-rate=" + rate,
        "--progress",
        "--manifest-checksums=SHA256",
        options=options,
        env={**os.environ, "PGPASSWORD": settings.get("POSTGRES_PASSWORD", "")},
        label=f"{name} 在线物理备份",
    )
    helper(
        info["Image"],
        folder,
        "pg_verifybackup",
        "--progress",
        "/backup",
        label=f"{name} 校验文件与恢复所需 WAL",
    )
    return {
        "name": name,
        "image": image_ref,
        "image_id": info["Image"],
        "architecture": image["Architecture"],
        "pgdata": str(relative),
        "version": version,
        "user": user,
    }


def backup(store, work, rate):
    for name in INSTANCES:
        for mount in docker_info(name)["Mounts"]:
            live = Path(mount["Source"]).resolve()
            if live == work.resolve() or live in work.resolve().parents:
                raise ValueError("临时目录不能放在运行中的数据库挂载内")
    return publish_backup(
        store,
        work,
        lambda name: online_backup(name, work, rate),
        capture("docker", "info", "--format", "{{.ID}}"),
        format_version=1,
    )


def publish_backup(store, work, copy_cluster, source_engine=None, *, format_version=2):
    stamp = (
        datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        + "-"
        + uuid.uuid4().hex[:8]
    )
    manifest = {
        "format": format_version,
        "id": stamp,
        "source_engine": source_engine,
        "instances": [],
    }
    for name in INSTANCES:
        entry = copy_cluster(name)
        folder = work / name
        archive = work / (name + ".tar.gz")
        run(f"{name} 压缩", "tar", "-czf", str(archive), "-C", str(folder), ".")
        shutil.rmtree(folder)
        entry.update(size=archive.stat().st_size, sha256=digest(archive))
        store.upload(archive, stamp)
        manifest["instances"].append(entry)
        (work / (name + ".tar.gz")).unlink()
    # Only this last object makes the pair eligible for restore.
    marker = work / "complete.json"
    marker.write_text(json.dumps(manifest, indent=2) + "\n")
    store.upload(marker, stamp)
    LOG.info("两套备份均已发布，版本 %s", stamp)


def ensure_image(entry):
    ref = entry["image"]
    direct = not entry.get("image_id")
    image_id = entry.get("image_id") or ref
    if subprocess.run(
        ["docker", "image", "inspect", image_id],
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ).returncode:
        run("获取备份所用镜像", "docker", "pull", ref)
    image = json.loads(capture("docker", "image", "inspect", image_id))[0]
    if (entry.get("image_id") and image["Id"] != image_id) or image[
        "Architecture"
    ] != entry["architecture"]:
        raise ValueError("数据库镜像与备份不同")
    if direct:
        binary_version = capture(
            "docker",
            "run",
            "--rm",
            "--network",
            "none",
            "--entrypoint",
            "postgres",
            image["Id"],
            "--version",
        )
        if not re.search(r"\b" + re.escape(ref.split(":")[1]) + r"\b", binary_version):
            raise ValueError("目标镜像内的 PostgreSQL 版本与源库不一致")
    entry["image_id"] = image["Id"]
    host_arch = capture("docker", "version", "--format", "{{.Server.Arch}}")
    if image["Architecture"] != host_arch:
        raise ValueError(
            f"物理备份的架构 {image['Architecture']} 与目标 {host_arch} 不同"
        )


def unpack(archive, dest):
    # Extract only directories and ordinary PostgreSQL files into an empty stage.
    import tarfile

    dest.mkdir(mode=0o700, parents=True)
    size = archive.stat().st_size
    with (
        Progress(f"{archive.name} 解压") as progress,
        archive.open("rb") as stream,
        tarfile.open(fileobj=stream, mode="r|gz") as tar,
    ):
        for member in tar:
            path = Path(member.name)
            if path.is_absolute() or ".." in path.parts:
                raise ValueError(f"归档含越界路径 {path}")
            target = dest / path
            if member.isdir():
                target.mkdir(mode=0o700, parents=True, exist_ok=True)
            elif member.isfile():
                with tar.extractfile(member) as src, target.open("xb") as out:
                    for block in iter(lambda: src.read(1 << 20), b""):
                        out.write(block)
                        progress.update(stream.tell(), size)
                target.chmod(member.mode & 0o777)
            else:
                raise ValueError(f"归档含不支持的文件类型 {path}")


def prepare_restore(store, work, stamp, entry, stage):
    name = entry["name"]
    relative = Path(entry["pgdata"])
    if relative.is_absolute() or not relative.parts or ".." in relative.parts:
        raise ValueError(f"{name} 的 PGDATA 无效")
    report_stage(f"检查 {name} 的 Docker 镜像")
    ensure_image(entry)
    archive = work / (name + ".tar.gz")
    store.download(stamp, archive)
    if archive.stat().st_size != entry["size"] or digest(archive) != entry["sha256"]:
        raise ValueError(f"{name} 下载文件大小或 SHA-256 不一致")
    data = stage / relative
    unpack(archive, data)
    if (data / "PG_VERSION").read_text().strip() != str(int(entry["version"]) // 10000):
        raise ValueError(f"{name} PG_VERSION 与备份清单不符")
    helper(
        entry["image_id"],
        data,
        "pg_verifybackup",
        "--progress",
        "/backup",
        label=f"{name} 切换前二次校验",
    )
    helper(
        entry["image_id"],
        stage,
        "chown",
        "-R",
        "postgres:postgres",
        "/backup",
        label=f"{name} 设置文件属主",
    )
    archive.unlink()


def await_database(name, user):
    with Progress(f"{name} SQL 就绪检查"):
        start = time.monotonic()
        while time.monotonic() - start < 180:
            result = subprocess.run(
                [
                    "docker",
                    "exec",
                    "--user",
                    "postgres",
                    name,
                    "psql",
                    "-XAtw",
                    "-U",
                    user,
                    "-d",
                    "postgres",
                    "-c",
                    "SELECT NOT pg_is_in_recovery()",
                ],
                check=False,
                capture_output=True,
                text=True,
            )
            if result.returncode == 0 and result.stdout.strip() == "t":
                return
            time.sleep(2)
        raise RuntimeError(
            f"{name} 在 180 秒内未通过 SQL 就绪检查，可查看 docker logs {name}"
        )


TARGET_PARENT = Path("/efs-mi-east4-hpc/l00572796")
TARGET = {
    "postgres16": TARGET_PARENT / "BlueZoneDataPipelineDB",
    "postgres16_testenv": TARGET_PARENT / "BludZoneDBTestEnv",
}


def local_containers():
    return set(capture("docker", "ps", "-a", "--format", "{{.Names}}").splitlines())


def state_file(path, state):
    temp = path.with_suffix(".tmp")
    with temp.open("w") as f:
        json.dump(state, f)
        f.flush()
        os.fsync(f.fileno())
    temp.replace(path)
    fd = os.open(path.parent, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def previous_container(name, ident):
    return f"{name}_prior_{ident}"


def rollback(state, stage):
    LOG.warning("恢复先前的容器和挂载目录")
    ident = state["operation"]
    for name, dest in reversed(list(TARGET.items())):
        old = state["old"][name]
        names = local_containers()
        if name in names:
            current = docker_info(name)
            if (current["Config"]["Labels"] or {}).get("datainfra.restore") == ident:
                run(f"移除本次新容器 {name}", "docker", "rm", "-f", name)
            elif current["Id"] != old.get("id"):
                raise RuntimeError(f"发现非本次操作的容器 {name}，保留现场")
        prior_data = stage / (name + ".old")
        new_data = stage / name
        if prior_data.exists() or (not old["had_dir"] and not new_data.exists()):
            if dest.exists():
                dest.rename(new_data)
            if prior_data.exists():
                prior_data.rename(dest)
        renamed = previous_container(name, ident)
        if renamed in names:
            if docker_info(renamed)["Id"] != old["id"]:
                raise RuntimeError(f"{renamed} 容器身份不符")
            run("恢复容器名 " + name, "docker", "rename", renamed, name)
        if old.get("running"):
            run("恢复旧库 " + name, "docker", "start", name)


def cleanup_old(state):
    names = local_containers()
    for name, old in state["old"].items():
        prior = previous_container(name, state["operation"])
        if prior in names:
            if docker_info(prior)["Id"] != old.get("id"):
                raise RuntimeError(f"{prior} 容器身份不符")
            run("清理旧容器 " + name, "docker", "rm", prior)


def restore(store, work, panel_hook=None):
    panel = panel_hook or visualize
    report_stage("检查黄区存储挂载和上次恢复记录")
    if not TARGET_PARENT.is_dir():
        raise ValueError(f"目标存储目录尚未挂载或无法访问：{TARGET_PARENT}")
    # Sibling staging permits same-filesystem rename and rollback of both fixed paths.
    stage = TARGET_PARENT / ".datainfra-restore"
    for path in (*TARGET.values(), stage):
        if path.resolve() in (work.resolve(), *work.resolve().parents):
            raise ValueError("恢复临时目录不能位于待切换或清理的目录中")
    journal = stage / "state.json"
    if stage.exists():
        report_stage("检查并处理上次恢复的暂存目录")
        if not journal.is_file():
            raise RuntimeError(f"暂存目录缺少状态文件，请核对 {stage}")
        state = json.loads(journal.read_text())
        if state["engine"] != capture("docker", "info", "--format", "{{.ID}}"):
            raise RuntimeError(f"暂存目录属于另一台 Docker 主机：{stage}")
        if state["phase"] == "switch":
            if panel_hook:
                panel("preflight")
            rollback(state, stage)
            if panel_hook:
                panel("resume")
        elif state["phase"] == "committed":
            cleanup_old(state)
            shutil.rmtree(stage)
            LOG.info("上次恢复已通过健康检查，现已完成旧数据清理")
            return
        elif state["phase"] != "prepare":
            raise ValueError("暂存目录内的状态未知")
        shutil.rmtree(stage)

    stamp = store.latest()
    marker = work / "complete.json"
    store.download(stamp, marker)
    manifest = json.loads(marker.read_text())
    report_stage("核对目标 Docker 实例、旧容器和挂载目录")
    engine = capture("docker", "info", "--format", "{{.ID}}")
    if not engine or manifest["source_engine"] == engine:
        raise ValueError("请在目标环境运行恢复脚本，源和目标 Docker 实例必须不同")
    if (
        manifest["id"] != stamp
        or manifest["format"] not in (1, 2)
        or sorted(e["name"] for e in manifest["instances"]) != sorted(INSTANCES)
    ):
        raise ValueError("备份完成清单与所选版本或两个实例不一致")
    if manifest["format"] == 2:
        if not manifest["source_engine"] and panel_hook is None:
            raise ValueError("请通过黄区面板恢复此直连备份，以核对目标区域")
        for entry in manifest["instances"]:
            version = int(entry["version"])
            if (
                entry.get("image_id")
                or entry["image"] != f"postgres:{version // 10000}.{version % 10000}"
            ):
                raise ValueError("直连备份需要使用与源库版本一致的官方 PostgreSQL 镜像")
    LOG.info("最新完整备份 %s", stamp)
    names = local_containers()
    state = {
        "engine": engine,
        "operation": uuid.uuid4().hex[:12],
        "phase": "prepare",
        "old": {},
    }
    for name, dest in TARGET.items():
        if (
            dest.is_symlink()
            or dest.is_mount()
            or (dest.exists() and not dest.is_dir())
        ):
            raise ValueError(f"目标须为存储挂载下可重命名的数据目录：{dest}")
        old = {"had_dir": dest.exists()}
        if name in names:
            info = docker_info(name)
            if not any(
                m["Type"] == "bind"
                and Path(m["Source"]) == dest
                and (
                    m["Destination"] == MOUNT
                    or m["Destination"].startswith(MOUNT + "/")
                )
                for m in info["Mounts"]
            ):
                raise ValueError(f"旧容器 {name} 的实际挂载与 {dest} 不符")
            old.update(id=info["Id"], running=info["State"]["Running"])
        elif (
            dest.exists()
            and any(dest.iterdir())
            and not (dest / "PG_VERSION").is_file()
            and not any(dest.glob("*/docker/PG_VERSION"))
        ):
            raise ValueError(f"未识别到旧数据库，无法替换非空目录 {dest}")
        state["old"][name] = old

    stage.mkdir(mode=0o700)
    state_file(journal, state)
    try:
        for entry in manifest["instances"]:
            prepare_restore(store, work, stamp, entry, stage / entry["name"])
        panel("preflight")
        state["phase"] = "switch"
        state_file(journal, state)
        for entry in manifest["instances"]:
            name = entry["name"]
            dest = TARGET[name]
            old = state["old"][name]
            if old.get("id"):
                if old["running"]:
                    run("停止旧库 " + name, "docker", "stop", "-t", "90", name)
                run(
                    "保留旧容器以便回退",
                    "docker",
                    "rename",
                    name,
                    previous_container(name, state["operation"]),
                )
            if old["had_dir"]:
                dest.rename(stage / (name + ".old"))
            (stage / name).rename(dest)
            run(
                "启动新库 " + name,
                "docker",
                "run",
                "-d",
                "--name",
                name,
                "--label",
                "datainfra.restore=" + state["operation"],
                "--restart",
                "unless-stopped",
                "-p",
                f"{INSTANCES[name]}:5432",
                "--mount",
                f"type=bind,src={dest},dst={MOUNT}",
                "-e",
                "PGDATA=" + str(Path(MOUNT) / entry["pgdata"]),
                "-e",
                "POSTGRES_USER=" + entry["user"],
                entry["image_id"],
            )
            await_database(name, entry["user"])
        panel("start")
        state["phase"] = "committed"
        state_file(journal, state)
    except BaseException:
        if state["phase"] == "switch":
            if panel_hook:
                panel("preflight")
            rollback(state, stage)
            if panel_hook:
                panel("resume")
        elif state["phase"] == "committed":
            raise
        shutil.rmtree(stage)
        raise
    cleanup_old(state)
    shutil.rmtree(stage)
    LOG.info("两个新库及可视化检查通过，已清理本次切换的旧数据")


def load_obs_config(path, *, require_keys=True, consume_env=True):
    config = {
        "OBS_AK": "",
        "OBS_SK": "",
        "OBS_ENDPOINT": "https://obs.cn-east-3.myhuaweicloud.com",
        "OBS_BUCKET": "egodata",
    }
    if path.exists():
        for number, line in enumerate(
            path.read_text(encoding="utf-8-sig").splitlines(), 1
        ):
            match = re.fullmatch(r"\s*(?:export\s+)?(\w+)\s*=\s*(.*?)\s*", line)
            if not match or match[1] not in config:
                continue
            key, value = match.groups()
            if value.startswith(('"', "'")):
                quoted = re.fullmatch(r"""(['"])(.*?)\1\s*(?:#.*)?""", value)
                if not quoted:
                    raise ValueError(f"{path} 第 {number} 行 {key} 的引号格式有误")
                value = quoted[2]
            else:
                value = re.split(r"\s+#", value, maxsplit=1)[0].rstrip()
            if value:
                config[key] = value
    for key, value in config.items():
        config[key] = (
            os.environ.pop(key, "") if consume_env else os.getenv(key)
        ) or value
    missing = [key for key, value in config.items() if not value]
    if require_keys and missing:
        raise ValueError(f"请在 {path} 或环境变量中配置 {', '.join(missing)}")
    return config


class Store:
    prefix = "DataInfraDataBase/"

    def __init__(self, config, *, proxy=None):
        import ssl

        import certifi
        from obs import ObsClient

        cafile = ssl.get_default_verify_paths().cafile or certifi.where()
        if proxy:
            cafile = (
                os.getenv("REQUESTS_CA_BUNDLE")
                or os.getenv("CURL_CA_BUNDLE")
                or os.getenv("SSL_CERT_FILE")
                or certifi.where()
            )
        self.bucket = config["OBS_BUCKET"]
        self.client = ObsClient(
            access_key_id=config["OBS_AK"],
            secret_access_key=config["OBS_SK"],
            server=config["OBS_ENDPOINT"],
            ssl_verify=cafile,
            use_http_conns=bool(proxy),
            trust_env=bool(proxy),
        )
        if proxy:
            from base64 import b64encode

            from requests.adapters import HTTPAdapter

            host, port, user, password = proxy
            authority = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
            proxy_url = f"http://{authority}"
            token = b64encode(f"{user}:{password}".encode()).decode()

            class RestoreAdapter(HTTPAdapter):
                # Pin this job's proxy after Requests merges the environment. Only
                # the proxy receives its credentials, including UTF-8 passwords.
                def send(self, request, **kwargs):
                    kwargs["proxies"] = {"http": proxy_url, "https": proxy_url}
                    kwargs["verify"] = cafile
                    return super().send(request, **kwargs)

                def proxy_headers(self, proxy):
                    return {"Proxy-Authorization": f"Basic {token}"}

            session = self.client.session.session
            for scheme in ("http://", "https://"):
                session.adapters[scheme].close()
                session.mount(scheme, RestoreAdapter())
            LOG.info(
                "OBS 代理 %s，网络读写超时 %s 秒，SDK 最多重试 %s 次",
                authority,
                self.client.timeout,
                self.client.max_retry_count,
            )

    def close(self):
        if self.client.use_http_conns:
            self.client.session.session.close()
        self.client.close()

    @staticmethod
    def check(response):
        if not 200 <= response.status < 300:
            raise RuntimeError(
                f"OBS HTTP {response.status}, {response.errorCode}, "
                f"requestId={response.requestId}"
            )
        return response.body

    def upload(self, path, stamp):
        key = self.prefix + stamp + "/" + path.name
        with Progress("上传 " + path.name) as progress:
            if path.name == "complete.json":
                response = self.client.putFile(self.bucket, key, str(path))
            else:
                response = self.client.uploadFile(
                    self.bucket,
                    key,
                    str(path),
                    partSize=32 << 20,
                    taskNum=3,
                    checkSum=True,
                    progressCallback=progress.update,
                )
            self.check(response)
            size = self.check(
                self.client.getObjectMetadata(self.bucket, key)
            ).contentLength
            if int(size) != path.stat().st_size:
                raise RuntimeError(f"OBS 对象大小与本地不符：{key}")

    def download(self, stamp, path):
        key = self.prefix + stamp + "/" + path.name
        with Progress("下载 " + path.name) as progress:
            self.check(
                self.client.downloadFile(
                    self.bucket,
                    key,
                    str(path),
                    partSize=32 << 20,
                    taskNum=3,
                    progressCallback=progress.update,
                )
            )

    def latest(self):
        pattern = re.compile(
            re.escape(self.prefix) + r"(\d{8}T\d{12}Z-[0-9a-f]{8})/complete\.json"
        )
        marker = None
        latest = ""
        page_number = 0
        while True:
            page_number += 1
            report_stage(
                f"通过 OBS 列举 {self.prefix}（第 {page_number} 页），查找完整备份"
            )
            page = self.check(
                self.client.listObjects(self.bucket, prefix=self.prefix, marker=marker)
            )
            for obj in page.contents or []:
                match = pattern.fullmatch(obj.key)
                if match:
                    latest = max(latest, match.group(1))
            if not page.is_truncated:
                break
            next_marker = page.next_marker or page.contents[-1].key
            if next_marker == marker:
                raise RuntimeError("OBS 列表分页游标未前进")
            marker = next_marker
        if not latest:
            raise RuntimeError(f"obs://{self.bucket}/{self.prefix} 下找不到完整备份")
        return latest


def visualize(action):
    import urllib.request

    config = Path(os.environ.get("VISUALIZE_DBINFO", ROOT / "DBInfo.json"))
    settings = json.loads(config.read_text())
    for section, port in zip(("production_env", "test_env"), INSTANCES.values()):
        if int(settings[section]["port"]) != port:
            raise ValueError(f"{section} 的端口与预期的 {port} 不符，请核对 {config}")
    env = os.environ.copy()
    # start_visualize.sh starts its service with 'python' from PATH.
    for directory in (ROOT / "visualize/.venv/bin", ROOT / ".venv/bin"):
        if (directory / "python").exists():
            env["PATH"] = str(directory) + os.pathsep + env["PATH"]
            break
    if action == "preflight":
        if not (ROOT / "start_visualize.sh").is_file() or not shutil.which("curl"):
            raise RuntimeError("启动可视化需要仓库的 start_visualize.sh 和 curl")
        run(
            "检查可视化 Python 环境",
            "python",
            "-c",
            "import sys; sys.path.insert(0, sys.argv[1]); import uvicorn, app.main",
            str(ROOT / "visualize"),
            env=env,
        )
        return
    run("启动可视化", "bash", str(ROOT / "start_visualize.sh"), env=env)
    with urllib.request.urlopen(
        "http://127.0.0.1:20001/api/health", timeout=15
    ) as response:
        envs = json.load(response)["envs"]
    if not all(envs.get(key) is True for key in ("production", "test")):
        raise RuntimeError("可视化服务未同时连通两个数据库，请检查目标 DBInfo.json")
    LOG.info("可视化已连通 production 和 test")


def main():
    parser = argparse.ArgumentParser(description="DataInfra 在线物理备份与双库恢复")
    parser.add_argument("mode", choices=("backup", "restore"))
    parser.add_argument(
        "--work-dir",
        type=Path,
        default=Path(os.getenv("DB_BACKUP_WORK_DIR", "/var/tmp")),
        help="本机临时归档目录",
    )
    parser.add_argument(
        "--max-rate",
        default=os.getenv("DB_BACKUP_MAX_RATE", "32M"),
        help="仅限制 pg_basebackup 的数据库复制速率，默认 32M。OBS 上传和下载不限速",
    )
    args = parser.parse_args()
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )
    logging.getLogger("obs").setLevel(logging.WARNING)
    if os.geteuid() != 0:
        raise ValueError("请在 Docker 宿主机以 root 运行，以读取备份文件并恢复属主")
    config = load_obs_config(ROOT / ".env")
    os.umask(0o077)
    args.work_dir.mkdir(parents=True, exist_ok=True)
    lockdir = TARGET_PARENT if args.mode == "restore" else Path("/run/lock")
    with (lockdir / ".datainfra-database.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("已有任务在使用该备份或恢复位置") from None
        store = Store(config)
        try:
            with tempfile.TemporaryDirectory(
                dir=args.work_dir, prefix="datainfra-"
            ) as tmp:
                if args.mode == "backup":
                    backup(store, Path(tmp), args.max_rate)
                else:
                    restore(store, Path(tmp))
        finally:
            store.close()


if __name__ == "__main__":

    def interrupted(sig, frame):
        raise KeyboardInterrupt(f"收到信号 {sig}")

    signal.signal(signal.SIGTERM, interrupted)
    try:
        main()
    except (Exception, KeyboardInterrupt) as error:  # noqa: BLE001 -- top-level CLI status
        LOG.error("%s", error)
        sys.exit(1)
