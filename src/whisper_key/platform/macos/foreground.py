# platform/macos/foreground.py
# Identifies the frontmost application for per-app rules. The input-target
# identity is not implemented here yet (see get_input_target).
# Windows mirror: platform/windows/foreground.py.
import logging

logger = logging.getLogger(__name__)


def get_foreground_app() -> dict:
    try:
        from AppKit import NSWorkspace
        app = NSWorkspace.sharedWorkspace().frontmostApplication()
        if not app:
            return {}
        return {
            'exe': (app.bundleIdentifier() or '').lower(),
            'path': str(app.bundleURL().path()) if app.bundleURL() else '',
            'title': app.localizedName() or '',
        }
    except Exception as e:
        logger.debug(f"Foreground app probe failed: {e}")
        return {}


# Mirrors the Windows identity of the current input target. Not implemented on
# macOS yet: telling two windows or fields apart needs the Accessibility API,
# and an identity that changes when nothing moved would block good pastes. None
# means "unknown", so pastes behave exactly as before.
def get_input_target():
    return None
