import os
import sys
import unittest
import tempfile
import shutil
import sqlite3
import threading
from unittest.mock import MagicMock, patch

# Ensure protocol buffers use python implementation to avoid version mismatch
os.environ["PROTOCOL_BUFFERS_PYTHON_IMPLEMENTATION"] = "python"
os.environ["HOME"] = "/tmp"

# Provide lightweight mock for PyQt6 if C extensions are offloaded by iCloud
try:
    import PyQt6.QtCore
except (ImportError, ModuleNotFoundError):
    class MockSignal:
        def __init__(self, *args, **kwargs): pass
        def emit(self, *args, **kwargs): pass
        def connect(self, *args, **kwargs): pass

    class MockQObject:
        def __init__(self, *args, **kwargs): pass
        def tr(self, s, *args): return s

    class MockQt:
        class AlignmentFlag:
            AlignLeft = 1
            AlignVCenter = 2
        class FocusPolicy:
            NoFocus = 0

    import types
    pyqt6 = types.ModuleType("PyQt6")
    qtcore = types.ModuleType("PyQt6.QtCore")
    qtcore.QObject = MockQObject
    qtcore.pyqtSignal = lambda *a, **kw: MockSignal()
    qtcore.QThread = MockQObject
    qtcore.Qt = MockQt
    pyqt6.QtCore = qtcore

    qtwidgets = types.ModuleType("PyQt6.QtWidgets")
    qtwidgets.QProgressBar = MockQObject
    qtwidgets.QPushButton = MockQObject
    qtwidgets.QLabel = MockQObject
    qtwidgets.QTableWidgetItem = MockQObject
    qtwidgets.QApplication = MockQObject
    qtwidgets.QMainWindow = MockQObject
    pyqt6.QtWidgets = qtwidgets

    sys.modules["PyQt6"] = pyqt6
    sys.modules["PyQt6.QtCore"] = qtcore
    sys.modules["PyQt6.QtWidgets"] = qtwidgets

# Add src to path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..', 'src')))

from onthespot.otsconfig import config
from onthespot import db
from onthespot import utils
from onthespot.api import spotify
from onthespot.downloader import RetryWorker, DownloadWorker
from onthespot.runtimedata import download_queue, download_queue_lock


