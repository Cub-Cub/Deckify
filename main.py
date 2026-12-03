import asyncio
import base64
import hashlib
import json
import os
import secrets
import socket
import ssl
import subprocess
import tarfile
import tempfile
import time
import urllib.parse
import urllib.request
from html import escape

import decky

# Decky Loader (PyInstaller) injects LD_LIBRARY_PATH pointing to its bundled
# libs which are older than the system's.  Subprocesses like openssl and
# Soloist then load the wrong libssl/libcrypto and crash.  Strip it early.
os.environ.pop("LD_LIBRARY_PATH", None)

SETTINGS_FILE = os.path.join(decky.DECKY_PLUGIN_SETTINGS_DIR, "settings.json")
# Spotify Soloist (official headless Spotify Connect client) replaces
# librespot, which Spotify no longer serves audio keys to (see #14).
# Spotify does not allow redistributing Soloist, so it is not bundled: the
# user downloads it from Spotify's CDN through the plugin.  It lives in the
# runtime dir so it survives plugin reinstalls.
SOLOIST_DIR = os.path.join(decky.DECKY_PLUGIN_RUNTIME_DIR, "soloist")
SOLOIST_BIN = os.path.join(SOLOIST_DIR, "soloist")
SOLOIST_DATA_DIR = os.path.join(decky.DECKY_PLUGIN_RUNTIME_DIR, "soloist-data")
SOLOIST_DOWNLOAD_URL = "https://soloist-builds.spotifycdn.com/soloist_release_x86_64.tar.gz"
SOLOIST_MAX_DOWNLOAD_BYTES = 200 * 1024 * 1024
# Soloist builds stop working 90 days after their build date and exit with 10.
SOLOIST_EXIT_EXPIRED = 10
# Soloist's local control API (used by `soloist ctl`).  Port 0 lets the OS
# pick a free port; Soloist writes it to ws.addr/ws.port in its data dir.
SOLOIST_WS_LISTEN = "127.0.0.1:0"
# Spotify's device list omits a logged-in Soloist until it has been the
# active device once, so the Deck is offered under this placeholder id and
# activated locally when chosen.
LOCAL_DEVICE_ID = "deckify-local"
# Soloist tries to restore its saved login once, at startup, and does not
# retry.  Started before the network is up (at boot or right after waking),
# it stays logged out, so wait for Spotify to be reachable first.
NETWORK_CHECK_HOST = ("apresolve.spotify.com", 443)
NETWORK_WAIT_SECONDS = 60
SOLOIST_LOGIN_WAIT_SECONDS = 20
CACHE_DIR = os.path.join(decky.DECKY_PLUGIN_RUNTIME_DIR, "cache")
SOLOIST_PID_FILE = os.path.join(decky.DECKY_PLUGIN_RUNTIME_DIR, "soloist.pid")
SOLOIST_LOG_FILE = os.path.join(decky.DECKY_PLUGIN_LOG_DIR, "soloist.log")
SSL_CERT = os.path.join(decky.DECKY_PLUGIN_RUNTIME_DIR, "cert.pem")
SSL_KEY = os.path.join(decky.DECKY_PLUGIN_RUNTIME_DIR, "key.pem")

DEFAULT_SETTINGS = {
    "device_name": "",
    "spotify_client_id": "",
    "soloist_api_key": "",
}
# Settings that must never be logged or sent to the frontend as-is.
SECRET_SETTINGS = ("access_token", "refresh_token", "token_expires_at",
                   "spotify_client_id", "soloist_api_key")

# Audio servers of the deck user (UID 1000); the plugin runs as root.
PULSE_SERVER = "unix:/run/user/1000/pulse/native"
DECK_RUNTIME_DIR = "/run/user/1000"

SPOTIFY_AUTH_URL = "https://accounts.spotify.com/authorize"
SPOTIFY_TOKEN_URL = "https://accounts.spotify.com/api/token"
SPOTIFY_API_BASE = "https://api.spotify.com/v1"
SPOTIFY_SCOPES = "user-read-currently-playing user-read-playback-state user-modify-playback-state playlist-read-private playlist-read-collaborative user-library-read user-follow-read"
CURRENT_SCOPES_VERSION = 4
OAUTH_SERVER_PORT = 39281
DASHBOARD_PORT = 39282
DASHBOARD_DIR = os.path.join(decky.DECKY_PLUGIN_DIR, "dashboard", "dist")
MAX_IMAGE_BYTES = 5 * 1024 * 1024

# SSL context for outgoing HTTPS requests (Spotify API).
# Root environments on SteamOS may not find system CA certs automatically.
_API_SSL_CTX: ssl.SSLContext | None = None
for _ca in ("/etc/ssl/certs/ca-certificates.crt", "/etc/ssl/cert.pem"):
    if os.path.isfile(_ca):
        _API_SSL_CTX = ssl.create_default_context(cafile=_ca)
        break
if _API_SSL_CTX is None:
    _API_SSL_CTX = ssl.create_default_context()


def _validate_image_url(url: str) -> None:
    parsed = urllib.parse.urlsplit(url)
    host = parsed.hostname or ""
    if (parsed.scheme != "https" or parsed.port not in (None, 443)
            or parsed.username is not None or parsed.password is not None
            or not host.endswith((".scdn.co", ".spotifycdn.com"))):
        raise ValueError("Only Spotify HTTPS image URLs are supported")


class _ImageRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _validate_image_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _fetch_spotify_image(url: str) -> tuple[str, bytes]:
    _validate_image_url(url)
    opener = urllib.request.build_opener(
        _ImageRedirectHandler(), urllib.request.HTTPSHandler(context=_API_SSL_CTX),
    )
    with opener.open(url, timeout=10) as response:
        content_type = response.headers.get_content_type()
        if content_type not in ("image/jpeg", "image/png", "image/webp", "image/gif", "image/avif"):
            raise RuntimeError("Spotify returned an unsupported image format")
        body = response.read(MAX_IMAGE_BYTES + 1)
        if len(body) > MAX_IMAGE_BYTES:
            raise RuntimeError("Spotify image exceeds the size limit")
        return content_type, body


def _image_url(images: list) -> str | None:
    if not images:
        return None
    query = urllib.parse.urlencode({"url": images[0]["url"]})
    return f"http://127.0.0.1:{DASHBOARD_PORT}/api/image?{query}"


def _load_settings() -> dict:
    try:
        with open(SETTINGS_FILE, "r") as f:
            saved = json.load(f)
        merged = {**DEFAULT_SETTINGS, **saved}
        # Older versions saved this fixed default without offering a name editor.
        if merged["device_name"] == "Steam Deck" and not saved.get("device_name_customized"):
            merged["device_name"] = ""
        return merged
    except Exception:
        return dict(DEFAULT_SETTINGS)


def _save_settings(settings: dict) -> None:
    os.makedirs(os.path.dirname(SETTINGS_FILE), exist_ok=True)
    with open(SETTINGS_FILE, "w") as f:
        json.dump(settings, f, indent=2)


def _get_lan_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
        finally:
            s.close()
    except Exception:
        return "127.0.0.1"


def _get_mdns_host() -> str:
    try:
        return f"{socket.gethostname()}.local"
    except Exception:
        return _get_lan_ip()


def _ensure_ssl_cert() -> tuple[ssl.SSLContext, None] | tuple[None, str]:
    if not os.path.isfile(SSL_CERT) or not os.path.isfile(SSL_KEY):
        decky.logger.info("SSL cert not found at %s, generating...", SSL_CERT)
        mdns_host = _get_mdns_host()
        os.makedirs(os.path.dirname(SSL_CERT), exist_ok=True)
        try:
            result = subprocess.run([
                "openssl", "req", "-x509", "-newkey", "rsa:2048",
                "-keyout", SSL_KEY, "-out", SSL_CERT,
                "-days", "3650", "-nodes",
                "-subj", f"/CN={mdns_host}",
                "-config", "/dev/null",
            ], capture_output=True, text=True)
            if result.returncode != 0:
                msg = f"openssl failed (code {result.returncode}): {result.stderr.strip()}"
                decky.logger.error(msg)
                return None, msg
        except Exception as e:
            msg = f"Failed to run openssl: {e}"
            decky.logger.error(msg)
            return None, msg
    else:
        decky.logger.info("SSL cert found at %s", SSL_CERT)
    try:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(SSL_CERT, SSL_KEY)
        return ctx, None
    except Exception as e:
        msg = f"Failed to load SSL cert: {e}"
        decky.logger.error(msg)
        return None, msg


def _generate_pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def _spotify_token_request(params: dict) -> dict:
    data = urllib.parse.urlencode(params).encode("utf-8")
    req = urllib.request.Request(
        SPOTIFY_TOKEN_URL, data=data,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    with urllib.request.urlopen(req, timeout=10, context=_API_SSL_CTX) as resp:
        return json.loads(resp.read())


def _spotify_api_request(endpoint: str, token: str, method: str = "GET", params: dict | None = None, body: dict | None = None) -> dict | None:
    url = f"{SPOTIFY_API_BASE}/{endpoint}"
    if params:
        url = f"{url}?{urllib.parse.urlencode(params)}"
    headers = {"Authorization": f"Bearer {token}"}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=10, context=_API_SSL_CTX) as resp:
        if resp.status == 204:
            return None
        raw = resp.read()
        if not raw or not raw.strip():
            return None
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return None


