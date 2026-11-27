import base64
import http.server
import io
import json
import os
import queue
import re
import random
import requests
import socket
import struct
import threading
import time
import traceback
import urllib.parse
import uuid
import webbrowser

os.environ.setdefault("PROTOCOL_BUFFERS_PYTHON_IMPLEMENTATION", "python")

from librespot import util
from librespot.audio import AudioKeyManager
from librespot.audio.decoders import AudioQuality
from librespot.core import Session, ApResolver
from librespot.crypto import CipherPair, Packet
from librespot.mercury import MercuryClient
from librespot.proto import Authentication_pb2 as Authentication
from librespot.proto import Keyexchange_pb2 as Keyexchange
from librespot.zeroconf import ZeroconfServer
from PyQt6.QtCore import QObject
from ..otsconfig import config, cache_dir
from ..runtimedata import get_logger, account_pool, pending, download_queue, pending_lock
from ..utils import make_call, conv_list_format

logger = get_logger("api.spotify")
BASE_URL = "https://api.spotify.com/v1"

# ══════════════════════════════════════════════════════════════════════════════
# LIBRESPOT RUNTIME HARDENING PATCHES
# Fixes:
#  1. Partial TCP socket reads (recv(length) returning < length bytes on >MTU
#     packets), which desynchronized the Shannon cipher and spammed
#     "Failed reading packet!"
#  2. Unlocked concurrent CipherPair.send_encoded calls corrupting stream MAC
#  3. Dead AP endpoints (e.g. port 4070 / refused IPs) throwing [Errno 61]
#  4. Zombie Session.Receiver threads multiplying on close/reconnect
#  5. Class-attribute queue.Queue / dict bugs in AudioKeyManager & MercuryClient
# ══════════════════════════════════════════════════════════════════════════════

_dead_accesspoints: set = set()
_ap_lock = threading.Lock()


def _get_candidate_accesspoints() -> list:
    """Return ordered list of Spotify APs (port 443 first, excluding known dead endpoints)."""
    try:
        pool = ApResolver.request("accesspoint")
        urls = pool.get("accesspoint", []) or []
    except Exception:
        urls = []

    if not urls:
        urls = [
            "ap-gew4.spotify.com:443",
            "ap-gew1.spotify.com:443",
            "ap-gae2.spotify.com:443",
            "ap-guc3.spotify.com:443",
            "ap-gew1.spotify.com:80",
            "ap-gae2.spotify.com:80",
        ]

    with _ap_lock:
        dead_snapshot = set(_dead_accesspoints)

    live_urls = [u for u in urls if u not in dead_snapshot]
    if not live_urls:
        # Reset blacklist if all APs were blacklisted (e.g. temporary offline)
        with _ap_lock:
            _dead_accesspoints.clear()
        live_urls = list(urls)

    port_443 = [u for u in live_urls if u.endswith(":443")]
    port_80 = [u for u in live_urls if u.endswith(":80")]
    other_ports = [u for u in live_urls if not u.endswith(":443") and not u.endswith(":80")]
    random.shuffle(port_443)
    random.shuffle(port_80)
    random.shuffle(other_ports)
    return port_443 + port_80 + other_ports


def _patched_get_random_accesspoint() -> str:
    candidates = _get_candidate_accesspoints()
    return candidates[0] if candidates else "ap-gew4.spotify.com:443"


ApResolver.get_random_accesspoint = staticmethod(_patched_get_random_accesspoint)


def _patched_connection_create(address: str, conf=None) -> Session.ConnectionHolder:
    """
    Connect to a Spotify AP with fast 3s TCP timeout and automatic failover
    across candidate APs so [Errno 61] Connection refused never aborts session init.
    """
    candidates = _get_candidate_accesspoints()
    if address and address not in candidates:
        candidates.insert(0, address)
    elif address in candidates:
        candidates.remove(address)
        candidates.insert(0, address)

    last_err = None
    for candidate in candidates:
        sock = None
        try:
            ap_address, ap_port_str = candidate.split(":", 1)
            ap_port = int(ap_port_str)
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(3.5)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            sock.connect((ap_address, ap_port))
            sock.settimeout(None)
            holder = Session.ConnectionHolder(sock)
            holder._write_lock = threading.Lock()
            return holder
        except Exception as e:
            last_err = e
            with _ap_lock:
                _dead_accesspoints.add(candidate)
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass
            continue

    raise ConnectionError(f"Unable to connect to any Spotify AccessPoint (last error: {last_err})")


def _patched_connection_read(self, length: int) -> bytes:
    """Exact recvall implementation: always reads exactly `length` bytes or raises OSError on EOF."""
    if length <= 0:
        return b""
    sock = self._ConnectionHolder__socket
    if sock is None:
        raise OSError("Socket is closed")
    chunks = []
    remaining = length
    while remaining > 0:
        chunk = sock.recv(remaining)
        if not chunk:
            raise OSError("Socket EOF while reading packet")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _patched_connection_close(self) -> None:
    sock = getattr(self, "_ConnectionHolder__socket", None)
    if sock is not None:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except Exception:
            pass
        try:
            sock.close()
        except Exception:
            pass


Session.ConnectionHolder.create = staticmethod(_patched_connection_create)
Session.ConnectionHolder.read = _patched_connection_read
Session.ConnectionHolder.close = _patched_connection_close

# Thread-safe CipherPair send/receive
_orig_cipher_init = CipherPair.__init__


def _patched_cipher_init(self, send_key: bytes, receive_key: bytes):
    _orig_cipher_init(self, send_key, receive_key)
    self._send_lock = threading.Lock()
    self._recv_lock = threading.Lock()


def _patched_send_encoded(self, connection: Session.ConnectionHolder, cmd: bytes, payload: bytes) -> None:
    lock = getattr(self, "_send_lock", None)
    if lock is None:
        self._send_lock = threading.Lock()
        lock = self._send_lock
    with lock:
        self._CipherPair__send_cipher.nonce(self._CipherPair__send_nonce)
        self._CipherPair__send_nonce += 1
        buffer = io.BytesIO()
        buffer.write(cmd)
        buffer.write(struct.pack(">H", len(payload)))
        buffer.write(payload)
        buffer.seek(0)
        contents = self._CipherPair__send_cipher.encrypt(buffer.read())
        mac = self._CipherPair__send_cipher.finish(4)
        connection.write(contents)
        connection.write(mac)
        connection.flush()


def _patched_receive_encoded(self, connection: Session.ConnectionHolder) -> Packet:
    lock = getattr(self, "_recv_lock", None)
    if lock is None:
        self._recv_lock = threading.Lock()
        lock = self._recv_lock
    with lock:
        try:
            self._CipherPair__receive_cipher.nonce(self._CipherPair__receive_nonce)
            self._CipherPair__receive_nonce += 1
            header_raw = connection.read(3)
            header_bytes = self._CipherPair__receive_cipher.decrypt(header_raw)
            cmd = struct.pack(">s", bytes([header_bytes[0]]))
            payload_length = (header_bytes[1] << 8) | (header_bytes[2] & 0xFF)
            if payload_length > 0:
                payload_raw = connection.read(payload_length)
                payload_bytes = self._CipherPair__receive_cipher.decrypt(payload_raw)
            else:
                payload_bytes = b""
            mac = connection.read(4)
            expected_mac = self._CipherPair__receive_cipher.finish(4)
            if mac != expected_mac:
                raise RuntimeError("Shannon MAC mismatch")
            return Packet(cmd, payload_bytes)
        except (IndexError, OSError, struct.error) as e:
            raise RuntimeError(f"Failed to receive packet: {e}")


CipherPair.__init__ = _patched_cipher_init
CipherPair.send_encoded = _patched_send_encoded
CipherPair.receive_encoded = _patched_receive_encoded


# Fix AudioKeyManager & MercuryClient class-attribute mutable state bug
def _patched_akm_init(self, session: Session):
    self._AudioKeyManager__session = session
    self._AudioKeyManager__callbacks = {}
    self._AudioKeyManager__seq_holder = 0
    self._AudioKeyManager__seq_holder_lock = threading.Condition()


def _patched_akm_sync_init(self, audio_key_manager: AudioKeyManager = None):
    self._SyncCallback__audio_key_manager = audio_key_manager
    self._SyncCallback__reference = queue.Queue()
    self._SyncCallback__reference_lock = threading.Condition()


def _patched_akm_sync_wait(self, timeout=None):
    wait_timeout = AudioKeyManager.audio_key_request_timeout if timeout is None else timeout
    with self._SyncCallback__reference_lock:
        if self._SyncCallback__reference.empty():
            self._SyncCallback__reference_lock.wait(wait_timeout)
        try:
            return self._SyncCallback__reference.get(block=False)
        except queue.Empty:
            return None


def _patched_get_audio_key(self, gid: bytes, file_id: bytes, retry: bool = True) -> bytes:
    with self._AudioKeyManager__seq_holder_lock:
        seq = self._AudioKeyManager__seq_holder
        self._AudioKeyManager__seq_holder += 1
    out = io.BytesIO()
    out.write(file_id)
    out.write(gid)
    out.write(struct.pack(">i", seq))
    out.write(self._AudioKeyManager__zero_short)
    out.seek(0)
    callback = AudioKeyManager.SyncCallback(self)
    self._AudioKeyManager__callbacks[seq] = callback
    try:
        self._AudioKeyManager__session.send(Packet.Type.request_key, out.read())
        key = callback.wait_response()
    finally:
        self._AudioKeyManager__callbacks.pop(seq, None)
    if key is None:
        if retry:
            return self.get_audio_key(gid, file_id, False)
        raise RuntimeError(f"Failed fetching audio key! gid: {gid.hex()}, fileId: {file_id.hex()}")
    return key


