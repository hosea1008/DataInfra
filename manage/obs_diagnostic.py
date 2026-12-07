"""Read-only check using the same OBS transport and credentials as a yellow-zone restore."""

import json
import sys
import time
from contextlib import closing

from manage.database_backup import Store


def diagnose(config, proxy, log):
    start = time.monotonic()
    log(f"通过 HTTP 代理 {proxy[0]}:{proxy[1]} 连接 OBS")
    with closing(Store(config, proxy=proxy)) as store:
        client = store.client
        client.timeout, client.max_retry_count = 5, 0
        log(
            f"使用恢复客户端列举 obs://{store.bucket}/{store.prefix}（最多 1 个对象），CA 文件 {client.ssl_verify}"
        )
        result = client.listObjects(store.bucket, prefix=store.prefix, max_keys=1)
        elapsed = time.monotonic() - start
        if not 200 <= result.status < 300:
            log(
                f"[{elapsed:.1f}s] OBS HTTP {result.status}，错误码 {result.errorCode}，requestId={result.requestId}"
            )
            return False
        log(
            f"[{elapsed:.1f}s] OBS HTTP {result.status}，列举成功，本页返回 {len(result.body.contents or [])} 个对象"
        )
        return True


if __name__ == "__main__":
    config, proxy = json.load(sys.stdin)
    try:
        success = diagnose(config, proxy, lambda line: print(line, flush=True))
    except Exception as exc:  # noqa: BLE001 -- SDK wraps Requests exceptions, which can contain credentials
        reason = str(exc).lower()
        if "certificate_verify_failed" in reason:
            print("OBS TLS 验证失败，请核对面板启动环境的 CA 证书包。")
        elif "407" in reason and "proxy" in reason:
            print("代理拒绝 CONNECT，HTTP 407，请核对代理用户名和密码。")
        elif "timed out" in reason:
            print("连接或读取 OBS 超时。")
        elif "proxy" in reason:
            print("代理连接失败，请检查代理地址、DNS 和端口。")
        else:
            print(f"OBS 请求失败（{type(exc).__name__}），请检查面板配置。")
        sys.exit(1)
    sys.exit(0 if success else 1)
