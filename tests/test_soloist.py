import asyncio
import io
import os
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

from test_token_refresh import main


class SoloistStartTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = self.enterContext(tempfile.TemporaryDirectory())
        self.log_file = os.path.join(self.directory, "logs", "soloist.log")
        self.enterContext(patch.object(main, "SOLOIST_LOG_FILE", self.log_file))
        self.enterContext(patch.object(main, "CACHE_DIR", os.path.join(self.directory, "cache")))
        self.enterContext(patch.object(main, "SOLOIST_DATA_DIR", os.path.join(self.directory, "data")))
        self.isfile = self.enterContext(patch.object(main.os.path, "isfile", return_value=True))
        self.emit = self.enterContext(patch.object(main.decky, "emit", new=AsyncMock()))
        self.logger = self.enterContext(patch.object(main.decky, "logger", new=Mock()))
        self.plugin = main.Plugin()
        self.plugin._settings = {**main.DEFAULT_SETTINGS, "soloist_api_key": "secret-key"}
        for name in ("_kill_stale_soloist", "_write_pid", "_start_monitor"):
            self.enterContext(patch.object(self.plugin, name))

    async def test_command_uses_soloist_flags_and_deck_audio(self):
        with patch.object(main.subprocess, "Popen", return_value=Mock(pid=1)) as popen:
            self.assertTrue((await self.plugin.start_librespot())["ok"])
        command = popen.call_args.args[0]
        self.assertEqual(command[0], main.SOLOIST_BIN)
        self.assertEqual(command[command.index("--api-key") + 1], "secret-key")
        self.assertEqual(command[command.index("--data-dir") + 1], main.SOLOIST_DATA_DIR)
        self.assertEqual(command[command.index("--cache-dir") + 1], main.CACHE_DIR)
        self.assertEqual(command[command.index("--ws") + 1], "127.0.0.1:0")
        env = popen.call_args.kwargs["env"]
        self.assertEqual(env["PULSE_SERVER"], main.PULSE_SERVER)
        self.assertEqual(env["XDG_RUNTIME_DIR"], main.DECK_RUNTIME_DIR)

    async def test_api_key_is_not_logged(self):
        with patch.object(main.subprocess, "Popen", return_value=Mock(pid=1)):
            await self.plugin.start_librespot()
        logged = repr(self.logger.method_calls)
        self.assertNotIn("secret-key", logged)
        self.assertIn("<redacted>", logged)

    async def test_output_goes_to_log_file(self):
        with patch.object(main.subprocess, "Popen", return_value=Mock(pid=1)) as popen:
            self.assertTrue((await self.plugin.start_librespot())["ok"])
        kwargs = popen.call_args.kwargs
        self.assertEqual(kwargs["stdout"].name, self.log_file)
        self.assertTrue(kwargs["stdout"].closed)
        self.assertEqual(kwargs["stderr"], subprocess.STDOUT)
        self.assertTrue(os.path.isfile(self.log_file))

    async def test_unwritable_log_falls_back_to_devnull(self):
        with patch.object(main, "open", side_effect=OSError("read-only"), create=True), \
                patch.object(main.subprocess, "Popen", return_value=Mock(pid=1)) as popen:
            self.assertTrue((await self.plugin.start_librespot())["ok"])
        kwargs = popen.call_args.kwargs
        self.assertEqual(kwargs["stdout"], subprocess.DEVNULL)
        self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)

    async def test_missing_binary_is_reported_without_starting(self):
        self.isfile.return_value = False
        with patch.object(main.subprocess, "Popen") as popen:
            result = await self.plugin.start_librespot()
        self.assertFalse(result["ok"])
        self.assertIn("Download Soloist", result["error"])
        popen.assert_not_called()

    async def test_missing_api_key_is_reported_without_starting(self):
        self.plugin._settings["soloist_api_key"] = ""
        with patch.object(main.subprocess, "Popen") as popen:
            result = await self.plugin.start_librespot()
        self.assertFalse(result["ok"])
        self.assertIn("API key", result["error"])
        popen.assert_not_called()


