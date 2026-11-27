import os
import shutil
import threading
import time
import traceback
from urllib3.exceptions import MaxRetryError, NewConnectionError
from PyQt6 import uic, QtGui
from PyQt6.QtCore import QThread, QDir, Qt, pyqtSignal, QObject, QTimer, QUrl
from PyQt6.QtGui import QIcon, QColor, QDesktopServices
from PyQt6.QtWidgets import QApplication, QMainWindow, QHeaderView, QLabel, QPushButton, QProgressBar, QTableWidgetItem, QFileDialog, QRadioButton, QHBoxLayout, QWidget, QColorDialog, QCheckBox, QVBoxLayout, QGroupBox, QLineEdit, QTableWidget, QMessageBox, QSystemTrayIcon
from ..accounts import get_account_token, FillAccountPool
from ..api.apple_music import apple_music_add_account, apple_music_get_track_metadata
from ..api.bandcamp import bandcamp_add_account, bandcamp_get_track_metadata
from ..api.deezer import deezer_add_account, deezer_get_track_metadata
from ..api.qobuz import qobuz_add_account, qobuz_get_track_metadata
from ..api.soundcloud import soundcloud_add_account, soundcloud_get_token, soundcloud_get_track_metadata
from ..api.spotify import MirrorSpotifyPlayback, spotify_get_token, spotify_get_track_metadata, spotify_get_podcast_episode_metadata, spotify_new_session, spotify_get_user_playlists, spotify_get_liked_songs, spotify_get_personal_token_info, spotify_start_oauth_flow
from ..api.tidal import tidal_add_account_pt1, tidal_add_account_pt2, tidal_get_track_metadata
from ..api.youtube_music import youtube_music_add_account, youtube_music_get_track_metadata
from ..api.generic import generic_add_account, generic_get_track_metadata, generic_list_extractors
from ..api.crunchyroll import crunchyroll_add_account, crunchyroll_get_episode_metadata
from ..downloader import DownloadWorker, RetryWorker
from ..otsconfig import config, cache_dir
from ..runtimedata import account_pool, download_queue, download_queue_lock, get_init_tray, parsing, parsing_lock, pending, pending_lock, get_logger, temp_download_path
from ..db import (
    get_playlist_download_progress,
    get_playlist_detailed_progress,
    get_all_playlists_download_progress,
    get_all_playlists_detailed_progress,
    get_playlist_snapshot_id,
    cache_playlist_tracks,
    get_cached_playlist_track_count,
    mark_track_unavailable,
    unmark_track_unavailable,
    clear_unavailable_tracks,
    get_unavailable_tracks,
    is_downloaded,
    is_track_unavailable,
)
from .dl_progressbtn import DownloadActionsButtons
from .settings import load_config, save_config
from .thumb_listitem import LabelWithThumb
from ..utils import is_latest_release, open_item, format_bytes, conv_list_format
from ..search import get_search_results

logger = get_logger('gui.main_ui')

def is_permanent_failure(exception):
    """Check if exception represents a permanent failure (don't retry)"""
    error_str = str(exception)
    if "not found" in error_str.lower() or "404" in error_str:
        return True
    if "Item ID is None" in error_str:
        return True
    if "UnavailableException" in type(exception).__name__ or "unavailable" in error_str.lower():
        return True
    if "cannot get alternative track" in error_str.lower():
        return True
    return False


def create_failed_metadata(item, error_msg):
    """Create minimal metadata for items that failed metadata fetch"""
    return {
        'title': f"[UNAVAILABLE] {item.get('item_id', 'Unknown')}",
        'artists': 'Unavailable / Removed from Catalog',
        'album_name': error_msg[:100],
        'show_name': 'Unavailable',
        'image_url': None,
        'is_playable': False,
        'explicit': False,
        'release_year': '',
        'track_number': 0,
        'disc_number': 0,
        'total_tracks': 0,
        'total_discs': 0,
        'genre': '',
        'label': '',
        'isrc': '',
        'album_artists': '',
        'album_type': 'unknown',
        'item_id': item.get('item_id', ''),
        'item_url': '',
    }


class QueueWorker(QObject):
    add_item_to_download_list = pyqtSignal(dict, dict)
    error = pyqtSignal(str)

    def __init__(self):
        super().__init__()
        self.is_running = True
        self.thread = threading.Thread(target=self.run, daemon=True)


    def start(self):
        self.thread.start()


    def run(self):
        while self.is_running:
            if pending:
                try:
                    with pending_lock:
                        priority_keys = [k for k, v in pending.items() if v.get('priority')]
                        local_id = priority_keys[0] if priority_keys else next(iter(pending))
                        item = pending.pop(local_id)
                    token = get_account_token(item['item_service'])
                    item_metadata = globals()[f"{item['item_service']}_get_{item['item_type']}_metadata"](token, item['item_id'])
                    if item_metadata:
                        self.add_item_to_download_list.emit(item, item_metadata)
                        if config.get('show_download_thumbnails'):
                            time.sleep(0.15)
                        else:
                            time.sleep(0.03)
                    continue
                except Exception as e:
                    error_msg = f"Unknown Exception for {item}: {str(e)}"
                    logger.error(f"{error_msg}\nTraceback: {traceback.format_exc()}")

                    if is_permanent_failure(e):
                        logger.warning(f"Permanent failure detected for {item['item_id']}, separating as Unavailable.")
                        mark_track_unavailable(
                            item.get('item_id'),
                            item.get('item_service', 'spotify'),
                            reason=str(e)
                        )
                        failed_metadata = create_failed_metadata(item, str(e))
                        self.add_item_to_download_list.emit(item, failed_metadata)
                    else:
                        retry_count = item.get('_retry_count', 0)
                        max_retries = 3
                        
                        if retry_count < max_retries:
                            item['_retry_count'] = retry_count + 1
                            delay = min(2 ** retry_count * 2, 30)
                            logger.info(f"Transient failure for {item['item_id']}, retrying in {delay}s ({retry_count + 1}/{max_retries})")
                            time.sleep(delay)
                            with pending_lock:
                                pending[local_id] = item
                        else:
                            logger.warning(f"Transient failure for {item['item_id']} exhausted {max_retries} retries, marking as Failed.")
                            failed_metadata = create_failed_metadata(item, str(e))
                            self.add_item_to_download_list.emit(item, failed_metadata)
                    continue
            else:
                time.sleep(0.05)


    def stop(self):
        logger.info('Stopping Queue Worker')
        self.is_running = False
        self.thread.join()

class IntegrityCheckWorker(QThread):
    finished_check = pyqtSignal(int, int)  # (healed, removed)

    def run(self):
        from ..db import get_db, log_download
        import os
        healed = 0
        removed = 0
        orphans_deleted = 0
        logger = get_logger("gui")
        
        try:
            from ..otsconfig import config
            download_root = config.get('audio_download_path', os.path.expanduser('~/Music/OnTheSpot'))

            # Safety check to prevent sweeping the entire system
            if download_root in ('/', '/Users', '/System', '/Library', '/Applications', os.path.expanduser('~')):
                logger.error("Download root is too generic/dangerous. Aborting integrity check.")
                self.finished_check.emit(-1, -1)
                return

            # ── Step 1: Build a full-disk index of all audio files ──
            # IMPORTANT: Only scan file types that are logged in download_history.
            # .lrc lyric files are NOT tracked in DB — including them would flag
            # every lyric file as an "orphan" and move them out of playlist folders.
            audio_exts = {'.mp3', '.ogg', '.flac', '.m4a', '.opus', '.wav', '.aac'}
            disk_files = set()
            file_index = {}  # basename (no ext) → absolute file path
            if os.path.isdir(download_root):
                for root, dirs, files in os.walk(download_root):
                    for f in files:
                        ext = os.path.splitext(f)[1].lower()
                        if ext in audio_exts and not f.startswith('~') and not f.endswith('.tmp'):
                            full_path = os.path.join(root, f)
                            disk_files.add(full_path)
                            basename = os.path.splitext(f)[0]
                            if basename not in file_index:
                                file_index[basename] = full_path

            # ── Step 2: Iterate DB entries, heal or delete stale DB records ──
            conn = get_db()
            cursor = conn.cursor()
            cursor.execute('SELECT item_id, service, item_type, file_path FROM download_history')
            rows = cursor.fetchall()
            db_files = set()
            from ..db import is_valid_audio_file
            for item_id, service, item_type, file_path in rows:
                if file_path and is_valid_audio_file(file_path):
                    db_files.add(file_path)
                    # Path is valid – nothing to do
                    continue

                if file_path and os.path.exists(file_path) and not is_valid_audio_file(file_path):
                    # Corrupt or stub file on disk (< 50 KB) — purge it
                    logger.info(f"[INTEGRITY CORRUPT] '{item_id}' stub/corrupt file removed: {file_path}")
                    try:
                        os.remove(file_path)
                    except OSError:
                        pass
                    cursor.execute('DELETE FROM download_history WHERE item_id = ? AND file_path = ?', (item_id, file_path))
                    removed += 1
                    continue

                # Path is stale. Look for the file by basename.
                basename = os.path.splitext(os.path.basename(file_path or ''))[0]
                found_at = file_index.get(basename)

                if found_at and is_valid_audio_file(found_at):
                    # File exists somewhere else – update DB path
                    logger.info(f"[INTEGRITY HEAL] '{item_id}' → {found_at}")
                    log_download(item_id, service, item_type, found_at)
                    # Delete the old stale row
                    cursor.execute('DELETE FROM download_history WHERE item_id = ? AND file_path = ?', (item_id, file_path))
                    db_files.discard(file_path)
                    db_files.add(found_at)
                    healed += 1
                else:
                    # Truly missing from disk → remove from DB
                    logger.info(f"[INTEGRITY REMOVE] '{item_id}' missing from disk, removing")
                    cursor.execute('DELETE FROM download_history WHERE item_id = ? AND file_path = ?', (item_id, file_path))
                    removed += 1

            # ── Step 3: Adopt and protect unindexed files on disk (never delete valid audio!) ──
            unindexed = disk_files - db_files
            indexed_count = 0

            # Query untracked tracks from playlists to match up filenames
            cursor.execute('''
                SELECT pt.track_id, pt.service, pt.playlist_id
                FROM playlist_tracks pt
                LEFT JOIN download_history dh ON pt.track_id = dh.item_id
                WHERE dh.item_id IS NULL
            ''')
            untracked_rows = cursor.fetchall()

            import hashlib
            for fpath in unindexed:
                if not is_valid_audio_file(fpath):
                    # Only remove actual corrupt/stub files (< 50 KB)
                    try:
                        os.remove(fpath)
                        logger.info(f"[INTEGRITY CORRUPT] Purged corrupt/stub file: {fpath}")
                    except OSError:
                        pass
                    continue

                stem = os.path.splitext(os.path.basename(fpath))[0].lower()
                matched_tid = None
                srv = 'spotify'

                for tid, s_service, pid in untracked_rows:
                    if tid.lower() in stem:
                        matched_tid = tid
                        srv = s_service
                        break

                if not matched_tid:
                    matched_tid = "local_" + hashlib.md5(stem.encode('utf-8', errors='ignore')).hexdigest()[:16]

                cursor.execute('''
                    INSERT OR REPLACE INTO download_history (item_id, service, item_type, file_path, parent_category)
                    VALUES (?, ?, ?, ?, ?)
                ''', (matched_tid, srv, 'track', fpath, 'playlist'))
                logger.info(f"[INTEGRITY INDEX] Adopted existing audio file into DB: '{os.path.basename(fpath)}' as {matched_tid}")
                indexed_count += 1
                db_files.add(fpath)

            conn.commit()

            # ── Step 4: Verify M3U Library ──
            from ..db import verify_m3u_library
            verify_m3u_library()
            
        except Exception as e:
            logger.error(f"Integrity check failed: {e}")
            self.finished_check.emit(-1, -1)
            return

        self.finished_check.emit(healed + indexed_count, removed)


class PlaylistFetchWorker(QThread):
    """Background worker to fetch Spotify playlists without freezing the UI."""
    finished = pyqtSignal(list)   # list of playlist dicts
    error = pyqtSignal(str)       # error message string

    def __init__(self, token, refresh_cache=False, cache_only=False):
        super().__init__()
        self.token = token
        self.refresh_cache = refresh_cache
        self.cache_only = cache_only

    def run(self):
        try:
            playlists = spotify_get_user_playlists(
                self.token,
                refresh_cache=self.refresh_cache,
                cache_only=self.cache_only
            )
            self.finished.emit(playlists if playlists else [])
        except Exception as e:
            error_str = str(e)
            logger.error(f"PlaylistFetchWorker failed: {error_str}\nTraceback: {traceback.format_exc()}")
            if "429" in error_str or "Max retries" in error_str:
                self.error.emit("Spotify is rate-limiting requests right now. Please wait a minute and click Refresh Playlists again.")
            elif "401" in error_str:
                self.error.emit("Authentication failed. Your session may have expired — try restarting the app.")
            else:
                self.error.emit(f"Failed to fetch playlists. See logs for details.")


class SearchWorker(QThread):
    """Background worker to perform search without freezing the UI."""
    finished = pyqtSignal(object)  # list of results, None, True, or False
    error = pyqtSignal(str)

    def __init__(self, search_term, content_types, filter_tracks, filter_albums, filter_artists, filter_playlists):
        super().__init__()
        self.search_term = search_term
        self.content_types = content_types
        self.filter_tracks = filter_tracks
        self.filter_albums = filter_albums
        self.filter_artists = filter_artists
        self.filter_playlists = filter_playlists

    def run(self):
        try:
            results = get_search_results(
                self.search_term,
                self.content_types,
                filter_tracks=self.filter_tracks,
                filter_albums=self.filter_albums,
                filter_artists=self.filter_artists,
                filter_playlists=self.filter_playlists
            )
            self.finished.emit(results)
        except Exception as e:
            error_str = str(e)
            logger.error(f"SearchWorker failed: {error_str}\nTraceback: {traceback.format_exc()}")
            if "429" in error_str or "Max retries" in error_str:
                self.error.emit("Service is rate-limiting requests. Please wait a moment and try again.")
            else:
                self.error.emit(f"Search failed: {error_str}")


