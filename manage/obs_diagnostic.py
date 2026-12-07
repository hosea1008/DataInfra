"""Read-only OBS connection check run by the yellow-zone panel in a time-limited process."""

import http.client
import json
import socket
import ssl
import sys
import time
from base64 import b64encode
from contextlib import closing

from manage.database_backup import Store


def diagnose(config, proxy, log):
    started = time.monotonic()

    def step(message):
        log(f"[{time.monotonic() - started:.1f}s] {message}")

    host, port, user, password = proxy
    step("加载 OBS 客户端和 CA 证书包")
    store = Store(config, proxy=proxy)
    with closing(store.client) as client:
        client.timeout, client.max_retry_count = 5, 0
        target = client.calling_format.get_server(client.server, store.bucket)
        step(f"解析代理 DNS 并连接 TCP {host}:{port}")
        with socket.create_connection((host, port), timeout=5) as sock:
            step(f"代理 TCP 已连接。请求 CONNECT 隧道至 {target}:{client.port}")
            authority = f"{target}:{client.port}"
            token = b64encode(f"{user}:{password}".encode()).decode()
            sock.sendall(
                (
                    f"CONNECT {authority} HTTP/1.1\r\nHost: {authority}\r\n"
                    f"Proxy-Authorization: Basic {token}\r\n\r\n"
                ).encode("ascii")
            )
            with http.client.HTTPResponse(sock) as response:
                response.begin()
                if response.status != 200:
                    hint = "，请核对代理用户名和密码" if response.status == 407 else ""
                    step(f"代理拒绝 CONNECT，HTTP {response.status}{hint}")
                    return False
            step("代理隧道已建立")
            if client.is_secure:
                step(f"验证 OBS TLS 证书，CA 文件 {client.ssl_verify}")
                context = ssl.create_default_context(cafile=client.ssl_verify)
                with context.wrap_socket(sock, server_hostname=target) as tls:
                    step(f"TLS 验证通过（{tls.version()}）")
        step(f"用本次 AK/SK 列举 obs://{store.bucket}/{store.prefix}（最多 1 个对象）")
        result = client.listObjects(store.bucket, prefix=store.prefix, max_keys=1)
        if not 200 <= result.status < 300:
            step(
                f"OBS HTTP {result.status}，错误码 {result.errorCode}，requestId={result.requestId}"
            )
            return False
        step(
            f"OBS HTTP {result.status}，列举成功，本页返回 {len(result.body.contents or [])} 个对象"
        )
        return True


if __name__ == "__main__":
    config, proxy = json.load(sys.stdin)
    try:
        success = diagnose(config, proxy, lambda line: print(line, flush=True))
    except ssl.SSLCertVerificationError as exc:
        print(
            f"TLS 验证失败：{exc.verify_message}。请核对面板进程的 SSL_CERT_FILE 和证书链。"
        )
    except socket.gaierror:
        print("DNS 解析失败，请检查面板所在主机的代理域名解析。")
    except TimeoutError:
        print("网络操作超时，请检查上一步显示的目标。")
    except OSError as exc:
        print(f"连接失败（{type(exc).__name__}，errno={exc.errno}），请检查上一步。")
    except Exception as exc:  # noqa: BLE001 -- do not return arbitrary SDK messages with credentials
        print(f"诊断失败（{type(exc).__name__}），请检查上一步。")
    else:
        sys.exit(0 if success else 1)
    sys.exit(1)