class SoloistMonitorTests(unittest.IsolatedAsyncioTestCase):
    async def test_expired_build_is_reported_and_not_restarted(self):
        plugin = main.Plugin()
        plugin._crash_timestamps = []
        plugin._process = Mock(returncode=main.SOLOIST_EXIT_EXPIRED, poll=Mock(return_value=10))
        with patch.object(main.decky, "emit", new=AsyncMock()) as emit, \
                patch.object(plugin, "_clear_pid"), \
                patch.object(plugin, "start_librespot", new=AsyncMock()) as start:
            await asyncio.wait_for(plugin._monitor_process(), timeout=2)
        start.assert_not_called()
        payload = emit.call_args.args[1]
        self.assertFalse(payload["running"])
        self.assertIn("expired", payload["error"])


class SoloistSettingsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.object(main, "SETTINGS_FILE", os.path.join(self.directory, "settings.json")))
        self.logger = self.enterContext(patch.object(main.decky, "logger", new=Mock()))
        self.plugin = main.Plugin()
        self.plugin._settings = {**main.DEFAULT_SETTINGS, "refresh_token": "token"}

    async def test_api_key_is_saved_but_never_returned_or_logged(self):
        result = await self.plugin.set_setting("soloist_api_key", "  new-key  ")
        self.assertTrue(result["ok"])
        self.assertEqual(self.plugin._settings["soloist_api_key"], "new-key")
        self.assertEqual(result["settings"]["soloist_api_key_set"], True)
        self.assertNotIn("soloist_api_key", result["settings"])
        self.assertNotIn("refresh_token", result["settings"])
        self.assertNotIn("new-key", repr(self.logger.method_calls))
        status = await self.plugin.get_status()
        self.assertNotIn("new-key", repr(status))
        self.assertNotIn("new-key", repr(await self.plugin.get_settings()))

    async def test_invalid_api_key_is_rejected(self):
        for value in [None, 42, "two words", "bad\x00key"]:
            with self.subTest(value=value):
                self.assertFalse((await self.plugin.set_setting("soloist_api_key", value))["ok"])
                self.assertEqual(self.plugin._settings["soloist_api_key"], "")


class LocalDeviceTests(unittest.IsolatedAsyncioTestCase):
    """The Deck is offered and activated even when Spotify does not list it."""

    def setUp(self):
        self.plugin = main.Plugin()
        self.plugin._settings = {**main.DEFAULT_SETTINGS, "device_name": "Gamer"}
        self.plugin._process = Mock(poll=Mock(return_value=None))
        self.plugin._ensure_token = AsyncMock(return_value="token")
        self.enterContext(patch.object(main.decky, "logger", new=Mock()))
        self.ctl = self.enterContext(patch.object(main, "_soloist_ctl"))
        self.enterContext(patch.object(main.asyncio, "sleep", new=AsyncMock()))
        self.listed = []
        self.calls = []

        def api(endpoint, token, method="GET", params=None, body=None):
            self.calls.append((endpoint, method, params))
            if endpoint == "me/player/devices":
                return {"devices": list(self.listed)}
            return None

        self.api = self.enterContext(patch.object(main, "_spotify_api_request", side_effect=api))

    async def test_unlisted_deck_is_offered(self):
        self.listed = [{"id": "phone", "name": "Phone"}]
        devices = (await self.plugin.get_devices())["devices"]
        self.assertEqual([d["id"] for d in devices], ["phone", main.LOCAL_DEVICE_ID])
        self.assertEqual(devices[1]["name"], "Gamer")

    async def test_listed_deck_is_not_duplicated(self):
        self.listed = [{"id": "deck", "name": "gamer"}]
        devices = (await self.plugin.get_devices())["devices"]
        self.assertEqual([d["id"] for d in devices], ["deck"])

    async def test_deck_is_not_offered_when_soloist_is_stopped(self):
        self.plugin._process = None
        self.assertEqual((await self.plugin.get_devices())["devices"], [])

    async def test_choosing_the_deck_activates_soloist(self):
        self.ctl.side_effect = lambda command: self.listed.append({"id": "deck", "name": "Gamer"})
        self.assertEqual(await self.plugin.transfer_playback(main.LOCAL_DEVICE_ID), {"ok": True})
        self.ctl.assert_called_once_with("activate")
        self.assertNotIn(("me/player", "PUT", None), self.calls)

    async def test_failed_activation_is_reported(self):
        self.ctl.side_effect = RuntimeError("no daemon")
        result = await self.plugin.transfer_playback(main.LOCAL_DEVICE_ID)
        self.assertFalse(result["ok"])
        self.assertIn("no daemon", result["error"])

    async def test_play_on_the_deck_targets_its_real_id(self):
        self.ctl.side_effect = lambda command: self.listed.append({"id": "deck", "name": "Gamer"})
        self.assertTrue((await self.plugin.control_playback("play", main.LOCAL_DEVICE_ID))["ok"])
        self.assertIn(("me/player/play", "PUT", {"device_id": "deck"}), self.calls)

    async def test_play_tracks_without_active_device_activates_deck_and_retries(self):
        attempts = []

        def api(endpoint, token, method="GET", params=None, body=None):
            if endpoint == "me/player/play":
                attempts.append(params)
                if len(attempts) == 1:
                    raise main.urllib.error.HTTPError(endpoint, 404, "Not Found", {}, None)
                return None
            return {"devices": list(self.listed)}

        self.api.side_effect = api
        self.ctl.side_effect = lambda command: self.listed.append({"id": "deck", "name": "Gamer"})
        result = await self.plugin.play_tracks(context_uri="spotify:playlist:x")
        self.assertEqual(result, {"ok": True})
        self.assertEqual(attempts, [None, {"device_id": "deck"}])


