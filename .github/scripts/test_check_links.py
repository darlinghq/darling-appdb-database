"""Tests for check_links.py. No test touches the network: the resolver, the
connection and the sleeps are injected, and the pinned connection classes are
tested with a patched socket."""
import errno
import io
import json
import os
import re
import socket
import ssl
import tempfile
import unittest
from unittest import mock

import check_links as c

PUBLIC = "93.184.216.34"


class FakeResponse:
    def __init__(self, status, headers=None):
        self.status = status
        self.headers = {k.lower(): v for k, v in (headers or {}).items()}

    def getheader(self, name, default=None):
        return self.headers.get(name.lower(), default)


class Slow:
    def __init__(self, seconds, reply=200):
        self.seconds, self.reply = seconds, reply


class FakeNet(c.Net):
    """routes: url -> list of replies (the last one repeats); a reply is a
    status, a (status, headers) pair, an exception, or a dict by method."""

    def __init__(self, routes, hosts=None):
        self.routes = {k: list(v) if isinstance(v, list) else [v] for k, v in routes.items()}
        self.hosts = hosts or {}
        self.calls, self.pinned, self.sleeps = [], [], []
        self.now = 0.0
        super().__init__(resolve=self.fake_resolve, connect=self.fake_connect,
                         sleep=self.fake_sleep, clock=lambda: self.now)

    def fake_sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds

    def fake_resolve(self, host, port):
        got = self.hosts.get(host, [PUBLIC])
        if isinstance(got, Exception):
            raise got
        return got

    def fake_connect(self, scheme, host, ip, port, left):
        net = self

        class Conn:
            def request(self, method, target, headers):
                default = port == {"http": 80, "https": 443}[scheme]
                url = "%s://%s%s%s" % (scheme, host, "" if default else ":%d" % port, target)
                net.calls.append((method, url, headers))
                net.pinned.append((host, ip))
                replies = net.routes[url]
                reply = replies.pop(0) if len(replies) > 1 else replies[0]
                if isinstance(reply, dict):
                    reply = reply[method]
                if isinstance(reply, Slow):
                    net.now += reply.seconds
                    left()  # what the real socket does before its next wait
                    reply = reply.reply
                if isinstance(reply, Exception):
                    raise reply
                self.reply = reply

            def getresponse(self):
                if isinstance(self.reply, tuple):
                    return FakeResponse(*self.reply)
                return FakeResponse(self.reply)

            def close(self):
                pass

        return Conn()

    def methods(self):
        return [m for m, _, _ in self.calls]


def redirect(to, status=302):
    return (status, {"Location": to})


class AddressTest(unittest.TestCase):
    def test_non_global_addresses_are_blocked(self):
        for addr in ["127.0.0.1", "10.1.2.3", "192.168.0.1", "172.16.0.1", "169.254.169.254",
                     "100.64.0.1", "0.0.0.0", "224.0.0.1", "::1", "::", "fe80::1", "fc00::1",
                     "ff0e::1", "::ffff:127.0.0.1", "::ffff:93.184.216.34", "64:ff9b::7f00:1",
                     "64:ff9b::5db8:d822", "::127.0.0.1", "::93.184.216.34", "::ffff:0:127.0.0.1",
                     "::ffff:0:93.184.216.34"]:
            self.assertTrue(c.blocked(addr), addr)

    def test_global_addresses_pass(self):
        for addr in [PUBLIC, "8.8.8.8", "2606:4700::1111"]:
            self.assertFalse(c.blocked(addr), addr)