AudioKeyManager.__init__ = _patched_akm_init
AudioKeyManager.get_audio_key = _patched_get_audio_key
AudioKeyManager.SyncCallback.__init__ = _patched_akm_sync_init
AudioKeyManager.SyncCallback.wait_response = _patched_akm_sync_wait


def _patched_mercury_init(self, session: Session):
    self._MercuryClient__session = session
    self._MercuryClient__callbacks = {}
    self._MercuryClient__remove_callback_lock = threading.Condition()
    self._MercuryClient__partials = {}
    self._MercuryClient__seq_holder = 0
    self._MercuryClient__seq_holder_lock = threading.Condition()
    self._MercuryClient__subscriptions = []
    self._MercuryClient__subscriptions_lock = threading.Condition()


def _patched_mercury_sync_init(self):
    self._SyncCallback__reference = queue.Queue()


MercuryClient.__init__ = _patched_mercury_init
MercuryClient.SyncCallback.__init__ = _patched_mercury_sync_init


# Fix Session.Receiver, Session.close, and Session.reconnect to eliminate zombie threads
def _patched_receiver_run(self) -> None:
    session = self._Receiver__session
    while self._Receiver__running:
        if getattr(session, "_Session__closing", False) or getattr(session, "_Session__closed", False):
            break
        current_rec = getattr(session, "_Session__receiver", None)
        if current_rec is not None and current_rec is not self:
            break
        try:
            packet = session.cipher_pair.receive_encoded(session.connection)
            cmd = Packet.Type.parse(packet.cmd)
            if cmd is None:
                continue
        except Exception as ex:
            if (
                not self._Receiver__running
                or getattr(session, "_Session__closing", False)
                or getattr(session, "_Session__closed", False)
                or getattr(session, "_Session__receiver", None) not in (None, self)
            ):
                break
            self._Receiver__running = False
            logger.debug(f"[SPOTIFY SESSION] AP stream closed ({ex}), reconnecting session...")
            try:
                session.reconnect()
            except Exception:
                pass
            break

        if not self._Receiver__running:
            break

        try:
            if cmd == Packet.Type.ping:
                if session.scheduled_reconnect is not None:
                    try:
                        session.scheduler.cancel(session.scheduled_reconnect)
                    except Exception:
                        pass

                def _on_timeout(s=session):
                    if not getattr(s, "_Session__closing", False) and not getattr(s, "_Session__closed", False):
                        s.reconnect()

                session.scheduled_reconnect = session.scheduler.enter(2 * 60 + 5, 1, _on_timeout)
                session.send(Packet.Type.pong, packet.payload)
            elif cmd == Packet.Type.pong_ack:
                continue
            elif cmd == Packet.Type.country_code:
                country_str = packet.payload.decode("utf-8", errors="ignore").strip()
                session._Session__country_code = country_str
                session._Session__user_attributes["country"] = country_str
            elif cmd == Packet.Type.license_version:
                continue
            elif cmd == Packet.Type.unknown_0x10:
                continue
            elif cmd in (
                Packet.Type.mercury_sub,
                Packet.Type.mercury_unsub,
                Packet.Type.mercury_event,
                Packet.Type.mercury_req,
            ):
                session.mercury().dispatch(packet)
            elif cmd in (Packet.Type.aes_key, Packet.Type.aes_key_error):
                session.audio_key().dispatch(packet)
            elif cmd in (Packet.Type.channel_error, Packet.Type.stream_chunk_res):
                session.channel().dispatch(packet)
            elif cmd == Packet.Type.product_info:
                session.parse_product_info(packet.payload)
        except Exception as dispatch_err:
            logger.debug(f"[SPOTIFY SESSION] Packet dispatch warning: {dispatch_err}")


Session.Receiver.run = _patched_receiver_run


def _robust_session_close(self) -> None:
    """Cleanly terminate a librespot Session and guarantee its Receiver thread exits immediately."""
    self._Session__closing = True
    self._Session__closed = True
    rec = getattr(self, "_Session__receiver", None)
    if rec is not None:
        try:
            rec.stop()
        except Exception:
            pass
        self._Session__receiver = None
    conn = getattr(self, "connection", None)
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass
        self.connection = None
    for attr in ("_Session__dealer_client", "_Session__channel_manager", "_Session__event_service", "_Session__client"):
        obj = getattr(self, attr, None)
        if obj is not None:
            try:
                obj.close()
            except Exception:
                pass
            setattr(self, attr, None)
    self._Session__audio_key_manager = None
    with self._Session__auth_lock:
        self._Session__ap_welcome = None
        self.cipher_pair = None
        self._Session__auth_lock.notify_all()


Session.close = _robust_session_close


def _robust_session_reconnect(self) -> None:
    """Robust thread-safe reconnect that stops old receiver, skips dead APs, and prevents zombie sessions."""
    if getattr(self, "_Session__closing", False) or getattr(self, "_Session__closed", False):
        return

    if not hasattr(self, "_reconnect_lock"):
        self._reconnect_lock = threading.Lock()

    if not self._reconnect_lock.acquire(blocking=False):
        return

    try:
        if getattr(self, "_Session__closing", False) or getattr(self, "_Session__closed", False):
            return

        old_rec = getattr(self, "_Session__receiver", None)
        if old_rec is not None:
            try:
                old_rec.stop()
            except Exception:
                pass
            self._Session__receiver = None

        if self.connection is not None:
            try:
                self.connection.close()
            except Exception:
                pass
            self.connection = None

        max_retries = 4
        for attempt in range(1, max_retries + 1):
            if getattr(self, "_Session__closing", False) or getattr(self, "_Session__closed", False):
                return
            try:
                selected_ap = ApResolver.get_random_accesspoint()
                self.connection = Session.ConnectionHolder.create(selected_ap, self._Session__inner.conf)
                self.connect()
                self._Session__authenticate_partial(
                    Authentication.LoginCredentials(
                        typ=self._Session__ap_welcome.reusable_auth_credentials_type,
                        username=self._Session__ap_welcome.canonical_username,
                        auth_data=self._Session__ap_welcome.reusable_auth_credentials,
                    ),
                    True,
                )
                logger.info(f"[SESSION RECONNECT] Re-authenticated cleanly as {self._Session__ap_welcome.canonical_username}")
                return
            except Exception as e:
                logger.debug(f"[SESSION RECONNECT] Attempt {attempt}/{max_retries} note: {e}")
                if attempt < max_retries:
                    time.sleep(0.8 * attempt)
    finally:
        self._reconnect_lock.release()


Session.reconnect = _robust_session_reconnect


class UnavailableException(Exception):
    pass


# Session state flags to prevent spamming failed/deprecated endpoints
_personal_token_revoked = False
_spotify_audio_features_disabled = False
_cached_user_market = None

# Serializes session re-inits so concurrent callers don't stomp each other.
_session_reinit_lock = threading.Lock()


# OAuth token cache (for Client Credentials flow)
_oauth_token_cache = {
    'access_token': None,
    'expires_at': 0
}


def spotify_get_user_market(token=None) -> str:
    """
    Reliably determine the user's Spotify market code (e.g. 'RO', 'US') so Spotify
    Web API returns accurate `is_playable` status and performs automatic Track Relinking.
    """
    global _cached_user_market
    if token is not None:
        try:
            c = token.get_user_attribute("country")
            if c and len(str(c)) == 2:
                _cached_user_market = str(c).upper()
                return _cached_user_market
        except Exception:
            pass
        try:
            c = getattr(token, "_Session__country_code", None)
            if c and len(str(c)) == 2 and str(c).upper() != "EN":
                _cached_user_market = str(c).upper()
                return _cached_user_market
        except Exception:
            pass

    if _cached_user_market:
        return _cached_user_market

    # Fallback: query /v1/me once if personal OAuth token or user session token is available
    try:
        personal_token = spotify_get_personal_oauth_token()
        if personal_token:
            me = make_call(f"{BASE_URL}/me", headers={"Authorization": f"Bearer {personal_token}"})
            if isinstance(me, dict) and me.get("country"):
                _cached_user_market = me["country"].upper()
                return _cached_user_market
    except Exception:
        pass

    return _cached_user_market or ""