class LoginRecoveryTests(unittest.IsolatedAsyncioTestCase):
    """Soloist started while offline stays logged out until restarted."""

    def setUp(self):
        self.plugin = main.Plugin()
        self.plugin._settings = {**main.DEFAULT_SETTINGS, "device_name": "Gamer"}
        self.plugin._process = Mock(poll=Mock(return_value=None))
        self.enterContext(patch.object(main.decky, "logger", new=Mock()))
        self.enterContext(patch.object(main.asyncio, "sleep", new=AsyncMock()))
        self.enterContext(patch.object(main, "_spotify_api_request",
                                       return_value={"devices": [{"id": "deck", "name": "Gamer"}]}))
        self.ctl = self.enterContext(patch.object(main, "_soloist_ctl"))
        self.restart = self.enterContext(patch.object(
            self.plugin, "_restart_soloist_and_wait_for_login", new=AsyncMock(return_value=True)))

    async def test_logged_out_soloist_is_restarted_and_activated(self):
        self.ctl.side_effect = [RuntimeError("error: not logged in"), None]
        result = await self.plugin._activate_local_device("token")
        self.assertEqual(result, {"ok": True, "device_id": "deck"})
        self.restart.assert_awaited_once()
        self.assertEqual(self.ctl.call_count, 2)

    async def test_failed_relogin_is_reported(self):
        self.ctl.side_effect = RuntimeError("error: not logged in")
        self.restart.return_value = False
        result = await self.plugin._activate_local_device("token")
        self.assertFalse(result["ok"])
        self.assertIn("could not log in", result["error"])
        self.assertEqual(self.ctl.call_count, 1)

    async def test_other_ctl_errors_do_not_restart(self):
        self.ctl.side_effect = RuntimeError("connection refused")
        self.assertFalse((await self.plugin._activate_local_device("token"))["ok"])
        self.restart.assert_not_awaited()

    async def test_restart_waits_for_login_result_in_log(self):
        plugin = main.Plugin()
        plugin.stop_librespot = AsyncMock()
        plugin.start_librespot = AsyncMock(return_value={"ok": True})
        plugin._wait_for_network = AsyncMock(return_value=True)
        with patch.object(main, "_soloist_login_state", side_effect=[None, None, True]):
            self.assertTrue(await plugin._restart_soloist_and_wait_for_login())
        plugin.stop_librespot.assert_awaited_once()
        plugin.start_librespot.assert_awaited_once()
        with patch.object(main, "_soloist_login_state", return_value=False):
            self.assertFalse(await plugin._restart_soloist_and_wait_for_login())


class NetworkWaitTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.object(main.decky, "logger", new=Mock()))
        self.sleep = self.enterContext(patch.object(main.asyncio, "sleep", new=AsyncMock()))

    async def test_boot_start_waits_until_spotify_is_reachable(self):
        plugin = main.Plugin()
        plugin.start_librespot = AsyncMock(return_value={"ok": True})
        with patch.object(main, "_network_ready", side_effect=[False, False, True]) as ready:
            await plugin._start_when_online()
        self.assertEqual(ready.call_count, 3)
        plugin.start_librespot.assert_awaited_once()

    async def test_gives_up_waiting_after_the_limit(self):
        plugin = main.Plugin()
        with patch.object(main, "_network_ready", return_value=False):
            self.assertFalse(await plugin._wait_for_network(max_wait=0))

    def test_network_ready_uses_a_tcp_connection(self):
        with patch.object(main.socket, "create_connection") as connect:
            self.assertTrue(main._network_ready(("example.invalid", 443)))
        with patch.object(main.socket, "create_connection", side_effect=OSError):
            self.assertFalse(main._network_ready(("example.invalid", 443)))


class LoginStateTests(unittest.TestCase):
    def test_reads_login_result_from_log(self):
        with tempfile.TemporaryDirectory() as directory:
            log = os.path.join(directory, "soloist.log")
            self.assertIsNone(main._soloist_login_state(log))
            for text, expected in [
                ("restoring session\n", None),
                ("restoring session\nlogged in as 123\n", True),
                ("restoring session\nlogin failed: make sure the API key is valid\n", False),
            ]:
                with open(log, "w") as f:
                    f.write(text)
                self.assertIs(main._soloist_login_state(log), expected)


class SoloistCtlTests(unittest.TestCase):
    def test_ctl_command_uses_the_daemon_data_dir(self):
        with patch.object(main.subprocess, "run", return_value=Mock(returncode=0)) as run:
            main._soloist_ctl("activate", binary="/bin/soloist", data_dir="/data")
        self.assertEqual(run.call_args.args[0], ["/bin/soloist", "ctl", "activate", "--data-dir", "/data"])


def _archive(members: dict) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


class SoloistDownloadTests(unittest.TestCase):
    def setUp(self):
        self.directory = self.enterContext(tempfile.TemporaryDirectory())
        self.dest = os.path.join(self.directory, "soloist", "soloist")

    def _serve(self, payload: bytes):
        response = io.BytesIO(payload)
        response.__enter__ = lambda self=response: self
        return patch.object(main.urllib.request, "urlopen",
                            return_value=Mock(__enter__=Mock(return_value=response),
                                              __exit__=Mock(return_value=False)))

    def test_installs_only_the_executable(self):
        payload = _archive({"CHANGELOG.md": b"notes", "../evil": b"x", "soloist": b"binary"})
        with self._serve(payload):
            main._download_soloist("https://example.invalid/soloist.tar.gz", self.dest)
        with open(self.dest, "rb") as f:
            self.assertEqual(f.read(), b"binary")
        self.assertTrue(os.access(self.dest, os.X_OK))
        self.assertEqual(os.listdir(os.path.dirname(self.dest)), ["soloist"])
        self.assertFalse(os.path.exists(os.path.join(self.directory, "evil")))

    def test_archive_without_executable_keeps_current_build(self):
        os.makedirs(os.path.dirname(self.dest))
        with open(self.dest, "wb") as f:
            f.write(b"old")
        with self._serve(_archive({"README": b"nothing here"})), self.assertRaises(ValueError):
            main._download_soloist("https://example.invalid/soloist.tar.gz", self.dest)
        with open(self.dest, "rb") as f:
            self.assertEqual(f.read(), b"old")

    def test_oversized_download_is_rejected(self):
        with patch.object(main, "SOLOIST_MAX_DOWNLOAD_BYTES", 10), \
                self._serve(b"x" * (3 * 1024 * 1024)), self.assertRaises(ValueError):
            main._download_soloist("https://example.invalid/soloist.tar.gz", self.dest)
        self.assertFalse(os.path.exists(self.dest))


if __name__ == "__main__":
    unittest.main()
