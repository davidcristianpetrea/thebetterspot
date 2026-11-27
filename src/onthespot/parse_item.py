import re
import time
import traceback
from .accounts import get_account_token
from .api.apple_music import apple_music_get_album_track_ids, apple_music_get_artist_album_ids, apple_music_get_playlist_data
from .api.bandcamp import bandcamp_get_album_track_ids, bandcamp_get_artist_album_ids
from .api.deezer import deezer_parse_url, deezer_get_album_track_ids, deezer_get_artist_album_ids, deezer_get_playlist_data
from .api.qobuz import qobuz_get_album_track_ids, qobuz_get_artist_album_ids, qobuz_get_label_album_ids, qobuz_get_playlist_data
from .api.soundcloud import soundcloud_parse_url, soundcloud_get_artist_album_ids, soundcloud_get_album_track_ids, soundcloud_get_playlist_data
from .api.spotify import (
    spotify_get_album_track_ids,
    spotify_get_artist_album_ids,
    spotify_get_playlist_items,
    spotify_get_playlist_data,
    spotify_get_liked_songs,
    spotify_get_your_episodes,
    spotify_get_podcast_episode_ids,
    spotify_verify_track_playable_via_librespot,
)
from .api.tidal import tidal_get_album_track_ids, tidal_get_artist_album_ids, tidal_get_playlist_data, tidal_get_mix_data
from .api.youtube_music import youtube_music_get_channel_track_ids, youtube_music_get_playlist_data
from .api.generic import generic_get_track_metadata
from .api.crunchyroll import crunchyroll_get_show_episode_ids
from .runtimedata import account_pool, get_logger, parsing, download_queue, pending, parsing_lock, pending_lock, wake_lock
from .utils import format_local_id, conv_list_format
from .otsconfig import config
from .db import (
    is_downloaded,
    is_downloaded_in_playlist,
    cache_playlist_tracks,
    rebuild_playlist_m3u,
    is_track_unavailable,
    mark_track_unavailable,
)
from PyQt6.QtCore import QObject, pyqtSignal
import threading

logger = get_logger('parse_item')
# Audio
APPLE_MUSIC_URL_REGEX = re.compile(r'https?://music.apple.com/([a-z]{2})/(?P<type>album|playlist|artist)(?:/(?P<title>[-a-z0-9]+))?/(?P<id>[\w.-]+)(?:\?i=(?P<track_id>\d+))?(?:&.*)?$')
BANDCAMP_URL_REGEX = re.compile(r'https?://[a-z0-9-]+.bandcamp.com(?:/(?P<type>track|album|music)/[a-z0-9-]+)?')
DEEZER_URL_REGEX = re.compile(r'https?://www.deezer.com/(?:[a-z]{2}/)?(?P<type>album|playlist|track|artist)/(?P<id>\d+)')
DEEZER_SHARE_URL_REGEX = re.compile(r'https?://link.deezer.com/s/([-a-z0-9]+)')
QOBUZ_URL_REGEX = re.compile(r"https?://(www.|play.|open.)?qobuz.com/(?:[a-z]{2}-[a-z]{2}/)?(?P<type>album|playlist|artist|track|label|interpreter)(?:/[^/]+)?(?:/[^/]+)?/(?P<id>[-a-z0-9]+)")
SOUNDCLOUD_URL_REGEX = re.compile(r"https?://(m.)?soundcloud.com/[-\w:/]+")
SPOTIFY_URL_REGEX = re.compile(r"https?://open.spotify.com/(intl-([a-zA-Z]+)/|)(?P<type>track|album|artist|playlist|episode|show)/(?P<id>[0-9a-zA-Z]{22})(\?si=.+?)?$")
TIDAL_URL_REGEX = re.compile(r"https?://(www.|listen.)?tidal.com/(browse/)?(?P<type>album|track|artist|playlist|mix)/(?P<id>[-a-z0-9]+)")
YOUTUBE_MUSIC_URL_REGEX = re.compile(r"https?://music.youtube.com/(watch\?v=(?P<video_id>[a-zA-Z0-9_-]+)|channel/(?P<channel_id>[a-zA-Z0-9_-]+)|playlist\?list=(?P<playlist_id>[a-zA-Z0-9_-]+))")
# Video
CRUNCHYROLL_URL_REGEX = re.compile(r"https?://(www.)?crunchyroll.com/(?P<type>watch|series)/(musicvideo/)?(?P<id>[-A-Z0-9]+)/(?P<title>[-a-z0-9]+)")


