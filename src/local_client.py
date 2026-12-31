import logging as log
import os
import re
from importlib import import_module
from pathlib import Path
from typing import Any

from consts import UBISOFT_REGISTRY_LAUNCHER, UBISOFT_WOW6432_REGISTRY_LAUNCHER, APPDATA_PATH
from definitions import SYSTEM, System
from vdat import VdatError, decrypt_vdat

winreg: Any = None
ctypes: Any = None
if SYSTEM == System.WINDOWS:
    winreg = import_module('winreg')
    ctypes = import_module('ctypes')


class LocalClient(object):
    def __init__(self):
        self.launcher_log_path = None
        self.user_id = None
        self._is_installed = False
        self._roots = ()
        self._last_snapshot = None
        self.refresh()

    def initialize(self, user_id):
        # Account IDs are file names supplied by the signed-in Ubisoft session.
        self.user_id = user_id if isinstance(user_id, str) and re.fullmatch(r"[a-zA-Z0-9_-]+", user_id) else None
        self.refresh()
        self._last_snapshot = self.cache_snapshot()

    def _candidates(self, folder, name):
        if not name:
            return ()
        return tuple(root / folder / (name + suffix)
                     for suffix in (".vdat", "") for root in self._roots)

    @staticmethod
    def _exists(path):
        try:
            return path.is_file()
        except OSError:
            return False

    @property
    def configuration_paths(self):
        return self._candidates("configuration", "configurations")

    @property
    def ownership_paths(self):
        return self._candidates("ownership", self.user_id)

    def settings_accessible(self):
        return self._settings_path() is not None

    def _settings_path(self):
        # Older settings can be stale once the client starts writing VDAT settings.
        for path in self._candidates("settings", self.user_id):
            if self._exists(path):
                return None if path.suffix == ".vdat" else path
        return None

    def read_settings(self):
        path = self._settings_path()
        if path:
            try:
                return path.read_bytes()
            except OSError:
                log.warning("Ubisoft library settings are unavailable")
        return None

    @staticmethod
    def _read_candidates(paths, kind):
        """Try each cache independently so a partial migration still works."""
        for path in paths:
            try:
                if not path.is_file():
                    continue
                data = path.read_bytes()
                if path.suffix == ".vdat":
                    data = decrypt_vdat(data)
                elif kind == "ownership":
                    # The legacy file has a signature block before the protobuf message.
                    data = data[0x108:]
                if data:
                    yield data
            except (OSError, VdatError, OverflowError) as error:
                log.warning("Cannot read Ubisoft %s cache (%s, %s)", kind,
                            path.suffix or "legacy", type(error).__name__)

    def configurations(self):
        return self._read_candidates(self.configuration_paths, "configuration")

    def uses_plain_configuration(self):
        first = next((path for path in self.configuration_paths if self._exists(path)), None)
        return first is not None and not first.suffix

    def ownership(self):
        return self._read_candidates(self.ownership_paths, "ownership")

    @property
    def is_installed(self):
        return self._is_installed

    def is_running(self):
        return ctypes.windll.user32.FindWindowW(None, "Ubisoft Connect")

    @property
    def was_user_logged_in(self):
        return any(self._exists(path) for path in self.ownership_paths)

    def _find_windows_client(self):
        # Try the native launcher key first, then the WOW6432Node key used on some installs.
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, UBISOFT_REGISTRY_LAUNCHER, 0,
                                winreg.KEY_READ) as key:
                directory, _ = winreg.QueryValueEx(key, "InstallDir")
                return os.access(directory, os.F_OK), directory
        except OSError:
            pass
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, UBISOFT_WOW6432_REGISTRY_LAUNCHER, 0,
                                winreg.KEY_READ) as key:
                directory, _ = winreg.QueryValueEx(key, "InstallDir")
                return os.access(directory, os.F_OK), directory
        except OSError:
            return False, ''

    def refresh(self):
        if SYSTEM != System.WINDOWS:
            return
        self._is_installed, install = self._find_windows_client()
        self._roots = ()
        self.launcher_log_path = None
        if self._is_installed:
            self._roots = tuple(dict.fromkeys((APPDATA_PATH / "cache", Path(install) / "cache")))
            self.launcher_log_path = os.path.join(install, "logs", "launcher_log.txt")

    def cache_snapshot(self):
        """Include both locations to detect file replacement and format changes."""
        stamps = []
        for path in self.configuration_paths + self.ownership_paths:
            try:
                stat = path.stat()
            except OSError:
                continue
            stamps.append((path, stat.st_mtime_ns, stat.st_size))
        return self.user_id, tuple(stamps)

    def ownership_changed(self):
        if not self.user_id:
            return False
        if not self._is_installed:
            self.refresh()
        snapshot = self.cache_snapshot()
        changed = snapshot != self._last_snapshot
        self._last_snapshot = snapshot
        return changed
