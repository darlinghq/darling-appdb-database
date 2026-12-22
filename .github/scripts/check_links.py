#!/usr/bin/env python3
"""Weekly check of every version's download URL (.github/workflows/link-check.yml).

The URLs come from pull requests, so they are untrusted: only http and https
are followed, every address (of the URL and of each redirect) must be global,
and the connection goes to the address that was checked.
"""
import contextlib
import errno
import http.client
import ipaddress
import socket
import ssl
import threading
import time
from urllib.parse import quote, urlsplit

USER_AGENT = "darling-appdb-linkcheck (+https://github.com/darlinghq/darling-appdb-database)"
TIMEOUT = 20
HOST_DELAY = 1.0
DEFAULT_PORTS = {"http": 80, "https": 443}
NAT64 = ipaddress.ip_network("64:ff9b::/96")
NO_ROUTE = (errno.ENETUNREACH, errno.EHOSTUNREACH, errno.EADDRNOTAVAIL)


class Refused(Exception):
    """A URL that must not be requested."""


def blocked(address: str) -> bool:
    ip = ipaddress.ip_address(address)
    if ip.version == 6 and (ip.ipv4_mapped is not None or ip in NAT64):
        return True
    return not ip.is_global or ip.is_multicast


# http.client never reads the proxy environment variables, so the pinned
# address is the one really contacted.
class PinnedHTTPConnection(http.client.HTTPConnection):
    def __init__(self, host, ip, port, timeout):
        super().__init__(host, port, timeout=timeout)
        self.ip = ip

    def connect(self):
        self.sock = socket.create_connection((self.ip, self.port), self.timeout)


class PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host, ip, port, timeout):
        self.context = ssl.create_default_context()
        super().__init__(host, port, timeout=timeout, context=self.context)
        self.ip = ip

    def connect(self):
        sock = socket.create_connection((self.ip, self.port), self.timeout)
        self.sock = self.context.wrap_socket(sock, server_hostname=self.host)


def open_connection(scheme, host, ip, port, timeout):
    cls = PinnedHTTPSConnection if scheme == "https" else PinnedHTTPConnection
    return cls(host, ip, port, timeout)


def resolve_host(host, port):
    return [info[4][0] for info in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)]


class Net:
    """The outside world, plus the one-request-per-host throttle."""

    def __init__(self, resolve=resolve_host, connect=open_connection, sleep=time.sleep, clock=time.monotonic):
        self.resolve, self.connect, self.sleep, self.clock = resolve, connect, sleep, clock
        self._guard = threading.Lock()
        self._hosts = {}

    @contextlib.contextmanager
    def turn(self, host):
        with self._guard:
            slot = self._hosts.setdefault(host, [threading.Lock(), None])
        with slot[0]:
            if slot[1] is not None:
                wait = slot[1] + HOST_DELAY - self.clock()
                if wait > 0:
                    self.sleep(wait)
            try:
                yield
            finally:
                slot[1] = self.clock()


def split_url(url: str):
    try:
        parts = urlsplit(url)
        scheme, host = parts.scheme.lower(), parts.hostname
        if scheme not in DEFAULT_PORTS or not host:
            raise Refused("not an http or https URL")
        host = host.encode("idna").decode("ascii")
        port = parts.port or DEFAULT_PORTS[scheme]
    except ValueError as e:  # includes UnicodeError
        raise Refused("malformed URL") from e
    safe = "!$%&'()*+,/:;=?@[]-._~"
    target = quote(parts.path or "/", safe=safe)
    if parts.query:
        target += "?" + quote(parts.query, safe=safe)
    return scheme, host, port, target


def send(url: str, method: str, net: Net):
    """One request to the checked address of url: (status, response headers)."""
    scheme, host, port, target = split_url(url)
    try:
        addresses = net.resolve(host, port)
    except ValueError as e:  # UnicodeError, embedded NUL
        raise Refused("malformed host name") from e
    if any(blocked(a) for a in addresses):
        raise Refused("host resolves to a non-global address")
    headers = {"User-Agent": USER_AGENT, "Accept": "*/*", "Connection": "close"}
    if method == "GET":
        headers["Range"] = "bytes=0-0"
    errors = []
    with net.turn(host):
        for ip in sorted(addresses, key=lambda a: ":" in a):
            conn = net.connect(scheme, host, ip, port, TIMEOUT)
            try:
                conn.request(method, target, headers=headers)
                response = conn.getresponse()
                return response.status, response  # the body is never read
            except ssl.SSLError:
                raise
            except OSError as e:
                errors.append(e)
            finally:
                conn.close()
    # "Refused" only if no address failed for another reason than a missing route.
    other = [e for e in errors if not isinstance(e, ConnectionRefusedError) and e.errno not in NO_ROUTE]
    refused = [e for e in errors if isinstance(e, ConnectionRefusedError)]
    raise other[0] if other else (refused or errors)[0]
