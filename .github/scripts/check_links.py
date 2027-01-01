#!/usr/bin/env python3
"""Weekly check of every version's download URL (.github/workflows/link-check.yml).

The URLs come from pull requests, so they are untrusted: only http and https
are followed, every address (of the URL and of each redirect) must be global,
and the connection goes to the address that was checked.
"""
import argparse
import concurrent.futures
import contextlib
import errno
import glob
import hashlib
import http.client
import io
import ipaddress
import json
import math
import os
import re
import socket
import ssl
import sys
import threading
import time
from dataclasses import dataclass
from urllib.parse import quote, urljoin, urlsplit

USER_AGENT = "darling-appdb-linkcheck (+https://github.com/darlinghq/darling-appdb-database)"
TIMEOUT = 20
REQUEST_DEADLINE = 30
RUN_DEADLINE = 35 * 60  # below the job's timeout-minutes, so the report still gets written
BODY_LIMIT = 60000  # GitHub rejects issue bodies and comments over 65536 characters
RETRIES = 2
MAX_REDIRECTS = 5
HOST_DELAY = 1.0
FILE_EXTENSIONS = (".zip", ".dmg", ".sit", ".hqx", ".pkg", ".gz", ".xz", ".dsk")
DEFAULT_PORTS = {"http": 80, "https": 443}
# IPv6 prefixes that carry an IPv4 address: compatible, mapped, SIIT, NAT64.
EMBEDDED_V4 = [ipaddress.ip_network(n) for n in ("::/96", "::ffff:0:0/96", "::ffff:0:0:0/96", "64:ff9b::/96")]
NO_ROUTE = (errno.ENETUNREACH, errno.EHOSTUNREACH, errno.EADDRNOTAVAIL)


class Refused(Exception):
    """A URL that must not be requested."""


class Unreached(Exception):
    """Given up without an answer: run deadline, or a host that already timed out."""


def blocked(address: str) -> bool:
    ip = ipaddress.ip_address(address)
    if ip.version == 6 and any(ip in n for n in EMBEDDED_V4):
        return True
    return not ip.is_global or ip.is_multicast


class TimedReader(io.RawIOBase):
    def __init__(self, sock, left):
        self.sock, self.left = sock, left

    def readable(self):
        return True

    def readinto(self, buffer):
        self.sock.settimeout(self.left())
        return self.sock.recv_into(buffer)


class TimedSocket:
    """What http.client needs of a socket, with every wait bounded by left(),
    so a server that drips bytes cannot outlast the deadline."""

    def __init__(self, sock, left):
        self.sock, self.left = sock, left

    def sendall(self, data):
        self.sock.settimeout(self.left())
        self.sock.sendall(data)

    def makefile(self, *args):
        return io.BufferedReader(TimedReader(self.sock, self.left))

    def close(self):
        self.sock.close()


# http.client never reads the proxy environment variables, so the pinned
# address is the one really contacted.
class PinnedHTTPConnection(http.client.HTTPConnection):
    def __init__(self, host, ip, port, left):
        super().__init__(host, port)
        self.ip, self.left = ip, left

    def connect(self):
        self.sock = TimedSocket(socket.create_connection((self.ip, self.port), self.left()), self.left)


class PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host, ip, port, left):
        self.context = ssl.create_default_context()
        super().__init__(host, port, context=self.context)
        self.ip, self.left = ip, left

    def connect(self):
        sock = socket.create_connection((self.ip, self.port), self.left())
        sock.settimeout(self.left())  # bounds the whole handshake
        self.sock = TimedSocket(self.context.wrap_socket(sock, server_hostname=self.host), self.left)


def open_connection(scheme, host, ip, port, left):
    cls = PinnedHTTPSConnection if scheme == "https" else PinnedHTTPConnection
    return cls(host, ip, port, left)


def resolve_host(host, port):
    return [info[4][0] for info in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)]


class Net:
    """The outside world, plus what one run shares: the per-host throttle, the
    hosts that timed out and the run deadline."""

    def __init__(self, resolve=resolve_host, connect=open_connection, sleep=time.sleep, clock=time.monotonic):
        self.resolve, self.connect, self.sleep, self.clock = resolve, connect, sleep, clock
        self._guard = threading.Lock()
        self._hosts = {}
        self.end = clock() + RUN_DEADLINE
        self.timed_out = {}  # host -> the URL that may still retry it

    def give_up(self, host, origin):
        if self.clock() >= self.end:
            raise Unreached("run deadline reached")
        if self.timed_out.get(host, origin) != origin:
            raise Unreached("host timed out earlier in this run")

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