def _parse_spotify_error(e: urllib.error.HTTPError) -> str:
    """Extract human-readable message from Spotify API error response."""
    try:
        body = json.loads(e.read())
        return body.get("error", {}).get("message", f"Spotify API error: {e.code}")
    except Exception:
        return f"Spotify API error: {e.code}"


def _download_soloist(url: str = SOLOIST_DOWNLOAD_URL, dest: str = SOLOIST_BIN) -> None:
    """Download the official Soloist archive and install its executable.

    Only the top-level ``soloist`` regular file is extracted; the archive's
    other members are ignored.  The new binary replaces the old one
    atomically, so a failed download keeps the current build.
    """
    dest_dir = os.path.dirname(dest)
    os.makedirs(dest_dir, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest_dir) as tmp:
        archive = os.path.join(tmp, "soloist.tar.gz")
        req = urllib.request.Request(url, headers={"User-Agent": "Deckify"})
        with urllib.request.urlopen(req, timeout=60, context=_API_SSL_CTX) as resp, \
                open(archive, "wb") as out:
            total = 0
            while True:
                chunk = resp.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > SOLOIST_MAX_DOWNLOAD_BYTES:
                    raise ValueError("Soloist download is unexpectedly large")
                out.write(chunk)
        with tarfile.open(archive, "r:gz") as tar:
            member = next((m for m in tar.getmembers()
                           if m.name.lstrip("./") == "soloist" and m.isfile()), None)
            if member is None:
                raise ValueError("Soloist archive does not contain the soloist executable")
            src = tar.extractfile(member)
            staged = os.path.join(tmp, "soloist")
            with src, open(staged, "wb") as out:
                while chunk := src.read(1024 * 1024):
                    out.write(chunk)
        os.chmod(staged, 0o755)
        os.replace(staged, dest)


def _soloist_version(binary: str = SOLOIST_BIN) -> str:
    """Return ``soloist --version`` output; raises if the binary cannot run."""
    result = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=15)
    output = (result.stdout or result.stderr).strip()
    if result.returncode == SOLOIST_EXIT_EXPIRED:
        raise RuntimeError("This Soloist build has expired")
    if result.returncode != 0:
        raise RuntimeError(output or f"soloist --version exited with {result.returncode}")
    return output.splitlines()[0] if output else "unknown"


def _network_ready(address: tuple = NETWORK_CHECK_HOST) -> bool:
    """True if Spotify's servers can be reached (DNS and TCP)."""
    try:
        with socket.create_connection(address, timeout=3):
            return True
    except OSError:
        return False


def _soloist_login_state(log_file: str = SOLOIST_LOG_FILE) -> bool | None:
    """Login result Soloist wrote to its log: True, False, or None if not yet.

    The log is truncated at each start, so it only covers the current run.
    """
    try:
        with open(log_file, "r", errors="replace") as f:
            text = f.read()
    except OSError:
        return None
    if "logged in as" in text:
        return True
    if "login failed" in text:
        return False
    return None


def _soloist_ctl(command: str, binary: str = SOLOIST_BIN, data_dir: str = SOLOIST_DATA_DIR) -> None:
    """Run ``soloist ctl <command>`` against the running daemon."""
    result = subprocess.run(
        [binary, "ctl", command, "--data-dir", data_dir],
        capture_output=True, text=True, timeout=15,
    )
    if result.returncode != 0:
        output = (result.stderr or result.stdout).strip()
        raise RuntimeError(output or f"soloist ctl {command} exited with {result.returncode}")


async def _exec(fn, *args, timeout=10):
    """Run blocking I/O in executor with asyncio-level timeout (covers DNS)."""
    try:
        return await asyncio.wait_for(
            asyncio.get_event_loop().run_in_executor(None, fn, *args),
            timeout=timeout,
        )
    except asyncio.TimeoutError:
        raise TimeoutError(f"Request timed out after {timeout}s")


