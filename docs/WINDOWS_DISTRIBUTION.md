# Windows Build & First-Time Setup Guide

This guide explains how to build and package **OnTheSpot** for Windows, how to distribute it to a friend, and how they can set it up as a first-time user.

---

## 1. How to Package the App for Windows

Since you are on a Mac, you cannot directly compile a Windows `.exe` locally. You have two main options to get the Windows executable:

### Option A: Use GitHub Actions (Recommended)
This repository contains a GitHub Actions workflow (`.github/workflows/release-builder.yml`) that automatically builds and packages the application for Windows (along with macOS and Linux) on every release.
1. Push all your latest changes/commits to your GitHub repository.
2. Go to the **Actions** tab on your GitHub repository.
3. Select **Release Builder** on the left menu.
4. Click **Run workflow** to run it manually (on your current branch).
5. Once the run completes, click on the workflow run. Scroll down to the **Artifacts** section, and download the `OnTheSpot-x86_64.exe` artifact.
6. Share this `.exe` file with your friend.

### Option B: Build on a Windows Machine
If you or your friend have access to a Windows machine, you can build it locally from the source code:
1. Ensure **Python** (version 3.10+) and **Git** are installed and added to the Windows environment `PATH`.
2. Clone this repository or copy the project folder to the Windows machine.
3. Navigate to the project folder, open the `scripts` folder, and double-click **`build_windows.bat`** (or run it from a command prompt).
4. The script will automatically:
   - Create a clean Python virtual environment.
   - Install all required dependencies (including PyInstaller, PyQt6, librespot, and yt-dlp).
   - Download the official, stable **FFmpeg 7.1** Windows binary and package it inside.
   - Output a single standalone executable under `dist/OnTheSpot.exe`.
5. Share the generated `dist/OnTheSpot.exe` file.

---

## 2. First-Time Setup Guide for Your Friend (Windows)

When your friend receives the `OnTheSpot.exe` file, they should follow these steps to run and set up the app for the first time:

### Step 1: Place the Executable
- Move `OnTheSpot.exe` to a dedicated folder (for example, `C:\Users\YourUsername\AppData\Local\Programs\OnTheSpot` or simply a folder on the Desktop like `OnTheSpot`).
- **Do not run it directly from the Windows Downloads folder or a ZIP file**, as Windows might restrict its permissions.

### Step 2: Launch the App & Windows Defender Firewall
1. Double-click `OnTheSpot.exe` to launch the app.
2. Because this is an unsigned standalone executable, Windows SmartScreen may show a blue warning popup saying *"Windows Defender SmartScreen prevented an unrecognized app from starting"*.
   - **Fix**: Click **"More info"** and then click the **"Run anyway"** button.
3. When the app starts up and opens the interface, click **Add Account** in the settings.
4. If they select **Spotify**, the local Zeroconf discovery service will start up. At this point, Windows Defender Firewall will show a popup asking to allow the app to communicate on the network.
   - **Fix**: Ensure both **Private networks** and **Public networks** are checked, then click **"Allow access"**. This is required so their phone or Spotify desktop client can find "OnTheSpot" on the local network.

### Step 3: Logging In
- **Spotify**: After clicking "Add Account" -> "Spotify", open the Spotify App on the same computer (or a phone connected to the same Wi-Fi). Click the **Devices** icon and select **OnTheSpot** from the list. The app will grab the session automatically and prompt to restart.
- **Tidal / Deezer / SoundCloud / YouTube Music**: Follow the standard login instructions displayed on the screen (such as pasting the ARL or visiting the verification link).

### Step 4: Verification of Directory Settings
By default:
- Downloads will go to their Windows user's **Music** and **Videos** folders (specifically, `C:\Users\username\Music\OnTheSpot` and `C:\Users\username\Videos\OnTheSpot`).
- Configuration and SQLite database files are stored persistently under `%APPDATA%\onthespot\` (`C:\Users\username\AppData\Roaming\onthespot`).
- Logs are written temporarily to `%TEMP%\onthespot\logs\`.

---

## 3. Key Windows Optimizations Included
We have reviewed and optimized the code to ensure seamless operation on Windows:
1. **Bundled FFmpeg Integration**: PyInstaller packages the official Windows `ffmpeg.exe` binary. The app automatically detects this bundled binary on start and configures the environment to use it. No manual FFmpeg installation is required for the friend!
2. **Icon Fix**: Generated a proper Windows-compatible `onthespot.ico` multi-resolution icon file and updated PyInstaller settings to prevent build-time failures on Windows.
3. **Paths Compatibility**: All pathing uses cross-platform `os.path.join` and `os.path.sep` to avoid Windows/Unix folder separator issues.
4. **Python Protobuf Env**: Enforced `PROTOCOL_BUFFERS_PYTHON_IMPLEMENTATION=python` across entry points to ensure librespot operates on Windows without requiring native C++ Protobuf compilations.
