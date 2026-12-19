import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("install_vscode", ROOT / "scripts/install-vscode-extension.py")
installer = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(installer)


class ProductProfileTests(unittest.TestCase):
    def test_named_profiles_use_the_selected_editor_registry(self):
        with tempfile.TemporaryDirectory() as temporary:
            for app, name in (("Code", "CodeProfile"), ("VSCodium", "CodiumProfile")):
                root = Path(temporary) / app / "User"
                (root / "profiles" / "profile1").mkdir(parents=True)
                (root / "globalStorage").mkdir()
                (root / "globalStorage" / "storage.json").write_text(json.dumps({
                    "userDataProfiles": [{"name": name, "id": "profile1"}],
                }))
            with patch.dict(installer.os.environ, {"XDG_CONFIG_HOME": temporary}):
                self.assertEqual(installer.existing_profiles(None), ["CodeProfile"])
                self.assertEqual(installer.existing_profiles(None, product="codium"), ["CodiumProfile"])
                with self.assertRaisesRegex(RuntimeError, "user-data-dir"):
                    installer.existing_profiles(None, product="custom")
