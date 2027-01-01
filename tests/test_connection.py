"""Persistent credentials and the HTTP authentication seam used by MCP clients."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import importlib
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import urllib.error
import urllib.request

from test_review import bn
from bn_ai_review.connection import ConnectionConfig, load_connection, save_connection, set_authentication
from bn_ai_review.core import ReviewError
from bn_ai_review.diagnostics import VERSION
from bn_ai_review.proxy import ReviewProxy, LOCAL_TOOLS


class ConnectionTests(unittest.TestCase):
    def test_repeated_and_concurrent_startups_keep_one_private_token(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "bn_ai_review" / "connection.json"
            with ThreadPoolExecutor(max_workers=8) as pool:
                configs = list(pool.map(lambda _: load_connection(path), range(24)))
            self.assertTrue(all(config == configs[0] for config in configs))
            self.assertTrue(configs[0].require_auth)
            self.assertGreaterEqual(len(configs[0].token), 32)
            if os.name != "nt":
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
            self.assertEqual(list(path.parent.iterdir()), [path])

    def test_authentication_can_be_disabled_and_reenabled_without_rotating_token(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "connection.json"
            initial = load_connection(path)
            disabled = set_authentication(path, False)
            self.assertFalse(load_connection(path).require_auth)
            self.assertEqual(disabled.token, initial.token)
            enabled = set_authentication(path, True)
            self.assertEqual(enabled, initial)

    def test_invalid_file_is_reported_without_silently_replacing_credentials(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "connection.json"
            for contents in ('{broken', '{}', '{"token":"short","require_auth":true}',
                             '{"token":"' + "a" * 43 + '","require_auth":"false"}'):
                with self.subTest(contents=contents):
                    path.write_text(contents)
                    with self.assertRaisesRegex(ReviewError, "settings are invalid"):
                        load_connection(path)
                    self.assertEqual(path.read_text(), contents)

    def test_failed_atomic_update_preserves_existing_file_and_cleans_temporary(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "connection.json"
            initial = load_connection(path)
            with patch("bn_ai_review.connection.os.replace", side_effect=OSError("injected")):
                with self.assertRaises(OSError):
                    save_connection(path, ConnectionConfig(initial.token, False))
            self.assertEqual(load_connection(path), initial)
            self.assertEqual(list(path.parent.iterdir()), [path])


class NativeMetadata:
    """Tool metadata only; no database access or staging in these HTTP tests."""
    def __init__(self, *_):
        self.lock = __import__("threading").RLock()
    def initialize(self, params):
        return {"protocolVersion": params["protocolVersion"], "capabilities": {"tools": {}},
                "serverInfo": {"name": "binaryninja_ai_review", "version": VERSION}}
    def descriptors(self):
        return LOCAL_TOOLS
    def close(self):
        pass


class HttpAuthenticationTests(unittest.TestCase):
    @contextmanager
    def server(self, **kwargs):
        module = importlib.import_module("bn_ai_review.proxy")
        with patch.object(module, "NativeSession", NativeMetadata):
            proxy = ReviewProxy(lambda *_: self.fail("Must not stage"), lambda _: [], port=0, **kwargs)
            proxy.start()
            try:
                yield proxy
            finally:
                proxy.stop()

    def request(self, proxy, method="POST", *, token=None, extra=None, payload=None):
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream", **(extra or {})}
        if token is not None:
            headers["Authorization"] = "Bearer " + token
        if payload is None:
            payload = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                "protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "regression", "version": "1"}}}
        data = json.dumps(payload).encode() if method == "POST" else None
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            response = opener.open(urllib.request.Request(proxy.url, data=data, headers=headers, method=method), timeout=3)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            body = response.read()
            return response.status, dict(response.headers), json.loads(body) if body else None

    def test_same_client_header_initializes_after_server_restart(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "connection.json"
            token = load_connection(path).token
            for _ in range(2):
                with self.server(token=load_connection(path).token) as proxy:
                    status, headers, body = self.request(proxy, token=token)
                    self.assertEqual(status, 200)
                    self.assertIn("Mcp-Session-Id", headers)
                    self.assertEqual(body["result"]["serverInfo"]["version"], VERSION)
                    sid = headers["Mcp-Session-Id"]
                    status, _, listing = self.request(proxy, token=token, extra={"Mcp-Session-Id": sid},
                        payload={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
                    self.assertEqual(status, 200)
                    self.assertEqual(listing["result"]["tools"][0]["name"], "review_list_changes")
                    status, _, body = self.request(proxy, token=token, extra={"Mcp-Session-Id": sid},
                        payload={"jsonrpc": "2.0", "method": "notifications/initialized"})
                    self.assertEqual((status, body), (202, None))

    def test_bad_authentication_is_visible_on_post_and_sse_fallback_get(self):
        with self.server() as proxy:
            for method in ("POST", "GET", "DELETE"):
                with self.subTest(method=method):
                    status, headers, body = self.request(proxy, method, token="incorrect")
                    self.assertEqual(status, 401)
                    self.assertIn("Copy Review Connection Info", body["error"])
                    self.assertIn("WWW-Authenticate", headers)

    def test_disabled_authentication_accepts_clients_with_or_without_legacy_header(self):
        with self.server(require_auth=False) as proxy:
            for token in (None, "old-config-token"):
                with self.subTest(token=token):
                    self.assertEqual(self.request(proxy, token=token)[0], 200)

    def test_website_origin_is_blocked_in_both_authentication_modes(self):
        for require_auth in (True, False):
            with self.subTest(require_auth=require_auth), self.server(require_auth=require_auth) as proxy:
                self.assertEqual(self.request(proxy, token=proxy.token, extra={"Origin": "https://example.com"})[0], 403)

    def test_nonascii_bad_token_returns_authentication_error(self):
        with self.server() as proxy:
            self.assertEqual(self.request(proxy, token="caf\u00e9")[0], 401)

    def test_authorized_get_remains_405_without_sse_subscription(self):
        with self.server() as proxy:
            self.assertEqual(self.request(proxy, "GET", token=proxy.token)[0], 405)

    def test_upstream_failure_is_reported_as_unavailable_with_local_diagnostic(self):
        messages = []
        with patch.object(NativeMetadata, "initialize", side_effect=ConnectionRefusedError("Connection refused")), \
             self.server(on_error=messages.append) as proxy:
            status, _, body = self.request(proxy, token=proxy.token)
            self.assertEqual(status, 503)
            self.assertIn("built-in MCP", body["error"]["message"])
            self.assertIn("24642", body["error"]["message"])
            self.assertIn("Start Server", body["error"]["message"])
            self.assertEqual(messages, [body["error"]["message"]])
            self.assertEqual(proxy.connection_status()["last_error"], messages[0])
            self.assertEqual(proxy.sessions, {})

    def test_expired_session_is_404_so_clients_can_reinitialize(self):
        with self.server() as proxy:
            status, _, _ = self.request(proxy, token=proxy.token, extra={"Mcp-Session-Id": "expired"},
                payload={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
            self.assertEqual(status, 404)

    def test_successful_initialization_updates_connection_status(self):
        with self.server() as proxy:
            self.assertEqual(self.request(proxy, token=proxy.token)[0], 200)
            state = proxy.connection_status()
            self.assertEqual(state["successful_initializations"], 1)
            self.assertEqual(state["clients"], 1)
            self.assertEqual(state["last_error"], "")


if __name__ == "__main__":
    unittest.main()