def spotify_get_oauth_token():
    """
    Get OAuth access token using Client Credentials flow.
    Uses your own Spotify app credentials instead of librespot tokens.
    Recommended for Web API calls to avoid 429 rate limiting.
    """
    if _oauth_token_cache['access_token'] and time.time() < _oauth_token_cache['expires_at']:
        return _oauth_token_cache['access_token']

    client_id = config.get('spotify_webapi_override_client_id', '').strip()
    client_secret = config.get('spotify_webapi_override_client_secret', '').strip()

    if not client_id or not client_secret:
        return None

    credentials = f"{client_id}:{client_secret}"
    credentials_b64 = base64.b64encode(credentials.encode()).decode()

    token_url = "https://accounts.spotify.com/api/token"
    headers = {
        "Authorization": f"Basic {credentials_b64}",
        "Content-Type": "application/x-www-form-urlencoded"
    }
    data = {"grant_type": "client_credentials"}

    try:
        logger.info("[OAUTH] Requesting new access token from Spotify")
        response = requests.post(token_url, headers=headers, data=data, timeout=10)

        if response.status_code == 200:
            token_data = response.json()
            access_token = token_data['access_token']
            expires_in = token_data['expires_in']

            _oauth_token_cache['access_token'] = access_token
            _oauth_token_cache['expires_at'] = time.time() + expires_in - 300

            logger.info(f"[OAUTH] Successfully obtained access token (expires in {expires_in}s)")
            return access_token
        else:
            logger.error(f"[OAUTH] Failed to get access token: {response.status_code} - {response.text}")
            return None

    except Exception as e:
        logger.error(f"[OAUTH] Exception while getting access token: {str(e)}")
        return None


def spotify_get_personal_token_info():
    """Return dictionary with status info about personal OAuth token."""
    from ..otsconfig import config_dir
    cache_path = os.path.join(config_dir(), 'spotify_personal_token.json')
    if not os.path.exists(cache_path):
        return {'status': 'disconnected', 'message': 'Not Configured (using Client Credentials)'}
    try:
        with open(cache_path, 'r') as f:
            data = json.load(f)
        if data.get('revoked', False) or _personal_token_revoked:
            return {'status': 'revoked', 'message': 'Token Revoked / Expired — Click Authorize to reconnect'}
        expires_at = data.get('expires_at', 0)
        now = time.time()
        if now < expires_at:
            mins = int((expires_at - now) / 60)
            return {'status': 'connected', 'message': f'Active (token valid for {mins}m, auto-refreshes)'}
        elif data.get('refresh_token'):
            return {'status': 'connected', 'message': 'Active (refreshable)'}
        else:
            return {'status': 'expired', 'message': 'Expired — Click Authorize to reconnect'}
    except Exception as e:
        return {'status': 'error', 'message': str(e)}


def spotify_start_oauth_flow(callback_port=8888, on_complete=None):
    """
    Start a local HTTP server on callback_port (default 8888),
    open the system browser to the Spotify Authorization page, and exchange the code for
    access & refresh tokens upon callback.
    """
    from ..otsconfig import config_dir
    client_id = config.get('spotify_webapi_override_client_id', '').strip() or 'f5c19dd31ab6405bb2cad99d25c4717a'
    client_secret = config.get('spotify_webapi_override_client_secret', '').strip() or '2616076c78f24409bbc28aa5975c059f'
    redirect_uri = f"http://127.0.0.1:{callback_port}/callback"
    scopes = "playlist-read-private playlist-read-collaborative user-library-read user-read-private user-read-email"

    class OAuthHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_GET(self):
            parsed = urllib.parse.urlparse(self.path)
            query = urllib.parse.parse_qs(parsed.query)

            if "code" in query:
                code = query["code"][0]
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                html = """<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8">
  <title>TheBetterSpot - Spotify Connected</title>
  <style>
    body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; background: #121212; color: #fff; display: flex; justify-content: center; align-items: center; height: 100vh; margin: 0; }
    .card { background: #1e1e1e; border: 1px solid #333; border-radius: 12px; padding: 40px; text-align: center; max-width: 440px; box-shadow: 0 8px 24px rgba(0,0,0,0.5); }
    h1 { color: #1DB954; margin-top: 0; font-size: 26px; }
    p { color: #b3b3b3; line-height: 1.5; font-size: 15px; }
  </style>
</head>
<body>
  <div class="card">
    <h1>✓ Spotify Connected!</h1>
    <p>Your Spotify Personal OAuth credentials have been saved to TheBetterSpot.</p>
    <p style="color: #666; font-size: 13px;">You can now close this tab and return to TheBetterSpot.</p>
  </div>
</body>
</html>"""
                self.wfile.write(html.encode('utf-8'))

                token_url = "https://accounts.spotify.com/api/token"
                credentials = f"{client_id}:{client_secret}"
                b64_creds = base64.b64encode(credentials.encode()).decode()
                headers = {
                    "Authorization": f"Basic {b64_creds}",
                    "Content-Type": "application/x-www-form-urlencoded"
                }
                data = {
                    "grant_type": "authorization_code",
                    "code": code,
                    "redirect_uri": redirect_uri
                }
                try:
                    resp = requests.post(token_url, headers=headers, data=data, timeout=15)
                    if resp.status_code == 200:
                        token_info = resp.json()
                        token_info["expires_at"] = int(time.time() + token_info.get("expires_in", 3600))
                        token_info["revoked"] = False
                        cache_path = os.path.join(config_dir(), 'spotify_personal_token.json')
                        with open(cache_path, 'w') as f:
                            json.dump(token_info, f, indent=2)
                        global _personal_token_revoked
                        _personal_token_revoked = False
                        logger.info("[AUTH] Spotify Personal OAuth authorization successfully completed!")
                        if on_complete:
                            on_complete(True, "Connected successfully")
                    else:
                        logger.error(f"[AUTH] Failed to exchange code for token: {resp.text}")
                        if on_complete:
                            on_complete(False, f"Token exchange failed: {resp.text}")
                except Exception as ex:
                    logger.error(f"[AUTH] Exception during token exchange: {ex}")
                    if on_complete:
                        on_complete(False, str(ex))
            elif "error" in query:
                err = query["error"][0]
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(f"<h3>Spotify Authorization Declined: {err}</h3>".encode())
                if on_complete:
                    on_complete(False, f"Authorization error: {err}")
            else:
                self.send_response(404)
                self.end_headers()

    def _server_thread():
        try:
            server = http.server.HTTPServer(('127.0.0.1', callback_port), OAuthHandler)
            server.timeout = 180
            logger.info(f"[AUTH] Listening for Spotify OAuth callback on 127.0.0.1:{callback_port}...")

            auth_params = {
                "client_id": client_id,
                "response_type": "code",
                "redirect_uri": redirect_uri,
                "scope": scopes,
                "show_dialog": "true"
            }
            auth_url = "https://accounts.spotify.com/authorize?" + urllib.parse.urlencode(auth_params)
            webbrowser.open(auth_url)

            server.handle_request()
            server.server_close()
        except Exception as e:
            logger.error(f"[AUTH] OAuth server error: {e}")
            if on_complete:
                on_complete(False, str(e))

    th = threading.Thread(target=_server_thread, daemon=True)
    th.start()


def spotify_get_personal_oauth_token():
    """
    Get a personal OAuth token from cache to avoid shared rate limits.
    This provides user-delegated context (like playlist-read-private) with a dedicated quota.
    """
    global _personal_token_revoked
    if _personal_token_revoked:
        return None

    from ..otsconfig import config_dir
    cache_path = os.path.join(config_dir(), 'spotify_personal_token.json')
    legacy_ots_path = os.path.expanduser('~/.config/onthespot/spotify_personal_token.json')
    legacy_path = os.path.expanduser('~/Desktop/SuperSync/app/.spotify_cache')

    if not os.path.exists(cache_path):
        for candidate in (legacy_ots_path, legacy_path):
            if os.path.exists(candidate):
                try:
                    import shutil
                    shutil.copy2(candidate, cache_path)
                    logger.info(f"[AUTH] Migrated personal OAuth token from {candidate}")
                    break
                except Exception as e:
                    logger.error(f"[AUTH] Failed to migrate token: {e}")

    if not os.path.exists(cache_path):
        return None

    try:
        with open(cache_path, 'r') as f:
            token_data = json.load(f)

        if token_data.get('revoked', False):
            _personal_token_revoked = True
            return None

        if time.time() < token_data.get('expires_at', 0) - 60:
            return token_data.get('access_token')

        if not token_data.get('refresh_token'):
            _personal_token_revoked = True
            return None

        logger.info("[AUTH] Personal OAuth token expired, refreshing via credentials")
        client_id = config.get('spotify_webapi_override_client_id', '').strip() or 'f5c19dd31ab6405bb2cad99d25c4717a'
        client_secret = config.get('spotify_webapi_override_client_secret', '').strip() or '2616076c78f24409bbc28aa5975c059f'
        credentials_b64 = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()

        token_url = "https://accounts.spotify.com/api/token"
        headers = {
            "Authorization": f"Basic {credentials_b64}",
            "Content-Type": "application/x-www-form-urlencoded"
        }
        data = {
            "grant_type": "refresh_token",
            "refresh_token": token_data.get("refresh_token")
        }

        response = requests.post(token_url, headers=headers, data=data, timeout=10)
        if response.status_code == 200:
            new_data = response.json()
            token_data['access_token'] = new_data['access_token']
            token_data['expires_at'] = int(time.time() + new_data.get('expires_in', 3600))
            if 'refresh_token' in new_data:
                token_data['refresh_token'] = new_data['refresh_token']
            token_data['revoked'] = False
            _personal_token_revoked = False

            with open(cache_path, 'w') as f:
                json.dump(token_data, f, indent=2)

            logger.info("[AUTH] Successfully refreshed personal OAuth token")
            return token_data['access_token']
        else:
            logger.warning(f"[AUTH] Failed to refresh personal token: {response.text}")
            token_data['revoked'] = True
            _personal_token_revoked = True
            try:
                with open(cache_path, 'w') as f:
                    json.dump(token_data, f, indent=2)
            except Exception:
                pass
            return None
    except Exception as e:
        logger.error(f"[AUTH] Error reading/refreshing personal token: {e}")
        return None


