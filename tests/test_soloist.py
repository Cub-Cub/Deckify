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