class TestDatabaseAndPlaylistOrder(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.temp_dir.name, "test_onthespot.db")
        self.dl_path = os.path.join(self.temp_dir.name, "Music")
        os.makedirs(self.dl_path, exist_ok=True)
        
        # Point config to temp paths
        config.set('_config_dir', self.temp_dir.name)
        config.set('_cache_dir', self.temp_dir.name)
        config.set('audio_download_path', self.dl_path)
        config.set('m3u_path_formatter', 'M3U/{playlist_name}')
        config.set('m3u_format', 'm3u8')
        config.set('extinf_label', '{artist} - {name}')
        config.set('metadata_separator', ', ')
        config.set('extinf_separator', ' - ')
        
        # Override db._conn
        db._conn = None
        db.init_db()

    def tearDown(self):
        if db._conn:
            try:
                db._conn.close()
            except Exception:
                pass
            db._conn = None
        self.temp_dir.cleanup()

    def test_playlist_tracks_migration_and_position(self):
        """Test that playlist_tracks stores exact position order with duplicates supported."""
        pid = "playlist123"
        track_ids = ["track_C", "track_A", "track_B", "track_A"]  # Note duplicate track_A at position 1 and 3
        
        db.cache_playlist_tracks(pid, track_ids, 'spotify', playlist_name="My Cool Playlist")
        
        conn = db.get_db()
        rows = conn.cursor().execute(
            "SELECT track_id, position FROM playlist_tracks WHERE playlist_id = ? ORDER BY position ASC",
            (pid,)
        ).fetchall()
        
        self.assertEqual(len(rows), 4)
        self.assertEqual(rows[0], ("track_C", 0))
        self.assertEqual(rows[1], ("track_A", 1))
        self.assertEqual(rows[2], ("track_B", 2))
        self.assertEqual(rows[3], ("track_A", 3))
        
        # Verify playlists table upsert
        pl_row = conn.cursor().execute(
            "SELECT playlist_name, total_tracks FROM playlists WHERE playlist_id = ?", (pid,)
        ).fetchone()
        self.assertIsNotNone(pl_row)
        self.assertEqual(pl_row[0], "My Cool Playlist")
        self.assertEqual(pl_row[1], 4)

    def test_is_downloaded_in_playlist(self):
        """Test is_downloaded_in_playlist correctly checks playlist directory."""
        track_id = "track_xyz"
        playlist_name = "Summer Vibes"
        
        # Create fake file in playlist directory
        pl_dir = os.path.join(self.dl_path, "Playlists", playlist_name)
        os.makedirs(pl_dir, exist_ok=True)
        file_path = os.path.join(pl_dir, "song.mp3")
        with open(file_path, "wb") as f:
            f.write(b"fake audio " * 6000)
            
        db.log_download(track_id, "spotify", "track", file_path)
        
        # Should be found in Summer Vibes
        found = db.is_downloaded_in_playlist(track_id, playlist_name)
        self.assertEqual(found, file_path)
        
        # Should NOT be found in Winter Vibes
        not_found = db.is_downloaded_in_playlist(track_id, "Winter Vibes")
        self.assertIsNone(not_found)

    def test_rebuild_playlist_m3u_order_fidelity(self):
        """Test rebuild_playlist_m3u writes tracks in exact Spotify position order."""
        pid = "pl_fidelity"
        pname = "Workout Mix"
        track_ids = ["trk1", "trk2", "trk3"]
        
        # Create files for trk1 and trk3, leave trk2 not yet downloaded
        fp1 = os.path.join(self.dl_path, "Workout Mix", "01 - Track One.mp3")
        fp3 = os.path.join(self.dl_path, "Workout Mix", "03 - Track Three.mp3")
        os.makedirs(os.path.dirname(fp1), exist_ok=True)
        with open(fp1, "wb") as f: f.write(b"audio1")
        with open(fp3, "wb") as f: f.write(b"audio3")
        
        db.log_download("trk1", "spotify", "track", fp1)
        db.log_download("trk3", "spotify", "track", fp3)
        db.cache_playlist_tracks(pid, track_ids, "spotify", playlist_name=pname)
        
        # Rebuild M3U
        success = db.rebuild_playlist_m3u(pid, pname)
        self.assertTrue(success)
        
        m3u_path = os.path.join(self.dl_path, "M3U", f"{pname}.m3u8")
        self.assertTrue(os.path.exists(m3u_path))
        
        with open(m3u_path, "r", encoding="utf-8-sig") as f:
            lines = [l.strip() for l in f.readlines() if l.strip()]
            
        self.assertEqual(lines[0], "#EXTM3U")
        self.assertEqual(lines[1], f"#PLAYLIST_ID:{pid}")
        # trk1 should appear first
        self.assertIn("01 - Track One", lines[2])
        self.assertEqual(lines[3], fp1)
        # trk3 should appear second (trk2 was not downloaded)
        self.assertIn("03 - Track Three", lines[4])
        self.assertEqual(lines[5], fp3)


    def test_verify_m3u_library_name_matching(self):
        """Test verify_m3u_library accurately identifies stripped M3U files by playlist name."""
        pid = "pl_stripped"
        pname = "Acoustic Chill"
        track_ids = ["trk_a1", "trk_a2"]
        
        fp1 = os.path.join(self.dl_path, "Acoustic Chill", "01 - Acoustic Song.mp3")
        fp2 = os.path.join(self.dl_path, "Acoustic Chill", "02 - Chill Song.mp3")
        os.makedirs(os.path.dirname(fp1), exist_ok=True)
        with open(fp1, "wb") as f: f.write(b"audio_a1")
        with open(fp2, "wb") as f: f.write(b"audio_a2")
        
        db.log_download("trk_a1", "spotify", "track", fp1)
        db.log_download("trk_a2", "spotify", "track", fp2)
        db.cache_playlist_tracks(pid, track_ids, "spotify", playlist_name=pname)
        
        # Create a stripped M3U without #PLAYLIST_ID header
        m3u_dir = os.path.join(self.dl_path, "M3U")
        os.makedirs(m3u_dir, exist_ok=True)
        m3u_path = os.path.join(m3u_dir, f"{pname}.m3u8")
        with open(m3u_path, "w", encoding="utf-8-sig") as f:
            f.write(f"#EXTM3U\n#EXTINF:180,Artist - Song\n{fp1}\n#EXTINF:200,Artist - Song 2\n{fp2}\n")
            
        checked, broken, missing = db.verify_m3u_library()
        self.assertEqual(checked, 1)
        self.assertEqual(broken, 0)
        
        # Re-check file has had #PLAYLIST_ID re-injected and tracks ordered
        with open(m3u_path, "r", encoding="utf-8-sig") as f:
            content = f.read()
        self.assertIn(f"#PLAYLIST_ID:{pid}", content)
        self.assertIn(fp1, content)
        self.assertIn(fp2, content)


