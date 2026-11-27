import sqlite3
import os
import threading
import time
from .otsconfig import config_dir
from .runtimedata import get_logger

logger = get_logger("db")

DB_PATH = os.path.join(config_dir(), "onthespot.db")

_local = threading.local()
_conn = None
_db_connection = None

# M3U rebuild throttle: when downloading many tracks from the same playlist,
# only rebuild the M3U file at most once every N seconds per playlist.
_M3U_REBUILD_COOLDOWN_S = 5.0
_m3u_last_rebuild: dict = {}   # playlist_id -> last rebuild epoch
_m3u_rebuild_lock = threading.Lock()


def get_db():
    """Get a thread-local SQLite connection (reused within same thread)."""
    global _conn, _db_connection
    if _db_connection is not None:
        return _db_connection
    if _conn is not None:
        return _conn

    target_path = DB_PATH
    try:
        from .otsconfig import config
        custom_cfg_dir = config.get("_config_dir")
        if custom_cfg_dir and os.path.isdir(custom_cfg_dir):
            candidate = os.path.join(custom_cfg_dir, "test_onthespot.db")
            if target_path == os.path.join(config_dir(), "onthespot.db"):
                target_path = candidate
    except Exception:
        pass

    current_path = getattr(_local, "db_path", None)
    if not hasattr(_local, "conn") or _local.conn is None or current_path != target_path:
        if hasattr(_local, "conn") and _local.conn is not None:
            try:
                _local.conn.close()
            except Exception:
                pass
        os.makedirs(os.path.dirname(target_path), exist_ok=True)
        _local.conn = sqlite3.connect(target_path, timeout=30.0, check_same_thread=False)
        _local.db_path = target_path
        _local.conn.execute("PRAGMA journal_mode=WAL;")
        _local.conn.execute("PRAGMA synchronous = NORMAL;")
        _local.conn.execute("PRAGMA temp_store = MEMORY;")
        _local.conn.execute("PRAGMA mmap_size = 3000000000;")
        _local.conn.execute("PRAGMA foreign_keys = ON;")
    return _local.conn