class PlaylistSyncWorker(QObject):
    progress = pyqtSignal(str, int, int, int)  # playlist_id, downloaded, unavailable, total_tracks
    unavailable_updated = pyqtSignal()
    
    def __init__(self):
        super().__init__()
        self.is_running = True
        self.queue = []
        self.thread = threading.Thread(target=self.run, daemon=True)
        
    def add_to_queue(self, playlist_id, force_refresh=False, snapshot_id=""):
        self.queue = [q for q in self.queue if q[0] != playlist_id]
        self.queue.append((playlist_id, force_refresh, snapshot_id or ""))
            
    def start(self):
        self.thread.start()
        
    def run(self):
        from ..api.spotify import (
            BASE_URL,
            spotify_get_auth_header,
            spotify_get_user_market,
            spotify_verify_track_playable_via_librespot,
        )
        from ..utils import make_call
        
        while self.is_running:
            if self.queue:
                item_tuple = self.queue.pop(0)
                playlist_id = item_tuple[0]
                force_refresh = item_tuple[1] if len(item_tuple) > 1 else False
                snapshot_id = item_tuple[2] if len(item_tuple) > 2 else ""

                total_cached = get_cached_playlist_track_count(playlist_id)
                cached_snapshot = get_playlist_snapshot_id(playlist_id)
                snapshot_changed = bool(snapshot_id and cached_snapshot and snapshot_id != cached_snapshot)

                auth_header = spotify_get_auth_header(user_context=True)
                if auth_header and (total_cached == 0 or force_refresh or snapshot_changed):
                    track_ids = []
                    offset = 0
                    limit = 100
                    complete_fetch = True
                    new_unavailable_found = False
                    token = None
                    try:
                        token = get_account_token('spotify')
                    except Exception:
                        pass
                    market_code = spotify_get_user_market(token) or "RO"
                    try:
                        while True:
                            url = (
                                f'{BASE_URL}/playlists/{playlist_id}/tracks'
                                f'?additional_types=track%2Cepisode&offset={offset}&limit={limit}'
                                f'&market={market_code}'
                                f'&fields=items(is_local,track(id,name,is_playable,restrictions,linked_from,artists(name),album(name))),total'
                            )
                            resp = make_call(url, headers=auth_header, skip_cache=True, max_retry_after=60)
                            if not resp or 'items' not in resp:
                                complete_fetch = False
                                break
                            for item in resp['items']:
                                if not item or item.get('is_local'):
                                    continue
                                trk = item.get('track')
                                if not trk or not isinstance(trk, dict):
                                    continue
                                playable_id = trk.get('id')
                                canonical_id = (trk.get('linked_from') or {}).get('id') or playable_id
                                if not canonical_id:
                                    continue
                                track_ids.append(canonical_id)

                                # Separate greyed-out/unplayable songs with zero false positives
                                if trk.get('is_playable') is False and not is_downloaded(canonical_id) and not is_track_unavailable(canonical_id):
                                    if not spotify_verify_track_playable_via_librespot(token, playable_id or canonical_id):
                                        t_title = trk.get('name', '')
                                        t_artists = conv_list_format([a.get('name', '') for a in (trk.get('artists') or []) if a and a.get('name')])
                                        t_album = (trk.get('album') or {}).get('name', '')
                                        reason_code = (trk.get('restrictions') or {}).get('reason', 'delisted')
                                        if mark_track_unavailable(
                                            canonical_id,
                                            'spotify',
                                            title=t_title,
                                            artists=t_artists,
                                            album=t_album,
                                            reason=f"Greyed out on Spotify (restriction: {reason_code})"
                                        ):
                                            new_unavailable_found = True

                            if resp.get('total', 0) <= offset + limit:
                                break
                            offset += limit
                            time.sleep(0.08)
                        
                        if complete_fetch and track_ids:
                            cache_playlist_tracks(playlist_id, track_ids, 'spotify', snapshot_id=snapshot_id)
                            try:
                                from ..db import rebuild_playlist_m3u
                                rebuild_playlist_m3u(playlist_id)
                            except Exception as m3u_err:
                                logger.warning(f"[PLAYLIST SYNC] M3U rebuild failed: {m3u_err}")
                        if new_unavailable_found:
                            self.unavailable_updated.emit()
                    except Exception as e:
                        logger.error(f"Failed to background sync playlist {playlist_id}: {e}")
                
                dl, unavail, total = get_playlist_detailed_progress(playlist_id)
                self.progress.emit(playlist_id, dl, unavail, total)
                time.sleep(0.01)
            else:
                time.sleep(0.5)
                
    def stop(self):
        self.is_running = False
        self.thread.join()


