"""Streamable HTTP review gateway for Binary Ninja's built-in MCP server.

Only allowlisted reads and selection of already-created views reach upstream.
Writes execute our staging callback; Accept is exclusively a local UI action.
"""
from copy import deepcopy
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import secrets
import threading
import urllib.request
from urllib.parse import urlsplit
from uuid import uuid4
from .core import ReviewError
from .native import READ_TOOLS, WRITE_TOOLS, CONTROL_TOOLS
from .diagnostics import VERSION


CATALOG = json.loads(Path(__file__).with_name("catalog.json").read_text())
LOCAL_TOOLS = [{
    "name": "review_list_changes", "description": "List staged changes and their human review decisions. Does not apply changes.",
    "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
}, {
    "name": "review_function_at",
    "description": "Find exact and containing analyzed functions for an instruction address in the selected view. "
                   "Returns function start addresses to use with function/variable tools. Does not choose a target or create a function.",
    "inputSchema": {"type": "object", "properties": {
        "address": {"type": "string", "description": "Address expression, including an address inside a function body."},
        "arch": {"type": "string", "description": "Optional architecture filter."}},
        "required": ["address"], "additionalProperties": False},
    "outputSchema": {"type": "object", "properties": {
        "address": {"type": "string"}, "functions": {"type": "array", "items": {
            "type": "object", "properties": {"function": {"type": "string"}, "arch": {"type": "string"},
                "platform": {"type": "string"}, "name": {"type": "string"}, "match": {"enum": ["exact", "containing"]}},
            "required": ["function", "arch", "platform", "name", "match"]}}},
        "required": ["address", "functions"]},
    "annotations": {"readOnlyHint": True, "openWorldHint": False},
}]
VARIABLE_TOOLS = frozenset({"bn_variable_rename", "bn_variable_set_type"})


class UpstreamUnavailable(ReviewError):
    http_status = 503


class ExpiredSession(ReviewError):
    http_status = 404


def review_schema(name):
    """Keep native compatibility checks separate from proxy-only client hints."""
    schema = deepcopy(CATALOG[name])
    if "function" in schema.get("properties", {}):
        schema["properties"]["function"]["description"] = (
            "Exact analyzed function START address from bn_function_list or review_function_at, not an instruction "
            "inside its body. For an interior address, call review_function_at with address first. "
            "Accepts hex addresses, symbols, and Binary Ninja expressions.")
    if name in VARIABLE_TOOLS:
        schema["properties"]["index"] = {
            "type": "integer", "minimum": 0,
            "description": "Optional client row index, informational only. Selection uses the exact current variable name, "
                           "and ambiguous names are rejected. This is not a variable identifier or IL instruction index."
        }
    if name == "bn_binary_view_set_active":
        schema["properties"]["binaryView"]["description"] = (
            "An already-created view handle from the binaryView column of bn_binary_view_list, "
            "for example view_1. An openItem handle such as item_1 is not a binaryView handle. "
            "Pass only binaryView; changed, mutation, and warnings are response fields.")
    return schema


def result(value, error=False):
    response = {"content": [{"type": "text", "text": json.dumps(value)}], "isError": error}
    if not error:
        response["structuredContent"] = value
    return response


def client_result(response):
    """Keep errors outside success-only output schemas, preserving their data.

    MCP clients validate structuredContent even when isError is true. Error
    results use text content; successful native structured results are intact.
    """
    if not response.get("isError"):
        return response
    response = deepcopy(response)
    structured = response.pop("structuredContent", None)
    content = response.setdefault("content", [])
    if structured is not None:
        for block in content:
            if block.get("type") == "text":
                try:
                    if json.loads(block.get("text", "")) == structured:
                        break
                except (ValueError, TypeError):
                    pass
        else:
            content.append({"type": "text", "text": json.dumps(structured)})
    return response