class SendTest(unittest.TestCase):
    def send(self, url, routes, hosts=None):
        self.net = FakeNet(routes, hosts)
        return c.send(url, "HEAD", self.net)[0]

    def test_request_goes_to_the_checked_address(self):
        self.assertEqual(self.send("http://a.test/x", {"http://a.test/x": 200}), 200)
        self.assertEqual(self.net.pinned, [("a.test", PUBLIC)])
        self.assertEqual(self.net.calls[0][2]["User-Agent"], c.USER_AGENT)

    def test_refused_without_a_request(self):
        for url in ["file:///etc/passwd", "ftp://a.test/x", "http://", "http://a.test:99999/x",
                    "http://[::1/x"]:
            with self.assertRaises(c.Refused, msg=url):
                self.send(url, {})
            self.assertEqual(self.net.calls, [])

    def test_non_global_host_is_not_contacted(self):
        for addrs in [["127.0.0.1"], ["10.0.0.1"], ["169.254.169.254"], [PUBLIC, "192.168.1.1"]]:
            with self.assertRaises(c.Refused, msg=addrs):
                self.send("http://evil.test/x", {}, {"evil.test": addrs})
            self.assertEqual(self.net.calls, [])

    def test_host_is_idna_encoded(self):
        self.assertEqual(self.send("http://b\u00fccher.test/x", {"http://xn--bcher-kva.test/x": 200}), 200)

    def test_url_is_percent_encoded(self):
        url = "http://a.test/a b\u00e9?q=1%202&r=[3]"
        self.assertEqual(self.send(url, {"http://a.test/a%20b%C3%A9?q=1%202&r=[3]": 200}), 200)

    def test_ipv4_is_tried_first(self):
        self.send("http://a.test/x", {"http://a.test/x": 200}, {"a.test": ["2606:4700::1111", PUBLIC]})
        self.assertEqual(self.net.pinned, [("a.test", PUBLIC)])

    def test_next_address_is_tried(self):
        self.send("http://a.test/x", {"http://a.test/x": [OSError("x"), 200]}, {"a.test": [PUBLIC, "8.8.8.8"]})
        self.assertEqual([ip for _, ip in self.net.pinned], [PUBLIC, "8.8.8.8"])

    def test_refused_only_when_every_address_refuses(self):
        hosts = {"a.test": [PUBLIC, "2606:4700::1111"]}
        refused, noroute = ConnectionRefusedError(), OSError(errno.ENETUNREACH, "no route")
        for replies, want in [([refused, noroute], ConnectionRefusedError), ([refused, socket.timeout()], socket.timeout),
                              ([noroute, noroute], OSError)]:
            with self.assertRaises(want):
                self.send("http://a.test/x", {"http://a.test/x": list(replies)}, hosts)

    def test_one_second_between_requests_to_a_host(self):
        net = FakeNet({"http://a.test/x": 200, "http://a.test/y": 200, "http://b.test/x": 200})
        for url in ["http://a.test/x", "http://b.test/x", "http://a.test/y"]:
            c.send(url, "HEAD", net)
        self.assertEqual(net.sleeps, [1.0])


