"""Advertised schemas and error results at the gateway's HTTP tool-call seam."""
from copy import deepcopy
import json
import unittest
import urllib.request

from mcp_fixture import gateway, TOOLS, NO_ACTIVE


class McpSchemaTests(unittest.TestCase):
    def setUp(self):
        self.scope = gateway()
        self.proxy = self.scope.__enter__()
        self.addCleanup(self.scope.__exit__, None, None, None)
        self.sid = None
        self.counter = 0
        self.rpc("initialize", {"protocolVersion": "2025-11-25", "capabilities": {},
                 "clientInfo": {"name": "schema-regression", "version": "1"}})
        self.session = self.proxy.sessions[self.sid]

    def rpc(self, method, params):
        self.counter += 1
        payload = {"jsonrpc": "2.0", "id": self.counter, "method": method, "params": params}
        headers = {"Content-Type": "application/json"}
        if self.sid:
            headers["Mcp-Session-Id"] = self.sid
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(urllib.request.Request(self.proxy.url, data=json.dumps(payload).encode(), headers=headers), timeout=3) as response:
            self.sid = response.headers.get("Mcp-Session-Id", self.sid)
            return json.load(response)["result"]

    def call(self, name, args=None):
        return self.rpc("tools/call", {"name": name, "arguments": args or {}})

    def assertToolError(self, response, message):
        self.assertTrue(response["isError"])
        self.assertNotIn("structuredContent", response)
        text = "\n".join(block.get("text", "") for block in response["content"])
        self.assertIn(message, text)
        return text

    def test_item_handle_error_names_created_view_handles_without_selecting(self):
        text = self.assertToolError(self.call("bn_binary_view_set_active", {"binaryView": "item_1"}), "binaryView")
        self.assertIn("view_1", text)
        self.assertIn("view_2", text)
        self.assertIn("open-item", text)
        self.assertNotIn("view_3", text)
        self.assertIsNone(self.session.context)
        self.assertFalse(any(name == "bn_binary_view_set_active" for name, _ in self.session.forwarded))

    def test_input_validation_error_cannot_violate_control_success_schema(self):
        response = self.call("bn_binary_view_set_active", {"binaryView": "item_1", "changed": True, "mutation": "setActive"})
        self.assertToolError(response, "unknown argument(s): changed, mutation")
        self.assertEqual(self.session.forwarded, [])

    def test_native_no_active_error_is_text_without_success_schema_fields(self):
        self.assertToolError(self.call("bn_binary_view_info"), "no_active_binary_view")
        self.assertIsNone(self.session.context)

    def test_native_error_structure_is_preserved_as_text_when_content_is_empty(self):
        original = {"content": [], "structuredContent": deepcopy(NO_ACTIVE), "isError": True, "_meta": {"test": 1}}
        self.session.responses["bn_binary_view_info"] = {"result": original}
        response = self.call("bn_binary_view_info")
        text = self.assertToolError(response, "no_active_binary_view")
        self.assertIn(NO_ACTIVE["errorMessage"], text)
        self.assertEqual(response["_meta"], {"test": 1})
        self.assertIn("structuredContent", original)

    def test_native_error_without_structured_content_stays_readable(self):
        self.session.responses["bn_binary_view_info"] = {"result": {
            "content": [{"type": "text", "text": "Native read failed"}], "isError": True}}
        self.assertToolError(self.call("bn_binary_view_info"), "Native read failed")

    def test_native_json_rpc_error_is_not_swallowed_into_empty_success(self):
        self.session.responses["bn_binary_view_triage"] = {"error": {"code": -32603, "message": "Injected native RPC error"}}
        self.assertToolError(self.call("bn_binary_view_triage"), "Injected native RPC error")

    def test_native_list_error_is_not_hidden_by_table_parser(self):
        self.session.responses["bn_binary_view_list"] = {"result": {
            "content": [{"type": "text", "text": "View list unavailable"}], "isError": True}}
        self.assertToolError(self.call("bn_binary_view_set_active", {"binaryView": "view_1"}), "View list unavailable")
        self.assertIsNone(self.session.context)

    def test_failed_native_selection_preserves_error_and_unbound_context(self):
        self.session.responses["bn_binary_view_set_active"] = {"result": {
            "content": [], "structuredContent": {"errorCode": "closed_view", "errorMessage": "View closed"}, "isError": True}}
        self.assertToolError(self.call("bn_binary_view_set_active", {"binaryView": "view_1"}), "closed_view")
        self.assertIsNone(self.session.context)

    def test_valid_selection_and_reads_preserve_native_success_contracts(self):
        descriptors = {t["name"]: t for t in self.rpc("tools/list", {})["tools"]}
        for tool in TOOLS:
            if "outputSchema" in tool:
                self.assertEqual(descriptors[tool["name"]]["outputSchema"], tool["outputSchema"])
        idle = self.call("bn_binary_view_get_active")
        self.assertEqual(idle["structuredContent"], {"binaryView": None, "warnings": []})
        selected = self.call("bn_binary_view_set_active", {"binaryView": "view_1"})
        self.assertFalse(selected["isError"])
        self.assertEqual(set(selected["structuredContent"]), {"binaryView", "openItem", "changed", "mutation", "warnings"})
        self.assertEqual(self.session.context, {"handle": "view_1", "viewType": "ELF", "sessionId": 1})
        self.assertEqual(self.call("bn_binary_view_info")["structuredContent"]["binaryView"]["handle"], "view_1")

    def test_uncreated_view_remains_blocked(self):
        self.assertToolError(self.call("bn_binary_view_set_active", {"binaryView": "view_3"}), "already-created")
        self.assertIsNone(self.session.context)

    def test_address_lookup_requires_selected_view_and_has_a_valid_contract(self):
        self.assertToolError(self.call("review_function_at", {"address": "0x1020"}), "Select a binary view")
        self.call("bn_binary_view_set_active", {"binaryView": "view_1"})
        response = self.call("review_function_at", {"address": "0x1020", "arch": None})
        self.assertEqual(response["structuredContent"]["address"], "0x1020")
        self.assertEqual(response["structuredContent"]["functions"][0]["function"], "0x1000")
        self.assertFalse(response["isError"])

    def test_address_lookup_detects_retargeted_native_session(self):
        self.call("bn_binary_view_set_active", {"binaryView": "view_1"})
        self.session.active["handle"] = "view_2"
        self.assertToolError(self.call("review_function_at", {"address": "0x1020"}), "target changed")

    def test_address_lookup_input_errors_are_outside_its_output_schema(self):
        self.assertToolError(self.call("review_function_at", {"function": "0x1020"}), "unknown argument")


if __name__ == "__main__":
    unittest.main()
