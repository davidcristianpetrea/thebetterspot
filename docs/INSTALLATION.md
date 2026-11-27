# Installation & Build Guide — TheBetterSpot v2.0

## 1. Running Directly from Source (macOS / Linux)

TheBetterSpot automatically configures `PROTOCOL_BUFFERS_PYTHON_IMPLEMENTATION=python` and its `src` module path inside its launcher and package entrypoints.

### Quick Launch
```bash
cd ~/Desktop/thebetterspot
./thebetterspot
```

### Setting up a Fresh Virtual Environment
If you are cloning the repository onto a new machine:
```bash
git clone https://github.com/davidcristianpetrea/thebetterspot.git
cd thebetterspot

python3 -m venv .venv.nosync
.venv.nosync/bin/pip install --upgrade pip wheel
.venv.nosync/bin/pip install -r requirements.txt

# Launch GUI
./thebetterspot
```

> **Tip (macOS iCloud Desktop Sync):** Naming the virtual environment `.venv.nosync` prevents macOS iCloud Drive from offloading C extensions (`PyQt6`, `PIL`, `cryptography`) when the project folder lives on `~/Desktop`.

---

## 2. Building the macOS `.app` and `.dmg`

To package **TheBetterSpot** into a standalone `TheBetterSpot.app` bundle and `TheBetterSpot.dmg` disk image (with `ffmpeg` bundled inside the app):

```bash
cd ~/Desktop/thebetterspot
./scripts/build_mac.sh
```

### Build Outputs
- **Application Bundle**: `dist/TheBetterSpot.app`
- **Disk Image**: `TheBetterSpot.dmg` (at the repository root and in `dist/TheBetterSpot.dmg`)

### Installing from the `.dmg`
1. Double-click `TheBetterSpot.dmg`.
2. Drag `TheBetterSpot.app` into the `Applications` folder shortcut.
3. If macOS Gatekeeper shows an unverified developer prompt on first launch, right-click `TheBetterSpot.app` in `/Applications` and select **Open**.

---

## 3. Configuration & Database Isolation

TheBetterSpot isolates its runtime data from legacy `onthespot` installations:

| Path | Purpose |
| :--- | :--- |
| `~/.config/thebetterspot/otsconfig.json` | Application settings |
| `~/.config/thebetterspot/onthespot.db` | SQLite database (`download_history`, `playlists`, `playlist_tracks`, `unavailable_tracks`) |
| `~/.config/thebetterspot/spotify_personal_token.json` | Personal Spotify OAuth token (auto-refreshing) |
| `~/.cache/thebetterspot/sessions/` | Stored service session credentials |
| `~/.cache/thebetterspot/reqcache/` | Cached API responses & negative lyrics cache |
| `~/.cache/thebetterspot/logs/` | Application runtime logs |

On initial startup, TheBetterSpot automatically migrates existing data from `~/.config/onthespot` and `~/.cache/onthespot` by copying (never modifying or deleting) your existing database, tokens, and caches.