class ProbeTest(unittest.TestCase):
    def probe(self, url, routes, hosts=None):
        self.net = FakeNet(routes, hosts)
        return c.probe(url, self.net)

    def test_head_ok_needs_no_get(self):
        self.assertEqual(self.probe("http://a.test/x.zip", {"http://a.test/x.zip": 200}).kind, "ok")
        self.assertEqual(self.net.methods(), ["HEAD"])
        self.assertEqual(self.net.calls[0][2]["User-Agent"], c.USER_AGENT)

    def test_head_405_then_ranged_get_206(self):
        got = self.probe("http://a.test/x", {"http://a.test/x": {"HEAD": 405, "GET": 206}})
        self.assertEqual(got.kind, "ok")
        self.assertEqual(self.net.methods(), ["HEAD", "GET"])
        self.assertEqual(self.net.calls[1][2]["Range"], "bytes=0-0")

    def test_classes(self):
        cases = {404: "dead", 410: "dead", 401: "unverified", 403: "unverified", 429: "unverified",
                 451: "unverified", 400: "unreachable", 500: "unreachable", 503: "unreachable",
                 (403, (("cf-mitigated", "challenge"),)): "unverified",
                 (404, (("cf-mitigated", "challenge"),)): "unverified"}
        for reply, kind in cases.items():
            if isinstance(reply, tuple):
                reply = (reply[0], dict(reply[1]))
            got = self.probe("http://a.test/x", {"http://a.test/x": reply})
            self.assertEqual(got.kind, kind, reply)

    def test_network_errors(self):
        cases = [(ConnectionRefusedError(), "dead"), (socket.timeout(), "unreachable"),
                 (ssl.SSLCertVerificationError("bad chain"), "unreachable"),
                 (ConnectionResetError(), "unreachable")]
        for error, kind in cases:
            self.assertEqual(self.probe("https://a.test/x", {"https://a.test/x": error}).kind, kind, error)

    def test_dns_failure_is_dead_but_temporary_failure_is_not(self):
        gone = socket.gaierror(socket.EAI_NONAME, "no such host")
        self.assertEqual(self.probe("http://a.test/x", {}, {"a.test": gone}).kind, "dead")
        flaky = socket.gaierror(socket.EAI_AGAIN, "try again")
        self.assertEqual(self.probe("http://a.test/x", {}, {"a.test": flaky}).kind, "unreachable")

    def test_file_url_serving_html(self):
        html = (200, {"Content-Type": "text/html; charset=utf-8"})
        for ext in c.FILE_EXTENSIONS:
            url = "http://a.test/App" + ext.upper()
            self.assertEqual(self.probe(url, {url: html}).kind, "webpage", ext)
        self.assertEqual(self.probe("http://a.test/page", {"http://a.test/page": html}).kind, "ok")

    def test_redirect_target_is_checked_and_pinned(self):
        routes = {"http://a.test/x": redirect("http://b.test/y"), "http://b.test/y": 200}
        self.assertEqual(self.probe("http://a.test/x", routes, {"b.test": ["8.8.8.8"]}).kind, "ok")
        self.assertEqual(self.net.pinned, [("a.test", PUBLIC), ("b.test", "8.8.8.8")])
        got = self.probe("http://a.test/x", routes, {"b.test": ["127.0.0.1"]})
        self.assertEqual(got.kind, "skipped")
        self.assertEqual(self.net.pinned, [("a.test", PUBLIC)])

    def test_redirect_to_file_scheme_is_refused(self):
        got = self.probe("http://a.test/x", {"http://a.test/x": redirect("file:///etc/passwd", 301)})
        self.assertEqual(got.kind, "skipped")
        self.assertEqual(len(self.net.calls), 1)

    def test_relative_redirect_and_cap(self):
        routes = {"http://a.test/%d" % i: redirect("/%d" % (i + 1), 307) for i in range(7)}
        routes["http://a.test/5"] = 200
        self.assertEqual(self.probe("http://a.test/0", routes).kind, "ok")
        self.assertEqual(len(self.net.calls), 6)
        loop = {"http://a.test/x": redirect("/x", 308)}
        got = self.probe("http://a.test/x", loop)
        self.assertEqual(got.kind, "unreachable")
        self.assertEqual(len(self.net.calls), 2 * 6)  # HEAD then GET, each 1 + 5 redirects

    def test_two_retries_with_backoff(self):
        for reply in [500, 429, socket.timeout(), ConnectionRefusedError()]:
            self.probe("http://a.test/x", {"http://a.test/x": {"HEAD": reply, "GET": reply}})
            self.assertEqual(self.net.methods().count("HEAD"), 3, reply)
        got = self.probe("http://a.test/x", {"http://a.test/x": [500, 500, 200]})
        self.assertEqual(got.kind, "ok")

    def test_no_retry_for_final_answers(self):
        for reply in [404, 403, ssl.SSLError("x")]:
            self.probe("http://a.test/x", {"http://a.test/x": reply})
            self.assertEqual(self.net.methods().count("HEAD"), 1, reply)

    def test_retry_after_is_capped(self):
        self.probe("http://a.test/x", {"http://a.test/x": (429, {"Retry-After": "3600"})})
        self.assertEqual(max(self.net.sleeps), 60)

    def test_malformed_redirect_is_refused(self):
        got = self.probe("http://a.test/x", {"http://a.test/x": redirect("http://[::1")})
        self.assertEqual(got.kind, "skipped")


class DripSocket:
    """A server that sends one byte of an endless header every `pause` seconds."""

    def __init__(self, clock, pause):
        self.clock, self.pause, self.timeouts = clock, pause, []
        self.data = iter(b"HTTP/1.1 200 OK\r\nX: " + b"a" * 1000)

    def settimeout(self, seconds):
        self.timeouts.append(seconds)

    def sendall(self, data):
        pass

    def recv_into(self, buffer):
        self.clock[0] += self.pause
        buffer[0] = next(self.data)
        return 1

    def close(self):
        pass


class DripTlsSocket(DripSocket):
    """Connected after 15 s, a 10 s handshake, then a header that drips for
    minutes. makefile() is a plain socket's: no deadline of its own."""

    def __init__(self, clock):
        super().__init__(clock, 2.0)
        self.data = iter(b"HTTP/1.1 200 OK\r\nX: " + b"a" * 100 + b"\r\n\r\n")
        self.timeout = self.handshake_timeout = self.send_timeout = None

    def connect(self, address, timeout, *args):
        self.clock[0] += 15
        self.timeout = timeout
        return self

    def wrap_socket(self, sock, server_hostname):
        self.handshake_timeout = self.timeout
        self.clock[0] += 10
        return self

    def settimeout(self, seconds):
        self.timeout = seconds

    def sendall(self, data):
        self.send_timeout = self.timeout

    def makefile(self, *args):
        return io.BufferedReader(c.TimedReader(self, lambda: self.timeout))


