"""跨平台兼容性回归：macOS 不应因 Windows 专属代码而崩溃。"""
from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from wxarch import cli, convert, proxy  # noqa: E402


class TestPlatformCompat(unittest.TestCase):
    def test_proxy_unsupported_on_darwin_gives_manual_hint(self):
        with mock.patch.object(proxy.platform, "system", return_value="Darwin"):
            self.assertFalse(proxy.supported())
            self.assertFalse(proxy.get_state()["supported"])
            with self.assertRaises(RuntimeError) as cm:
                proxy.enable_local(8899)
            self.assertIn("127.0.0.1:8899", str(cm.exception))

    def test_macos_browser_discovery(self):
        mac = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
        with mock.patch.object(convert.platform, "system", return_value="Darwin"), \
             mock.patch.object(convert.shutil, "which", return_value=None), \
             mock.patch.object(Path, "exists", new=lambda self: self.as_posix() == mac):
            found = convert._find_browser()
        self.assertEqual(found, mac)

    def test_macos_cert_install_command(self):
        cmd = cli._macos_cert_command(Path("/tmp/ca.cer"), Path("/tmp/ca.der"), Path("/tmp/login.keychain-db"))
        self.assertEqual(cmd[:3], ["security", "add-trusted-cert", "-d"])
        self.assertIn("-r", cmd)
        self.assertIn("trustRoot", cmd)
        self.assertIn("-k", cmd)
        self.assertEqual(cmd[-1], str(Path("/tmp/ca.der")))

    def test_harvest_mem_safe_on_macos(self):
        spec = importlib.util.spec_from_file_location("harvest_mem_compat", ROOT / "tools" / "harvest_mem.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)  # macOS 上模块级不会调用 ctypes.WinDLL
        with mock.patch.object(mod, "IS_WINDOWS", False):
            with mock.patch("sys.stderr", new_callable=__import__("io").StringIO):
                self.assertEqual(mod.main([]), 2)


if __name__ == "__main__":
    unittest.main()