def spotify_get_auth_header(user_context=False):
    """
    Get Authorization header for Spotify Web API calls.
    """
    if user_context:
        personal_token = spotify_get_personal_oauth_token()
        if personal_token:
            return {'Authorization': f'Bearer {personal_token}'}

        oauth_token = spotify_get_oauth_token()
        if oauth_token:
            return {'Authorization': f'Bearer {oauth_token}'}

        try:
            from ..accounts import get_account_token
            session = get_account_token('spotify')
            if session:
                for scope in ('playlist-read-private', 'playlist-read', 'user-read-private', 'user-read-email'):
                    try:
                        token = session.tokens().get(scope)
                        if token:
                            return {'Authorization': f'Bearer {token}'}
                    except Exception:
                        pass
        except Exception as e:
            logger.error(f"[AUTH] Error accessing librespot token: {str(e)}")
    else:
        oauth_token = spotify_get_oauth_token()
        if oauth_token:
            return {'Authorization': f'Bearer {oauth_token}'}

        personal_token = spotify_get_personal_oauth_token()
        if personal_token:
            return {'Authorization': f'Bearer {personal_token}'}

        try:
            from ..accounts import get_account_token
            session = get_account_token('spotify')
            if session:
                for scope in ('user-read-email', 'user-read-private'):
                    try:
                        token = session.tokens().get(scope)
                        if token:
                            return {'Authorization': f'Bearer {token}'}
                    except Exception:
                        pass
        except Exception as e:
            logger.error(f"[AUTH] Error accessing librespot token: {str(e)}")

    logger.error("[AUTH] All authentication methods failed - no valid token available")
    return None


class MirrorSpotifyPlayback(QObject):
    def __init__(self):
        super().__init__()
        self.thread = None
        self.is_running = False

    def start(self):
        if self.thread is None:
            logger.info('Starting SpotifyMirrorPlayback')
            self.is_running = True
            self.thread = threading.Thread(target=self.run, daemon=True)
            self.thread.start()
        else:
            logger.warning('SpotifyMirrorPlayback is already running.')

    def stop(self):
        if self.thread is not None:
            logger.info('Stopping SpotifyMirrorPlayback')
            self.is_running = False
            self.thread.join()
            self.thread = None
        else:
            logger.warning('SpotifyMirrorPlayback is not running.')

    def run(self):
        from ..accounts import get_account_token
        while self.is_running:
            time.sleep(5)
            try:
                token = get_account_token('spotify').tokens()
            except (AttributeError, IndexError):
                continue
            url = f"{BASE_URL}/me/player/currently-playing"
            try:
                resp = requests.get(url, headers={"Authorization": f"Bearer {token.get('user-read-currently-playing')}"}, timeout=10)
            except Exception:
                logger.info("Session Expired, reinitializing...")
                parsing_index = config.get('active_account_number')
                spotify_re_init_session(account_pool[parsing_index])
                token = account_pool[parsing_index]['login']['session']
                continue
            if resp.status_code == 200:
                data = resp.json()
                if data.get('currently_playing_type') == 'track' and data.get('item'):
                    item_id = data['item']['id']
                    if item_id not in pending and item_id not in download_queue:
                        parent_category = 'track'
                        playlist_name = ''
                        playlist_by = ''
                        if data.get('context') is not None:
                            if data['context'].get('type') == 'playlist':
                                match = re.search(r'spotify:playlist:(\w+)', data['context'].get('uri', ''))
                                if match:
                                    playlist_id = match.group(1)
                                else:
                                    continue
                                token = get_account_token('spotify')
                                playlist_name, playlist_by = spotify_get_playlist_data(token, playlist_id)
                                parent_category = 'playlist'
                            elif data['context'].get('type') == 'collection':
                                playlist_name = 'Liked Songs'
                                playlist_by = 'me'
                                parent_category = 'playlist'
                            elif data['context'].get('type') in ('album', 'artist'):
                                parent_category = 'album'
                        with pending_lock:
                            pending[item_id] = {
                                'local_id': item_id,
                                'item_service': 'spotify',
                                'item_type': 'track',
                                'item_id': item_id,
                                'parent_category': parent_category,
                                'playlist_name': playlist_name,
                                'playlist_by': playlist_by,
                                'playlist_number': '?'
                            }
                        logger.info(f'Mirror Spotify Playback added track to download queue: https://open.spotify.com/track/{item_id}')
                        continue
                else:
                    continue
            else:
                continue


def spotify_new_session():
    os.makedirs(os.path.join(cache_dir(), 'sessions'), exist_ok=True)

    uuid_uniq = str(uuid.uuid4())
    session_json_path = os.path.join(os.path.join(cache_dir(), 'sessions'),
                 f"ots_login_{uuid_uniq}.json")

    CLIENT_ID: str = "65b708073fc0480ea92a077233ca87bd"
    ZeroconfServer._ZeroconfServer__default_get_info_fields['clientID'] = CLIENT_ID
    zs_builder = ZeroconfServer.Builder()
    zs_builder.device_name = 'TheBetterSpot'
    zs_builder.conf.stored_credentials_file = session_json_path
    zs = zs_builder.create()
    logger.info("Zeroconf login service started")

    while True:
        time.sleep(1)
        if zs.has_valid_session():
            logger.info(f"Grabbed {zs._ZeroconfServer__session} for {zs._ZeroconfServer__session.username()}")
            if zs._ZeroconfServer__session.username() in config.get('accounts'):
                logger.info("Account already exists")
                return False
            else:
                try:
                    with open(session_json_path, 'r') as file:
                        zeroconf_login = json.load(file)
                except Exception as e:
                    logger.error(f"Error reading zeroconf credentials: {str(e)}")
                    return False
                cfg_copy = config.get('accounts').copy()
                new_user = {
                    "uuid": uuid_uniq,
                    "service": "spotify",
                    "active": True,
                    "login": {
                        "username": zeroconf_login["username"],
                        "credentials": zeroconf_login["credentials"],
                        "type": zeroconf_login["type"],
                    }
                }
                zs.close()
                cfg_copy.append(new_user)
                config.set('accounts', cfg_copy)
                config.save()
                logger.info("New account added to config.")
                return True


def spotify_login_user(account):
    uuid_val = account.get('uuid', 'unknown')
    username = account.get('login', {}).get('username', 'unknown')
    try:
        session_dir = os.path.join(cache_dir(), "sessions")
        os.makedirs(session_dir, exist_ok=True)
        session_json_path = os.path.join(session_dir, f"ots_login_{uuid_val}.json")
        try:
            with open(session_json_path, 'w') as file:
                json.dump(account['login'], file)
            logger.info(f"Login information for '{username[:4]}*******' written to {session_json_path}")
        except IOError as e:
            logger.error(f"Error writing to file {session_json_path}: {str(e)}")

        session_cfg = Session.Configuration.Builder().set_stored_credential_file(session_json_path).build()
        session = None
        try:
            session = Session.Builder(conf=session_cfg).stored_file(session_json_path).create()
        except Exception:
            time.sleep(1.5)
            session = Session.Builder(conf=session_cfg).stored_file(session_json_path).create()
        logger.info(f"Login successful for user '{username[:4]}*******'")
        account_type = session.get_user_attribute("type") or "premium"
        bitrate = "320k" if account_type == "premium" else "160k"
        # Prime user market cache
        spotify_get_user_market(session)
        account_pool.append({
            "uuid": uuid_val,
            "username": username,
            "service": "spotify",
            "status": "active",
            "account_type": account_type,
            "bitrate": bitrate,
            "login": {
                "session": session,
                "session_path": session_json_path,
            }
        })
        return True
    except Exception as e:
        logger.error(f"Spotify login exception: {str(e)}\nTraceback: {traceback.format_exc()}")
        account_pool.append({
            "uuid": uuid_val,
            "username": username,
            "service": "spotify",
            "status": "error",
            "account_type": "N/A",
            "bitrate": "N/A",
            "login": {
                "session": "",
                "session_path": "",
            }
        })
        return False


def spotify_re_init_session(account):
    """
    Safely re-initialise a dead/broken librespot session without creating zombie threads.
    """
    session_json_path = os.path.join(cache_dir(), "sessions", f"ots_login_{account['uuid']}.json")

    with _session_reinit_lock:
        current_session = account.get('login', {}).get('session')
        if is_session_alive(current_session):
            return True

        if current_session and hasattr(current_session, 'close'):
            try:
                current_session.close()
            except Exception:
                pass
        account['login']['session'] = None
        account['status'] = 'reconnecting'

        max_attempts = 3
        for attempt in range(1, max_attempts + 1):
            try:
                logger.info(f"[SESSION] Re-init attempt {attempt}/{max_attempts} for {account.get('username', '?')[:4]}****")
                session_conf = Session.Configuration.Builder().set_stored_credential_file(session_json_path).build()
                session = Session.Builder(conf=session_conf).stored_file(session_json_path).create()
                account['login']['session_path'] = session_json_path
                account['login']['session'] = session
                account['status'] = 'active'
                account_type = session.get_user_attribute("type") or "premium"
                account['account_type'] = account_type
                account['bitrate'] = "320k" if account_type == "premium" else "160k"
                logger.info(f"[SESSION] Re-init successful on attempt {attempt}")
                return True
            except Exception as e:
                logger.warning(f"[SESSION] Re-init attempt {attempt}/{max_attempts} failed: {e}")
                if attempt < max_attempts:
                    time.sleep(attempt * 2)

        logger.error("[SESSION] All re-init attempts failed")
        account['status'] = 'error'
        return False


