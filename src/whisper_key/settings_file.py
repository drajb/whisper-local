# settings_file.py
# Safe writes for the user's YAML settings files. Every writer goes through a
# temp file + os.replace, so a crash, a full disk or a second process reading at
# the same moment never sees a half-written user_settings.yaml (issue #55).

import os
import tempfile
import time
from io import StringIO

# os.replace on Windows fails while another process (an editor, an antivirus
# scan) briefly holds the target open, so a few short retries ride that out.
_REPLACE_ATTEMPTS = 5
_REPLACE_RETRY_SECONDS = 0.05


# Writes `text` to `path` atomically: readers see the old file or the new one,
# never a mix. The temp file sits in the same folder so os.replace stays a rename.
def atomic_write_text(path, text: str):
    folder = os.path.dirname(os.path.abspath(path))
    os.makedirs(folder, exist_ok=True)
    handle, temp_path = tempfile.mkstemp(prefix='.tmp-', suffix='.yaml', dir=folder)
    try:
        with os.fdopen(handle, 'w', encoding='utf-8') as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        for attempt in range(_REPLACE_ATTEMPTS):
            try:
                os.replace(temp_path, path)
                return
            except PermissionError:
                if attempt == _REPLACE_ATTEMPTS - 1:
                    raise
                time.sleep(_REPLACE_RETRY_SECONDS)
    finally:
        if os.path.exists(temp_path):
            os.remove(temp_path)


# Serialises `data` with the caller's YAML instance (so round-trip comments and
# its indent settings are kept) and writes it atomically after `prefix`.
def dump_yaml_atomically(path, yaml, data, prefix: str = ''):
    body = StringIO()
    yaml.dump(data, body)
    atomic_write_text(path, prefix + body.getvalue())
