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
        with mock.patch.object(direct_origin.socket, "getaddrinfo", return_value=good), mock.patch.object(direct_origin.urllib.request, "build_opener") as build:
            build.return_value.open.return_value = _Response(b"hello", "https://allowed.example/")
            direct_origin._default_transport("https://allowed.example/", {}, 1, 100)
            self.assertIsInstance(build.call_args.args[0], direct_origin.urllib.request.ProxyHandler)
        bads = ["127.0.0.1", "10.0.0.1", "169.254.1.1", "224.0.0.1", "0.0.0.0", "192.0.2.1", "::1", "fe80::1", "ff02::1", "::ffff:127.0.0.1"]
        for address in bads:
            with self.subTest(address=address), mock.patch.object(direct_origin.socket, "getaddrinfo", return_value=[(socket.AF_INET6 if ":" in address else socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 443))]), mock.patch.object(direct_origin.urllib.request, "build_opener") as build:
                with self.assertRaises(direct_origin.DirectOriginError):
                    direct_origin._default_transport("https://allowed.example/", {}, 1, 100)
                build.assert_not_called()

    def test_direct_dns_failure_is_safe(self):
        with mock.patch.object(direct_origin.socket, "getaddrinfo", side_effect=OSError("secret path")):
            with self.assertRaises(direct_origin.DirectOriginError) as caught:
                direct_origin._default_transport("https://allowed.example/", {}, 1, 10)
        self.assertEqual(caught.exception.reason, "dns_error")
        self.assertNotIn("secret", str(caught.exception))

    def test_direct_transport_no_redirect_and_bounded_read(self):
        infos = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("8.8.8.8", 443))]
        response = _Response(b"x" * 9)
        with mock.patch.object(direct_origin.socket, "getaddrinfo", return_value=infos), mock.patch.object(direct_origin.urllib.request, "build_opener") as build:
            build.return_value.open.return_value = response
            direct_origin._default_transport("https://allowed.example/", {}, 1, 8)
        self.assertEqual(response.read_size, 9)
        self.assertTrue(any(isinstance(h, direct_origin._NoRedirect) for h in build.call_args.args))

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
