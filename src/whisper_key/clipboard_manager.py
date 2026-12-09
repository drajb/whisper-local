# clipboard_manager.py
# Delivers transcribed text to the active app: either pastes (clipboard + Ctrl/Cmd+V,
# restoring the user's prior clipboard) or types it directly via SendInput, with an
# optional auto-Enter for chat apps. Every automatic Enter and every paste passes the
# safety gates here (allow_auto_send, the input-target guard). Cross-platform via
# the platform.keyboard layer.

import logging
import time
from typing import Optional

import pyperclip

from .platform import keyboard
from .utils import parse_hotkey

_CLIPBOARD_TEST_MAX_ATTEMPTS = 5
_CLIPBOARD_TEST_RETRY_DELAY = 1.0


# Raised instead of pasting when focus left the window the recording started
# in (issue #42). Callers catch it and offer the text another way; it is never
# swallowed as an ordinary delivery failure, which would lose the transcript.
class InputTargetChanged(Exception):
    pass


class ClipboardManager:
    def __init__(self, auto_paste, delivery_method, paste_hotkey,
                 paste_pre_paste_delay, paste_preserve_clipboard,
                 paste_clipboard_restore_delay,
                 type_also_copy_to_clipboard, type_auto_enter_delay,
                 type_auto_enter_delay_per_100_chars,
                 macos_key_simulation_delay,
                 allow_auto_send: bool = False):
        self.logger = logging.getLogger(__name__)
        self.auto_paste = auto_paste
        self.delivery_method = keyboard.validate_delivery_method(delivery_method)
        self.paste_hotkey = paste_hotkey
        self.paste_keys = parse_hotkey(paste_hotkey)
        self.paste_pre_paste_delay = paste_pre_paste_delay
        self.paste_preserve_clipboard = paste_preserve_clipboard
        self.paste_clipboard_restore_delay = paste_clipboard_restore_delay
        self.type_also_copy_to_clipboard = type_also_copy_to_clipboard
        self.type_auto_enter_delay = type_auto_enter_delay
        self.type_auto_enter_delay_per_100_chars = type_auto_enter_delay_per_100_chars
        # clipboard.allow_auto_send: the global veto on Enter after delivery.
        # Anything else that wants an Enter (the auto-send key, an app rule,
        # streaming) only asks; send_auto_enter() decides. Defaults to off so
        # a caller that forgets to pass the setting can never send.
        self.allow_auto_send = bool(allow_auto_send)
        keyboard.set_delay(macos_key_simulation_delay)
        self._clipboard_test_pending = self.delivery_method == "paste"
        self._print_status()

    def _test_clipboard_access(self) -> bool:
        last_error = None
        for attempt in range(1, _CLIPBOARD_TEST_MAX_ATTEMPTS + 1):
            try:
                pyperclip.paste()
                self.logger.info("Clipboard access test successful")
                return True
            except Exception as e:
                last_error = e
                self.logger.warning(
                    f"Clipboard access test failed (attempt {attempt}/{_CLIPBOARD_TEST_MAX_ATTEMPTS}): {e}"
                )
                if attempt < _CLIPBOARD_TEST_MAX_ATTEMPTS:
                    time.sleep(_CLIPBOARD_TEST_RETRY_DELAY)
        self.logger.warning(
            f"Clipboard unavailable after {_CLIPBOARD_TEST_MAX_ATTEMPTS} attempts ({last_error})"
        )
        return False

    def _print_status(self):
        hotkey_display = self.paste_hotkey.upper()
        if self.auto_paste:
            if self.delivery_method == "type":
                print("   ✓ Auto-paste is ENABLED using direct text injection")
            else:
                print(f"   ✓ Auto-paste is ENABLED using clipboard paste ({hotkey_display})")
        else:
            print(f"   ✗ Auto-paste is DISABLED - paste manually with {hotkey_display}")

    # May the app put text on the clipboard WITHOUT the user asking?
    #
    # `type_also_copy_to_clipboard: false` with delivery_method "type" is an
    # explicit request for clipboard-free dictation, usually because a
    # clipboard manager is logging history or the machine is shared. The
    # delivery path already respected it; the recovery paths did not
    # (issue #12). An explicit Copy button is always still allowed - this
    # governs automatic copies only.
    @property
    def silent_copy_allowed(self) -> bool:
        if self.delivery_method == "type":
            return bool(self.type_also_copy_to_clipboard)
        return True

    def copy_text(self, text: str) -> bool:
        if not text:
            return False

        try:
            self.logger.info(f"Copying text to clipboard ({len(text)} chars)")
            pyperclip.copy(text)
            return True

        except Exception as e:
            self.logger.error(f"Failed to copy text to clipboard: {e}")
            return False

    def get_clipboard_content(self) -> Optional[str]:
        try:
            clipboard_content = pyperclip.paste()

            if clipboard_content:
                return clipboard_content
            else:
                return None

        except Exception as e:
            self.logger.error(f"Failed to paste text from clipboard: {e}")
            return None

    def copy_with_notification(self, text: str) -> bool:
        if not text:
            return False

        success = self.copy_text(text)

        if success:
            print("   ✓ Copied to clipboard")
            print(f"   ✓ You can now paste with {self.paste_hotkey.upper()} in any application!")

        return success

    def clear_clipboard(self) -> bool:
        try:
            pyperclip.copy("")
            return True

        except Exception as e:
            self.logger.error(f"Failed to clear clipboard: {e}")
            return False

    # Called at the last moment before input is sent. `target_guard` returns
    # False once focus has left the recording's original target.
    @staticmethod
    def _ensure_on_target(target_guard):
        if target_guard is not None and not target_guard():
            raise InputTargetChanged()

    def _type_delivery(self, text: str, target_guard=None) -> bool:
        self._ensure_on_target(target_guard)
        try:
            keyboard.type_text(text)
            if self.type_also_copy_to_clipboard:
                pyperclip.copy(text)
            print("   ✓ Auto-pasted via text injection")
            return True
        except Exception as e:
            self.logger.error(f"Failed to inject text: {e}")
            return False

    def _clipboard_paste(self, text: str, target_guard=None) -> bool:
        if self._clipboard_test_pending:
            self._clipboard_test_pending = False
            if not self._test_clipboard_access():
                return False
        try:
            original_content = None
            if self.paste_preserve_clipboard:
                original_content = pyperclip.paste()

            if not self.copy_text(text):
                return False

            time.sleep(self.paste_pre_paste_delay)
            # Checked again after the pre-paste delay: focus can move between
            # the copy and the keystroke. The transcript stays on the clipboard,
            # which is where the caller's recovery path puts it anyway.
            self._ensure_on_target(target_guard)
            keyboard.send_hotkey(*self.paste_keys)

            print("   ✓ Auto-pasted via key simulation")

            # Only text can be read back through pyperclip: an image or a copied
            # file comes back as '', and "restoring" that would wipe it. Leaving
            # the transcript on the clipboard is the lesser harm in that case.
            if original_content:
                time.sleep(self.paste_clipboard_restore_delay)
                pyperclip.copy(original_content)

            return True

        except InputTargetChanged:
            raise
        except Exception as e:
            self.logger.error(f"Failed to simulate paste keypress: {e}")
            return False

    def execute_delivery(self, text: str, target_guard=None) -> bool:
        if self.delivery_method == "type":
            return self._type_delivery(text, target_guard)
        else:
            return self._clipboard_paste(text, target_guard)

    def send_enter_key(self) -> bool:
        try:
            self.logger.info("Sending ENTER key to active application")
            keyboard.send_key('enter')
            print("   ✓ Text submitted with ENTER!")

            return True

        except Exception as e:
            self.logger.error(f"Failed to send ENTER key: {e}")
            return False

    # The single gate for an automatic Enter after delivered text (issue #41).
    # A veto or a changed input target withholds the Enter but still reports
    # success: the text itself was delivered, only the submit was skipped.
    def send_auto_enter(self, text_length: int = 0, target_guard=None) -> bool:
        if not self.allow_auto_send:
            self.logger.info("Auto-send skipped: clipboard.allow_auto_send is false")
            return True
        if self.delivery_method == "type":
            # Apps need time to take in typed characters before Enter submits.
            delay = self.type_auto_enter_delay + text_length / 100 * self.type_auto_enter_delay_per_100_chars
            if delay > 0:
                time.sleep(delay)
        if target_guard is not None and not target_guard():
            self.logger.warning("Auto-send skipped: the window changed after the text was delivered")
            return True
        return self.send_enter_key()

    # `target_guard`, when given, is checked right before the paste and right
    # before any Enter; a failed check before the paste raises
    # InputTargetChanged so the caller can show the text instead of losing it.
    def deliver_transcription(self,
                              transcribed_text: str,
                              use_auto_enter: bool = False,
                              target_guard=None) -> bool:

        try:
            if self.auto_paste:
                success = self.execute_delivery(transcribed_text, target_guard)
                if success and use_auto_enter:
                    success = self.send_auto_enter(len(transcribed_text), target_guard)
            else:
                print("📋 Copying to clipboard...")
                success = self.copy_with_notification(transcribed_text)

            return success

        except InputTargetChanged:
            raise
        except Exception as e:
            self.logger.error(f"Delivery workflow failed: {e}")
            return False

    def update_auto_paste(self, enabled: bool):
        self.auto_paste = enabled
        self._print_status()
