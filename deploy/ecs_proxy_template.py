# -*- coding: utf-8 -*-
"""
通用轻量级 HTTP/HTTPS CONNECT 鉴权中转代理模板（适用于国内 ECS / VPS 中转白名单短效代理）。

特性：
1. 仅放行 80 / 443 / 9000 端口，强制开启 Basic 鉴权，防止公网代理被扫描滥用；
2. 针对工学云接口（api.moguding.net:9000），自动从环境变量 UPSTREAM_PROXY_APIS 指定的
   上游动态代理 API 拉取国内家宽 IP 进行二级 CONNECT 转发（支持多接口兜底与 45 秒会话缓存）；
3. 当短效上游 IP 到期或连接失败时，自动刷新并重试最多 3 个上游节点。

使用示例（环境变量配置）：
  export PROXY_USER="your_proxy_user"
  export PROXY_PASS="your_strong_password"
  export PROXY_PORT="18888"
  export UPSTREAM_PROXY_APIS="http://api.example.com/getip?region=province,http://api.example.com/getip"
  python3 ecs_proxy_template.py
"""
import base64
import os
import re
import select
import socket
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PROXY_USER = os.environ.get("PROXY_USER", "").strip()
PROXY_PASS = os.environ.get("PROXY_PASS", "").strip()
if not PROXY_USER or not PROXY_PASS:
    raise RuntimeError("请通过环境变量 PROXY_USER 和 PROXY_PASS 设置代理鉴权凭据，禁止空密码运行。")

USER_PASS = base64.b64encode(f"{PROXY_USER}:{PROXY_PASS}".encode("utf-8")).decode("ascii")
LISTEN_PORT = int(os.environ.get("PROXY_PORT", "18888"))
ALLOWED_PORTS = {80, 443, 9000}

# 多个上游提取 API 用英文逗号分隔（如：首选本省 API, 兜底全国 API）
UPSTREAM_URLS = [
    u.strip() for u in os.environ.get("UPSTREAM_PROXY_APIS", "").split(",") if u.strip()
]
UPSTREAM_TTL = int(os.environ.get("UPSTREAM_TTL", "45"))
TARGET_HOSTS = {"api.moguding.net"}

_lock = threading.Lock()
_cached_upstream = None
_cached_at = 0.0


def fetch_upstream(force_refresh: bool = False):
    """获取或复用缓存的上游动态代理节点 (ip, port)"""
    global _cached_upstream, _cached_at
    if not UPSTREAM_URLS:
        raise RuntimeError("未配置 UPSTREAM_PROXY_APIS 环境变量")

    with _lock:
        now = time.time()
        if not force_refresh and _cached_upstream and (now - _cached_at) < UPSTREAM_TTL:
            return _cached_upstream

        last_err = "empty"
        for api_url in UPSTREAM_URLS:
            try:
                req = urllib.request.Request(api_url, headers={"User-Agent": "Mozilla/5.0"})
                with urllib.request.urlopen(req, timeout=8) as resp:
                    text = resp.read().decode("utf-8", errors="ignore").strip()
                for line in text.splitlines():
                    line = line.strip()
                    if re.match(r"^\d+\.\d+\.\d+\.\d+:\d+$", line):
                        up_ip, up_port = line.split(":", 1)
                        _cached_upstream = (up_ip, int(up_port))
                        _cached_at = time.time()
                        return _cached_upstream
                last_err = text[:120]
            except Exception as exc:
                last_err = str(exc)
        raise RuntimeError(f"upstream proxy api failed: {last_err}")


def connect_via_upstream(target_host: str, target_port: int):
    """通过上游短效代理建立到目标主机的 CONNECT 隧道，失败时自动刷新 IP 重试"""
    last_err = None
    for attempt in range(3):
        up_ip, up_port = fetch_upstream(force_refresh=(attempt > 0))
        sock = None
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(12)
            sock.connect((up_ip, up_port))
            req = (
                f"CONNECT {target_host}:{target_port} HTTP/1.1\r\n"
                f"Host: {target_host}:{target_port}\r\n"
                f"Proxy-Connection: Keep-Alive\r\n\r\n"
            ).encode("ascii")
            sock.sendall(req)

            buf = b""
            while b"\r\n\r\n" not in buf:
                chunk = sock.recv(4096)
                if not chunk:
                    raise RuntimeError("upstream closed during CONNECT")
                buf += chunk
                if len(buf) > 16384:
                    raise RuntimeError("upstream header too large")

            head, rest = buf.split(b"\r\n\r\n", 1)
            status_line = head.split(b"\r\n", 1)[0].decode("iso-8859-1", errors="ignore")
            if " 200 " not in status_line and not status_line.endswith(" 200"):
                raise RuntimeError(f"upstream rejected CONNECT: {status_line}")
            return sock, rest
        except Exception as exc:
            last_err = f"{up_ip}:{up_port} -> {exc}"
            if sock:
                try:
                    sock.close()
                except Exception:
                    pass
    raise RuntimeError(last_err)


class ProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):
        pass

    def _check_auth(self) -> bool:
        auth = self.headers.get("Proxy-Authorization", "")
        if auth == f"Basic {USER_PASS}":
            return True
        self.send_response(407)
        self.send_header("Proxy-Authenticate", 'Basic realm="GXYProxy"')
        self.send_header("Content-Length", "0")
        self.end_headers()
        return False

    def do_CONNECT(self):
        if not self._check_auth():
            return
        host, _, port_str = self.path.partition(":")
        port = int(port_str or 443)
        if port not in ALLOWED_PORTS:
            self.send_error(403, f"Port {port} not allowed")
            return

        extra = b""
        try:
            if UPSTREAM_URLS and (host in TARGET_HOSTS or port == 9000):
                remote, extra = connect_via_upstream(host, port)
            else:
                remote = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                remote.settimeout(12)
                remote.connect((socket.gethostbyname(host), port))
        except Exception as exc:
            self.send_error(502, str(exc))
            return

        self.send_response(200, "Connection Established")
        self.end_headers()
        if extra:
            self.connection.sendall(extra)

        conns = [self.connection, remote]
        try:
            while True:
                readable, _, _ = select.select(conns, [], [], 60)
                if not readable:
                    break
                for sock in readable:
                    data = sock.recv(65536)
                    if not data:
                        return
                    target = remote if sock is self.connection else self.connection
                    target.sendall(data)
        except Exception:
            pass
        finally:
            try:
                remote.close()
            except Exception:
                pass


if __name__ == "__main__":
    ThreadingHTTPServer.allow_reuse_address = True
    server = ThreadingHTTPServer(("0.0.0.0", LISTEN_PORT), ProxyHandler)
    print(f"GXYProxy listening on 0.0.0.0:{LISTEN_PORT}")
    server.serve_forever()