def init_db():
    try:
        conn = get_db()
        # Check if migration needed (old single-PK schema for download_history)
        cols = conn.execute("PRAGMA table_info(download_history)").fetchall()
        needs_dh_migration = cols and not any(c[5] > 0 and c[1] == "file_path" for c in cols)
        if needs_dh_migration:
            logger.info("Migrating download_history to new schema (composite primary key)...")
            conn.execute("ALTER TABLE download_history RENAME TO download_history_old")
            conn.execute("""
            CREATE TABLE IF NOT EXISTS download_history (
                item_id TEXT,
                service TEXT,
                item_type TEXT,
                file_path TEXT,
                timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (item_id, file_path)
            )
            """)
            conn.execute("""
                INSERT OR IGNORE INTO download_history (item_id, service, item_type, file_path, timestamp)
                SELECT item_id, service, item_type, file_path, timestamp FROM download_history_old
            """)
            conn.execute("DROP TABLE download_history_old")
            conn.commit()
            logger.info("download_history migration complete.")

        conn.execute("""
            CREATE TABLE IF NOT EXISTS download_history (
                item_id TEXT,
                service TEXT,
                item_type TEXT,
                file_path TEXT,
                timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (item_id, file_path)
            )
        """)

        # Migrate: add parent_category column if missing (tracks playlist vs search origin)
        dh_cols = conn.execute("PRAGMA table_info(download_history)").fetchall()
        has_parent_category = any(c[1] == "parent_category" for c in dh_cols)
        if not has_parent_category:
            try:
                conn.execute("ALTER TABLE download_history ADD COLUMN parent_category TEXT DEFAULT 'playlist'")
                conn.commit()
            except Exception as e:
                logger.warning(f"parent_category migration failed (may already exist): {e}")

        # Check if migration needed for playlist_tracks (add position column and PRIMARY KEY(playlist_id, position))
        pt_cols = conn.execute("PRAGMA table_info(playlist_tracks)").fetchall()
        has_position = pt_cols and any(c[1] == "position" for c in pt_cols)
        if pt_cols and not has_position:
            logger.info("Migrating playlist_tracks to schema with explicit position ordering...")
            conn.execute("ALTER TABLE playlist_tracks RENAME TO playlist_tracks_old")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS playlist_tracks (
                    playlist_id TEXT,
                    track_id TEXT,
                    service TEXT,
                    position INTEGER DEFAULT 0,
                    timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (playlist_id, position)
                )
            """)
            conn.execute("""
                INSERT OR IGNORE INTO playlist_tracks (playlist_id, track_id, service, position, timestamp)
                SELECT playlist_id, track_id, service, rowid, timestamp FROM playlist_tracks_old
            """)
            conn.execute("DROP TABLE playlist_tracks_old")
            conn.commit()
            logger.info("playlist_tracks migration complete.")

        conn.execute("""
            CREATE TABLE IF NOT EXISTS playlist_tracks (
                playlist_id TEXT,
                track_id TEXT,
                service TEXT,
                position INTEGER DEFAULT 0,
                timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (playlist_id, position)
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS playlists (
                playlist_id TEXT PRIMARY KEY,
                playlist_name TEXT,
                service TEXT,
                total_tracks INTEGER DEFAULT 0,
                snapshot_id TEXT DEFAULT '',
                updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
            )
        """)

        pl_cols = conn.execute("PRAGMA table_info(playlists)").fetchall()
        if pl_cols and not any(c[1] == "snapshot_id" for c in pl_cols):
            try:
                conn.execute("ALTER TABLE playlists ADD COLUMN snapshot_id TEXT DEFAULT ''")
                conn.commit()
            except Exception:
                pass

        # Separated unavailable / greyed-out tracks table (never modifies Spotify playlists)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS unavailable_tracks (
                track_id TEXT PRIMARY KEY,
                service TEXT DEFAULT 'spotify',
                title TEXT DEFAULT '',
                artists TEXT DEFAULT '',
                album TEXT DEFAULT '',
                reason TEXT DEFAULT 'Unavailable / Greyed Out on Spotify',
                detected_at DATETIME DEFAULT CURRENT_TIMESTAMP
            )
        """)

        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_download_history_item_id
            ON download_history(item_id)
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_download_history_file_path
            ON download_history(file_path)
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_playlist_tracks_pid_pos
            ON playlist_tracks(playlist_id, position)
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_playlist_tracks_tid
            ON playlist_tracks(track_id)
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_playlists_name
            ON playlists(playlist_name)
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_unavailable_tracks_tid
            ON unavailable_tracks(track_id)
        """)
        conn.commit()

        # Always purge leftover crash temp files at startup
        try:
            cleanup_orphaned_temp_files()
        except Exception:
            pass

    except Exception as e:
        logger.error(f"Failed to initialize database: {e}")
        return None


def cleanup_orphaned_temp_files():
    """Remove orphaned temp files (prefixed with ~) from previous crashes."""
    from .otsconfig import config
    count = 0
    for root_key in ("audio_download_path", "video_download_path"):
        root_dir = config.get(root_key)
        if not root_dir or not os.path.exists(root_dir):
            continue
        try:
            for dirpath, _, files in os.walk(root_dir):
                for fname in files:
                    if fname.startswith("~") or fname.endswith(".tmp"):
                        fpath = os.path.join(dirpath, fname)
                        try:
                            os.remove(fpath)
                            logger.info(f"[STARTUP CLEANUP] Removed orphaned temp file: {fpath}")
                            count += 1
                        except OSError as e:
                            logger.warning(f"[STARTUP CLEANUP] Could not remove {fpath}: {e}")
        except Exception as e:
            logger.error(f"[STARTUP CLEANUP] Error scanning {root_dir}: {e}")
    logger.info(f"[STARTUP CLEANUP] Removed {count} orphaned temp file(s) from previous session")


_MIN_AUDIO_FILE_SIZE = 51_200  # 50 KB


def is_valid_audio_file(file_path, min_size=_MIN_AUDIO_FILE_SIZE):
    """Return True only if file_path exists on disk AND is at least min_size bytes."""
    if not file_path:
        return False
    try:
        return os.path.isfile(file_path) and os.path.getsize(file_path) >= min_size
    except OSError:
        return False


def log_download(item_id, service, item_type, file_path, parent_category="playlist"):
    try:
        conn = get_db()
        conn.execute("""
            INSERT OR REPLACE INTO download_history (item_id, service, item_type, file_path, parent_category)
            VALUES (?, ?, ?, ?, ?)
        """, (item_id, service, item_type, file_path, parent_category))
        # If this track was previously marked unavailable, clear it now that it is downloaded
        conn.execute("DELETE FROM unavailable_tracks WHERE track_id = ?", (item_id,))
        conn.commit()
    except Exception as e:
        logger.error(f"Failed to log download for {item_id}: {e}")


def mark_track_unavailable(track_id, service="spotify", title="", artists="", album="", reason="Unavailable / Greyed Out on Spotify"):
    """
    Record a verified greyed-out / delisted track in unavailable_tracks so it is
    cleanly separated from active download failures and not endlessly re-queued.

    Zero-false-positive guard: if the track is already downloaded on disk, never mark it unavailable.
    """
    if not track_id:
        return False
    if is_downloaded(track_id):
        return False
    try:
        conn = get_db()
        conn.execute("""
            INSERT INTO unavailable_tracks (track_id, service, title, artists, album, reason, detected_at)
            VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(track_id) DO UPDATE SET
                title = CASE WHEN excluded.title != '' THEN excluded.title ELSE unavailable_tracks.title END,
                artists = CASE WHEN excluded.artists != '' THEN excluded.artists ELSE unavailable_tracks.artists END,
                album = CASE WHEN excluded.album != '' THEN excluded.album ELSE unavailable_tracks.album END,
                reason = excluded.reason,
                detected_at = CURRENT_TIMESTAMP
        """, (track_id, service, title or "", artists or "", album or "", reason or "Unavailable / Greyed Out on Spotify"))
        conn.commit()
        logger.info(f"[UNAVAILABLE SEPARATED] Track '{track_id}' ({title} - {artists}) marked unavailable: {reason}")
        return True
    except Exception as e:
        logger.error(f"Failed to mark track {track_id} as unavailable: {e}")
        return False


def unmark_track_unavailable(track_id):
    """Remove a track from unavailable_tracks (e.g. when user requests re-verification)."""
    if not track_id:
        return
    try:
        conn = get_db()
        conn.execute("DELETE FROM unavailable_tracks WHERE track_id = ?", (track_id,))
        conn.commit()
    except Exception as e:
        logger.error(f"Failed to unmark unavailable track {track_id}: {e}")


def clear_unavailable_tracks(playlist_id=None):
    """Clear unavailable track records globally or for a specific playlist."""
    try:
        conn = get_db()
        if playlist_id:
            conn.execute("""
                DELETE FROM unavailable_tracks
                WHERE track_id IN (SELECT track_id FROM playlist_tracks WHERE playlist_id = ?)
            """, (playlist_id,))
        else:
            conn.execute("DELETE FROM unavailable_tracks")
        conn.commit()
    except Exception as e:
        logger.error(f"Failed to clear unavailable tracks: {e}")


def is_track_unavailable(track_id):
    """Return True if track_id is recorded in unavailable_tracks and not downloaded on disk."""
    if not track_id:
        return False
    try:
        conn = get_db()
        row = conn.cursor().execute(
            """
            SELECT 1 FROM unavailable_tracks u
            WHERE u.track_id = ?
              AND NOT EXISTS (SELECT 1 FROM download_history d WHERE d.item_id = u.track_id)
            LIMIT 1
            """,
            (track_id,)
        ).fetchone()
        return row is not None
    except Exception:
        return False


def get_unavailable_tracks(playlist_id=None):
    """
    Return a list of dicts describing all separated unavailable/greyed-out tracks,
    including which playlists they appear in.
    """
    try:
        conn = get_db()
        cur = conn.cursor()
        if playlist_id:
            rows = cur.execute("""
                SELECT
                    u.track_id,
                    u.service,
                    u.title,
                    u.artists,
                    u.album,
                    u.reason,
                    u.detected_at,
                    COALESCE(pl.playlist_name, pt.playlist_id, 'Unknown Playlist') as playlist_name,
                    pt.playlist_id,
                    pt.position
                FROM unavailable_tracks u
                INNER JOIN playlist_tracks pt ON u.track_id = pt.track_id
                LEFT JOIN playlists pl ON pt.playlist_id = pl.playlist_id
                WHERE pt.playlist_id = ?
                  AND NOT EXISTS (SELECT 1 FROM download_history d WHERE d.item_id = u.track_id)
                ORDER BY pl.playlist_name ASC, pt.position ASC
            """, (playlist_id,)).fetchall()
        else:
            rows = cur.execute("""
                SELECT
                    u.track_id,
                    u.service,
                    u.title,
                    u.artists,
                    u.album,
                    u.reason,
                    u.detected_at,
                    GROUP_CONCAT(DISTINCT COALESCE(pl.playlist_name, pt.playlist_id)) as playlist_names,
                    GROUP_CONCAT(DISTINCT pt.playlist_id) as playlist_ids,
                    MIN(pt.position) as first_pos
                FROM unavailable_tracks u
                LEFT JOIN playlist_tracks pt ON u.track_id = pt.track_id
                LEFT JOIN playlists pl ON pt.playlist_id = pl.playlist_id
                WHERE NOT EXISTS (SELECT 1 FROM download_history d WHERE d.item_id = u.track_id)
                GROUP BY u.track_id
                ORDER BY playlist_names ASC, u.title ASC
            """).fetchall()

        results = []
        for r in rows:
            results.append({
                "track_id": r[0],
                "service": r[1] or "spotify",
                "title": r[2] or f"Track {r[0]}",
                "artists": r[3] or "Unknown Artist",
                "album": r[4] or "",
                "reason": r[5] or "Unavailable on Spotify",
                "detected_at": r[6] or "",
                "playlists": r[7] or "Standalone / Unlinked",
                "playlist_ids": r[8] or "",
                "position": (r[9] + 1) if isinstance(r[9], int) else "",
            })
        return results
    except Exception as e:
        logger.error(f"Failed to query unavailable tracks: {e}")
        return []


def is_downloaded(item_id):
    """Returns the first valid file_path if the item is in the DB and passes audio validity check."""
    try:
        from .otsconfig import config
        download_root = config.get("audio_download_path")
        conn = get_db()
        rows = conn.cursor().execute(
            "SELECT file_path FROM download_history WHERE item_id = ?", (item_id,)
        ).fetchall()
        stale = []
        for (file_path,) in rows:
            if is_valid_audio_file(file_path):
                return file_path

            # File missing at recorded path — check if it was moved to Tracks/ or another folder in download_root
            if file_path and download_root:
                fname = os.path.basename(file_path)
                candidate_paths = [
                    os.path.join(download_root, "Tracks", fname),
                    os.path.join(download_root, fname),
                ]
                if fname.lower().endswith(".ogg"):
                    candidate_paths.append(os.path.join(download_root, "Tracks", os.path.splitext(fname)[0] + ".mp3"))

                healed_path = None
                for cp in candidate_paths:
                    if is_valid_audio_file(cp):
                        healed_path = cp
                        break

                if healed_path:
                    logger.info(f"[DB HEAL] Relinked '{item_id}' from {file_path} -> {healed_path}")
                    conn.execute("UPDATE download_history SET file_path = ? WHERE item_id = ? AND file_path = ?", (healed_path, item_id, file_path))
                    conn.commit()
                    return healed_path

            # File is missing or corrupt — auto-clean
            stale.append(file_path)
            if file_path and os.path.isfile(file_path):
                try:
                    os.remove(file_path)
                    logger.info(f"[DB CLEANUP] Removed corrupt/stub audio file for '{item_id}': {file_path}")
                except OSError:
                    pass
        if stale:
            for fp in stale:
                conn.execute("DELETE FROM download_history WHERE item_id = ? AND file_path = ?", (item_id, fp))
            conn.commit()
    except Exception as e:
        logger.error(f"Failed to check if {item_id} is downloaded: {e}")
    return None


def is_downloaded_in_playlist(item_id, playlist_name):
    """Returns file_path if the item is downloaded inside the specified playlist's folder."""
    if not playlist_name:
        return is_downloaded(item_id)
    try:
        from .utils import sanitize_data
        conn = get_db()
        rows = conn.cursor().execute(
            "SELECT file_path FROM download_history WHERE item_id = ?", (item_id,)
        ).fetchall()
        pname_clean = sanitize_data(playlist_name).lower()
        stale = []
        for (file_path,) in rows:
            if not file_path:
                continue
            folder = os.path.basename(os.path.dirname(file_path)).lower()
            if pname_clean in folder:
                if is_valid_audio_file(file_path):
                    return file_path
                stale.append(file_path)
                if os.path.isfile(file_path):
                    try:
                        os.remove(file_path)
                        logger.info(f"[DB CLEANUP] Removed corrupt playlist stub for '{item_id}': {file_path}")
                    except OSError:
                        pass
        if stale:
            for fp in stale:
                conn.execute("DELETE FROM download_history WHERE item_id = ? AND file_path = ?", (item_id, fp))
            conn.commit()
    except Exception as e:
        logger.error(f"Failed to check if {item_id} is downloaded in playlist {playlist_name}: {e}")
    return None