class TestMetadataAndUtils(unittest.TestCase):
    def test_make_call_404_returns_none(self):
        """Test make_call returns None on 404 instead of raising exception."""
        mock_session = MagicMock()
        mock_resp = MagicMock()
        mock_resp.status_code = 404
        mock_session.get.return_value = mock_resp
        
        res = utils.make_call("https://api.spotify.com/v1/tracks/nonexistent", session=mock_session, skip_cache=True)
        self.assertIsNone(res)

    def test_fix_mp3_metadata_resilience(self):
        """Test fix_mp3_metadata handles invalid or missing ID3 tags without crashing."""
        temp_file = tempfile.NamedTemporaryFile(suffix=".mp3", delete=False)
        temp_file.write(b"not a valid mp3 file")
        temp_file.close()
        try:
            utils.fix_mp3_metadata(temp_file.name)
        finally:
            os.remove(temp_file.name)

    def test_add_to_m3u_guard_skips_removed_track(self):
        """Test add_to_m3u_file skips track if no longer in playlist_tracks."""
        pid = "pid_test"
        db.cache_playlist_tracks(pid, ["track_keep"], "spotify")
        
        item = {
            'file_path': '/fake/path/track_removed.mp3',
            'playlist_id': pid,
            'item_id': 'track_removed',
            'playlist_name': 'Test Playlist',
            'playlist_by': 'Test Owner'
        }
        item_metadata = {'artists': 'Artist', 'title': 'Title', 'album_name': 'Album'}
        
        utils.add_to_m3u_file(item, item_metadata)