def is_session_alive(session):
    """
    Check if a librespot Session is genuinely alive and capable of making requests.
    """
    if session is None:
        return False
    if getattr(session, '_Session__closed', False) is True or getattr(session, '_Session__closing', False) is True:
        return False
    if hasattr(session, 'is_valid'):
        try:
            if not session.is_valid():
                return False
        except Exception:
            return False

    conn = getattr(session, 'connection', None)
    if conn is None:
        return False
    sock = getattr(conn, '_ConnectionHolder__socket', None)
    if sock is not None:
        try:
            if sock.fileno() == -1:
                return False
        except Exception:
            return False

    receiver = getattr(session, '_Session__receiver', None)
    if receiver is not None:
        thread = getattr(receiver, '_Receiver__thread', None)
        if thread is not None:
            try:
                if not thread.is_alive():
                    return False
            except Exception:
                return False

    return True


def spotify_get_token(parsing_index):
    try:
        account = account_pool[parsing_index]
        token = account.get('login', {}).get('session')
        if not is_session_alive(token):
            raise AttributeError("Session missing or disconnected")
    except (OSError, AttributeError, KeyError, IndexError):
        logger.info(f'Session for {account_pool[parsing_index].get("username", "unknown")} is disconnected, re-initializing...')
        spotify_re_init_session(account_pool[parsing_index])
        token = account_pool[parsing_index]['login']['session']
    return token


def spotify_get_artist_album_ids(token, artist_id):
    logger.info(f"Getting album ids for artist: '{artist_id}'")
    items = []
    offset = 0
    limit = 50
    market_code = spotify_get_user_market(token)
    market_param = f'&market={market_code}' if market_code else ''

    while True:
        auth_header = spotify_get_auth_header()
        if not auth_header:
            logger.error("Failed to get authentication header")
            return []

        url = f'{BASE_URL}/artists/{artist_id}/albums?include_groups=album%2Csingle&limit={limit}&offset={offset}{market_param}'
        artist_data = make_call(url, headers=auth_header)
        if not artist_data or not isinstance(artist_data, dict) or 'items' not in artist_data:
            break

        offset += limit
        items.extend(artist_data.get('items', []))

        if artist_data.get('total', 0) <= offset:
            break

    item_ids = []
    for album in items:
        if album and album.get('id'):
            item_ids.append(album['id'])
    return item_ids


def spotify_get_playlist_data(token, playlist_id):
    logger.info(f"Get playlist data for playlist: {playlist_id}")
    auth_header = spotify_get_auth_header(user_context=True)
    if not auth_header:
        logger.error("Failed to get authentication header")
        return "Unknown", "Unknown"
    resp = make_call(f'{BASE_URL}/playlists/{playlist_id}?fields=name,owner(display_name),snapshot_id', headers=auth_header, skip_cache=True, max_retry_after=120)
    if not resp:
        auth_header_cc = spotify_get_auth_header(user_context=False)
        if auth_header_cc and auth_header_cc != auth_header:
            resp = make_call(f'{BASE_URL}/playlists/{playlist_id}?fields=name,owner(display_name),snapshot_id', headers=auth_header_cc, skip_cache=True, max_retry_after=120)
    if not resp:
        logger.error(f"Failed to get playlist data for {playlist_id}")
        return "Unknown", "Unknown"
    return resp.get('name', 'Unknown'), (resp.get('owner') or {}).get('display_name', 'Unknown')


def spotify_get_lyrics(token, item_id, item_type, metadata, filepath):
    if config.get('download_lyrics'):
        lyrics = []
        try:
            if item_type == "track":
                url = f'https://spclient.wg.spotify.com/color-lyrics/v2/track/{item_id}?format=json&market=from_token'
            elif item_type == "episode":
                url = f"https://spclient.wg.spotify.com/transcript-read-along/v2/episode/{item_id}?format=json&market=from_token"
            else:
                return False

            # Check negative-lyrics cache so 404 tracks aren't re-queried every session
            from ..utils import md5
            neg_cache_file = os.path.join(config.get('_cache_dir'), 'reqcache', f'no_lyrics_{md5(url.encode()).hexdigest()}.json')
            if os.path.isfile(neg_cache_file):
                return None

            headers = {
                'app-platform': 'WebPlayer',
                'Authorization': f'Bearer {token.tokens().get("user-read-email")}',
                'user-agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36'
            }

            try:
                resp = make_call(url, headers=headers)
                if resp is None:
                    # Cache negative response (404 = track has no lyrics on Spotify)
                    try:
                        os.makedirs(os.path.dirname(neg_cache_file), exist_ok=True)
                        with open(neg_cache_file, 'w', encoding='utf-8') as nf:
                            nf.write('{"no_lyrics": true}')
                    except Exception:
                        pass
                    return None
            except requests.exceptions.RequestException:
                return None

            if not config.get('only_download_plain_lyrics'):
                if config.get("embed_branding"):
                    lyrics.append('[re:TheBetterSpot]')

                for key in metadata.keys():
                    value = metadata[key]
                    if key in ['title', 'track_title', 'tracktitle'] and config.get("embed_name"):
                        lyrics.append(f'[ti:{value}]')
                    elif key == 'artists' and config.get("embed_artist"):
                        lyrics.append(f'[ar:{value}]')
                    elif key in ['album_name', 'album'] and config.get("embed_album"):
                        lyrics.append(f'[al:{value}]')
                    elif key in ['writers'] and config.get("embed_writers"):
                        lyrics.append(f'[au:{value}]')

                if item_type == "track":
                    provider = (resp.get("lyrics") or {}).get("provider")
                    if provider:
                        lyrics.append(f'[by:{provider}]')

                if config.get("embed_length") and metadata.get('length'):
                    try:
                        l_ms = int(metadata['length'])
                        digit = "0" if round((l_ms/1000)/60) < 10 else ""
                        lyrics.append(f'[length:{digit}{round((l_ms/1000)/60)}:{round((l_ms/1000)%60)}]\n')
                    except (ValueError, TypeError):
                        pass

            default_length = len(lyrics)

            if item_type == "track":
                lyrics_dict = resp.get("lyrics") or {}
                sync_type = lyrics_dict.get("syncType")
                lines = lyrics_dict.get("lines") or []
                if sync_type == "LINE_SYNCED":
                    for line in lines:
                        try:
                            minutes, seconds = divmod(int(line['startTimeMs']) / 1000, 60)
                            if not config.get('only_download_plain_lyrics'):
                                lyrics.append(f'[{minutes:0>2.0f}:{seconds:05.2f}] {line.get("words", "")}')
                            else:
                                lyrics.append(line.get("words", ""))
                        except Exception:
                            continue
                elif sync_type == "UNSYNCED" and not config.get("only_download_synced_lyrics"):
                    lyrics = [line.get('words', '') for line in lines if line and 'words' in line]

            elif item_type == "episode":
                if resp.get("timeSyncedStatus") == "SYLLABLE_SYNCED":
                    for line in resp.get("section", []):
                        try:
                            minutes, seconds = divmod(int(line['startMs']) / 1000, 60)
                            lyrics.append(f'[{minutes:0>2.0f}:{seconds:05.2f}] {line["text"]["sentence"]["text"]}')
                        except Exception:
                            pass

        except Exception as e:
            logger.error(f'Failed to get lyrics for {item_id}: {str(e)}')

        merged_lyrics = '\n'.join(lyrics)

        if lyrics:
            if len(lyrics) <= default_length:
                return False
            if config.get('save_lrc_file'):
                with open(filepath + '.lrc', 'w', encoding='utf-8') as f:
                    f.write(merged_lyrics)
            if config.get('embed_lyrics'):
                if item_type == "track":
                    lang = (resp.get('lyrics') or {}).get('language', 'und')
                    return {"lyrics": merged_lyrics, "language": lang}
                if item_type == "episode":
                    return {"lyrics": merged_lyrics, "language": "und"}
            else:
                return True
    return False


def _prime_track_reqcache_from_playlist_item(track_obj: dict, market_code: str):
    """
    Store track object fetched inside a playlist response directly into reqcache
    so subsequent spotify_get_track_metadata calls hit local disk cache (0 extra API calls).
    """
    if not track_obj or not isinstance(track_obj, dict):
        return
    tid = track_obj.get('id')
    linked_id = (track_obj.get('linked_from') or {}).get('id')
    if not tid:
        return
    try:
        from ..utils import md5
        reqcache_dir = os.path.join(config.get('_cache_dir'), 'reqcache')
        os.makedirs(reqcache_dir, exist_ok=True)
        payload = json.dumps({'tracks': [track_obj]})
        market_param = f'&market={market_code}' if market_code else ''
        for candidate_id in filter(None, {tid, linked_id}):
            for mp in {market_param, ''}:
                url = f'{BASE_URL}/tracks?ids={candidate_id}{mp}'
                request_key = md5(url.encode()).hexdigest()
                cache_file = os.path.join(reqcache_dir, request_key + '.json')
                if not os.path.exists(cache_file):
                    with open(cache_file, 'w', encoding='utf-8') as cf:
                        cf.write(payload)
    except Exception:
        pass