def find_existing_track_file(item_id, item_metadata, service='spotify'):
    """Checks if a track file already exists on disk by name/artist even if not yet in DB."""
    if not item_metadata:
        return None
    try:
        from .otsconfig import config
        from .utils import sanitize_data
        download_root = config.get("audio_download_path")
        title = item_metadata.get('title') or ''
        artists = item_metadata.get('artists') or ''
        if not title or not download_root:
            return None

        target_name = f"{sanitize_data(title)} - {sanitize_data(artists)}" if artists else sanitize_data(title)
        track_format = config.get("track_file_format", "mp3")

        candidates = [
            os.path.join(download_root, "Tracks", f"{target_name}.{track_format}"),
            os.path.join(download_root, "Tracks", f"{target_name}.mp3"),
            os.path.join(download_root, "Tracks", f"{target_name}.ogg"),
            os.path.join(download_root, f"{target_name}.{track_format}"),
        ]
        for c in candidates:
            if is_valid_audio_file(c):
                log_download(item_id, service, 'track', c)
                logger.info(f"[DB ADOPT] Found existing file on disk for '{item_id}': {c}")
                return c
    except Exception as e:
        logger.warning(f"Error checking existing track file for {item_id}: {e}")
    return None


def remove_download(item_id):
    """Remove a stale download entry from the DB."""
    try:
        conn = get_db()
        conn.execute("DELETE FROM download_history WHERE item_id = ?", (item_id,))
        conn.commit()
    except Exception as e:
        logger.error(f"Failed to remove download entry for {item_id}: {e}")


def remove_download_by_path(file_path):
    """Remove a specific file path from the download history."""
    try:
        conn = get_db()
        conn.execute("DELETE FROM download_history WHERE file_path = ?", (file_path,))
        conn.commit()
    except Exception as e:
        logger.error(f"Failed to remove download path entry for {file_path}: {e}")


def batch_check_downloaded(item_ids):
    """
    Given a list of track IDs, returns a set of IDs that are confirmed
    downloaded (exist in DB AND file still exists on disk).
    """
    if not item_ids:
        return set()
    try:
        confirmed = set()
        conn = get_db()
        cur = conn.cursor()
        placeholders = ",".join("?" * len(item_ids))
        rows = cur.execute(
            f"SELECT item_id, file_path FROM download_history WHERE item_id IN ({placeholders})",
            list(item_ids)
        ).fetchall()
        stale = []
        for item_id, file_path in rows:
            if os.path.exists(file_path):
                confirmed.add(item_id)
            else:
                stale.append((item_id, file_path))
        if stale:
            cur.executemany(
                "DELETE FROM download_history WHERE item_id = ? AND file_path = ?", stale
            )
            conn.commit()
            logger.info(f"[DB CLEANUP] Removed {len(stale)} stale download entries")
        return confirmed
    except Exception as e:
        logger.error(f"Failed batch download check: {e}")
        return set()


def get_playlist_download_progress(playlist_id):
    """
    Returns (downloaded_count, total_cached_count)
    Counts every position in playlist_tracks whose track_id is downloaded,
    so duplicate tracks in a playlist never cause a count mismatch.
    """
    try:
        conn = get_db()
        cur = conn.cursor()
        row = cur.execute("""
            SELECT
                COUNT(*) as total,
                COALESCE(SUM(CASE WHEN d.item_id IS NOT NULL THEN 1 ELSE 0 END), 0) as downloaded
            FROM playlist_tracks p
            LEFT JOIN (SELECT DISTINCT item_id FROM download_history) d ON p.track_id = d.item_id
            WHERE p.playlist_id = ?
        """, (playlist_id,)).fetchone()
        if not row:
            return 0, 0
        return int(row[1] or 0), int(row[0] or 0)
    except Exception as e:
        logger.error(f"Failed to get download progress for playlist {playlist_id}: {e}")
        return 0, 0