class Budget:
    """Wall-clock allowance of one request across connect, TLS, reads, redirects
    and all addresses. Waiting for the host's turn does not count."""

    def __init__(self, net):
        self.net, self.spent, self.since = net, 0.0, 0.0

    @contextlib.contextmanager
    def running(self):
        self.since = self.net.clock()
        try:
            yield
        finally:
            self.spent += self.net.clock() - self.since

    def left(self) -> float:
        now = self.net.clock()
        left = min(REQUEST_DEADLINE - self.spent - (now - self.since), self.net.end - now)
        if left <= 0:
            raise socket.timeout("deadline")
        return min(left, TIMEOUT)


def split_url(url: str):
    try:
        url.encode("utf-8")  # a lone surrogate from JSON is not a URL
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


def send(url: str, method: str, net: Net, budget=None, origin=None):
    """One request to the checked address of url: (status, response headers)."""
    budget, origin = budget or Budget(net), origin or url
    scheme, host, port, target = split_url(url)
    net.give_up(host, origin)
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
        net.give_up(host, origin)
        with budget.running():
            for ip in sorted(addresses, key=lambda a: ":" in a):
                conn = net.connect(scheme, host, ip, port, budget.left)
                try:
                    conn.request(method, target, headers=headers)
                    response = conn.getresponse()
                    return response.status, response  # the body is never read
                except OSError as e:
                    errors.append(e)
                finally:
                    conn.close()
        # "Refused" only if no address failed for another reason than a missing route.
        other = [e for e in errors if not isinstance(e, ConnectionRefusedError) and e.errno not in NO_ROUTE]
        refused = [e for e in errors if isinstance(e, ConnectionRefusedError)]
        error = other[0] if other else (refused or errors)[0]
        if isinstance(error, socket.timeout) and net.clock() < net.end:
            net.timed_out.setdefault(host, origin)
        raise error


def fetch(url: str, method: str, net: Net):
    budget, origin = Budget(net), url
    for _ in range(MAX_REDIRECTS + 1):
        status, response = send(url, method, net, budget, origin)
        location = response.getheader("Location")
        if status not in (301, 302, 303, 307, 308) or not location:
            break
        try:
            url = urljoin(url, location)
        except ValueError as e:
            raise Refused("malformed redirect") from e
    return status, response  # still a 3xx after MAX_REDIRECTS


@dataclass
class Result:
    kind: str  # ok, webpage, dead, unverified, unreachable or skipped
    detail: str
    retry: bool = False
    retry_after: float = 0


def classify(url: str, status: int, response) -> Result:
    detail = "HTTP %d" % status
    retry = status == 429 or status >= 500
    after = str(response.getheader("Retry-After") or "")
    after = min(int(after), 60) if after.isdigit() else 0
    if response.getheader("cf-mitigated") == "challenge":
        return Result("unverified", detail + " (Cloudflare challenge)")
    if 200 <= status < 300:
        page = str(response.getheader("Content-Type") or "").lower().startswith("text/html")
        if page and urlsplit(url).path.lower().endswith(FILE_EXTENSIONS):
            return Result("webpage", detail + " text/html")
        return Result("ok", detail)
    if status in (404, 410):
        return Result("dead", detail)
    if status in (401, 403, 429, 451):
        return Result("unverified", detail, retry, after)
    return Result("unreachable", detail, retry, after)


def attempt(url: str, net: Net) -> Result:
    try:
        status, response = fetch(url, "HEAD", net)
        if not 200 <= status < 300:
            status, response = fetch(url, "GET", net)
    except Refused as e:
        return Result("skipped", str(e))
    except Unreached as e:
        return Result("unreachable", str(e))
    except socket.gaierror as e:
        kind = "unreachable" if e.errno == socket.EAI_AGAIN else "dead"
        return Result(kind, "DNS failure", True)
    except ConnectionRefusedError:
        return Result("dead", "connection refused", True)
    except ssl.SSLError:
        return Result("unreachable", "TLS error")
    except socket.timeout:
        return Result("unreachable", "timeout", True)
    except OSError as e:
        return Result("unreachable", "network error: %s" % type(e).__name__, True)
    except http.client.HTTPException as e:
        return Result("unreachable", "bad response: %s" % type(e).__name__)
    return classify(url, status, response)


def probe(url: str, net: Net) -> Result:
    for retry in range(RETRIES + 1):
        result = attempt(url, net)
        delay = result.retry_after or 2 ** (retry + 1)
        if not result.retry or retry == RETRIES or net.clock() + delay >= net.end:
            break
        net.sleep(delay)
    return result