def validate(value, schema, path="arguments"):
    types = {"object": dict, "string": str, "integer": int, "number": (int, float),
             "boolean": bool, "array": list, "null": type(None)}
    kind = schema.get("type")
    if isinstance(kind, list):
        for member in kind:
            try:
                validate(value, {**schema, "type": member}, path)
                return
            except ReviewError:
                pass
        raise ReviewError(f"{path}: expected {' or '.join(kind)}.")
    if kind in types and (not isinstance(value, types[kind]) or kind in ("integer", "number") and isinstance(value, bool)):
        raise ReviewError(f"{path}: expected {kind}.")
    if "enum" in schema and value not in schema["enum"]:
        raise ReviewError(f"{path}: invalid enum value.")
    if kind == "object":
        properties = schema.get("properties", {})
        unknown = set(value) - set(properties)
        if schema.get("additionalProperties") is False and unknown:
            allowed = ", ".join(properties) or "none"
            raise ReviewError(f"{path}: unknown argument(s): {', '.join(sorted(unknown))}. Allowed arguments: {allowed}.")
        required = set(schema.get("required", []))
        missing = required - set(value)
        if missing:
            raise ReviewError(f"{path}: missing required argument(s): {', '.join(sorted(missing))}.")
        for key, entry in value.items():
            if key in properties:
                # Binary Ninja treats a null optional parameter as absent.
                if entry is None and key not in required:
                    continue
                validate(entry, properties[key], path + "." + key)
    if kind == "array":
        for index, item in enumerate(value):
            validate(item, schema.get("items", {}), f"{path}[{index}]")
    if kind == "integer":
        if value < schema.get("minimum", value) or value > schema.get("maximum", value):
            raise ReviewError(f"{path}: integer outside permitted range.")


def table_rows(call_result):
    """Parse the native 6.0 list response. Unknown formats fail closed."""
    if call_result.get("isError"):
        error = client_result(call_result)
        text = "\n".join(c.get("text", "") for c in error["content"] if c.get("type") == "text")
        raise ReviewError(text or "Native view list failed.")
    content = "\n".join(c.get("text", "") for c in call_result.get("content", []) if c.get("type") == "text")
    lines = [line for line in content.splitlines() if line.startswith("|")]
    if len(lines) < 2:
        raise ReviewError("Native list response is not a recognized table.")
    header = [v.strip() for v in lines[0].split("|")[1:-1]]
    return [dict(zip(header, [v.strip() for v in line.split("|")[1:-1]])) for line in lines[2:]]


