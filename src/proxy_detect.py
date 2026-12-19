from __future__ import annotations

import http.client
import os
import re
import socket
import ssl
import urllib.parse
import urllib.request
from typing import Any, Optional, Tuple

try:
    import winreg
except ImportError:  # pragma: no cover
    winreg = None


def normalize_proxy_url(raw: str) -> str:
    """Normalize a proxy string into scheme://host:port (or empty string)."""
    val = (raw or "").strip()
    if not val:
        return ""

    # Handle Windows per-protocol proxy strings like:
    # "http=127.0.0.1:7897;https=127.0.0.1:7897;socks=127.0.0.1:7897"
    if "=" in val and "://" not in val:
        parts = {}
        for item in val.split(";"):
            item = item.strip()
            if "=" in item:
                k, v = item.split("=", 1)
                parts[k.strip().lower()] = v.strip()
        if "socks" in parts:
            val = f"socks5://{parts['socks']}"
        elif "socks5" in parts:
            val = f"socks5://{parts['socks5']}"
        elif "https" in parts:
            val = f"http://{parts['https']}"
        elif "http" in parts:
            val = f"http://{parts['http']}"
        else:
            val = next(iter(parts.values()), "")

    if not val:
        return ""

    if "://" not in val:
        val = f"http://{val}"

    # Normalize socks5h -> socks5 for tdl compatibility
    if val.lower().startswith("socks5h://"):
        val = "socks5://" + val[len("socks5h://") :]
    elif val.lower().startswith("https://"):
        val = "http://" + val[len("https://") :]

    return val.rstrip("/")


def is_port_open(host: str, port: int, timeout: float = 0.4) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def test_proxy_connectivity(proxy_url: str) -> Tuple[bool, str]:
    """Verify the proxy address parses cleanly and accepts TCP connections."""
    norm = normalize_proxy_url(proxy_url)
    if not norm:
        return True, "未配置代理（直连模式）"
    parsed = urllib.parse.urlparse(norm)
    if not parsed.hostname or not parsed.port:
        return False, f"代理格式无效：{proxy_url}"
    if is_port_open(parsed.hostname, parsed.port, timeout=1.0):
        return True, f"代理端口可达：{norm}"
    return False, f"无法连接代理 {parsed.hostname}:{parsed.port}，请确认代理软件已启动"


def detect_windows_proxy() -> str:
    """Auto-detect system proxy from Windows registry, env vars, or common local ports."""
    # 1. Windows Registry Internet Settings
    if winreg is not None:
        try:
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Internet Settings",
            ) as key:
                enabled, _ = winreg.QueryValueEx(key, "ProxyEnable")
                server, _ = winreg.QueryValueEx(key, "ProxyServer")
                if enabled and server:
                    return normalize_proxy_url(str(server))
        except OSError:
            pass

    # 2. Environment variables
    for env_key in ("ALL_PROXY", "HTTPS_PROXY", "HTTP_PROXY", "all_proxy", "https_proxy", "http_proxy"):
        val = os.environ.get(env_key, "").strip()
        if val:
            return normalize_proxy_url(val)

    # 3. Probe common Clash / Mihomo / v2rayN local ports
    common_ports = [
        (7897, "http"),
        (7890, "http"),
        (7891, "socks5"),
        (10809, "http"),
        (10808, "socks5"),
        (1080, "socks5"),
        (20171, "http"),
    ]
    for port, scheme in common_ports:
        if is_port_open("127.0.0.1", port):
            return f"{scheme}://127.0.0.1:{port}"

    return ""


def parse_proxy_for_telethon(proxy_url: str) -> Optional[tuple]:
    """Convert normalized proxy URL to PySocks tuple for Telethon."""
    norm = normalize_proxy_url(proxy_url)
    if not norm:
        return None
    import socks  # type: ignore

    parsed = urllib.parse.urlparse(norm)
    scheme = (parsed.scheme or "http").lower()
    if scheme in ("socks5", "socks5h"):
        ptype = socks.SOCKS5
    elif scheme == "socks4":
        ptype = socks.SOCKS4
    else:
        ptype = socks.HTTP

    if parsed.username or parsed.password:
        return (ptype, parsed.hostname, parsed.port, True, parsed.username, parsed.password)
    return (ptype, parsed.hostname, parsed.port)


def build_urllib_proxy_opener(proxy_url: str) -> urllib.request.OpenerDirector:
    """Build a urllib OpenerDirector honoring HTTP or SOCKS4/SOCKS5 proxy URLs."""
    norm = normalize_proxy_url(proxy_url)
    if not norm:
        return urllib.request.build_opener(urllib.request.ProxyHandler({}))

    parsed = urllib.parse.urlparse(norm)
    scheme = (parsed.scheme or "http").lower()

    if scheme in ("socks5", "socks5h", "socks4"):
        try:
            import socks  # type: ignore

            proxy_type = socks.SOCKS4 if scheme == "socks4" else socks.SOCKS5
            proxy_host = parsed.hostname or "127.0.0.1"
            proxy_port = parsed.port or 1080
            proxy_user = parsed.username
            proxy_pass = parsed.password

            class _SocksHTTPConnection(http.client.HTTPConnection):
                def connect(self) -> None:
                    self.sock = socks.create_connection(
                        (self.host, self.port),
                        timeout=self.timeout,
                        proxy_type=proxy_type,
                        proxy_addr=proxy_host,
                        proxy_port=proxy_port,
                        proxy_rdns=True,
                        proxy_username=proxy_user,
                        proxy_password=proxy_pass,
                    )

            class _SocksHTTPSConnection(http.client.HTTPSConnection):
                def connect(self) -> None:
                    raw_sock = socks.create_connection(
                        (self.host, self.port),
                        timeout=self.timeout,
                        proxy_type=proxy_type,
                        proxy_addr=proxy_host,
                        proxy_port=proxy_port,
                        proxy_rdns=True,
                        proxy_username=proxy_user,
                        proxy_password=proxy_pass,
                    )
                    ctx = self._context if hasattr(self, "_context") else ssl.create_default_context()
                    self.sock = ctx.wrap_socket(raw_sock, server_hostname=self.host)

            class _SocksHTTPHandler(urllib.request.HTTPHandler):
                def http_open(self, req: Any) -> Any:
                    return self.do_open(_SocksHTTPConnection, req)

            class _SocksHTTPSHandler(urllib.request.HTTPSHandler):
                def https_open(self, req: Any) -> Any:
                    return self.do_open(_SocksHTTPSConnection, req)

            return urllib.request.build_opener(
                urllib.request.ProxyHandler({}),
                _SocksHTTPHandler(),
                _SocksHTTPSHandler(),
            )
        except ImportError:
            pass

    return urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": norm, "https": norm})
    )


def parse_port_from_url(proxy_url: str) -> Optional[int]:
    m = re.search(r":(\d+)(?:/|$)", proxy_url or "")
    return int(m.group(1)) if m else None
