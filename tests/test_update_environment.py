import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from lts_mcp import update


class UpdateEnvironmentTests(unittest.TestCase):
    def assert_routing(self, *, venv=False, conda=False, conda_owned=False, managed=False,
                       expected_flag, expected_notice=None):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base = root / "base"
            active = root / "venv" if venv else base
            legacy = root / "legacy"
            stdlib = base / "stdlib"
            stdlib.mkdir(parents=True)
            checkout = root / "wheel"
            checkout.mkdir()
            if managed:
                (stdlib / "EXTERNALLY-MANAGED").touch()
            if conda or conda_owned:
                meta = base / "conda-meta"
                meta.mkdir()
                (meta / "history").touch()
                if conda_owned:
                    (meta / "lts-mcp-0.2.0-py_0.json").touch()
            msg = io.StringIO()
            with (patch.object(update.sys, "prefix", str(active)),
                  patch.object(update.sys, "base_prefix", str(base)),
                  patch("sysconfig.get_path", return_value=str(stdlib)),
                  patch.dict(os.environ, {"CONDA_PREFIX": str(legacy)}),
                  patch.object(update.subprocess, "run", return_value=Mock(returncode=0)) as run,
                  redirect_stderr(msg)):
                rc = update.run_self_update(repo_dir=checkout)
            if expected_notice:
                self.assertNotEqual(rc, 0)
                self.assertIn(expected_notice, msg.getvalue())
                run.assert_not_called()
            else:
                self.assertEqual(rc, 0)
                args = [sys.executable, "-m", "pip", "install"]
                if expected_flag:
                    args.append(expected_flag)
                args.extend(["--upgrade", "lts-mcp"])
                run.assert_called_once_with(args, check=False)

    def test_pip_install_in_conda_does_not_use_user_site(self):
        self.assert_routing(conda=True, expected_flag="--no-user")

    def test_conda_owned_package_uses_its_package_manager(self):
        self.assert_routing(conda_owned=True, expected_flag=None, expected_notice="Conda")

    def test_externally_managed_python_never_invokes_pip(self):
        self.assert_routing(managed=True, expected_flag=None, expected_notice="externally managed")

    def test_unrelated_conda_env_variable_does_not_change_base_python(self):
        self.assert_routing(expected_flag="--user")

    def test_venv_on_managed_or_conda_python_updates_inside_venv(self):
        self.assert_routing(venv=True, conda=True, managed=True, expected_flag=None)
