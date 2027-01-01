# Changelog

All notable changes to Binary Ninja AI Review are documented here.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions use [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.2.6] - 2026-10-08

### Fixed

- Refreshes rendered contents whenever proposals are staged, accepted, or rejected.
- Both the refresh path and review cards enumerate panes through `UIContext.getTabs()` / `getAllViewFramesForTab()`, including split panes and inactive tabs, instead of assuming panes are children of the main window.
- Refreshes use `ViewFrame.refreshContents()` so pending previews do not depend on database analysis notifications.
- Review timers are created on QApplication's GUI thread, and card ownership uses native widget identity.

### Changed

- The localhost proxy always starts without authentication. Token-auth menu commands are removed; saved legacy token settings are no longer read by the UI proxy.
- **Start**, **Stop**, and **Copy connection** are enabled only when valid, in both the sidebar and Plugins menu. Start remains disabled until asynchronous shutdown releases the listener.

## [0.2.5]

### Added

- Single-click Qt **Accept** / **Reject** buttons in a code-pane review card, independent of annotation-token activation in Linear and Graph views (Pseudo C, HLIL, MLIL, LLIL, SSA variants, lifted IL, and disassembly).
- Proposal selector when several edits apply to the current function; same queue and conflict checks as the sidebar.
- `review_function_at` to resolve instruction addresses to exact or containing function starts without choosing or creating a function.

### Fixed

- Preview rows render in MLIL/LLIL; function-level previews do not repeat in every Linear IL block.
- Write-adapter errors distinguish an interior address, a missing function, an architecture mismatch, and ambiguity (for example `0x401128` inside `example_function` at start `0x401000`).
- Input validation handles native union types, such as a function-list range length supplied as either an integer or expression string.

## [0.2.4]

### Fixed

- MCP output-schema errors that hid selection and read failures in OpenCode.
- Proxy errors and native tool errors now use `isError: true` with text content, preserving messages and error codes without putting error data under native success schemas.
- Successful native structured results and their output schemas are retained.
- Upstream JSON-RPC errors are surfaced instead of being discarded as empty successes.
- Rejected selections explain the difference between open-item and view handles and list already-created view choices.

## [0.2.2]

### Fixed

- `LP_BNPlatform` / `LP_BNArchitecture` failure in variable and function-signature adapters. Function lookup passes the original Platform by keyword and retains the original address and architecture across renames.
- Regression checks enforce the installed API signature and native pointer conversion (the previous test double incorrectly accepted an Architecture).

### Added

- Variable write tools accept an optional client `index` hint, report that it is informational, and select by the exact current variable name. Duplicate names remain an error.
- Optional null arguments are handled like the native server; unknown-argument errors identify the offending fields.

### Changed

- The inline layer is always enabled, including for existing view settings. Linear dispatch handles leading lines without a function owner; previews use ordinary body text rows rather than function-note rows. HLIL graphs include nodes without a basic block.
- **Print Plugin Status** reports render callback and placement counts; **Check Inline At Cursor** exercises the registered renderer through a native Pseudo C cursor without editing the database.

## [0.2.1]

### Fixed

- Deleted Qt panes no longer generate refresh warnings.
- Independent proposals can be accepted in sequence; same-field or referenced-type changes still conflict.
- Startup and proxy lifecycle messages are printed and logged under **AI Review**.
