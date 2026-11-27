import re
import requests
import subprocess
import threading
import time
import traceback
import os
import random
import shutil

MAX_PATH_LENGTH = 260
from PyQt6.QtCore import QObject, pyqtSignal
from librespot.audio.decoders import AudioQuality, VorbisOnlyAudioQuality
from librespot.metadata import TrackId, EpisodeId
from yt_dlp import YoutubeDL
from .accounts import get_account_token
from .api.apple_music import apple_music_get_track_metadata, apple_music_get_decryption_key, apple_music_get_lyrics, apple_music_get_webplayback_info
from .api.bandcamp import bandcamp_get_track_metadata
from .api.deezer import deezer_get_track_metadata, get_song_info_from_deezer_website, genurlkey, calcbfkey, decryptfile
from .api.spotify import (
    spotify_get_track_metadata, spotify_get_podcast_episode_metadata,
    spotify_get_lyrics, UnavailableException, is_session_alive, spotify_re_init_session,
    spotify_verify_track_playable_via_librespot
)
from .api.youtube_music import youtube_music_get_track_metadata
from .api.crunchyroll import crunchyroll_get_episode_metadata, crunchyroll_get_decryption_key, crunchyroll_get_mpd_info, crunchyroll_close_stream
from .api.generic import generic_get_track_metadata
from .otsconfig import config
from .runtimedata import get_logger, download_queue, download_queue_lock, account_pool, temp_download_path, wake_lock
from .utils import format_item_path, convert_audio_format, embed_metadata, set_music_thumbnail, fix_mp3_metadata, add_to_m3u_file, strip_metadata, convert_video_format
from .db import log_download, is_downloaded, remove_download, remove_download_by_path, is_downloaded_in_playlist, is_valid_audio_file, mark_track_unavailable

logger = get_logger("downloader")


def get_random_download_delay(attempt=0):
    delay = config.get("download_delay")
    if delay <= 0:
        return 0
    
    # Exponential backoff: delay * (2 ^ attempt)
    # Clamp attempt to avoid extreme values
    backoff_factor = 2 ** min(attempt, 4)
    base_delay = delay * backoff_factor
    
    # Add +/- 25% jitter
    jitter = base_delay * 0.25
    return max(0, base_delay + random.uniform(-jitter, jitter))


class RetryWorker(QObject):
    progress = pyqtSignal(dict, str, int)
    # Emitted with the local_id of items reset to Waiting — consumed by the main thread
    retry_item = pyqtSignal(str)

    def __init__(self, gui=False):
        super().__init__()
        self.gui = gui
        self.thread = threading.Thread(target=self.run)
        self.is_running = True


    def start(self):
        logger.info('Starting Retry Worker')
        self.thread.start()


    def run(self):
        max_retries = config.get('download_retry_max_attempts', 3)
        while self.is_running:
            if download_queue:
                with download_queue_lock:
                    for local_id in list(download_queue.keys()):
                        item = download_queue.get(local_id)
                        if not item:
                            continue
                        if item.get('item_status') == "Failed":
                            retry_count = item.get('_retry_count', 0)
                            if retry_count < max_retries:
                                item['_retry_count'] = retry_count + 1
                                item['item_status'] = "Waiting"
                                item['available'] = True
                                logger.info(f"Retrying item {local_id} (attempt {retry_count + 1}/{max_retries})")
                                if self.gui:
                                    self.retry_item.emit(local_id)
                            else:
                                item['available'] = False
                                logger.warning(f"Item {local_id} reached max retries ({max_retries}), stopping retries.")
            delay_minutes = config.get('retry_worker_delay')
            if delay_minutes > 0:
                time.sleep(delay_minutes * 60)
            else:
                time.sleep(5)


    def stop(self):
        logger.info('Stopping Retry Worker')
        self.is_running = False
        self.thread.join()