class NativeSession:
    def __init__(self, url, token="", timeout=30):
        parts = urlsplit(url)
        if parts.scheme != "http" or parts.hostname not in ("127.0.0.1", "localhost") or parts.username:
            raise ReviewError("Upstream must be a local HTTP MCP URL.")
        self.url, self.timeout = url, timeout
        self.headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        if token:
            self.headers["Authorization"] = "Bearer " + token
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self.counter = 0
        self.context = None
        self.tools = {}
        self.lock = threading.RLock()

    def rpc(self, method, params=None, notification=False):
        self.counter += 1
        payload = {"jsonrpc": "2.0", "method": method, "params": params or {}}
        if not notification:
            payload["id"] = self.counter
        request = urllib.request.Request(self.url, data=json.dumps(payload).encode(), headers=self.headers)
        with self.opener.open(request, timeout=self.timeout) as response:
            if response.headers.get("Mcp-Session-Id"):
                self.headers["Mcp-Session-Id"] = response.headers["Mcp-Session-Id"]
            if response.status == 202:
                return {}
            if "text/event-stream" in response.headers.get("Content-Type", ""):
                data = []
                while True:
                    raw_line = response.readline()
                    if not raw_line:
                        raise ReviewError("Upstream stream ended without a response.")
                    line = raw_line.decode("utf-8").rstrip("\r\n")
                    if line.startswith("data:"):
                        data.append(line[5:].lstrip())
                    elif not line and data:
                        message = json.loads("\n".join(data))
                        data = []
                        if message.get("id") == payload.get("id"):
                            return message
            return json.loads(response.read())

    def initialize(self, params):
        params = deepcopy(params)
        params["capabilities"] = {}  # Gateway does not implement upstream-to-client callbacks.
        response = self.rpc("initialize", params)
        if "result" not in response:
            raise ReviewError("Native MCP initialization failed.")
        self.headers["MCP-Protocol-Version"] = response["result"]["protocolVersion"]
        self.rpc("notifications/initialized", notification=True)
        cursor = None
        for _ in range(20):
            listing = self.rpc("tools/list", {"cursor": cursor} if cursor else {})
            page = listing.get("result", {})
            for tool in page.get("tools", []):
                name = tool["name"]
                # Check live schemas against the observed catalog, including required fields.
                if name in CATALOG and tool.get("inputSchema") == CATALOG[name]:
                    self.tools[name] = tool
            cursor = page.get("nextCursor")
            if not cursor:
                break
        response["result"]["serverInfo"] = {"name": "binaryninja_ai_review", "version": VERSION}
        response["result"]["capabilities"] = {"tools": {"listChanged": False}}
        response["result"]["instructions"] = (
            "Use bn_binary_view_list then bn_binary_view_set_active to select an already-created view. "
            "Pass a handle from the binaryView column (for example view_1), not the openItem column (item_1). "
            "changed, mutation, and warnings are output fields, not selection arguments. "
            "Function/variable tools require a function START. Use review_function_at(address) for an instruction inside a body. "
            "Write tools stage proposals for human acceptance in Binary Ninja's AI Review sidebar. "
            "QUEUED means database unchanged. Reads reflect accepted database state. "
            "Use review_list_changes to inspect outcomes. Never assume a pending rename or type exists. "
            "Variable tools select by current variable name; optional index is informational and cannot disambiguate names. "
            "Unsupported mutations, saves, opening/closing items, and dependency imports are blocked.")
        return response["result"]

    def descriptors(self):
        tools = []
        for name, original in self.tools.items():
            if name not in READ_TOOLS | WRITE_TOOLS | CONTROL_TOOLS:
                continue
            tool = deepcopy(original)
            tool["inputSchema"] = review_schema(name)
            if name in WRITE_TOOLS:
                tool.pop("outputSchema", None)
                tool["description"] = "STAGES A PROPOSAL; applies only after human acceptance in AI Review. " + tool.get("description", "")
            tool["annotations"] = {"readOnlyHint": name in READ_TOOLS, "openWorldHint": False}
            tools.append(tool)
        return tools + LOCAL_TOOLS

    def call_native(self, name, args):
        response = self.rpc("tools/call", {"name": name, "arguments": args})
        if "error" in response:
            error = response["error"]
            raise ReviewError(f"Built-in MCP {name} failed ({error.get('code')}): {error.get('message', 'Unknown error')}")
        value = response.get("result")
        if not isinstance(value, dict) or not isinstance(value.get("content"), list):
            raise ReviewError(f"Built-in MCP {name} returned an invalid tool result.")
        return value

    def verify_target(self):
        if self.context is None:
            raise ReviewError("Select a binary view with bn_binary_view_set_active first.")
        active = self.call_native("bn_binary_view_get_active", {})
        if active.get("isError"):
            return active
        if (active.get("structuredContent", {}).get("binaryView") or {}).get("handle") != self.context["handle"]:
            raise ReviewError("Native MCP target changed; select the intended binary view again.")

    def call(self, name, args, stage, list_changes, locate_function=None):
        if name == "review_list_changes":
            validate(args, LOCAL_TOOLS[0]["inputSchema"])
            return result({"changes": list_changes(self.context)})
        if name == "review_function_at":
            validate(args, LOCAL_TOOLS[1]["inputSchema"])
            error = self.verify_target()
            if error:
                return error
            if locate_function is None:
                raise ReviewError("Function lookup is unavailable in this review host.")
            args = {key: value for key, value in args.items() if value is not None}
            return result(locate_function(self.context, args))
        if name not in self.tools or name not in READ_TOOLS | WRITE_TOOLS | CONTROL_TOOLS:
            raise ReviewError("Tool blocked: unsupported mutation, unknown tool, or schema changed.")
        validate(args, review_schema(name))
        args = {key: value for key, value in args.items() if value is not None}
        warnings = ["Type parsing never imports dependencies while staging."]
        if name in VARIABLE_TOOLS and "index" in args:
            args.pop("index")
            warnings.append("index is informational and was ignored. The target is selected by its exact current variable name; ambiguous names are rejected.")
        if name in READ_TOOLS:
            return self.call_native(name, args)
        if name == "bn_binary_view_set_active":
            rows = table_rows(self.call_native("bn_binary_view_list", {"limit": 1000}))
            match = [r for r in rows if r.get("binaryView") == args["binaryView"] and r.get("created") == "true"]
            if len(match) != 1:
                created = [r for r in rows if r.get("created") == "true"]
                item_views = [r for r in created if r.get("openItem") == args["binaryView"]]
                candidates = item_views or created
                choices = ", ".join(f"{r.get('binaryView')} ({r.get('viewType', 'view')})" for r in candidates[:10])
                detail = (f"{args['binaryView']!r} is an open-item handle. " if item_views else "")
                raise ReviewError("binaryView must be an already-created view handle from the binaryView column of "
                                  "bn_binary_view_list. " + detail + "Available created views: " + (choices or "none") +
                                  ". Run bn_binary_view_list and select the intended view.")
            response = self.call_native(name, args)
            if response.get("isError"):
                return response
            content = response.get("structuredContent", {})
            if not content.get("openItem"):
                raise ReviewError("Native view selection failed.")
            self.context = {"handle": content["binaryView"]["handle"],
                            "viewType": content["binaryView"]["viewType"],
                            "sessionId": content["openItem"]["sessionId"]}
            return response
        error = self.verify_target()
        if error:
            return error
        proposal = stage(self.context, name, args)
        return result({**proposal.summary(), "applied": False,
                       "message": "QUEUED FOR HUMAN REVIEW. Database unchanged.",
                       "warnings": warnings})

    def close(self):
        if "Mcp-Session-Id" in self.headers:
            try:
                request = urllib.request.Request(self.url, headers=self.headers, method="DELETE")
                self.opener.open(request, timeout=2).close()
            except Exception:
                pass


