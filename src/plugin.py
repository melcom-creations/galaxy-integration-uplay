import sys
import os

# --- 64-bit /modules/ loader ---
def _resolve_modules_dir() -> str:
    current_dir = os.path.dirname(os.path.abspath(__file__))
    for candidate in ("modules", "Modules"):
        candidate_dir = os.path.join(current_dir, candidate)
        if os.path.isdir(candidate_dir):
            return candidate_dir
    try:
        for entry in os.listdir(current_dir):
            if entry.lower() == "modules":
                candidate_dir = os.path.join(current_dir, entry)
                if os.path.isdir(candidate_dir):
                    return candidate_dir
    except OSError:
        pass
    return os.path.join(current_dir, "modules")


def _normalized_path(path: str) -> str:
    return os.path.normcase(os.path.normpath(os.path.abspath(path)))


modules_dir = _resolve_modules_dir()
if os.path.isdir(modules_dir):
    resolved_modules_dir = os.path.abspath(modules_dir)
    normalized_sys_path = {_normalized_path(p) for p in sys.path}
    if _normalized_path(resolved_modules_dir) not in normalized_sys_path:
        sys.path.insert(0, resolved_modules_dir)
# -------------------------------

import asyncio
import json
import time
import logging as log
import multiprocessing
import subprocess
import webbrowser
from importlib import import_module
from protobuf_lite import ProtobufError
from urllib.parse import unquote
from typing import Any, List, AsyncGenerator, Optional

from galaxy.api.consts import Platform
from galaxy.api.jsonrpc import ApplicationError
from galaxy.api.errors import InvalidCredentials, AuthenticationRequired, AccessDenied, UnknownError, \
    UnknownBackendResponse
from galaxy.api.plugin import Plugin, create_and_run_plugin
from galaxy.api.types import Authentication, GameTime, NextStep, UserInfo, GameLibrarySettings, \
    SubscriptionGame, Subscription, SubscriptionDiscovery

from backend import BackendClient
from local_client import LocalClient
from local_file_parser import LocalParser
from local_game_status import ProcessWatcher, GameStatusNotifier
from local_helper import get_local_game_path, get_size_at_path
from definitions import GameStatus, GameStatusTranslator, UbisoftGame, GameType, System, SYSTEM
from stats import find_times
from consts import AUTH_PARAMS, AUTH_JS
from games_collection import GamesCollection
from version import __version__
from steam import is_steam_installed

ctypes: Any = None
if SYSTEM == System.WINDOWS:
    ctypes = import_module('ctypes')