def parse_url(url, priority=0):
    if re.match(APPLE_MUSIC_URL_REGEX, url):
        match = re.search(APPLE_MUSIC_URL_REGEX, url)
        item_id = match.group("id")
        item_type = match.group("type")
        item_service = 'apple_music'
        if match.group("track_id"):
            item_id = match.group("track_id")
            item_type = 'track'

    elif re.match(BANDCAMP_URL_REGEX, url):
        match = re.search(BANDCAMP_URL_REGEX, url)
        item_id = url
        item_service = 'bandcamp'
        if not match.group("type") or match.group("type") == 'music':
            item_type = 'artist'
        else:
            item_type = match.group("type")

    elif re.match(DEEZER_URL_REGEX, url):
        match = re.search(DEEZER_URL_REGEX, url)
        item_id = match.group("id")
        item_type = match.group("type")
        item_service = 'deezer'

    elif re.match(DEEZER_SHARE_URL_REGEX, url):
        deezer_parse_url(url)
        return True

    elif re.match(QOBUZ_URL_REGEX, url):
        match = re.search(QOBUZ_URL_REGEX, url)
        item_id = match.group("id")
        item_type = match.group("type")
        item_service = 'qobuz'
        if item_type == 'interpreter':
            item_type = 'artist'

    elif re.match(SOUNDCLOUD_URL_REGEX, url):
        token = get_account_token('soundcloud')
        item_type, item_id = soundcloud_parse_url(url, token)
        item_service = "soundcloud"

    elif re.match(SPOTIFY_URL_REGEX, url):
        match = re.search(SPOTIFY_URL_REGEX, url)
        item_id = match.group("id")
        item_type = match.group("type")
        item_service = "spotify"
        if item_type == 'episode':
            item_type = 'podcast_episode'
        elif item_type == 'show':
            item_type = 'podcast'
    elif url == 'https://open.spotify.com/collection/tracks':
        item_id = None
        item_type = 'liked_songs'
        item_service = "spotify"
    elif url == 'https://open.spotify.com/collection/your-episodes':
        item_id = None
        item_type = 'your_episodes'
        item_service = "spotify"

    elif re.match(TIDAL_URL_REGEX, url):
        match = re.search(TIDAL_URL_REGEX, url)
        if match:
            item_service = 'tidal'
            item_type = match.group('type')
            item_id = match.group('id')

    elif re.match(YOUTUBE_MUSIC_URL_REGEX, url):
        match = re.search(YOUTUBE_MUSIC_URL_REGEX, url)
        if match:
            item_service = 'youtube_music'
            if match.group('video_id'):
                item_type = 'track'
                item_id = match.group('video_id')
            if match.group('channel_id'):
                item_type = 'artist'
                item_id = match.group('channel_id')
            if match.group('playlist_id'):
                item_type = 'playlist'
                item_id = match.group('playlist_id')

    elif re.match(CRUNCHYROLL_URL_REGEX, url):
        match = re.search(CRUNCHYROLL_URL_REGEX, url)
        if match:
            item_service = 'crunchyroll'
            item_id = match.group('id') + '/' + match.group('title')
            if match.group('type') == 'watch':
                item_type = 'episode'
            elif match.group('type') == 'series':
                item_type = 'show'
    else:
        try:
            generic_enabled = False
            for account in account_pool:
                if account['service'] == 'generic':
                    generic_enabled = True
            if generic_enabled:
                logger.info(f'Unable to parse url falling back to yt-dlp: {url}')
                item_metadata = generic_get_track_metadata('', url)
                if item_metadata:
                    item_service = 'generic'
                    item_type = 'track'
                    item_id = url
                else:
                    return True
            else:
                logger.info(f'Invalid Url: {url}')
                return False
        except Exception as e:
            logger.info(f'Error Possibly Invalid Url: {url}, "{e}"')
            return False
    with parsing_lock:
        parsing[item_id] = {
            'item_url': url,
            'item_service': item_service,
            'item_type': item_type,
            'item_id': item_id,
            'priority': priority
        }