class ReviewProxy:
    def __init__(self, stage, list_changes, upstream="http://127.0.0.1:24642/mcp", upstream_token="", port=24643,
                 token=None, require_auth=True, on_error=None, locate_function=None):
        self.stage, self.list_changes = stage, list_changes
        self.locate_function = locate_function
        self.upstream, self.upstream_token, self.port = upstream, upstream_token, port
        self.token = token if token is not None else secrets.token_urlsafe(32)
        if not isinstance(require_auth, bool):
            raise ReviewError("Proxy require_auth must be a boolean.")
        if not isinstance(self.token, str) or not self.token.isascii() or not self.token or any(c.isspace() for c in self.token):
            raise ReviewError("Expected a non-empty ASCII proxy token without whitespace.")
        self.require_auth = require_auth
        self.on_error = on_error
        self.last_error = ""
        self.successful_initializations = 0
        self.sessions = {}
        self.server = self.thread = None
        self.lock = threading.RLock()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server.server_port}/mcp" if self.server else ""

    def connection_status(self):
        with self.lock:
            return {"clients": len(self.sessions), "successful_initializations": self.successful_initializations,
                    "last_error": self.last_error}

    def handle(self, payload, session_id):
        request_id, method = payload.get("id"), payload.get("method")
        params = payload.get("params", {})
        if payload.get("jsonrpc") != "2.0" or not isinstance(params, dict):
            raise ReviewError("Invalid JSON-RPC request.")
        if method == "initialize":
            with self.lock:
                if len(self.sessions) >= 32:
                    raise ReviewError("Too many MCP sessions; restart the review proxy.")
            session = NativeSession(self.upstream, self.upstream_token)
            try:
                value = session.initialize(params)
            except Exception as error:
                session.close()
                upstream = urlsplit(self.upstream)
                message = (f"Cannot initialize built-in MCP at {upstream.hostname}:{upstream.port or 80}: {error}. "
                           "Check Plugins > MCP > Start Server and the built-in connection URL/authorization.")
                with self.lock:
                    self.last_error = message
                if self.on_error is not None:
                    try:
                        self.on_error(message)
                    except Exception:
                        pass  # Diagnostic logging must not replace the transport error.
                raise UpstreamUnavailable(message) from error
            session_id = uuid4().hex
            with self.lock:
                self.sessions[session_id] = session
                self.successful_initializations += 1
                self.last_error = ""
        else:
            with self.lock:
                session = self.sessions.get(session_id)
            if session is None:
                if session_id:
                    raise ExpiredSession("Review session expired; initialize the MCP client again.")
                raise ReviewError("Unknown session; initialize the MCP client again.")
            with session.lock:
                if method == "tools/list":
                    value = {"tools": session.descriptors()}
                elif method == "tools/call":
                    try:
                        value = session.call(params.get("name"), params.get("arguments", {}), self.stage, self.list_changes,
                                             self.locate_function)
                    except Exception as error:
                        value = result({"error": str(error), "applied": False}, error=True)
                    value = client_result(value)
                elif method == "ping":
                    value = {}
                elif method in ("notifications/initialized", "notifications/cancelled") and "id" not in payload:
                    return None, session_id
                else:
                    raise ReviewError("JSON-RPC method blocked by review gateway.")
        return {"jsonrpc": "2.0", "id": request_id, "result": value}, session_id

    def start(self):
        gateway = self
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def respond(self, code, body=None, session_id=None):
                encoded = json.dumps(body).encode() if body is not None else b""
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                if code == 401:
                    self.send_header("WWW-Authenticate", 'Bearer realm="Binary Ninja AI Review"')
                if session_id:
                    self.send_header("Mcp-Session-Id", session_id)
                self.end_headers()
                self.wfile.write(encoded)

            def authorized(self):
                if self.path != "/mcp":
                    self.respond(404, {"error": "Unknown review endpoint."})
                    return False
                if self.headers.get("Origin") is not None:
                    self.respond(403, {"error": "Browser-origin requests are not accepted by the local review proxy."})
                    return False
                if gateway.require_auth and not hmac.compare_digest(
                        self.headers.get("Authorization", "").encode("utf-8"), ("Bearer " + gateway.token).encode("ascii")):
                    self.respond(401, {"error": "Review proxy authentication failed. Use AI Review > Copy Review Connection Info "
                                               "or disable proxy authentication in the local plugin menu."})
                    return False
                return True

            def do_POST(self):
                if not self.authorized():
                    return
                payload = {}
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if not 0 < length <= 262144:
                        raise ReviewError("Expected a JSON request up to 256 KiB.")
                    payload = json.loads(self.rfile.read(length))
                    if not isinstance(payload, dict):
                        raise ReviewError("Batch JSON-RPC requests are not supported.")
                    body, session_id = gateway.handle(payload, self.headers.get("Mcp-Session-Id"))
                    self.respond(200 if body is not None else 202, body, session_id)
                except Exception as error:
                    status = getattr(error, "http_status", 400)
                    self.respond(status, {"jsonrpc": "2.0", "id": payload.get("id") if isinstance(payload, dict) else None,
                                          "error": {"code": -32600 if status == 400 else -32000, "message": str(error)}})

            def do_GET(self):
                if not self.authorized():
                    return
                self.respond(405, {"error": "Use POST; SSE subscriptions are not offered."})

            def do_DELETE(self):
                if not self.authorized():
                    return
                with gateway.lock:
                    session = gateway.sessions.pop(self.headers.get("Mcp-Session-Id"), None)
                if session:
                    session.close()
                self.respond(200)

        self.server = ThreadingHTTPServer(("127.0.0.1", self.port), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True, name="BN AI Review MCP")
        self.thread.start()

    def stop(self):
        server, self.server = self.server, None
        if server:
            server.shutdown()
            server.server_close()
        with self.lock:
            sessions, self.sessions = self.sessions, {}
        for session in sessions.values():
            session.close()
