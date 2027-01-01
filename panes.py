"""Native tab/pane discovery shared by preview refresh and review controls."""
from shiboken6 import getCppPointer, isValid
from binaryninjaui import UIContext


def native_id(wrapper):
    # Native APIs may return another Python wrapper for the same C++ widget.
    try:
        return getCppPointer(wrapper)[0]
    except TypeError:
        return id(wrapper)


def view_frames(report):
    """Enumerate all tab-owned panes, including split panes and inactive tabs.

    Tab ownership is managed by UIContext; a pane need not be a descendant of
    mainWindow(). Typed QObject.findChildren is therefore not an inventory.
    """
    seen = set()
    for context in UIContext.allContexts():
        try:
            if not isValid(context):
                continue
            candidates = []
            for tab in context.getTabs():
                try:
                    if tab is not None and isValid(tab):
                        candidates.extend(context.getAllViewFramesForTab(tab))
                except Exception as error:
                    report(error)
            try:
                current = context.getCurrentViewFrame()
                if current is not None:
                    candidates.append(current)
            except Exception as error:
                report(error)
            for frame in candidates:
                if frame is None or not isValid(frame):
                    continue
                key = native_id(frame)
                if key not in seen:
                    seen.add(key)
                    yield frame
        except Exception as error:
            report(error)