class UplayPlugin(Plugin):
    def __init__(self, reader, writer, token):
        super().__init__(Platform.Uplay, __version__, reader, writer, token)
        self.client = BackendClient(self)
        self.local_client = LocalClient()
        self.cached_game_statuses = {}
        self._local_snapshot = None
        self._local_lock = asyncio.Lock()
        self._legacy_games = []
        self.games_collection = GamesCollection()
        self.process_watcher = ProcessWatcher()
        self.game_status_notifier = GameStatusNotifier(self.process_watcher)
        self.tick_count = 0
        self.updating_games = False
        self._refresh_task = None
        self.owned_games_sent = False
        self.parsing_club_games = False
        self.parsing_entitlement_games = False
        self.parsed_local_games = False

    def auth_lost(self):
        self.lost_authentication()

    async def authenticate(self, stored_credentials=None):
        if not stored_credentials:
            return NextStep("web_session", AUTH_PARAMS, js=AUTH_JS)
        else:
            try:
                user_data = await self.client.authorise_with_stored_credentials(stored_credentials)
            except (AccessDenied, AuthenticationRequired) as e:
                log.exception(repr(e))
                raise InvalidCredentials()
            except Exception as e:
                log.exception(repr(e))
                raise e
            else:
                self.local_client.initialize(user_data['userId'])
                self.client.set_auth_lost_callback(self.auth_lost)
                return Authentication(user_data['userId'], user_data['username'])

    async def pass_login_credentials(self, step, credentials, cookies):
        """Called just after CEF authentication (called as NextStep by authenticate)"""
        url = credentials["end_uri"][len("https://connect.ubisoft.com/change_domain/"):]
        unquoted_url = unquote(url)
        storage_jsons = json.loads("[" + unquoted_url + "]")
        user_data = await self.client.authorise_with_local_storage(storage_jsons)
        self.local_client.initialize(user_data['userId'])
        self.client.set_auth_lost_callback(self.auth_lost)
        return Authentication(user_data['userId'], user_data['username'])

    async def get_owned_games(self):
        try:
            if not self.client.is_authenticated():
                raise AuthenticationRequired()

            if SYSTEM == System.WINDOWS:
                await self._load_local_games()

            try:
                await self._parse_entitlement_games()
            except AuthenticationRequired:
                raise
            except Exception as e:
                log.exception(f"Parsing entitlement games failed: {repr(e)}")

            # Keep the former Club request as a compatibility fallback. The
            # entitlement endpoint is authoritative for ownership, while Club
            # can still supply metadata for titles omitted by the catalog.
            try:
                await self._parse_club_games()
            except Exception as e:
                log.exception(f"Parsing club games failed: {repr(e)}")

            try:
                await self._parse_subscription_games()
            except Exception as e:
                log.warning("Ubisoft+ catalogue import unavailable: %r", e)

            if SYSTEM == System.WINDOWS:
                self._merge_legacy_games()
                self._update_local_games_status()
            self.owned_games_sent = True

            for game in self.games_collection:
                game.considered_for_sending = True

            # Local configurations include unowned titles and unnamed Steam aliases.
            return [game.as_galaxy_game() for game in self.games_collection
                    if game.owned and game.name and not game.name.startswith("steam_linked_")]
        except AuthenticationRequired:
            raise
        except Exception as e:
            log.exception(f"get_owned_games crashed: {repr(e)}")
            return []

    async def _parse_subscription_games(self):
        subscription_games = []
        sub_response = await self.client.get_subscription()
        if not sub_response:
            return
        for game in sub_response['games']:
            subscription_games.append(UbisoftGame(
                space_id='',
                launch_id=str(game['uplayGameId']),
                install_id=str(game['uplayGameId']),
                third_party_id='',
                name=game['name'],
                path='',
                type=GameType.New,
                special_registry_path='',
                exe='',
                status=GameStatus.Unknown,
                owned=game['ownership'],
                activation_id=str(game['id'])
            ))
        self.games_collection.extend(subscription_games)

    async def _parse_entitlement_games(self):
        """Import ownership from the endpoint used by current Ubisoft Connect clients."""
        batch_size = 50

        if self.parsing_entitlement_games:
            while self.parsing_entitlement_games:
                await asyncio.sleep(0.2)
            return

        self.parsing_entitlement_games = True
        try:
            data = await self.client.get_entitlements()
            if not isinstance(data, dict):
                raise UnknownBackendResponse()

            entitlements = data.get('entitlements', [])
            # Older responses wrapped the list in a GraphQL-style nodes object.
            if isinstance(entitlements, dict):
                entitlements = entitlements.get('nodes', [])
            if not isinstance(entitlements, list):
                raise UnknownBackendResponse()

            owned_entitlements = []
            for entitlement in entitlements:
                if not isinstance(entitlement, dict):
                    continue
                access_level = str(entitlement.get('accessLevel') or '').lower()
                entitlement_type = str(entitlement.get('type') or '').lower()
                availability = str(entitlement.get('availability') or '').lower()
                if access_level != 'owned' or entitlement_type != 'game' or availability == 'expired':
                    continue

                space_id = str(entitlement.get('spaceId') or '').strip()
                product_id = str(entitlement.get('productId') or '').strip()
                if space_id or product_id:
                    owned_entitlements.append((space_id, product_id))

            owned_space_ids = {space_id for space_id, _ in owned_entitlements if space_id}
            owned_product_ids = {product_id for _, product_id in owned_entitlements if product_id}
            unscoped_products = {pid for sid, pid in owned_entitlements if pid and not sid}

            local_matches = 0
            newly_owned_local_games = 0
            for game in self.games_collection:
                matches_space = bool(game.space_id and game.space_id in owned_space_ids)
                products = unscoped_products if game.space_id else owned_product_ids
                matches_product = game.install_id in products or game.launch_id in products
                if matches_space or matches_product:
                    local_matches += 1
                    if game.owned is not True:
                        newly_owned_local_games += 1
                    game.owned = True

            product_ids_by_space = {
                space_id: product_id
                for space_id, product_id in owned_entitlements
                if space_id and product_id
            }
            space_ids = list(dict.fromkeys(
                space_id for space_id, _ in owned_entitlements if space_id
            ))
            detailed_games = []

            def contains_pc_platform(value):
                if isinstance(value, dict):
                    if str(value.get('type') or '').upper() == 'PC':
                        return True
                    return any(contains_pc_platform(item) for item in value.values())
                if isinstance(value, list):
                    return any(contains_pc_platform(item) for item in value)
                return False

            for offset in range(0, len(space_ids), batch_size):
                batch = space_ids[offset:offset + batch_size]
                try:
                    response = await self.client.get_owned_game_details(batch)
                    if isinstance(response, dict) and response.get('errors'):
                        log.warning(
                            f"Ubisoft returned GraphQL errors for ownership metadata batch "
                            f"{offset // batch_size + 1}: {response['errors']}"
                        )
                    response_data = response.get('data', {}) if isinstance(response, dict) else {}
                    games = response_data.get('games', []) if isinstance(response_data, dict) else []
                    if not isinstance(games, list):
                        log.warning(
                            f"Unexpected Ubisoft ownership metadata response for batch "
                            f"{offset // batch_size + 1}"
                        )
                        continue

                    for game in games:
                        if not isinstance(game, dict):
                            continue
                        if not contains_pc_platform(game):
                            continue

                        space_id = str(game.get('spaceId') or game.get('id') or '').strip()
                        game_name = str(game.get('name') or '').strip()
                        if space_id not in batch or not game_name:
                            continue

                        product_id = str(product_ids_by_space.get(space_id) or '').strip()

                        for existing in self.games_collection:
                            if (existing.from_local_configuration and not existing.space_id
                                    and product_id and product_id in (existing.install_id, existing.launch_id)):
                                # Metadata enrichment must preserve IDs already exported from local configurations.
                                existing.galaxy_id = existing.galaxy_id or existing.launch_id

                        detailed_games.append(UbisoftGame(
                            space_id=space_id,
                            launch_id=product_id,
                            install_id=product_id,
                            third_party_id='',
                            name=game_name,
                            path='',
                            type=GameType.New,
                            special_registry_path='',
                            exe='',
                            status=GameStatus.Unknown,
                            owned=True
                        ))
                except AuthenticationRequired:
                    raise
                except Exception as e:
                    log.warning(
                        f"Unable to parse Ubisoft ownership metadata batch "
                        f"{offset // batch_size + 1}: {repr(e)}"
                    )

            self.games_collection.extend(detailed_games)
            log.info(
                f"Entitlement Request returned {len(owned_entitlements)} owned games; "
                f"matched {local_matches} local entries ({newly_owned_local_games} newly marked owned) "
                f"and parsed {len(detailed_games)} metadata entries"
            )
        finally:
            self.parsing_entitlement_games = False

    async def _parse_club_games(self):
        def get_platforms(game):
            platform_groups = game['viewer']['meta']['ownedPlatformGroups']
            platforms = []
            for group in platform_groups:
                for platform in group:
                    platforms.append(platform.get('type', ''))
            return platforms

        def parse_game(game: dict) -> UbisoftGame:
            log.info(f"Parsed game from Club Request {game['name']}")
            return UbisoftGame(
                space_id=game['spaceId'],
                launch_id='',
                install_id='',
                third_party_id='',
                name=game['name'],
                path='',
                type=GameType.New,
                special_registry_path='',
                exe='',
                status=GameStatus.Unknown,
                owned=True
            )

        if not self.parsing_club_games:
            try:
                self.parsing_club_games = True
                data = await self.client.get_club_titles()
                games = data['data']['viewer']['ownedGames'].get('nodes', [])
                club_games = []
                for game in games:
                    try:
                        platforms = get_platforms(game)
                        if "PC" in platforms:
                            club_games.append(parse_game(game))
                        else:
                            log.debug(f"Skipped game from Club Request for {platforms}: {game['spaceId']}, {game['name']}")
                    except TypeError as e:
                        log.warning("Raised an error: %s for game: %s" % (e, game))
                        continue
                self.games_collection.extend(club_games)
            except (KeyError, TypeError) as e:
                log.error(f"Unknown response from Ubisoft during parsing club games {repr(e)}")
                raise UnknownBackendResponse()
            except ApplicationError as e:
                log.error(f"Encountered exception while parsing club games {repr(e)}")
                raise e
            except Exception as e:
                log.error(f"Encountered exception while parsing club games {repr(e)}")
            finally:
                self.parsing_club_games = False
        else:
            # Wait until club games get parsed if parsing is already in progress
            while self.parsing_club_games:
                await asyncio.sleep(0.2)

    def _read_local_files(self):
        """Parse one complete source per cache so stale records cannot override current ones."""
        parser = LocalParser()
        games = []
        owned = set()
        for data in self.local_client.configurations():
            try:
                games = list(parser.parse_games(data))
            except ProtobufError:
                log.warning("Skipping incomplete Ubisoft configuration cache")
                continue
            if games:
                break
        for data in self.local_client.ownership():
            try:
                owned = parser.get_owned_local_games(data)
            except ProtobufError:
                log.warning("Skipping incomplete Ubisoft ownership cache")
                continue
            if owned:
                break
        return games, owned

    async def _load_local_games(self):
        # Galaxy can request local and owned games concurrently during startup.
        async with self._local_lock:
            snapshot = self.local_client.cache_snapshot()
            if snapshot == self._local_snapshot:
                return
            games, owned = await asyncio.to_thread(self._read_local_files)
            if snapshot != self.local_client.cache_snapshot():
                return
            if not games:
                return
            self._local_snapshot = snapshot if owned else None
            self._legacy_games = []
            keep_numeric_id = self.local_client.uses_plain_configuration()
            for game in games:
                if not game.space_id:
                    if game.launch_id in owned or game.install_id in owned:
                        game.owned = True
                    if keep_numeric_id:
                        game.galaxy_id = game.launch_id
                    self._legacy_games.append(game)
            self.games_collection.extend(game for game in games if game.space_id)
            if keep_numeric_id:
                self._merge_legacy_games()
            log.info("Read %d Ubisoft game configurations and %d local product IDs", len(games), len(owned))

    def _merge_legacy_games(self):
        # A local record without a space ID may already have a Galaxy entry
        # through the online product ID. Resolve it before exporting numeric IDs.
        self.games_collection.extend(self._legacy_games)
        self._legacy_games = []

    async def _refresh_local_games(self):
        try:
            if self.owned_games_sent:
                previous = {game.library_id for game in self.games_collection if game.owned}
                for game in await self.get_owned_games():
                    if game.game_id not in previous:
                        self.add_game(game)
            else:
                await self._load_local_games()
                self._update_local_games_status()
        except Exception:
            log.exception("Unable to refresh Ubisoft game configurations")
        finally:
            self.updating_games = False

    def _notify_status(self, game):
        key = game.library_id
        previous = self.cached_game_statuses.get(key, GameStatus.Unknown)
        # Galaxy treats Unknown and NotInstalled alike. Redundant notifications
        # can trigger individual playtime requests during a full library import.
        if GameStatusTranslator[previous] != GameStatusTranslator[game.status]:
            self.update_local_game_status(game.as_local_game())
        self.cached_game_statuses[key] = game.status

    def _update_local_games_status(self):
        for game in self.games_collection:
            self.game_status_notifier.update_game(game)
            self._notify_status(game)

    if SYSTEM == System.WINDOWS:
        async def get_local_games(self):
            await self._load_local_games()
            if self.owned_games_sent:
                self._merge_legacy_games()
            for game in self.games_collection:
                self.cached_game_statuses[game.library_id] = game.status
                self.game_status_notifier.update_game(game)
            self.parsed_local_games = True
            return [game.as_local_game() for game in self.games_collection.get_local_games()]

    async def _add_new_games(self, games):
        try:
            await self._parse_entitlement_games()
        except AuthenticationRequired:
            raise
        except Exception as e:
            log.warning(f"Refreshing entitlement games failed: {repr(e)}")
        await self._parse_club_games()

        for game in games:
            if game.owned and game.name and not game.name.startswith("steam_linked_"):
                self.add_game(game.as_galaxy_game())

    async def prepare_game_times_context(self, game_ids):
        return await self.get_playtime(game_ids)

    async def get_game_time(self, game_id, context):
        game_time = context.get(game_id)
        if game_time is None:
            raise UnknownError("Game {} not owned".format(game_id))
        return game_time

    async def get_playtime(self, game_ids):
        if not self.client.is_authenticated():
            raise AuthenticationRequired()

        games_playtime = {}
        blacklist = json.loads(self.persistent_cache.get('games_without_stats', '{}'))
        current_time = int(time.time())

        for game_id in game_ids:
            if not self.games_collection.get(game_id):
                await self.get_owned_games()
                break

        for game_id in game_ids:
            try:
                expire_in = blacklist.get(game_id, 0) - current_time
                if expire_in > 0:
                    log.debug(f'Cache: No game stats for {game_id}. Recheck in {expire_in}s')
                    games_playtime[game_id] = GameTime(game_id, None, None)
                    continue

                game = self.games_collection[game_id]
                if not game.space_id:
                    games_playtime[game_id] = GameTime(game_id, None, None)
                    continue

                try:
                    response = await self.client.get_game_stats(game.space_id)
                except ApplicationError as err:
                    self._game_time_import_failure(game_id, err)
                    continue

                statscards = response.get('Statscards', None)
                if statscards is None:
                    blacklist[game_id] = current_time + 3600 * 24 * 14  # two weeks
                    games_playtime[game_id] = GameTime(game_id, None, None)
                    continue

                playtime, last_played = find_times(statscards, game_id)
                if playtime == 0:
                    playtime = None
                if last_played == 0:
                    last_played = None
                log.info(f'Stats for {game.name}: playtime: {playtime}, last_played: {last_played}')
                games_playtime[game_id] = GameTime(game_id, playtime, last_played)

            except Exception as e:
                log.error(f"Getting game times for game {game_id} has crashed: " + repr(e))
                self._game_time_import_failure(game_id, UnknownError())

        self.persistent_cache['games_without_stats'] = json.dumps(blacklist)
        self.push_cache()
        return games_playtime

    if SYSTEM == System.WINDOWS:
        async def launch_game(self, game_id):
            if not self.parsed_local_games:
                await self.get_local_games()
            if not self.user_can_perform_actions():
                return

            for game in self.games_collection.get_local_games():
                if (game.space_id == game_id or game.install_id == game_id or game.launch_id == game_id) and game.status == GameStatus.Installed:
                    if game.type == GameType.Steam:
                        if is_steam_installed():
                            url = f"start steam://rungameid/{game.third_party_id}"
                        else:
                            url = f"start uplay://open/game/{game.launch_id}"
                    elif game.type == GameType.New or game.type == GameType.Legacy:
                        log.debug('Launching game')
                        self.game_status_notifier._legacy_game_launched = True
                        url = f"start uplay://launch/{game.launch_id}"
                    else:
                        log.error(f"Unsupported game type {game.name}")
                        self.open_uplay_client()
                        return

                    log.info(f"Launching game '{game.name}' by protocol: [{url}]")

                    subprocess.Popen(url, shell=True)
                    self.reset_tick_count()
                    return

            for game in self.games_collection:
                if (game.space_id == game_id or game.install_id == game_id) and game.status in [GameStatus.NotInstalled,
                                                                                                GameStatus.Unknown]:
                    log.warning("Game is not installed, installing")
                    return await self.install_game(game_id)

            log.info("Failed to launch game, launching client instead.")
            self.open_uplay_client()

    async def activate_game(self, activation_id):
        if not await self.client.activate_game(activation_id):
            log.info(f"Couldnt activate game with id {activation_id}")
            return
        log.info(f"Activated game with id {activation_id}")
        timeout = time.time() + 3
        while timeout >= time.time():
            if self.local_client.ownership_changed():
                # Will refresh informations in collection about the game
                await self.get_owned_games()
            await asyncio.sleep(0.1)

    if SYSTEM == System.WINDOWS:
        async def install_game(self, game_id, retry=False):
            log.debug(self.games_collection)
            if not self.user_can_perform_actions():
                return

            for game in self.games_collection:
                game_ids = [game.space_id, game.install_id, game.launch_id]
                if (game_id in game_ids) and game.owned and game.status in [GameStatus.NotInstalled,
                                                                            GameStatus.Unknown]:
                    if game.type == GameType.Steam:
                        if is_steam_installed() and game.third_party_id:
                            log.info(f"Installing Steam-linked game: {game_id}, {game}")
                            subprocess.Popen(f"start steam://install/{game.third_party_id}", shell=True)
                        else:
                            log.warning(
                                f"Steam not installed or missing third_party_id for game {game_id}, opening Ubisoft Connect instead")
                            self.open_uplay_client()
                        return
                    if game.install_id:
                        log.info(f"Installing game: {game_id}, {game}")
                        subprocess.Popen(f"start uplay://install/{game.install_id}", shell=True)
                        return
                if (game_id in game_ids) and game.status == GameStatus.Installed:
                    log.warning("Game already installed, launching")
                    return await self.launch_game(game_id)

                if (game_id in game_ids) and not game.owned and game.activation_id and not retry:
                    log.warning("Activating game from subscription")
                    if not self.local_client.is_running():
                        self.open_uplay_client()
                        timeout = time.time() + 10
                        while not self.local_client.is_running() and time.time() <= timeout:
                            await asyncio.sleep(0.1)
                    await self.activate_game(game.activation_id)
                    asyncio.create_task(self.install_game(game_id=game_id, retry=True))

            # if launch_id is not known, try to launch local client instead
            self.open_uplay_client()
            log.info(
                f"Did not found game with game_id: {game_id}, proper launch_id and NotInstalled status, launching client.")

    if SYSTEM == System.WINDOWS:
        async def uninstall_game(self, game_id):
            if not self.user_can_perform_actions():
                return

            for game in self.games_collection.get_local_games():
                if (game.space_id == game_id or game.launch_id == game_id) and game.status == GameStatus.Installed:
                    subprocess.Popen(f"start uplay://uninstall/{game.launch_id}", shell=True)
                    return

            self.open_uplay_client()
            log.info(
                f"Did not found game with game_id: {game_id}, proper launch_id and Installed status, launching client.")

    def user_can_perform_actions(self):
        if not self.local_client.is_installed:
            self.open_uplay_browser()
            return False
        if not self.local_client.was_user_logged_in:
            self.open_uplay_client()
            return False
        return True

    def open_uplay_client(self):
        subprocess.Popen("start uplay://", shell=True)

    def open_uplay_browser(self):
        url = 'https://uplay.ubisoft.com'
        log.info(f"Opening uplay website: {url}")
        webbrowser.open(url, autoraise=True)

    def refresh_game_statuses(self):
        if not self.local_client.was_user_logged_in:
            return
        statuses = self.game_status_notifier.statuses
        new_games = []
        for game in self.games_collection:
            current = statuses.get(game.status_key)
            if current is None:
                continue
            previous = game.status
            if current != previous:
                game.status = current
                self._notify_status(game)
                if previous == GameStatus.Running and current == GameStatus.Installed:
                    asyncio.create_task(self.prevent_uplay_from_showing())

            if self.owned_games_sent and not self.updating_games and not game.considered_for_sending:
                game.considered_for_sending = True
                new_games.append(game)
        if new_games:
            asyncio.create_task(self._add_new_games(new_games))

    async def get_friends(self) -> List[UserInfo]:
        friends = await self.client.get_friends()
        return [
            UserInfo(user_id=friend["pid"], user_name=friend["nameOnPlatform"])
            for friend in friends["friends"]
        ]

    async def get_subscriptions(self) -> List[Subscription]:
        sub_status = await self.client.get_subscription()
        sub_status = True if sub_status else False
        return [Subscription(subscription_name="Uplay+", end_time=None, owned=sub_status,
                             subscription_discovery=SubscriptionDiscovery.AUTOMATIC)]

    async def prepare_subscription_games_context(self, subscription_names: List[str]) -> Any:
        sub_games_response = await self.client.get_subscription()
        if sub_games_response:
            return [SubscriptionGame(game_title=game['name'], game_id=str(game['uplayGameId'])) for game in
                    sub_games_response["games"]]
        return None

    async def get_subscription_games(self, subscription_name: str, context: Any) -> AsyncGenerator[List[SubscriptionGame], None]:
        # Galaxy's CollectionImporter awaits this method before iterating batches.
        return self._subscription_game_batches(context)

    @staticmethod
    async def _subscription_game_batches(context):
        yield context or []

    if SYSTEM == System.WINDOWS:
        async def prepare_local_size_context(self, game_ids: List[str]) -> Any:
            local_paths = dict()
            for game in self.games_collection:
                for requested_id in game_ids:
                    if game.launch_id == requested_id or game.space_id == requested_id:
                        local_paths[requested_id] = get_local_game_path(game.special_registry_path, game.launch_id, game.install_id)
            return local_paths

        async def get_local_size(self, game_id: str, context: Any) -> Optional[int]:
            if game_id in context:
                return await get_size_at_path(context[game_id])

    if SYSTEM == System.WINDOWS:
        async def launch_platform_client(self):
            if self.local_client.is_running():
                log.info("Launch platform client called but Uplay is already running")
                return
            url = "start uplay://"
            subprocess.Popen(url, shell=True)
            # Uplay tries to get focus a couple of times when being launched
            end_time = time.time() + 15
            while time.time() <= end_time:
                await self.prevent_uplay_from_showing(kill_attempt=False)
                await asyncio.sleep(0.05)

    if SYSTEM == System.WINDOWS:
        async def shutdown_platform_client(self):
            if self.local_client.is_installed:
                subprocess.Popen("taskkill.exe /im \"upc.exe\"", shell=True)

    if SYSTEM == System.WINDOWS:
        async def prevent_uplay_from_showing(self, kill_attempt=True):
            if not self.local_client.is_installed:
                log.info("Local client not installed")
                return
            client_popup_wait_time = 5
            check_frequency_delay = 0.02

            end_time = time.time() + client_popup_wait_time
            hwnd = ctypes.windll.user32.FindWindowW(None, "Uplay")
            while not ctypes.windll.user32.IsWindowVisible(hwnd):
                if time.time() >= end_time:
                    log.info("Timed out post close game uplay popup")
                    break
                hwnd = ctypes.windll.user32.FindWindowW(None, "Uplay")
                await asyncio.sleep(check_frequency_delay)
            if kill_attempt:
                await self.shutdown_platform_client()
            else:
                ctypes.windll.user32.SetForegroundWindow(hwnd)
                ctypes.windll.user32.CloseWindow(hwnd)

    if SYSTEM == System.WINDOWS:
        async def prepare_game_library_settings_context(self, game_ids):
            if self.local_client.settings_accessible():
                library_context = {}
                settings_data = self.local_client.read_settings()
                parser = LocalParser()
                favorite_games, hidden_games = parser.get_game_tags(settings_data)
                for game_id in game_ids:
                    try:
                        game = self.games_collection[game_id]
                    except KeyError:
                        continue
                    library_context[game_id] = {'favorite': game.launch_id in favorite_games,
                                                'hidden': game.launch_id in hidden_games}
                return library_context
            return None

        async def get_game_library_settings(self, game_id, context):
            log.debug(f"Context {context}")
            if not context:
                # Unable to retrieve context
                return GameLibrarySettings(game_id, None, None)
            game_library_settings = context.get(game_id)
            if game_library_settings is None:
                # Able to retrieve context but game is not in its values -> It doesnt have any tags or hidden status set
                return GameLibrarySettings(game_id, [], False)
            return GameLibrarySettings(game_id, ['favorite'] if game_library_settings['favorite'] else [],
                                       game_library_settings['hidden'])

    def reset_tick_count(self):
        # Resetting tick count ensures that certain operations performed on tick will be made with a known delay.
        self.tick_count = 0

    def tick(self):
        loop = asyncio.get_event_loop()
        self.client.maintain_authentication()
        if SYSTEM == System.WINDOWS:
            self.tick_count += 1
            if self.tick_count % 1 == 0:
                self.refresh_game_statuses()
            if self.tick_count % 5 == 0:
                self.game_status_notifier.launcher_log_path = self.local_client.launcher_log_path
            if self.tick_count % 9 == 0:
                self._update_local_games_status()
                if not self.updating_games and self.local_client.ownership_changed():
                    self.updating_games = True
                    self._refresh_task = loop.create_task(self._refresh_local_games())
        return

    async def shutdown(self):
        log.info("Plugin shutdown.")
        if self._refresh_task and not self._refresh_task.done():
            self._refresh_task.cancel()
            await asyncio.gather(self._refresh_task, return_exceptions=True)
        await self.client.close()


def main():
    multiprocessing.freeze_support()
    create_and_run_plugin(UplayPlugin, sys.argv)


if __name__ == "__main__":
    main()