def get_playlist_detailed_progress(playlist_id):
    """
    Returns (downloaded_count, unavailable_count, total_cached_count) for a playlist.
    """
    try:
        conn = get_db()
        cur = conn.cursor()
        row = cur.execute("""
            SELECT
                COUNT(*) as total,
                COALESCE(SUM(CASE WHEN d.item_id IS NOT NULL THEN 1 ELSE 0 END), 0) as downloaded,
                COALESCE(SUM(CASE WHEN d.item_id IS NULL AND u.track_id IS NOT NULL THEN 1 ELSE 0 END), 0) as unavailable
            FROM playlist_tracks p
            LEFT JOIN (SELECT DISTINCT item_id FROM download_history) d ON p.track_id = d.item_id
            LEFT JOIN unavailable_tracks u ON p.track_id = u.track_id
            WHERE p.playlist_id = ?
        """, (playlist_id,)).fetchone()
        if not row:
            return 0, 0, 0
        return int(row[1] or 0), int(row[2] or 0), int(row[0] or 0)
    except Exception as e:
        logger.error(f"Failed to get detailed progress for playlist {playlist_id}: {e}")
        return 0, 0, 0


def get_all_playlists_download_progress():
    """
    Returns a dict mapping playlist_id -> (downloaded_count, total_cached_count)
    without row-multiplication when download_history has multiple paths per item_id.
    """
    try:
        conn = get_db()
        cur = conn.cursor()
        rows = cur.execute("""
            SELECT 
                p.playlist_id, 
                COUNT(*) as total, 
                COALESCE(SUM(CASE WHEN d.item_id IS NOT NULL THEN 1 ELSE 0 END), 0) as downloaded
            FROM playlist_tracks p
            LEFT JOIN (SELECT DISTINCT item_id FROM download_history) d ON p.track_id = d.item_id
            GROUP BY p.playlist_id
        """).fetchall()
        return {r[0]: (int(r[2] or 0), int(r[1] or 0)) for r in rows}
    except Exception as e:
        logger.error(f"Failed to get batch playlist progress: {e}")
        return {}


def get_all_playlists_detailed_progress():
    """
    Returns a dict mapping playlist_id -> (downloaded_count, unavailable_count, total_cached_count)
    in a single SQLite query.
    """
    try:
        conn = get_db()
        cur = conn.cursor()
        rows = cur.execute("""
            SELECT 
                p.playlist_id, 
                COUNT(*) as total, 
                COALESCE(SUM(CASE WHEN d.item_id IS NOT NULL THEN 1 ELSE 0 END), 0) as downloaded,
                COALESCE(SUM(CASE WHEN d.item_id IS NULL AND u.track_id IS NOT NULL THEN 1 ELSE 0 END), 0) as unavailable
            FROM playlist_tracks p
            LEFT JOIN (SELECT DISTINCT item_id FROM download_history) d ON p.track_id = d.item_id
            LEFT JOIN unavailable_tracks u ON p.track_id = u.track_id
            GROUP BY p.playlist_id
        """).fetchall()
        return {r[0]: (int(r[2] or 0), int(r[3] or 0), int(r[1] or 0)) for r in rows}
    except Exception as e:
        logger.error(f"Failed to get detailed batch playlist progress: {e}")
        return {}


def get_playlist_snapshot_id(playlist_id):
    """Return cached Spotify snapshot_id for a playlist if available."""
    try:
        conn = get_db()
        row = conn.cursor().execute(
            "SELECT snapshot_id FROM playlists WHERE playlist_id = ?", (playlist_id,)
        ).fetchone()
        return (row[0] or "") if row else ""
    except Exception:
        return ""


def delete_orphaned_tracks(track_ids):
    """Check if given track_ids are orphaned (not in any playlist) and delete them from disk + DB."""
    if not track_ids:
        return
    try:
        conn = get_db()
        for tid in track_ids:
            count = conn.cursor().execute(
                "SELECT COUNT(*) FROM playlist_tracks WHERE track_id = ?", (tid,)
            ).fetchone()[0]
            if count > 0:
                continue

            search_count = conn.cursor().execute(
                "SELECT COUNT(*) FROM download_history WHERE item_id = ? AND parent_category IN ('track', 'album')",
                (tid,)
            ).fetchone()[0]
            if search_count > 0:
                continue

            rows = conn.cursor().execute(
                "SELECT file_path FROM download_history WHERE item_id = ?", (tid,)
            ).fetchall()
            for row in rows:
                fpath = row[0]
                if not fpath:
                    continue
                if os.path.isfile(fpath):
                    try:
                        os.remove(fpath)
                        logger.info(f"[CLEANUP] Deleted orphaned track file: {fpath}")
                    except OSError as e:
                        logger.error(f"[CLEANUP] Failed to delete {fpath}: {e}")
                lrc_path = os.path.splitext(fpath)[0] + ".lrc"
                if os.path.isfile(lrc_path):
                    try:
                        os.remove(lrc_path)
                        logger.info(f"[CLEANUP] Deleted orphaned lyric file: {lrc_path}")
                    except OSError:
                        pass

            conn.execute("DELETE FROM download_history WHERE item_id = ?", (tid,))
            conn.execute("DELETE FROM unavailable_tracks WHERE track_id = ?", (tid,))
        conn.commit()
    except Exception as e:
        logger.error(f"Failed to delete orphaned tracks: {e}")


def cleanup_legacy_orphans():
    """Scan download_history for tracks no longer in playlist_tracks and delete them."""
    try:
        conn = get_db()
        orphans = conn.cursor().execute("""
            SELECT DISTINCT item_id FROM download_history
            WHERE item_type = 'track'
              AND (parent_category IS NULL OR parent_category = 'playlist')
              AND item_id NOT IN (SELECT track_id FROM playlist_tracks)
        """).fetchall()

        orphan_ids = [row[0] for row in orphans]
        if orphan_ids:
            logger.info(f"[CLEANUP] Found {len(orphan_ids)} legacy orphaned tracks not in any playlist. Cleaning up...")
            for tid in orphan_ids:
                paths = conn.cursor().execute(
                    "SELECT file_path FROM download_history WHERE item_id = ?", (tid,)
                ).fetchall()
                for path_row in paths:
                    fpath = path_row[0]
                    if not fpath:
                        continue
                    if os.path.isfile(fpath):
                        try:
                            os.remove(fpath)
                            logger.info(f"[CLEANUP] Deleted legacy orphaned file: {fpath}")
                        except OSError as e:
                            logger.error(f"[CLEANUP] Failed to delete legacy orphan {fpath}: {e}")
                    lrc_path = os.path.splitext(fpath)[0] + ".lrc"
                    if os.path.isfile(lrc_path):
                        try:
                            os.remove(lrc_path)
                        except OSError:
                            pass
                conn.execute("DELETE FROM download_history WHERE item_id = ?", (tid,))
            conn.commit()
            logger.info(f"[CLEANUP] Legacy orphan cleanup complete: removed {len(orphan_ids)} entries.")
    except Exception as e:
        logger.error(f"Failed to cleanup legacy orphans: {e}")


