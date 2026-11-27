<div align="center">

<picture>
  <img src="assets/logos/repository_logo.png" alt="TheBetterSpot Banner" width="760px" style="border-radius: 12px;">
</picture>

<br/><br/>

[![Version](https://img.shields.io/badge/Version-2.0.0-1DB954?style=for-the-badge&labelColor=0d1117)](https://github.com/davidcristianpetrea/thebetterspot)
[![Python](https://img.shields.io/badge/Python-3.10--3.14-00C7B7?style=for-the-badge&logo=python&logoColor=white&labelColor=0d1117)](https://www.python.org/)
[![Platform](https://img.shields.io/badge/macOS-Monterey%20%7C%20Ventura%20%7C%20Sonoma%20%7C%20Sequoia-white?style=for-the-badge&logo=apple&logoColor=white&labelColor=0d1117)](https://github.com/davidcristianpetrea/thebetterspot)
[![PyQt6](https://img.shields.io/badge/GUI-PyQt6-41CD52?style=for-the-badge&logo=qt&logoColor=white&labelColor=0d1117)](https://pypi.org/project/PyQt6/)
[![License](https://img.shields.io/badge/License-GPL--2.0-1DB954?style=for-the-badge&labelColor=0d1117)](LICENSE)

<p align="center">
  <b>High-Fidelity Audio Streaming Engine · Exact-Order M3U Playlist Sync · Zero-False-Positive Greyed-Out Track Separation</b>
</p>

<p align="center">
  <a href="#-whats-new-in-thebetterspot-v20">Architecture Overhaul</a> •
  <a href="#-greyed-out--unavailable-track-separation">Greyed-Out Songs Separation</a> •
  <a href="#-account-safety--anti-ban-engineering">Account Safety</a> •
  <a href="#-quick-start">Quick Start</a> •
  <a href="#-building-the-macos-app--dmg">macOS .app & .dmg</a>
</p>

</div>

---

## ⚡ Overview

**TheBetterSpot** is a ground-up architectural rework of OnTheSpot engineered for **rock-solid long-session stability**, **100% deterministic playlist synchronization**, **zero-noise terminal operation**, and **strict Spotify account safety**.

Unlike stock builds that suffer from partial TCP packet corruption (`Failed reading packet!`), zombie reconnect storms (`[Errno 61] Connection refused`), infinite startup M3U rebuild loops, and perpetual playlist progress mismatches caused by region-locked or delisted Spotify tracks, **TheBetterSpot** introduces a hardened transport layer, an indexed SQLite state engine, and a dedicated **Greyed-Out Songs** isolation pipeline.

---

## 🛠️ What's New in TheBetterSpot v2.0

### 1. Hardened `librespot` Transport & Shannon Cipher Engine
Stock `librespot-python` contains five severe transport and concurrency flaws that cause frequent session drops and terminal error floods. TheBetterSpot patches these at runtime before any session connects:

| Subsystem | Stock Failure Mode | TheBetterSpot v2.0 Fix |
| :--- | :--- | :--- |
| **TCP Frame Reader (`ConnectionHolder.read`)** | Calls single `socket.recv(length)` without looping. Any packet larger than TCP MTU (~1448 bytes) returns a partial slice, permanently desynchronizing the Shannon stream cipher MAC and spamming `Failed reading packet!`. | Implements exact-length `recvall` framing loop across TCP segments so Shannon cipher frames never desynchronize. |
| **Shannon Stream Cipher (`CipherPair`)** | `Receiver` background thread sends `pong` concurrently while download workers send `request_key`, mutating the stateful stream cipher simultaneously. | Adds independent per-instance `_send_lock` and `_recv_lock` mutexes around `send_encoded` and `receive_encoded`. |
| **Spotify AP Resolution (`ApResolver`)** | Connects blindly to dead Spotify access points (`ap-gew1.spotify.com:4070`, `ap-gue1.spotify.com:443`) with no timeout or failover, throwing `[Errno 61] Connection refused`. | Prioritizes live `:443` / `:80` endpoints, uses a fast `3.5s` connect timeout, blacklists dead APs in memory, and fails over automatically. |
| **Zombie Session Threads (`Session.Receiver`)** | Calling `old_session.close()` leaves blocked `Receiver` threads alive; when they wake on socket error, they call `reconnect()` on closed sessions, spawning 15+ zombie reconnect loops. | Performs immediate `socket.shutdown(SHUT_RDWR)` on close and guards `Receiver.run` + `Session.reconnect` against closed/replaced sessions. |
| **Shared Class Queues (`AudioKeyManager`)** | `SyncCallback.__reference = queue.Queue()` and `__callbacks = {}` were defined as class attributes shared across all instances, cross-contaminating audio decryption keys. | Isolates `_callbacks` and `queue.Queue()` per instance and registers sequence callbacks *before* transmitting `request_key` packets. |

---

### 2. Greyed-Out & Unavailable Track Separation
When a Spotify playlist contains songs that were later greyed out, region-locked (`restrictions: {'reason': 'market'}`), or removed from the Spotify catalog, stock builds repeatedly queue them, fail, and leave playlist progress stuck at `98 / 100`.

**TheBetterSpot** solves this cleanly **without ever deleting tracks from your Spotify playlists**:

- **Official Spotify Track Relinking (`market` Resolution)**: Automatically detects your account market and passes `market=<COUNTRY>` on playlist and track queries so Spotify relinks moved album releases via `linked_from` whenever an alternative stream exists.
- **Dual-ID Resolution (`canonical_id` + `playable_id`)**: Uses the original playlist track ID (`linked_from.id`) for local database and M3U consistency while streaming audio from the relinked `playable_id`.
- **Dual-Stage Playability Verification**: Before declaring any track unavailable, TheBetterSpot verifies both Web API playability (`is_playable` / `restrictions`) and librespot's internal `TRACK_V4` protobuf alternative resolver (`pick_alternative_if_necessary`).
- **Zero-False-Positive Guard**: Any track that already exists on disk in `download_history` can **never** be marked unavailable. If a previously greyed-out song becomes playable again, logging its download automatically removes it from `unavailable_tracks`.
- **Dedicated "Greyed-Out Songs" UI Tab**:
  - Lists every separated song with **Track Title**, **Artist**, **Album**, **Playlist(s)**, and **Reason**.
  - **Green Complete Status**: Playlists where all playable tracks are downloaded display `✓ X / X Playable (Y Greyed-Out)` in green instead of appearing incomplete.
  - Includes one-click **Copy Spotify Link**, **Re-Check Track**, **Re-Audit All Against Spotify**, live search filtering, and **Export Report (`.csv`)**.

---

### 3. Account Safety & Anti-Ban Engineering
- **Single Persistent Librespot Session**: Eliminating partial-read MAC errors and zombie reconnect threads stops the hundreds of rapid re-authentication handshakes that trigger Spotify security flags.
- **`snapshot_id` Playlist Caching**: Compares Spotify's playlist `snapshot_id` against SQLite (`playlists.snapshot_id`) and local cache before fetching playlist items, avoiding redundant multi-page API calls on unchanged playlists.
- **Playlist-to-Track Metadata Priming**: Primes the track metadata cache directly from playlist item payloads (`_prime_track_reqcache_from_playlist_item`), reducing per-track Web API calls during playlist sync to **zero**.
- **Deprecated Endpoint Suppression**: Automatically disables deprecated/restricted Spotify endpoints (`/v1/audio-features` 403 and internal `track-credits-view`) by default.
- **Negative Lyrics Caching**: Caches `404` responses on tracks without synced lyrics (`no_lyrics_<id>.json`) so future sessions never re-poll them.

---

### 4. Exact-Order M3U Sync & Duplicate-Safe Progress
- **Duplicate-Safe SQL Progress**: Joins `playlist_tracks` against `(SELECT DISTINCT item_id FROM download_history)` so playlists containing duplicate track entries or multi-path history records always compute exact `(downloaded, unavailable, total)` counts.
- **Diff-Only M3U Verification**: Startup M3U verification only writes to disk when a playlist's ordered track list actually differs from the existing `.m3u` / `.m3u8` file—eliminating the 73-playlist startup rebuild flood.

---

## 🚀 Quick Start

### Single-Command Terminal Launch
No manual environment flags (`PROTOCOL_BUFFERS_PYTHON_IMPLEMENTATION=python` or `PYTHONPATH=src`) are required—they are pre-configured automatically inside the launcher and package entrypoints.

```bash
# Launch TheBetterSpot GUI
~/Desktop/thebetterspot/thebetterspot

# Or from inside the repository directory:
./thebetterspot

# Launch in CLI mode:
./thebetterspot --cli --help
```

### Non-Destructive Side-by-Side Isolation
TheBetterSpot stores its configuration and database in dedicated directories:
- **Config & SQLite DB**: `~/.config/thebetterspot/`
- **Cache & Logs**: `~/.cache/thebetterspot/`

On first launch, if `~/.config/thebetterspot/onthespot.db` does not exist yet, TheBetterSpot **non-destructively imports** your existing `~/.config/onthespot` configuration, personal OAuth token, cached playlists, and download history database—leaving your original `onthespot` installation 100% untouched.

---

## 📦 Building the macOS `.app` & `.dmg`

To build a standalone macOS application bundle (`dist/TheBetterSpot.app`) and compressed disk image (`TheBetterSpot.dmg`) with bundled `ffmpeg`:

```bash
./scripts/build_mac.sh
```

This produces:
- `dist/TheBetterSpot.app` — Native macOS GUI application bundle
- `TheBetterSpot.dmg` (and `dist/TheBetterSpot.dmg`) — Drag-and-drop macOS installer image

---

## 🧪 Running the Test Suite

TheBetterSpot includes an automated test suite verifying database migrations, exact M3U ordering, orphan cleanup safety, greyed-out track separation, duplicate-track progress accuracy, and `librespot` TCP/cipher runtime patches:

```bash
.venv.nosync/bin/python -m unittest discover -s tests -v
```

---

## 📚 Documentation

- [**Installation & Build Guide**](docs/INSTALLATION.md)
- [**Usage & Playlist Sync Guide**](docs/USAGE.md)
- [**Disclaimer**](DISCLAIMER.md)
- [**License (GPL-2.0)**](LICENSE)