def spotify_get_playlist_items(token, playlist_id):
    logger.info(f"Getting items in playlist: '{playlist_id}'")
    items = []
    offset = 0
    limit = 100
    market_code = spotify_get_user_market(token)
    market_param = f'&market={market_code}' if market_code else ''

    while True:
        url = f'{BASE_URL}/playlists/{playlist_id}/tracks?additional_types=track%2Cepisode&offset={offset}&limit={limit}{market_param}'
        auth_header = spotify_get_auth_header(user_context=True)
        if not auth_header:
            logger.error("Failed to get authentication header for playlist items")
            if offset > 0:
                raise RuntimeError(f"Failed to get auth header during playlist fetch for '{playlist_id}' at offset {offset}")
            return []

        resp = None
        try:
            resp = make_call(url, headers=auth_header, skip_cache=True, max_retry_after=120)
        except Exception as e:
            logger.error(f"Error calling playlist tracks API: {e}")

        if not resp or 'items' not in resp:
            logger.info(f"User token failed/rate-limited for playlist '{playlist_id}', trying Client Credentials fallback...")
            auth_header_cc = spotify_get_auth_header(user_context=False)
            if auth_header_cc and auth_header_cc != auth_header:
                try:
                    resp = make_call(url, headers=auth_header_cc, skip_cache=True, max_retry_after=120)
                except Exception as e:
                    logger.error(f"Client Credentials fallback also failed: {e}")

        if not resp or 'items' not in resp:
            logger.error(f"Failed to fetch tracks for playlist '{playlist_id}' at offset {offset}")
            if offset > 0:
                raise RuntimeError(f"Incomplete playlist fetch for '{playlist_id}' at offset {offset} - aborting to prevent partial wipe")
            break

        page_items = resp.get('items', [])
        for it in page_items:
            if it and isinstance(it.get('track'), dict):
                _prime_track_reqcache_from_playlist_item(it['track'], market_code)

        offset += limit
        items.extend(page_items)

        if resp.get('total', 0) <= offset:
            break
    return items


def spotify_get_liked_songs(token):
    logger.info("Getting liked songs")
    items = []
    offset = 0
    limit = 50
    market_code = spotify_get_user_market(token)
    market_param = f'&market={market_code}' if market_code else ''

    while True:
        url = f'{BASE_URL}/me/tracks?offset={offset}&limit={limit}{market_param}'
        auth_header = spotify_get_auth_header(user_context=True)
        if not auth_header:
            break

        resp = make_call(url, headers=auth_header, skip_cache=True)
        if not resp or not isinstance(resp, dict) or 'items' not in resp:
            break

        page_items = resp.get('items', [])
        for it in page_items:
            if it and isinstance(it.get('track'), dict):
                _prime_track_reqcache_from_playlist_item(it['track'], market_code)

        offset += limit
        items.extend(page_items)

        if resp.get('total', 0) <= offset:
            break
    return items


def spotify_get_user_playlists(token, refresh_cache=False, cache_only=False):
    logger.info("Getting user playlists")

    acc_uuid = None
    try:
        parsing_index = config.get('active_account_number')
        acc_uuid = account_pool[parsing_index].get('uuid')
    except Exception:
        pass

    if not acc_uuid:
        for acc in config.get('accounts', []):
            if acc.get('service') == 'spotify' and acc.get('uuid'):
                acc_uuid = acc.get('uuid')
                break

    cache_file = os.path.join(cache_dir(), f"playlists_cache_{acc_uuid}.json") if acc_uuid else None

    cache_ttl = 86400
    if cache_file and not refresh_cache and os.path.exists(cache_file):
        if cache_only or (time.time() - os.path.getmtime(cache_file)) < cache_ttl:
            logger.info("Loading playlists from local cache")
            try:
                with open(cache_file, 'r', encoding='utf-8') as f:
                    cached = json.load(f)
                    if cached:
                        return cached
            except Exception:
                logger.error("Failed to load playlist cache, will re-fetch")

    if cache_only:
        logger.info("cache_only=True and no valid cache found, skipping API call")
        return []

    playlists = []
    offset = 0
    limit = 50

    while True:
        resp = None
        personal_token = spotify_get_personal_oauth_token()

        if personal_token:
            url = f'{BASE_URL}/me/playlists?offset={offset}&limit={limit}'
            try:
                resp = make_call(url, headers={'Authorization': f'Bearer {personal_token}'}, skip_cache=True, max_retry_after=15)
            except Exception as e:
                logger.error(f"Error fetching /me/playlists with personal token: {e}")

        if not resp:
            username = None
            try:
                p_idx = config.get('active_account_number', 0)
                if account_pool and p_idx < len(account_pool):
                    username = account_pool[p_idx].get('username')
            except Exception:
                pass
            if not username:
                for acc in config.get('accounts', []):
                    if acc.get('service') == 'spotify' and acc.get('login', {}).get('username'):
                        username = acc['login']['username']
                        break

            if username:
                try:
                    fallback_url = f'{BASE_URL}/users/{username}/playlists?offset={offset}&limit={limit}'
                    fallback_auth = spotify_get_auth_header(user_context=False)
                    if fallback_auth:
                        resp = make_call(fallback_url, headers=fallback_auth, skip_cache=True, max_retry_after=60)
                except Exception as fb_err:
                    logger.error(f"Fallback /users/{username}/playlists failed: {fb_err}")
                    resp = None

        if not resp:
            try:
                librespot_auth = spotify_get_auth_header(user_context=True)
                if librespot_auth:
                    url = f'{BASE_URL}/me/playlists?offset={offset}&limit={limit}'
                    resp = make_call(url, headers=librespot_auth, skip_cache=True, max_retry_after=30)
            except Exception as e:
                logger.error(f"Librespot /me/playlists failed: {e}")

            if not resp:
                logger.error("Empty or error response from /me/playlists and fallback")
                if cache_file and os.path.exists(cache_file):
                    try:
                        with open(cache_file, 'r', encoding='utf-8') as f:
                            logger.info("Loaded stale playlist cache as fallback")
                            return json.load(f)
                    except Exception:
                        pass
                break

        for item in resp.get('items', []):
            if item:
                images = item.get('images') or []
                owner = item.get('owner') or {}
                tracks = item.get('tracks') or {}
                playlists.append({
                    'id': item.get('id', ''),
                    'name': item.get('name', 'Unknown'),
                    'owner': owner.get('display_name', 'Unknown'),
                    'total_tracks': tracks.get('total', 0),
                    'image_url': images[0]['url'] if images else '',
                    'public': item.get('public', False),
                    'snapshot_id': item.get('snapshot_id', '')
                })

        offset += limit
        if resp.get('total', 0) <= offset:
            break

    if cache_file and playlists:
        try:
            os.makedirs(os.path.dirname(cache_file), exist_ok=True)
            with open(cache_file, 'w', encoding='utf-8') as f:
                json.dump(playlists, f)
            logger.info(f"Saved {len(playlists)} playlists to local cache")
        except Exception:
            logger.error("Failed to save playlist cache")

    if playlists:
        try:
            from ..db import get_db
            conn = get_db()
            with conn:
                for pl in playlists:
                    conn.cursor().execute(
                        """
                        INSERT INTO playlists (playlist_id, playlist_name, service, total_tracks, updated_at)
                        VALUES (?, ?, 'spotify', ?, CURRENT_TIMESTAMP)
                        ON CONFLICT(playlist_id) DO UPDATE SET
                            playlist_name=excluded.playlist_name,
                            total_tracks=excluded.total_tracks,
                            updated_at=CURRENT_TIMESTAMP
                        """,
                        (pl['id'], pl['name'], pl.get('total_tracks', 0))
                    )
        except Exception as e:
            logger.warning(f"Failed to update playlists table: {e}")

    return playlists


def spotify_get_your_episodes(token):
    logger.info("Getting your episodes")
    items = []
    offset = 0
    limit = 50

    while True:
        auth_header = spotify_get_auth_header(user_context=True)
        if not auth_header:
            break
        url = f'{BASE_URL}/me/episodes?offset={offset}&limit={limit}'

        resp = make_call(url, headers=auth_header, skip_cache=True)
        if not resp or not isinstance(resp, dict) or 'items' not in resp:
            break

        offset += limit
        items.extend(resp.get('items', []))

        if resp.get('total', 0) <= offset:
            break
    return items