class Plugin:
    _process: subprocess.Popen | None = None
    _monitor_task: asyncio.Task | None = None
    _boot_task: asyncio.Task | None = None
    _api_poll_task: asyncio.Task | None = None
    _settings: dict = {}
    _last_event: dict | None = None
    # Dashboard server
    _dashboard_server: asyncio.Server | None = None
    _track_meta: dict | None = None
    # OAuth / Spotify API state
    _oauth_server = None
    _pkce_verifier: str | None = None
    _oauth_redirect_uri: str | None = None
    _access_token: str | None = None
    _refresh_token: str | None = None
    _token_expires_at: float = 0
    _token_retry_at: float = 0
    # Playback poll state
    _poll_play_state: str | None = None   # "playing" | "paused" | None
    _poll_track_id: str | None = None
    _poll_volume: int | None = None
    _active_device: dict | None = None  # {id, name, type}
    # Token refresh lock (initialized in _main)
    _token_refresh_lock: asyncio.Lock | None = None
    # Crash auto-restart state
    _crash_timestamps: list = []
    _pa_volume_boosted: bool = False
    _stable_start: float = 0

    # ── Lifecycle ──────────────────────────────────────────────

    async def _main(self):
        self._token_refresh_lock = asyncio.Lock()
        self._crash_timestamps = []
        self._settings = _load_settings()
        # Restore persisted tokens
        self._access_token = self._settings.get("access_token")
        self._refresh_token = self._settings.get("refresh_token")
        self._token_expires_at = self._settings.get("token_expires_at", 0)
        safe_keys = {k: v for k, v in self._settings.items() if k not in SECRET_SETTINGS}
        decky.logger.info("Deckify loaded, settings: %s", safe_keys)
        await self._start_dashboard()
        if self._access_token:
            self._start_api_poll()
        if os.path.isfile(SOLOIST_BIN) and self._settings.get("soloist_api_key"):
            # In the background: plugin loading must not wait for the network.
            self._boot_task = asyncio.get_event_loop().create_task(self._start_when_online())
        else:
            decky.logger.info("Soloist not set up yet; not starting Spotify Connect")

    async def _unload(self):
        decky.logger.info("Deckify unloading")
        await self._cancel_boot_task()
        await self._kill_soloist()
        await self._stop_dashboard()
        await self._stop_oauth_server()
        await self._stop_api_poll()
        await self._stop_monitor()

    async def _uninstall(self):
        decky.logger.info("Deckify uninstalling")
        await self._cancel_boot_task()
        await self._kill_soloist()
        await self._stop_dashboard()
        await self._stop_oauth_server()
        await self._stop_api_poll()
        await self._stop_monitor()

    async def _migration(self):
        decky.logger.info("Deckify migrating")
        decky.migrate_logs(
            os.path.join(decky.DECKY_USER_HOME, ".config", "deckify", "deckify.log")
        )
        decky.migrate_settings(
            os.path.join(decky.DECKY_HOME, "settings", "deckify.json"),
            os.path.join(decky.DECKY_USER_HOME, ".config", "deckify"),
        )
        decky.migrate_runtime(
            os.path.join(decky.DECKY_HOME, "deckify"),
            os.path.join(decky.DECKY_USER_HOME, ".local", "share", "deckify"),
        )

    # ── Callable methods (frontend → backend) ─────────────────

    # The callable names start_librespot/stop_librespot and the
    # librespot_status/librespot_event channels are kept so the frontend
    # contract is unchanged; they now drive Soloist.
    async def start_librespot(self) -> dict:
        if self._process and self._process.poll() is None:
            return {"ok": True, "message": "already running"}

        self._kill_stale_soloist()

        if not os.path.isfile(SOLOIST_BIN):
            msg = "Spotify Soloist is not installed. Select Download Soloist in Deckify's settings."
            decky.logger.error(msg)
            await decky.emit("librespot_status", {"running": False, "error": msg})
            return {"ok": False, "error": msg}

        api_key = self._settings.get("soloist_api_key") or ""
        if not api_key:
            msg = "A Soloist API key is required. Enter it in Deckify's settings."
            decky.logger.error(msg)
            await decky.emit("librespot_status", {"running": False, "error": msg})
            return {"ok": False, "error": msg}

        os.makedirs(CACHE_DIR, exist_ok=True)
        os.makedirs(SOLOIST_DATA_DIR, exist_ok=True)

        settings = self._settings
        cmd = [
            SOLOIST_BIN,
            "--device-name", settings.get("device_name") or socket.gethostname(),
            "--api-key", api_key,
            "--data-dir", SOLOIST_DATA_DIR,
            "--cache-dir", CACHE_DIR,
            "--ws", SOLOIST_WS_LISTEN,
        ]

        env = os.environ.copy()
        env["PULSE_SERVER"] = PULSE_SERVER
        # Lets Soloist find the deck user's PipeWire socket.
        env["XDG_RUNTIME_DIR"] = DECK_RUNTIME_DIR

        logged_cmd = ["<redacted>" if arg == api_key else arg for arg in cmd]
        decky.logger.info("Starting Soloist: %s", " ".join(logged_cmd))
        # Keep Soloist's own output so playback failures can be diagnosed.
        # Truncated on each start so the file stays small.
        log_file = None
        try:
            os.makedirs(os.path.dirname(SOLOIST_LOG_FILE), exist_ok=True)
            log_file = open(SOLOIST_LOG_FILE, "w")
        except OSError as e:
            decky.logger.warning("Cannot open Soloist log %s: %s", SOLOIST_LOG_FILE, e)
        try:
            self._process = subprocess.Popen(
                cmd,
                env=env,
                stdout=log_file or subprocess.DEVNULL,
                stderr=subprocess.STDOUT if log_file else subprocess.DEVNULL,
            )
        except Exception as e:
            msg = f"Failed to start Soloist: {e}"
            decky.logger.error(msg)
            await decky.emit("librespot_status", {"running": False, "error": msg})
            return {"ok": False, "error": msg}
        finally:
            # The child holds its own copy of the descriptor.
            if log_file:
                log_file.close()

        self._last_event = None
        self._pa_volume_boosted = False
        self._write_pid(self._process.pid)
        self._start_monitor()
        await decky.emit("librespot_status", {"running": True, "error": None})
        decky.logger.info("Soloist started, pid=%d", self._process.pid)
        return {"ok": True, "pid": self._process.pid}

    async def stop_librespot(self) -> dict:
        await self._stop_monitor()
        await self._kill_soloist()
        self._last_event = None
        await decky.emit("librespot_status", {"running": False, "error": None})
        return {"ok": True}

    def _public_settings(self) -> dict:
        """Settings safe to hand to the frontend (no tokens or API key)."""
        public = {k: v for k, v in self._settings.items()
                  if k in ("device_name", "spotify_client_id")}
        public["soloist_api_key_set"] = bool(self._settings.get("soloist_api_key"))
        return public

    async def install_soloist(self) -> dict:
        """Download (or update) Soloist from Spotify and restart it if it was running."""
        was_running = self._process is not None and self._process.poll() is None
        decky.logger.info("Downloading Soloist from %s", SOLOIST_DOWNLOAD_URL)
        try:
            await _exec(_download_soloist, timeout=300)
            version = await _exec(_soloist_version, timeout=30)
        except Exception as e:
            msg = f"Soloist download failed: {e}"
            decky.logger.error(msg)
            return {"ok": False, "error": msg}
        decky.logger.info("Installed Soloist: %s", version)
        if was_running:
            await self.stop_librespot()
        if was_running or (self._settings.get("soloist_api_key") and self._process is None):
            result = await self.start_librespot()
            if not result.get("ok"):
                return {"ok": False, "version": version, "error": result.get("error")}
        return {"ok": True, "version": version}

    async def get_status(self) -> dict:
        running = self._process is not None and self._process.poll() is None
        is_playing = self._poll_play_state == "playing"
        position_ms = self._last_event.get("position_ms", 0) if self._last_event else 0
        duration_ms = self._last_event.get("duration_ms", 0) if self._last_event else 0
        return {
            "running": running,
            "binary_found": os.path.isfile(SOLOIST_BIN),
            "settings": self._public_settings(),
            "last_event": self._last_event,
            "track_meta": self._track_meta,
            "volume": self._poll_volume,
            "active_device": self._active_device,
            "is_playing": is_playing,
            "position_ms": position_ms,
            "duration_ms": duration_ms,
        }

    async def get_settings(self) -> dict:
        return self._public_settings()

    async def set_setting(self, key: str, value) -> dict:
        if key not in DEFAULT_SETTINGS:
            return {"ok": False, "error": f"unknown setting: {key}"}
        if key == "device_name":
            if not isinstance(value, str) or any(ord(char) < 32 or ord(char) == 127 for char in value):
                return {"ok": False, "error": "Device name must be text without control characters"}
            value = value.strip()
            self._settings["device_name_customized"] = True
        if key == "soloist_api_key":
            if not isinstance(value, str):
                return {"ok": False, "error": "API key must be text"}
            value = value.strip()
            if any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value):
                return {"ok": False, "error": "API key must not contain spaces or control characters"}
        self._settings[key] = value
        _save_settings(self._settings)
        shown = "<redacted>" if key in SECRET_SETTINGS else value
        decky.logger.info("Setting updated: %s = %s", key, shown)
        return {"ok": True, "settings": self._public_settings()}

    # ── Playback control callable methods ────────────────────────

    async def control_playback(self, action: str, device_id: str = "") -> dict:
        decky.logger.info("control_playback: action=%s device_id=%s", action, device_id)
        token = await self._ensure_token()
        if not token:
            return {"ok": False, "error": "Not authenticated"}

        action_map = {
            "play": ("PUT", "me/player/play"),
            "pause": ("PUT", "me/player/pause"),
            "next": ("POST", "me/player/next"),
            "previous": ("POST", "me/player/previous"),
        }
        if action not in action_map:
            return {"ok": False, "error": f"Unknown action: {action}"}

        if device_id == LOCAL_DEVICE_ID:
            activated = await self._activate_local_device(token)
            if not activated["ok"]:
                return activated
            device_id = activated.get("device_id", "")

        method, endpoint = action_map[action]
        params = {"device_id": device_id} if device_id else None
        try:
            await _exec(_spotify_api_request, endpoint, token, method, params)
            return {"ok": True}
        except urllib.error.HTTPError as e:
            if e.code == 404 and action == "play":
                return await self._auto_transfer_and_play(token, device_id)
            if e.code == 404:
                return {"ok": False, "error": "No active device — connect via Spotify app first"}
            return {"ok": False, "error": _parse_spotify_error(e)}
        except Exception as e:
            decky.logger.error("control_playback(%s) failed: %s", action, e)
            return {"ok": False, "error": str(e)}

    async def _auto_transfer_and_play(self, token: str, device_id: str = "") -> dict:
        if not device_id:
            try:
                data = await _exec(_spotify_api_request, "me/player/devices", token)
                devices = data.get("devices", []) if data else []
                if devices:
                    device_id = devices[0]["id"]
                    decky.logger.info("No device_id provided, picked %s (%s)", devices[0].get("name"), device_id)
            except Exception as e:
                decky.logger.error("Failed to fetch devices for auto-transfer: %s", e)
        if not device_id and self._soloist_running():
            # Nothing is listed after a restart until the Deck is activated.
            activated = await self._activate_local_device(token)
            if not activated["ok"]:
                return activated
            device_id = activated.get("device_id", "")
            if not device_id:
                return {"ok": True}
        if not device_id:
            return {"ok": False, "error": "No active device — connect via Spotify app first"}
        try:
            decky.logger.info("Auto-transferring playback to %s", device_id)
            await _exec(
                _spotify_api_request, "me/player", token, "PUT", None,
                {"device_ids": [device_id], "play": True},
            )
            return {"ok": True}
        except Exception as e:
            decky.logger.error("Auto-transfer failed: %s", e)
            return {"ok": False, "error": "No active device — connect via Spotify app first"}

    async def set_volume(self, volume_percent: int) -> dict:
        token = await self._ensure_token()
        if not token:
            return {"ok": False, "error": "Not authenticated"}

        volume_percent = max(0, min(100, int(volume_percent)))
        try:
            await _exec(
                _spotify_api_request, "me/player/volume", token, "PUT",
                {"volume_percent": volume_percent},
            )
            return {"ok": True}
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return {"ok": False, "error": "No active device found"}
            return {"ok": False, "error": _parse_spotify_error(e)}
        except Exception as e:
            decky.logger.error("set_volume(%d) failed: %s", volume_percent, e)
            return {"ok": False, "error": str(e)}

    # ── Playlist / context-play callable methods ─────────────────

    async def get_playlists(self, offset: int = 0) -> dict:
        token = await self._ensure_token()
        if not token:
            return {"ok": False, "error": "Not authenticated"}
        try:
            data = await _exec(_spotify_api_request, "me/playlists", token, "GET", {"limit": 50, "offset": offset})
            items = data.get("items", []) if data else []
            playlists = []
            for p in items:
                images = p.get("images") or []
                playlists.append({
                    "id": p["id"],
                    "name": p.get("name", ""),
                    "image_url": _image_url(images),
                    "track_count": (p.get("items") or p.get("tracks") or {}).get("total", 0),
                    "owner_id": p.get("owner", {}).get("id", ""),
                })
            total = data.get("total", 0) if data else 0
            return {"ok": True, "playlists": playlists, "total": total, "offset": offset}
        except Exception as e:
            decky.logger.error("get_playlists failed: %s", e)
            return {"ok": False, "error": str(e)}

    async def get_playlist_tracks(self, playlist_id: str, offset: int = 0) -> dict:
        token = await self._ensure_token()
        if not token:
            return {"ok": False, "error": "Not authenticated"}
        try:
            data = await _exec(
                _spotify_api_request,
                f"playlists/{playlist_id}/items", token, "GET",
                {"limit": 50, "offset": offset},
            )
            items = data.get("items", []) if data else []
            tracks = []
            for item in items:
                t = item.get("item") or item.get("track")
                if t is None:
                    continue
                artists = ", ".join(a["name"] for a in t.get("artists", []))
                images = t.get("album", {}).get("images") or []
                tracks.append({
                    "id": t.get("id"),
                    "name": t.get("name", ""),
                    "artist": artists,
                    "album": t.get("album", {}).get("name", ""),
                    "uri": t.get("uri", ""),
                    "duration_ms": t.get("duration_ms", 0),
                    "image_url": _image_url(images),
                })
            total = data.get("total", 0) if data else 0
            return {"ok": True, "tracks": tracks, "total": total, "offset": offset}
        except Exception as e:
            decky.logger.error("get_playlist_tracks failed: %s", e)
            return {"ok": False, "error": str(e)}

    async def get_liked_tracks(self, offset: int = 0) -> dict:
        token = await self._ensure_token()
        if not token:
            return {"ok": False, "error": "Not authenticated"}
        try:
            data = await _exec(
                _spotify_api_request, "me/tracks", token, "GET",
                {"limit": 50, "offset": offset},
            )
            items = data.get("items", []) if data else []
            tracks = []
            for item in items:
                t = item.get("track")
                if t is None:
                    continue
                artists = ", ".join(a["name"] for a in t.get("artists", []))
                images = t.get("album", {}).get("images") or []
                tracks.append({
                    "id": t.get("id"),
                    "name": t.get("name", ""),
                    "artist": artists,
                    "album": t.get("album", {}).get("name", ""),
                    "uri": t.get("uri", ""),
                    "duration_ms": t.get("duration_ms", 0),
                    "image_url": _image_url(images),
                })
            total = data.get("total", 0) if data else 0
            return {"ok": True, "tracks": tracks, "total": total, "offset": offset}
        except Exception as e:
            decky.logger.error("get_liked_tracks failed: %s", e)
            return {"ok": False, "error": str(e)}

    async def get_saved_episodes(self, offset: int = 0) -> dict:
        token = await self._ensure_token()
        if not token:
            return {"ok": False, "error": "Not authenticated"}
        try:
            data = await _exec(
                _spotify_api_request, "me/episodes", token, "GET",
                {"limit": 50, "offset": offset},
            )
            items = data.get("items", []) if data else []
            episodes = []
            for item in items:
                ep = item.get("episode")
                if ep is None:
                    continue
                images = ep.get("images") or []
                episodes.append({
                    "id": ep.get("id"),
                    "name": ep.get("name", ""),
                    "show_name": ep.get("show", {}).get("name", ""),
                    "uri": ep.get("uri", ""),
                    "duration_ms": ep.get("duration_ms", 0),
                    "image_url": _image_url(images),
                })
            total = data.get("total", 0) if data else 0
            return {"ok": True, "episodes": episodes, "total": total, "offset": offset}
        except Exception as e:
            decky.logger.error("get_saved_episodes failed: %s", e)
            return {"ok": False, "error": str(e)}

    async def get_saved_albums(self, offset: int = 0) -> dict:
        token = await self._ensure_token()
        if not token:
            return {"ok": False, "error": "Not authenticated"}
        try:
            data = await _exec(
                _spotify_api_request, "me/albums", token, "GET",
                {"limit": 50, "offset": offset},
            )
            items = data.get("items", []) if data else []
            albums = []
            for item in items:
                a = item.get("album")
                if a is None:
                    continue
                images = a.get("images") or []
                artists = ", ".join(ar["name"] for ar in a.get("artists", []))
                albums.append({
                    "id": a["id"],
                    "name": a.get("name", ""),
                    "artist": artists,
                    "image_url": _image_url(images),
                    "track_count": a.get("total_tracks", 0),
                    "uri": a.get("uri", ""),
                })
            total = data.get("total", 0) if data else 0
            return {"ok": True, "albums": albums, "total": total, "offset": offset}
        except Exception as e:
            decky.logger.error("get_saved_albums failed: %s", e)
            return {"ok": False, "error": str(e)}

    async def get_album_tracks(self, album_id: str, offset: int = 0) -> dict:
        token = await self._ensure_token()
        if not token:
            return {"ok": False, "error": "Not authenticated"}
        try:
            data = await _exec(
                _spotify_api_request,
                f"albums/{album_id}/tracks", token, "GET",
                {"limit": 50, "offset": offset},
            )
            items = data.get("items", []) if data else []
            tracks = []
            for t in items:
                artists = ", ".join(a["name"] for a in t.get("artists", []))
                tracks.append({
                    "id": t.get("id"),
                    "name": t.get("name", ""),
                    "artist": artists,
                    "album": "",
                    "uri": t.get("uri", ""),
                    "duration_ms": t.get("duration_ms", 0),
                    "image_url": None,
                })
            total = data.get("total", 0) if data else 0
            return {"ok": True, "tracks": tracks, "total": total, "offset": offset}
        except Exception as e:
            decky.logger.error("get_album_tracks failed: %s", e)
            return {"ok": False, "error": str(e)}

    async def get_followed_artists(self) -> dict:
        token = await self._ensure_token()
        if not token:
            return {"ok": False, "error": "Not authenticated"}
        try:
            data = await _exec(
                _spotify_api_request, "me/following", token, "GET",
                {"type": "artist", "limit": 50},
            )
            artists_data = data.get("artists", {}) if data else {}
            items = artists_data.get("items", [])
            artists = []
            for a in items:
                images = a.get("images") or []
                artists.append({
                    "id": a["id"],
                    "name": a.get("name", ""),
                    "image_url": _image_url(images),
                })
            return {"ok": True, "artists": artists}
        except Exception as e:
            decky.logger.error("get_followed_artists failed: %s", e)
            return {"ok": False, "error": str(e)}

    async def get_artist_albums(self, artist_id: str, offset: int = 0) -> dict:
        token = await self._ensure_token()
        if not token:
            return {"ok": False, "error": "Not authenticated"}
        try:
            data = await _exec(
                _spotify_api_request,
                f"artists/{artist_id}/albums", token, "GET",
                {"limit": 10, "offset": offset, "include_groups": "album,single"},
            )
            items = data.get("items", []) if data else []
            albums = []
            for a in items:
                images = a.get("images") or []
                ar = ", ".join(x["name"] for x in a.get("artists", []))
                albums.append({
                    "id": a["id"],
                    "name": a.get("name", ""),
                    "artist": ar,
                    "image_url": _image_url(images),
                    "track_count": a.get("total_tracks", 0),
                    "uri": a.get("uri", ""),
                })
            total = data.get("total", 0) if data else 0
            return {"ok": True, "albums": albums, "total": total, "offset": offset}
        except Exception as e:
            decky.logger.error("get_artist_albums failed: %s", e)
            return {"ok": False, "error": str(e)}

    async def search_spotify(self, query: str, types: str = "track,artist,album,playlist", offset: int = 0) -> dict:
        token = await self._ensure_token()
        if not token:
            return {"ok": False, "error": "Not authenticated"}
        try:
            data = await _exec(
                _spotify_api_request, "search", token, "GET",
                {"q": query, "type": types, "limit": 10, "offset": offset},
            )
            if not data:
                return {"ok": True, "tracks": [], "artists": [], "albums": [], "playlists": []}
            tracks = []
            for t in data.get("tracks", {}).get("items", []):
                artists = ", ".join(a["name"] for a in t.get("artists", []))
                images = t.get("album", {}).get("images") or []
                tracks.append({
                    "id": t.get("id"), "name": t.get("name", ""), "artist": artists,
                    "album": t.get("album", {}).get("name", ""), "uri": t.get("uri", ""),
                    "duration_ms": t.get("duration_ms", 0),
                    "image_url": _image_url(images),
                })
            artists_out = []
            for a in data.get("artists", {}).get("items", []):
                images = a.get("images") or []
                artists_out.append({
                    "id": a["id"], "name": a.get("name", ""),
                    "image_url": _image_url(images),
                })
            albums_out = []
            for a in data.get("albums", {}).get("items", []):
                images = a.get("images") or []
                ar = ", ".join(x["name"] for x in a.get("artists", []))
                albums_out.append({
                    "id": a["id"], "name": a.get("name", ""), "artist": ar,
                    "image_url": _image_url(images),
                    "track_count": a.get("total_tracks", 0), "uri": a.get("uri", ""),
                })
            playlists_out = []
            for p in data.get("playlists", {}).get("items", []):
                if p is None:
                    continue
                images = p.get("images") or []
                playlists_out.append({
                    "id": p["id"], "name": p.get("name", ""),
                    "image_url": _image_url(images),
                    "track_count": (p.get("items") or p.get("tracks") or {}).get("total", 0),
                    "owner_id": p.get("owner", {}).get("id", ""),
                })
            return {"ok": True, "tracks": tracks, "artists": artists_out, "albums": albums_out, "playlists": playlists_out}
        except Exception as e:
            decky.logger.error("search_spotify failed: %s", e)
            return {"ok": False, "error": str(e)}

    async def play_tracks(self, context_uri: str | None = None, offset_uri: str | None = None, uris: list | None = None, position: int = 0) -> dict:
        token = await self._ensure_token()
        if not token:
            return {"ok": False, "error": "Not authenticated"}
        try:
            body = {}
            if context_uri:
                body["context_uri"] = context_uri
                if offset_uri:
                    body["offset"] = {"uri": offset_uri}
            elif uris:
                body["uris"] = uris
                if position > 0:
                    body["offset"] = {"position": position}
            try:
                await _exec(
                    _spotify_api_request, "me/player/play", token, "PUT", None, body,
                )
            except urllib.error.HTTPError as e:
                if e.code != 404 or not self._soloist_running():
                    raise
                # No active device: make the Deck active and try once more.
                activated = await self._activate_local_device(token)
                if not activated["ok"]:
                    return activated
                params = {"device_id": activated["device_id"]} if activated.get("device_id") else None
                await _exec(
                    _spotify_api_request, "me/player/play", token, "PUT", params, body,
                )
            return {"ok": True}
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return {"ok": False, "error": "No active device"}
            return {"ok": False, "error": _parse_spotify_error(e)}
        except Exception as e:
            decky.logger.error("play_tracks failed: %s", e)
            return {"ok": False, "error": str(e)}

    # ── Device callable methods ─────────────────────────────────

    async def get_devices(self) -> dict:
        token = await self._ensure_token()
        if not token:
            return {"ok": False, "error": "Not authenticated"}
        try:
            data = await _exec(_spotify_api_request, "me/player/devices", token)
            devices = data.get("devices", []) if data else []
            if self._soloist_running() and self._find_local_device(devices) is None:
                devices.append({
                    "id": LOCAL_DEVICE_ID,
                    "name": self._local_device_name(),
                    "type": "Computer",
                    "is_active": False,
                    "volume_percent": None,
                })
            return {"ok": True, "devices": devices}
        except Exception as e:
            decky.logger.error("get_devices failed: %s", e)
            return {"ok": False, "error": str(e)}

    async def transfer_playback(self, device_id: str) -> dict:
        token = await self._ensure_token()
        if not token:
            return {"ok": False, "error": "Not authenticated"}
        if device_id == LOCAL_DEVICE_ID:
            activated = await self._activate_local_device(token)
            return {"ok": True} if activated["ok"] else activated
        try:
            await _exec(
                _spotify_api_request, "me/player", token, "PUT", None,
                {"device_ids": [device_id]},
            )
            return {"ok": True}
        except urllib.error.HTTPError as e:
            return {"ok": False, "error": _parse_spotify_error(e)}
        except Exception as e:
            decky.logger.error("transfer_playback failed: %s", e)
            return {"ok": False, "error": str(e)}

    def _soloist_running(self) -> bool:
        return self._process is not None and self._process.poll() is None

    def _local_device_name(self) -> str:
        return self._settings.get("device_name") or socket.gethostname()

    def _find_local_device(self, devices: list) -> dict | None:
        name = self._local_device_name().casefold()
        return next((d for d in devices if (d.get("name") or "").casefold() == name), None)

    async def _wait_for_network(self, max_wait: float = NETWORK_WAIT_SECONDS) -> bool:
        deadline = time.monotonic() + max_wait
        while True:
            if await _exec(_network_ready, timeout=10):
                return True
            if time.monotonic() >= deadline:
                decky.logger.warning("Network still unreachable after %ds; starting anyway", max_wait)
                return False
            await asyncio.sleep(2)

    async def _start_when_online(self):
        try:
            await self._wait_for_network()
            await self.start_librespot()
        except asyncio.CancelledError:
            pass

    async def _cancel_boot_task(self):
        task = self._boot_task
        if task and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        self._boot_task = None

    async def _restart_soloist_and_wait_for_login(self) -> bool:
        decky.logger.info("Soloist is not logged in; restarting it")
        await self.stop_librespot()
        await self._wait_for_network()
        if not (await self.start_librespot()).get("ok"):
            return False
        deadline = time.monotonic() + SOLOIST_LOGIN_WAIT_SECONDS
        while time.monotonic() < deadline:
            state = await _exec(_soloist_login_state)
            if state is not None:
                decky.logger.info("Soloist login after restart: %s", "ok" if state else "failed")
                return state
            await asyncio.sleep(0.5)
        decky.logger.warning("Soloist did not report a login result in time")
        return False

    async def _activate_local_device(self, token: str) -> dict:
        """Make the Deck's Soloist the active Connect device.

        Returns the device's real Spotify id once the Web API lists it, so
        callers can target it; the id is omitted if it does not show up in
        time (the device is still active, so untargeted calls reach it).
        """
        if not self._soloist_running():
            return {"ok": False, "error": "Spotify Connect is not running on this Deck"}
        decky.logger.info("Activating the local Soloist device")
        try:
            await _exec(_soloist_ctl, "activate", timeout=20)
        except Exception as e:
            decky.logger.error("soloist ctl activate failed: %s", e)
            if "not logged in" not in str(e):
                return {"ok": False, "error": f"Could not activate this Deck: {e}"}
            # The saved login was not restored (usually: started while
            # offline).  Restart Soloist so it tries again, then retry once.
            if not await self._restart_soloist_and_wait_for_login():
                return {"ok": False, "error": (
                    "Spotify Connect could not log in. Check the Deck's network "
                    "connection and your Soloist API key, then try again.")}
            try:
                await _exec(_soloist_ctl, "activate", timeout=20)
            except Exception as e:
                decky.logger.error("soloist ctl activate failed after restart: %s", e)
                return {"ok": False, "error": f"Could not activate this Deck: {e}"}
        for _ in range(10):
            try:
                data = await _exec(_spotify_api_request, "me/player/devices", token)
                device = self._find_local_device(data.get("devices", []) if data else [])
                if device and device.get("id"):
                    return {"ok": True, "device_id": device["id"]}
            except Exception as e:
                decky.logger.warning("Device lookup after activation failed: %s", e)
            await asyncio.sleep(0.5)
        decky.logger.warning("Activated Soloist did not appear in the device list")
        return {"ok": True}

    # ── OAuth callable methods ─────────────────────────────────

    async def start_oauth(self) -> dict:
        await self._stop_oauth_server()

        ssl_ctx, ssl_err = _ensure_ssl_cert()
        if not ssl_ctx:
            return {"ok": False, "error": f"Failed to create SSL certificate: {ssl_err}"}

        mdns_host = _get_mdns_host()
        base_url = f"https://{mdns_host}:{OAUTH_SERVER_PORT}"
        self._oauth_redirect_uri = f"{base_url}/callback"

        try:
            self._oauth_server = await asyncio.start_server(
                self._handle_oauth_connection, "0.0.0.0", OAUTH_SERVER_PORT,
                ssl=ssl_ctx,
            )
        except OSError as e:
            return {"ok": False, "error": f"Cannot start OAuth server: {e}"}

        decky.logger.info("OAuth started, landing URL: %s", base_url)
        return {"ok": True, "landing_url": base_url}

    async def get_auth_status(self) -> dict:
        if self._access_token and self._refresh_token:
            saved_version = self._settings.get("scopes_version", 0)
            needs_reauth = saved_version < CURRENT_SCOPES_VERSION
            return {"authenticated": True, "needs_reauth": needs_reauth}
        return {"authenticated": False, "needs_reauth": False}

    async def logout_spotify(self) -> dict:
        await self._stop_api_poll()
        self._access_token = None
        self._refresh_token = None
        self._token_expires_at = 0
        self._poll_play_state = None
        self._poll_track_id = None
        self._poll_volume = None
        self._active_device = None
        self._settings["spotify_client_id"] = ""
        for key in ("access_token", "refresh_token", "token_expires_at"):
            self._settings.pop(key, None)
        _save_settings(self._settings)
        decky.logger.info("Spotify logged out, tokens and client_id cleared")
        return {"ok": True}

    async def get_dashboard_url(self) -> dict:
        if self._dashboard_server is None:
            return {"ok": False, "error": "Dashboard server is unavailable"}
        return {"ok": True, "url": f"http://127.0.0.1:{DASHBOARD_PORT}"}

    # ── Dashboard server ──────────────────────────────────────

    async def _start_dashboard(self):
        if self._dashboard_server:
            return
        try:
            self._dashboard_server = await asyncio.start_server(
                self._handle_dashboard_request, "127.0.0.1", DASHBOARD_PORT,
            )
            decky.logger.info("Dashboard server started on port %d", DASHBOARD_PORT)
        except Exception as e:
            decky.logger.error("Failed to start dashboard server: %s", e)

    async def _stop_dashboard(self):
        if self._dashboard_server:
            self._dashboard_server.close()
            await self._dashboard_server.wait_closed()
            self._dashboard_server = None
            decky.logger.info("Dashboard server stopped")

    async def _handle_dashboard_request(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        try:
            data = await asyncio.wait_for(reader.read(65536), timeout=10)
            if not data:
                writer.close()
                return

            request_line = data.decode("utf-8", errors="replace").split("\r\n")[0]
            parts = request_line.split(" ")
            if len(parts) < 2:
                await self._send_json(writer, 400, {"error": "Bad request"})
                return

            method, raw_path = parts[0], parts[1]
            parsed = urllib.parse.urlparse(raw_path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)

            # Parse JSON body for POST requests
            body_json = None
            if method == "POST":
                raw_str = data.decode("utf-8", errors="replace")
                header_body = raw_str.split("\r\n\r\n", 1)
                if len(header_body) > 1 and header_body[1].strip():
                    try:
                        body_json = json.loads(header_body[1])
                    except (json.JSONDecodeError, ValueError) as e:
                        decky.logger.warning("Dashboard POST body JSON parse failed: %s", e)

            # CORS preflight
            if method == "OPTIONS":
                header = "HTTP/1.1 204 No Content\r\nAccess-Control-Allow-Origin: *\r\nAccess-Control-Allow-Methods: GET, POST, OPTIONS\r\nAccess-Control-Allow-Headers: Content-Type\r\nConnection: close\r\n\r\n"
                writer.write(header.encode())
                await writer.drain()
                writer.close()
                return

            # API routes
            if path == "/api/status":
                await self._api_status(writer)
            elif path == "/api/image" and method == "GET":
                await self._serve_image(writer, qs.get("url", [""])[0])
            elif path == "/api/control" and method == "POST":
                action = qs.get("action", [None])[0]
                if not action:
                    await self._send_json(writer, 400, {"error": "Missing action param"})
                else:
                    result = await self.control_playback(action)
                    await self._send_json(writer, 200, result)
            elif path == "/api/volume" and method == "POST":
                value = qs.get("value", [None])[0]
                if value is None:
                    await self._send_json(writer, 400, {"error": "Missing value param"})
                else:
                    result = await self.set_volume(int(value))
                    await self._send_json(writer, 200, result)
            elif path == "/api/playlists" and method == "GET":
                offset = int(qs.get("offset", [0])[0])
                result = await self.get_playlists(offset)
                await self._send_json(writer, 200, result)
            elif path.startswith("/api/playlists/") and path.endswith("/tracks") and method == "GET":
                playlist_id = path.split("/")[3]
                offset = int(qs.get("offset", [0])[0])
                result = await self.get_playlist_tracks(playlist_id, offset)
                await self._send_json(writer, 200, result)
            elif path == "/api/liked-tracks" and method == "GET":
                offset = int(qs.get("offset", [0])[0])
                result = await self.get_liked_tracks(offset)
                await self._send_json(writer, 200, result)
            elif path == "/api/episodes" and method == "GET":
                offset = int(qs.get("offset", [0])[0])
                result = await self.get_saved_episodes(offset)
                await self._send_json(writer, 200, result)
            elif path == "/api/albums" and method == "GET":
                offset = int(qs.get("offset", [0])[0])
                result = await self.get_saved_albums(offset)
                await self._send_json(writer, 200, result)
            elif path.startswith("/api/albums/") and path.endswith("/tracks") and method == "GET":
                album_id = path.split("/")[3]
                offset = int(qs.get("offset", [0])[0])
                result = await self.get_album_tracks(album_id, offset)
                await self._send_json(writer, 200, result)
            elif path == "/api/artists" and method == "GET":
                result = await self.get_followed_artists()
                await self._send_json(writer, 200, result)
            elif path.startswith("/api/artists/") and path.endswith("/albums") and method == "GET":
                artist_id = path.split("/")[3]
                offset = int(qs.get("offset", [0])[0])
                result = await self.get_artist_albums(artist_id, offset)
                await self._send_json(writer, 200, result)
            elif path == "/api/search" and method == "GET":
                q = qs.get("q", [""])[0]
                if not q:
                    await self._send_json(writer, 400, {"error": "Missing q param"})
                else:
                    offset = int(qs.get("offset", [0])[0])
                    result = await self.search_spotify(q, offset=offset)
                    await self._send_json(writer, 200, result)
            elif path == "/api/play" and method == "POST":
                b = body_json or {}
                context_uri = b.get("context_uri") or qs.get("context_uri", [None])[0]
                offset_uri = b.get("offset_uri") or qs.get("offset_uri", [None])[0]
                uris = b.get("uris")
                position = b.get("position", 0)
                result = await self.play_tracks(context_uri, offset_uri, uris, position)
                await self._send_json(writer, 200, result)
            # Static files
            elif path == "/" or path == "/index.html":
                await self._serve_static(writer, "index.html")
            elif path.startswith("/assets/"):
                await self._serve_static(writer, path.lstrip("/"))
            else:
                # SPA fallback: serve index.html for non-API, non-asset paths
                await self._serve_static(writer, "index.html")
        except asyncio.TimeoutError:
            try:
                writer.close()
            except Exception:
                pass
        except Exception as e:
            decky.logger.error("Dashboard request error: %s", e)
            try:
                await self._send_json(writer, 500, {"error": str(e)})
            except Exception:
                pass

    async def _serve_image(self, writer: asyncio.StreamWriter, url: str):
        try:
            content_type, body = await _exec(_fetch_spotify_image, url)
        except ValueError as error:
            await self._send_json(writer, 400, {"error": str(error)})
            return
        except Exception as error:
            decky.logger.warning("Cover image download failed: %s", error)
            await self._send_json(writer, 502, {"error": "Cover image is unavailable"})
            return
        header = (
            "HTTP/1.1 200 OK\r\n"
            f"Content-Type: {content_type}\r\nContent-Length: {len(body)}\r\n"
            "Cache-Control: public, max-age=86400\r\n"
            "Connection: close\r\n\r\n"
        )
        writer.write(header.encode() + body)
        await writer.drain()
        writer.close()

    async def _api_status(self, writer: asyncio.StreamWriter):
        running = self._process is not None and self._process.poll() is None
        is_playing = self._poll_play_state == "playing"

        # Estimate position from last event
        position_ms = 0
        duration_ms = 0
        if self._last_event:
            position_ms = self._last_event.get("position_ms", 0)
            duration_ms = self._last_event.get("duration_ms", 0)

        data = {
            "authenticated": self._access_token is not None,
            "librespot_running": running,
            "play_state": self._poll_play_state,
            "track": self._track_meta,
            "position_ms": position_ms,
            "is_playing": is_playing,
            "volume": self._poll_volume,
        }
        await self._send_json(writer, 200, data)

    async def _send_json(self, writer: asyncio.StreamWriter, status: int, data: dict):
        reason = {200: "OK", 204: "No Content", 400: "Bad Request", 404: "Not Found", 500: "Internal Server Error", 502: "Bad Gateway"}.get(status, "OK")
        body = json.dumps(data).encode()
        header = f"HTTP/1.1 {status} {reason}\r\nContent-Type: application/json\r\nContent-Length: {len(body)}\r\nAccess-Control-Allow-Origin: *\r\nConnection: close\r\n\r\n"
        writer.write(header.encode() + body)
        await writer.drain()
        writer.close()

    async def _serve_static(self, writer: asyncio.StreamWriter, rel_path: str):
        file_path = os.path.join(DASHBOARD_DIR, rel_path)
        # Path traversal check
        if not os.path.abspath(file_path).startswith(os.path.abspath(DASHBOARD_DIR)):
            await self._send_json(writer, 403, {"error": "Forbidden"})
            return
        if not os.path.isfile(file_path):
            await self._send_json(writer, 404, {"error": "Not found"})
            return

        mime_map = {
            ".html": "text/html; charset=utf-8",
            ".js": "application/javascript",
            ".css": "text/css",
            ".svg": "image/svg+xml",
            ".png": "image/png",
            ".ico": "image/x-icon",
            ".json": "application/json",
        }
        ext = os.path.splitext(file_path)[1]
        content_type = mime_map.get(ext, "application/octet-stream")

        loop = asyncio.get_event_loop()
        body = await loop.run_in_executor(None, self._read_file, file_path)
        cache = "Cache-Control: public, max-age=31536000, immutable\r\n" if rel_path.startswith("assets/") else ""
        header = f"HTTP/1.1 200 OK\r\nContent-Type: {content_type}\r\nContent-Length: {len(body)}\r\n{cache}Connection: close\r\n\r\n"
        writer.write(header.encode() + body)
        await writer.drain()
        writer.close()

    @staticmethod
    def _read_file(path: str) -> bytes:
        with open(path, "rb") as f:
            return f.read()

    # ── Internal helpers ───────────────────────────────────────

    async def _kill_soloist(self):
        proc = self._process
        if proc is None:
            return
        self._process = None

        if proc.poll() is not None:
            self._clear_pid()
            return

        decky.logger.info("Stopping Soloist pid=%d", proc.pid)
        try:
            proc.terminate()
        except ProcessLookupError:
            self._clear_pid()
            return

        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            decky.logger.warning("Soloist did not exit, sending SIGKILL")
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            proc.wait(timeout=3)
        self._clear_pid()

    def _kill_stale_soloist(self):
        """Kill orphan Soloist left by a previous plugin instance via PID file."""
        try:
            with open(SOLOIST_PID_FILE, "r") as f:
                old_pid = int(f.read().strip())
        except (FileNotFoundError, ValueError):
            return
        try:
            os.kill(old_pid, 0)  # check alive
        except ProcessLookupError:
            self._clear_pid()
            return
        decky.logger.info("Killing stale Soloist pid=%d", old_pid)
        try:
            os.kill(old_pid, 15)  # SIGTERM
        except ProcessLookupError:
            pass
        self._clear_pid()

    @staticmethod
    def _write_pid(pid: int):
        os.makedirs(os.path.dirname(SOLOIST_PID_FILE), exist_ok=True)
        with open(SOLOIST_PID_FILE, "w") as f:
            f.write(str(pid))

    @staticmethod
    def _clear_pid():
        try:
            os.remove(SOLOIST_PID_FILE)
        except FileNotFoundError:
            pass

    def _start_monitor(self):
        if self._monitor_task and not self._monitor_task.done():
            return
        self._monitor_task = asyncio.get_event_loop().create_task(
            self._monitor_process()
        )

    def _start_api_poll(self):
        if self._api_poll_task and not self._api_poll_task.done():
            return
        self._api_poll_task = asyncio.get_event_loop().create_task(
            self._poll_api_loop()
        )

    async def _stop_api_poll(self):
        task = self._api_poll_task
        if task and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        self._api_poll_task = None

    async def _stop_monitor(self):
        task = self._monitor_task
        if task and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        self._monitor_task = None

    # ── OAuth / Spotify API helpers ──────────────────────────

    async def _handle_oauth_connection(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        try:
            data = await asyncio.wait_for(reader.read(4096), timeout=10)
            if not data:
                writer.close()
                return

            request_line = data.decode("utf-8", errors="replace").split("\r\n")[0]
            parts = request_line.split(" ")
            if len(parts) < 2:
                await self._send_http_response(writer, 400, "Bad request")
                return

            path = parts[1]
            parsed = urllib.parse.urlparse(path)

            # Ignore favicon and other irrelevant requests
            if parsed.path == "/favicon.ico":
                await self._send_http_response(writer, 404, "Not found")
                return

            if parsed.path == "/callback":
                await self._handle_oauth_callback(parsed.query, writer)
            elif parsed.path == "/auth":
                await self._handle_auth_redirect(parsed.query, writer)
            else:
                await self._send_landing_page(writer)
        except asyncio.TimeoutError:
            decky.logger.debug("OAuth connection timed out (no data received)")
            try:
                writer.close()
            except Exception:
                pass
        except Exception as e:
            decky.logger.error("OAuth connection error [%s]: %s", type(e).__name__, e)
            try:
                await self._send_http_response(writer, 500, f"Error: {e}")
            except Exception:
                pass

    async def _handle_oauth_callback(self, query: str, writer: asyncio.StreamWriter):
        try:
            qs = urllib.parse.parse_qs(query)
            code = qs.get("code", [None])[0]
            if not code:
                await self._send_http_response(writer, 400, "Missing code parameter.")
                return

            client_id = self._settings.get("spotify_client_id", "").strip()
            token_data = await _exec(_spotify_token_request, {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": self._oauth_redirect_uri,
                "client_id": client_id,
                "code_verifier": self._pkce_verifier,
            })

            self._access_token = token_data["access_token"]
            self._refresh_token = token_data.get("refresh_token")
            self._token_expires_at = time.time() + token_data.get("expires_in", 3600) - 60
            self._token_retry_at = 0
            self._settings["access_token"] = self._access_token
            self._settings["refresh_token"] = self._refresh_token
            self._settings["token_expires_at"] = self._token_expires_at
            self._settings["scopes_version"] = CURRENT_SCOPES_VERSION
            _save_settings(self._settings)

            html = (
                '<!DOCTYPE html><html><head><meta name="viewport" content="width=device-width,initial-scale=1">'
                '<title>Deckify</title></head>'
                '<body style="background:#121212;color:#fff;display:flex;justify-content:center;'
                'align-items:center;min-height:100vh;margin:0;font-family:-apple-system,sans-serif">'
                '<div style="text-align:center">'
                '<h2 style="color:#1DB954">Authorization Successful</h2>'
                '<p style="color:#b3b3b3">You can close this page and return to your Steam Deck.</p>'
                '</div></body></html>'
            )
            await self._send_html(writer, 200, html)
            self._start_api_poll()
            await decky.emit("oauth_complete", {"authenticated": True})
            decky.logger.info("OAuth complete, tokens saved")
        except Exception as e:
            decky.logger.error("OAuth callback error: %s", e)
            await self._send_http_response(writer, 500, f"Error: {e}")
        finally:
            await self._stop_oauth_server()

    async def _send_landing_page(self, writer: asyncio.StreamWriter):
        client_id = self._settings.get("spotify_client_id", "").strip()
        redirect_uri = self._oauth_redirect_uri or ""
        html = (
            '<!DOCTYPE html><html><head><meta name="viewport" content="width=device-width,initial-scale=1">'
            '<title>Deckify - Spotify Login</title></head>'
            '<body style="background:#121212;color:#fff;display:flex;justify-content:center;'
            'align-items:center;min-height:100vh;margin:0;font-family:-apple-system,sans-serif">'
            '<div style="text-align:center;padding:24px;max-width:400px">'
            '<h1 style="font-size:28px;margin-bottom:8px">Deckify</h1>'
            '<p style="color:#b3b3b3;margin-bottom:24px">Connect your Spotify account to your Steam Deck</p>'
            '<form action="/auth" method="get" style="text-align:left">'
            '<label style="display:block;color:#b3b3b3;font-size:14px;margin-bottom:6px">Spotify Client ID</label>'
            f'<input name="client_id" type="text" required value="{escape(client_id, quote=True)}"'
            ' placeholder="e.g. a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4"'
            ' style="width:100%;padding:12px;border:1px solid #333;border-radius:8px;'
            'background:#1a1a1a;color:#fff;font-size:14px;box-sizing:border-box;margin-bottom:16px">'
            '<p style="color:#666;font-size:12px;margin:0 0 16px">'
            'Redirect URI for your Spotify App settings:<br>'
            f'<code style="color:#999;word-break:break-all">{escape(redirect_uri)}</code></p>'
            '<button type="submit" style="width:100%;padding:14px;border:none;border-radius:24px;'
            'background:#1DB954;color:#fff;font-size:16px;font-weight:600;cursor:pointer">Continue</button>'
            '</form>'
            '<p style="color:#666;font-size:11px;margin-top:24px">'
            'Create an app at <span style="color:#999">developer.spotify.com</span></p>'
            '</div></body></html>'
        )
        await self._send_html(writer, 200, html)

    async def _handle_auth_redirect(self, query: str, writer: asyncio.StreamWriter):
        qs = urllib.parse.parse_qs(query)
        client_id = (qs.get("client_id", [""])[0]).strip()
        if not client_id:
            await self._send_http_response(writer, 400, "Missing client_id")
            return
        self._settings["spotify_client_id"] = client_id
        _save_settings(self._settings)
        decky.logger.info("Client ID saved from web form")
        await self._redirect_to_spotify(client_id, writer)

    async def _redirect_to_spotify(self, client_id: str, writer: asyncio.StreamWriter):
        verifier, challenge = _generate_pkce_pair()
        self._pkce_verifier = verifier
        params = urllib.parse.urlencode({
            "client_id": client_id,
            "response_type": "code",
            "redirect_uri": self._oauth_redirect_uri,
            "scope": SPOTIFY_SCOPES,
            "code_challenge_method": "S256",
            "code_challenge": challenge,
        })
        auth_url = f"{SPOTIFY_AUTH_URL}?{params}"
        header = f"HTTP/1.1 302 Found\r\nLocation: {auth_url}\r\nConnection: close\r\n\r\n"
        writer.write(header.encode("utf-8"))
        await writer.drain()
        writer.close()

    async def _send_html(self, writer: asyncio.StreamWriter, status: int, html: str):
        reason = {200: "OK", 400: "Bad Request", 500: "Internal Server Error"}.get(status, "OK")
        encoded = html.encode("utf-8")
        header = (
            f"HTTP/1.1 {status} {reason}\r\n"
            f"Content-Type: text/html; charset=utf-8\r\n"
            f"Content-Length: {len(encoded)}\r\n"
            f"Connection: close\r\n\r\n"
        )
        writer.write(header.encode("utf-8") + encoded)
        await writer.drain()
        writer.close()

    async def _send_http_response(self, writer: asyncio.StreamWriter, status: int, body: str):
        html = f"<html><body><h2>{body}</h2></body></html>"
        await self._send_html(writer, status, html)

    async def _stop_oauth_server(self):
        if self._oauth_server:
            self._oauth_server.close()
            await self._oauth_server.wait_closed()
            self._oauth_server = None
            decky.logger.info("OAuth callback server stopped")

    async def _ensure_token(self) -> str | None:
        if not self._access_token:
            return None
        if time.time() < self._token_expires_at:
            return self._access_token
        if not self._refresh_token:
            return None
        async with self._token_refresh_lock:
            # Double-check after acquiring lock — another coroutine may have refreshed
            if time.time() < self._token_expires_at:
                return self._access_token
            if not self._refresh_token or time.monotonic() < self._token_retry_at:
                return None
            try:
                client_id = self._settings.get("spotify_client_id", "").strip()
                token_data = await _exec(_spotify_token_request, {
                    "grant_type": "refresh_token",
                    "refresh_token": self._refresh_token,
                    "client_id": client_id,
                })
                self._access_token = token_data["access_token"]
                if "refresh_token" in token_data:
                    self._refresh_token = token_data["refresh_token"]
                self._token_expires_at = time.time() + token_data.get("expires_in", 3600) - 60
                self._settings["access_token"] = self._access_token
                self._settings["refresh_token"] = self._refresh_token
                self._settings["token_expires_at"] = self._token_expires_at
                _save_settings(self._settings)
                decky.logger.info("Token refreshed successfully")
                return self._access_token
            except urllib.error.HTTPError as e:
                self._token_retry_at = time.monotonic() + 30
                try:
                    error = json.loads(e.read()).get("error")
                except (ValueError, AttributeError, OSError):
                    error = None
                if e.code in (400, 401) and error in ("invalid_grant", "invalid_client"):
                    self._access_token = None
                    self._refresh_token = None
                    self._token_expires_at = 0
                    for key in ("access_token", "refresh_token", "token_expires_at"):
                        self._settings.pop(key, None)
                    _save_settings(self._settings)
                    decky.logger.warning("Spotify authorization expired (%s); reconnect required", error)
                    await decky.emit("auth_expired")
                else:
                    decky.logger.error("Token refresh failed: HTTP %s; retrying in 30s", e.code)
                return None
            except Exception as e:
                self._token_retry_at = time.monotonic() + 30
                decky.logger.error("Token refresh failed: %s", e)
                return None

    async def _poll_playback(self) -> bool:
        """Poll GET /me/player and emit events. Returns True if API call succeeded."""
        token = await self._ensure_token()
        if not token:
            return True  # not a network issue

        try:
            data = await _exec(_spotify_api_request, "me/player", token, "GET", {"additional_types": "episode"})
        except urllib.error.HTTPError as e:
            if e.code == 401:
                self._token_expires_at = 0  # force refresh on next call
                return True
            decky.logger.warning("Poll playback API error: %s", e.code)
            return True  # API reachable, not a network issue
        except Exception as e:
            decky.logger.warning("Poll playback failed: %s", e)
            return False

        # 204 No Content → no active playback
        if data is None:
            if self._poll_play_state is not None:
                self._poll_play_state = None
                self._poll_track_id = None
                event = {"event": "stopped"}
                self._last_event = event
                await decky.emit("librespot_event", event)
            return True

        item = data.get("item")
        if item is None:
            return True

        is_playing = data.get("is_playing", False)
        progress_ms = data.get("progress_ms", 0)
        track_id = item.get("id", "")
        duration_ms = item.get("duration_ms", 0)

        if track_id != self._poll_track_id:
            self._poll_track_id = track_id
            if item.get("type") == "episode":
                show = item.get("show") or {}
                artist = show.get("name") or "Unknown"
                album_name = ""
                images = item.get("images") or show.get("images") or []
            else:
                album = item.get("album") or {}
                artist = ", ".join(a["name"] for a in item.get("artists", [])) or "Unknown"
                album_name = album.get("name", "")
                images = album.get("images") or []
            artwork_url = _image_url(images)
            meta = {
                "track_id": track_id,
                "name": item.get("name", "Unknown"),
                "artist": artist,
                "album": album_name,
                "artwork_url": artwork_url,
                "duration_ms": duration_ms,
            }
            self._track_meta = meta
            await decky.emit("track_metadata", meta)

        new_state = "playing" if is_playing else "paused"
        if is_playing:
            # Always emit playing with latest position so frontend re-anchors
            event = {
                "event": "playing",
                "track_id": track_id,
                "position_ms": progress_ms,
                "duration_ms": duration_ms,
            }
            self._last_event = event
            await decky.emit("librespot_event", event)
        elif new_state != self._poll_play_state:
            event = {
                "event": "paused",
                "track_id": track_id,
                "position_ms": progress_ms,
                "duration_ms": duration_ms,
            }
            self._last_event = event
            await decky.emit("librespot_event", event)
        self._poll_play_state = new_state

        device = data.get("device", {})
        if device.get("id"):
            new_device = {
                "id": device["id"],
                "name": device.get("name", "Unknown"),
                "type": device.get("type", "unknown"),
            }
            prev_id = self._active_device.get("id") if self._active_device else None
            self._active_device = new_device
            if device["id"] != prev_id:
                await decky.emit("device_changed", new_device)
        volume_percent = device.get("volume_percent")
        if volume_percent is not None and volume_percent != self._poll_volume:
            self._poll_volume = volume_percent
            event = {"event": "volume_set", "volume": volume_percent}
            self._last_event = event
            await decky.emit("librespot_event", event)

        return True

    async def _boost_pa_volume(self):
        """Set Soloist's PulseAudio sink-input to 150% for audible volume."""
        if not self._process:
            return
        pid = self._process.pid
        try:
            env = os.environ.copy()
            env["PULSE_SERVER"] = PULSE_SERVER

            def _list_sinks():
                return subprocess.run(
                    ["pactl", "list", "sink-inputs"],
                    capture_output=True, text=True, env=env,
                )

            result = await _exec(_list_sinks)
            sink_input_id = None
            current_id = None
            for line in result.stdout.splitlines():
                line = line.strip()
                if line.startswith("Sink Input #"):
                    current_id = line.split("#")[1]
                elif "application.process.id" in line and f'"{pid}"' in line:
                    sink_input_id = current_id
                    break
            if sink_input_id:

                def _set_vol():
                    return subprocess.run(
                        ["pactl", "set-sink-input-volume", sink_input_id, "150%"],
                        capture_output=True, text=True, env=env,
                    )

                await _exec(_set_vol)
                decky.logger.info("PA volume boosted to 150%% for sink-input %s", sink_input_id)
                self._pa_volume_boosted = True
        except Exception as e:
            decky.logger.warning("Failed to boost PA volume: %s", e)

    async def _monitor_process(self):
        """Monitor Soloist process health and detect system sleep/wake."""
        self._stable_start = time.time()
        last_tick = time.time()
        MAX_CRASHES = 5
        CRASH_WINDOW = 600  # 10 minutes
        STABLE_THRESHOLD = 60  # seconds before resetting crash counter
        SUSPEND_THRESHOLD = 30  # a 3s tick taking >30s means system was suspended

        try:
            while True:
                now = time.time()
                elapsed = now - last_tick
                last_tick = now

                if elapsed > SUSPEND_THRESHOLD and self._process and self._process.poll() is None:
                    decky.logger.info(
                        "System wake detected (gap=%.0fs), restarting Soloist", elapsed,
                    )
                    await self._kill_soloist()
                    await self._wait_for_network()
                    await self.start_librespot()
                    self._crash_timestamps.clear()
                    self._stable_start = time.time()
                    last_tick = time.time()
                    continue

                if self._process and self._process.poll() is not None:
                    rc = self._process.returncode
                    self._process = None
                    self._clear_pid()
                    if rc == SOLOIST_EXIT_EXPIRED:
                        # Restarting cannot help: the build itself is too old.
                        msg = ("This Soloist build has expired. "
                               "Select Update Soloist in Deckify's settings.")
                        decky.logger.error(msg)
                        await decky.emit("librespot_status", {"running": False, "error": msg})
                        break
                    msg = f"Soloist exited unexpectedly (code {rc})"
                    decky.logger.error(msg)

                    now = time.time()
                    if now - self._stable_start >= STABLE_THRESHOLD:
                        self._crash_timestamps.clear()
                    self._crash_timestamps = [
                        t for t in self._crash_timestamps if now - t < CRASH_WINDOW
                    ]
                    if len(self._crash_timestamps) < MAX_CRASHES:
                        self._crash_timestamps.append(now)
                        attempt = len(self._crash_timestamps)
                        delay = min(2 ** attempt, 30)
                        decky.logger.info(
                            "Auto-restart attempt %d/%d in %ds",
                            attempt, MAX_CRASHES, delay,
                        )
                        await decky.emit("librespot_status", {
                            "running": False,
                            "error": f"Crashed (code {rc}), restarting in {delay}s...",
                            "auto_restarting": True,
                        })
                        await asyncio.sleep(delay)
                        result = await self.start_librespot()
                        if result.get("ok"):
                            self._stable_start = time.time()
                            continue
                        else:
                            await decky.emit("librespot_status", {
                                "running": False,
                                "error": f"Auto-restart failed: {result.get('error', 'unknown')}",
                            })
                            break
                    else:
                        decky.logger.error("Max auto-restart attempts reached")
                        await decky.emit("librespot_status", {
                            "running": False,
                            "error": f"Crashed (code {rc}). Auto-restart limit reached — restart manually.",
                        })
                        break

                if not self._pa_volume_boosted:
                    await self._boost_pa_volume()

                await asyncio.sleep(3)
        except asyncio.CancelledError:
            pass

    async def _poll_api_loop(self):
        """Poll Spotify Web API for playback state, independent of the Soloist process."""
        try:
            while True:
                await self._poll_playback()
                await asyncio.sleep(3)
        except asyncio.CancelledError:
            pass