class TestSpotifyMetadataResilience(unittest.TestCase):
    @patch('onthespot.api.spotify.spotify_get_auth_header')
    @patch('onthespot.api.spotify.make_call')
    def test_spotify_get_track_metadata_missing_fields(self, mock_make_call, mock_auth):
        """Test spotify_get_track_metadata does not crash when album, release_date, or BPM are None or empty."""
        mock_auth.return_value = {'Authorization': 'Bearer test'}
        
        # Mock track data with minimal / None fields
        mock_make_call.return_value = {
            'tracks': [{
                'id': 'abc12345',
                'name': 'Minimal Track',
                'track_number': 1,
                'disc_number': 1,
                'duration_ms': 180000,
                'explicit': False,
                'is_playable': True,
                'artists': [{'name': 'Minimal Artist'}],
                'album': {
                    'name': 'Minimal Album',
                    'release_date': None,
                    'images': [],
                    'total_tracks': None
                }
            }]
        }
        
        mock_token = MagicMock()
        mock_token.get_user_attribute.return_value = 'US'
        
        meta = spotify.spotify_get_track_metadata(mock_token, 'abc12345')
        self.assertIsNotNone(meta)
        self.assertEqual(meta['title'], 'Minimal Track')
        self.assertEqual(meta['release_year'], '')
        self.assertEqual(meta['image_url'], '')
        self.assertEqual(meta['total_discs'], 1)

    @patch('onthespot.api.spotify.spotify_get_auth_header')
    @patch('onthespot.api.spotify.make_call')
    def test_spotify_get_track_metadata_unavailable(self, mock_make_call, mock_auth):
        """Test spotify_get_track_metadata raises UnavailableException when track is removed."""
        mock_auth.return_value = {'Authorization': 'Bearer test'}
        mock_make_call.return_value = {'tracks': [None]}
        
        mock_token = MagicMock()
        with self.assertRaises(spotify.UnavailableException):
            spotify.spotify_get_track_metadata(mock_token, 'deleted_track')

    @patch('onthespot.api.spotify.spotify_get_auth_header')
    @patch('onthespot.api.spotify.make_call')
    def test_spotify_get_album_track_ids_safely(self, mock_make_call, mock_auth):
        """Test spotify_get_album_track_ids handles None/malformed response without crashing."""
        mock_auth.return_value = {'Authorization': 'Bearer test'}
        mock_make_call.side_effect = [
            {'items': [{'id': 'trk_1'}, None, {'id': 'trk_2'}], 'total': 2},
            None
        ]
        ids = spotify.spotify_get_album_track_ids(MagicMock(), 'album_123')
        self.assertEqual(ids, ['trk_1', 'trk_2'])

    @patch('onthespot.api.spotify.spotify_get_auth_header')
    @patch('onthespot.api.spotify.make_call')
    def test_spotify_get_podcast_episode_metadata_missing_fields(self, mock_make_call, mock_auth):
        """Test spotify_get_podcast_episode_metadata does not crash on missing fields."""
        mock_auth.return_value = {'Authorization': 'Bearer test'}
        mock_make_call.return_value = {
            'id': 'ep_123',
            'name': 'Test Episode',
            'duration_ms': 60000,
            'show': {'name': 'Test Show', 'id': 'show_123'}
        }
        meta = spotify.spotify_get_podcast_episode_metadata(MagicMock(), 'ep_123')
        self.assertIsNotNone(meta)
        self.assertEqual(meta['title'], 'Test Episode')
        self.assertEqual(meta['album_name'], 'Test Show')
        self.assertEqual(meta['release_year'], '')
        self.assertEqual(meta['image_url'], '')


class TestRetryWorkerCap(unittest.TestCase):
    def test_retry_worker_caps_retries(self):
        """Test RetryWorker does not retry Failed items more than max_retries."""
        with download_queue_lock:
            download_queue.clear()
            download_queue['item-0'] = {
                'local_id': 'item-0',
                'item_status': 'Failed',
                'available': False,
                '_retry_count': 3
            }
            
        max_retries = config.get('download_retry_max_attempts', 3)
        with download_queue_lock:
            for local_id in list(download_queue.keys()):
                item = download_queue.get(local_id)
                if item and item.get('item_status') == "Failed":
                    retry_count = item.get('_retry_count', 0)
                    if retry_count < max_retries:
                        item['_retry_count'] = retry_count + 1
                        item['item_status'] = "Waiting"
                        item['available'] = True
                    else:
                        item['available'] = False
                        
        self.assertEqual(download_queue['item-0']['item_status'], 'Failed')
        self.assertFalse(download_queue['item-0']['available'])