def cache_playlist_tracks(playlist_id, track_ids, service, playlist_name=None, snapshot_id=None):
    """
    Syncs the track IDs for a playlist in exact position order and deletes physically removed/orphaned tracks.
    """
    conn = None
    try:
        old_track_ids = get_cached_playlist_track_ids(playlist_id)
        new_track_ids = set(track_ids)
        removed_tracks = old_track_ids - new_track_ids

        conn = get_db()
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        cur.execute("DELETE FROM playlist_tracks WHERE playlist_id = ?", (playlist_id,))
        cur.executemany(
            "INSERT INTO playlist_tracks (playlist_id, track_id, service, position) VALUES (?, ?, ?, ?)",
            [(playlist_id, tid, service, idx) for idx, tid in enumerate(track_ids)]
        )
        if playlist_name is not None or snapshot_id is not None:
            existing = cur.execute(
                "SELECT playlist_name, snapshot_id FROM playlists WHERE playlist_id = ?",
                (playlist_id,)
            ).fetchone()
            final_name = playlist_name if playlist_name is not None else (existing[0] if existing else "")
            final_snap = snapshot_id if snapshot_id is not None else (existing[1] if existing else "")
            cur.execute("""
                INSERT INTO playlists (playlist_id, playlist_name, service, total_tracks, snapshot_id, updated_at)
                VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(playlist_id) DO UPDATE SET
                    playlist_name = CASE WHEN excluded.playlist_name != '' THEN excluded.playlist_name ELSE playlists.playlist_name END,
                    total_tracks = excluded.total_tracks,
                    snapshot_id = CASE WHEN excluded.snapshot_id != '' THEN excluded.snapshot_id ELSE playlists.snapshot_id END,
                    updated_at = CURRENT_TIMESTAMP
            """, (playlist_id, final_name, service, len(track_ids), final_snap))
        conn.commit()

        if removed_tracks:
            delete_orphaned_tracks(removed_tracks)

    except Exception as e:
        if conn:
            try:
                conn.rollback()
            except Exception:
                pass
        logger.error(f"Failed to cache playlist tracks for {playlist_id}: {e}")


def get_cached_playlist_track_count(playlist_id):
    try:
        conn = get_db()
        return conn.cursor().execute(
            "SELECT COUNT(*) FROM playlist_tracks WHERE playlist_id = ?", (playlist_id,)
        ).fetchone()[0]
    except Exception as e:
        logger.error(f"Failed to get cached playlist track count for {playlist_id}: {e}")
        return 0


def get_cached_playlist_track_ids(playlist_id):
    """Returns a set of track IDs cached for a given playlist (for delta comparison)."""
    try:
        conn = get_db()
        rows = conn.cursor().execute(
            "SELECT track_id FROM playlist_tracks WHERE playlist_id = ?", (playlist_id,)
        ).fetchall()
        return set(r[0] for r in rows)
    except Exception as e:
        logger.error(f"Failed to get cached playlist track IDs for {playlist_id}: {e}")
        return set()


def is_track_in_playlist(track_id, playlist_id):
    """Returns True if track_id is still recorded as a member of playlist_id."""
    if not playlist_id:
        return True
    if not track_id:
        return True
    try:
        conn = get_db()
        row = conn.cursor().execute(
            "SELECT 1 FROM playlist_tracks WHERE playlist_id = ? AND track_id = ? LIMIT 1",
            (playlist_id, track_id)
        ).fetchone()
        return row is not None
    except Exception as e:
        logger.error(f"is_track_in_playlist check failed for {track_id}/{playlist_id}: {e}")
        return True


def delete_playlist(playlist_id):
    """
    Deletes a playlist from the database, checks for orphaned tracks to delete physically,
    and removes the M3U file.
    """
    try:
        old_track_ids = get_cached_playlist_track_ids(playlist_id)
        
        conn = get_db()
        cur = conn.cursor()
        cur.execute("BEGIN IMMEDIATE")
        cur.execute("DELETE FROM playlist_tracks WHERE playlist_id = ?", (playlist_id,))
        cur.execute("DELETE FROM playlists WHERE playlist_id = ?", (playlist_id,))
        conn.commit()
        
        if old_track_ids:
            delete_orphaned_tracks(old_track_ids)
            
        # Delete M3U
        from .otsconfig import config
        download_root = config.get("audio_download_path")
        m3u_dir = os.path.join(download_root, "M3U")
        if os.path.exists(m3u_dir):
            for fname in os.listdir(m3u_dir):
                if not (fname.endswith(".m3u") or fname.endswith(".m3u8")):
                    continue
                fpath = os.path.join(m3u_dir, fname)
                try:
                    with open(fpath, "r", encoding="utf-8-sig") as f:
                        lines = f.readlines()
                    for line in lines:
                        if line.strip() == f"#PLAYLIST_ID:{playlist_id}":
                            os.remove(fpath)
                            logger.info(f"[CLEANUP] Deleted M3U for deleted playlist {playlist_id}: {fname}")
                            break
                except Exception:
                    pass
    except Exception as e:
        logger.error(f"Failed to delete playlist {playlist_id}: {e}")