class MainWindow(QMainWindow):
    def closeEvent(self, event):
        if config.get('close_to_tray') and get_init_tray():
            event.ignore()
            self.hide()


    def __init__(self, _dialog, start_url='', parsingworker=None):
        super(MainWindow, self).__init__()
        self.path = os.path.dirname(os.path.realpath(__file__))
        self.icon_cache = {}
        QApplication.setStyle("fusion")
        uic.loadUi(os.path.join(self.path, "qtui", "main.ui"), self)
        self.setWindowTitle("TheBetterSpot")
        self.setWindowIcon(self.get_icon('onthespot'))
        self.centralwidget.setStyleSheet(config.get('theme'))

        # ── Premium Visual Polish ──
        self._apply_premium_stylesheet()

        self.start_url = start_url
        logger.info(f"Initialising main window, logging session : {config.session_uuid}")

        # Fill the value from configs
        logger.info("Loading configurations..")
        load_config(self)

        # Setup spotify web api oauth override controls
        self.setup_spotify_oauth_override()
        # Setup metadata toggle controls
        self.setup_metadata_toggles()

        self.__splash_dialog = _dialog
        
        # UI mapping for background sync updates
        self.playlist_ui_map = {}

        # ── Status Bar (non-intrusive messages) ──
        self._status_label = QLabel("")
        self._status_label.setStyleSheet("""
            QLabel {
                color: #aaa;
                font-size: 11px;
                padding: 2px 8px;
            }
        """)
        self._status_label.setFixedHeight(22)
        self.statusBar().addPermanentWidget(self._status_label, 1)
        self.statusBar().setStyleSheet("QStatusBar { border-top: 1px solid #333; }")
        self._status_timer = QTimer(self)
        self._status_timer.setSingleShot(True)
        self._status_timer.timeout.connect(lambda: self._status_label.setText(""))

        # Debounce timer for update_table_visibility
        self._visibility_update_timer = QTimer(self)
        self._visibility_update_timer.setSingleShot(True)
        self._visibility_update_timer.timeout.connect(self.update_table_visibility)

        # ── Live Download Stats ──
        self._stats_label = QLabel("")
        self._stats_label.setStyleSheet("""
            QLabel {
                color: #ccc;
                font-size: 11px;
                font-weight: bold;
                padding: 2px 12px;
            }
        """)
        self.statusBar().addPermanentWidget(self._stats_label, 0)
        self._stats_timer = QTimer(self)
        self._stats_timer.timeout.connect(self._update_live_stats)
        self._stats_timer.start(1000)

        # Start/create session builder and queue processor
        fillaccountpool = FillAccountPool(gui=True)
        fillaccountpool.finished.connect(self.session_load_done)
        fillaccountpool.progress.connect(self.show_popup_dialog)
        fillaccountpool.start()

        if parsingworker:
            parsingworker.error.connect(self.show_popup_dialog, Qt.ConnectionType.QueuedConnection)
            if hasattr(parsingworker, 'playlist_synced'):
                parsingworker.playlist_synced.connect(self._on_playlist_parsed_synced, Qt.ConnectionType.QueuedConnection)

        for i in range(config.get('maximum_queue_workers')):
            queueworker = QueueWorker()
            queueworker.add_item_to_download_list.connect(self.add_item_to_download_list)
            queueworker.error.connect(self.show_popup_dialog, Qt.ConnectionType.QueuedConnection)
            queueworker.start()

        for i in range(config.get('maximum_download_workers')):
            downloadworker = DownloadWorker(gui=True)
            downloadworker.progress.connect(self.update_item_in_download_list)
            downloadworker.error.connect(self.show_popup_dialog, Qt.ConnectionType.QueuedConnection)
            downloadworker.start()

        if config.get('enable_retry_worker'):
            retryworker = RetryWorker(gui=True)
            retryworker.retry_item.connect(self.__on_retry_item, Qt.ConnectionType.QueuedConnection)
            retryworker.start()

        self.mirrorplayback = MirrorSpotifyPlayback()
        if config.get('mirror_spotify_playback'):
            self.mirrorplayback.start()
            
        self.playlist_sync_worker = PlaylistSyncWorker()
        self.playlist_sync_worker.progress.connect(self.update_playlist_progress_ui)
        self.playlist_sync_worker.unavailable_updated.connect(self.fill_unavailable_table)
        self.playlist_sync_worker.start()

        # Bind button click
        self.bind_button_inputs()

        # Setup Playlists tab & Unavailable Tracks tab
        self.setup_playlists_tab()
        self.setup_unavailable_tab()

        # Setup Safe Mode settings
        self.setup_safe_mode_settings()
        self.setup_profile_migration_ui()

        # Set the table header properties
        self.set_table_props()
        logger.info("Main window init completed !")

    def _on_playlist_parsed_synced(self, playlist_id):
        """Refresh a single playlist's progress UI and unavailable tracks table after parsing completes."""
        dl, unavail, total = get_playlist_detailed_progress(playlist_id)
        self.update_playlist_progress_ui(playlist_id, dl, unavail, total)
        self.fill_unavailable_table()

    def _apply_premium_stylesheet(self):
        """Apply premium visual polish to the entire app"""
        premium_css = """
            /* ── Progress Bars ── */
            QProgressBar {
                border: 1px solid #444;
                border-radius: 5px;
                text-align: center;
                background-color: #2a2a2a;
                color: #ddd;
                font-size: 11px;
                font-weight: bold;
                min-height: 22px;
            }
            QProgressBar::chunk {
                border-radius: 4px;
                background: qlineargradient(x1:0, y1:0, x2:1, y2:0,
                    stop:0 #1a8fc4, stop:1 #2596BE);
            }

            /* ── Tables ── */
            QTableWidget {
                alternate-background-color: rgba(255, 255, 255, 0.02);
                gridline-color: rgba(255, 255, 255, 0.05);
                selection-background-color: rgba(37, 150, 190, 0.3);
            }
            QTableWidget::item {
                padding: 2px 4px;
            }
            QHeaderView::section {
                padding: 4px 6px;
                border: none;
                border-bottom: 2px solid #444;
                font-weight: bold;
            }

            /* ── Buttons ── */
            QPushButton {
                border-radius: 4px;
                padding: 4px 8px;
                min-height: 24px;
            }
            QPushButton:hover {
                background-color: rgba(255, 255, 255, 0.08);
            }
            QPushButton:pressed {
                background-color: rgba(255, 255, 255, 0.15);
            }

            /* ── Tab Bar ── */
            QTabBar::tab {
                padding: 6px 16px;
                border-bottom: 2px solid transparent;
            }
            QTabBar::tab:selected {
                border-bottom: 2px solid #2596BE;
                color: #2596BE;
            }
            QTabBar::tab:hover:!selected {
                border-bottom: 2px solid rgba(37, 150, 190, 0.4);
            }

            /* ── Scroll Bars ── */
            QScrollBar:vertical {
                width: 8px;
                background: transparent;
            }
            QScrollBar::handle:vertical {
                background: rgba(255, 255, 255, 0.15);
                border-radius: 4px;
                min-height: 30px;
            }
            QScrollBar::handle:vertical:hover {
                background: rgba(255, 255, 255, 0.25);
            }
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
                height: 0px;
            }

            /* ── Checkboxes ── */
            QCheckBox::indicator {
                width: 16px;
                height: 16px;
                border-radius: 3px;
            }

            /* ── Group Boxes ── */
            QGroupBox {
                border: 1px solid #444;
                border-radius: 6px;
                margin-top: 8px;
                padding-top: 12px;
            }
            QGroupBox::title {
                subcontrol-origin: margin;
                padding: 0 6px;
            }

            /* ── Line Edits ── */
            QLineEdit {
                border: 1px solid #444;
                border-radius: 4px;
                padding: 4px 8px;
            }
            QLineEdit:focus {
                border: 1px solid #2596BE;
            }

            /* ── Spin Boxes ── */
            QSpinBox {
                border: 1px solid #444;
                border-radius: 4px;
                padding: 2px 6px;
            }
            QSpinBox:focus {
                border: 1px solid #2596BE;
            }
        """
        self.centralwidget.setStyleSheet(config.get('theme') + premium_css)

    def show_status_message(self, text, duration_ms=4000):
        """Show a non-intrusive message in the status bar (auto-clears)"""
        self._status_label.setText(str(text))
        self._status_timer.start(duration_ms)

    def _update_live_stats(self):
        """Update the live download statistics counter"""
        try:
            with download_queue_lock:
                total = len(download_queue)
                waiting = 0
                active = 0
                complete = 0
                failed = 0
                unavailable = 0
                cancelled = 0
                if total > 0:
                    for item in download_queue.values():
                        st = item.get('item_status', 'Waiting')
                        if st == 'Waiting':
                            waiting += 1
                        elif st in ('Downloaded', 'Already Exists'):
                            complete += 1
                        elif st == 'Unavailable':
                            unavailable += 1
                        elif st == 'Failed':
                            failed += 1
                        elif st in ('Cancelled', 'Deleted'):
                            cancelled += 1
                        else:
                            active += 1
            parts = []
            if total > 0:
                parts.append(f"⬇ {complete}/{total}")
                if active > 0:
                    parts.append(f"{active} active")
                if waiting > 0:
                    parts.append(f"{waiting} queued")
                if unavailable > 0:
                    parts.append(f"{unavailable} greyed-out")
                if failed > 0:
                    parts.append(f"{failed} failed")

            if hasattr(self, '_was_downloading') and self._was_downloading:
                if active == 0 and waiting == 0 and total > 0:
                    self._was_downloading = False
                    if hasattr(self, 'tray_icon'):
                        self.tray_icon.showMessage(
                            "Downloads Complete", 
                            f"Processed {total} items ({failed} failed, {unavailable} greyed-out)", 
                            QSystemTrayIcon.MessageIcon.Information, 
                            5000
                        )
            elif active > 0 or waiting > 0:
                self._was_downloading = True

            audio_path = config.get("audio_download_path")
            if audio_path and os.path.exists(audio_path):
                total_b, used_b, free_b = shutil.disk_usage(audio_path)
                parts.append(f"💾 {free_b / (1024**3):.1f} GB Free")

            self._stats_label.setText(" · ".join(parts))
        except Exception:
            pass

    @staticmethod
    def _format_playlist_progress_text_and_style(downloaded, unavailable, total_cached, absolute_total):
        """
        Compute user-facing playlist status string, color, and download button highlight.
        Separates unavailable/greyed-out tracks so playlists with 100% of playable tracks
        downloaded show as complete (Green) while clearly indicating the greyed-out count.
        """
        base_total = total_cached if total_cached > 0 else absolute_total
        playable_total = max(0, base_total - unavailable)
        if unavailable > 0:
            text = f"{downloaded} / {playable_total} Playable ({unavailable} Greyed-Out)"
        else:
            text = f"{downloaded} / {base_total} Downloaded"

        if (downloaded >= playable_total and playable_total > 0) or base_total == 0 or (playable_total == 0 and unavailable > 0):
            return f"✓ {text}", QColor("#2ecc71"), "background-color: transparent;"
        else:
            return text, QColor("orange"), "background-color: rgba(60, 140, 220, 0.4); border-radius: 4px;"

    def update_playlist_progress_ui(self, playlist_id, downloaded, unavailable=0, total=0):
        """Callback from background sync worker to update playlist's table row"""
        if playlist_id in self.playlist_ui_map:
            ui = self.playlist_ui_map[playlist_id]
            absolute_total = ui.get('absolute_total', total)
            
            if total == 0 and absolute_total > 0:
                ui['status_item'].setText(self.tr("Syncing..."))
                ui['status_item'].setForeground(QColor("orange"))
            else:
                text, color, btn_style = self._format_playlist_progress_text_and_style(
                    downloaded, unavailable, total, absolute_total
                )
                ui['status_item'].setText(text)
                ui['status_item'].setForeground(color)
                ui['dl_btn'].setStyleSheet(btn_style)

    def get_icon(self, name):
        if name not in self.icon_cache:
            icon_path = os.path.join(config.app_root, 'resources', 'icons', f'{name}.png')
            self.icon_cache[name] = QIcon(icon_path)
        return self.icon_cache[name]


    def open_theme_dialog(self):
        colorpicker = QColorDialog(self)
        colorpicker.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
        colorpicker.setWindowFlag(Qt.WindowType.Dialog, True)
        colorpicker.setWindowTitle("TheBetterSpot - Color Picker")
        colorpicker.setStyleSheet(config.get('theme'))

        if colorpicker.exec() == QColorDialog.DialogCode.Accepted:
            color = colorpicker.selectedColor()

            if color.isValid():
                r, g, b = color.red(), color.green(), color.blue()
                luminance = (0.299 * r + 0.587 * g + 0.114 * b)

                if luminance < 128:
                    stylesheet = f'background-color: {color.name()}; color: white;'
                else:
                    stylesheet = f'background-color: {color.name()}; color: black;'
                config.set('theme', stylesheet)
                config.save()
                self.centralwidget.setStyleSheet(stylesheet)
                self.__splash_dialog.update_theme(stylesheet)


    def bind_button_inputs(self):
        self.btn_search.clicked.connect(self.fill_search_table)

        self.login_service.currentIndexChanged.connect(self.set_login_fields)
        self.language.currentIndexChanged.connect(self.language_change)

        self.btn_save_config.clicked.connect(self.update_config)
        self.btn_reset_config.clicked.connect(self.reset_app_config)

        self.toggle_theme_button.clicked.connect(self.open_theme_dialog)

        self.btn_progress_retry_all.clicked.connect(self.retry_cancelled_and_failed_downloads)
        self.btn_progress_cancel_all.clicked.connect(self.cancel_all_downloads)
        
        self.btn_open_download_folder = QPushButton(self.tr("Open Downloads Directory"))
        self.btn_open_download_folder.setIcon(self.get_icon('folder'))
        self.btn_open_download_folder.clicked.connect(lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(config.get("audio_download_path"))))
        try:
            self.btn_progress_cancel_all.parentWidget().layout().addWidget(self.btn_open_download_folder)
        except Exception:
            self.btn_open_download_folder.hide()
            
        self.btn_audio_download_path_browse.clicked.connect(lambda: self.select_dir(self.audio_download_path))
        self.btn_video_download_path.clicked.connect(lambda: self.select_dir(self.video_download_path))

        self.btn_download_tmp_browse.clicked.connect(lambda: self.select_dir(self.tmp_dl_root))
        self.tmp_dl_root.textChanged.connect(self.update_tmp_dir)
        self.search_term.returnPressed.connect(self.fill_search_table)

        self.btn_download_all_search_results = QPushButton(self.tr("Download All Results"))
        self.btn_download_all_search_results.setIcon(self.get_icon('download'))
        self.btn_download_all_search_results.clicked.connect(self.download_all_search_results_clicked)
        try:
            self.tbl_search_results.parentWidget().layout().insertWidget(0, self.btn_download_all_search_results)
        except Exception:
            pass

        self.btn_progress_clear_complete.clicked.connect(self.remove_completed_from_download_list)

        self.btn_search_filter_toggle.clicked.connect(lambda toggle: self.group_search_items.show() if self.group_search_items.isHidden() else self.group_search_items.hide())
        self.btn_search_filter_toggle.clicked.connect(lambda switch: self.btn_search_filter_toggle.setIcon(self.get_icon('collapse_down')) if self.group_search_items.isHidden() else self.btn_search_filter_toggle.setIcon(self.get_icon('collapse_up')))
        self.btn_download_filter_toggle.clicked.connect(lambda toggle: self.group_download_items.show() if self.group_download_items.isHidden() else self.group_download_items.hide())
        self.btn_download_filter_toggle.clicked.connect(lambda switch: self.btn_download_filter_toggle.setIcon(self.get_icon('collapse_up')) if self.group_download_items.isHidden() else self.btn_download_filter_toggle.setIcon(self.get_icon('collapse_down')))

        self.download_queue_show_waiting.stateChanged.connect(self.update_table_visibility)
        self.download_queue_show_failed.stateChanged.connect(self.update_table_visibility)
        self.download_queue_show_unavailable.stateChanged.connect(self.update_table_visibility)
        self.download_queue_show_cancelled.stateChanged.connect(self.update_table_visibility)
        self.download_queue_show_completed.stateChanged.connect(self.update_table_visibility)

        self.mirror_spotify_playback.stateChanged.connect(self.manage_mirror_spotify_playback)

        self.settings_bookmark_accounts.clicked.connect(lambda: self.settings_scroll_area.verticalScrollBar().setValue(0))
        self.settings_bookmark_general.clicked.connect(lambda: self.settings_scroll_area.verticalScrollBar().setValue(328))
        self.settings_bookmark_audio_downloads.clicked.connect(lambda: self.settings_scroll_area.verticalScrollBar().setValue(1176))
        self.settings_bookmark_audio_metadata.clicked.connect(lambda: self.settings_scroll_area.verticalScrollBar().setValue(2019))
        self.settings_bookmark_video_downloads.clicked.connect(lambda: self.settings_scroll_area.verticalScrollBar().setValue(9999))


        def _clear_cache():
            shutil.rmtree(os.path.join(cache_dir(), "reqcache"), ignore_errors=True)
            shutil.rmtree(os.path.join(cache_dir(), "logs"), ignore_errors=True)
            self.show_status_message(self.tr("✓ Cache cleared"))
        self.clear_cache.clicked.connect(_clear_cache)
        def _export_logs():
            shutil.copy(
                config.get("_log_file"),
                os.path.join(os.path.expanduser("~"), "Downloads", "thebetterspot.log"))
            self.show_status_message(self.tr("✓ Logs exported to Downloads"))
        self.export_logs.clicked.connect(_export_logs)
        self.donate.clicked.connect(lambda: open_item('https://justin025.github.io/about.html'))


    def setup_safe_mode_settings(self):
        """Add Safe Mode checkbox to the General Settings section"""
        if hasattr(self, 'close_to_tray'):
            parent_layout = self.close_to_tray.parent().layout()
            target_index = None
            for i in range(parent_layout.count()):
                item = parent_layout.itemAt(i)
                if item and item.widget() == self.close_to_tray:
                    target_index = i
                    break
            
            if target_index is not None:
                self.safe_mode = QCheckBox(self.tr("Safe Mode (Overnight)"))
                self.safe_mode.setToolTip(self.tr("Slows down downloads and API calls to minimize ban risk (Overnight use recommended)"))
                self.safe_mode.setChecked(config.get('safe_mode', False))
                self.safe_mode.stateChanged.connect(self.update_safe_mode)
                parent_layout.insertWidget(target_index + 1, self.safe_mode)

    def update_safe_mode(self):
        """Apply safe mode settings immediately"""
        is_safe = self.safe_mode.isChecked()
        config.set('safe_mode', is_safe)
        if is_safe:
            config.set('maximum_download_workers', 1)
            config.set('download_delay', 15)
            config.set('api_request_delay', 2.0)
            if hasattr(self, 'maximum_download_workers'):
                self.maximum_download_workers.setValue(1)
            if hasattr(self, 'download_delay'):
                self.download_delay.setValue(15)
            logger.info("Safe Mode enabled: Workers=1, Delay=15s, API Delay=2s")
        config.save()

    def set_table_props(self):
        self.tbl_sessions.setAlternatingRowColors(True)
        self.tbl_sessions.horizontalHeader().setSectionsMovable(True)
        self.tbl_sessions.horizontalHeader().setSectionsClickable(True)
        self.tbl_sessions.horizontalHeader().resizeSection(0, 16)
        for i in range(1, 7):
            self.tbl_sessions.horizontalHeader().setSectionResizeMode(i, QHeaderView.ResizeMode.Stretch)
        self.set_login_fields()

        self.tbl_search_results.setAlternatingRowColors(True)
        self.tbl_search_results.horizontalHeader().setSectionsMovable(True)
        self.tbl_search_results.horizontalHeader().setSectionsClickable(True)
        self.tbl_search_results.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for i in range(1,5):
            self.tbl_search_results.horizontalHeader().setSectionResizeMode(i, QHeaderView.ResizeMode.Interactive)

        self.tbl_dl_progress.setAlternatingRowColors(True)
        self.tbl_dl_progress.horizontalHeader().setSectionsMovable(True)
        self.tbl_dl_progress.horizontalHeader().setSectionsClickable(True)
        if not config.get("debug_mode"):
            self.tbl_dl_progress.setColumnWidth(0, 0)
        self.tbl_dl_progress.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        for i in range(2,7):
            self.tbl_dl_progress.horizontalHeader().setSectionResizeMode(i, QHeaderView.ResizeMode.Interactive)

        return True

    def setup_playlists_tab(self):
        """Programmatically create the Playlists tab"""
        self.playlists_tab = QWidget()
        self.playlists_layout = QVBoxLayout(self.playlists_tab)
        
        self.playlists_controls = QHBoxLayout()
        self.btn_refresh_playlists = QPushButton(self.tr("Refresh Playlists"))
        self.btn_refresh_playlists.setIcon(self.get_icon('retry'))
        self.btn_refresh_playlists.clicked.connect(lambda _: self.fill_playlists_table(refresh_cache=True))
        self.playlists_controls.addWidget(self.btn_refresh_playlists)
        
        self.btn_download_liked = QPushButton(self.tr("Download Liked Songs"))
        self.btn_download_liked.setIcon(self.get_icon('filled_heart'))
        self.btn_download_liked.clicked.connect(lambda: self.download_playlist_clicked("Liked Songs", "https://open.spotify.com/collection/tracks", "spotify", "liked_songs", "me"))
        self.playlists_controls.addWidget(self.btn_download_liked)
        
        self.btn_download_all_playlists = QPushButton(self.tr("Download All Playlists"))
        self.btn_download_all_playlists.setIcon(self.get_icon('download'))
        self.btn_download_all_playlists.clicked.connect(lambda checked: self.download_all_playlists_clicked(force_full=False))
        self.playlists_controls.addWidget(self.btn_download_all_playlists)
        
        self.btn_full_sync_all_playlists = QPushButton(self.tr("Full Sync All Playlists"))
        self.btn_full_sync_all_playlists.setIcon(self.get_icon('retry'))
        self.btn_full_sync_all_playlists.setToolTip("Force a full sync of all unhidden playlists")
        self.btn_full_sync_all_playlists.clicked.connect(lambda checked: self.download_all_playlists_clicked(force_full=True))
        self.playlists_controls.addWidget(self.btn_full_sync_all_playlists)
        
        self.playlists_search = QLineEdit()
        self.playlists_search.setPlaceholderText(self.tr("Search your playlists..."))
        self.playlists_search.textChanged.connect(self.filter_playlists_table)
        self.playlists_search.setClearButtonEnabled(True)
        self.playlists_controls.addWidget(self.playlists_search)
        
        self.chk_show_hidden_playlists = QCheckBox(self.tr("Show Hidden Playlists"))
        self.chk_show_hidden_playlists.setChecked(config.get('show_hidden_playlists', False))
        self.chk_show_hidden_playlists.stateChanged.connect(lambda state: (
            config.set('show_hidden_playlists', bool(state)), 
            config.save(), 
            self.fill_playlists_table(refresh_cache=False)
        ))
        self.playlists_controls.addWidget(self.chk_show_hidden_playlists)
        
        self.btn_integrity_check = QPushButton(self.tr("Run Integrity Check"))
        self.btn_integrity_check.setIcon(self.get_icon('retry'))
        self.btn_integrity_check.setToolTip("Scans database to ensure all downloaded files still exist on disk")
        self.btn_integrity_check.clicked.connect(self.run_integrity_check)
        self.playlists_controls.addWidget(self.btn_integrity_check)
        
        self.playlists_controls.addStretch()
        self.playlists_layout.addLayout(self.playlists_controls)
        
        self.tbl_playlists = QTableWidget()
        self.tbl_playlists.setAlternatingRowColors(True)
        self.tbl_playlists.setColumnCount(5)
        self.tbl_playlists.setHorizontalHeaderLabels([
            self.tr("Playlist"), self.tr("Owner"), self.tr("Tracks"), self.tr("Status"), self.tr("Actions")
        ])
        self.tbl_playlists.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for i in range(1, 5):
            self.tbl_playlists.horizontalHeader().setSectionResizeMode(i, QHeaderView.ResizeMode.Interactive)
        
        self.playlists_layout.addWidget(self.tbl_playlists)
        self.tabview.insertTab(1, self.playlists_tab, self.get_icon('queue'), self.tr("Playlists"))

    def setup_unavailable_tab(self):
        """
        Dedicated tab separating removed / greyed-out / unavailable Spotify playlist tracks
        so they are never mixed with download failures and never removed from Spotify playlists.
        """
        self.unavailable_tab = QWidget()
        self.unavailable_layout = QVBoxLayout(self.unavailable_tab)

        info_banner = QLabel(self.tr(
            "Separated Spotify songs that are greyed-out, delisted, or unplayable on Spotify's servers (verified with 0% false positives). "
            "Your Spotify playlists are never modified, and these tracks are excluded from active download failure loops."
        ))
        info_banner.setWordWrap(True)
        info_banner.setStyleSheet("color: #aaa; font-size: 11px; padding: 4px 2px;")
        self.unavailable_layout.addWidget(info_banner)

        controls = QHBoxLayout()
        self.btn_refresh_unavailable = QPushButton(self.tr("Refresh List"))
        self.btn_refresh_unavailable.setIcon(self.get_icon('retry'))
        self.btn_refresh_unavailable.clicked.connect(self.fill_unavailable_table)
        controls.addWidget(self.btn_refresh_unavailable)

        self.btn_reverify_unavailable = QPushButton(self.tr("Re-Audit All Against Spotify"))
        self.btn_reverify_unavailable.setIcon(self.get_icon('search'))
        self.btn_reverify_unavailable.setToolTip(self.tr("Clear and re-verify whether Spotify has restored any greyed-out tracks"))
        self.btn_reverify_unavailable.clicked.connect(self.reverify_unavailable_tracks)
        controls.addWidget(self.btn_reverify_unavailable)

        self.btn_export_unavailable = QPushButton(self.tr("Export Report (.csv)"))
        self.btn_export_unavailable.setIcon(self.get_icon('export_file'))
        self.btn_export_unavailable.clicked.connect(self.export_unavailable_tracks_report)
        controls.addWidget(self.btn_export_unavailable)

        self.unavailable_search = QLineEdit()
        self.unavailable_search.setPlaceholderText(self.tr("Filter by song title, artist, or playlist..."))
        self.unavailable_search.setClearButtonEnabled(True)
        self.unavailable_search.textChanged.connect(self.filter_unavailable_table)
        controls.addWidget(self.unavailable_search, 1)

        self.lbl_unavailable_count = QLabel("")
        self.lbl_unavailable_count.setStyleSheet("color: #f39c12; font-weight: bold; padding: 0 8px;")
        controls.addWidget(self.lbl_unavailable_count)

        self.unavailable_layout.addLayout(controls)

        self.tbl_unavailable = QTableWidget()
        self.tbl_unavailable.setAlternatingRowColors(True)
        self.tbl_unavailable.setColumnCount(6)
        self.tbl_unavailable.setHorizontalHeaderLabels([
            self.tr("Track Title"),
            self.tr("Artist"),
            self.tr("Album"),
            self.tr("Playlist(s)"),
            self.tr("Reason"),
            self.tr("Actions"),
        ])
        self.tbl_unavailable.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.tbl_unavailable.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Interactive)
        self.tbl_unavailable.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Interactive)
        self.tbl_unavailable.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        self.tbl_unavailable.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeMode.Interactive)
        self.tbl_unavailable.horizontalHeader().setSectionResizeMode(5, QHeaderView.ResizeMode.Fixed)
        self.tbl_unavailable.horizontalHeader().resizeSection(5, 110)

        self.unavailable_layout.addWidget(self.tbl_unavailable)
        self.tabview.insertTab(2, self.unavailable_tab, self.get_icon('stop'), self.tr("Greyed-Out Songs"))
        self.fill_unavailable_table()

    def fill_unavailable_table(self):
        """Populate the Greyed-Out Songs table from SQLite unavailable_tracks."""
        if not hasattr(self, 'tbl_unavailable'):
            return
        rows_data = get_unavailable_tracks()
        self.tbl_unavailable.setUpdatesEnabled(False)
        self.tbl_unavailable.setRowCount(0)

        for entry in rows_data:
            r = self.tbl_unavailable.rowCount()
            self.tbl_unavailable.insertRow(r)
            tid = entry['track_id']
            self.tbl_unavailable.setItem(r, 0, QTableWidgetItem(entry['title']))
            self.tbl_unavailable.setItem(r, 1, QTableWidgetItem(entry['artists']))
            self.tbl_unavailable.setItem(r, 2, QTableWidgetItem(entry['album']))
            self.tbl_unavailable.setItem(r, 3, QTableWidgetItem(entry['playlists']))

            reason_item = QTableWidgetItem(entry['reason'])
            reason_item.setForeground(QColor("#e67e22"))
            self.tbl_unavailable.setItem(r, 4, reason_item)

            btn_layout = QHBoxLayout()
            btn_layout.setContentsMargins(2, 2, 2, 2)
            btn_layout.setSpacing(4)

            copy_btn = QPushButton()
            copy_btn.setIcon(self.get_icon('link'))
            copy_btn.setToolTip(self.tr("Copy Spotify Track Link"))
            copy_btn.setMinimumHeight(26)
            copy_btn.clicked.connect(lambda _, t=tid: (
                QApplication.clipboard().setText(f"https://open.spotify.com/track/{t}"),
                self.show_status_message(self.tr("✓ Track link copied to clipboard"))
            ))
            btn_layout.addWidget(copy_btn)

            retry_btn = QPushButton()
            retry_btn.setIcon(self.get_icon('retry'))
            retry_btn.setToolTip(self.tr("Re-check & try downloading this track"))
            retry_btn.setMinimumHeight(26)
            retry_btn.clicked.connect(lambda _, e=entry: self.retry_single_unavailable_track(e))
            btn_layout.addWidget(retry_btn)

            btn_widget = QWidget()
            btn_widget.setStyleSheet("QWidget { background-color: transparent !important; }")
            btn_widget.setLayout(btn_layout)
            self.tbl_unavailable.setCellWidget(r, 5, btn_widget)

        self.tbl_unavailable.setUpdatesEnabled(True)
        count = len(rows_data)
        self.lbl_unavailable_count.setText(f"{count} Greyed-Out Track(s)")
        idx = self.tabview.indexOf(self.unavailable_tab)
        if idx != -1:
            tab_title = f"Greyed-Out Songs ({count})" if count > 0 else "Greyed-Out Songs"
            self.tabview.setTabText(idx, self.tr(tab_title))

    def filter_unavailable_table(self, text):
        q = (text or "").lower().strip()
        for r in range(self.tbl_unavailable.rowCount()):
            match = False
            for col in (0, 1, 2, 3, 4):
                it = self.tbl_unavailable.item(r, col)
                if it and q in it.text().lower():
                    match = True
                    break
            self.tbl_unavailable.setRowHidden(r, not match)

    def retry_single_unavailable_track(self, entry):
        tid = entry.get('track_id')
        if not tid:
            return
        unmark_track_unavailable(tid)
        self.fill_unavailable_table()
        with parsing_lock:
            parsing[tid] = {
                'item_url': f"https://open.spotify.com/track/{tid}",
                'item_service': 'spotify',
                'item_type': 'track',
                'item_id': tid,
                'force_full': True,
                'priority': 2
            }
        self.show_status_message(self.tr(f"⏳ Re-checking '{entry.get('title', tid)}'..."))

    def reverify_unavailable_tracks(self):
        self.btn_reverify_unavailable.setEnabled(False)
        self.btn_reverify_unavailable.setText(self.tr("Auditing..."))

        def _bg_audit():
            try:
                from ..db import audit_untracked_unavailable_tracks
                clear_unavailable_tracks()
                token = None
                try:
                    token = get_account_token('spotify')
                except Exception:
                    pass
                count = audit_untracked_unavailable_tracks(token)
                QTimer.singleShot(0, lambda c=count: self._on_reverify_unavailable_done(c))
            except Exception as e:
                logger.error(f"Failed to re-verify unavailable tracks: {e}")
                QTimer.singleShot(0, lambda: self._on_reverify_unavailable_done(0))

        threading.Thread(target=_bg_audit, daemon=True).start()

    def _on_reverify_unavailable_done(self, count):
        self.btn_reverify_unavailable.setEnabled(True)
        self.btn_reverify_unavailable.setText(self.tr("Re-Audit All Against Spotify"))
        self.fill_unavailable_table()
        self.fill_playlists_table(refresh_cache=False)
        self.show_status_message(self.tr(f"✓ Audit complete: {count} greyed-out track(s) separated"))

    def export_unavailable_tracks_report(self):
        import csv
        rows_data = get_unavailable_tracks()
        if not rows_data:
            self.show_status_message(self.tr("No greyed-out tracks to export"))
            return
        save_path, _ = QFileDialog.getSaveFileName(
            self,
            self.tr("Export Greyed-Out Tracks Report"),
            os.path.join(os.path.expanduser("~"), "Desktop", "greyed_out_spotify_tracks.csv"),
            self.tr("CSV Files (*.csv)")
        )
        if not save_path:
            return
        try:
            with open(save_path, "w", newline="", encoding="utf-8-sig") as f:
                writer = csv.writer(f)
                writer.writerow(["Track Title", "Artist", "Album", "Playlist(s)", "Reason", "Spotify Track ID", "Spotify URL"])
                for r in rows_data:
                    writer.writerow([
                        r['title'],
                        r['artists'],
                        r['album'],
                        r['playlists'],
                        r['reason'],
                        r['track_id'],
                        f"https://open.spotify.com/track/{r['track_id']}"
                    ])
            self.show_status_message(self.tr(f"✓ Exported {len(rows_data)} greyed-out tracks to {os.path.basename(save_path)}"))
        except Exception as e:
            self.show_popup_dialog(self.tr(f"Failed to export report: {e}"))

    def fill_playlists_table(self, refresh_cache=False, use_cache_only=False):
        """Fetch and display user's Spotify playlists (async — UI stays responsive)"""
        if not isinstance(refresh_cache, bool):
            refresh_cache = True

        if hasattr(self, 'btn_refresh_playlists'):
            self.btn_refresh_playlists.setText(self.tr("Loading..."))
            self.btn_refresh_playlists.setDisabled(True)

        token = get_account_token('spotify')
        if not token:
            self.show_popup_dialog(self.tr("You need to login to Spotify to view your playlists."))
            self.btn_refresh_playlists.setText(self.tr("Refresh Playlists"))
            self.btn_refresh_playlists.setDisabled(False)
            return

        self._playlist_refresh_cache = refresh_cache
        self._playlist_cache_only = use_cache_only

        self._playlist_fetch_worker = PlaylistFetchWorker(token, refresh_cache=refresh_cache, cache_only=use_cache_only)
        self._playlist_fetch_worker.finished.connect(self._on_playlists_fetched)
        self._playlist_fetch_worker.error.connect(self._on_playlists_fetch_error)
        self._playlist_fetch_worker.start()

    def _on_playlists_fetched(self, playlists):
        """Callback when PlaylistFetchWorker finishes successfully (runs on UI thread)."""
        if hasattr(self, 'btn_refresh_playlists'):
            self.btn_refresh_playlists.setText(self.tr("Refresh Playlists"))
            self.btn_refresh_playlists.setDisabled(False)

        if not playlists:
            if getattr(self, '_playlist_cache_only', False):
                logger.info("No playlist cache found at startup, user must click Refresh Playlists")
            else:
                self.show_popup_dialog(self.tr("No playlists found or authentication error. If you just logged in, please wait a moment and try Refresh Playlists."))
            return

        self.playlist_ui_map.clear()
        self.tbl_playlists.setRowCount(0)

        pinned_ids = config.get('pinned_playlists', [])
        hidden_ids = config.get('hidden_playlists', [])
        show_hidden = config.get('show_hidden_playlists', False)

        if not show_hidden:
            playlists = [p for p in playlists if p['id'] not in hidden_ids]

        playlists.sort(key=lambda p: (0 if p['id'] in pinned_ids else 1, p['name'].lower()))

        cached_progress = get_all_playlists_detailed_progress()

        for playlist in playlists:
            self.add_playlist_to_table(playlist, cached_progress=cached_progress, force_track_sync=False)

        self.tbl_playlists.horizontalHeader().resizeSection(0, 450)
        self.tbl_playlists.horizontalHeader().resizeSection(4, 100)

        if not getattr(self, '_playlist_cache_only', False) and playlists:
            fetched_pids = {p['id'] for p in playlists}
            self.reconcile_unfollowed_playlists(fetched_pids=fetched_pids)

    def _on_playlists_fetch_error(self, error_msg):
        """Callback when PlaylistFetchWorker fails (runs on UI thread)."""
        if hasattr(self, 'btn_refresh_playlists'):
            self.btn_refresh_playlists.setText(self.tr("Refresh Playlists"))
            self.btn_refresh_playlists.setDisabled(False)
        self.show_popup_dialog(self.tr(error_msg))

    def add_playlist_to_table(self, playlist, cached_progress=None, force_track_sync=False):
        """Helper to add a single playlist row to the table (must be called from main thread)"""
        rows = self.tbl_playlists.rowCount()
        self.tbl_playlists.insertRow(rows)
        
        if config.get('show_search_thumbnails'):
            self.tbl_playlists.setRowHeight(rows, config.get("thumbnail_size"))
            item_label = LabelWithThumb(playlist['name'], playlist['image_url'])
        else:
            item_label = QLabel(playlist['name'])
        item_label.setStyleSheet("background-color: transparent;")
        self.tbl_playlists.setCellWidget(rows, 0, item_label)
        
        owner_item = QTableWidgetItem(playlist['owner'])
        owner_item.setData(Qt.ItemDataRole.UserRole, playlist['id'])
        self.tbl_playlists.setItem(rows, 1, owner_item)
        
        abs_total = playlist.get('total_tracks', 0)
        self.tbl_playlists.setItem(rows, 2, QTableWidgetItem(str(abs_total)))
        
        pid = playlist['id']
        snapshot_id = playlist.get('snapshot_id', '')
        prog = cached_progress.get(pid) if cached_progress else None

        if prog is not None:
            if len(prog) == 3:
                downloaded, unavailable, total_cached = prog
            else:
                downloaded, total_cached = prog
                unavailable = 0
            text, status_color, dl_btn_style = self._format_playlist_progress_text_and_style(
                downloaded, unavailable, total_cached, abs_total
            )
            status_item = QTableWidgetItem(text)
            status_item.setForeground(status_color)
            cached_snap = get_playlist_snapshot_id(pid)
            snap_mismatch = bool(snapshot_id and cached_snap and snapshot_id != cached_snap)
            needs_sync = force_track_sync or (total_cached == 0 and abs_total > 0) or snap_mismatch
        else:
            status_item = QTableWidgetItem(self.tr("Syncing..."))
            status_item.setForeground(QColor("orange"))
            dl_btn_style = "background-color: rgba(60, 140, 220, 0.4); border-radius: 4px;"
            needs_sync = True

        self.tbl_playlists.setItem(rows, 3, status_item)
        
        is_pinned = pid in config.get('pinned_playlists', [])
        v_header = QTableWidgetItem(str(rows + 1))
        if is_pinned:
            v_header.setBackground(QColor(60, 140, 220, 80))
            v_header.setToolTip("Pinned Playlist")
        self.tbl_playlists.setVerticalHeaderItem(rows, v_header)
        
        btn_layout = QHBoxLayout()
        btn_layout.setContentsMargins(2, 2, 2, 2)
        btn_layout.setSpacing(4)
        
        pin_btn = QPushButton()
        pin_btn.setIcon(self.get_icon('collapse_up' if is_pinned else 'collapse_down'))
        pin_btn.setToolTip("Pin to Top")
        pin_btn.setMinimumHeight(30)
        pin_btn.clicked.connect(lambda x, p=pid: self.toggle_playlist_pin(p))
        btn_layout.addWidget(pin_btn)
        
        is_hidden = pid in config.get('hidden_playlists', [])
        hide_btn = QPushButton()
        hide_btn.setIcon(self.get_icon('delete' if not is_hidden else 'retry')) 
        hide_btn.setToolTip("Hide Playlist")
        hide_btn.setMinimumHeight(30)
        hide_btn.clicked.connect(lambda x, p=pid: self.toggle_playlist_hide(p))
        btn_layout.addWidget(hide_btn)
        
        copy_btn = QPushButton()
        copy_btn.setIcon(self.get_icon('link'))
        copy_btn.setToolTip("Copy Link")
        copy_btn.setMinimumHeight(30)
        copy_btn.clicked.connect(lambda x, p=playlist: QApplication.clipboard().setText(f"https://open.spotify.com/playlist/{p['id']}"))
        btn_layout.addWidget(copy_btn)

        download_btn = QPushButton()
        download_btn.setIcon(self.get_icon('download'))
        download_btn.setToolTip("Download (incremental — only new/missing playable tracks)")
        download_btn.setMinimumHeight(30)
        download_btn.setStyleSheet(dl_btn_style)
        download_btn.clicked.connect(lambda x, p=playlist: self.download_playlist_clicked(
            p['name'], f"spotify:playlist:{p['id']}", "spotify", "playlist", p['id']
        ))
        btn_layout.addWidget(download_btn)
        
        full_sync_btn = QPushButton()
        full_sync_btn.setIcon(self.get_icon('retry'))
        full_sync_btn.setToolTip("Full Sync (re-check every track from scratch)")
        full_sync_btn.setMinimumHeight(30)
        full_sync_btn.clicked.connect(lambda x, p=playlist: self.download_playlist_clicked(
            p['name'], f"spotify:playlist:{p['id']}", "spotify", "playlist", p['id'], force_full=True
        ))
        btn_layout.addWidget(full_sync_btn)
        
        btn_widget = QWidget()
        btn_widget.setStyleSheet("QWidget { background-color: transparent !important; }")
        btn_widget.setLayout(btn_layout)
        self.tbl_playlists.setCellWidget(rows, 4, btn_widget)
        
        self.playlist_ui_map[pid] = {
            'status_item': status_item,
            'dl_btn': download_btn,
            'absolute_total': abs_total
        }
        
        if needs_sync:
            self.playlist_sync_worker.add_to_queue(pid, force_refresh=force_track_sync, snapshot_id=snapshot_id)

    def toggle_playlist_pin(self, playlist_id):
        pins = config.get('pinned_playlists', [])
        if playlist_id in pins:
            pins.remove(playlist_id)
        else:
            pins.append(playlist_id)
        config.set('pinned_playlists', pins)
        config.save()
        self.fill_playlists_table()

    def toggle_playlist_hide(self, playlist_id):
        hides = config.get('hidden_playlists', [])
        if playlist_id in hides:
            hides.remove(playlist_id)
        else:
            hides.append(playlist_id)
        config.set('hidden_playlists', hides)
        config.save()
        self.fill_playlists_table()

    def filter_playlists_table(self, text):
        search_term = text.lower()
        for i in range(self.tbl_playlists.rowCount()):
            item = self.tbl_playlists.cellWidget(i, 0)
            if item:
                # Plucked from our LabelWithThumb or standard QLabel logic
                name = getattr(item, 'label', item).text().lower() if hasattr(item, 'label') else (item.text().lower() if hasattr(item, 'text') else "")
                self.tbl_playlists.setRowHidden(i, search_term not in name)

    def run_integrity_check(self):
        self.show_popup_dialog(self.tr("Running Integrity Check... Please wait."), btn_hide=True)
        self.integrity_worker = IntegrityCheckWorker()
        self.integrity_worker.finished_check.connect(self._on_integrity_check_done)
        self.integrity_worker.start()

    def _on_integrity_check_done(self, healed, removed):
        self.__splash_dialog.hide()
        if healed < 0:
            self.show_popup_dialog(self.tr("Integrity Check failed. See logs."))
        else:
            parts = []
            if healed > 0:
                parts.append(f"Fixed {healed} stale path(s)")
            if removed > 0:
                parts.append(f"Removed {removed} missing file(s)")
            if parts:
                msg = "Integrity Check complete! " + ", ".join(parts) + "."
            else:
                msg = "Integrity Check complete! All downloaded files are fully intact."
            self.show_popup_dialog(self.tr(msg))
            # Always force-refresh playlist progress rows after an integrity check
            for playlist_id in list(self.playlist_ui_map.keys()):
                self.playlist_sync_worker.add_to_queue(playlist_id, force_refresh=True)

    def download_all_playlists_clicked(self, force_full=False):
        try:
            hidden = config.get('hidden_playlists', [])
            for row in range(self.tbl_playlists.rowCount()):
                if not self.tbl_playlists.isRowHidden(row):
                    playlist_id = None
                    status_item = self.tbl_playlists.item(row, 3)
                    for pid, ui_data in self.playlist_ui_map.items():
                        if ui_data.get('status_item') == status_item:
                            playlist_id = pid
                            break
                            
                    if playlist_id and (str(playlist_id) in hidden or str(playlist_id) == 'liked_songs'):
                        continue
                            
                    btn_widget = self.tbl_playlists.cellWidget(row, 4)
                    if btn_widget:
                        btn_layout = btn_widget.layout()
                        if btn_layout and btn_layout.count() >= 5:
                            btn_idx = 4 if force_full else 3
                            target_btn = btn_layout.itemAt(btn_idx).widget()
                            if target_btn:
                                target_btn.click()
                        elif btn_layout and btn_layout.count() >= 4:
                            target_btn = btn_layout.itemAt(3).widget()
                            if target_btn:
                                target_btn.click()
        except Exception as e:
            logger.error(f"Failed to batch download playlists: {e}")

        if force_full:
            self.reconcile_unfollowed_playlists()

    def reconcile_unfollowed_playlists(self, fetched_pids=None):
        """Cleans up DB records, M3U files, and orphaned songs for playlists unfollowed on Spotify.

        Args:
            fetched_pids: set of Spotify playlist IDs just fetched from the API.
                          When provided, used directly instead of playlist_ui_map.
                          This allows reconciliation to work even before account_pool is ready.
        """
        def _bg_cleanup():
            try:
                from ..db import get_db, delete_playlist, cleanup_legacy_orphans

                # Determine the active set of Spotify playlist IDs
                if fetched_pids is not None:
                    # We have fresh data from the API — use it directly
                    active_ui_pids = set(str(pid) for pid in fetched_pids)
                    active_ui_pids.add("liked_songs")
                    active_ui_pids.add("your_episodes")
                    active_ui_pids.update(str(p) for p in config.get('hidden_playlists', []))
                else:
                    # Fallback: use what's visible in the UI (requires account to be loaded)
                    parsing_index = config.get('active_account_number')
                    active_acc = account_pool[parsing_index] if parsing_index < len(account_pool) else {}
                    if active_acc.get('service') != 'spotify':
                        return
                    spotify_accounts = [acc for acc in account_pool if acc.get('service') == 'spotify']
                    if len(spotify_accounts) > 1 or len(self.playlist_ui_map) == 0:
                        return
                    active_ui_pids = set(str(pid) for pid in self.playlist_ui_map.keys())
                    active_ui_pids.add("liked_songs")
                    active_ui_pids.add("your_episodes")
                    active_ui_pids.update(str(p) for p in config.get('hidden_playlists', []))

                conn = get_db()

                # Find all spotify playlists in the DB (both playlist_tracks and playlists tables)
                db_pids_pt = set(row[0] for row in conn.cursor().execute(
                    "SELECT DISTINCT playlist_id FROM playlist_tracks WHERE service = 'spotify'"
                ).fetchall())
                db_pids_pl = set(row[0] for row in conn.cursor().execute(
                    "SELECT DISTINCT playlist_id FROM playlists WHERE service = 'spotify'"
                ).fetchall())
                db_pids = db_pids_pt | db_pids_pl
                orphaned_pids = db_pids - active_ui_pids

                for pid in orphaned_pids:
                    logger.info(f"Reconcile: Deleting unfollowed local playlist {pid} (no longer in user's Spotify account)")
                    delete_playlist(pid)

                # Also scrub the M3U folder directly for any Spotify-like IDs not in the active set
                m3u_dir = os.path.join(config.get("audio_download_path"), "M3U")
                if os.path.exists(m3u_dir):
                    for fname in os.listdir(m3u_dir):
                        if not (fname.endswith(".m3u") or fname.endswith(".m3u8")):
                            continue
                        fpath = os.path.join(m3u_dir, fname)
                        try:
                            with open(fpath, "r", encoding="utf-8-sig", errors="ignore") as f:
                                pid = None
                                for _ in range(10):
                                    line = f.readline()
                                    if not line:
                                        break
                                    if line.startswith("#PLAYLIST_ID:"):
                                        pid = line.strip().split(":", 1)[1].strip()
                                        break
                            if pid and pid not in active_ui_pids:
                                logger.info(f"Reconcile: Deleting orphaned M3U file '{fname}' (ID: {pid} not in active playlists)")
                                delete_playlist(pid)
                                # delete_playlist handles M3U removal; if somehow still there, remove it
                                if os.path.exists(fpath):
                                    try:
                                        os.remove(fpath)
                                    except OSError:
                                        pass
                        except Exception:
                            pass

                # Finally, perform a deep purge of any tracks disconnected from playlists
                cleanup_legacy_orphans()
            except Exception as e:
                logger.error(f"Error cleaning up unfollowed playlists: {e}")

        threading.Thread(target=_bg_cleanup, daemon=True).start()




    def download_all_search_results_clicked(self):
        try:
            for row in range(self.tbl_search_results.rowCount()):
                if not self.tbl_search_results.isRowHidden(row):
                    btn_widget = self.tbl_search_results.cellWidget(row, 4)
                    if btn_widget:
                        btn_layout = btn_widget.layout()
                        if btn_layout and btn_layout.count() >= 2:
                            download_btn = btn_layout.itemAt(1).widget()
                            if download_btn:
                                download_btn.click()
        except Exception as e:
            logger.error(f"Failed to batch download search results: {e}")
            
    def download_playlist_clicked(self, item_name, item_url, item_service, item_type, item_id, force_full=False):
        with parsing_lock:
            parsing[item_id] = {
                'item_url': item_url,
                'item_service': item_service,
                'item_type': item_type,
                'item_id': item_id,
                'force_full': force_full
            }
        mode = "full sync" if force_full else "incremental"
        self.show_popup_dialog(self.tr("{0} is being parsed ({1}) and will be added to the download queue shortly.").format(f"{item_type.title()}: {item_name}", mode), download=True)

    def setup_spotify_oauth_override(self):
        """Add Spotify Web API OAuth overrides to settings page"""
        # Find the parent layout of gb2 (Audio Metadata group box)
        # gb2 is the Audio Metadata section in the settings
        if hasattr(self, 'gb2'):
            parent_layout = self.gb2.parent().layout()

            # Find the index of gb2 in the parent layout
            gb2_index = None
            for i in range(parent_layout.count()):
                item = parent_layout.itemAt(i)
                if item and item.widget() == self.gb2:
                    gb2_index = i
                    break

            if gb2_index is not None:
                # Create the Metadata Options group box
                spotify_oauth_override_gb = QGroupBox(self.tr("Spotify Web API Override Credentials"))
                spotify_oauth_override_gb.setStyleSheet("QGroupBox { font-weight: bold; }")
                spotify_oauth_override_layout = QVBoxLayout()

                override_explanation = QLabel(self.tr(
                    "These settings override the default librespot authentication for Spotify Web API metadata calls. "
                    "Use this for debugging issues that arise when using librespot tokens for metadata retrieval. "
                    "\n\nIMPORTANT:\n"
                    "• Create personal API tokens for yourself only\n"
                    "• Do NOT share tokens with others\n"
                    "• ⚠️ WARNING: Overuse can result in Spotify banning your account!"
                ))
                override_explanation.setWordWrap(True)
                override_explanation.setStyleSheet("color: #666; margin-bottom: 10px; font-weight: normal;")
                spotify_oauth_override_layout.addWidget(override_explanation)

                # Override Client ID
                client_id_layout = QHBoxLayout()
                client_id_label = QLabel(self.tr("Override Client ID:"))
                client_id_label.setMinimumWidth(120)
                self.spotify_webapi_override_client_id = QLineEdit()
                self.spotify_webapi_override_client_id.setText(str(config.get('spotify_webapi_override_client_id', '')).strip())
                self.spotify_webapi_override_client_id.setPlaceholderText(self.tr("Leave empty to use default librespot authentication"))
                client_id_layout.addWidget(client_id_label)
                client_id_layout.addWidget(self.spotify_webapi_override_client_id)
                spotify_oauth_override_layout.addLayout(client_id_layout)

                # Override Client Secret
                client_secret_layout = QHBoxLayout()
                client_secret_label = QLabel(self.tr("Override Client Secret:"))
                client_secret_label.setMinimumWidth(120)
                self.spotify_webapi_override_client_secret = QLineEdit()
                self.spotify_webapi_override_client_secret.setText(str(config.get('spotify_webapi_override_client_secret', '')).strip())
                self.spotify_webapi_override_client_secret.setPlaceholderText(self.tr("Leave empty to use default librespot authentication"))
                self.spotify_webapi_override_client_secret.setEchoMode(QLineEdit.EchoMode.Password)
                client_secret_layout.addWidget(client_secret_label)
                client_secret_layout.addWidget(self.spotify_webapi_override_client_secret)
                spotify_oauth_override_layout.addLayout(client_secret_layout)

                # --- Personal OAuth Token Status + Authorize Button ---
                oauth_status_layout = QHBoxLayout()

                # Status label showing current token state
                self.lbl_spotify_oauth_status = QLabel()
                self._refresh_spotify_oauth_status_label()
                self.lbl_spotify_oauth_status.setWordWrap(True)
                self.lbl_spotify_oauth_status.setStyleSheet("font-weight: normal; font-size: 11px;")
                oauth_status_layout.addWidget(self.lbl_spotify_oauth_status, stretch=1)

                # Authorize button
                self.btn_authorize_spotify = QPushButton(self.tr("🔑 Authorize with Spotify"))
                self.btn_authorize_spotify.setToolTip(self.tr(
                    "Open a browser window to re-authorize your personal Spotify account.\n"
                    "Required when your token has been revoked or expired."
                ))
                self.btn_authorize_spotify.setStyleSheet("font-weight: normal;")
                self.btn_authorize_spotify.clicked.connect(self._do_spotify_oauth_flow)
                oauth_status_layout.addWidget(self.btn_authorize_spotify)

                spotify_oauth_override_layout.addLayout(oauth_status_layout)
                # --- End OAuth section ---

                spotify_oauth_override_gb.setLayout(spotify_oauth_override_layout)

                # Insert the new group box before the Audio Metadata section
                parent_layout.insertWidget(gb2_index, spotify_oauth_override_gb)
                logger.info("Adding Spotify OAuth override controls to settings page")

    def _refresh_spotify_oauth_status_label(self):
        """Update the OAuth status label with current token state."""
        if not hasattr(self, 'lbl_spotify_oauth_status'):
            return
        info = spotify_get_personal_token_info()
        status = info.get('status', 'disconnected')
        msg = info.get('message', '')
        color_map = {
            'connected': '#4caf50',
            'revoked': '#f44336',
            'expired': '#ff9800',
            'disconnected': '#aaaaaa',
            'error': '#f44336',
        }
        color = color_map.get(status, '#aaaaaa')
        self.lbl_spotify_oauth_status.setText(f"<span style='color:{color};'>●</span> {msg}")

    def _do_spotify_oauth_flow(self):
        """Kick off the OAuth flow. spotify_start_oauth_flow spawns its own daemon thread
        for the local callback server, so we just call it directly here."""
        self.btn_authorize_spotify.setEnabled(False)
        self.btn_authorize_spotify.setText(self.tr("Authorizing… (check your browser)"))

        def _on_complete(success, message):
            # spotify_start_oauth_flow calls on_complete from its server thread;
            # marshal back to the Qt main thread via singleShot.
            QTimer.singleShot(0, lambda: self._on_oauth_complete(success, message))

        try:
            spotify_start_oauth_flow(callback_port=8888, on_complete=_on_complete)
        except Exception as e:
            self._on_oauth_complete(False, str(e))


    def _on_oauth_complete(self, success, message):
        """Called on the main thread when OAuth flow finishes."""
        self.btn_authorize_spotify.setEnabled(True)
        self.btn_authorize_spotify.setText(self.tr("🔑 Authorize with Spotify"))
        self._refresh_spotify_oauth_status_label()
        if success:
            self.show_status_message(self.tr("✓ Spotify authorized successfully!"))
        else:
            self.show_popup_dialog(self.tr(f"Spotify authorization failed: {message}"))



    def setup_metadata_toggles(self):
        """Add metadata fetching toggle controls to settings page"""
        # Find the parent layout of gb2 (Audio Metadata group box)
        # gb2 is the Audio Metadata section in the settings
        if hasattr(self, 'gb2'):
            parent_layout = self.gb2.parent().layout()

            # Find the index of gb2 in the parent layout
            gb2_index = None
            for i in range(parent_layout.count()):
                item = parent_layout.itemAt(i)
                if item and item.widget() == self.gb2:
                    gb2_index = i
                    break

            if gb2_index is not None:
                # Create the Metadata Options group box
                metadata_options_gb = QGroupBox(self.tr("Spotify Metadata Fetching Options"))
                metadata_options_gb.setStyleSheet("QGroupBox { font-weight: bold; }")
                metadata_options_layout = QVBoxLayout()

                # Separator
                # Add explanatory paragraph
                explanation_label = QLabel(self.tr(
                    "These settings control how much metadata OnTheSpot fetches from Spotify. "
                    "Disabling options reduces API calls, which helps avoid rate limiting (HTTP 429 errors) "
                    "and speeds up downloads. However, some metadata fields will be empty in your downloaded files. "
                    "If you're experiencing rate limit errors, try disabling Audio Metadata and Credits Metadata first."
                ))
                explanation_label.setWordWrap(True)
                explanation_label.setStyleSheet("color: #666; margin-bottom: 10px; font-weight: normal;")
                metadata_options_layout.addWidget(explanation_label)
                # Create checkboxes for metadata options
                self.fetch_artist_metadata = QCheckBox(self.tr("Fetch Full Artist Metadata"))
                self.fetch_artist_metadata.setChecked(config.get('fetch_genre_metadata', True))
                self.fetch_artist_metadata.setLayoutDirection(Qt.LayoutDirection.LeftToRight)
                metadata_options_layout.addWidget(self.fetch_artist_metadata)

                artist_desc = QLabel(self.tr("Retrieves genre data. Adds 1 API call per track."))
                artist_desc.setStyleSheet("color: #666; font-size: 10pt; margin-left: 17px; margin-bottom: 5px;")
                artist_desc.setWordWrap(True)
                metadata_options_layout.addWidget(artist_desc)

                self.fetch_album_metadata = QCheckBox(self.tr("Fetch Full Album Metadata"))
                self.fetch_album_metadata.setChecked(config.get('fetch_extended_album_metadata', True))
                self.fetch_album_metadata.setLayoutDirection(Qt.LayoutDirection.LeftToRight)
                metadata_options_layout.addWidget(self.fetch_album_metadata)

                album_desc = QLabel(self.tr("Retrieves label & copyright information. Adds 1 API call per track."))
                album_desc.setStyleSheet("color: #666; font-size: 10pt; margin-left: 17px; margin-bottom: 5px;")
                album_desc.setWordWrap(True)
                metadata_options_layout.addWidget(album_desc)

                self.fetch_audio_metadata = QCheckBox(self.tr("Fetch Audio Metadata"))
                self.fetch_audio_metadata.setChecked(config.get('fetch_audio_features', True))
                self.fetch_audio_metadata.setLayoutDirection(Qt.LayoutDirection.LeftToRight)
                metadata_options_layout.addWidget(self.fetch_audio_metadata)

                audio_desc = QLabel(self.tr("Retrieves BPM, key, danceability. Adds 1 API call per track."))
                audio_desc.setStyleSheet("color: #666; font-size: 10pt; margin-left: 17px; margin-bottom: 5px;")
                audio_desc.setWordWrap(True)
                metadata_options_layout.addWidget(audio_desc)

                self.fetch_credits_metadata = QCheckBox(self.tr("Fetch Credits Metadata"))
                self.fetch_credits_metadata.setChecked(config.get('fetch_track_credits', True))
                self.fetch_credits_metadata.setLayoutDirection(Qt.LayoutDirection.LeftToRight)
                metadata_options_layout.addWidget(self.fetch_credits_metadata)

                credits_desc = QLabel(self.tr("Retrieves producers & writers. Adds 1 API call per track."))
                credits_desc.setStyleSheet("color: #666; font-size: 10pt; margin-left: 17px; margin-bottom: 5px;")
                credits_desc.setWordWrap(True)
                metadata_options_layout.addWidget(credits_desc)

                metadata_options_gb.setLayout(metadata_options_layout)

                # Insert the new group box before the Audio Metadata section
                parent_layout.insertWidget(gb2_index, metadata_options_gb)
                logger.info("Added metadata toggle controls to settings page")


    def setup_profile_migration_ui(self):
        """Add Profile Export/Import buttons to the settings page"""
        try:
            self.gb_profile = QGroupBox(self.tr("Profile Migration"))
            self.gb_profile_layout = QVBoxLayout()
            self.gb_profile.setLayout(self.gb_profile_layout)
            
            lbl_desc = QLabel(self.tr("Easily move your OnTheSpot database, saved accounts, and settings to another computer."))
            lbl_desc.setWordWrap(True)
            self.gb_profile_layout.addWidget(lbl_desc)
            
            h_layout = QHBoxLayout()
            self.btn_export_profile = QPushButton(self.tr("Export Profile (Backup)"))
            self.btn_export_profile.clicked.connect(self.export_profile)
            self.btn_import_profile = QPushButton(self.tr("Import Profile (Restore)"))
            self.btn_import_profile.clicked.connect(self.import_profile)
            
            h_layout.addWidget(self.btn_export_profile)
            h_layout.addWidget(self.btn_import_profile)
            self.gb_profile_layout.addLayout(h_layout)
            
            try:
                self.settings_scroll_area.widget().layout().addWidget(self.gb_profile)
            except Exception:
                pass
        except Exception as e:
            logger.error(f"Failed to setup profile migration UI: {e}")

    def export_profile(self):
        import shutil
        import os
        from ..otsconfig import config_dir
        
        save_path, _ = QFileDialog.getSaveFileName(
            self, 
            self.tr("Export Profile Backup"), 
            os.path.join(os.path.expanduser("~"), "Desktop", "onthespot_profile.zip"),
            self.tr("Zip Files (*.zip)")
        )
        if not save_path:
            return
            
        try:
            # Force-copy the legacy SuperSync token to the config dir right before zipping
            legacy_path = os.path.expanduser('~/Desktop/SuperSync/app/.spotify_cache')
            cache_path = os.path.join(config_dir(), 'spotify_personal_token.json')
            if os.path.exists(legacy_path):
                shutil.copy2(legacy_path, cache_path)
                logger.info("[MIGRATION] SuperSync token included in profile export.")

            base_name = save_path
            if base_name.endswith('.zip'):
                base_name = base_name[:-4]
                
            shutil.make_archive(base_name, 'zip', config_dir())
            self.show_popup_dialog(self.tr("Profile successfully exported!"))
        except Exception as e:
            self.show_popup_dialog(self.tr(f"Failed to export profile: {e}"))

    def import_profile(self):
        import shutil
        import os
        from ..otsconfig import config_dir
        
        reply = QMessageBox.question(self, self.tr('Import Profile'),
                                     self.tr('This will completely overwrite your current accounts and database. Are you sure?'),
                                     QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
        if reply == QMessageBox.StandardButton.No:
            return
            
        file_path, _ = QFileDialog.getOpenFileName(
            self, 
            self.tr("Select Profile Backup to Import"), 
            os.path.expanduser("~"), 
            self.tr("Zip Files (*.zip)")
        )
        if not file_path:
            return
            
        try:
            shutil.unpack_archive(file_path, config_dir())
            
            # Auto-heal the download path if the username changed on the new machine
            try:
                import json
                cfg_path = os.path.join(config_dir(), "otsconfig.json")
                if os.path.exists(cfg_path):
                    with open(cfg_path, 'r') as f:
                        cfg_data = json.load(f)
                    
                    old_path = cfg_data.get('audio_download_path', '')
                    if old_path and not os.path.exists(old_path):
                        if "Music" in old_path and "OnTheSpot" in old_path:
                            new_path = os.path.join(os.path.expanduser("~"), "Music", "OnTheSpot")
                            cfg_data['audio_download_path'] = new_path
                            with open(cfg_path, 'w') as f:
                                json.dump(cfg_data, f, indent=4)
                            logger.info(f"Auto-healed config path from {old_path} to {new_path}")
            except Exception as inner_e:
                logger.error(f"Failed to auto-heal config during import: {inner_e}")

            self.show_popup_dialog(self.tr("Profile successfully restored!\n\nPlease restart the application, then run an 'Integrity Check' (Settings -> General) to re-link your audio files to the new computer."))
        except Exception as e:
            self.show_popup_dialog(self.tr(f"Failed to import profile: {e}"))


    def language_change(self):
        config.save()
        self.show_popup_dialog(self.tr("The application's language has been changed, please restart the app."))


    def reset_app_config(self):
        config.reset()
        self.show_popup_dialog(self.tr("The application setting was cleared successfully !\n Please restart the application."))


    def select_dir(self, output):
        self.setStyleSheet(config.get('theme'))
        path = QFileDialog.getExistingDirectory(self, 'OnTheSpot - Select Directory', os.path.expanduser("~"))
        if path.strip() != '':
            output.setText(QDir.toNativeSeparators(path))


    def update_tmp_dir(self):
        temp_download_path.clear()
        new_path = self.tmp_dl_root.text()
        if new_path:
            temp_download_path.append(new_path)

    def show_popup_dialog(self, txt, btn_hide=False, download=False):
        # Route download-related messages to non-intrusive status bar
        if download:
            self.show_status_message(str(txt), 5000)
            return
        if btn_hide:
            self.__splash_dialog.btn_close.hide()
        else:
            self.__splash_dialog.btn_close.show()
        self.__splash_dialog.lb_main.setText(str(txt))
        self.__splash_dialog.show()


    def session_load_done(self):
        self.__splash_dialog.hide()
        self.__splash_dialog.btn_close.show()
        self.fill_account_table()
        # On startup: show cached playlists immediately.
        QTimer.singleShot(100, lambda: self.fill_playlists_table(use_cache_only=True))
        # Background sync: refresh playlists from Spotify in background 2s after startup so changes/new playlists appear automatically
        QTimer.singleShot(2000, lambda: self.fill_playlists_table(refresh_cache=True))
        self.show()
        if self.start_url.strip() != '':
            logger.info(f'Session was started with query of {self.start_url}')
            self.tabview.setCurrentIndex(1)
            self.search_term.setText(self.start_url.strip())
            self.fill_search_table()
        self.start_url = ''
        # Seed DB from existing files on disk (background thread)
        QTimer.singleShot(3000, self._run_db_seed)
        # Update Checker
        if config.get("check_for_updates"):
            if not is_latest_release():
                self.show_popup_dialog(self.tr("<p>An update is available at the link below,<p><a style='color: #6495ed;' href='https://github.com/justin025/onthespot/releases/latest'>https://github.com/justin025/onthespot/releases/latest</a>"))

    def _run_db_seed(self):
        """Run DB seeder and greyed-out track auditor in background thread."""
        import threading
        from ..db import seed_download_history, audit_untracked_unavailable_tracks
        from ..utils import sanitize_data
        
        download_root = config.get("audio_download_path")
        playlist_fmt = config.get("playlist_path_formatter")
        
        def _seed():
            try:
                seeded = seed_download_history(download_root, playlist_fmt, sanitize_data) or 0
                token = None
                try:
                    token = get_account_token('spotify')
                except Exception:
                    pass
                separated = audit_untracked_unavailable_tracks(token) or 0
                if seeded > 0 or separated > 0:
                    logger.info(f"[DB SEED] Seeded {seeded} downloaded, separated {separated} greyed-out tracks. Refreshing UI...")
                    QTimer.singleShot(0, lambda: (
                        self.fill_playlists_table(refresh_cache=False),
                        self.fill_unavailable_table()
                    ))
                else:
                    QTimer.singleShot(0, self.fill_unavailable_table)
            except Exception as e:
                logger.error(f"[DB SEED] Background seed failed: {e}")
        
        thread = threading.Thread(target=_seed, daemon=True)
        thread.start()


    def fill_account_table(self):
        # Clear the table
        while self.tbl_sessions.rowCount() > 0:
            self.tbl_sessions.removeRow(0)
        sn = 0
        for account in account_pool:
            sn = sn + 1
            rows = self.tbl_sessions.rowCount()

            radiobutton = QRadioButton()
            radiobutton.clicked.connect(lambda: config.set('active_account_number', self.tbl_sessions.currentRow()))
            if sn == config.get("active_account_number") + 1:
                radiobutton.setChecked(True)

            remove_btn = QPushButton(self.tbl_sessions)
            remove_btn.setIcon(self.get_icon('trash'))
            remove_btn.clicked.connect(self.user_table_remove_click)

            status = QTableWidgetItem(str(account["status"]).title())
            status.setIcon(self.get_icon(account["status"]))

            service = QTableWidgetItem(str(account["service"]).replace('_', ' ').title())
            service.setIcon(self.get_icon(account["service"]))

            self.tbl_sessions.insertRow(rows)
            self.tbl_sessions.setCellWidget(rows, 0, radiobutton)
            self.tbl_sessions.setItem(rows, 1, QTableWidgetItem(account["username"][:22]))
            self.tbl_sessions.setItem(rows, 2, QTableWidgetItem(service))
            self.tbl_sessions.setItem(rows, 3, QTableWidgetItem(str(account["account_type"]).title()))
            self.tbl_sessions.setItem(rows, 4, QTableWidgetItem(account["bitrate"]))
            self.tbl_sessions.setItem(rows, 5, QTableWidgetItem(status))
            self.tbl_sessions.setCellWidget(rows, 6, remove_btn)
        logger.info("Accounts table was populated !")


    def add_item_to_download_list(self, item, item_metadata):
        # Check if this is a failed metadata fetch
        is_metadata_fetch_failure = not item_metadata.get('is_playable', True) and (
            '[FAILED]' in item_metadata.get('title', '') or '[UNAVAILABLE]' in item_metadata.get('title', '')
        )

        # Skip rendering QButtons if they are not in use
        copy_btn = None
        open_btn = None
        locate_btn = None
        delete_btn = None

        # Items
        pbar = QProgressBar()
        pbar.setStyleSheet("""
            QProgressBar {
                border: 1px solid #444;
                border-radius: 5px;
                text-align: center;
                background-color: #2a2a2a;
                color: #ddd;
                font-size: 11px;
                font-weight: bold;
                min-height: 22px;
            }
            QProgressBar::chunk {
                border-radius: 4px;
                background: #555;
            }
        """)
        pbar.setValue(0)
        pbar.setMinimumHeight(30)
        if config.get("download_copy_btn"):
            copy_btn = QPushButton()
            copy_btn.setIcon(self.get_icon('link'))
            copy_btn.setToolTip(self.tr('Copy URL'))
            copy_btn.setMinimumHeight(30)
            copy_btn.hide()
        cancel_btn = QPushButton()
        cancel_btn.setIcon(self.get_icon('stop'))
        cancel_btn.setToolTip(self.tr('Cancel'))
        cancel_btn.setMinimumHeight(30)
        cancel_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        retry_btn = QPushButton()
        retry_btn.setIcon(self.get_icon('retry'))
        retry_btn.setToolTip(self.tr('Retry'))
        retry_btn.setMinimumHeight(30)
        retry_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        retry_btn.hide()
        if config.get("download_open_btn"):
            open_btn = QPushButton()
            open_btn.setIcon(self.get_icon('file'))
            open_btn.setToolTip(self.tr('Open File'))
            open_btn.setMinimumHeight(30)
            open_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            open_btn.hide()
        if config.get("download_locate_btn"):
            locate_btn = QPushButton()
            locate_btn.setIcon(self.get_icon('folder'))
            locate_btn.setToolTip(self.tr('Show in Folder'))
            locate_btn.setMinimumHeight(30)
            locate_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            locate_btn.hide()
        if config.get("download_delete_btn"):
            delete_btn = QPushButton()
            #delete_btn.setText('Delete')
            delete_btn.setIcon(self.get_icon('trash'))
            delete_btn.setToolTip(self.tr('Delete'))
            delete_btn.setMinimumHeight(30)
            delete_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            delete_btn.hide()

        item_by = item_metadata.get('artists') if item_metadata.get('artists') else item_metadata.get('show_name')

        playlist_name = ''
        playlist_by = ''
        if item['parent_category'] == 'playlist':
            item_category = f'Playlist: {item["playlist_name"]}'
            playlist_name = item.get('playlist_name')
            playlist_by = item.get('playlist_by')
        elif item['parent_category'] in ('album', 'show'):
            parent_name = item_metadata.get("album_name") if item_metadata.get("album_name") else item_metadata.get("show_name")
            item_category = f'{item["parent_category"].title()}: {parent_name}'
        else:
            item_category = f'{item["parent_category"].title()}: {item_metadata["title"]}'

        item_service = item["item_service"]
        service_label = QTableWidgetItem(str(item_service).replace('_', ' ').title())
        service_label.setIcon(self.get_icon(item_service))
        service_label.setBackground(QColor(0, 0, 0, 0))

        status_label = QLabel(self.tbl_dl_progress)
        status_label.setText("⏳ Waiting")
        status_label.setStyleSheet("background-color: transparent; color: #888; font-style: italic;")
        actions = DownloadActionsButtons(item['local_id'], item_metadata, pbar, copy_btn, cancel_btn, retry_btn, open_btn, locate_btn, delete_btn)

        rows = self.tbl_dl_progress.rowCount()
        self.tbl_dl_progress.insertRow(rows)
        if item_metadata.get('explicit'):
            title = config.get('explicit_label') + ' ' + item_metadata.get('title')
        else:
            title = item_metadata.get('title')
        if config.get('show_download_thumbnails') and item_metadata.get('image_url'):
            self.tbl_dl_progress.setRowHeight(rows, config.get("thumbnail_size"))
            item_label = LabelWithThumb(title, item_metadata.get('image_url'))
        else:
            item_label = QLabel(self.tbl_dl_progress)
            item_label.setText(title)
            item_label.setAlignment(Qt.AlignmentFlag.AlignLeft)
            item_label.setAlignment(Qt.AlignmentFlag.AlignVCenter)
        item_label.setStyleSheet("background-color: transparent;")

        # Add To List — suspend Qt layout/repaint while inserting to avoid
        # triggering a cascade of resize events that can corrupt the heap.
        self.tbl_dl_progress.setUpdatesEnabled(False)
        self.tbl_dl_progress.setItem(rows, 0, QTableWidgetItem(str(item['local_id'])))
        self.tbl_dl_progress.setCellWidget(rows, 1, item_label)
        self.tbl_dl_progress.setItem(rows, 2, QTableWidgetItem(item_by))
        self.tbl_dl_progress.setItem(rows, 3, QTableWidgetItem(item_category))
        self.tbl_dl_progress.setItem(rows, 4, service_label)
        self.tbl_dl_progress.setCellWidget(rows, 5, status_label)
        self.tbl_dl_progress.setCellWidget(rows, 6, actions)
        self.tbl_dl_progress.setUpdatesEnabled(True)

        # Debounce the visibility scan — restart the 200ms timer on each new row.
        # This replaces the per-row O(n) scan with a single pass after items stop arriving.
        self._visibility_update_timer.start(200)

        with download_queue_lock:
            download_queue[item['local_id']] = {
                'local_id': item['local_id'],
                'available': True,
                "item_service": item["item_service"],
                "item_type": item["item_type"],
                'item_id': item['item_id'],
                'playable_id': item.get('playable_id') or (item_metadata or {}).get('playable_id') or item['item_id'],
                'item_status': 'Waiting',
                "file_path": None,
                'parent_category': item['parent_category'],
                'playlist_id': item.get('playlist_id'),
                'playlist_name': playlist_name,
                'playlist_by': playlist_by,
                'playlist_number': item.get('playlist_number'),
                'item_metadata': item_metadata if not is_metadata_fetch_failure else None,
                "gui": {
                    "item_label": item_label,
                    "status_label": status_label,
                    "progress_bar": pbar,
                    "btn": {
                        'actions': actions,
                        "copy": copy_btn,
                        "cancel": cancel_btn,
                        "retry": retry_btn,
                        "open": open_btn,
                        "locate": locate_btn,
                        "delete": delete_btn
                        }
                    }
                }

            if is_metadata_fetch_failure:
                download_queue[item['local_id']]['item_status'] = 'Unavailable'
                download_queue[item['local_id']]['available'] = False
                status_label.setText(self.tr("Unavailable"))
                pbar.setValue(0)
                cancel_btn.hide()
                retry_btn.hide()
                if copy_btn:
                    copy_btn.show()
                self.fill_unavailable_table()


    # ── Status styling maps ──
    _STATUS_STYLES = {
        'Downloading':       ('color: #2596BE; font-weight: bold;', '\u25b6 Downloading',
                              'QProgressBar::chunk { border-radius:4px; background: qlineargradient(x1:0,y1:0,x2:1,y2:0, stop:0 #1a8fc4, stop:1 #2596BE); }'),
        'Converting':        ('color: #f39c12; font-weight: bold;', '\u2699 Converting',
                              'QProgressBar::chunk { border-radius:4px; background: qlineargradient(x1:0,y1:0,x2:1,y2:0, stop:0 #e67e22, stop:1 #f39c12); }'),
        'Setting Thumbnail': ('color: #f39c12;', '\u2699 Thumbnail',
                              'QProgressBar::chunk { border-radius:4px; background: #f39c12; }'),
        'Getting Lyrics':    ('color: #f39c12;', '\u266b Lyrics',
                              'QProgressBar::chunk { border-radius:4px; background: #f39c12; }'),
        'Adding To M3U':     ('color: #f39c12;', '\u266b M3U',
                              'QProgressBar::chunk { border-radius:4px; background: #f39c12; }'),
        'Downloaded':        ('color: #27ae60; font-weight: bold;', '\u2713 Downloaded',
                              'QProgressBar::chunk { border-radius:4px; background: qlineargradient(x1:0,y1:0,x2:1,y2:0, stop:0 #1e8449, stop:1 #27ae60); }'),
        'Already Exists':    ('color: #27ae60;', '\u2713 Already Exists',
                              'QProgressBar::chunk { border-radius:4px; background: #27ae60; }'),
        'Failed':            ('color: #e74c3c; font-weight: bold;', '\u2717 Failed',
                              'QProgressBar::chunk { border-radius:4px; background: #e74c3c; }'),
        'Unavailable':       ('color: #e67e22;', '\u2298 Greyed-Out',
                              'QProgressBar::chunk { border-radius:4px; background: #95a5a6; }'),
        'Cancelled':         ('color: #95a5a6; font-style: italic;', '\u2014 Cancelled',
                              'QProgressBar::chunk { border-radius:4px; background: #666; }'),
        'Deleted':           ('color: #95a5a6; font-style: italic;', '\u2014 Deleted',
                              'QProgressBar::chunk { border-radius:4px; background: #666; }'),
        'Waiting':           ('color: #888; font-style: italic;', '\u23f3 Waiting',
                              'QProgressBar::chunk { border-radius:4px; background: #555; }'),
    }

    def _apply_status_style(self, item, status_text):
        """Apply color-coded styling to status label and progress bar based on state."""
        style_info = self._STATUS_STYLES.get(status_text)
        if style_info:
            label_css, display_text, pbar_css = style_info
            item['gui']['status_label'].setStyleSheet(f"background-color: transparent; {label_css}")
            item['gui']['status_label'].setText(display_text)
            base_pbar_css = """
                QProgressBar {
                    border: 1px solid #444; border-radius: 5px; text-align: center;
                    background-color: #2a2a2a; color: #ddd; font-size: 11px;
                    font-weight: bold; min-height: 22px;
                }
            """
            item['gui']['progress_bar'].setStyleSheet(base_pbar_css + pbar_css)
        else:
            item['gui']['status_label'].setStyleSheet("background-color: transparent; color: #aaa;")
            item['gui']['status_label'].setText(status_text)

    def _schedule_auto_clear(self, local_id):
        """Schedule a completed download row for auto-removal after a delay."""
        if not config.get('auto_clear_completed', True):
            return
        delay_s = config.get('auto_clear_delay', 8)
        QTimer.singleShot(delay_s * 1000, lambda lid=local_id: self._auto_clear_row(lid))

    def _auto_clear_row(self, local_id):
        """Remove a completed download row from the table (called by timer)."""
        try:
            with download_queue_lock:
                if local_id not in download_queue:
                    return
                if download_queue[local_id]['item_status'] not in ('Downloaded', 'Already Exists'):
                    return
                for row in range(self.tbl_dl_progress.rowCount()):
                    row_item = self.tbl_dl_progress.item(row, 0)
                    if row_item and row_item.text() == local_id:
                        self.tbl_dl_progress.removeRow(row)
                        download_queue.pop(local_id, None)
                        break
        except Exception:
            pass

    def __on_retry_item(self, local_id):
        """Main-thread slot: safely update UI buttons when RetryWorker resets an item to Waiting."""
        with download_queue_lock:
            item = download_queue.get(local_id)
            if item and item.get('gui'):
                item['gui']['status_label'].setText(self.tr("Waiting"))
                item['gui']['btn']['cancel'].show()
                item['gui']['btn']['retry'].hide()

    def update_item_in_download_list(self, item, status, progress):
        self.statistics.setText(self.tr("{0} / {1}").format(config.get('total_downloaded_items'), format_bytes(config.get('total_downloaded_data'))))
        refresh_unavail = False
        playlist_id_to_refresh = item.get('playlist_id')
        with download_queue_lock:
            self._apply_status_style(item, status)
            item['gui']['progress_bar'].setValue(int(float(progress)))
            self.update_table_visibility()
            if item['item_status'] == 'Unavailable':
                item['gui']["btn"]['cancel'].hide()
                if config.get("download_copy_btn"):
                    item['gui']['btn']['copy'].show()
                item['gui']["btn"]['retry'].hide()
                refresh_unavail = True
            elif progress == 0:
                item['gui']["btn"]['cancel'].hide()
                if config.get("download_copy_btn"):
                    item['gui']['btn']['copy'].show()
                item['gui']["btn"]['retry'].show()
            elif progress == 100:
                item['gui']['btn']['cancel'].hide()
                item['gui']['btn']['retry'].hide()
                if config.get("download_copy_btn"):
                    item['gui']['btn']['copy'].show()
                if config.get("download_open_btn"):
                    item['gui']['btn']['open'].show()
                if config.get("download_locate_btn"):
                    item['gui']['btn']['locate'].show()
                if config.get("download_delete_btn"):
                    item['gui']['btn']['delete'].show()
                if item['item_status'] in ('Downloaded', 'Already Exists'):
                    self._schedule_auto_clear(item['local_id'])
            elif progress != 0:
                item['gui']["btn"]['retry'].hide()
                if config.get("download_copy_btn"):
                    item['gui']['btn']['copy'].show()
                item['gui']["btn"]['cancel'].show()

        if refresh_unavail:
            self.fill_unavailable_table()
        if playlist_id_to_refresh and (progress == 100 or refresh_unavail):
            dl, unavail, total = get_playlist_detailed_progress(playlist_id_to_refresh)
            self.update_playlist_progress_ui(playlist_id_to_refresh, dl, unavail, total)


    def remove_completed_from_download_list(self):
        with download_queue_lock:
            check_row = 0
            while check_row < self.tbl_dl_progress.rowCount():
                local_id = self.tbl_dl_progress.item(check_row, 0).text()
                logger.debug(f'Removing Row: {check_row} and mediaid: {local_id}')
                if local_id in download_queue:
                    if download_queue[local_id]['item_status'] in (
                                "Cancelled",
                                "Deleted",
                                "Downloaded",
                                "Already Exists"
                            ):
                        logger.debug(f'Removing Row: {check_row} and mediaid: {local_id}')
                        self.tbl_dl_progress.removeRow(check_row)
                        download_queue.pop(local_id)
                    else:
                        check_row += 1
                else:
                    check_row += 1


    def cancel_all_downloads(self):
        reply = QMessageBox.question(self, self.tr('Cancel All Downloads'),
                                     self.tr('Are you sure you want to cancel all active and waiting downloads?'),
                                     QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
        if reply == QMessageBox.StandardButton.No:
            return
            
        with parsing_lock:
            parsing.clear()
        with pending_lock:
            pending.clear()
        with download_queue_lock:
            row_count = self.tbl_dl_progress.rowCount()
            while row_count > 0:
                for local_id in download_queue.keys():
                    logger.debug(f'Trying to cancel : {local_id}')
                    if download_queue[local_id]['item_status'] == "Waiting":
                        download_queue[local_id]['item_status'] = "Cancelled"
                        download_queue[local_id]['gui']['status_label'].setText(self.tr("Cancelled"))
                        download_queue[local_id]['gui']['progress_bar'].setValue(0)
                        download_queue[local_id]['gui']["btn"]['cancel'].hide()
                        download_queue[local_id]['gui']["btn"]['retry'].show()
                    row_count -= 1
                self.update_table_visibility()


    def retry_cancelled_and_failed_downloads(self):
        reply = QMessageBox.question(self, self.tr('Retry Failed Downloads'),
                                     self.tr('Are you sure you want to retry all failed and cancelled downloads?'),
                                     QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
        if reply == QMessageBox.StandardButton.No:
            return
            
        with download_queue_lock:
            row_count = self.tbl_dl_progress.rowCount()
            while row_count > 0:
                for local_id in download_queue.keys():
                    logger.debug(f'Retrying : {local_id}')
                    if download_queue[local_id]['item_status'] in ("Failed", "Cancelled"):
                        download_queue[local_id]['item_status'] = "Waiting"
                        download_queue[local_id]['available'] = True
                        download_queue[local_id]['gui']['status_label'].setText(self.tr("Waiting"))
                        download_queue[local_id]['gui']["btn"]['cancel'].show()
                        download_queue[local_id]['gui']["btn"]['retry'].hide()
                    row_count -= 1
                self.update_table_visibility()


    def user_table_remove_click(self):
        button = self.sender()
        button_position = button.pos()
        index = self.tbl_sessions.indexAt(button_position).row()

        del account_pool[index]
        accounts = config.get('accounts').copy()
        del accounts[index]
        config.set('accounts', accounts)
        config.save()

        self.tbl_sessions.removeRow(index)
        if config.get('active_account_number') == index or config.get('active_account_number') >= len(account_pool):
            config.set('active_account_number', 0)
            config.save()
            try:
                self.tbl_sessions.cellWidget(0, 0).setChecked(True)
            except AttributeError:
                # Account Table is empty
                pass
        self.show_status_message(self.tr("✓ Account removed successfully"))


    def update_config(self):
        save_config(self)


    def set_login_fields(self):
        self.lb_generic_extractors.hide()

        # Apple Music
        if self.login_service.currentIndex() == 1:
            self.login_username_label.hide()
            self.login_username.hide()
            self.login_password_label.show()
            self.login_password.setPlaceholderText("Enter your media-user-token")
            self.login_password_label.setText(self.tr("Media User Token"))
            self.login_password.show()
            self.btn_login_add.clicked.disconnect()
            self.btn_login_add.show()
            self.btn_login_add.setIcon(QIcon())
            self.btn_login_add.setText(self.tr("Add Account"))
            self.btn_login_add.clicked.connect(lambda:
                (self.show_popup_dialog(self.tr("Account added, please restart the app.")) or True) and
                apple_music_add_account(self.login_password.text()) and
                self.login_password.clear()
                )

        # Bandcamp
        elif self.login_service.currentIndex() == 2:
            self.login_username_label.hide()
            self.login_username.hide()
            self.login_password_label.hide()
            self.login_password.hide()
            self.btn_login_add.clicked.disconnect()
            self.btn_login_add.show()
            self.btn_login_add.setIcon(QIcon())
            self.btn_login_add.setText(self.tr("Add Bandcamp Account"))
            self.btn_login_add.clicked.connect(lambda:
                (self.show_popup_dialog(self.tr("Public account added, please restart the app.\nLogging into personal accounts is currently unsupported, if you have any premium purchases please consider lending it to the dev team.")) or True) and
                bandcamp_add_account()
                )

        # Deezer
        elif self.login_service.currentIndex() == 3:
            self.login_username_label.hide()
            self.login_username.hide()
            self.login_password_label.show()
            self.login_password.setPlaceholderText("Enter your arl")
            self.login_password_label.setText(self.tr("ARL"))
            self.login_password.show()
            self.btn_login_add.clicked.disconnect()
            self.btn_login_add.show()
            self.btn_login_add.setIcon(QIcon())
            self.btn_login_add.setText(self.tr("Add Account"))
            self.btn_login_add.clicked.connect(lambda:
                (self.show_popup_dialog(self.tr("Account added, please restart the app.")) or True) and
                deezer_add_account(self.login_password.text()) and
                self.login_password.clear()
                )

        # Qobuz
        elif self.login_service.currentIndex() == 4:
            self.login_username_label.show()
            self.login_username_label.setText(self.tr("Email"))
            self.login_username.show()
            self.login_username.setPlaceholderText("Enter your email")
            self.login_password_label.show()
            self.login_password_label.setText(self.tr("Password"))
            self.login_password.show()
            self.login_password.setPlaceholderText("Enter your password")
            self.btn_login_add.clicked.disconnect()
            self.btn_login_add.show()
            self.btn_login_add.setIcon(QIcon())
            self.btn_login_add.setText(self.tr("Add Account"))
            self.btn_login_add.clicked.connect(lambda:
                qobuz_add_account(self.login_username.text(), self.login_password.text()) and
                (self.show_popup_dialog(self.tr("Account added, please restart the app.")) or True) and
                self.login_username.clear() and
                self.login_password.clear()
                )

        # Soundcloud
        elif self.login_service.currentIndex() == 5:
            self.login_username_label.hide()
            self.login_username.hide()
            self.login_password_label.show()
            self.login_password_label.setText(self.tr("OAuth Token"))
            self.login_password.show()
            self.login_password.setPlaceholderText("Enter your oauth_token")
            self.btn_login_add.clicked.disconnect()
            self.btn_login_add.show()
            self.btn_login_add.setIcon(QIcon())
            self.btn_login_add.setText(self.tr("Add Account"))
            self.btn_login_add.clicked.connect(lambda:
                (self.show_popup_dialog(self.tr("Account added, please restart the app.")) or True) and
                soundcloud_add_account(oauth_token=self.login_password.text()) and
                self.login_password.clear()
                )

        # Spotify
        elif self.login_service.currentIndex() == 6:
            self.login_username_label.hide()
            self.login_username.hide()
            self.login_password_label.hide()
            self.login_password.hide()
            try:
                self.btn_login_add.clicked.disconnect()
            except TypeError:
                # Default value does not have disconnect
                pass
            self.btn_login_add.show()
            self.btn_login_add.setIcon(QIcon())
            self.btn_login_add.setText(self.tr("Add Spotify Account"))
            self.btn_login_add.clicked.connect(self.add_spotify_account)

        # Tidal
        elif self.login_service.currentIndex() == 7:
            self.login_username_label.hide()
            self.login_username.hide()
            self.login_password_label.hide()
            self.login_password.hide()
            self.btn_login_add.clicked.disconnect()
            self.btn_login_add.show()
            self.btn_login_add.setIcon(QIcon())
            self.btn_login_add.setText(self.tr("Add Tidal Account"))
            self.btn_login_add.clicked.connect(self.add_tidal_account)

        # Youtube Music
        elif self.login_service.currentIndex() == 8:
            self.login_username_label.hide()
            self.login_username.hide()
            self.login_password_label.hide()
            self.login_password.hide()
            self.btn_login_add.clicked.disconnect()
            self.btn_login_add.show()
            self.btn_login_add.setIcon(QIcon())
            self.btn_login_add.setText(self.tr("Add Youtube Music Account"))
            self.btn_login_add.clicked.connect(lambda:
                (self.show_popup_dialog(self.tr("Public account added, please restart the app.")) or True) and
                youtube_music_add_account()
                )

        # Crunchyroll
        elif self.login_service.currentIndex() == 10:
            self.login_username_label.show()
            self.login_username_label.setText(self.tr("Email"))
            self.login_username.show()
            self.login_username.setPlaceholderText("Enter your email")
            self.login_password_label.show()
            self.login_password_label.setText(self.tr("Password"))
            self.login_password.show()
            self.login_password.setPlaceholderText("Enter your password")
            self.btn_login_add.clicked.disconnect()
            self.btn_login_add.show()
            self.btn_login_add.setIcon(QIcon())
            self.btn_login_add.setText(self.tr("Add Account"))
            self.btn_login_add.clicked.connect(lambda:
                (self.show_popup_dialog(self.tr("Account added, please restart the app.")) or True) and
                crunchyroll_add_account(self.login_username.text(), self.login_password.text()) and
                self.login_username.clear() and
                self.login_password.clear()
                )

        # Generic (yt-dlp)
        elif self.login_service.currentIndex() == 11:
            self.groupbox_generic_audio_download_path.show()
            self.lb_generic_extractors.show()
            self.lb_generic_extractors.setText(self.tr("<strong>The following services are officially supported by the Generic Downloader. Even if your website is not officially supported, generic downloader may be able to download media off it anyway.</strong><br>{0}").format('<br>'.join(generic_list_extractors())))
            self.login_username_label.hide()
            self.login_username.hide()
            self.login_password_label.hide()
            self.login_password.hide()
            self.btn_login_add.clicked.disconnect()
            self.btn_login_add.show()
            self.btn_login_add.setIcon(QIcon())
            self.btn_login_add.setText(self.tr("Add Generic Downloader"))
            self.btn_login_add.clicked.connect(lambda:
                (self.show_popup_dialog(self.tr("Generic Downloader added, please restart the app.")) or True) and
                generic_add_account()
                )

    def add_spotify_account(self):
        logger.info('Add spotify account clicked ')
        self.btn_login_add.setText(self.tr("Waiting..."))
        self.btn_login_add.setDisabled(True)
        self.login_service.setDisabled(True)
        self.show_popup_dialog(self.tr("Login Service Started...\nSelect 'OnTheSpot' under devices in the Spotify Desktop App."))
        login_worker = threading.Thread(target=self.add_spotify_account_worker)
        login_worker.daemon = True
        login_worker.start()


    def add_spotify_account_worker(self):
        if spotify_new_session():
            self.show_popup_dialog(self.tr("Account added, please restart the app."))
            self.btn_login_add.setText(self.tr("Please Restart The App"))
            config.set('active_account_number', len(account_pool))
            config.save()
        else:
            self.show_popup_dialog(self.tr("Account already exists."))
            self.btn_login_add.setText(self.tr("Add Account"))
        self.login_service.setDisabled(False)
        self.btn_login_add.setDisabled(False)


    def add_tidal_account(self):
        logger.info('Add spotify account clicked ')
        self.btn_login_add.setText(self.tr("Waiting..."))
        self.btn_login_add.setDisabled(True)
        self.login_service.setDisabled(True)
        device_code, verification_url = tidal_add_account_pt1()
        self.show_popup_dialog(self.tr(f"Login Service Started head to <a style='color: #6495ed;' href='https://{verification_url}'>https://{verification_url}</a> to continue."))
        login_worker = threading.Thread(target=self.add_tidal_account_worker, args=(device_code,))
        login_worker.daemon = True
        login_worker.start()


    def add_tidal_account_worker(self, device_code):
        if tidal_add_account_pt2(device_code):
            self.show_popup_dialog(self.tr("Account added, please restart the app."))
            self.btn_login_add.setText(self.tr("Please Restart The App"))
            config.set('active_account_number', len(account_pool))
            config.save()
        else:
            self.show_popup_dialog(self.tr("Account already exists."))
            self.btn_login_add.setText(self.tr("Add Account"))
        self.login_service.setDisabled(False)
        self.btn_login_add.setDisabled(False)


    def fill_search_table(self):
        while self.tbl_search_results.rowCount() > 0:
            self.tbl_search_results.removeRow(0)
        search_term = self.search_term.text().strip()
        content_types = []
        if self.enable_search_tracks.isChecked():
            content_types.append('track')
        if self.enable_search_playlists.isChecked():
            content_types.append('playlist')
        if self.enable_search_albums.isChecked():
            content_types.append('album')
        if self.enable_search_artists.isChecked():
            content_types.append('artist')
        if self.enable_search_podcasts.isChecked():
            content_types.append('show')
        if self.enable_search_episodes.isChecked():
            content_types.append('episode')
        if self.enable_search_audiobooks.isChecked():
            content_types.append('audiobook')

        # Show a non-intrusive searching indicator
        self.show_status_message(self.tr("🔍 Searching..."), 10000)

        # Launch background worker — UI thread is free immediately
        self._search_worker = SearchWorker(
            search_term,
            content_types,
            filter_tracks=self.f_search_tracks.isChecked(),
            filter_albums=self.f_search_albums.isChecked(),
            filter_artists=self.f_search_artists.isChecked(),
            filter_playlists=self.f_search_playlists.isChecked()
        )
        self._search_worker.finished.connect(self._on_search_finished)
        self._search_worker.error.connect(self._on_search_error)
        self._search_worker.start()

    def _on_search_finished(self, results):
        """Callback when SearchWorker finishes (runs on UI thread)."""
        if results is None:
            self.show_popup_dialog(self.tr("You need to login to at least one account to use this feature."))
            return
        elif results is True:
            self.show_status_message(self.tr("⏳ Item is being parsed and will be added to the download queue shortly."))
            return
        elif results is False and account_pool[config.get('active_account_number')]['service'] == 'generic':
            self.show_popup_dialog(self.tr("Generic Downloader does not support search, please enter a supported url."))
            return
        elif results is False:
            self.show_popup_dialog(self.tr("Invalid item, please check your query or account settings"))
            return

        # Clear the searching indicator
        self.show_status_message(self.tr("✓ Search complete"), 3000)

        def download_btn_clicked(item_name, item_url, item_service, item_type, item_id):
            with parsing_lock:
                parsing[item_id] = {
                    'item_url': item_url,
                    'item_service': item_service,
                    'item_type': item_type,
                    'item_id': item_id,
                    'priority': 2 if item_type == 'track' else 1
                }
            self.show_popup_dialog(self.tr("{0} is being parsed and will be added to the download queue shortly.").format(f"{item_type.title()}: {item_name}"), download=True)

        def copy_btn_clicked(item_url):
            QApplication.clipboard().setText(item_url)
            self.show_popup_dialog(self.tr("The URL has been copied to the clipboard."), download=True)

        for result in results:
            download_btn = QPushButton(self.tbl_search_results)
            download_btn.setIcon(self.get_icon('download'))
            download_btn.setMinimumHeight(30)
            download_btn.setStyleSheet(config.get('theme'))
            download_btn.clicked.connect(lambda x,
                                    item_name=result['item_name'],
                                    item_url=result['item_url'],
                                    item_type=result['item_type'],
                                    item_id=result['item_id'],
                                    item_service=result['item_service']:
                                    download_btn_clicked(item_name, item_url, item_service, item_type, item_id)
                                    )

            copy_btn = QPushButton(self.tbl_search_results)
            copy_btn.setIcon(self.get_icon('link'))
            copy_btn.setMinimumHeight(30)
            copy_btn.setStyleSheet(config.get('theme'))
            copy_btn.clicked.connect(lambda x, item_url=result['item_url']: copy_btn_clicked(item_url))

            btn_layout = QHBoxLayout()
            btn_layout.setContentsMargins(2, 2, 2, 2)
            btn_layout.setSpacing(4)
            btn_layout.addWidget(copy_btn)
            btn_layout.addWidget(download_btn)

            btn_widget = QWidget()
            btn_widget.setStyleSheet("QWidget { background-color: transparent !important; }")
            btn_widget.setLayout(btn_layout)

            service = QTableWidgetItem(result['item_service'].replace('_', ' ').title())
            service.setIcon(self.get_icon(result["item_service"]))

            rows = self.tbl_search_results.rowCount()
            self.tbl_search_results.insertRow(rows)

            if config.get('show_search_thumbnails'):
                self.tbl_search_results.setRowHeight(rows, config.get("thumbnail_size"))
                item_label = LabelWithThumb(result['item_name'], result['item_thumbnail_url'])
            else:
                item_label = QLabel(self.tbl_dl_progress)
                item_label.setText(result['item_name'])
            item_label.setStyleSheet("background-color: transparent;")

            self.tbl_search_results.setCellWidget(rows, 0, item_label)
            self.tbl_search_results.setItem(rows, 1, QTableWidgetItem(str(result['item_by'])))
            self.tbl_search_results.setItem(rows, 2, QTableWidgetItem(result['item_type'].replace('podcast_', '').title()))
            self.tbl_search_results.setItem(rows, 3, service)
            self.tbl_search_results.setCellWidget(rows, 4, btn_widget)
            self.tbl_search_results.horizontalHeader().resizeSection(0, 450)
            self.tbl_search_results.horizontalHeader().resizeSection(4, 100)

    def _on_search_error(self, error_msg):
        """Callback when SearchWorker fails (runs on UI thread)."""
        self.show_popup_dialog(self.tr(error_msg))


    def update_table_visibility(self):
        show_waiting = self.download_queue_show_waiting.isChecked()
        show_failed = self.download_queue_show_failed.isChecked()
        show_unavailable = self.download_queue_show_unavailable.isChecked()
        show_cancelled = self.download_queue_show_cancelled.isChecked()
        show_completed = self.download_queue_show_completed.isChecked()

        for row in range(self.tbl_dl_progress.rowCount()):
            label = self.tbl_dl_progress.cellWidget(row, 5)  # Check the Status column
            if label:
                status = label.text()
                # Use substring matching because status labels have emoji prefixes
                # e.g. "✓ Downloaded", "✗ Failed", "⏳ Waiting"
                hide = False
                if not show_waiting and "Waiting" in status:
                    hide = True
                elif not show_failed and ("Failed" in status or "failed" in status):
                    hide = True
                elif not show_unavailable and ("Unavailable" in status or "Greyed-Out" in status):
                    hide = True
                elif not show_cancelled and ("Cancelled" in status or "Deleted" in status):
                    hide = True
                elif not show_completed and ("Downloaded" in status or "Already Exists" in status):
                    hide = True

                if hide:
                    self.tbl_dl_progress.hideRow(row)
                else:
                    self.tbl_dl_progress.showRow(row)


    def manage_mirror_spotify_playback(self):
        if self.mirror_spotify_playback.isChecked():
            self.mirrorplayback.start()
        else:
            self.mirrorplayback.stop()