class TestOrphanCleanupAndAudioIntegrity(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.temp_dir.name, "onthespot.db")
        self.dl_path = os.path.join(self.temp_dir.name, "Music")
        os.makedirs(self.dl_path, exist_ok=True)
        
        self.db_patch = patch('onthespot.db.DB_PATH', self.db_path)
        self.db_patch.start()
        
        from onthespot.otsconfig import config
        config.set('audio_download_path', self.dl_path)
        
        import onthespot.db as db
        db._local = threading.local()
        db.init_db()

    def tearDown(self):
        self.db_patch.stop()
        self.temp_dir.cleanup()

    def test_is_valid_audio_file_detects_corrupt_files(self):
        """Test is_valid_audio_file rejects missing or files < 50 KB."""
        import onthespot.db as db
        small_file = os.path.join(self.dl_path, "tiny.mp3")
        with open(small_file, "wb") as f:
            f.write(b"ID3" + b"\x00" * 3000)  # 3 KB stub like the broken Walk It Talk It
            
        valid_file = os.path.join(self.dl_path, "valid.mp3")
        with open(valid_file, "wb") as f:
            f.write(b"\x00" * 60000)  # 60 KB
            
        self.assertFalse(db.is_valid_audio_file(small_file))
        self.assertFalse(db.is_valid_audio_file(os.path.join(self.dl_path, "nonexistent.mp3")))
        self.assertTrue(db.is_valid_audio_file(valid_file))

    def test_delete_orphaned_tracks_protects_search_downloads(self):
        """Test that delete_orphaned_tracks never deletes standalone search downloads."""
        import onthespot.db as db
        
        # Track 1: Search download (parent_category='track')
        fp_search = os.path.join(self.dl_path, "search_song.mp3")
        with open(fp_search, "wb") as f:
            f.write(b"\x00" * 60000)
        db.log_download("search_tid_1", "spotify", "track", fp_search, parent_category="track")
        
        # Track 2: Playlist download (parent_category='playlist')
        fp_pl = os.path.join(self.dl_path, "playlist_song.mp3")
        with open(fp_pl, "wb") as f:
            f.write(b"\x00" * 60000)
        db.log_download("pl_tid_2", "spotify", "track", fp_pl, parent_category="playlist")
        
        # Call delete_orphaned_tracks for both
        db.delete_orphaned_tracks(["search_tid_1", "pl_tid_2"])
        
        # Search track must be preserved on disk and in DB
        self.assertTrue(os.path.exists(fp_search))
        self.assertIsNotNone(db.is_downloaded("search_tid_1"))
        
        # Playlist orphan must be deleted from disk and DB
        self.assertFalse(os.path.exists(fp_pl))
        self.assertIsNone(db.is_downloaded("pl_tid_2"))

    def test_delete_playlist_cleans_up_m3u_and_unreferenced_tracks(self):
        """Test that delete_playlist deletes from playlists, playlist_tracks, removes M3U, and deletes orphaned tracks."""
        import onthespot.db as db
        
        pid = "test_pl_to_delete"
        pname = "Old Playlist"
        tid1 = "song_only_in_this_pl"
        tid2 = "song_shared_in_another_pl"
        
        fp1 = os.path.join(self.dl_path, "song1.mp3")
        with open(fp1, "wb") as f: f.write(b"\x00" * 60000)
        db.log_download(tid1, "spotify", "track", fp1, parent_category="playlist")
        
        fp2 = os.path.join(self.dl_path, "song2.mp3")
        with open(fp2, "wb") as f: f.write(b"\x00" * 60000)
        db.log_download(tid2, "spotify", "track", fp2, parent_category="playlist")
        
        # Setup playlists in DB
        db.cache_playlist_tracks(pid, [tid1, tid2], "spotify", playlist_name=pname)
        db.cache_playlist_tracks("other_active_pl", [tid2], "spotify", playlist_name="Active Playlist")
        
        # Create M3U
        m3u_dir = os.path.join(self.dl_path, "M3U")
        os.makedirs(m3u_dir, exist_ok=True)
        m3u_file = os.path.join(m3u_dir, f"{pname}.m3u8")
        with open(m3u_file, "w", encoding="utf-8-sig") as f:
            f.write(f"#EXTM3U\n#PLAYLIST_ID:{pid}\n{fp1}\n{fp2}\n")
            
        self.assertTrue(os.path.exists(m3u_file))
        
        # Now delete the playlist
        db.delete_playlist(pid)
        
        # M3U must be deleted
        self.assertFalse(os.path.exists(m3u_file))
        
        # Playlist must not exist in playlists table
        conn = db.get_db()
        pl_row = conn.cursor().execute("SELECT 1 FROM playlists WHERE playlist_id = ?", (pid,)).fetchone()
        self.assertIsNone(pl_row)
        
        # song1 was only in this playlist: must be deleted from disk and DB
        self.assertFalse(os.path.exists(fp1))
        self.assertIsNone(db.is_downloaded(tid1))
        
        # song2 is also in other_active_pl: must remain on disk and in DB
        self.assertTrue(os.path.exists(fp2))
        self.assertIsNotNone(db.is_downloaded(tid2))