def rebuild_playlist_m3u(playlist_id, playlist_name=None, force=False):
    """
    Authoritatively rebuilds a single playlist's M3U file from the database
    in 100% exact Spotify playlist position order.
    Uses atomic write via temp file + os.replace.
    """
    from .otsconfig import config
    from .utils import sanitize_data

    if not force:
        now = time.time()
        with _m3u_rebuild_lock:
            last = _m3u_last_rebuild.get(playlist_id, 0)
            if now - last < _M3U_REBUILD_COOLDOWN_S:
                return True
            _m3u_last_rebuild[playlist_id] = now

    try:
        conn = get_db()
        if not playlist_name:
            row = conn.cursor().execute("SELECT playlist_name FROM playlists WHERE playlist_id = ?", (playlist_id,)).fetchone()
            if row and row[0]:
                playlist_name = row[0]

        if not playlist_name:
            logger.debug(f"[REBUILD M3U] Playlist name not found for {playlist_id}")
            return False

        path_formatter = config.get("m3u_path_formatter")
        m3u_filename = path_formatter.format(
            playlist_name=sanitize_data(playlist_name),
            playlist_owner=""
        ) + "." + config.get("m3u_format")
        download_root = config.get("audio_download_path")
        m3u_path = os.path.join(download_root, m3u_filename)
        os.makedirs(os.path.dirname(m3u_path), exist_ok=True)

        # Read existing EXTINF if present
        existing_extinf = {}
        if os.path.exists(m3u_path):
            try:
                with open(m3u_path, "r", encoding="utf-8-sig") as f:
                    pending_meta = []
                    for line in f:
                        ls = line.strip()
                        if not ls:
                            continue
                        if ls.startswith("#"):
                            if not ls.startswith("#PLAYLIST_ID:") and not ls.startswith("#EXTM3U"):
                                pending_meta.append(ls + "\n")
                        else:
                            abs_p = ls if os.path.isabs(ls) else os.path.normpath(os.path.join(os.path.dirname(m3u_path), ls))
                            existing_extinf[abs_p.lower()] = list(pending_meta)
                            pending_meta = []
            except Exception:
                pass

        # Query tracks in exact position order
        ordered_tracks = conn.cursor().execute(
            "SELECT track_id FROM playlist_tracks WHERE playlist_id = ? ORDER BY position ASC",
            (playlist_id,)
        ).fetchall()

        if not ordered_tracks:
            return False

        playlist_name_hint = sanitize_data(playlist_name).lower()
        new_lines = ["#EXTM3U\n", f"#PLAYLIST_ID:{playlist_id}\n"]
        added = 0

        for (tid,) in ordered_tracks:
            paths = [r[0] for r in conn.cursor().execute(
                "SELECT file_path FROM download_history WHERE item_id = ?", (tid,)
            ).fetchall()]

            best_fp = None
            for fp in paths:
                if fp and os.path.exists(fp):
                    folder = os.path.basename(os.path.dirname(fp)).lower()
                    if playlist_name_hint in folder:
                        best_fp = fp
                        break
                    elif best_fp is None:
                        best_fp = fp

            if not best_fp:
                continue

            lower_fp = best_fp.lower()
            extinf = existing_extinf.get(lower_fp)
            if extinf:
                new_lines.extend(extinf)
            else:
                track_title = os.path.splitext(os.path.basename(best_fp))[0]
                new_lines.append(f"#EXTINF:-1,{track_title}\n")
            new_lines.append(best_fp + "\n")
            added += 1

        tmp_path = m3u_path + ".tmp"
        with open(tmp_path, "w", encoding="utf-8-sig") as f:
            f.writelines(new_lines)
        os.replace(tmp_path, m3u_path)
        logger.info(f"[M3U REBUILD] Rebuilt '{os.path.basename(m3u_path)}' with {added} tracks in exact playlist order.")

        # Delete any stale M3U files in the same directory with the same #PLAYLIST_ID
        try:
            m3u_dir = os.path.dirname(m3u_path)
            pid_tag = f"#PLAYLIST_ID:{playlist_id}"
            for other_fname in os.listdir(m3u_dir):
                if not (other_fname.endswith(".m3u") or other_fname.endswith(".m3u8")):
                    continue
                other_fpath = os.path.join(m3u_dir, other_fname)
                if os.path.abspath(other_fpath) == os.path.abspath(m3u_path):
                    continue
                try:
                    with open(other_fpath, "r", encoding="utf-8-sig", errors="ignore") as sf:
                        for _ in range(10):
                            line = sf.readline()
                            if not line:
                                break
                            if line.strip() == pid_tag:
                                os.remove(other_fpath)
                                logger.info(f"[M3U REBUILD] Deleted stale renamed M3U '{other_fname}' (replaced by '{os.path.basename(m3u_path)}')")
                                break
                except OSError:
                    pass
        except Exception as e:
            logger.warning(f"[M3U REBUILD] Error cleaning up stale M3U files for {playlist_id}: {e}")

        return True
    except Exception as e:
        logger.error(f"[M3U REBUILD] Failed to rebuild M3U for {playlist_id}: {e}")
        return False


