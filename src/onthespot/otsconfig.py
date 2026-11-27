import json
import os
import shutil
import sys
import uuid


def _legacy_config_dir():
    if os.name == "nt" and os.path.exists(os.environ.get("APPDATA", "")):
        base_dir = os.environ["APPDATA"]
    elif os.name == "nt" and os.path.exists(os.environ.get("LOCALAPPDATA", "")):
        base_dir = os.environ["LOCALAPPDATA"]
    elif os.path.exists(os.environ.get("XDG_CONFIG_HOME", "")):
        base_dir = os.environ["XDG_CONFIG_HOME"]
    else:
        base_dir = os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base_dir, "onthespot")


def _legacy_cache_dir():
    if os.name == "nt" and os.path.exists(os.environ.get("TEMP", "")):
        base_dir = os.environ["TEMP"]
    elif os.path.exists(os.environ.get("XDG_CACHE_HOME", "")):
        base_dir = os.environ["XDG_CACHE_HOME"]
    else:
        base_dir = os.path.join(os.path.expanduser("~"), ".cache")
    return os.path.join(base_dir, "onthespot")


def config_dir():
    if os.path.exists(os.environ.get("THEBETTERSPOTDIR", "")):
        return os.environ["THEBETTERSPOTDIR"]
    if os.path.exists(os.environ.get("ONTHESPOTDIR", "")):
        return os.environ["ONTHESPOTDIR"]
    elif os.name == "nt" and os.path.exists(os.environ.get("APPDATA", "")):
        base_dir = os.environ["APPDATA"]
    elif os.name == "nt" and os.path.exists(os.environ.get("LOCALAPPDATA", "")):
        base_dir = os.environ["LOCALAPPDATA"]
    elif os.path.exists(os.environ.get("XDG_CONFIG_HOME", "")):
        base_dir = os.environ["XDG_CONFIG_HOME"]
    else:
        base_dir = os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base_dir, "thebetterspot")


def cache_dir():
    if os.name == "nt" and os.path.exists(os.environ.get("TEMP", "")):
        base_dir = os.environ["TEMP"]
    elif os.path.exists(os.environ.get("XDG_CACHE_HOME", "")):
        base_dir = os.environ["XDG_CACHE_HOME"]
    else:
        base_dir = os.path.join(os.path.expanduser("~"), ".cache")
    return os.path.join(base_dir, "thebetterspot")


def _bootstrap_from_legacy_onthespot():
    """
    On first run of TheBetterSpot, non-destructively copy config, database,
    personal OAuth token, and cached sessions from ~/.config/onthespot and
    ~/.cache/onthespot so everything works out-of-the-box while leaving
    the original OnTheSpot directory 100% untouched.
    """
    target_cfg_dir = config_dir()
    target_cache_dir = cache_dir()
    legacy_cfg_dir = _legacy_config_dir()
    legacy_c_dir = _legacy_cache_dir()

    if target_cfg_dir == legacy_cfg_dir:
        return

    try:
        os.makedirs(target_cfg_dir, exist_ok=True)
        os.makedirs(target_cache_dir, exist_ok=True)

        # Copy config, DB, and personal token if not yet present in thebetterspot
        if os.path.isdir(legacy_cfg_dir):
            for fname in (
                "otsconfig.json",
                "onthespot.db",
                "onthespot.db-wal",
                "onthespot.db-shm",
                "spotify_personal_token.json",
            ):
                src = os.path.join(legacy_cfg_dir, fname)
                dst = os.path.join(target_cfg_dir, fname)
                if os.path.isfile(src) and not os.path.exists(dst):
                    shutil.copy2(src, dst)

        # Copy session files and playlist cache if not yet present
        if os.path.isdir(legacy_c_dir):
            src_sessions = os.path.join(legacy_c_dir, "sessions")
            dst_sessions = os.path.join(target_cache_dir, "sessions")
            if os.path.isdir(src_sessions) and not os.path.exists(dst_sessions):
                shutil.copytree(src_sessions, dst_sessions, dirs_exist_ok=True)

            for fname in os.listdir(legacy_c_dir):
                if fname.startswith("playlists_cache_") and fname.endswith(".json"):
                    src = os.path.join(legacy_c_dir, fname)
                    dst = os.path.join(target_cache_dir, fname)
                    if os.path.isfile(src) and not os.path.exists(dst):
                        shutil.copy2(src, dst)
    except Exception:
        pass


