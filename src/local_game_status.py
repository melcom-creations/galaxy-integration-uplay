import time
import logging as log
import re
from file_read_backwards import FileReadBackwards

from threading import Thread
from typing import Optional

import psutil as psutil
from definitions import UbisoftGame, GameType, GameStatus, ProcessType, WatchedProcess, SYSTEM, System

from steam import get_steam_game_status
from local_helper import get_local_game_path, get_game_installed_status



class ProcessWatcher(object):
    def __init__(self):
        self.watched_processes = []

    def watch_process(self, proces, game=None):
        try:
            process = WatchedProcess(
                process=proces,
                timeout=time.time() + 30,
                type=ProcessType.Game if game else ProcessType.Launcher,
                game=game if game else None,
            )
            self.watched_processes.append(process)
            return process
        except:
            return None

    def update_watched_processes_list(self):
        try:
            for proc in list(self.watched_processes):
                if not proc.process.is_running():
                    log.info(f"Removing {proc}")
                    self.watched_processes.remove(proc)
        except Exception as e:
            log.error(f"Error removing process from watched processes list {repr(e)}")


class GameStatusNotifier(object):
    def __init__(self, process_watcher):
        self.process_watcher = process_watcher
        self.games = {}
        self.statuses = {}
        self.launcher_log_path: Optional[str] = None
        self._legacy_game_launched = False

        if SYSTEM == System.WINDOWS:
            Thread(target=self._process_data, daemon=True).start()

    def update_game(self, game: UbisoftGame):
        if game.status_key:
            self.games[game.status_key] = game

    def _is_process_alive(self, game):
        try:
            self.process_watcher.update_watched_processes_list()
            for process in self.process_watcher.watched_processes:
                if process.type == ProcessType.Game:
                    if process.game.status_key == game.status_key:
                        return True
            return False
        except Exception as e:
            log.error(f"Error checking if process is alive {repr(e)}")
            return False

    def _get_process_by_path(self, game: UbisoftGame):
        if not game.path:
            return None
        for p in psutil.process_iter(attrs=['exe'], ad_value=''):
            try:
                executable = p.exe()
            except (psutil.AccessDenied, psutil.NoSuchProcess):
                continue
            if isinstance(executable, str) and executable.lower().startswith(game.path.lower().rstrip("\\/") + "\\"):
                try:
                    parent = p.parent()
                    if parent is not None and parent.exe() == game.path:
                        return parent.pid
                    return p.pid
                except (psutil.AccessDenied, psutil.NoSuchProcess):
                    pass

    def _handle_legacy_game_log(self, game):
        if self._legacy_game_launched:
            pid = self._get_process_by_path(game)
            if pid:
                self.process_watcher.watch_process(psutil.Process(int(pid)), game)
                self._legacy_game_launched = False
                return True
            else:
                return False
        else:
            # Check whether an older game is still running.
            return self._is_process_alive(game)

    def _read_log_data(self, game, log_line):
        if "disconnected" in log_line:
            return False
        if "has been started with product id" in log_line:
            match = re.search(r"Game with process id (\d+) has been started with product id (\d+)\b", log_line)
            if match and match[2] in (game.launch_id, game.install_id) and 0 < int(match[1]) <= 0xFFFFFFFF:
                try:
                    process = psutil.Process(int(match[1]))
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    return False
                return self.process_watcher.watch_process(process, game) is not None

        if game.type == GameType.Legacy and (
            "Failed to fetch club game. Missing space id" in log_line
            or "Failed to fetch ubiplus game. Missing space id" in log_line
        ):
            return self._handle_legacy_game_log(game)

    def _parse_log(self, game, line_list):
        for line in reversed(line_list):
            result = self._read_log_data(game, line)
            if result is not None:
                return result
        return False

    def _is_game_running(self, game, line_list):
        if self.statuses.get(game.status_key) == GameStatus.Running:
            return self._is_process_alive(game)
        return self._parse_log(game, line_list)

    def _get_launcher_log_lines(self, number_of_lines):
        line_list = []
        if self.launcher_log_path:
            try:
                with FileReadBackwards(self.launcher_log_path, encoding="utf-8") as fh:
                    [line_list.append(fh.readline()) for _ in range(number_of_lines)]
            except FileNotFoundError:
                pass
            except UnicodeDecodeError:
                log.warning(
                    f"Can't read launcher log at {self.launcher_log_path}, UnicodeDecodeError when reading log lines")
            except Exception as e:
                log.warning(
                    f"Can't read launcher log at {self.launcher_log_path}, unable to read running games statuses: {repr(e)}")

        return line_list[::-1]

    def _get_game_status(self, game, line_list):
        status = None
        if game.type == GameType.Steam:
            status = get_steam_game_status(game.path)
            if status == GameStatus.NotInstalled and game.path:
                # Steam-linked copies can use a native Ubisoft installation directory.
                status = get_game_installed_status(game.path)
        else:
            if not game.path:
                game.path = get_local_game_path(game.special_registry_path, game.launch_id, game.install_id)

            status = get_game_installed_status(game.path, game.exe, game.special_registry_path)
            if status == GameStatus.Installed:
                if self._is_game_running(game, line_list):
                    status = GameStatus.Running
        return status

    def _process_data(self):
        while True:
            lines = self._get_launcher_log_lines(20)
            # Galaxy can add games while this worker is checking running processes.
            for key, game in list(self.games.items()):
                try:
                    self.statuses[key] = self._get_game_status(game, lines)
                except (OSError, ValueError, TypeError, OverflowError, psutil.Error) as error:
                    log.debug("Game status unavailable for %s (%s)", key, type(error).__name__)
            time.sleep(1)