def spotify_get_album_track_ids(token, album_id):
    logger.info(f"Getting tracks from album: {album_id}")
    tracks = []
    offset = 0
    limit = 50
    market_code = spotify_get_user_market(token)
    market_param = f'&market={market_code}' if market_code else ''

    while True:
        url = f'{BASE_URL}/albums/{album_id}/tracks?offset={offset}&limit={limit}{market_param}'
        auth_header = spotify_get_auth_header()
        if not auth_header:
            logger.error("Failed to get authentication header")
            return []
        resp = make_call(url, headers=auth_header)
        if not resp or not isinstance(resp, dict) or 'items' not in resp:
            break

        offset += limit
        tracks.extend(resp.get('items', []))

        if resp.get('total', 0) <= offset:
            break

    item_ids = []
    for track in tracks:
        if track and track.get('id'):
            item_ids.append(track['id'])
    return item_ids


def spotify_get_search_results(token, search_term, content_types, filter_tracks=True, filter_albums=True, filter_artists=True, filter_playlists=True):
    logger.info(f"Get search result for term '{search_term}'")
    auth_header = spotify_get_auth_header()
    if not auth_header:
        logger.error("Failed to get authentication header")
        return []
    headers = auth_header

    params = {
        'limit': config.get("max_search_results"),
        'offset': '0',
        'q': search_term,
        'type': ",".join(content_types)
    }
    market_code = spotify_get_user_market(token)
    if market_code:
        params['market'] = market_code

    rejected_albums = 0
    rejected_artists = 0
    rejected_tracks = 0
    rejected_playlists = 0

    data = requests.get(f"{BASE_URL}/search", params=params, headers=headers, timeout=15).json()
    search_results = []
    for key, section in (data or {}).items():
        items = (section or {}).get("items", []) or []
        for item in items:
            if not item:
                continue
            item_type = item.get('type')
            if not item_type:
                continue
            item_name = ''
            item_by = ''
            item_thumbnail_url = ''

            if item_type == "track":
                if filter_tracks:
                    item_title = item.get('name', '')
                    artists = item.get('artists') or [{}]
                    artist_name = artists[0].get('name', '')
                    term = search_term.lower()
                    term_without_the = term.removeprefix("the ")
                    title_lower = item_title.lower()
                    artist_lower = artist_name.lower()
                    title_without_the = title_lower.removeprefix("the ")
                    artist_without_the = artist_lower.removeprefix("the ")
                    if not (term in title_lower or term_without_the in title_without_the or term in artist_lower or term_without_the in artist_without_the):
                        rejected_tracks += 1
                        continue
                item_name = f"{config.get('explicit_label') if item.get('explicit') else ''} {item.get('name', '')}".strip()
                item_by = config.get('metadata_separator').join([a.get('name', '') for a in (item.get('artists') or [])])
                album = item.get('album') or {}
                album_images = album.get('images') or []
                item_thumbnail_url = album_images[-1]["url"] if album_images else ""

            elif item_type == "album":
                if filter_albums:
                    artist_name = next((a.get('name', '').lower() for a in item.get('artists', [])), '')
                    term = search_term.lower()
                    artist_name_without_the = artist_name.removeprefix("the ").strip()
                    album_name = item.get('name', '').lower()
                    album_name_without_the = album_name.removeprefix("the ").strip()
                    artist_matches = artist_name_without_the.startswith(term) or artist_name.startswith(term)
                    album_matches = album_name_without_the.startswith(term) or album_name.startswith(term)
                    if not (artist_matches or album_matches):
                        rejected_albums += 1
                        continue
                release_date = item.get('release_date') or ''
                rel_year_match = re.search(r'(\d{4})', release_date)
                rel_year = rel_year_match.group(1) if rel_year_match else '????'
                item_name = f"[Y:{rel_year}] [T:{item.get('total_tracks', 0)}] {item.get('name', '')}"
                item_by = config.get('metadata_separator').join([a.get('name', '') for a in (item.get('artists') or [])])
                images = item.get('images') or []
                item_thumbnail_url = images[-1]["url"] if images else ""

            elif item_type == "playlist":
                owner_dict = item.get('owner') or {}
                item_by = owner_dict.get('display_name', '')
                playlist_name = item.get('name') or 'Unknown'
                if filter_playlists:
                    term = search_term.lower()
                    term_without_the = term[4:] if term.startswith("the ") else term
                    playlist_lower = playlist_name.lower()
                    playlist_without_the = playlist_lower[4:] if playlist_lower.startswith("the ") else playlist_lower
                    if not (term in playlist_lower or term_without_the in playlist_without_the):
                        rejected_playlists += 1
                        continue
                tracks_dict = item.get('tracks') or {}
                item_tracks = tracks_dict.get('total', 0)
                item_name = f"[T:{item_tracks}] {playlist_name}"
                images = item.get('images') or []
                item_thumbnail_url = images[-1]["url"] if images else ""

            elif item_type == "artist":
                if filter_artists:
                    name = item.get('name', '').lower()
                    term = search_term.lower()
                    name_without_the = name.removeprefix("the ").strip()
                    if name_without_the != term and name != term:
                        rejected_artists += 1
                        continue
                item_name = item.get('name', '')
                genres = item.get('genres') or []
                if genres:
                    item_name = item_name + f"  |  GENRES: {'/'.join(genres)}"
                item_by = item.get('name', '')
                images = item.get('images') or []
                item_thumbnail_url = images[-1]["url"] if images else ""

            elif item_type == "show":
                item_name = f"{config.get('explicit_label') if item.get('explicit') else ''} {item.get('name', '')}".strip()
                item_by = item.get('publisher') or ''
                images = item.get('images') or []
                item_thumbnail_url = images[-1]["url"] if images else ""
                item_type = "podcast"

            elif item_type == "episode":
                item_name = f"{config.get('explicit_label') if item.get('explicit') else ''} {item.get('name', '')}".strip()
                show = item.get('show') or {}
                item_by = show.get('publisher') or item.get('publisher') or ''
                images = item.get('images') or []
                item_thumbnail_url = images[-1]["url"] if images else ""
                item_type = "podcast_episode"

            elif item_type == "audiobook":
                item_name = f"{config.get('explicit_label') if item.get('explicit') else ''} {item.get('name', '')}".strip()
                item_by = item.get('publisher') or ''
                images = item.get('images') or []
                item_thumbnail_url = images[-1]["url"] if images else ""
            else:
                continue

            search_results.append({
                'item_id': item.get('id', ''),
                'item_name': item_name,
                'item_by': item_by,
                'item_type': item_type,
                'item_service': "spotify",
                'item_url': (item.get('external_urls') or {}).get('spotify', ''),
                'item_thumbnail_url': item_thumbnail_url
            })

    return search_results