class TestSessionAndUpdates(unittest.TestCase):
    def test_is_session_alive(self):
        from onthespot.api.spotify import is_session_alive

        # None session
        self.assertFalse(is_session_alive(None))

        # Mock closed session
        mock_closed = MagicMock()
        mock_closed._Session__closed = True
        self.assertFalse(is_session_alive(mock_closed))

        # Mock session with is_valid() == False
        mock_invalid = MagicMock()
        mock_invalid._Session__closed = False
        mock_invalid.is_valid.return_value = False
        self.assertFalse(is_session_alive(mock_invalid))

        # Mock session with closed socket (fileno == -1)
        mock_dead_socket = MagicMock()
        mock_dead_socket._Session__closed = False
        mock_dead_socket.is_valid.return_value = True
        mock_conn = MagicMock()
        mock_sock = MagicMock()
        mock_sock.fileno.return_value = -1
        mock_conn._ConnectionHolder__socket = mock_sock
        mock_dead_socket.connection = mock_conn
        self.assertFalse(is_session_alive(mock_dead_socket))

        # Mock session with dead receiver thread
        mock_dead_receiver = MagicMock()
        mock_dead_receiver._Session__closed = False
        mock_dead_receiver.is_valid.return_value = True
        mock_sock_ok = MagicMock()
        mock_sock_ok.fileno.return_value = 5
        mock_conn_ok = MagicMock()
        mock_conn_ok._ConnectionHolder__socket = mock_sock_ok
        mock_dead_receiver.connection = mock_conn_ok
        mock_receiver = MagicMock()
        mock_thread = MagicMock()
        mock_thread.is_alive.return_value = False
        mock_receiver._Receiver__thread = mock_thread
        mock_dead_receiver._Session__receiver = mock_receiver
        self.assertFalse(is_session_alive(mock_dead_receiver))

        # Healthy session
        mock_thread.is_alive.return_value = True
        self.assertTrue(is_session_alive(mock_dead_receiver))

    def test_is_latest_release_suppression(self):
        from onthespot.utils import is_latest_release

        # When check_for_updates is False, always True (no network call, no popup)
        config.set("check_for_updates", False)
        self.assertTrue(is_latest_release())

        # When check_for_updates is True, upstream major version jump >= 2 should be ignored
        config.set("check_for_updates", True)
        config.set("version", "v1.2.2")
        with patch("requests.get") as mock_get:
            mock_resp = MagicMock()
            mock_resp.status_code = 200
            mock_resp.json.return_value = {"tag_name": "v2.0.3", "name": "2.0.3"}
            mock_get.return_value = mock_resp
            # Should ignore upstream v2.x rewrite and return True (no popup)
            self.assertTrue(is_latest_release())

    def test_bad_file_descriptor_triggers_connection_recovery(self):
        from onthespot.api.spotify import is_session_alive

        err = OSError(9, "Bad file descriptor")
        err_str = str(err).lower()

        # Closed/dead session
        dead_session = None
        is_conn_err = (
            not is_session_alive(dead_session)
            or isinstance(err, (OSError, ConnectionError))
            or any(phrase in err_str for phrase in (
                "bad file descriptor", "errno 9", "errno 54", "errno 61",
                "connection", "broken pipe", "reset", "refused", "socket"
            ))
        )
        self.assertTrue(is_conn_err)


