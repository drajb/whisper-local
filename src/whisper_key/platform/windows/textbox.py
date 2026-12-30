# platform/windows/textbox.py
# Reads the text box that has keyboard focus through UI Automation, the
# interface screen readers use. Read-only. Password boxes and very long
# documents are refused. Used by edit_learning.py; needs the comtypes package.

import logging

logger = logging.getLogger(__name__)

MAX_CHARS = 20_000
_CUIAUTOMATION = '{ff48dba4-60ef-4201-aa87-54103eef594e}'
_VALUE_PATTERN, _TEXT_PATTERN = 10002, 10014


class FocusedTextBox:
    def __init__(self, uia, api, element):
        self._uia, self._api, self._element = uia, api, element

    # The text, or None when it can't or shouldn't be read.
    def read(self):
        try:
            if self._element.CurrentIsPassword:
                return None
            pattern = self._element.GetCurrentPattern(_TEXT_PATTERN)
            if pattern:
                pattern = pattern.QueryInterface(self._api.IUIAutomationTextPattern)
                text = pattern.DocumentRange.GetText(MAX_CHARS + 1)
            else:
                pattern = self._element.GetCurrentPattern(_VALUE_PATTERN)
                if not pattern:
                    return None
                text = pattern.QueryInterface(self._api.IUIAutomationValuePattern).CurrentValue
            text = text or ''
            return None if len(text) > MAX_CHARS else text
        except Exception as e:
            logger.debug(f"Text box read failed: {type(e).__name__}")
            return None

    def has_focus(self) -> bool:
        try:
            return bool(self._uia.CompareElements(self._element, self._uia.GetFocusedElement()))
        except Exception:
            return False


# Call on the thread that will use the result: COM is set up per thread. It must
# be the multithreaded kind. The default (single-threaded) one expects the thread
# to handle window messages, which a polling thread doesn't, and anything that
# messages every window on the desktop then waits for it.
def open_focused():
    try:
        import comtypes
        import comtypes.client
        comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
        api = comtypes.client.GetModule('UIAutomationCore.dll')
        uia = comtypes.client.CreateObject(_CUIAUTOMATION, interface=api.IUIAutomation)
        box = FocusedTextBox(uia, api, uia.GetFocusedElement())
        return box if box.read() is not None else None
    except Exception as e:
        logger.debug(f"No readable text box: {type(e).__name__}: {e}")
        return None
