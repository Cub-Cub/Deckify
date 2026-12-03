import os
import subprocess
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

from test_token_refresh import main


class LibrespotLogTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = self.enterContext(tempfile.TemporaryDirectory())
        self.log_file = os.path.join(self.directory, "logs", "librespot.log")
        self.enterContext(patch.object(main, "LIBRESPOT_LOG_FILE", self.log_file))
        self.enterContext(patch.object(main, "CACHE_DIR", os.path.join(self.directory, "cache")))
        self.enterContext(patch.object(main.os.path, "isfile", return_value=True))
        self.enterContext(patch.object(main.decky, "emit", new=AsyncMock()))
        self.plugin = main.Plugin()
        self.plugin._settings = dict(main.DEFAULT_SETTINGS)
        for name in ("_kill_stale_librespot", "_write_pid", "_start_monitor"):
            self.enterContext(patch.object(self.plugin, name))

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


if __name__ == "__main__":
    unittest.main()