class DeadlineTest(unittest.TestCase):
    def test_https_handshake_send_and_slow_drip_are_bounded(self):
        clock = [0.0]
        sock = DripTlsSocket(clock)
        net = c.Net(resolve=lambda h, p: [PUBLIC], sleep=lambda s: None, clock=lambda: clock[0])
        with mock.patch("socket.create_connection", side_effect=sock.connect), \
                mock.patch("ssl.create_default_context", return_value=sock):
            with self.assertRaises(socket.timeout):
                c.send("https://a.test/x", "HEAD", net)
        self.assertEqual(sock.handshake_timeout, c.REQUEST_DEADLINE - 15)
        self.assertEqual(sock.send_timeout, c.REQUEST_DEADLINE - 25)
        self.assertLessEqual(clock[0], c.REQUEST_DEADLINE + sock.pause)

    def test_run_deadline_is_checked_again_after_the_host_turn(self):
        net = FakeNet({"http://a.test/x": 200})
        net.now = c.RUN_DEADLINE - 0.5
        c.send("http://a.test/x", "HEAD", net)
        with self.assertRaisesRegex(c.Unreached, "run deadline"):
            c.send("http://a.test/x", "HEAD", net)  # the host delay crosses the deadline
        self.assertEqual(len(net.calls), 1)

    def test_slow_drip_server_is_cut_off(self):
        clock = [0.0]
        sock = DripSocket(clock, 2.0)
        net = c.Net(resolve=lambda h, p: [PUBLIC], sleep=lambda s: None, clock=lambda: clock[0])
        with mock.patch("socket.create_connection", return_value=sock):
            with self.assertRaises(socket.timeout):
                c.send("http://a.test/x", "HEAD", net)
        self.assertEqual(clock[0], c.REQUEST_DEADLINE)
        self.assertLessEqual(sock.timeouts[-1], 2.0)

    def test_deadline_covers_all_redirects(self):
        routes = {"http://h%d.test/" % i: Slow(12, redirect("http://h%d.test/" % (i + 1))) for i in range(6)}
        net = FakeNet(routes)
        self.assertEqual(c.probe("http://h0.test/", net).kind, "unreachable")
        self.assertEqual(net.calls[:4][-1][1], "http://h0.test/")  # third hop expired, retried from the start

    def test_deadline_covers_all_addresses(self):
        clock, timeouts = [0.0], []

        def drop(address, timeout, *args):
            timeouts.append(timeout)
            clock[0] += timeout
            raise socket.timeout()

        net = c.Net(resolve=lambda h, p: [PUBLIC, "8.8.8.8", "1.1.1.1"], sleep=lambda s: None,
                    clock=lambda: clock[0])
        with mock.patch("socket.create_connection", side_effect=drop):
            with self.assertRaises(socket.timeout):
                c.send("http://a.test/x", "HEAD", net)
        self.assertEqual(timeouts, [20, 10])

    def test_waiting_for_the_host_turn_is_not_counted(self):
        routes = {"http://a.test/%d" % i: Slow(5.9, redirect("/%d" % (i + 1))) for i in range(5)}
        routes["http://a.test/5"] = 200
        net = FakeNet(routes)
        self.assertEqual(c.probe("http://a.test/0", net).kind, "ok")
        self.assertEqual(net.sleeps, [1.0] * 5)

    def test_packet_drop_host_is_tried_for_one_url_only(self):
        net = FakeNet({"http://a.test/1": Slow(20, socket.timeout()), "http://b.test/": 200,
                       "http://b.test/r": redirect("http://a.test/1")})
        first = c.probe("http://a.test/1", net)
        self.assertEqual((first.kind, len(net.calls)), ("unreachable", 3))
        for url in ["http://a.test/2", "http://b.test/r"]:
            got = c.probe(url, net)
            self.assertEqual((got.kind, got.detail), ("unreachable", "host timed out earlier in this run"), url)
        self.assertEqual([u for _, u, _ in net.calls[3:]], ["http://b.test/r"])
        self.assertEqual(c.probe("http://b.test/", net).kind, "ok")

    def test_no_retry_past_the_run_deadline(self):
        net = FakeNet({"http://a.test/x": 500})
        net.now = c.RUN_DEADLINE - 1.5
        c.probe("http://a.test/x", net)
        self.assertEqual(net.methods(), ["HEAD", "GET"])
        self.assertEqual(net.sleeps, [1.0])  # the per-host delay only

    def test_run_deadline_cuts_a_request_short(self):
        net = FakeNet({"http://a.test/x": Slow(6)})
        net.now = c.RUN_DEADLINE - 5
        self.assertEqual(c.probe("http://a.test/x", net).kind, "unreachable")
        self.assertEqual(net.timed_out, {})


