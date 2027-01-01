# Binary Ninja AI Review

**Version 0.2.6** — [Changelog](CHANGELOG.md)

Accept/reject review for edits submitted through Binary Ninja's **built-in GUI MCP server**. Proposed changes appear as diffs in the native sidebar and code/IL views, with **Accept** / **Reject** buttons in a review card inside each code pane. The open BinaryView receives an edit only when you choose **Accept**.

Agents must connect through the plugin's localhost review proxy; connections directly to the built-in MCP server bypass review. The queue, inline renderer, proxy transport, and Qt review card have automated coverage (124 unit tests plus optional Qt and MCP client checks). Run the [native smoke test](#native-smoke-test) once after install to confirm behavior in your Binary Ninja build.

**Requirements:** Binary Ninja **6.0.10601** or newer with the built-in MCP server enabled.

## How it works

```mermaid
flowchart LR
    A[AI agent] --> P[Review MCP proxy]
    P -->|Allowlisted read tools| N[Built-in MCP server]
    N --> B[Open database]
    P -->|Supported writes| Q[In-memory proposal queue]
    Q --> U[AI Review sidebar]
    Q --> I[Code-pane review card]
    Q --> R[Inline code and IL diff rows]
    U -->|Accept: check preconditions and apply| B
    I -->|Accept: same checks and undo| B
    U -->|Reject| D[Discard proposal]
    I -->|Reject| D
```

The proxy listens on `127.0.0.1:24643/mcp` and connects to your built-in server, normally `http://127.0.0.1:24642/mcp`. The UI proxy uses no authentication on its localhost-only listener. Agents must use the proxy endpoint. **Connections directly to the built-in server bypass review.** The plugin does not disable or patch the built-in server.

