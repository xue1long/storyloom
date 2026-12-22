"""Offline checks for default collection transport hardening."""
import socket
import unittest
from unittest import mock

from storyloom.collection import direct_origin, firecrawl, tavily


class _Response:
    status = 200
    headers = {}

    def __init__(self, data=b"{}", url="https://example.com/"):
        self.data, self.url, self.read_size = data, url, None

    def __enter__(self): return self
    def __exit__(self, *args): return False
    def geturl(self): return self.url
    def read(self, size):
        self.read_size = size
        return self.data[:size]


class TransportSafetyTests(unittest.TestCase):
    def test_direct_dns_requires_all_addresses_global(self):
        good = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443))]
        conn = mock.Mock()
        conn.getresponse.return_value = _Response(b"hello", "https://allowed.example/")
        with mock.patch.object(direct_origin.socket, "getaddrinfo", return_value=good), mock.patch.object(direct_origin, "_PinnedHTTPSConnection", return_value=conn) as factory:
            direct_origin._default_transport("https://allowed.example/", {}, 1, 100)
            factory.assert_called_once_with("allowed.example", "8.8.8.8", 1)
        bads = ["127.0.0.1", "10.0.0.1", "169.254.1.1", "224.0.0.1", "0.0.0.0", "192.0.2.1", "::1", "fe80::1", "ff02::1", "::ffff:127.0.0.1"]
        for address in bads:
            with self.subTest(address=address), mock.patch.object(direct_origin.socket, "getaddrinfo", return_value=[(socket.AF_INET6 if ":" in address else socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 443))]), mock.patch.object(direct_origin, "_PinnedHTTPSConnection") as factory:
                with self.assertRaises(direct_origin.DirectOriginError):
                    direct_origin._default_transport("https://allowed.example/", {}, 1, 100)
                factory.assert_not_called()

    def test_direct_dns_failure_is_safe(self):
        with mock.patch.object(direct_origin.socket, "getaddrinfo", side_effect=OSError("secret path")):
            with self.assertRaises(direct_origin.DirectOriginError) as caught:
                direct_origin._default_transport("https://allowed.example/", {}, 1, 10)
        self.assertEqual(caught.exception.reason, "dns_error")
        self.assertNotIn("secret", str(caught.exception))

    def test_direct_transport_no_redirect_and_bounded_read(self):
        infos = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443))]
        response = _Response(b"x" * 9)
        conn = mock.Mock()
        conn.getresponse.return_value = response
        with mock.patch.object(direct_origin.socket, "getaddrinfo", return_value=infos), mock.patch.object(direct_origin, "_PinnedHTTPSConnection", return_value=conn):
            direct_origin._default_transport("https://allowed.example/", {}, 1, 8)
        self.assertEqual(response.read_size, 9)

    def test_direct_connection_pins_validated_ip_and_keeps_hostname_for_tls(self):
        records = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443)), (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.1.1.1", 443))]
        response = _Response(b"ok", "https://allowed.example/path?q=1")
        connection = mock.Mock()
        connection.getresponse.return_value = response
        with mock.patch.object(direct_origin.socket, "getaddrinfo", side_effect=[records, [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.1", 443))]]) as resolve, mock.patch.object(direct_origin, "_PinnedHTTPSConnection", return_value=connection) as factory:
            result = direct_origin._default_transport("https://allowed.example/path?q=1", {"User-Agent": "test"}, 2, 20)
            # A later DNS answer cannot affect the already selected connection address.
            self.assertEqual(factory.call_args.args, ("allowed.example", "8.8.8.8", 2))
            self.assertEqual(resolve.call_count, 1)
        connection.request.assert_called_once_with("GET", "/path?q=1", headers={"User-Agent": "test"})
        self.assertEqual(result[1], "https://allowed.example/path?q=1")

    def test_pinned_socket_uses_ip_and_hostname_tls_sni(self):
        raw_socket, tls_socket = mock.Mock(), mock.Mock()
        context = mock.Mock()
        context.wrap_socket.return_value = tls_socket
        with mock.patch.object(direct_origin.socket, "create_connection", return_value=raw_socket) as connect, mock.patch.object(direct_origin.ssl, "create_default_context", return_value=context):
            conn = direct_origin._PinnedHTTPSConnection("allowed.example", "8.8.8.8", 4)
            conn.connect()
        connect.assert_called_once_with(("8.8.8.8", 443), 4)
        context.wrap_socket.assert_called_once_with(raw_socket, server_hostname="allowed.example")
        self.assertIs(conn.sock, tls_socket)

    def test_direct_dns_rejects_mixed_and_mapped_results_without_connecting(self):
        cases = [
            [("8.8.8.8", 443), ("10.0.0.1", 443)],
            [("::ffff:127.0.0.1", 443)],
        ]
        for pairs in cases:
            results = [(socket.AF_INET6 if ":" in addr else socket.AF_INET, socket.SOCK_STREAM, 6, "", (addr, port)) for addr, port in pairs]
            with self.subTest(pairs=pairs), mock.patch.object(direct_origin.socket, "getaddrinfo", return_value=results), mock.patch.object(direct_origin.socket, "create_connection") as connect:
                with self.assertRaises(direct_origin.DirectOriginError):
                    direct_origin._default_transport("https://allowed.example/", {}, 1, 10)
                connect.assert_not_called()

    def test_firecrawl_default_transport_no_proxy_redirect_and_limit(self):
        response = _Response(b"x" * 12)
        with mock.patch.object(firecrawl.urllib.request, "build_opener") as build:
            build.return_value.open.return_value = response
            _, raw = firecrawl.firecrawl_http_transport("http://127.0.0.1:3002/v2/scrape", b"{}", 2, 11)
        self.assertEqual(len(raw), 12)
        self.assertEqual(response.read_size, 12)
        self.assertTrue(any(isinstance(h, firecrawl._NoRedirect) for h in build.call_args.args))
        self.assertTrue(any(isinstance(h, firecrawl.urllib.request.ProxyHandler) for h in build.call_args.args))

    def test_tavily_endpoint_and_limit(self):
        response = _Response(b"{}" * (tavily.TAVILY_MAX_RESPONSE_BYTES // 2 + 2))
        with mock.patch.object(tavily.urllib.request, "build_opener") as build:
            build.return_value.open.return_value = response
            with self.assertRaises(tavily.TavilyError) as caught:
                tavily._default_tavily_transport("search", {"api_key": "hidden"}, 1)
        self.assertEqual(caught.exception.reason, "content_too_large")
        self.assertEqual(response.read_size, tavily.TAVILY_MAX_RESPONSE_BYTES + 1)
        req = build.return_value.open.call_args.args[0]
        self.assertEqual(req.full_url, "https://api.tavily.com/search")
        self.assertTrue(any(isinstance(h, tavily._NoRedirect) for h in build.call_args.args))
        self.assertTrue(any(isinstance(h, tavily.urllib.request.ProxyHandler) for h in build.call_args.args))


if __name__ == "__main__":
    unittest.main()