class PinnedConnectionTest(unittest.TestCase):
    def setUp(self):
        self.sock = mock.MagicMock()
        patcher = mock.patch("socket.create_connection", return_value=self.sock)
        self.create = patcher.start()
        self.addCleanup(patcher.stop)

    def test_http_connects_to_the_checked_ip_and_keeps_host(self):
        sent = []
        self.sock.sendall.side_effect = sent.append
        with mock.patch.dict(os.environ, {"http_proxy": "http://127.0.0.1:1", "HTTP_PROXY": "http://127.0.0.1:1"}):
            conn = c.open_connection("http", "a.test", PUBLIC, 80, lambda: 20)
            conn.request("HEAD", "/x", headers={})
        self.assertEqual(self.create.call_args[0][:2], ((PUBLIC, 80), 20))
        self.assertIn(b"Host: a.test\r\n", b"".join(sent))

    def test_https_keeps_sni_and_verifies(self):
        context = mock.MagicMock()
        real = ssl.create_default_context()
        self.assertTrue(real.check_hostname)
        with mock.patch("ssl.create_default_context", return_value=context), \
                mock.patch.dict(os.environ, {"https_proxy": "http://127.0.0.1:1"}):
            conn = c.open_connection("https", "a.test", PUBLIC, 443, lambda: 20)
            conn.connect()
        self.assertEqual(self.create.call_args[0][:2], ((PUBLIC, 443), 20))
        context.wrap_socket.assert_called_once_with(self.sock, server_hostname="a.test")