class DownloadWorker(QObject):
    progress = pyqtSignal(dict, str, int)
    error = pyqtSignal(str)
    
    def __init__(self, gui=False):
        super().__init__()
        self.gui = gui
        self.thread = threading.Thread(target=self.run)
        self.is_running = True


    def start(self):
        logger.info('Starting Download Worker')
        self.thread.start()


    def readd_item_to_download_queue(self, item, make_available=False):
        with download_queue_lock:
            try:
                local_id = item['local_id']
                del download_queue[local_id]
                download_queue[local_id] = item
                download_queue[local_id]['available'] = make_available
            except (KeyError):
                # Item likely cleared from queue
                return


    def yt_dlp_progress_hook(self, item, d):
        progress = item['gui']['progress_bar'].value()
        progress_str = re.search(r'(\d+\.\d+)%', d['_percent_str'])
        updated_progress_value = round(float(progress_str.group(1))) - 1
        if updated_progress_value >= progress:
            self.progress.emit(item, self.tr("Downloading"), updated_progress_value)
        if item['item_status'] == 'Cancelled':
            raise Exception("Download cancelled by user.")


    def run(self):
        while self.is_running:
            try:
                try:
                    local_id = None
                    if download_queue:
                        with download_queue_lock:
                            # Prioritize items with priority=True
                            priority_keys = sorted([k for k, v in download_queue.items() if (v.get('priority', 0) if isinstance(v.get('priority'), int) else (1 if v.get('priority') else 0)) > 0 and v.get('available')], key=lambda k: download_queue[k].get('priority', 0) if isinstance(download_queue[k].get('priority'), int) else (1 if download_queue[k].get('priority') else 0), reverse=True)
                            if priority_keys:
                                local_id = priority_keys[0]
                            else:
                                available_keys = [k for k, v in download_queue.items() if v.get('available')]
                                if available_keys:
                                    local_id = available_keys[0]
                                
                            if local_id:
                                download_queue[local_id]['available'] = False
                                item = download_queue[local_id]
                    
                    if not local_id:
                        time.sleep(0.2)
                        continue

                    item_service = item['item_service']
                    item_type = item['item_type']
                    item_id = item['item_id']

                    if item['item_status'] in (
                        "Cancelled",
                        "Failed",
                        "Unavailable",
                        "Downloaded",
                        "Already Exists",
                        "Deleted"
                    ):
                        time.sleep(0.02)
                        self.readd_item_to_download_queue(item)
                        continue
                except (RuntimeError, OSError, StopIteration):
                    time.sleep(0.2)
                    continue

                item['item_status'] = "Downloading"
                if self.gui:
                    self.progress.emit(item, self.tr("Downloading"), 1)

                # Keep the system awake for the duration of this download
                wake_lock.acquire()

                token = get_account_token(item_service, rotate=config.get("rotate_active_account_number"))

                # ── ULTRA-FAST PATH: Check if already downloaded in target playlist or library ──
                # is_downloaded / is_downloaded_in_playlist already reject corrupt/stub files < 50 KB
                cached_path = None
                if config.get("use_playlist_path") and item.get("playlist_name"):
                    cached_path = is_downloaded_in_playlist(item_id, item["playlist_name"])
                else:
                    cached_path = is_downloaded(item_id)

                if not cached_path and item.get("item_metadata"):
                    from .db import find_existing_track_file
                    cached_path = find_existing_track_file(item_id, item["item_metadata"], item_service)

                if cached_path and is_valid_audio_file(cached_path):
                    if not config.get('overwrite_existing_metadata'):
                        item['file_path'] = cached_path
                        if config.get('create_m3u_file') and item.get('parent_category') == 'playlist':
                            if item.get('item_metadata'):
                                add_to_m3u_file(item, item['item_metadata'])
                            elif item.get('playlist_id'):
                                from .db import rebuild_playlist_m3u
                                rebuild_playlist_m3u(item['playlist_id'], item.get('playlist_name'))

                        if self.gui:
                            self.progress.emit(item, self.tr("Already Exists"), 100)
                        item['item_status'] = 'Already Exists'
                        time.sleep(0.02)
                        item['progress'] = 100
                        wake_lock.release()
                        self.readd_item_to_download_queue(item)
                        continue


                try:
                    if item.get('item_metadata'):
                        item_metadata = item['item_metadata']
                    else:
                        item_metadata = globals()[f"{item_service}_get_{item_type}_metadata"](token, item_id)

                    # album number shim from enumerated items, i hate youtube
                    if item_service == 'youtube_music' and item.get('parent_category') == 'album':
                        item_metadata.update({'track_number': item['playlist_number']})

                    item_path = format_item_path(item, item_metadata)
                except UnavailableException as e:
                    err_msg = f"Track '{item.get('item_name', item_id)}' is unavailable on Spotify: {e}"
                    logger.warning(err_msg)
                    mark_track_unavailable(
                        item_id,
                        item_service,
                        title=item.get('item_name', ''),
                        artists=item.get('item_by', ''),
                        reason=str(e)
                    )
                    item['item_status'] = "Unavailable"
                    item['available'] = False
                    if self.gui:
                        self.progress.emit(item, self.tr("Unavailable"), 0)
                    wake_lock.release()
                    self.readd_item_to_download_queue(item)
                    continue
                except (Exception, KeyError) as e:
                    error_msg = f"Failed to fetch metadata for '{item_id}', Error: {str(e)}"
                    if "Max retries" in str(e) or "exhausted" in str(e):
                        error_msg += " (Rate limit exceeded - please try again later or reduce concurrent downloads)"
                    logger.error(error_msg + f"\nTraceback: {traceback.format_exc()}")
                    item['item_status'] = "Failed"
                    if self.gui:
                        self.progress.emit(item, self.tr("Failed"), 0)
                    wake_lock.release()
                    self.readd_item_to_download_queue(item)
                    continue

                temp_file_path = ''
                file_path = ''
                if item_service != 'generic':
                    if item_type in ['track', 'podcast_episode']:
                        dl_root = config.get("audio_download_path")
                    elif item_type in ['movie', 'episode']:
                        dl_root = config.get("video_download_path")
                    if temp_download_path:
                        dl_root = temp_download_path[0]
                    file_path = os.path.join(dl_root, item_path)
                    directory, file_name = os.path.split(file_path)
                    name, ext = os.path.splitext(file_name)
                    available_length = MAX_PATH_LENGTH - len(os.path.join(directory, ''))
                    if len(file_name) > available_length:
                        trim_length = available_length - len(ext)
                        name = name[:trim_length]
                        file_name = name + ext
                        file_path = os.path.join(directory, file_name)
                    
                    temp_file_path = os.path.join(directory, '~' + file_name)

                    os.makedirs(os.path.dirname(file_path), exist_ok=True)

                    # ── FAST-COPY: Duplicate cached files to new playlist folders ──
                    cached_path = is_downloaded(item_id)
                    if cached_path:
                        if not is_valid_audio_file(cached_path):
                            logger.info(f"[DB CLEANUP] Cached file missing or corrupt for '{item_id}': {cached_path}")
                            if os.path.exists(cached_path):
                                try:
                                    os.remove(cached_path)
                                except OSError:
                                    pass
                            remove_download_by_path(cached_path)
                            cached_path = None
                        else:
                            _, cached_ext = os.path.splitext(cached_path)
                            target_file_path = file_path + cached_ext
                            
                            if cached_path != target_file_path:
                                temp_copy_path = target_file_path + '.tmp'
                                try:
                                    logger.info(f"[FAST-COPY] Copying existing file to playlist folder: '{os.path.basename(target_file_path)}'")
                                    shutil.copy2(cached_path, temp_copy_path)
                                    src_size = os.path.getsize(cached_path)
                                    dst_size = os.path.getsize(temp_copy_path)
                                    if src_size != dst_size:
                                        raise IOError(f"Copy size mismatch: source={src_size}, dest={dst_size}")
                                    os.replace(temp_copy_path, target_file_path)
                                except Exception as e:
                                    logger.error(f"Failed to fast-copy '{cached_path}': {e}")
                                    if os.path.exists(temp_copy_path):
                                        try:
                                            os.remove(temp_copy_path)
                                        except OSError:
                                            pass
                                    cached_path = None
                        
                        if cached_path:
                            item['file_path'] = target_file_path
                            file_path = target_file_path
                            
                            if item_type in ['track', 'podcast_episode']:
                                if config.get('overwrite_existing_metadata'):
                                    logger.info('Overwriting Existing Metadata')

                                    if item_service in ("apple_music", "spotify", "tidal") and config.get('download_lyrics'):
                                        item['item_status'] = 'Getting Lyrics'
                                        if self.gui:
                                            self.progress.emit(item, self.tr("Getting Lyrics"), 99)
                                        extra_metadata = globals()[f"{item_service}_get_lyrics"](token, item_id, item_type, item_metadata, file_path)
                                        if isinstance(extra_metadata, dict):
                                            item_metadata.update(extra_metadata)

                                    if not config.get('raw_media_download'):
                                        strip_metadata(item)
                                        embed_metadata(item, item_metadata)

                                        if config.get('save_album_cover') or config.get('embed_cover'):
                                            item['item_status'] = 'Setting Thumbnail'
                                            if self.gui:
                                                self.progress.emit(item, self.tr("Setting Thumbnail"), 99)
                                            set_music_thumbnail(item['file_path'], item_metadata)

                                        if os.path.splitext(item['file_path'])[1] == '.mp3':
                                            fix_mp3_metadata(item['file_path'])
                                    else:
                                        if config.get('save_album_cover'):
                                            item['item_status'] = 'Setting Thumbnail'
                                            if self.gui:
                                                self.progress.emit(item, self.tr("Setting Thumbnail"), 99)
                                            set_music_thumbnail(file_path, item_metadata)

                                if config.get('create_m3u_file') and item.get('parent_category') == 'playlist':
                                    item['item_status'] = 'Adding To M3U'
                                    if self.gui:
                                        self.progress.emit(item, self.tr("Adding To M3U"), 1)
                                    add_to_m3u_file(item, item_metadata)

                            if self.gui and item['item_status'] in ('Downloading', 'Setting Thumbnail', 'Adding To M3U'):
                                self.progress.emit(item, self.tr("Already Exists"), 100)
                            item['item_status'] = 'Already Exists'
                            logger.info(f"File already exists, Skipping download for track by id '{item_id}'")
                            log_download(item_id, item_service, item_type, file_path, parent_category=item.get('parent_category', 'playlist'))
                            time.sleep(0.02)
                            item['progress'] = 100
                            wake_lock.release()
                            self.readd_item_to_download_queue(item)
                            continue

                if item['item_status'] == 'Already Exists':
                    continue

                stream_item_id = item_metadata.get('playable_id') or item.get('playable_id') or item_id

                if not item_metadata.get('is_playable', True):
                    # Zero-false-positive verification via librespot TRACK_V4 catalog before declaring unavailable
                    still_playable = False
                    if item_service == "spotify" and item_type == "track":
                        still_playable = spotify_verify_track_playable_via_librespot(token, stream_item_id)
                    if not still_playable:
                        err_msg = f"Track '{item_metadata.get('title', item_id)}' is greyed-out/unavailable on Spotify."
                        logger.warning(err_msg)
                        mark_track_unavailable(
                            item_id,
                            item_service,
                            title=item_metadata.get('title', ''),
                            artists=item_metadata.get('artists', ''),
                            album=item_metadata.get('album_name', ''),
                            reason="Greyed out / Unavailable on Spotify"
                        )
                        item['item_status'] = 'Unavailable'
                        item['available'] = False
                        if self.gui:
                            self.progress.emit(item, self.tr("Unavailable"), 0)
                        wake_lock.release()
                        self.readd_item_to_download_queue(item)
                        continue
                    else:
                        item_metadata['is_playable'] = True

                try:
                    # Audio
                    if item_service == "spotify":

                        default_format = ".ogg"
                        temp_file_path += default_format
                        if item_type == "track":
                            audio_key = TrackId.from_base62(stream_item_id)
                        elif item_type == "podcast_episode":
                            audio_key = EpisodeId.from_base62(stream_item_id)

                        quality = AudioQuality.HIGH
                        bitrate = "160k"
                        try:
                            if token and token.get_user_attribute("type") == "premium" and item_type == 'track':
                                quality = AudioQuality.VERY_HIGH
                                bitrate = "320k"
                        except Exception:
                            pass

                        retry_count = 0
                        max_retries = config.get("download_retry_attempts", 5)
                        stream = None
                        unplayable_reason = None
                        while retry_count < max_retries:
                            if not is_session_alive(token):
                                logger.info(f"Spotify session disconnected before loading '{item_id}', re-initializing...")
                                parsing_index = config.get('active_account_number')
                                if spotify_re_init_session(account_pool[parsing_index]):
                                    token = account_pool[parsing_index]['login']['session']
                                    if item_type == "track":
                                        audio_key = TrackId.from_base62(stream_item_id)
                                    elif item_type == "podcast_episode":
                                        audio_key = EpisodeId.from_base62(stream_item_id)
                                else:
                                    logger.error(f"Spotify session re-init failed for '{item_id}' — skipping item")
                                    token = None
                                    break

                            try:
                                stream = token.content_feeder().load(audio_key, VorbisOnlyAudioQuality(quality), False, None)
                                break
                            except Exception as e:
                                err_str = str(e).lower()

                                # ── Permanently unavailable — separate into unavailable_tracks immediately ──
                                if any(phrase in err_str for phrase in (
                                    "cannot get alternative track",
                                    "unavailable",
                                    "not found",
                                    "content is restricted",
                                    "cannot find suitable audio file",
                                )):
                                    logger.warning(f"Track '{item_id}' ({item_metadata.get('title')}) is delisted/unavailable on Spotify: {e}")
                                    unplayable_reason = str(e)
                                    stream = None
                                    break

                                retry_count += 1
                                if retry_count >= max_retries:
                                    raise e

                                is_audio_key_err = (
                                    ("failed fetching audio key" in err_str or "audio key error" in err_str)
                                    and is_session_alive(token)
                                )
                                is_conn_err = (
                                    not is_session_alive(token)
                                    or isinstance(e, (OSError, ConnectionError))
                                    or any(phrase in err_str for phrase in (
                                        "bad file descriptor",
                                        "errno 9",
                                        "errno 54",
                                        "errno 61",
                                        "nonetype",
                                        "failed to receive",
                                        "failed reading",
                                        "connection",
                                        "broken pipe",
                                        "econnreset",
                                        "refused",
                                        "reset",
                                        "socket",
                                        "send",
                                    ))
                                    or not err_str.strip()
                                )

                                if is_audio_key_err:
                                    wait = random.uniform(1.5, 3.0)
                                    logger.warning(
                                        f"Audio key CDN error for '{item_id}' ({retry_count}/{max_retries}), "
                                        f"retrying in {wait:.1f}s (no session re-init needed)"
                                    )
                                    time.sleep(wait)
                                    continue

                                wait = get_random_download_delay(retry_count)
                                logger.warning(
                                    f"Spotify stream load failed for '{item_id}', retrying in {wait:.1f}s... "
                                    f"({retry_count}/{max_retries}) Error: {str(e)}"
                                )

                                if is_conn_err:
                                    logger.info(f"Session connection error for '{item_id}', refreshing Spotify session...")
                                    parsing_index = config.get('active_account_number')
                                    reinit_ok = spotify_re_init_session(account_pool[parsing_index])
                                    if reinit_ok:
                                        token = account_pool[parsing_index]['login']['session']
                                        if item_type == "track":
                                            audio_key = TrackId.from_base62(stream_item_id)
                                        elif item_type == "podcast_episode":
                                            audio_key = EpisodeId.from_base62(stream_item_id)
                                    else:
                                        logger.error(f"Session re-init failed for '{item_id}' — skipping item")
                                        token = None

                                time.sleep(wait)

                        if stream is None:
                            if unplayable_reason:
                                mark_track_unavailable(
                                    item_id,
                                    item_service,
                                    title=item_metadata.get('title', ''),
                                    artists=item_metadata.get('artists', ''),
                                    album=item_metadata.get('album_name', ''),
                                    reason=f"Delisted / Unavailable on Spotify ({unplayable_reason})"
                                )
                            item['item_status'] = "Unavailable"
                            item['available'] = False
                            if self.gui:
                                self.progress.emit(item, self.tr("Unavailable"), 0)
                            wake_lock.release()
                            self.readd_item_to_download_queue(item)
                            continue

                        total_size = stream.input_stream.size
                        if total_size == 0:
                            raise RuntimeError(f"Spotify stream for '{item_id}' returned 0 bytes — track may be unavailable or rate-limited.")
                        downloaded = 0
                        zero_read_streak = 0
                        # Allow up to 20 consecutive empty reads before declaring a stall.
                        # librespot's last chunk sometimes requires a brief internal flush.
                        max_zero_reads = 20
                        stream_internal = stream.input_stream.stream()
                        try:
                            with open(temp_file_path, 'wb') as file:
                                while downloaded < total_size:
                                    if item['item_status'] == 'Cancelled':
                                       raise Exception("Download cancelled by user.")
                                    data = stream_internal.read(config.get("download_chunk_size"))
                                    if len(data) == 0:
                                        # If we're within 512 bytes of the reported total, librespot
                                        # has finished streaming — the remainder is internal framing
                                        # that is not returned as audio payload. Accept as complete.
                                        if total_size - downloaded <= 512:
                                            downloaded = total_size  # treat as fully received
                                            break
                                        zero_read_streak += 1
                                        if zero_read_streak >= max_zero_reads:
                                            raise RuntimeError(f"Spotify stream stalled for '{item_id}' after {downloaded}/{total_size} bytes — aborting.")
                                        time.sleep(0.5)
                                        continue
                                    zero_read_streak = 0
                                    downloaded += len(data)
                                    file.write(data)
                                    if self.gui:
                                        self.progress.emit(item, self.tr("Downloading"), int((downloaded / total_size) * 100))
                            if downloaded == 0:
                                raise RuntimeError(f"Spotify stream for '{item_id}' downloaded 0 bytes.")
                            # Only fail if we're meaningfully short (> 512 bytes missing).
                            # The observed librespot delta is ~167 bytes of internal framing.
                            if downloaded < total_size and (total_size - downloaded) > 512:
                                raise RuntimeError(f"Spotify stream prematurely ended for '{item_id}', got {downloaded}/{total_size} bytes.")
                        finally:
                            try: stream_internal.close()
                            except Exception: pass
                            del stream_internal, stream.input_stream

                    elif item_service == 'deezer':
                        song = get_song_info_from_deezer_website(token, item['item_id'])

                        song_quality = 1
                        song_format = 'MP3_128'
                        bitrate = "128k"
                        default_format = ".mp3"
                        if int(song.get("FILESIZE_FLAC")) > 0:
                            song_quality = 9
                            song_format ='FLAC'
                            bitrate = "1411k"
                            default_format = ".flac"
                        elif int(song.get("FILESIZE_MP3_320")) > 0:
                            song_quality = 3
                            song_format = 'MP3_320'
                            bitrate = "320k"
                        elif int(song.get("FILESIZE_MP3_256")) > 0:
                            song_quality = 5
                            song_format = 'MP3_256'
                            bitrate = "256k"
                        temp_file_path += default_format

                        headers = {
                            'Origin': 'https://www.deezer.com',
                            'Accept-Encoding': 'utf-8',
                            'Referer': 'https://www.deezer.com/login',
                        }

                        track_data = token['session'].post(
                            "https://media.deezer.com/v1/get_url",
                            json={
                                'license_token': token['license_token'],
                                'media': [{
                                    'type': "FULL",
                                    'formats': [
                                        { 'cipher': "BF_CBC_STRIPE", 'format': song_format }
                                    ]
                                }],
                                'track_tokens': [song["TRACK_TOKEN"]]
                            },
                            headers = headers
                        ).json()

                        try:
                            logger.debug(track_data)
                            url = track_data['data'][0]['media'][0]['sources'][0]['url']
                        except KeyError as e:
                            # Fallback to lowest quality
                            logger.error(f'Unable to select Deezer quality, falling back to 128kbps. Error: {str(e)}\nTraceback: {traceback.format_exc()}')
                            song_quality = 1
                            song_format = 'MP3_128'
                            bitrate = "128k"
                            default_format = ".mp3"
                            urlkey = genurlkey(song["SNG_ID"], song["MD5_ORIGIN"], song["MEDIA_VERSION"], song_quality)
                            url = "https://e-cdns-proxy-%s.dzcdn.net/mobile/1/%s" % (song["MD5_ORIGIN"][0], urlkey.decode())

                        file = requests.get(url, stream=True)

                        if file.status_code == 200:
                            total_size = int(file.headers.get('content-length', 0))
                            downloaded = 0
                            data_chunks = b''  # empty bytes object

                            for data in file.iter_content(chunk_size=config.get("download_chunk_size")):
                                downloaded += len(data)
                                data_chunks += data

                                if downloaded != total_size:
                                    if item['item_status'] == 'Cancelled':
                                        raise Exception("Download cancelled by user.")
                                    if self.gui:
                                        self.progress.emit(item, self.tr("Downloading"), int((downloaded / total_size) * 100))

                            key = calcbfkey(song["SNG_ID"])

                            if self.gui:
                                self.progress.emit(item, self.tr("Decrypting"), 99)
                            with open(temp_file_path, "wb") as fo:
                                decryptfile(data_chunks, key, fo)

                        else:
                            logger.info(f"Deezer download attempts failed: {file.status_code}")
                            item['item_status'] = "Failed"
                            if self.gui:
                                self.progress.emit(item, self.tr("Failed"), 0)
                            self.readd_item_to_download_queue(item)

                    elif item_service in ("soundcloud", "tidal", "youtube_music"):
                        item_url = item_metadata['item_url']
                        ydl_opts = {}
                        # Necessary for tidal
                        mpd_file_path = temp_file_path + "mpd"
                        if item_service == "soundcloud":
                            if token['oauth_token']:
                                # Bitrate and format extracted later in the function as not all soundcloud songs have m4a available
                                ydl_opts['format'] = 'bestaudio[ext=m4a]/bestaudio[ext=mp3]/bestaudio'
                                ydl_opts['username'] = 'oauth'
                                ydl_opts['password'] = token['oauth_token']
                            else:
                                default_format = ".mp3"
                                bitrate = "128k"
                                ydl_opts['format'] = 'bestaudio[ext=mp3]'
                        elif item_service == "tidal":
                            default_format = '.flac'
                            bitrate = "1411k"
                            mpd_data = tidal_get_mpd_data(token, item_id)
                            with open(mpd_file_path, 'wb') as file:
                                file.write(mpd_data.encode('utf-8'))
                            if os.name == 'nt':
                                item_url = f"file:///{mpd_file_path}"
                            else:
                                item_url = f"file://{mpd_file_path}"
                            ydl_opts['enable_file_urls'] = True
                            ydl_opts['fixup'] = 'never'
                            ydl_opts['allowed_extractors'] = ['generic']
                        elif item_service == "youtube_music":
                            default_format = '.m4a'
                            bitrate = "128k"
                            ydl_opts['format'] = 'bestaudio[ext=m4a]'
                        ydl_opts['quiet'] = True
                        ydl_opts['no_warnings'] = True
                        ydl_opts['noprogress'] = True
                        ydl_opts['extract_audio'] = True
                        ydl_opts['outtmpl'] = temp_file_path
                        if self.gui:
                            ydl_opts['progress_hooks'] = [lambda d: self.yt_dlp_progress_hook(item, d)]
                        with YoutubeDL(ydl_opts) as video:
                            if item_service == "soundcloud" and token['oauth_token']:
                                info_dict = video.extract_info(item_url)
                                bitrate = f"{info_dict.get('abr')}k"
                                default_format = f".{info_dict.get('audio_ext')}"
                            video.download(item_url)
                        if os.path.exists(mpd_file_path):
                            os.remove(mpd_file_path)

                    elif item_service in ("bandcamp", "qobuz"):
                        if item_service == "qobuz":
                            default_format = '.flac'
                            bitrate = "1411k"
                            file_url = globals()[f"{item_service}_get_file_url"](token, item_id)
                        elif item_service == 'bandcamp':
                            default_format = '.mp3'
                            bitrate = "128k"
                            file_url = item_metadata['file_url']
                        response = requests.get(file_url, stream=True)
                        total_size = int(response.headers.get('Content-Length', 0))
                        downloaded = 0
                        data_chunks = b''
                        with open(temp_file_path, 'wb') as file:
                            for data in response.iter_content(chunk_size=config.get("download_chunk_size", 1024)):
                                if data:
                                    downloaded += len(data)
                                    data_chunks += data
                                    file.write(data)

                                    if total_size > 0 and downloaded != total_size:
                                        if item['item_status'] == 'Cancelled':
                                            raise Exception("Download cancelled by user.")
                                        if self.gui:
                                            self.progress.emit(item, self.tr("Downloading"), int((downloaded / total_size) * 100))

                    elif item_service == "apple_music":
                        default_format = '.m4a'
                        bitrate = "256k"
                        webplayback_info = apple_music_get_webplayback_info(token, item_id)

                        stream_url = None
                        for asset in webplayback_info["assets"]:
                            if asset["flavor"] == "28:ctrp256":
                                stream_url = asset["URL"]

                        if not stream_url:
                            logger.error(f'Apple music playback info invalid: {webplayback_info}')
                            continue

                        decryption_key = apple_music_get_decryption_key(token, stream_url, item_id)

                        ydl_opts = {}
                        ydl_opts['quiet'] = True
                        ydl_opts['no_warnings'] = True
                        ydl_opts['outtmpl'] = temp_file_path
                        ydl_opts['allow_unplayable_formats'] = True
                        ydl_opts['fixup'] = 'never'
                        ydl_opts['allowed_extractors'] = ['generic']
                        ydl_opts['noprogress'] = True
                        if self.gui:
                            ydl_opts['progress_hooks'] = [lambda d: self.yt_dlp_progress_hook(item, d)]
                        with YoutubeDL(ydl_opts) as video:
                            video.download(stream_url)

                        if self.gui:
                            self.progress.emit(item, self.tr("Decrypting"), 99)

                        decrypted_temp_file_path = temp_file_path + '.m4a'
                        command = [
                            config.get('_ffmpeg_bin_path'),
                            "-loglevel", "error",
                            "-y",
                            "-decryption_key", decryption_key,
                            "-i", temp_file_path,
                            "-c", "copy",
                            "-movflags",
                            "+faststart",
                            decrypted_temp_file_path
                        ]
                        if os.name == 'nt':
                            subprocess.check_call(command, shell=False, creationflags=subprocess.CREATE_NO_WINDOW)
                        else:
                            subprocess.check_call(command, shell=False, close_fds=True)

                        if os.path.exists(temp_file_path):
                            os.remove(temp_file_path)
                        os.rename(decrypted_temp_file_path, temp_file_path)

                    # Video
                    elif item_service == "crunchyroll":
                        ydl_opts = {}
                        ydl_opts['quiet'] = True
                        ydl_opts['no_warnings'] = True
                        ydl_opts['allow_unplayable_formats'] = True
                        ydl_opts['fixup'] = 'never'
                        ydl_opts['allowed_extractors'] = ['generic']
                        ydl_opts['noprogress'] = True
                        if self.gui:
                            ydl_opts['progress_hooks'] = [lambda d: self.yt_dlp_progress_hook(item, d)]

                        # Extract preferred language
                        encrypted_files = []
                        video_files = []
                        subtitle_formats = []
                        for version in item_metadata['versions']:
                            if version['audio_locale'] in config.get('preferred_audio_language').replace(' ', '').split(',') or config.get('download_all_available_audio'):
                                try:
                                    mpd_url, stream_token, audio_locale, headers, versions, additional_subtitle_formats = crunchyroll_get_mpd_info(token, version['guid'])
                                    subtitle_formats += additional_subtitle_formats
                                    decryption_key = crunchyroll_get_decryption_key(token, version['guid'], mpd_url, stream_token)
                                except Exception as e:
                                    logger.error(e)
                                    continue

                                token = get_account_token(item_service)
                                headers['Authorization'] = f'Bearer {token}'
                                ydl_opts['http_headers'] = headers
                                ydl_opts['outtmpl'] = temp_file_path + f' - {version["audio_locale"]}.%(ext)s.%(ext)s'

                                if self.gui:
                                    self.progress.emit(item, self.tr("Downloading Video"), 1)
                                ydl_video_opts = ydl_opts
                                ydl_video_opts['format'] = (f'(bestvideo[height<={config.get("preferred_video_resolution")}][ext=mp4]/bestvideo)')
                                with YoutubeDL(ydl_video_opts) as video:
                                    encrypted_files.append({
                                        'path': video.prepare_filename(video.extract_info(mpd_url, download=False)),
                                        'type': 'video',
                                        'decryption_key': decryption_key,
                                        'language': version['audio_locale']
                                    })
                                    video.download(mpd_url)

                                # I would prefer to download video and audio together but yt-dlp
                                # appends a format string when ext is used together.
                                token = get_account_token(item_service)
                                headers['Authorization'] = f'Bearer {token}'
                                ydl_opts['http_headers'] = headers

                                if self.gui:
                                    self.progress.emit(item, self.tr("Downloading Audio"), 1)
                                ydl_audio_opts = ydl_opts
                                ydl_audio_opts['format'] = ('(bestaudio[ext=m4a]/bestaudio)')
                                with YoutubeDL(ydl_audio_opts) as audio:
                                    encrypted_files.append({
                                        'path': audio.prepare_filename(audio.extract_info(mpd_url, download=False)),
                                        'decryption_key': decryption_key,
                                        'type': 'audio',
                                        'language': version['audio_locale']
                                    })
                                    audio.download(mpd_url)

                                crunchyroll_close_stream(token, item_id, stream_token)

                                # Download Chapters
                                if not config.get('raw_media_download') and config.get('download_chapters'):
                                    if self.gui:
                                        self.progress.emit(item, self.tr("Downloading Chapters"), 1)
                                    chapter_file = temp_file_path + f' - {version["audio_locale"]}.txt'
                                    if not os.path.exists(chapter_file):
                                        resp = requests.get(f'https://static.crunchyroll.com/skip-events/production/{version["guid"]}.json')
                                        if resp.status_code == 200:
                                            chapter_data = resp.json()
                                            with open(chapter_file, 'w', encoding='utf-8') as file:
                                                file.write(';FFMETADATA1\n')
                                                for entry in ['intro', 'credits']:
                                                    if chapter_data.get(entry):
                                                        file.write(f"[CHAPTER]\nTIMEBASE=1/1\nSTART={chapter_data[entry].get('start')}\nEND={chapter_data[entry].get('end')}\ntitle={entry.title()}\nlanguage={version['audio_locale']}\n")
                                            video_files.append({
                                                'path': chapter_file,
                                                'type': 'chapter',
                                                'format': 'txt',
                                                'language': version['audio_locale']
                                            })

                        if self.gui:
                            self.progress.emit(item, self.tr("Decrypting"), 99)

                        for encrypted_file in encrypted_files:
                            decrypted_temp_file_path = os.path.splitext(encrypted_file['path'])[0]
                            video_files.append({
                                "path": decrypted_temp_file_path,
                                "format": os.path.splitext(encrypted_file['path'])[1],
                                "type": encrypted_file['type'],
                                "language": encrypted_file.get('language')
                            })

                            command = [
                                config.get('_ffmpeg_bin_path'),
                                "-loglevel", "error",
                                "-y",
                                "-decryption_key", encrypted_file['decryption_key'],
                                "-i", encrypted_file['path'],
                                "-c", "copy",
                                "-movflags",
                                "+faststart",
                                decrypted_temp_file_path
                            ]
                            if os.name == 'nt':
                                subprocess.check_call(command, shell=False, creationflags=subprocess.CREATE_NO_WINDOW)
                            else:
                                subprocess.check_call(command, shell=False, close_fds=True)

                            if os.path.exists(encrypted_file['path']):
                                os.remove(encrypted_file['path'])

                        # Download Subtitles
                        if config.get("download_subtitles"):
                            item['item_status'] = 'Downloading Subtitles'
                            if self.gui:
                                self.progress.emit(item, self.tr("Downloading Subtitles"), 99)

                            finished_sub_langs = [] # Needed for duplicates
                            for subtitle_format in subtitle_formats:
                                lang = subtitle_format['language']
                                if lang in finished_sub_langs:
                                    continue
                                finished_sub_langs.append(lang)
                                if lang in config.get('preferred_subtitle_language').split(',') or config.get('download_all_available_subtitles'):
                                    subtitle_file = temp_file_path + f' - {lang}.{subtitle_format["extension"]}'
                                    if not os.path.exists(subtitle_file):
                                        subtitle_data = requests.get(subtitle_format['url']).text
                                        with open(subtitle_file, 'w', encoding='utf-8') as file:
                                            file.write(subtitle_data)
                                    video_files.append({
                                        'path': subtitle_file,
                                        'type': 'subtitle',
                                        'format': subtitle_format['extension'],
                                        'language': lang
                                    })

                    elif item_service == 'generic':
                        temp_file_path = ''
                        ydl_opts = {}
                        # Prefer bestvideo in mp4 with specified resolution, then
                        # just best video with specified resolution, and if neither
                        # exist just go with best.
                        ydl_opts['format'] = (f'(bestvideo[height<={config.get("preferred_video_resolution")}][ext=mp4]+bestaudio[ext=m4a])/'
                                            f'(bestvideo[height<={config.get("preferred_video_resolution")}]+bestaudio)/'
                                            f'best')
                        ydl_opts['quiet'] = True
                        ydl_opts['no_warnings'] = True
                        ydl_opts['noprogress'] = True
                        ydl_opts['outtmpl'] = config.get('video_download_path') + os.path.sep + '%(title)s.%(ext)s'
                        ydl_opts['ffmpeg_location'] = config.get('_ffmpeg_bin_path')
                        ydl_opts['postprocessors'] = [{
                            'key': 'FFmpegMetadata',  # Enables embedding metadata
                        }]
                        if self.gui:
                            ydl_opts['progress_hooks'] = [lambda d: self.yt_dlp_progress_hook(item, d)]
                        with YoutubeDL(ydl_opts) as video:
                            item['file_path'] = video.prepare_filename(video.extract_info(item_id, download=False))
                            video.download(item_id)

                except RuntimeError as e:
                    err_msg = str(e)
                    logger.info(f"Download failed: {item}, Error: {err_msg}\nTraceback: {traceback.format_exc()}")
                    if "cannot get alternative track" in err_msg.lower() or "unavailable" in err_msg.lower() or "not found" in err_msg.lower():
                        item['item_status'] = 'Unavailable'
                        item['available'] = False
                        if self.gui:
                            self.progress.emit(item, self.tr("Unavailable"), 0)
                    else:
                        item['item_status'] = 'Failed'
                        if self.gui:
                            self.progress.emit(item, self.tr("Failed"), 0)
                    wake_lock.release()
                    self.readd_item_to_download_queue(item)
                    continue

                if item_service != 'generic':
                    item['progress'] = 99
                    # Audio Formatting
                    if item_type in ('track', 'podcast_episode'):
                        # Lyrics
                        if item_service in ("apple_music", "spotify", "tidal") and config.get('download_lyrics'):
                            item['item_status'] = 'Getting Lyrics'
                            if self.gui:
                                self.progress.emit(item, self.tr("Getting Lyrics"), 99)
                            extra_metadata = globals()[f"{item_service}_get_lyrics"](token, item_id, item_type, item_metadata, file_path)
                            if isinstance(extra_metadata, dict):
                                item_metadata.update(extra_metadata)

                        if config.get('raw_media_download'):
                            file_path += default_format
                        elif item_type == "track":
                            file_path += "." + config.get("track_file_format")
                        elif item_type == "podcast_episode":
                            file_path += "." + config.get("podcast_file_format")

                        os.rename(temp_file_path, file_path)
                        item['file_path'] = file_path

                        # Convert file format and embed metadata
                        if not config.get('raw_media_download'):
                            item['item_status'] = 'Converting'
                            if self.gui:
                                self.progress.emit(item, self.tr("Converting"), 99)

                            if config.get('use_custom_file_bitrate'):
                                bitrate = config.get("file_bitrate")

                            # Convert and embed metadata in individual steps
                            logger.debug("Running individual convert → embed → thumbnail steps")
                            convert_audio_format(file_path, bitrate, default_format)
                            embed_metadata(item, item_metadata)

                            if config.get('save_album_cover') or config.get('embed_cover'):
                                item['item_status'] = 'Setting Thumbnail'
                                if self.gui:
                                    self.progress.emit(item, self.tr("Setting Thumbnail"), 99)
                                set_music_thumbnail(file_path, item_metadata)

                            if os.path.splitext(file_path)[1] == '.mp3':
                                fix_mp3_metadata(file_path)
                        else:
                            if config.get('save_album_cover'):
                                item['item_status'] = 'Setting Thumbnail'
                                if self.gui:
                                    self.progress.emit(item, self.tr("Setting Thumbnail"), 99)
                                set_music_thumbnail(file_path, item_metadata)

                        # M3U
                        if config.get('create_m3u_file') and item.get('parent_category') == 'playlist':
                            item['item_status'] = 'Adding To M3U'
                            if self.gui:
                                self.progress.emit(item, self.tr("Adding To M3U"), 1)
                            add_to_m3u_file(item, item_metadata)

                    # Video Formatting
                    elif item_type in ('movie', 'episode'):
                        for file in video_files:
                            final_path = file['path'].replace('~', '')
                            os.rename(file['path'], final_path)
                            file['path'] = final_path

                        if not config.get("raw_media_download"):
                            item['item_status'] = 'Converting'
                            if self.gui:
                                self.progress.emit(item, self.tr("Converting"), 99)
                            if item_type == "episode":
                                output_format = config.get("show_file_format")
                            elif item_type == "movie":
                                output_format = config.get("movie_file_format")
                            convert_video_format(item, file_path, output_format, video_files, item_metadata)
                            item['file_path'] = file_path + '.' + output_format
                        else:
                            item['file_path'] = file_path + '.mp4'

                final_output_path = item.get('file_path', file_path)
                if item_type in ('track', 'podcast_episode') and not is_valid_audio_file(final_output_path):
                    if os.path.exists(final_output_path):
                        try:
                            os.remove(final_output_path)
                        except OSError:
                            pass
                    raise RuntimeError(f"Converted audio file '{final_output_path}' is corrupted or incomplete (< 50 KB)")

                item['item_status'] = 'Downloaded'
                logger.info("Item Successfully Downloaded")
                item['progress'] = 100
                log_download(item_id, item_service, item_type, final_output_path, parent_category=item.get('parent_category', 'playlist'))
                if self.gui:
                    self.progress.emit(item, self.tr("Downloaded"), 100)
                try:
                    config.set('total_downloaded_data', config.get('total_downloaded_data') + os.path.getsize(item['file_path']))
                    config.set('total_downloaded_items', config.get('total_downloaded_items') + 1)
                    config.save()
                except Exception:
                    pass
                wake_lock.release()
                time.sleep(get_random_download_delay())
                self.readd_item_to_download_queue(item)
                continue
            except UnavailableException as e:
                logger.warning(f"Item Unavailable: {str(e)}")
                if item['item_status'] != "Cancelled":
                    item['item_status'] = "Unavailable"
                    item['available'] = False
                    if self.gui:
                        self.progress.emit(item, self.tr("Unavailable"), 0)
                
                # Clean up any partial/temp files
                for cleanup_path in [temp_file_path, file_path]:
                    try:
                        if cleanup_path and os.path.exists(cleanup_path):
                            os.remove(cleanup_path)
                            logger.debug(f"[CLEANUP] Removed partial file: {cleanup_path}")
                    except OSError as cleanup_err:
                        logger.warning(f"[CLEANUP] Could not remove {cleanup_path}: {cleanup_err}")
                wake_lock.release()
                self.readd_item_to_download_queue(item)
                continue
            except Exception as e:
                logger.error(f"Unknown Exception: {str(e)}\nTraceback: {traceback.format_exc()}")
                if item_service == 'spotify':
                    try:
                        if not is_session_alive(token):
                            logger.info("Spotify session found dead after download exception, refreshing session...")
                            parsing_index = config.get('active_account_number')
                            spotify_re_init_session(account_pool[parsing_index])
                    except Exception as reinit_err:
                        logger.debug(f"Failed to auto-heal session in outer handler: {reinit_err}")
                if item['item_status'] != "Cancelled":
                    item['item_status'] = "Failed"
                    if self.gui:
                        self.progress.emit(item, self.tr("Failed"), 0)
                else:
                    if self.gui:
                        self.progress.emit(item, self.tr("Cancelled"), 0)

                wake_lock.release()
                time.sleep(get_random_download_delay())
                self.readd_item_to_download_queue(item)

                # Clean up any partial/temp files (each wrapped individually so one failure doesn't block others)
                for cleanup_path in [temp_file_path, file_path]:
                    try:
                        if cleanup_path and os.path.exists(cleanup_path):
                            os.remove(cleanup_path)
                            logger.debug(f"[CLEANUP] Removed partial file: {cleanup_path}")
                    except OSError as cleanup_err:
                        logger.warning(f"[CLEANUP] Could not remove {cleanup_path}: {cleanup_err}")
                try:
                    if isinstance(item.get('file_path'), str) and item['file_path'] and os.path.exists(item['file_path']):
                        if item['file_path'] != file_path:  # Don't double-delete
                            os.remove(item['file_path'])
                            logger.debug(f"[CLEANUP] Removed partial file: {item['file_path']}")
                except OSError as cleanup_err:
                    logger.warning(f"[CLEANUP] Could not remove {item.get('file_path')}: {cleanup_err}")
                continue


    def stop(self):
        logger.info('Stopping Download Worker')
        self.is_running = False
        # Ensure caffeinate is always killed when the worker stops
        wake_lock.release_all()
        self.thread.join()