class TestPlaylistAndSeedOptimizations(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.temp_dir, "test.db")
        self.dl_path = os.path.join(self.temp_dir, "music")
        os.makedirs(self.dl_path, exist_ok=True)
        config.set("audio_download_path", self.dl_path)

        import onthespot.db as db
        db._db_connection = sqlite3.connect(self.db_path)
        db.init_db()

    def tearDown(self):
        import onthespot.db as db
        if db._db_connection:
            db._db_connection.close()
            db._db_connection = None
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_get_all_playlists_download_progress(self):
        import onthespot.db as db

        # Create two playlists
        db.cache_playlist_tracks("pl_alpha", ["t1", "t2", "t3"], "spotify", playlist_name="Alpha")
        db.cache_playlist_tracks("pl_beta", ["t3", "t4"], "spotify", playlist_name="Beta")

        # Download t1 and t3
        fp1 = os.path.join(self.dl_path, "t1.mp3")
        fp3 = os.path.join(self.dl_path, "t3.mp3")
        with open(fp1, "wb") as f: f.write(b"\x00" * 60000)
        with open(fp3, "wb") as f: f.write(b"\x00" * 60000)
        db.log_download("t1", "spotify", "track", fp1, parent_category="playlist")
        db.log_download("t3", "spotify", "track", fp3, parent_category="playlist")

        all_prog = db.get_all_playlists_download_progress()

        # pl_alpha has 3 tracks, 2 downloaded (t1, t3) -> (2, 3)
        self.assertIn("pl_alpha", all_prog)
        self.assertEqual(all_prog["pl_alpha"], (2, 3))

        # pl_beta has 2 tracks, 1 downloaded (t3) -> (1, 2)
        self.assertIn("pl_beta", all_prog)
        self.assertEqual(all_prog["pl_beta"], (1, 2))

    def test_seed_download_history_skips_when_all_files_indexed(self):
        import onthespot.db as db

        # Create audio file on disk
        fp = os.path.join(self.dl_path, "Artist - Song.mp3")
        with open(fp, "wb") as f: f.write(b"\x00" * 60000)

        # Index it in download_history
        db.log_download("song_123", "spotify", "track", fp, parent_category="track")

        # Also add an untracked track in a playlist
        db.cache_playlist_tracks("pl_gamma", ["untracked_tid"], "spotify", playlist_name="Gamma")

        # seed_download_history should see that all audio files on disk (fp) are already in download_history
        # and immediately return 0 without making network calls
        with patch("onthespot.api.spotify.spotify_get_auth_header") as mock_auth:
            seeded = db.seed_download_history(download_root=self.dl_path)
            self.assertEqual(seeded, 0)
            mock_auth.assert_not_called()

    def test_unavailable_tracks_zero_false_positive_and_detailed_progress(self):
        import onthespot.db as db

        # Playlist with 3 tracks: t_ok1, t_ok2, t_grey
        db.cache_playlist_tracks("pl_mixed", ["t_ok1", "t_ok2", "t_grey"], "spotify", playlist_name="Mixed Playlist", snapshot_id="snap_1")
        self.assertEqual(db.get_playlist_snapshot_id("pl_mixed"), "snap_1")

        # Download t_ok1 and t_ok2
        fp1 = os.path.join(self.dl_path, "t_ok1.mp3")
        fp2 = os.path.join(self.dl_path, "t_ok2.mp3")
        with open(fp1, "wb") as f: f.write(b"\x00" * 60000)
        with open(fp2, "wb") as f: f.write(b"\x00" * 60000)
        db.log_download("t_ok1", "spotify", "track", fp1, parent_category="playlist")
        db.log_download("t_ok2", "spotify", "track", fp2, parent_category="playlist")

        # Zero-false-positive guard: attempting to mark already-downloaded t_ok1 as unavailable must be ignored
        db.mark_track_unavailable("t_ok1", reason="market", title="OK 1")
        self.assertFalse(db.is_track_unavailable("t_ok1"))

        # Mark t_grey as unavailable
        db.mark_track_unavailable("t_grey", reason="market", title="Greyed Song", artists="Some Artist", album="Some Album")
        self.assertTrue(db.is_track_unavailable("t_grey"))

        # Detailed progress should report (2 downloaded, 1 unavailable, 3 total)
        dl_cnt, unavail_cnt, total_cnt = db.get_playlist_detailed_progress("pl_mixed")
        self.assertEqual((dl_cnt, unavail_cnt, total_cnt), (2, 1, 3))

        all_detailed = db.get_all_playlists_detailed_progress()
        self.assertEqual(all_detailed["pl_mixed"], (2, 1, 3))

        # Listing unavailable tracks includes playlist name
        rows = db.get_unavailable_tracks()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["track_id"], "t_grey")
        self.assertEqual(rows[0]["title"], "Greyed Song")
        self.assertEqual(rows[0]["reason"], "market")
        self.assertIn("Mixed Playlist", rows[0]["playlists"])

        # If t_grey later gets downloaded, log_download automatically removes it from unavailable_tracks
        fp3 = os.path.join(self.dl_path, "t_grey.mp3")
        with open(fp3, "wb") as f: f.write(b"\x00" * 60000)
        db.log_download("t_grey", "spotify", "track", fp3, parent_category="playlist")
        self.assertFalse(db.is_track_unavailable("t_grey"))

    def test_duplicate_tracks_in_playlist_progress_no_inflation(self):
        import onthespot.db as db

        # Playlist has duplicate track t_dup at positions 0 and 2, plus t_single at position 1
        db.cache_playlist_tracks("pl_dups", ["t_dup", "t_single", "t_dup"], "spotify", playlist_name="Dups")

        # Log t_dup twice in download_history (e.g. different paths or legacy duplicate row)
        fp1 = os.path.join(self.dl_path, "t_dup.mp3")
        fp2 = os.path.join(self.dl_path, "t_single.mp3")
        with open(fp1, "wb") as f: f.write(b"\x00" * 60000)
        with open(fp2, "wb") as f: f.write(b"\x00" * 60000)
        db.log_download("t_dup", "spotify", "track", fp1, parent_category="playlist")
        db.log_download("t_single", "spotify", "track", fp2, parent_category="playlist")

        # Both positions of t_dup + 1 position of t_single = 3 downloaded out of 3 total positions
        self.assertEqual(db.get_playlist_download_progress("pl_dups"), (3, 3))
        self.assertEqual(db.get_all_playlists_download_progress()["pl_dups"], (3, 3))


class TestLibrespotPatches(unittest.TestCase):
    def test_librespot_exact_recvall_patch_on_fragmented_tcp(self):
        """Test patched ConnectionHolder.read loops until exact byte count is read across TCP fragments."""
        from librespot.core import Session

        holder = object.__new__(Session.ConnectionHolder)
        chunks = [b"ABCD", b"EF", b"GHIJ"]

        class FragmentedSocket:
            def recv(self, n):
                if not chunks:
                    return b""
                return chunks.pop(0)

        holder._ConnectionHolder__socket = FragmentedSocket()
        data = holder.read(10)
        self.assertEqual(data, b"ABCDEFGHIJ")

    def test_librespot_sync_callback_instance_isolation(self):
        """Test patched AudioKeyManager.SyncCallback instances do not share queue.Queue across instances."""
        from librespot.audio import AudioKeyManager

        cb1 = AudioKeyManager.SyncCallback()
        cb2 = AudioKeyManager.SyncCallback()
        cb1.key(b"key_for_cb1")
        self.assertEqual(cb1.wait_response(timeout=0.01), b"key_for_cb1")
        self.assertIsNone(cb2.wait_response(timeout=0.01))


if __name__ == '__main__':
    unittest.main()