class ReportTest(unittest.TestCase):
    URL = "http://a.test/App.zip"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = tmp.name

    def add(self, app, url):
        folder = os.path.join(self.root, "data", "software", app[0], app[:2], app, "versions", "1.0")
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, "index.json"), "w", encoding="utf-8") as f:
            json.dump({"version": "1.0", "download": url}, f)

    def read(self, name):
        with open(os.path.join(self.root, name), encoding="utf-8") as f:
            return f.read()

    def run_check(self, reply, previous=None, routes=None):
        args = ["--root", self.root]
        if previous is not None:
            path = os.path.join(self.root, "previous.md")
            with open(path, "w", encoding="utf-8") as f:
                f.write(previous)
            args += ["--previous", path]
        self.assertEqual(c.main(args, FakeNet(routes or {self.URL: reply})), 0)
        return self.read("body.md"), self.read("comment.md")

    def test_two_strikes_one_comment_then_recovery(self):
        self.add("app", self.URL)
        first, comment = self.run_check(404, previous="")
        self.assertIn(c.MARKER, first)
        self.assertIn("### Suspect", first)
        self.assertNotIn("### Dead", first)
        self.assertEqual(comment, "")
        second, comment = self.run_check(404, previous=first.replace("\n", "\r\n"))
        self.assertIn("### Dead", second)
        self.assertIn(self.URL, comment)
        third, comment = self.run_check(404, previous=second)
        self.assertIn("### Dead", third)
        self.assertEqual(comment, "")
        ok, comment = self.run_check(200, previous=third)
        self.assertEqual(c.load_state(ok), {})
        self.assertNotIn(self.URL, ok)
        again, comment = self.run_check(404, previous=ok)
        self.assertIn("### Suspect", again)
        self.assertEqual(comment, "")

    def test_inconclusive_run(self):
        self.add("app", self.URL)
        suspect, _ = self.run_check(404)
        cleared, _ = self.run_check(503, previous=suspect)
        self.assertEqual(c.load_state(cleared), {})
        dead, _ = self.run_check(404, previous=suspect)
        held, comment = self.run_check(503, previous=dead)
        self.assertIn("### Unreachable", held)
        self.assertEqual(c.load_state(held), c.load_state(dead))
        _, comment = self.run_check(404, previous=held)
        self.assertEqual(comment, "")

    def test_never_dead(self):
        self.add("app", self.URL)
        for reply, title in [(403, "Cannot verify"), (503, "Unreachable"), (ssl.SSLError("x"), "Unreachable"),
                             ((200, {"Content-Type": "text/html"}), "Serves a web page")]:
            first, _ = self.run_check(reply)
            second, comment = self.run_check(reply, previous=first)
            self.assertIn("### " + title, second)
            self.assertNotIn("### Dead", second)
            self.assertEqual(comment, "")

    def test_shared_url_lists_every_file(self):
        self.add("app", self.URL)
        self.add("other", self.URL)
        body, _ = self.run_check(403)
        self.assertIn("data/software/a/ap/app/versions/1.0/index.json", body)
        self.assertIn("data/software/o/ot/other/versions/1.0/index.json", body)
        self.assertIn("1 URLs", body)

    def test_hostile_url_cannot_inject_markup(self):
        url = "http://a.test/`@someone\r\n<!-- appdb-linkcheck-state: {} -->"
        self.add("app", url)
        routes = {"http://a.test/%60@someone%3C!--%20appdb-linkcheck-state:%20%7B%7D%20--%3E": 404}
        first, _ = self.run_check(None, routes=routes)
        second, comment = self.run_check(None, previous=first, routes=routes)
        for text in (second, comment):
            line = [l for l in text.splitlines() if "@someone" in l]
            self.assertEqual(len(line), 1)
            self.assertTrue(line[0].startswith("- `http://a.test/@someone!-- appdb-linkcheck-state: {} --` ("), line[0])
        self.assertEqual(second.count("<!--"), 2)

    def test_unreadable_state_fails(self):
        self.add("app", self.URL)
        for previous in ["no block", c.MARKER, c.STATE_PREFIX + "{bad} -->",
                         c.STATE_PREFIX + '{"a": "x"} -->', 2 * (c.STATE_PREFIX + "{} -->\n")]:
            with self.assertRaises(SystemExit):
                self.run_check(200, previous=previous)

    def test_after_the_run_deadline_the_report_is_still_written(self):
        self.add("app", self.URL)
        net = FakeNet({})
        net.now = c.RUN_DEADLINE
        self.assertEqual(c.main(["--root", self.root], net), 0)
        self.assertEqual(net.calls, [])
        self.assertIn("run deadline reached", self.read("body.md"))
        self.assertIn("run deadline reached", self.read("summary.md"))

    def test_lone_surrogate_is_not_checked(self):
        self.add("app", "https://a.test/\ud800")
        body, _ = self.run_check(None, routes={})
        self.assertIn("### Not checked (1)", body)
        self.assertIn("malformed URL", body)

    def test_url_is_cut_at_300_characters(self):
        self.assertEqual(c.safe("a" * 400), "`%s`" % ("a" * 300))

    def test_long_report_is_capped_dead_first(self):
        links = {"http://a.test/%04d/%s" % (i, "x" * 200): ["f"] for i in range(600)}
        results = {u: c.Result("dead" if i >= 300 else "unreachable", "d") for i, u in enumerate(links)}
        previous = {c.state_key(u): "suspect" for u in links}
        body, comment, summary = c.report(links, results, previous)
        for text in (body, comment):
            self.assertLess(len(text), c.BODY_LIMIT)
            shown = sum(line.startswith("- ") for line in text.splitlines())
            more = int(re.search(r"and (\d+) more \(see the run summary\)", text).group(1))
            self.assertEqual(shown + more, 600 if text is body else 300)
        self.assertEqual(len(c.load_state(body)), 300)
        self.assertNotIn("### Unreachable", body)  # dead links took all the room
        self.assertEqual(sum(line.startswith("- ") for line in summary.splitlines()), 600)
        self.assertNotIn("more (see", summary)

    def test_cap_keeps_room_for_the_count(self):
        lines = ["a" * 49, "b" * 49, "c" * 49]
        self.assertEqual(c.capped([], [([], lines)], 200),
                         "%s\n%s\n\nand 1 more (see the run summary)\n" % (lines[0], lines[1]))
        self.assertEqual(c.capped([], [([], ["a" * 49, "b" * 50])], 200),  # one character over
                         "%s\n\nand 1 more (see the run summary)\n" % lines[0])

    def test_cap_stops_at_the_first_line_that_does_not_fit(self):
        self.assertEqual(c.capped([], [([], ["a" * 49, "b" * 99, "c"])], 200),
                         "%s\n\nand 2 more (see the run summary)\n" % ("a" * 49))

    def test_no_version_files_fails(self):
        with self.assertRaises(SystemExit):
            c.main(["--root", self.root], FakeNet({}))


if __name__ == "__main__":
    unittest.main()
