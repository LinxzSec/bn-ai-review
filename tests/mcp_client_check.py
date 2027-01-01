"""Exercise HTTP results with the actual MCP SDK's output-schema validator.

Install the pinned dependency with npm install --prefix tests/mcp_client, then
run python3 tests/mcp_client_check.py. An existing SDK installation can instead
be specified using --sdk-root /path/to/node_modules/@modelcontextprotocol/sdk.
"""
import argparse
import os
from pathlib import Path
import subprocess

from mcp_fixture import FixtureNativeSession, gateway


class ClientFixture(FixtureNativeSession):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.responses["bn_binary_view_triage"] = {"error": {
            "code": -32603, "message": "Injected native RPC error"}}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sdk-root", type=Path)
    args = parser.parse_args()
    env = os.environ.copy()
    if args.sdk_root:
        env["BN_REVIEW_MCP_SDK_ROOT"] = str(args.sdk_root.resolve())
    with gateway(ClientFixture) as proxy:
        completed = subprocess.run(["node", str(Path(__file__).with_name("mcp_client") / "check.mjs"), proxy.url],
                                   env=env, timeout=20)
    raise SystemExit(completed.returncode)
