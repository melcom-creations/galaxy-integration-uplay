from consts import UBISOFT_CONFIGURATIONS_BLACKLISTED_NAMES
from definitions import GameStatus, GameType


STATUS_PRIORITY = {
    GameStatus.Unknown: 0,
    GameStatus.NotInstalled: 1,
    GameStatus.Installed: 2,
    GameStatus.Running: 3,
}


class GamesCollection(list):

    @staticmethod
    def _status_rank(status):
        return STATUS_PRIORITY.get(status, -1)

    @staticmethod
    def _has_useful_name(game):
        if not game.name:
            return False
        if game.name.lower() in UBISOFT_CONFIGURATIONS_BLACKLISTED_NAMES:
            return False
        if game.name.startswith("steam_linked_"):
            return False
        return True

    @staticmethod
    def _is_native_local(game):
        return game.from_local_configuration and game.type in (GameType.New, GameType.Legacy)

    def _replace_with_local_metadata(self, target, source):
        """Replace launcher-routing data with one complete local configuration record."""
        target.space_id = source.space_id or target.space_id
        target.install_id = source.install_id
        target.launch_id = source.launch_id
        target.path = source.path
        target.special_registry_path = source.special_registry_path
        target.exe = source.exe
        target.third_party_id = source.third_party_id
        target.type = source.type
        target.status = source.status
        target.from_local_configuration = True
        if self._has_useful_name(source) or not self._has_useful_name(target):
            if source.name:
                target.name = source.name

    def get_local_games(self):
        local_games = []
        for game in self:
            if game.status in [GameStatus.Installed, GameStatus.Running]:
                local_games.append(game)
        return local_games

    def append(self, _):
        raise AssertionError('Method not available. Use extend')

    def _match(self, incoming):
        """Match a product alias only if both records can describe the same space."""
        if incoming.space_id:
            for current in self:
                if current.space_id == incoming.space_id:
                    return current
        ids = {incoming.install_id, incoming.launch_id} - {"", None}
        if ids:
            for current in self:
                if current.space_id and incoming.space_id:
                    continue
                if current.install_id in ids or current.launch_id in ids:
                    return current
        return None

    def _merge(self, current, incoming):
        if incoming.from_local_configuration:
            # One complete route must win. Mixing Steam IDs with native paths breaks launches.
            native_preferred = self._is_native_local(incoming) and current.type == GameType.Steam
            same_route = current.type == incoming.type
            better_status = self._status_rank(incoming.status) > self._status_rank(current.status)
            better_ids = current.install_id == current.launch_id and incoming.install_id != incoming.launch_id
            if (not current.from_local_configuration or native_preferred
                    or same_route and (better_status or better_ids)):
                self._replace_with_local_metadata(current, incoming)

        if self._has_useful_name(incoming) and not self._has_useful_name(current):
            current.name = incoming.name
        if not current.install_id and incoming.install_id:
            current.install_id = incoming.install_id
            current.launch_id = incoming.launch_id
        if not current.space_id and incoming.space_id:
            current.space_id = incoming.space_id
        if incoming.owned is not None and (incoming.owned or current.owned is None):
            current.owned = incoming.owned
        if incoming.activation_id:
            current.activation_id = incoming.activation_id

    def extend(self, games):
        for game in games:
            current = self._match(game)
            if current is None:
                super().append(game)
            else:
                self._merge(current, game)

    def __getitem__(self, key):
        if type(key) == int:
            return super().__getitem__(key)
        elif type(key) == str:
            for i in self:
                if key and key in (i.library_id, i.launch_id, i.space_id, i.install_id):
                    return i
            raise KeyError(f'No game with id: {key}')
        else:
            raise TypeError(f'Expected str or int, got {type(key)}')

    def get(self, key):
        try:
            return self.__getitem__(key)
        except (KeyError, TypeError):
            return None
