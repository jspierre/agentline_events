"""Callback URL validation and an SSRF-safe outbound transport.

Rules (from the OpenAI MCP Events page): HTTPS only, no credentials or
fragment, resolve the host and reject non-public addresses at connection
time, connect to the validated IP while keeping the hostname for TLS,
never follow redirects, never use a proxy. Verification requests follow the
same rules. Ports other than 443 and literal IP hosts are also refused.
"""

from __future__ import annotations

import http.client
import ipaddress
import socket
import ssl
from dataclasses import dataclass
from urllib.parse import urlsplit


class CallbackRejected(Exception):
    def __init__(self, reason: str, detail: str = ""):
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason  # matches MCP data.reason vocabulary where possible


@dataclass
class Target:
    scheme: str
    host: str
    port: int
    path: str  # path + query


@dataclass
class Response:
    status: int
    body: bytes


def _is_public(ip: ipaddress._BaseAddress) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_global and not (ip.is_multicast or ip.is_reserved or ip.is_loopback
                                 or ip.is_link_local or ip.is_private or ip.is_unspecified)


def parse_callback_url(url: str, *, allowlist: list[str] | None = None, dev_allow_local: bool = False) -> Target:
    if not isinstance(url, str) or len(url) > 2048:
        raise CallbackRejected("invalid_url", "missing or too long")
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    if scheme != "https" and not (dev_allow_local and scheme == "http"):
        raise CallbackRejected("invalid_url", "callback must use https")
    if parts.username or parts.password:
        raise CallbackRejected("invalid_url", "credentials in URL are not allowed")
    if parts.fragment:
        raise CallbackRejected("invalid_url", "fragment not allowed")
    host = (parts.hostname or "").lower().rstrip(".")
    if not host:
        raise CallbackRejected("invalid_url", "missing host")
    try:
        port = parts.port or (443 if scheme == "https" else 80)
    except ValueError:
        raise CallbackRejected("invalid_url", "bad port")
    is_ip = True
    try:
        ipaddress.ip_address(host)
    except ValueError:
        is_ip = False
    if not dev_allow_local:
        if is_ip:
            raise CallbackRejected("blocked_address", "IP-literal hosts are not allowed")
        if port != 443:
            raise CallbackRejected("invalid_url", "only port 443 is allowed")
    if allowlist:
        if not any(host == a or host.endswith("." + a) for a in allowlist):
            raise CallbackRejected("blocked_address", "host not in BRIDGE_CALLBACK_HOST_ALLOWLIST")
    path = parts.path or "/"
    if parts.query:
        path += "?" + parts.query
    return Target(scheme, host, port, path)


def resolve_public(host: str, port: int, *, dev_allow_local: bool = False) -> str:
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as e:
        raise CallbackRejected("unreachable", f"DNS lookup failed ({e.errno})")
    addrs = []
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if dev_allow_local or _is_public(ip):
            addrs.append(str(ip))
        else:
            # Any non-public answer poisons the whole name (DNS rebinding defence).
            raise CallbackRejected("blocked_address", "host resolves to a non-public address")
    if not addrs:
        raise CallbackRejected("unreachable", "no addresses")
    return addrs[0]


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host, ip, port, timeout, context):
        super().__init__(host, port=port, timeout=timeout, context=context)
        self._ip = ip

    def connect(self):
        sock = socket.create_connection((self._ip, self.port), self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


class _PinnedHTTPConnection(http.client.HTTPConnection):
    def __init__(self, host, ip, port, timeout):
        super().__init__(host, port=port, timeout=timeout)
        self._ip = ip

    def connect(self):
        self.sock = socket.create_connection((self._ip, self.port), self.timeout)


class SafeTransport:
    """POSTs to a callback after validating and pinning its address."""

    def __init__(self, *, timeout: float = 10.0, allowlist: list[str] | None = None,
                 dev_allow_local: bool = False):
        self.timeout = timeout
        self.allowlist = allowlist or []
        self.dev_allow_local = dev_allow_local
        self.ctx = ssl.create_default_context()

    def validate(self, url: str) -> Target:
        return parse_callback_url(url, allowlist=self.allowlist, dev_allow_local=self.dev_allow_local)

    def post(self, url: str, headers: dict[str, str], body: bytes, max_response: int = 64 * 1024) -> Response:
        t = self.validate(url)
        ip = resolve_public(t.host, t.port, dev_allow_local=self.dev_allow_local)
        if t.scheme == "https":
            conn = _PinnedHTTPSConnection(t.host, ip, t.port, self.timeout, self.ctx)
        else:
            conn = _PinnedHTTPConnection(t.host, ip, t.port, self.timeout)
        try:
            conn.request("POST", t.path, body=body, headers=headers)
            resp = conn.getresponse()  # redirects are never followed by http.client
            data = resp.read(max_response)
            return Response(resp.status, data)
        except ssl.SSLError as e:
            raise CallbackRejected("tls_error", type(e).__name__)
        except socket.timeout:
            raise CallbackRejected("timeout", "")
        except ConnectionRefusedError:
            raise CallbackRejected("unreachable", "connection refused")
        except OSError as e:
            raise CallbackRejected("unreachable", type(e).__name__)
        finally:
            conn.close()
