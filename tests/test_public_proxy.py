import base64
import gzip
import json
import unittest
from unittest.mock import patch

from infra import public_proxy as proxy


def event(path="/", method="GET", query="", headers=None):
    return {"version": "2.0", "rawPath": path, "rawQueryString": query,
            "requestContext": {"http": {"method": method}}, "headers": headers or {}}


class PublicProxyTest(unittest.TestCase):
    def test_share_link_parameters_stop_at_the_landing_page(self):
        with patch.object(proxy, "fetch", return_value=(200, b"<html></html>")) as fetch:
            response = proxy.lambda_handler(event("/", query="utm_source=share&ref=example"), None)
            self.assertEqual(response["statusCode"], 200)
            fetch.assert_called_once_with("/")

    def test_only_dashboard_reads_reach_fixed_origin(self):
        requests = [("/api/decisions", "POST"), ("/api/surge/chat", "POST"), ("/api/state", "POST"),
                    ("//other-host/live.js", "GET"), ("/../index.html", "GET"), ("/%2e%2e/info", "GET"),
                    ("/api/decisions", "GET"), ("/v1/forecast", "GET")]
        with patch.object(proxy, "fetch") as fetch:
            for path, method in requests:
                with self.subTest(path=path, method=method):
                    result = proxy.lambda_handler(event(path, method), None)
                    self.assertIn(result["statusCode"], (404, 405))
            fetch.assert_not_called()

    def test_valid_historical_cutoff_normalized_and_others_rejected_before_forward(self):
        requests = [("/live.css", "x=y"), ("/api/state", "as_of=2026-10-13T10%3A25Z"),
                    ("/api/agent-risk", "as_of=2026-10-13T10%3A25%3A01Z"),
                    ("/api/agent-risk", "as_of=2026-10-13T10%3A25Z&as_of=2026-10-13T11%3A01Z"),
                    ("/api/agent-risk", "as_of=2026-10-13T10%3A25%0d%0aHost%3Abad"),
                    ("/api/agent-risk", "as_of=" + "Z" * 113)]
        with patch.object(proxy, "fetch", return_value=(200, b'{"status":"ready"}')) as fetch:
            for path, query in requests:
                with self.subTest(path=path, query=query):
                    self.assertEqual(proxy.lambda_handler(event(path, query=query), None)["statusCode"], 400)
            fetch.assert_not_called()
            result = proxy.lambda_handler(event("/api/agent-risk", query="as_of=2026-10-13T13%3A01%3A00.000%2B02%3A00"), None)
            self.assertEqual(result["statusCode"], 200)
            fetch.assert_called_once_with("/api/agent-risk?as_of=2026-10-13T11%3A01%3A00%2B00%3A00")

    def test_private_origin_and_diagnostic_bodies_are_never_returned(self):
        for path in ("/api/state", "/api/surge"):
            for origin in [(200, b'{"events":["private message"]}'), (200, b'["private message"]'),
                           (500, b"private message"), (302, b"private message")]:
                with self.subTest(path=path, status=origin[0]), patch.object(proxy, "fetch", return_value=origin):
                    result = proxy.lambda_handler(event(path), None)
                    self.assertGreaterEqual(result["statusCode"], 500)
                    self.assertNotIn("private message", result["body"])
        with patch.object(proxy, "fetch", return_value=(400, b"private details")):
            result = proxy.lambda_handler(event("/api/agent-risk"), None)
            self.assertEqual(result["statusCode"], 400)
            self.assertNotIn("private details", result["body"])

    @patch.dict("os.environ", {"DASHBOARD_HOST": "10.0.2.3"})
    @patch("infra.public_proxy.http.client.HTTPConnection")
    def test_trust_configured_origin_marker_for_every_asset_and_drop_caller_headers(self, connection):
        upstream = connection.return_value.getresponse.return_value
        upstream.getheader.return_value = None
        upstream.status = 200
        upstream.read.return_value = b"const test = 1;"
        request = event("/live.js", headers={"host": "other", "authorization": "sensitive",
                                            "cookie": "private", "x-forwarded-host": "localhost"})
        result = proxy.lambda_handler(request, None)
        self.assertEqual(result["statusCode"], 502)
        upstream.read.assert_not_called()
        upstream.getheader.return_value = "public"
        result = proxy.lambda_handler(request, None)
        self.assertEqual(result["statusCode"], 200)
        self.assertEqual(result["headers"]["content-type"], proxy.JS)
        self.assertIn("max-age", result["headers"]["cache-control"])
        connection.assert_called_with("10.0.2.3", 8766, timeout=5)
        connection.return_value.request.assert_called_with("GET", "/live.js", headers={"Accept-Encoding": "identity"})
        connection.return_value.close.assert_called()

    def test_dynamic_encoding_head_and_origin_size_limit(self):
        body = json.dumps({"access": "public", "padding": "x" * 5000}).encode()
        with patch.object(proxy, "fetch", return_value=(200, body)):
            result = proxy.lambda_handler(event("/api/state", headers={"accept-encoding": "br, gzip"}), None)
            self.assertEqual(result["headers"]["content-encoding"], "gzip")
            self.assertEqual(result["headers"]["cache-control"], "no-store")
            self.assertEqual(gzip.decompress(base64.b64decode(result["body"])), body)
            result = proxy.lambda_handler(event("/api/state", headers={"accept-encoding": "gzip;q=0"}), None)
            self.assertFalse(result["isBase64Encoded"])
            self.assertEqual(result["body"].encode(), body)
            self.assertEqual(proxy.lambda_handler(event("/api/state", "HEAD"), None)["body"], "")
        with patch.dict("os.environ", {"DASHBOARD_HOST": "10.0.2.3"}), patch.object(proxy.http.client, "HTTPConnection") as conn:
            upstream = conn.return_value.getresponse.return_value
            upstream.getheader.return_value = "public"
            upstream.status = 200
            upstream.read.return_value = b"z" * (proxy.MAX_RESPONSE + 1)
            result = proxy.lambda_handler(event("/"), None)
            self.assertEqual(result["statusCode"], 502)
            upstream.read.assert_called_once_with(proxy.MAX_RESPONSE + 1)

    def test_invalid_or_metadata_origin_config_rejected_without_connection(self):
        with patch.object(proxy.http.client, "HTTPConnection") as connection:
            for host in ("169.254.169.254", "127.0.0.1", "8.8.8.8", "root@example.com", "10.0.0.1:8765"):
                with self.subTest(host=host), patch.dict("os.environ", {"DASHBOARD_HOST": host}):
                    self.assertEqual(proxy.lambda_handler(event("/health"), None)["statusCode"], 502)
            connection.assert_not_called()
