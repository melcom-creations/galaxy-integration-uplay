import logging as log
import yaml
from protobuf_lite import iter_fields, ProtobufError, LENGTH_DELIMITED, VARINT

from local_helper import get_local_game_path, get_game_installed_status
from steam import get_steam_game_status

from consts import UBISOFT_CONFIGURATIONS_BLACKLISTED_NAMES

from definitions import UbisoftGame, GameType, GameStatus


class LocalParser:
    @staticmethod
    def _records(data):
        """Keep valid neighboring records when a single nested message is malformed."""
        for field, wire, payload in iter_fields(data):
            if field != 1 or wire != LENGTH_DELIMITED:
                continue
            record = {}
            try:
                for key, kind, value in iter_fields(payload):
                    if (key in (1, 2) and kind == VARINT and 0 < value <= 0xFFFFFFFF
                            or key == 3 and kind == LENGTH_DELIMITED):
                        record.setdefault(key, value)
            except ProtobufError:
                log.warning("Skipping a malformed Ubisoft cache record")
                continue
            if 1 in record:
                yield record

    def get_owned_local_games(self, data):
        return {str(record[key]) for record in self._records(data)
                for key in (1, 2) if key in record}

    @staticmethod
    def get_game_tags(data):
        favorites, hidden = set(), set()
        try:
            for number, wire, section in iter_fields(data or b""):
                if wire != LENGTH_DELIMITED or number not in (1, 2):
                    continue
                target = favorites if number == 1 else hidden
                for field, kind, item in iter_fields(section):
                    if field == 1 and kind == LENGTH_DELIMITED:
                        for key, item_type, value in iter_fields(item):
                            if key == 1 and item_type == VARINT:
                                target.add(str(value))
        except ProtobufError:
            log.warning("Incomplete Ubisoft library settings")
        return favorites, hidden

    def _get_game_name_from_yaml(self, game_yaml):
        game_name = ''

        if 'name' in game_yaml['root']:
            game_name = game_yaml['root']['name']
        # Try the primary fallback path.
        if game_name.lower() in UBISOFT_CONFIGURATIONS_BLACKLISTED_NAMES:
            if 'installer' in game_yaml['root'] and 'game_identifier' in game_yaml['root']['installer']:
                game_name = game_yaml['root']['installer']['game_identifier']
        # Try the secondary fallback path.
        if game_name.lower() in UBISOFT_CONFIGURATIONS_BLACKLISTED_NAMES:
            if 'localizations' in game_yaml and 'default' in game_yaml['localizations'] and 'GAMENAME' in \
                    game_yaml['localizations']['default']:
                game_name = game_yaml['localizations']['default']['GAMENAME']

        # If every fallback still resolves to a blacklisted placeholder, this
        # configuration record has no real title. This happens for internal
        # Ubisoft stub records used to cross-link ownership with a third-party
        # platform (e.g. Steam) - they are not a separate playable game and
        # must not be surfaced to Galaxy, since they share their space_id with
        # the real, properly-named entry and would otherwise create a
        # duplicate/conflicting library item.
        if game_name.lower() in UBISOFT_CONFIGURATIONS_BLACKLISTED_NAMES:
            return None

        return game_name

    def _get_steam_game_properties_from_yaml(self, game_yaml):
        path = ''
        third_party_id = ''
        if 'third_party_steam' in game_yaml['root']['start_game']:
            path = game_yaml['root']['start_game']['third_party_steam']['game_installation_status_register']
            third_party_id = game_yaml['root']['start_game']['third_party_steam']['steam_app_id']
        elif 'steam' in game_yaml['root']['start_game']:
            path = game_yaml['root']['start_game']['steam']['game_installation_status_register']
            third_party_id = game_yaml['root']['start_game']['steam']['steam_app_id']
        if not isinstance(path, str) or not str(third_party_id).isascii() or not str(third_party_id).isdecimal():
            raise ValueError("Invalid Steam app ID")
        return path, str(third_party_id)

    def _get_registry_properties_from_yaml(self, game_yaml):
        special_registry_path = ''
        exe = ''
        registry_path = game_yaml['root']['start_game']['online']['executables'][0]['working_directory']['register']
        if "Uninstall" in registry_path:
            registry_path = registry_path.split("HKEY_LOCAL_MACHINE\\")[1]
            registry_path = registry_path.split("\\InstallLocation")[0]
            special_registry_path = registry_path
            exe = game_yaml['root']['start_game']['online']['executables'][0]['path']['relative']
        return special_registry_path, exe

    def _parse_game(self, game_yaml, install_id, launch_id):
        path = ''
        third_party_id = ''
        special_registry_path = ''
        status = GameStatus.NotInstalled
        game_type = GameType.New
        exe = ''
        launch_id = str(launch_id)
        install_id = str(install_id)

        space_id = str(game_yaml['root'].get('space_id') or '').strip()
        if not space_id:
            game_type = GameType.Legacy

        if 'third_party_platform' in game_yaml['root']:
            third_party_name = game_yaml['root']['third_party_platform']['name'].lower()
            if third_party_name == 'steam':
                game_type = GameType.Steam
                path, third_party_id = self._get_steam_game_properties_from_yaml(game_yaml)

                # Steam-linked Ubisoft games can still be installed and tracked by Ubisoft Connect.
                # Prefer the Ubisoft local install entry when it exists, then fall back to Steam.
                local_path = get_local_game_path('', launch_id, install_id)
                if local_path:
                    status = get_game_installed_status(local_path)
                    if status == GameStatus.NotInstalled:
                        status = get_steam_game_status(path)
                    else:
                        path = local_path
                else:
                    status = get_steam_game_status(path)
            elif third_party_name == 'origin':
                log.debug("Found an EA-linked configuration for product %s", install_id)
        else:
            try:
                special_registry_path, exe = self._get_registry_properties_from_yaml(game_yaml)
            except (KeyError, TypeError, IndexError, AttributeError):
                # Registry overrides are optional for native Ubisoft installations.
                pass

            path = get_local_game_path(special_registry_path, launch_id, install_id)
            if path:
                status = get_game_installed_status(path, exe, special_registry_path)

        game_name = self._get_game_name_from_yaml(game_yaml)

        if game_name is None:
            # Keep Steam-linked stubs when they carry a valid space_id so their
            # local installation state can still merge into the real Ubisoft
            # title coming from Club/owned sources (e.g. Valhalla on Steam).
            if game_type == GameType.Steam and space_id:
                game_name = f"steam_linked_{install_id or launch_id}"
                log.info(f"Keeping Steam-linked configuration stub install_id={install_id}, launch_id={launch_id}, "
                         f"space_id={space_id} for status merge")
            else:
                log.info(f"Skipping configuration record install_id={install_id}, launch_id={launch_id}: "
                         f"no real title could be resolved (likely an internal third-party ownership stub)")
                return None

        return UbisoftGame(
            space_id=space_id,
            launch_id=launch_id,
            install_id=install_id,
            third_party_id=third_party_id,
            name=game_name,
            path=path,
            type=game_type,
            special_registry_path=special_registry_path,
            exe=exe,
            status=status,
            from_local_configuration=True
        )

    def parse_games(self, data):
        for record in self._records(data):
            content = record.get(3, b"")
            if b"start_game" not in content:
                continue
            install_id = record[1]
            launch_id = record.get(2, install_id)
            try:
                stream = content.decode("utf-8-sig").replace("\t", " ")
                config = yaml.safe_load(stream)
                root = config.get("root") if isinstance(config, dict) else None
                if not isinstance(root, dict) or "start_game" not in root:
                    continue
                game = self._parse_game(config, install_id, launch_id)
                if game is not None:
                    yield game
            except (yaml.YAMLError, KeyError, TypeError, ValueError, IndexError,
                    AttributeError, OverflowError, RecursionError, OSError) as exc:
                log.warning("Skipping malformed Ubisoft configuration %s (%s)",
                            install_id, type(exc).__name__)