STATE_PREFIX = "<!-- appdb-linkcheck-state: "
MARKER = "<!-- appdb-linkcheck -->"
STATE_RE = re.compile(re.escape(STATE_PREFIX) + r"(\{.*?\}) -->")
WORKERS = 8
SECTIONS = [
    ("dead", "Dead (two runs in a row)"),
    ("suspect", "Suspect (failed once, checked again next run)"),
    ("webpage", "Serves a web page, check by hand"),
    ("unreachable", "Unreachable"),
    ("unverified", "Cannot verify"),
    ("skipped", "Not checked"),
]


def safe(text: str) -> str:
    """PR-controlled text as a code span: no mentions or markup."""
    return "`%s`" % re.sub(r"[\r\n<>`\ud800-\udfff]", "", text)[:300]


def state_key(url: str) -> str:
    return hashlib.sha256(json.dumps(url).encode("ascii")).hexdigest()[:16]


def load_links(root: str) -> dict:
    """URL -> the version files that use it."""
    pattern = os.path.join("data", "software", "*", "*", "*", "versions", "*", "index.json")
    paths = sorted(glob.glob(pattern, root_dir=root))
    if not paths:
        raise SystemExit("no version files found under %s" % root)
    links = {}
    for path in paths:
        with open(os.path.join(root, path), encoding="utf-8") as f:
            url = json.load(f)["download"]
        if not isinstance(url, str):
            raise SystemExit("download is not a string in %s" % path)
        links.setdefault(url, []).append(path)
    return links


def load_state(body: str) -> dict:
    """The state block of the previous report; an empty body is a first run."""
    if not body.strip():
        return {}
    found = STATE_RE.findall(body)
    if len(found) != 1:
        raise SystemExit("unreadable state block in the previous report")
    try:
        state = json.loads(found[0])
    except ValueError as e:
        raise SystemExit("unreadable state block in the previous report") from e
    if not all(v in ("suspect", "dead") for v in state.values()):
        raise SystemExit("unreadable state block in the previous report")
    return state


def next_state(previous, kind: str):
    if kind == "dead":
        return "dead" if previous else "suspect"
    if kind in ("ok", "webpage"):
        return None
    # An inconclusive answer keeps a reported link reported, so that it is not
    # announced twice; a suspect needs two failures in a row.
    return "dead" if previous == "dead" else None


def entry(url: str, result: Result, files: list) -> str:
    return "- %s (%s): %s" % (safe(url), result.detail, ", ".join(safe(f) for f in files))


def capped(head: list, blocks: list, limit: float = BODY_LIMIT) -> str:
    """head, then the (heading, entries) blocks in order until limit; the rest is counted."""
    text, omitted = "".join(line + "\n" for line in head), 0
    for heading, entries in blocks:
        for i, line in enumerate(entries):
            more = "".join(x + "\n" for x in (heading if i == 0 else []) + [line])
            if omitted or len(text) + len(more) > limit - 100:  # room for the count
                omitted += 1
            else:
                text += more
    if omitted:
        text += "\nand %d more (see the run summary)\n" % omitted
    return text


def report(links: dict, results: dict, previous: dict):
    """(body.md, comment.md, summary.md) for this run; the summary is never cut."""
    state, sections, new = {}, {}, []
    for url, files in links.items():
        result, key = results[url], state_key(url)
        now = next_state(previous.get(key), result.kind)
        section = result.kind
        if now:
            state[key] = now
        if result.kind == "dead":
            section = now
            if now == "dead" and previous.get(key) != "dead":
                new.append(entry(url, result, files))
        if section != "ok":
            sections.setdefault(section, []).append(entry(url, result, files))
    head = [MARKER, "%s%s -->" % (STATE_PREFIX, json.dumps(state, sort_keys=True)),
            "Weekly check of the download links: %d URLs, %d answered normally. This text is rewritten on every run."
            % (len(links), sum(r.kind == "ok" for r in results.values()))]
    blocks = [(["", "### %s (%d)" % (title, len(sections[s])), ""], sections[s])
              for s, title in SECTIONS if s in sections]
    comment = capped(["Newly confirmed dead download links:", ""], [([], new)]) if new else ""
    return capped(head, blocks), comment, capped(head, blocks, math.inf)


def main(argv=None, net=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--previous", help="file holding the current body of the tracking issue")
    parser.add_argument("--root", default=".", help="repository root; body.md, comment.md and summary.md are written there")
    args = parser.parse_args(argv)
    previous = {}
    if args.previous:
        with open(args.previous, encoding="utf-8") as f:
            previous = load_state(f.read())
    links = load_links(args.root)
    net = net or Net()
    with concurrent.futures.ThreadPoolExecutor(WORKERS) as pool:
        results = dict(zip(links, pool.map(lambda url: probe(url, net), links)))
    for name, text in zip(("body.md", "comment.md", "summary.md"), report(links, results, previous)):
        with open(os.path.join(args.root, name), "w", encoding="utf-8") as f:
            f.write(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
