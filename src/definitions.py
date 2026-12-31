import sys
from dataclasses import dataclass
from enum import EnumMeta
from typing import Optional
import psutil as psutil

from galaxy.api.types import LocalGameState, LocalGame, Game, LicenseInfo, LicenseType


class System(EnumMeta):
    WINDOWS = 1
    MACOS = 2
    LINUX = 3


if sys.platform == 'win32':
    SYSTEM = System.WINDOWS
elif sys.platform == 'darwin':
    SYSTEM = System.MACOS


class GameType(EnumMeta):
    New = "New"
    Legacy = "Legacy"
    Steam = "Steam"
    Origin = "Origin"


class GameStatus(EnumMeta):
    Unknown = "Unknown"
    NotInstalled = "NotInstalled"
    Installed = "Installed"
    Running = "Running"


GameStatusTranslator = {
    GameStatus.Unknown: LocalGameState.None_,
    GameStatus.NotInstalled: LocalGameState.None_,
    GameStatus.Installed: LocalGameState.Installed,
    GameStatus.Running: LocalGameState.Installed | LocalGameState.Running
}


class ProcessType(EnumMeta):
    Launcher = "Launcher"
    Game = "Game"


@dataclass
class UbisoftGame(object):
    space_id: str
    launch_id: str
    install_id: str
    third_party_id: str
    name: str
    path: str
    type: str
    special_registry_path: str
    exe: str
    owned: Optional[bool] = None
    considered_for_sending: bool = False
    status: str = GameStatus.Unknown
    activation_id: str = ''
    from_local_configuration: bool = False
    galaxy_id: str = ''

    @property
    def status_key(self):
        """Use the same identity for process tracking and installation status."""
        return self.install_id or self.launch_id or self.space_id

    @property
    def library_id(self):
        return self.galaxy_id or self.space_id or self.launch_id

    def as_local_game(self):
        return LocalGame(self.library_id,
                         GameStatusTranslator[self.status])

    def as_galaxy_game(self):
        return Game(self.library_id, self.name, [], LicenseInfo(LicenseType.SinglePurchase))

@dataclass
class WatchedProcess(object):
    process: psutil.Process
    timeout: float
    type: str
    game: Optional[UbisoftGame]