_bootstrap_from_legacy_onthespot()


class Config:
    def __init__(self, cfg_path=None):
        if cfg_path is None or not os.path.isfile(cfg_path):
            cfg_path = os.path.join(config_dir(), "otsconfig.json")
        self.__cfg_path = cfg_path
        self.ext_ = ".exe" if os.name == "nt" else ""
        self.session_uuid = str(uuid.uuid4())
        self.__template_data = {
            # System Variables
            "version": "v2.0.0-TBS",  # TheBetterSpot version
            "debug_mode": False,
            "language_index": 0,
            "total_downloaded_items": 0,
            "total_downloaded_data": 0,
            "m3u_format": "m3u",
            "use_double_digit_path_numbers": False,
            "ffmpeg_args": [],
            # Accounts
            "active_account_number": 0,
            "accounts": [
                {
                    "uuid": "public_bandcamp",
                    "service": "bandcamp",
                    "active": True,
                },
                {
                    "uuid": "public_deezer",
                    "service": "deezer",
                    "active": True,
                    "login": {
                        "arl": "public_deezer",
                    },
                },
                {
                    "uuid": "public_soundcloud",
                    "service": "soundcloud",
                    "active": True,
                    "login": {
                        "client_id": "null",
                        "app_version": "null",
                        "app_locale": "null",
                    },
                },
                {
                    "uuid": "public_youtube_music",
                    "service": "youtube_music",
                    "active": True,
                },
                {
                    "uuid": "public_crunchyroll",
                    "service": "crunchyroll",
                    "active": True,
                },
            ],
            # Web UI Settings
            "use_webui_login": False,
            "webui_username": "",
            "webui_password": "",
            # General Settings
            "language": "en_US",
            "theme": "background-color: #282828; color: white;",
            "explicit_label": "🅴",
            "download_copy_btn": False,
            "download_open_btn": True,
            "download_locate_btn": True,
            "download_delete_btn": False,
            "show_search_thumbnails": True,
            "show_download_thumbnails": False,
            "thumbnail_size": 60,
            "max_search_results": 10,
            "disable_download_popups": False,
            "windows_10_explorer_thumbnails": False,
            "mirror_spotify_playback": False,
            "close_to_tray": False,
            "check_for_updates": False,
            "illegal_character_replacement": "-",
            "raw_media_download": False,
            "rotate_active_account_number": False,
            "download_delay": 3,
            "download_chunk_size": 65536,
            "maximum_queue_workers": 1,
            "maximum_download_workers": 1,
            "enable_retry_worker": False,
            "retry_worker_delay": 10,
            "api_retry_max_attempts": 3,
            "api_retry_base_delay": 2,
            "api_retry_max_delay": 60,
            "api_request_delay": 0.15,
            "skip_known_unavailable_tracks": True,
            # Spotify Web API Override Credentials
            "spotify_webapi_override_client_id": "",
            "spotify_webapi_override_client_secret": "",
            # API Call Reduction - Metadata Fetching Options
            "cache_metadata_in_queue": True,
            "fetch_genre_metadata": True,
            "fetch_extended_album_metadata": True,
            "fetch_audio_features": False,  # Disabled by default: endpoint deprecated by Spotify (403)
            "fetch_track_credits": False,   # Disabled by default to reduce spclient fingerprint
            # Search Settings
            "enable_search_tracks": True,
            "enable_search_albums": True,
            "enable_search_playlists": True,
            "enable_search_artists": True,
            "enable_search_episodes": True,
            "enable_search_podcasts": True,
            "enable_search_audiobooks": True,
            "f_search_tracks": False,
            "f_search_albums": False,
            "f_search_artists": False,
            "f_search_playlists": False,
            # Download Queue Filter Settings
            "download_queue_show_waiting": True,
            "download_queue_show_failed": True,
            "download_queue_show_cancelled": True,
            "download_queue_show_unavailable": True,
            "download_queue_show_completed": True,
            # Audio Download Settings
            "audio_download_path": os.path.join(
                os.path.expanduser("~"), "Music", "OnTheSpot"
            ),
            "track_file_format": "mp3",
            "track_path_formatter": "Tracks"
            + os.path.sep
            + "{album_artist}"
            + os.path.sep
            + "[{year}] {album}"
            + os.path.sep
            + "{track_number}. {name}",
            "podcast_file_format": "mp3",
            "podcast_path_formatter": "Episodes"
            + os.path.sep
            + "{album}"
            + os.path.sep
            + "{name}",
            "use_playlist_path": False,
            "playlist_path_formatter": "Playlists"
            + os.path.sep
            + "{playlist_name} by {playlist_owner}"
            + os.path.sep
            + "{playlist_number}. {name} - {artist}",
            "create_m3u_file": False,
            "m3u_path_formatter": "M3U"
            + os.path.sep
            + "{playlist_name}",
            "extinf_separator": "; ",
            "extinf_label": "{playlist_number}. {artist} - {name}",
            "save_album_cover": False,
            "album_cover_format": "png",
            "file_bitrate": "320k",
            "file_hertz": 44100,
            "use_custom_file_bitrate": True,
            "download_lyrics": False,
            "only_download_synced_lyrics": False,
            "only_download_plain_lyrics": False,
            "save_lrc_file": False,
            "translate_file_path": False,
            # Audio Metadata Settings
            "metadata_separator": "; ",
            "overwrite_existing_metadata": False,
            "embed_branding": False,
            "embed_cover": True,
            "embed_artist": True,
            "embed_album": True,
            "embed_albumartist": True,
            "embed_name": True,
            "embed_year": True,
            "embed_discnumber": True,
            "embed_tracknumber": True,
            "embed_genre": True,
            "embed_performers": True,
            "embed_producers": True,
            "embed_writers": True,
            "embed_label": True,
            "embed_copyright": True,
            "embed_description": True,
            "embed_language": True,
            "embed_isrc": True,
            "embed_length": True,
            "embed_url": True,
            "embed_key": True,
            "embed_bpm": True,
            "embed_compilation": True,
            "embed_lyrics": False,
            "embed_explicit": False,
            "embed_upc": False,
            "embed_service_id": False,
            "embed_timesignature": False,
            "embed_acousticness": False,
            "embed_danceability": False,
            "embed_energy": False,
            "embed_instrumentalness": False,
            "embed_liveness": False,
            "embed_loudness": False,
            "embed_speechiness": False,
            "embed_valence": False,
            # Video Download Settings
            "video_download_path": os.path.join(
                os.path.expanduser("~"), "Videos", "OnTheSpot"
            ),
            "movie_file_format": "mkv",
            "movie_path_formatter": "Movies"
            + os.path.sep
            + "{name} ({release_year})",
            "show_file_format": "mkv",
            "show_path_formatter": "Shows"
            + os.path.sep
            + "{show_name}"
            + os.path.sep
            + "Season {season_number}"
            + os.path.sep
            + "{episode_number}. {name}",
            "preferred_video_resolution": 1080,
            "download_subtitles": False,
            "download_chapters": False,
            "preferred_audio_language": "en-US",
            "preferred_subtitle_language": "en-US",
            "download_all_available_audio": False,
            "download_all_available_subtitles": False,
        }
        # Load Config
        if os.path.isfile(self.__cfg_path):
            with open(cfg_path, "r", encoding="utf-8") as cf:
                self.__config = json.load(cf)
        else:
            try:
                os.makedirs(os.path.dirname(self.__cfg_path), exist_ok=True)
            except (FileNotFoundError, PermissionError):
                fallback_path = os.path.abspath(
                    os.path.join(os.path.expanduser("~"), ".config", "otsconfig.json")
                )
                self.__cfg_path = fallback_path
                os.makedirs(os.path.dirname(self.__cfg_path), exist_ok=True)
            with open(self.__cfg_path, "w", encoding="utf-8") as cf:
                cf.write(json.dumps(self.__template_data, indent=4))
            self.__config = self.__template_data.copy()

        # Make Download Dirs
        try:
            os.makedirs(self.get("audio_download_path"), exist_ok=True)
            os.makedirs(self.get("video_download_path"), exist_ok=True)
        except (FileNotFoundError, PermissionError):
            self.set(
                "audio_download_path", self.__template_data.get("audio_download_path")
            )
            self.set(
                "video_download_path", self.__template_data.get("video_download_path")
            )
            os.makedirs(self.get("audio_download_path"), exist_ok=True)
            os.makedirs(self.get("video_download_path"), exist_ok=True)

        # Set FFMPEG Path
        self.app_root = os.path.dirname(os.path.realpath(__file__))
        meipass_root = getattr(sys, "_MEIPASS", self.app_root)
        ffmpeg_path = ""
        ffmpeg_path_candidates = [
            os.environ.get("FFMPEG_PATH", ""),
            os.path.join(self.app_root, "bin", "ffmpeg", "ffmpeg" + self.ext_),
            os.path.join(meipass_root, "onthespot", "bin", "ffmpeg", "ffmpeg" + self.ext_),
            os.path.join(meipass_root, "bin", "ffmpeg", "ffmpeg" + self.ext_),
            os.path.join(os.path.dirname(sys.executable), "ffmpeg" + self.ext_),
            os.path.join(os.path.dirname(os.path.dirname(self.app_root)), "dist", "ffmpeg" + self.ext_),
            shutil.which("ffmpeg") or "",
            "/usr/local/bin/ffmpeg",
            "/opt/homebrew/bin/ffmpeg",
            "/usr/bin/ffmpeg",
        ]
        for path in ffmpeg_path_candidates:
            if path and os.path.isfile(path):
                ffmpeg_path = path
                break
        self.set("_ffmpeg_bin_path", ffmpeg_path)
        self.set(
            "_log_file",
            os.path.join(cache_dir(), "logs", self.session_uuid, "thebetterspot.log"),
        )
        self.set("_cache_dir", cache_dir())
        try:
            os.makedirs(os.path.dirname(self.get("_log_file")), exist_ok=True)
        except (FileNotFoundError, PermissionError):
            fallback_logdir = os.path.abspath(
                os.path.join(".logs", self.session_uuid, "thebetterspot.log")
            )
            self.set("_log_file", fallback_logdir)
            os.makedirs(os.path.dirname(self.get("_log_file")), exist_ok=True)

    def get(self, key, default=None):
        if key in self.__config:
            return self.__config[key]
        elif key in self.__template_data:
            return self.__template_data[key]
        else:
            return default

    def set(self, key, value):
        if type(value) in [list, dict]:
            self.__config[key] = value.copy()
        else:
            self.__config[key] = value
        return value

    def save(self):
        os.makedirs(os.path.dirname(self.__cfg_path), exist_ok=True)
        for key in list(set(self.__template_data).difference(set(self.__config))):
            if not key.startswith("_"):
                self.set(key, self.__template_data[key])
        tmp_path = self.__cfg_path + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as cf:
            cf.write(json.dumps(self.__config, indent=4))
        os.replace(tmp_path, self.__cfg_path)

    def reset(self):
        with open(self.__cfg_path, "w", encoding="utf-8") as cf:
            cf.write(json.dumps(self.__template_data, indent=4))
        self.__config = self.__template_data.copy()

    def migration(self):
        if isinstance(self.get("file_hertz"), str):
            try:
                self.set("file_hertz", int(self.get("file_hertz")))
            except ValueError:
                self.set("file_hertz", 44100)

        if self.get("theme") == "dark":
            self.set("theme", "background-color: #282828; color: white;")
        elif self.get("theme") == "light":
            self.set("theme", "background-color: white; color: black;")

        # Language
        lang_idx = self.get("language_index", 0)
        lang_map = {0: "en_US", 1: "de_DE", 2: "ja_JP", 3: "pt_PT"}
        self.set("language", lang_map.get(lang_idx, "en_US"))
        self.save()


config = Config()