def verify_m3u_library():
    """
    Scan M3U files under download_root/M3U and fully rebuild them from the database.
    Returns (playlists_checked, broken_entries, missing_files).
    """
    from .otsconfig import config
    from .utils import sanitize_data
    download_root = config.get("audio_download_path")
    m3u_dir = os.path.join(download_root, "M3U")
    playlists_checked = 0
    broken_entries = 0
    missing_files = []
    if not os.path.isdir(m3u_dir):
        return 0, 0, []

    for fname in os.listdir(m3u_dir):
        if not (fname.endswith(".m3u") or fname.endswith(".m3u8")):
            continue
        fpath = os.path.join(m3u_dir, fname)
        try:
            with open(fpath, "r", encoding="utf-8-sig") as f:
                lines = f.readlines()
        except OSError as e:
            logger.warning(f"[M3U VERIFY] Cannot read {fpath}: {e}")
            continue
        playlists_checked += 1

        playlist_id = None
        existing_extinf = {}
        pending_metadata = []

        for line in lines:
            ls = line.strip()
            if not ls:
                continue
            if ls.startswith("#"):
                if ls.startswith("#PLAYLIST_ID:"):
                    playlist_id = ls.split(":", 1)[1].strip()
                elif ls.startswith("#EXTM3U"):
                    pass
                else:
                    pending_metadata.append(ls + "\n")
            else:
                abs_path = ls
                if not os.path.isabs(abs_path):
                    abs_path = os.path.normpath(os.path.join(os.path.dirname(fpath), abs_path))
                lower_path = abs_path.lower()
                existing_extinf[lower_path] = list(pending_metadata)
                pending_metadata = []

        if not playlist_id and existing_extinf:
            conn = get_db()
            fname_stem = os.path.splitext(fname)[0]

            row = conn.cursor().execute(
                "SELECT playlist_id FROM playlists WHERE lower(playlist_name) = lower(?)",
                (fname_stem,)
            ).fetchone()
            if row and row[0]:
                playlist_id = row[0]
                logger.info(f"[M3U VERIFY] Matched stripped M3U '{fname}' by name to playlist {playlist_id}")

            if not playlist_id:
                m3u_paths = list(existing_extinf.keys())
                m3u_item_ids = set()
                chunk_size = 900
                for i in range(0, len(m3u_paths), chunk_size):
                    chunk = m3u_paths[i:i + chunk_size]
                    placeholders = ','.join(['?'] * len(chunk))
                    chunk_item_ids = conn.cursor().execute(
                        f"SELECT item_id FROM download_history WHERE lower(file_path) IN ({placeholders})",
                        chunk
                    ).fetchall()
                    for (tid,) in chunk_item_ids:
                        m3u_item_ids.add(tid)

                if m3u_item_ids:
                    playlist_sizes = {}
                    for r in conn.cursor().execute("SELECT playlist_id, COUNT(*) FROM playlist_tracks GROUP BY playlist_id").fetchall():
                        playlist_sizes[r[0]] = r[1]

                    playlist_matches = {}
                    m3u_item_ids_list = list(m3u_item_ids)
                    for i in range(0, len(m3u_item_ids_list), chunk_size):
                        chunk = m3u_item_ids_list[i:i + chunk_size]
                        placeholders = ','.join(['?'] * len(chunk))
                        chunk_matches = conn.cursor().execute(
                            f"SELECT playlist_id, COUNT(*) FROM playlist_tracks WHERE track_id IN ({placeholders}) GROUP BY playlist_id",
                            chunk
                        ).fetchall()
                        for pid, count in chunk_matches:
                            playlist_matches[pid] = playlist_matches.get(pid, 0) + count

                    best_score = -1.0
                    best_playlist = None
                    for pid, match_count in playlist_matches.items():
                        db_size = playlist_sizes.get(pid, 0)
                        m3u_size = len(m3u_item_ids)
                        union = db_size + m3u_size - match_count
                        score = match_count / union if union > 0 else 0.0
                        if score > best_score:
                            best_score = score
                            best_playlist = pid

                    if best_playlist and best_score >= 0.70:
                        playlist_id = best_playlist
                        logger.info(f"[M3U VERIFY] Confidently identified stripped M3U '{fname}' as playlist {playlist_id} (score: {best_score:.3f})")
                    else:
                        logger.warning(f"[M3U VERIFY] Could not confidently identify stripped M3U '{fname}' (best score: {best_score:.3f} < 0.70) - preserving content.")

        if playlist_id:
            conn_check = get_db()
            name_row = conn_check.cursor().execute(
                "SELECT playlist_name FROM playlists WHERE playlist_id = ?", (playlist_id,)
            ).fetchone()
            if name_row and name_row[0]:
                current_name = name_row[0]
                expected_stem = sanitize_data(current_name)
                fname_stem = os.path.splitext(fname)[0]
                if fname_stem != expected_stem:
                    logger.info(f"[M3U VERIFY] Deleting stale renamed M3U '{fname}' (playlist '{current_name}' was renamed from '{fname_stem}')")
                    try:
                        os.remove(fpath)
                    except OSError as e:
                        logger.warning(f"[M3U VERIFY] Could not delete stale M3U '{fname}': {e}")
                    playlists_checked -= 1
                    continue

        if playlist_id:
            conn = get_db()
            rows = conn.cursor().execute("""
                SELECT pt.track_id, dh.file_path
                FROM playlist_tracks pt
                JOIN download_history dh ON pt.track_id = dh.item_id
                WHERE pt.playlist_id = ?
                ORDER BY pt.position ASC
            """, (playlist_id,)).fetchall()

            playlist_name_hint = os.path.splitext(fname)[0].lower()

            seen_track_ids = {}
            for tid, fp in rows:
                if tid not in seen_track_ids:
                    seen_track_ids[tid] = fp
                else:
                    current_best = seen_track_ids[tid]
                    fp_lower = fp.lower()
                    best_lower = current_best.lower()

                    if best_lower in existing_extinf:
                        continue
                    if fp_lower in existing_extinf:
                        seen_track_ids[tid] = fp
                        continue

                    fp_dir = os.path.basename(os.path.dirname(fp)).lower()
                    best_dir = os.path.basename(os.path.dirname(current_best)).lower()
                    fp_in_playlist_dir = playlist_name_hint in fp_dir
                    best_in_playlist_dir = playlist_name_hint in best_dir
                    if fp_in_playlist_dir and not best_in_playlist_dir:
                        seen_track_ids[tid] = fp
                        continue
                    if best_in_playlist_dir and not fp_in_playlist_dir:
                        continue

                    if os.path.exists(fp) and not os.path.exists(current_best):
                        seen_track_ids[tid] = fp

            ordered_rows = conn.cursor().execute(
                "SELECT track_id FROM playlist_tracks WHERE playlist_id = ? ORDER BY position ASC",
                (playlist_id,)
            ).fetchall()

            new_lines = ["#EXTM3U\n", f"#PLAYLIST_ID:{playlist_id}\n"]
            seen_paths = set()
            added = 0

            for (tid,) in ordered_rows:
                fp = seen_track_ids.get(tid)
                if not fp:
                    continue
                lower_fp = fp.lower()
                if lower_fp in seen_paths:
                    continue
                if not os.path.exists(fp):
                    broken_entries += 1
                    missing_files.append(fp)
                    continue
                seen_paths.add(lower_fp)
                extinf = existing_extinf.get(lower_fp)
                if extinf:
                    new_lines.extend(extinf)
                else:
                    track_title = os.path.splitext(os.path.basename(fp))[0]
                    new_lines.append(f"#EXTINF:-1,{track_title}\n")
                new_lines.append(fp + "\n")
                added += 1

            tmp_fpath = fpath + ".tmp"
            try:
                with open(tmp_fpath, "w", encoding="utf-8-sig") as f:
                    f.writelines(new_lines)
                os.replace(tmp_fpath, fpath)
                logger.info(f"[M3U SYNC] Rebuilt '{fname}' with {added} track(s) from DB in exact position order (playlist {playlist_id})")
            except OSError as e:
                logger.error(f"[M3U VERIFY] Failed to rewrite {fname}: {e}")
                if os.path.exists(tmp_fpath):
                    try:
                        os.remove(tmp_fpath)
                    except OSError:
                        pass

        else:
            new_lines = ["#EXTM3U\n"]
            seen_paths = set()
            pending_metadata = []
            duplicates_removed = 0
            needs_rewrite = False

            for line in lines:
                ls = line.strip()
                if not ls:
                    continue
                if ls.startswith("#"):
                    if not ls.startswith("#EXTM3U"):
                        pending_metadata.append(ls + "\n")
                else:
                    abs_path = ls
                    if not os.path.isabs(abs_path):
                        abs_path = os.path.normpath(os.path.join(os.path.dirname(fpath), abs_path))
                    lower_path = abs_path.lower()
                    if lower_path in seen_paths:
                        duplicates_removed += 1
                        pending_metadata = []
                        needs_rewrite = True
                        continue
                    if not os.path.exists(abs_path):
                        broken_entries += 1
                        missing_files.append(abs_path)
                    seen_paths.add(lower_path)
                    new_lines.extend(pending_metadata)
                    new_lines.append(ls + "\n")
                    pending_metadata = []

            if needs_rewrite:
                tmp_fpath = fpath + ".tmp"
                try:
                    with open(tmp_fpath, "w", encoding="utf-8-sig") as f:
                        f.writelines(new_lines)
                    os.replace(tmp_fpath, fpath)
                    if duplicates_removed > 0:
                        logger.info(f"[M3U VERIFY] Removed {duplicates_removed} duplicate(s) from legacy M3U '{fname}'")
                except OSError as e:
                    logger.error(f"[M3U VERIFY] Failed to rewrite {fname}: {e}")
                    if os.path.exists(tmp_fpath):
                        try:
                            os.remove(tmp_fpath)
                        except OSError:
                            pass

    if broken_entries:
        logger.warning(f"[M3U VERIFY] {playlists_checked} playlist file(s), {broken_entries} broken path(s), {len(missing_files)} missing audio file(s)")
    else:
        logger.info(f"[M3U VERIFY] OK — {playlists_checked} M3U playlist file(s) verified")
    return playlists_checked, broken_entries, missing_files


