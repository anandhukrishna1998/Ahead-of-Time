"""HTTP API v2 entry point for the public view of the Sentinel dashboard."""
import base64
import gzip
import http.client
import ipaddress
import json
import os
import re
from datetime import datetime, timezone
from urllib.parse import parse_qsl, urlencode


HTML = "text/html; charset=utf-8"
JS = "text/javascript; charset=utf-8"
CSS = "text/css; charset=utf-8"
JSON = "application/json; charset=utf-8"
ROUTES = {
    "/": HTML, "/index.html": HTML, "/live.js": JS, "/live.css": CSS,
    "/agent-graph.js": JS, "/explorer.js": JS, "/risk.js": JS,
    "/surge-widget.js": JS, "/surge-widget.css": CSS,
    "/api/state": JSON, "/api/surge": JSON, "/api/agent-risk": JSON, "/health": JSON,
}
PORT = 8766
MAX_RESPONSE = 2 * 1024 * 1024
PRIVATE_NETWORKS = tuple(ipaddress.ip_network(network) for network in
                         ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
CUTOFF = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}(?::00(?:\.0{1,6})?)?(?:Z|[+-][0-9]{2}:[0-9]{2})")


def target(path, query):
    # Messaging and social apps sometimes append tracking parameters to shared links.
    # The landing page uses only the URL fragment for navigation.
    if not query or path in ("/", "/index.html"):
        return path
    if path != "/api/agent-risk" or len(query) > 112:
        raise ValueError("Unexpected query")
    pairs = parse_qsl(query, strict_parsing=True, keep_blank_values=True, max_num_fields=1)
    if len(pairs) != 1 or pairs[0][0] != "as_of" or not CUTOFF.fullmatch(pairs[0][1]):
        raise ValueError("Invalid cutoff")
    instant = datetime.fromisoformat(pairs[0][1]).astimezone(timezone.utc)
    return path + "?" + urlencode({"as_of": instant.isoformat()})


def fetch(path):
    host = ipaddress.IPv4Address(os.environ["DASHBOARD_HOST"])
    if not any(host in network for network in PRIVATE_NETWORKS):
        raise ValueError("Expected the configured private EC2 address")
    # HTTPConnection neither follows redirects nor uses ambient proxies.
    # The origin uses this connection's real Host and never sees visitor headers.
    conn = http.client.HTTPConnection(str(host), PORT, timeout=5)
    try:
        conn.request("GET", path, headers={"Accept-Encoding": "identity"})
        response = conn.getresponse()
        if response.getheader("X-Sentinel-View") != "public":
            raise ValueError("The origin did not identify itself as the public view")
        if response.status != 200:
            return response.status, b""
        data = response.read(MAX_RESPONSE + 1)
        if len(data) > MAX_RESPONSE:
            raise ValueError("Response exceeds the dashboard size limit")
        return response.status, data
    finally:
        conn.close()


def accepts_gzip(header):
    for item in header.lower().split(","):
        coding, _, parameter = item.strip().partition(";")
        if coding.strip() == "gzip":
            if not parameter:
                return True
            match = re.fullmatch(r"\s*q\s*=\s*(0(?:\.[0-9]{0,3})?|1(?:\.0{0,3})?)\s*", parameter)
            return bool(match and float(match[1]) > 0)
    return False


def response(status, content_type, data, method="GET", compress=False):
    headers = {
        "content-type": content_type,
        "cache-control": "no-store",
        "referrer-policy": "no-referrer",
        "x-content-type-options": "nosniff",
        "vary": "Accept-Encoding",
    }
    if status == 200 and content_type in (CSS, JS):
        headers["cache-control"] = "public, max-age=60, must-revalidate"
    if content_type == HTML:
        headers["content-security-policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
            "connect-src 'self'; img-src 'self' data:; object-src 'none'; "
            "frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        )
    compressed = compress and len(data) >= 4096
    if compressed:
        headers["content-encoding"] = "gzip"
    if method == "HEAD":
        body = ""
    elif compressed:
        body = base64.b64encode(gzip.compress(data, compresslevel=2, mtime=0)).decode("ascii")
    else:
        body = data.decode("utf-8")
    return {"statusCode": status, "headers": headers, "body": body, "isBase64Encoded": compressed and method != "HEAD"}


def error(status, text, method):
    return response(status, JSON, json.dumps({"error": text}).encode(), method)


def lambda_handler(event, context):
    method = event.get("requestContext", {}).get("http", {}).get("method")
    if method not in ("GET", "HEAD"):
        result = error(405, "This public dashboard supports GET and HEAD.", method)
        result["headers"]["allow"] = "GET, HEAD"
        return result
    path = event.get("rawPath", "")
    if path not in ROUTES:
        return error(404, "Unknown public dashboard route.", method)
    try:
        dest = target(path, event.get("rawQueryString", ""))
    except (ValueError, OverflowError):
        return error(400, "Invalid dashboard query or replay minute.", method)
    try:
        status, data = fetch(dest)
        if status != 200:
            if status == 400 and path == "/api/agent-risk":
                return error(400, "Choose a whole UTC minute inside the scored replay.", method)
            return error(503, "This dashboard view is currently unavailable.", method)
        if path in ("/api/state", "/api/surge"):
            payload = json.loads(data)
            if not isinstance(payload, dict) or payload.get("access") != "public":
                raise ValueError("Missing public snapshot marker")
        gzip_ok = accepts_gzip((event.get("headers") or {}).get("accept-encoding", ""))
        return response(status, ROUTES[path], data, method, gzip_ok)
    except (http.client.HTTPException, OSError, UnicodeError, ValueError, KeyError):
        return error(502, "The public dashboard could not reach its live feed.", method)
