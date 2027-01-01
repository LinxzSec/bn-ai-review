"""Recorded 6.0.10601 tool schemas with deterministic native response doubles.

The real gateway, session policy, and client validation run unchanged. No
Binary Ninja view is opened, edited, or saved by this fixture.
"""
from contextlib import contextmanager
from copy import deepcopy
import json
from pathlib import Path
from unittest.mock import patch

import test_review  # Install the existing Binary Ninja API doubles.
import bn_ai_review.proxy as module

TOOLS = json.loads(Path(__file__).with_name("native_schema_fixture.json").read_text())
NO_ACTIVE = {"errorCode": "no_active_binary_view",
             "errorMessage": "No active Binary Ninja binary view is selected"}
VIEW = {"handle": "view_1", "openItem": "item_1", "viewType": "ELF", "created": True}


class FixtureNativeSession(module.NativeSession):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.active = None
        self.forwarded = []
        self.responses = {}

    def rpc(self, method, params=None, notification=False):
        if method == "initialize":
            return {"result": {"protocolVersion": params["protocolVersion"]}}
        if method == "notifications/initialized":
            return {}
        if method == "tools/list":
            return {"result": {"tools": deepcopy(TOOLS)}}
        name = params["name"]
        self.forwarded.append((name, deepcopy(params["arguments"])))
        if name in self.responses:
            return deepcopy(self.responses[name])
        if name == "bn_binary_view_list":
            return {"result": {"content": [{"type": "text", "text":
                "| binaryView | openItem | viewType | created |\n"
                "| --- | --- | --- | --- |\n"
                "| view_1 | item_1 | ELF | true |\n"
                "| view_2 | item_1 | Raw | true |\n"
                "| view_3 | item_2 | ELF | false |"}], "isError": False}}
        if name == "bn_binary_view_set_active":
            self.active = deepcopy(VIEW)
            self.active["handle"] = params["arguments"]["binaryView"]
            self.active["viewType"] = "ELF" if self.active["handle"] == "view_1" else "Raw"
            return {"result": module.result({"binaryView": self.active,
                "openItem": {"handle": "item_1", "sessionId": 1}, "changed": True,
                "mutation": {"operation": name}, "warnings": []})}
        if name == "bn_binary_view_get_active":
            return {"result": module.result({"binaryView": self.active, "warnings": []})}
        if self.active is None:
            return {"result": {"content": [{"type": "text", "text": json.dumps(NO_ACTIVE)}],
                               "structuredContent": deepcopy(NO_ACTIVE), "isError": True}}
        if name == "bn_binary_view_info":
            return {"result": module.result({"binaryView": self.active, "warnings": []})}
        return {"result": {"content": [{"type": "text", "text": "| function | name |\n| --- | --- |"}],
                           "isError": False}}

    def close(self):
        pass


@contextmanager
def gateway(session_class=FixtureNativeSession):
    def no_stage(*_):
        raise AssertionError("Schema checks must not stage edits")
    with patch.object(module, "NativeSession", session_class):
        def locate(context, args):
            return {"address": args["address"], "functions": [{"function": "0x1000", "arch": "x86_64",
                     "platform": "linux-x86_64", "name": "sub_1000", "match": "containing"}]}
        proxy = module.ReviewProxy(no_stage, lambda _: [], port=0, require_auth=False, locate_function=locate)
        proxy.start()
        try:
            yield proxy
        finally:
            proxy.stop()