def get_untracked_track_ids():
    """Returns track_ids from playlist_tracks that are NOT in download_history and NOT in unavailable_tracks."""
    try:
        conn = get_db()
        rows = conn.cursor().execute("""
            SELECT DISTINCT p.track_id
            FROM playlist_tracks p
            LEFT JOIN download_history d ON p.track_id = d.item_id
            LEFT JOIN unavailable_tracks u ON p.track_id = u.track_id
            WHERE d.item_id IS NULL AND u.track_id IS NULL
        """).fetchall()
        return [r[0] for r in rows]
    except Exception as e:
        logger.error(f"Failed to get untracked track IDs: {e}")
        return []


def seed_download_history(download_root=None, playlist_path_fmt=None, sanitize_fn=None):
    """
    One-time startup migration: finds tracks that exist on disk but aren't
    in download_history, by using the Spotify batch API (50 IDs/request)
    to resolve track titles + artist names, then checking the filesystem.
    Also detects genuinely greyed-out/unavailable tracks during batch check
    if they have zero audio files on disk.
    """
    from .otsconfig import config
    untracked = get_untracked_track_ids()
    if not untracked:
        return 0
    logger.info(f"[DB SEED] Found {len(untracked)} untracked tracks, checking disk & playability...")

    if not download_root:
        download_root = config.get("audio_download_path")

    # Collect all audio files on disk
    audio_files = []
    if download_root and os.path.exists(download_root):
        for dirpath, _, files in os.walk(download_root):
            for fname in files:
                ext = os.path.splitext(fname)[1].lower()
                if ext in (".mp3", ".flac", ".ogg", ".m4a", ".opus", ".wav", ".aac"):
                    audio_files.append(os.path.join(dirpath, fname))

    if not audio_files:
        logger.info("[DB SEED] No audio files found in download directory")
        return 0

    # Filter out audio files that are already indexed in download_history
    try:
        conn = get_db()
        known_paths = set(r[0] for r in conn.cursor().execute("SELECT file_path FROM download_history WHERE file_path IS NOT NULL").fetchall())
        unindexed_files = [f for f in audio_files if f not in known_paths]
        if not unindexed_files:
            logger.info("[DB SEED] All audio files on disk are already indexed in download_history")
            return 0
        audio_files = unindexed_files
        logger.info(f"[DB SEED] Found {len(audio_files)} unindexed audio file(s) on disk to match")
    except Exception as e:
        logger.warning(f"[DB SEED] Failed to check known paths: {e}")

    try:
        from .api.spotify import spotify_get_auth_header, BASE_URL
        from .utils import make_call
    except ImportError:
        logger.info("[DB SEED] Cannot import Spotify API modules")
        return 0

    auth_headers = spotify_get_auth_header(user_context=False)
    if not auth_headers:
        logger.info("[DB SEED] No auth header available, skipping DB seed")
        return 0

    sep = config.get("metadata_separator", "; ")
    entries_to_insert = []

    for batch_start in range(0, len(untracked), 50):
        batch = untracked[batch_start:batch_start + 50]
        try:
            resp = make_call(
                BASE_URL + "/tracks?ids=" + ",".join(batch),
                headers=auth_headers
            )
            if not resp:
                continue
            for track in resp.get("tracks", []):
                if not track:
                    continue
                track_id = track.get("id", "")
                name = track.get("name", "")
                artists = sep.join(a["name"] for a in track.get("artists", []))
                stem = f"{name} - {artists}" if artists else name
                for fpath in audio_files:
                    if stem.lower() in os.path.basename(fpath).lower():
                        entries_to_insert.append((track_id, "spotify", "track", fpath))
                        break
        except Exception as e:
            logger.error(f"[DB SEED] Batch API call failed: {e}")

    if entries_to_insert:
        try:
            conn = get_db()
            conn.cursor().executemany(
                "INSERT OR IGNORE INTO download_history (item_id, service, item_type, file_path) VALUES (?, ?, ?, ?)",
                entries_to_insert
            )
            conn.commit()
            logger.info(f"[DB SEED] Successfully seeded {len(entries_to_insert)} entries into download_history")
        except Exception as e:
            logger.error(f"[DB SEED] Failed to bulk insert: {e}")
    return len(entries_to_insert)


def audit_untracked_unavailable_tracks(token=None):
    """
    Batch-audits any remaining untracked playlist tracks (in playlist_tracks but not in
    download_history or unavailable_tracks) using 50-track batch Web API calls with user
    market + librespot TRACK_V4 verification to separate greyed-out/delisted songs
    with 0% false positives.
    """
    from .otsconfig import config
    untracked = get_untracked_track_ids()
    if not untracked:
        return 0

    try:
        from .api.spotify import (
            spotify_get_auth_header,
            spotify_get_user_market,
            spotify_verify_track_playable_via_librespot,
            BASE_URL,
        )
        from .utils import make_call
    except ImportError:
        return 0

    auth_headers = spotify_get_auth_header(user_context=True) or spotify_get_auth_header(user_context=False)
    if not auth_headers:
        return 0

    market_code = spotify_get_user_market(token) or "RO"
    sep = config.get("metadata_separator", "; ")
    separated_count = 0

    for batch_start in range(0, len(untracked), 50):
        batch = untracked[batch_start:batch_start + 50]
        try:
            url = f"{BASE_URL}/tracks?ids={','.join(batch)}&market={market_code}"
            resp = make_call(url, headers=auth_headers, skip_cache=True)
            if not resp or "tracks" not in resp:
                continue
            for orig_id, track in zip(batch, resp.get("tracks", [])):
                if is_downloaded(orig_id):
                    continue
                if track is None:
                    if mark_track_unavailable(orig_id, "spotify", reason="Removed from Spotify catalog"):
                        separated_count += 1
                    continue
                is_playable = track.get("is_playable")
                avail_markets = track.get("available_markets")
                unplayable_api = (is_playable is False) or (isinstance(avail_markets, list) and len(avail_markets) == 0)
                if unplayable_api:
                    playable_id = track.get("id") or orig_id
                    librespot_has_alt = (
                        spotify_verify_track_playable_via_librespot(token, playable_id)
                        if token is not None else False
                    )
                    if not librespot_has_alt:
                        title = track.get("name", "")
                        artists = sep.join(a.get("name", "") for a in (track.get("artists") or []) if a and a.get("name"))
                        album = (track.get("album") or {}).get("name", "")
                        reason_code = (track.get("restrictions") or {}).get("reason", "delisted")
                        if mark_track_unavailable(
                            orig_id,
                            "spotify",
                            title=title,
                            artists=artists,
                            album=album,
                            reason=f"Greyed out on Spotify (restriction: {reason_code})"
                        ):
                            separated_count += 1
        except Exception as e:
            logger.warning(f"[UNAVAILABLE AUDIT] Batch audit error: {e}")

    if separated_count > 0:
        logger.info(f"[UNAVAILABLE AUDIT] Separated {separated_count} greyed-out/delisted track(s) from active playlists")
    return separated_count


# Initialize the database on module import
init_db()
