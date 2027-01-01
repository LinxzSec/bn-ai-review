"""Binary Ninja AI Review plugin entry point."""
try:
    import binaryninja as bn
except ImportError:
    bn = None

if bn is not None and bn.core_ui_enabled():
    from .runtime import runtime
    from .ui import register
    from .render import register as register_inline
    from .diagnostics import startup
    register()
    register_inline()
    runtime.start()
    bn.PluginCommand.register_global("AI Review\\Start Review Proxy", "Start the MCP review gateway.", runtime.start_proxy, runtime.can_start_proxy)
    bn.PluginCommand.register_global("AI Review\\Copy Review Connection Info", "Copy the localhost review endpoint.", runtime.copy_connection, runtime.can_copy_connection)
    bn.PluginCommand.register_global("AI Review\\Stop Review Proxy", "Stop the MCP review gateway.", runtime.stop_proxy, runtime.can_stop_proxy)
    bn.PluginCommand.register("AI Review\\Print Plugin Status", "Print version, proxy, queue, and inline render diagnostics.", runtime.print_status)
    bn.PluginCommand.register_for_address("AI Review\\Check Inline At Cursor", "Read-only check of native Pseudo C render dispatch for this function.", runtime.check_inline)
    startup()