The documented MCP extension API registers additional tools and rejects duplicate tool names. It does not expose a documented callback for replacing built-in mutation execution. A gateway is therefore the practical integration boundary. Sources: [built-in MCP server guide](https://docs.binary.ninja/guide/mcp.html), [MCP extension API](https://dev-api.binary.ninja/binaryninja.mcp-module.html), and [sidebar example](https://github.com/Vector35/binaryninja-api/blob/dev/python/examples/hellosidebar.py).

## Install and connect

1. Copy the complete `bn_ai_review` folder into Binary Ninja's user plugin directory (or extract it from a release zip into that directory). Find the path by running `binaryninja.user_plugin_path()` in the Python console. On macOS it is usually `~/Library/Application Support/Binary Ninja/plugins/`.
2. Restart Binary Ninja and open your database. No pip packages are required in Binary Ninja; the plugin uses its bundled Python and PySide6.
3. Start the built-in server with **Plugins → MCP → Start Server**. Its connection info can be copied from **Plugins → MCP → Copy Connection Info**.
4. Open the **± AI Review** sidebar. Click **Start proxy** and enter the built-in URL (typically `http://127.0.0.1:24642/mcp`). The plugin reads any upstream token from Binary Ninja's own `ui.mcp.token` setting.
5. Click **Copy connection**. Replace the agent's direct Binary Ninja MCP connection with that URL. No Authorization header is needed. The proxy normally uses port **24643**, not 24642. Close any existing direct client connection before testing review.
6. Through the proxy, call `bn_binary_view_list`, then `bn_binary_view_set_active` with a handle from the **binaryView** column whose **created** value is `true`, for example `{"binaryView":"view_1"}`. `item_1` is an **openItem** handle and can contain multiple views. `changed`, `mutation`, and `warnings` are returned fields, not inputs. The proxy blocks selection that would create a new BinaryView.
7. Ask the agent to make an edit. Its MCP result says `pending`, includes a proposal ID, and explicitly says `applied: false`. Open its function in Linear or Graph, at any IL level, to review it with the code-pane card's buttons or the sidebar. Matching code/IL lines also show compact before/after previews.

For a client using JSON MCP configuration, the entry has this shape (substitute the values copied from the plugin):

```json
{
  "mcpServers": {
    "binaryninja-review": {
      "url": "http://127.0.0.1:24643/mcp"
    }
  }
}
```

Use **Stop proxy** when finished. Pending proposals remain available for local review. Start is disabled while running or stopping; Stop and Copy connection are disabled while stopped or changing state. Reconnect the agent after restarting the proxy to establish a new MCP session.

## OpenCode connection

No proxy token is required. Use:

```json
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "binaryninja-mcp": {
      "type": "remote",
      "url": "http://127.0.0.1:24643/mcp",
      "enabled": true,
      "oauth": false
    }
  }
}
```

Existing clients that retain their old Authorization header also connect. The UI proxy ignores legacy `connection.json` token settings and no longer exposes authentication menu commands. It stays bound to `127.0.0.1` and rejects browser-origin requests. The built-in server's authentication is separate: the plugin still reads Binary Ninja's configured upstream token when needed. OpenCode documents `oauth: false` in its [MCP configuration guide](https://opencode.ai/docs/mcp-servers/#disabling-oauth).

If a tool reports `no_active_binary_view`, call `bn_binary_view_list` and select the intended already-created view with `bn_binary_view_set_active`. Selection belongs to the MCP session; merely displaying a database in the GUI does not establish that session's target. After updating the plugin, restart Binary Ninja, start both servers, and reconnect OpenCode so it refreshes its session and tool metadata.

If OpenCode reports `SSE error: Non-200 status code (405)`, inspect the preceding Streamable HTTP failure and the plugin's **Print Plugin Status** output. Ensure **Plugins → MCP → Start Server** is running and the proxy's upstream URL matches **MCP → Copy Connection Info**. A listening review proxy alone does not mean its upstream server is available. `opencode mcp list` tests initialization and tool discovery without calling database write tools.

## Review controls

- **Code-pane Accept / Reject**: single-click the actual Qt buttons in the **AI Review** card at the bottom-right of the code viewport. The selector chooses one proposal when several apply to the current function. Buttons work across IL levels and in Linear/Graph without opening the sidebar. Global type proposals are also available in these cards.
- **AI Review Inline** render layer: always enabled. Binary Ninja does not display always-enabled layers in its layer toggle menu. The layer adds no rows when there are no matching unresolved proposals.
- **Accept selected / Reject selected**: review one or several selected proposals.
- **Accept all pending / Reject all pending**: review all pending proposals in this view.
- **Go to address**, or double-click a row: navigate to the edit's address.
- **Show resolved changes**: inspect accepted, rejected, conflicting, failed, or expired proposals.
- **Clear resolved**: remove resolved proposal history from memory.
- **Ctrl+Enter / Ctrl+Backspace** while focus is inside the panel: accept/reject selected. Qt maps these to Command on macOS.

Edits in one proposal are applied in one undo transaction. Multiple selected proposals are independent transactions, processed in order. Normal Binary Ninja Undo reverses accepted edits. Save the database through Binary Ninja when ready; this plugin never saves the database or patches an original file automatically.

Inline rows show the proposal ID, status, and compact red/green before/after text. In HLIL/Pseudo C and graphs, variable changes attach to the first rendered use of the stable variable ID, with a function-level fallback. Linear MLIL/LLIL/disassembly use the function entry for variable and function-level previews, avoiding repetition across independently rendered blocks. Address edits appear at an exact rendered address. Controls on an atomic batch review the entire proposal; the card states how many edits it covers.

Accepting or rejecting from either location updates the same queue and refreshes matching open panes. Conflicting or failed changes show an error and disable **Accept** while retaining **Reject**. Resolved proposals disappear from the code pane and remain available in sidebar history. Inline previews and the card shorten long text; the sidebar retains the full diff. Edits outside the current function remain available in the sidebar.

Preview rows use Binary Ninja's [RenderLayer API](https://api.binary.ninja/binaryninja.renderlayer-module.html). Render callbacks only read immutable snapshots. Native pane ownership uses the public [UIContext tab/pane APIs](https://github.com/Vector35/binaryninja-api/blob/dev/ui/uicontext.h). Actual Qt controls attach through the public [View widget/current-function APIs](https://github.com/Vector35/binaryninja-api/blob/dev/ui/viewframe.h). The card is anchored inside the viewport, rather than embedded at individual rendered rows: the public Linear API does not expose line-to-pixel mapping. It adapts to resizing and remains independent of scrolling, graph zoom, and token double-click notifications.

## Supported tools

The proxy advertises 63 tools for the inspected version: 43 allowlisted native reads, selection of existing views, 17 staged write tools, `review_list_changes`, and `review_function_at`.

| Staged operation | Built-in tools |
| --- | --- |
| Address comments | `bn_comment_set`, `bn_comment_delete` |
| Function/data/other symbols | `bn_symbol_rename`, `bn_symbol_define`, `bn_symbol_undefine` |
| Function signatures | `bn_function_prototype_set` |
| Variable names and types | `bn_variable_rename`, `bn_variable_set_type` |
| Type definitions | `bn_type_define` |
| Struct, union, enum definitions | `bn_type_struct_create/modify`, `bn_type_union_create/modify`, `bn_type_enum_create/modify` |
| Type deletion and rename | `bn_type_delete`, `bn_type_rename` |

Other mutations, including section changes, data-variable definitions, calling-convention changes, file opening/closing/saving, and analysis-control requests, are blocked. The installed built-in tool list has no byte-patch tool. There is no remote Accept/Reject tool; applying a proposal requires the local UI action.

Read tool names are explicitly allowlisted because the inspected native server does not provide `readOnlyHint` annotations. Live input schemas must exactly match `catalog.json`; a new or changed schema is blocked until the adapter is reviewed. `bn_type_parse` is not forwarded because its default dependency-import option can change the view.

For variable edits, pass `function`, the current `variable` name from `bn_variable_list`, and `newName` or the desired type. The proxy also advertises optional `index` for compatibility with clients that supply a list-row hint. Its result warns that this hint was ignored; it cannot select among duplicate names. After staging, the edit is bound to the selected variable's stable native identifier, rather than its name or a row index. Reconnect MCP clients after an update so they refresh the proxy's tool schemas.

If you have an instruction address, first call `review_function_at` with `{"address":"0x401128"}` after selecting the intended view. Choose the intended `function` start and `arch` from its `functions` array, then use that start with `bn_variable_list`, `bn_function_info`, or write tools. Multiple candidates remain explicit. Adding `arch` cannot turn an instruction address into a function start. `bn_function_list` with `end` requires `start` or `address`; those are input constraints, not output-schema failures.

## Guarantees and limits

- Staging builds previews from existing state. Type parsing always passes `import_dependencies=False`, including when the native request omits the flag or requests imports. The queued result reports this restriction. Dependency imports are not part of the supported write surface.
- Proposals capture the native MCP target's file session ID and BinaryView type, then bind to that open UI view. Switching the visible tab does not retarget a pending edit. Closing or replacing its view expires it.
- Acceptance checks the field being changed against its captured state. Variable name/type writes preserve the latest value of the other field, so independent proposals can be accepted in either order. Named type edits check their own definition and, for renames, destination availability.
- Proposed types also capture transitive named type dependencies, including inherited bases. Changing a referenced type causes a conflict; changing an unrelated type does not. The plugin never blindly rebases all pending proposals after an acceptance.
- A proposal batch checks every precondition before its first write and reverts its undo transaction on failure.
- Retry calls with the same pending edit are deduplicated. Two different pending edits to the same field remain separate; accepting one generally makes the other conflict.
- Reads see the accepted database state. Pending names and types are not visible to subsequent native reads. For dependent work, accept the prerequisite and have the agent request a fresh proposal. There is no overlay database or speculative decompilation.
- The sidebar shows full diffs; code/IL rows show compact previews, and the code-pane card provides real Qt buttons. Previews do not produce speculative decompilation. A button captures its proposal and view on press; navigation or view replacement cancels stale clicks. A short cooldown prevents a double-click from approving the next proposal.
- Pending changes and resolved history live only in memory and are lost when Binary Ninja exits. They are not written to `.bndb` metadata.
- The queue allows at most 1,000 pending proposals per view. The proxy accepts up to 32 sessions and limits JSON request bodies to 256 KiB. Streamable HTTP POST is supported; SSE subscriptions and server-to-client callbacks are not offered.
- The source targets the observed Binary Ninja 6.0.10601 APIs and tool schemas. Newer builds require compatibility verification.

## Verification

From a terminal in the plugin directory:

```sh
python3 -m unittest discover -s tests -v
```

The 124 automated tests cover proposal staging, acceptance and rejection, field-specific conflicts, independent edits, dependency tracking, rollback, stable variable identity, view ownership/closure, deleted Qt wrappers, startup output, tool policy and schema validation. Renderer checks cover Linear/Graph previews, MLIL/LLIL dispatch, entry-only placement, split-pane refreshes, immutable snapshots, and resolved-row removal. Function lookup checks distinguish exact starts, interior addresses, missing functions, architecture mismatches, and multiple candidates. Additional regressions verify native tab/pane discovery, explicit cache rebuilding, menu validity, cancellation, and asynchronous listener shutdown. These tests use API doubles and do not open or modify a database.

Nineteen separate Qt tests use real PySide6 widgets and `QTest.mouseClick` to exercise Accept/Reject, proposal selection, conflicts, navigation between press and release, hidden tabs, closed/split panes, resizing, IL-independent controls, sequential variable name/type acceptance, global types, double-click protection, sidebar server-state controls, and the combined loader/MCP worker → GUI refresh → button acceptance path. The native View interfaces and database are doubled; the Qt event loop, timers, widgets, and mouse clicks are real. A separate check with Binary Ninja's bundled Qt also passed GUI-thread callback dispatch and actual button mouse events. Run them with PySide6 and an offscreen platform plugin available:

```sh
QT_QPA_PLATFORM=offscreen python3 tests/qt_overlay_check.py -v
```

The real MCP TypeScript SDK's `Client.callTool` validator passed 17 integration cases against the gateway, including successful native structured results, schema-safe errors, function lookup results, and union-type input validation. The fixture uses recorded native schemas and response doubles; no proposals or database writes occur. Node.js and npm are needed only for this optional test:

```sh
npm install --prefix tests/mcp_client --ignore-scripts --no-audit --no-fund
python3 tests/mcp_client_check.py
```

The earlier `-32602` failures came from structured error objects being returned under success-only output schemas. MCP's [tool error convention](https://modelcontextprotocol.io/specification/2025-11-25/server/tools#error-handling) supports text content with `isError: true`; the [TypeScript client's validator](https://github.com/modelcontextprotocol/typescript-sdk/blob/v1.x/src/client/index.ts) validates structured content whenever present. Success schemas remain intact; errors now carry their original messages as text.

Connection regressions cover concurrent startup, private atomic settings, unchanged client credentials across restarts, disabling/re-enabling authentication, browser-origin rejection, expired sessions, upstream failures, and status diagnostics.

An isolated check against the installed Binary Ninja SDK passed actual Platform/Architecture pointer conversion, variable identifier, immutable type, token, and Linear line serialization checks. Ownership and writes are doubled; no database is opened or changed. Run it with the installed Python API, for example on macOS:

```sh
PYTHONPATH='/Applications/Binary Ninja.app/Contents/Resources/python' python3 tests/native_api_check.py
```

These checks verify transport, native API compatibility, and real Qt button behavior in isolation. They do not verify embedding or clicking the card inside the running Binary Ninja GUI. A native smoke test is necessary after restarting the application.

Native smoke test:

1. Start both servers and reconnect the client. Select the intended already-created view. Stage a harmless comment in the visible function. Verify the original database comment remains unchanged and the sidebar, preview rows, and review card show the proposal without navigating or changing IL levels.
2. Single-click the card's **Reject** button. Verify both review locations remove it and the original comment remains unchanged.
3. Stage the comment again and single-click **Accept**. Verify the comment changes, the card disappears, and sidebar history reports acceptance. Undo the accepted edit normally.
4. Queue a variable rename and type change. Switch among Linear/Graph Pseudo C, HLIL, MLIL, and LLIL. Verify the card remains available and the proposal selector chooses the intended edit. Accept both separately; independent fields must not become stale.
5. Queue two unrelated type definitions and accept them separately from the card or sidebar. Verify both succeed. Changes to the same field or a referenced type must still produce a conflict.
6. Stage a comment, manually edit the real comment, and click **Accept**. Verify the manual edit survives, the proposal reports a conflict, and **Reject** remains available.
7. Switch databases, close/replace a split pane, and hide/show a tab with proposals pending. Verify queues stay separate, closed views cannot apply edits, and no deleted-ViewFrame warnings appear.
8. Confirm the startup message or run **Plugins → AI Review → Print Plugin Status**. With a relevant proposal and function visible, the status should report native pane/card counts, an active timer, and a visible review card. Check that Start is disabled while running and that Stop/Copy are disabled while stopped.

If previews are missing, run **Print Plugin Status**, then **Check Inline At Cursor** while a code address in the affected function is selected. The diagnostic traverses a separate native Pseudo C cursor, reports preview-row counts, and performs zero database writes. It does not verify mouse hit-testing. If the card is missing, include its status count and any `Review card:` warning in the bug report. Edits outside the visible function remain available in the sidebar; global type proposals are available in code-pane cards.

## Release package

From the parent directory of this repository, build an install zip without git metadata or test dependencies:

```sh
zip -r bn_ai_review.zip bn_ai_review \
  -x 'bn_ai_review/.git/*' \
  -x 'bn_ai_review/**/__pycache__/*' \
  -x 'bn_ai_review/**/node_modules/*'
```

Ship `bn_ai_review.zip`, `README.md`, `CHANGELOG.md`, and `LICENSE` together if you publish artifacts outside git.

## Files

- `CHANGELOG.md`: release history.
- `core.py`: proposal lifecycle and acceptance preflight.
- `backend.py`: Binary Ninja edit construction and undo transaction.
- `diagnostics.py`: startup/lifecycle print helper and read-only native cursor probe.
- `connection.py`: legacy credential-file helpers, retained for transport regression fixtures.
- `native.py`: tool policy, target resolution, and semantic adapters.
- `proxy.py`: local HTTP MCP gateway, native sessions, schema checks, and authentication.
- `runtime.py`: GUI-thread dispatch, explicit content refresh, server-state controls, and lifecycle hooks.
- `panes.py`: native tab/pane enumeration and stable C++ widget identity.
- `ui.py`: native sidebar and diff controls.
- `inline.py`: code-row placement, code-pane proposal selection, and bounded previews.
- `render.py`: read-only preview rows across native code and IL views.
- `overlay.py`: real Qt review card, captured click bindings, and pane lifecycle management.
- `catalog.json`: observed native input schemas.
- `tests/test_review.py`: dependency-free automated tests.
- `tests/test_inline.py`: inline renderer and shared-queue tests with API doubles.
- `tests/test_function_location.py`: exact/containing function lookup and ambiguity regressions.
- `tests/qt_overlay_check.py`: real Qt button, navigation, and lifecycle checks.
- `tests/test_mcp_schema.py`: HTTP output-schema and local lookup regressions.
- `tests/test_diagnostics.py`: startup/version/log-output regressions.
- `tests/test_connection.py`: credential lifecycle and HTTP authentication/session regressions.
- `tests/native_api_check.py`: isolated check against the installed SDK and native ABI.

MIT licensed. No third-party MCP plugin code is included.