class ParsingWorker(QObject):
    error = pyqtSignal(str)
    playlist_synced = pyqtSignal(str)

    def __init__(self):
        super().__init__()
        self.is_running = True
        self.thread = threading.Thread(target=self.run, daemon=True)

    def start(self):
        self.thread.start()

    def run(self):
        while self.is_running:
            if parsing:
                try:
                    current_service = "unknown"
                    current_type = "unknown"
                    current_id = "unknown"
                    current_url = "unknown"
                    with parsing_lock:
                        priority_keys = sorted(
                            [k for k, v in parsing.items() if (v.get('priority', 0) if isinstance(v.get('priority'), int) else (1 if v.get('priority') else 0)) > 0],
                            key=lambda k: parsing[k].get('priority', 0) if isinstance(parsing[k].get('priority'), int) else (1 if parsing[k].get('priority') else 0),
                            reverse=True
                        )
                        item_id = priority_keys[0] if priority_keys else next(iter(parsing))
                        item = parsing.pop(item_id)
                    logger.info(f"Parsing: {item}")

                    wake_lock.acquire()

                    current_service = item['item_service']
                    current_type = item['item_type']
                    current_id = item['item_id']
                    current_url = item['item_url']
                    force_full = item.get('force_full', True)
                    priority = item.get('priority', 0) if isinstance(item.get('priority'), int) else (1 if item.get('priority') else 0)
                    token = get_account_token(current_service)

                    if current_service == "spotify":
                        if current_type == "playlist":
                            try:
                                items = spotify_get_playlist_items(token, current_id)
                                playlist_name, playlist_by = spotify_get_playlist_data(token, current_id)
                            except Exception as playlist_error:
                                error_str = str(playlist_error)
                                if "404" in error_str or "not found" in error_str.lower():
                                    error_msg = (
                                        f"Playlist not found: The Spotify playlist was not found, was created by Spotify "
                                        f"(unavailable in the Web API) or is private.\n\nPlaylist ID: {current_id}"
                                    )
                                    try:
                                        from .db import delete_playlist
                                        delete_playlist(current_id)
                                    except Exception as e:
                                        logger.error(f"Failed to cleanup deleted playlist {current_id}: {e}")
                                else:
                                    error_msg = f"Failed to load Spotify playlist: {error_str}\n\nPlaylist ID: {current_id}"

                                self.error.emit(error_msg)
                                logger.error(f"Playlist fetch failed: {traceback.format_exc()}")
                                continue

                            all_track_ids = []
                            skip_unavailable = config.get('skip_known_unavailable_tracks', True) and not force_full

                            for index, pl_entry in enumerate(items):
                                try:
                                    if not pl_entry or pl_entry.get('is_local'):
                                        continue
                                    track_obj = pl_entry.get('track')
                                    if not track_obj or not isinstance(track_obj, dict):
                                        continue

                                    playable_id = track_obj.get('id')
                                    linked_id = (track_obj.get('linked_from') or {}).get('id')
                                    canonical_id = linked_id or playable_id
                                    item_type = track_obj.get('type', 'track')
                                    if not canonical_id:
                                        continue

                                    all_track_ids.append(canonical_id)

                                    # Check if already downloaded under either canonical or relinked playable ID
                                    is_already_present = (
                                        is_downloaded_in_playlist(canonical_id, playlist_name)
                                        if config.get('use_playlist_path')
                                        else is_downloaded(canonical_id)
                                    )
                                    if not is_already_present and playable_id and playable_id != canonical_id:
                                        is_already_present = (
                                            is_downloaded_in_playlist(playable_id, playlist_name)
                                            if config.get('use_playlist_path')
                                            else is_downloaded(playable_id)
                                        )
                                    if is_already_present:
                                        continue

                                    # Skip already-confirmed greyed-out/unavailable tracks on incremental sync
                                    if skip_unavailable and is_track_unavailable(canonical_id):
                                        logger.debug(f"[PLAYLIST PARSE] Skipping known unavailable track '{canonical_id}' ({track_obj.get('name')})")
                                        continue

                                    # Zero-false-positive pre-check for tracks explicitly marked is_playable=False by Spotify Web API
                                    if track_obj.get('is_playable') is False:
                                        # Verify with librespot TRACK_V4 alternative resolver before separating as unavailable
                                        if not spotify_verify_track_playable_via_librespot(token, playable_id or canonical_id):
                                            t_title = track_obj.get('name', '')
                                            t_artists = conv_list_format([a.get('name', '') for a in (track_obj.get('artists') or []) if a and a.get('name')])
                                            t_album = (track_obj.get('album') or {}).get('name', '')
                                            reason_code = (track_obj.get('restrictions') or {}).get('reason', 'delisted')
                                            mark_track_unavailable(
                                                canonical_id,
                                                'spotify',
                                                title=t_title,
                                                artists=t_artists,
                                                album=t_album,
                                                reason=f"Greyed out on Spotify (restriction: {reason_code})"
                                            )
                                            continue

                                    local_id = format_local_id(canonical_id)
                                    with pending_lock:
                                        pending[local_id] = {
                                            'local_id': local_id,
                                            'item_service': 'spotify',
                                            'item_type': item_type,
                                            'item_id': canonical_id,
                                            'playable_id': playable_id or canonical_id,
                                            'parent_category': 'playlist',
                                            'playlist_id': current_id,
                                            'playlist_name': playlist_name,
                                            'playlist_by': playlist_by,
                                            'playlist_number': str(index + 1),
                                            'priority': priority
                                        }
                                except TypeError:
                                    logger.error(f'TypeError for {pl_entry}')

                            if all_track_ids:
                                cache_playlist_tracks(current_id, all_track_ids, 'spotify', playlist_name=playlist_name)
                                logger.info(f'[PLAYLIST SYNC] Cached {len(all_track_ids)} tracks for playlist {current_id}')
                                try:
                                    rebuild_playlist_m3u(current_id, playlist_name, force=True)
                                except Exception as m3u_err:
                                    logger.warning(f'[PLAYLIST SYNC] M3U regen failed: {m3u_err}')
                                try:
                                    self.playlist_synced.emit(current_id)
                                except Exception:
                                    pass
                            continue

                        elif current_type == "liked_songs":
                            tracks = spotify_get_liked_songs(token)
                            for index, track_entry in enumerate(tracks):
                                track_obj = (track_entry or {}).get('track') or {}
                                playable_id = track_obj.get('id')
                                canonical_id = (track_obj.get('linked_from') or {}).get('id') or playable_id
                                if not canonical_id:
                                    continue
                                if is_downloaded(canonical_id):
                                    continue
                                if not force_full and config.get('skip_known_unavailable_tracks', True) and is_track_unavailable(canonical_id):
                                    continue
                                local_id = format_local_id(canonical_id)
                                with pending_lock:
                                    pending[local_id] = {
                                        'local_id': local_id,
                                        'item_service': 'spotify',
                                        'item_type': 'track',
                                        'item_id': canonical_id,
                                        'playable_id': playable_id or canonical_id,
                                        'parent_category': 'playlist',
                                        'playlist_name': 'Liked Songs',
                                        'playlist_by': 'me',
                                        'playlist_number': str(index + 1),
                                        'priority': priority
                                    }
                            continue

                        elif current_type == "your_episodes":
                            tracks = spotify_get_your_episodes(token)
                            for index, track in enumerate(tracks):
                                ep_obj = (track or {}).get('episode') or {}
                                item_id = ep_obj.get('id')
                                if item_id:
                                    local_id = format_local_id(item_id)
                                    if is_downloaded(item_id):
                                        continue
                                    with pending_lock:
                                        pending[local_id] = {
                                            'local_id': local_id,
                                            'item_service': 'spotify',
                                            'item_type': 'podcast_episode',
                                            'item_id': item_id,
                                            'parent_category': 'playlist',
                                            'playlist_name': 'Your Episodes',
                                            'playlist_by': 'me',
                                            'playlist_number': str(index + 1),
                                            'priority': priority
                                        }
                            continue

                    if current_service == 'youtube_music' and current_type == 'artist':
                        track_ids = youtube_music_get_channel_track_ids(token, current_id)
                        for track_id in track_ids:
                            local_id = format_local_id(track_id)
                            if not force_full and is_downloaded(track_id):
                                continue
                            with pending_lock:
                                pending[local_id] = {
                                    'local_id': local_id,
                                    'item_service': current_service,
                                    'item_type': 'track',
                                    'item_id': track_id,
                                    'parent_category': 'album',
                                    'priority': priority
                                }
                            continue
                        continue

                    if current_type in ["track", "podcast_episode", "movie", "episode"]:
                        local_id = format_local_id(item_id)
                        if not force_full and is_downloaded(item_id):
                            continue
                        with pending_lock:
                            pending[local_id] = {
                                'local_id': local_id,
                                'item_service': current_service,
                                'item_type': current_type,
                                'item_id': item_id,
                                'parent_category': current_type,
                                'priority': priority
                            }
                        continue

                    elif current_type in ["podcast", "audiobook"]:
                        item_ids = globals()[f"{current_service}_get_{current_type}_episode_ids"](token, current_id)
                        for item_id in item_ids:
                            local_id = format_local_id(item_id)
                            if not force_full and is_downloaded(item_id):
                                continue
                            with pending_lock:
                                pending[local_id] = {
                                    'local_id': local_id,
                                    'item_service': current_service,
                                    'item_type': 'podcast_episode',
                                    'item_id': item_id,
                                    'parent_category': current_type,
                                    'priority': priority
                                }
                        continue

                    elif current_type in ["album", "playlist", "mix"]:
                        playlist_name = ''
                        playlist_by = ''
                        try:
                            if current_type == "album":
                                track_ids = globals()[f"{current_service}_get_{current_type}_track_ids"](token, current_id)
                            else:
                                playlist_name, playlist_by, track_ids = globals()[f"{current_service}_get_{current_type}_data"](token, current_id)
                        except Exception as collection_error:
                            error_str = str(collection_error)
                            service_name = current_service.replace('_', ' ').title()
                            if "404" in error_str or "not found" in error_str.lower():
                                if current_type in ("playlist", "mix"):
                                    error_msg = f"{current_type.title()} not found: The {service_name} {current_type} was not found or is private.\n\n{current_type.title()} ID: {current_id}"
                                else:
                                    error_msg = f"Album not found: The {service_name} album was not found or is unavailable.\n\nAlbum ID: {current_id}"
                            else:
                                error_msg = f"Failed to load {service_name} {current_type}: {error_str}\n\n{current_type.title()} ID: {current_id}"

                            self.error.emit(error_msg)
                            logger.error(f"{current_type.title()} fetch failed for {current_service}: {traceback.format_exc()}")
                            continue

                        if current_type == 'mix':
                            current_type = 'playlist'
                        if current_service == 'youtube' and not playlist_by:
                            current_type = 'album'

                        for index, track_id in enumerate(track_ids):
                            local_id = format_local_id(track_id)
                            if not force_full and is_downloaded(track_id):
                                continue
                            with pending_lock:
                                pending[local_id] = {
                                    'local_id': local_id,
                                    'item_service': current_service,
                                    'item_type': 'track',
                                    'item_id': track_id,
                                    'parent_category': current_type,
                                    'playlist_name': playlist_name,
                                    'playlist_by': playlist_by,
                                    'playlist_number': str(index + 1),
                                    'priority': priority
                                }
                        continue

                    elif current_type in ["artist", "label"]:
                        item_ids = globals()[f"{current_service}_get_{current_type}_album_ids"](token, current_id)
                        for item_id in item_ids:
                            with parsing_lock:
                                parsing[item_id] = {
                                    'item_url': '',
                                    'item_service': current_service,
                                    'item_type': 'album',
                                    'item_id': item_id
                                }

                    elif current_type in ['show', 'season']:
                        item_ids = globals()[f"{current_service}_get_{current_type}_episode_ids"](token, current_id)
                        for item_id in item_ids:
                            local_id = format_local_id(item_id)
                            if not force_full and is_downloaded(item_id):
                                continue
                            with pending_lock:
                                pending[local_id] = {
                                    'local_id': local_id,
                                    'item_service': current_service,
                                    'item_type': 'episode',
                                    'item_id': item_id,
                                    'parent_category': current_type,
                                    'priority': priority
                                }
                        continue
                except Exception as e:
                    error_str = str(e)
                    if "404" in error_str or "not found" in error_str.lower():
                        error_msg = f"Failed to load {current_type}: Item was not found.\n\nDetails: {current_url}"
                    elif "429" in error_str or "rate limit" in error_str.lower():
                        error_msg = f"Rate limit exceeded for {current_service.replace('_', ' ').title()}. Please wait before adding more items."
                    elif "Max retries" in error_str or "exhausted" in error_str:
                        error_msg = f"Failed to load {current_type} after multiple retries.\n\nDetails: {error_str}"
                    else:
                        error_msg = f"Error parsing {current_type}: {error_str}\n\nURL: {current_url}"

                    if error_msg:
                        self.error.emit(error_msg)

                    logger.error(f"Unknown Exception: {str(e)}\nTraceback: {traceback.format_exc()}")
                finally:
                    wake_lock.release()
            else:
                time.sleep(0.2)

    def stop(self):
        logger.info('Stopping Parsing Worker')
        self.is_running = False
        wake_lock.release_all()
        self.thread.join()
