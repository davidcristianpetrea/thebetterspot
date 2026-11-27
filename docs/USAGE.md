# Usage Guide — TheBetterSpot v2.0

## 1. Launching the Application

### GUI Mode
```bash
~/Desktop/thebetterspot/thebetterspot
```
Or launch **`TheBetterSpot.app`** from `/Applications` after installing via `TheBetterSpot.dmg`.

### CLI Mode
```bash
~/Desktop/thebetterspot/thebetterspot --cli -u "https://open.spotify.com/playlist/..."
```

---

## 2. Connecting Your Spotify Account

1. Open the **Configuration** tab.
2. Under **Accounts**, click **Add Account** with **Spotify** selected to authenticate your streaming session via local Zeroconf (Spotify Desktop Connect).
3. *(Recommended for Personal Playlists & High Rate Limits)* Under **Spotify Personal Developer App**, enter your Spotify Developer `Client ID` and `Client Secret` and click **Authorize via Browser (OAuth)**.
   - TheBetterSpot opens a local callback on `http://127.0.0.1:8888/callback` and stores an auto-refreshing OAuth token in `~/.config/thebetterspot/spotify_personal_token.json`.

---

## 3. Playlists Sync & Exact-Order M3U Management

Open the **Playlists** tab to manage your entire Spotify playlist library:

- **Refresh Playlists**: Fetches your playlist list and compares `snapshot_id` values against the local SQLite database. Unchanged playlists use cached track lists immediately with zero redundant API requests.
- **Sync / Download All**: Queues only missing playable tracks across your playlists while skipping already-downloaded tracks and known greyed-out tracks.
- **Integrity Check & M3U Verification**:
  - Verifies every audio file on disk exists and is a valid audio file ($\ge 50\text{ KB}$).
  - Verifies `.m3u` / `.m3u8` playlist files match the exact 0-indexed track position order on Spotify (`playlist_tracks.position`) and only rewrites an M3U file if its order or membership actually changed.

### Playlist Status Indicators
- **`✓ 120 / 120 Downloaded`** *(Green)* — All tracks in the playlist are downloaded and verified on disk.
- **`✓ 105 / 105 Playable (2 Greyed-Out)`** *(Green)* — Every playable track in the playlist is downloaded, and the 2 unavailable/region-locked tracks have been cleanly isolated in the **Greyed-Out Songs** tab.
- **`80 / 120 Downloaded`** *(Amber)* — 40 playable tracks remain to be downloaded.

---

## 4. Greyed-Out Songs Tab (Unavailable Track Separation)

Spotify playlists frequently contain older tracks that have been delisted, region-restricted (`restrictions: {'reason': 'market'}`), or removed by record labels without a relinked replacement.

Instead of failing repeatedly or forcing you to delete those tracks from your Spotify playlists, TheBetterSpot automatically separates them into the **Greyed-Out Songs** tab:

- **Automatic Relinking First**: Queries Spotify with your account's market code so any track that has an official relinked alternative (`linked_from`) is streamed seamlessly under its replacement ID while preserving its original playlist track ID in your database.
- **Librespot Alternative Verification**: Verifies against Spotify's internal `TRACK_V4` protobuf catalog that no alternative stream exists before marking a track as greyed out.
- **Zero-False-Positive Guarantee**: Tracks that are already downloaded on disk are never marked unavailable.
- **Actions in the Greyed-Out Songs Tab**:
  - **Search / Filter**: Filter by song title, artist, album, playlist name, or restriction reason.
  - **Copy Link**: Copies `https://open.spotify.com/track/<id>` to your clipboard.
  - **Re-Check**: Clears the unavailable flag for a single track and re-verifies playability against Spotify.
  - **Re-Audit All Against Spotify**: Batch-audits all untracked and previously separated tracks against Spotify's Web API (`50` tracks per batch request) and updates metadata/status.
  - **Export Report (`.csv`)**: Exports a clean CSV report of all greyed-out songs and their playlists.
