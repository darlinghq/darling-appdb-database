"""Tests for check_links.py. No test touches the network: the resolver, the
connection and the sleeps are injected, and the pinned connection classes are
tested with a patched socket."""
import errno
import os
import socket
import ssl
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

    def fake_connect(self, scheme, host, ip, port, timeout):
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
                     "64:ff9b::5db8:d822"]:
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
            conn = c.open_connection("http", "a.test", PUBLIC, 80, 20)
            conn.request("HEAD", "/x", headers={})
        self.assertEqual(self.create.call_args[0][:2], ((PUBLIC, 80), 20))
        self.assertIn(b"Host: a.test\r\n", b"".join(sent))

    def test_https_keeps_sni_and_verifies(self):
        context = mock.MagicMock()
        real = ssl.create_default_context()
        self.assertTrue(real.check_hostname)
        with mock.patch("ssl.create_default_context", return_value=context), \
                mock.patch.dict(os.environ, {"https_proxy": "http://127.0.0.1:1"}):
            conn = c.open_connection("https", "a.test", PUBLIC, 443, 20)
            conn.connect()
        self.assertEqual(self.create.call_args[0][:2], ((PUBLIC, 443), 20))
        context.wrap_socket.assert_called_once_with(self.sock, server_hostname="a.test")


if __name__ == "__main__":
    unittest.main()