def spotify_get_track_metadata(token, item_id):
    if item_id is None:
        error_msg = "Item ID is None, cannot fetch track metadata"
        logger.error(error_msg)
        raise Exception(error_msg)
    auth_header = spotify_get_auth_header()
    if not auth_header:
        logger.error("Failed to get authentication header")
        return None

    def cached_make_call(url, headers):
        from ..utils import md5
        request_key = md5(f'{url}'.encode()).hexdigest()
        req_cache_file = os.path.join(config.get('_cache_dir'), 'reqcache', request_key + '.json')
        if os.path.isfile(req_cache_file):
            return make_call(url, headers=headers)
        else:
            res = make_call(url, headers=headers)
            time.sleep(config.get('api_request_delay', 0.1))
            return res

    market_code = spotify_get_user_market(token)
    market_param = f'&market={market_code}' if market_code else ''

    headers = auth_header
    track_data = cached_make_call(f'{BASE_URL}/tracks?ids={item_id}{market_param}', headers=headers)
    if track_data is None:
        logger.warning(f"Track {item_id} data could not be fetched (network or rate limit).")
        raise RuntimeError(f"Network error or rate limit fetching track {item_id}")
    if not isinstance(track_data, dict):
        logger.warning(f"Unexpected response format for track {item_id}.")
        raise RuntimeError(f"Unexpected response format for track {item_id}")

    tracks = track_data.get('tracks', [])
    if not tracks or tracks[0] is None:
        logger.warning(f"Track {item_id} is unavailable or removed from Spotify catalog.")
        raise UnavailableException("Track is unavailable or has been removed from Spotify.")

    track = tracks[0]

    album_data = track.get('album') or {}

    if config.get('fetch_extended_album_metadata', True):
        album_id = album_data.get('id')
        if album_id:
            try:
                full_album = cached_make_call(f"{BASE_URL}/albums/{album_id}?{market_param.lstrip('&')}", headers=headers)
                if full_album and isinstance(full_album, dict):
                    album_data = full_album
            except Exception as e:
                logger.warning(f"Failed to fetch extended album metadata for {album_id}: {e}")

    artist_data = {}
    if config.get('fetch_genre_metadata', True):
        track_artists = track.get('artists') or []
        if track_artists and track_artists[0].get('id'):
            artist_id = track_artists[0].get('id')
            try:
                res = cached_make_call(f"{BASE_URL}/artists/{artist_id}", headers=headers)
                if res and isinstance(res, dict):
                    artist_data = res
            except Exception as e:
                logger.warning(f"Failed to fetch artist data for {artist_id}: {e}")

    track_audio_data = None
    global _spotify_audio_features_disabled
    if config.get('fetch_audio_features', False) and not _spotify_audio_features_disabled:
        try:
            track_audio_data = cached_make_call(f'{BASE_URL}/audio-features/{item_id}', headers=headers)
            if track_audio_data is None:
                _spotify_audio_features_disabled = True
                logger.info("[METADATA] Audio-features endpoint returned 403 Forbidden or unavailable. Disabling audio-features for this session.")
        except Exception:
            _spotify_audio_features_disabled = True
            track_audio_data = None

    credits_data = None
    if config.get('fetch_track_credits', False):
        try:
            credits_data = make_call(f'https://spclient.wg.spotify.com/track-credits-view/v0/experimental/{item_id}/credits', headers=headers)
        except Exception:
            credits_data = None

    artists = []
    for data in track.get('artists') or []:
        if data and data.get('name'):
            artists.append(data.get('name'))
    artists = conv_list_format(artists)

    track_number = track.get('track_number', 1)

    info = {}
    info['artists'] = artists
    info['album_name'] = (track.get('album') or {}).get("name", '')
    info['album_type'] = album_data.get('album_type', 'single')

    album_artists_data = album_data.get('artists') or []
    if album_artists_data and album_artists_data[0].get('name'):
        info['album_artists'] = album_artists_data[0].get('name')
    else:
        fallback_artists = track.get('artists') or []
        info['album_artists'] = fallback_artists[0].get('name', '') if fallback_artists else ''

    info['title'] = track.get('name', '')

    info['image_url'] = ''
    album_images = (track.get('album') or {}).get('images') or []
    if album_images and isinstance(album_images, list) and album_images[0].get('url'):
        info['image_url'] = album_images[0].get('url')

    release_date = (track.get('album') or {}).get('release_date') or ''
    info['release_year'] = release_date.split("-")[0] if release_date else ''
    info['track_number'] = track_number
    info['total_tracks'] = (track.get('album') or {}).get('total_tracks', 1)
    info['disc_number'] = track.get('disc_number', 1)

    if config.get('fetch_extended_album_metadata', True) and isinstance(album_data, dict) and 'tracks' in album_data:
        discs = [trk.get('disc_number', 1) for trk in (album_data.get('tracks') or {}).get('items', []) if trk and trk.get('disc_number')]
        info['total_discs'] = max(discs) if discs else 1
    else:
        info['total_discs'] = 1

    info['genre'] = conv_list_format(artist_data.get('genres', [])) if artist_data else ''
    info['label'] = album_data.get('label', '') if album_data else ''
    copyrights = album_data.get('copyrights', []) if album_data else []
    info['copyright'] = conv_list_format([holder.get('text') for holder in copyrights if holder and holder.get('text')])
    info['explicit'] = track.get('explicit', False)
    info['isrc'] = (track.get('external_ids') or {}).get('isrc', '')
    info['length'] = str(track.get('duration_ms', 0))
    info['item_url'] = (track.get('external_urls') or {}).get('spotify', '')

    # Preserve original requested item_id for DB consistency, and store playable_id if Spotify relinked the track!
    returned_id = track.get('id', item_id)
    info['item_id'] = item_id
    info['playable_id'] = returned_id
    if 'is_playable' in track and track['is_playable'] is not None:
        info['is_playable'] = bool(track['is_playable'])
    elif 'available_markets' in track and isinstance(track['available_markets'], list) and len(track['available_markets']) == 0:
        info['is_playable'] = False
    else:
        info['is_playable'] = True
    info['restrictions'] = track.get('restrictions')

    if credits_data and isinstance(credits_data, dict):
        credits = {}
        for credit_block in credits_data.get('roleCredits', []):
            role_title = credit_block.get('roleTitle', '').lower()
            if role_title:
                credits[role_title] = [
                    artist.get('name') for artist in credit_block.get('artists', []) if artist and artist.get('name')
                ]
        info['performers'] = conv_list_format([item for item in credits.get('performers', []) if isinstance(item, str)])
        info['producers'] = conv_list_format([item for item in credits.get('producers', []) if isinstance(item, str)])
        info['writers'] = conv_list_format([item for item in credits.get('writers', []) if isinstance(item, str)])

    if track_audio_data and isinstance(track_audio_data, dict):
        key_mapping = {
            0: "C", 1: "C♯/D♭", 2: "D", 3: "D♯/E♭", 4: "E", 5: "F",
            6: "F♯/G♭", 7: "G", 8: "G♯/A♭", 9: "A", 10: "A♯/B♭", 11: "B"
        }
        tempo = track_audio_data.get('tempo')
        info['bpm'] = str(round(float(tempo))) if tempo is not None else ''
        raw_key = track_audio_data.get('key')
        info['key'] = str(key_mapping.get(raw_key, '')) if raw_key is not None else ''
        info['time_signature'] = track_audio_data.get('time_signature')
        info['acousticness'] = track_audio_data.get('acousticness')
        info['danceability'] = track_audio_data.get('danceability')
        info['energy'] = track_audio_data.get('energy')
        info['instrumentalness'] = track_audio_data.get('instrumentalness')
        info['liveness'] = track_audio_data.get('liveness')
        info['loudness'] = track_audio_data.get('loudness')
        info['speechiness'] = track_audio_data.get('speechiness')
        info['valence'] = track_audio_data.get('valence')
    return info


def spotify_get_podcast_episode_metadata(token, episode_id):
    logger.info(f"Get episode info for episode by id '{episode_id}'")
    auth_header = spotify_get_auth_header()
    if not auth_header:
        logger.error("Failed to get authentication header")
        return None

    market_code = spotify_get_user_market(token)
    market_param = f'?market={market_code}' if market_code else ''

    headers = auth_header
    episode_data = make_call(f"{BASE_URL}/episodes/{episode_id}{market_param}", headers=headers)
    if not episode_data or not isinstance(episode_data, dict):
        logger.warning(f"Episode {episode_id} data could not be fetched or is unavailable.")
        raise UnavailableException("Episode is unavailable or removed from Spotify.")

    show_data = episode_data.get('show') or {}
    show_id = show_data.get('id')
    show_episode_ids = spotify_get_podcast_episode_ids(token, show_id) if show_id else []

    track_number = ''
    for index, episode in enumerate(show_episode_ids):
        if episode == episode_id:
            track_number = index + 1
            break

    copyrights = []
    for copyright in show_data.get('copyrights', []) or []:
        if copyright and copyright.get('text'):
            copyrights.append(copyright.get('text'))

    info = {}
    info['album_name'] = show_data.get('name', '')
    info['title'] = episode_data.get('name', '')
    images = episode_data.get('images') or []
    info['image_url'] = images[0].get('url') if images and isinstance(images[0], dict) else ''
    rel_date = episode_data.get('release_date') or ''
    info['release_year'] = rel_date.split('-')[0] if rel_date else ''
    info['track_number'] = track_number or 1
    info['total_tracks'] = len(show_episode_ids) if show_episode_ids else 1
    info['total_discs'] = 1
    info['disc_number'] = 1
    publisher = show_data.get('publisher', '')
    info['artists'] = conv_list_format([publisher] if publisher else [])
    info['album_artists'] = conv_list_format([publisher] if publisher else [])
    info['language'] = conv_list_format(episode_data.get('languages', []) or [])
    description = episode_data.get('description')
    info['description'] = str(description if description else show_data.get('description', ""))
    info['copyright'] = conv_list_format(copyrights)
    info['length'] = str(episode_data.get('duration_ms', 0))
    info['explicit'] = episode_data.get('explicit', False)
    info['is_playable'] = episode_data.get('is_playable', True)
    info['item_url'] = (episode_data.get('external_urls') or {}).get('spotify', '')
    info['item_id'] = episode_data.get('id', episode_id)

    return info


def spotify_get_podcast_episode_ids(token, show_id):
    logger.info(f"Getting show episodes: {show_id}'")
    episodes = []
    offset = 0
    limit = 50
    market_code = spotify_get_user_market(token)
    market_param = f'&market={market_code}' if market_code else ''

    while True:
        url = f'{BASE_URL}/shows/{show_id}/episodes?offset={offset}&limit={limit}{market_param}'
        auth_header = spotify_get_auth_header()
        if not auth_header:
            logger.error("Failed to get authentication header")
            return []
        resp = make_call(url, headers=auth_header)
        if not resp or not isinstance(resp, dict) or 'items' not in resp:
            break

        offset += limit
        episodes.extend(resp.get('items', []))

        if resp.get('total', 0) <= offset:
            break

    item_ids = []
    for episode in episodes:
        if episode and episode.get('id'):
            item_ids.append(episode['id'])
    return item_ids


def spotify_verify_track_playable_via_librespot(token, track_id: str) -> bool:
    """
    Ground-truth check via Spotify's internal spclient TRACK_V4 protobuf metadata.
    Returns True if track or any of its alternatives has playable audio files on Spotify.
    Returns False ONLY if Spotify's catalog confirms zero playable files/alternatives exist.
    On network/session error, returns True (fail-open to avoid false positives).
    """
    if not token or not is_session_alive(token) or not track_id:
        return True
    try:
        from librespot.metadata import TrackId
        t_key = TrackId.from_base62(track_id)
        original = token.api().get_metadata_4_track(t_key)
        resolved = token.content_feeder().pick_alternative_if_necessary(original)
        return resolved is not None and len(resolved.file) > 0
    except Exception as e:
        err_s = str(e).lower()
        if "status code 404" in err_s or "status code 400" in err_s:
            return False
        # Fail-open on transient network issues so we never falsely mark a valid song unavailable
        return True
