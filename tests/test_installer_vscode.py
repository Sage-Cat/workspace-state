import importlib.util
import json
import stat
from unittest.mock import patch
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('install_vscode', ROOT / 'scripts/install-vscode-extension.py')
installer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(installer)

class VscodeInstallerTests(unittest.TestCase):
    def test_named_profiles_use_the_actual_code_registry(self):
        with tempfile.TemporaryDirectory() as d:
            data = Path(d) / 'Code'
            (data / 'User/profiles/abc123').mkdir(parents=True)
            registry = data / 'User/globalStorage/storage.json'
            registry.parent.mkdir()
            registry.write_text(json.dumps({'userDataProfiles': [
                {'name': 'Research', 'location': {'scheme': 'file', 'path': str(data / 'User/profiles/abc123')}},
                {'name': 'Deleted', 'location': {'scheme': 'file', 'path': str(data / 'User/profiles/deleted')}},
            ]}))
            self.assertEqual(installer.existing_profiles(str(data)), ['Research'])
            with patch.dict(installer.os.environ, {'XDG_CONFIG_HOME': d}):
                self.assertEqual(installer.existing_profiles(None), ['Research'])

    def test_missing_profile_cannot_be_created_during_installation(self):
        with tempfile.TemporaryDirectory() as d, patch.object(installer.subprocess, 'run') as run:
            with self.assertRaises(SystemExit):
                installer.main(['--output', str(Path(d) / 'companion.vsix'),
                                '--user-data-dir', d, '--profile', 'Missing'])
            run.assert_not_called()

    def test_vsix_contains_complete_extension(self):
        with tempfile.TemporaryDirectory() as d:
            out = installer.make_vsix(Path(d) / 'companion.vsix')
            with zipfile.ZipFile(out) as z:
                names = set(z.namelist())
                self.assertEqual(names, {'[Content_Types].xml', 'extension.vsixmanifest', 'extension/package.json', 'extension/extension.js'})
                manifest = json.loads(z.read('extension/package.json'))
                self.assertEqual(manifest['main'], './extension.js')
                self.assertEqual(manifest['extensionKind'], ['ui'])
                self.assertEqual(manifest['activationEvents'], ['onStartupFinished'])
                xml = z.read('extension.vsixmanifest').decode()
                self.assertIn('Id="workspace-state-companion"', xml)
                self.assertIn('Version="0.1.0"', xml)

    def test_package_only_does_not_run_code(self):
        with tempfile.TemporaryDirectory() as d:
            out = installer.make_vsix(Path(d) / 'companion.vsix')
            self.assertTrue(out.exists())

    def test_vsix_from_read_only_source_has_owner_writable_entries(self):
        with tempfile.TemporaryDirectory() as d:
            source = Path(d) / 'vscode-extension'
            source.mkdir()
            files = {
                'package.json': (json.dumps({'publisher': 'example', 'name': 'companion', 'version': '1.0.0'}), 0o444),
                'extension.js': ('// fixture extension\n', 0o555),
                'data.txt': ('fixture data\n', 0o640),
            }
            for name, (content, mode) in files.items():
                path = source / name
                path.write_text(content)
                path.chmod(mode)
            with patch.object(installer, 'EXT', source):
                out = installer.make_vsix(Path(d) / 'fixture.vsix')
            with zipfile.ZipFile(out) as archive:
                for name, (content, mode) in files.items():
                    info = archive.getinfo(f'extension/{name}')
                    self.assertEqual(stat.S_IMODE(info.external_attr >> 16), mode | stat.S_IWUSR)
                    self.assertTrue(stat.S_ISREG(info.external_attr >> 16))
                    self.assertEqual(info.compress_type, zipfile.ZIP_DEFLATED)
                    self.assertEqual(archive.read(info), content.encode())
                    self.assertEqual(stat.S_IMODE((source / name).stat().st_mode), mode)

    def test_install_passes_isolated_directories(self):
        with tempfile.TemporaryDirectory() as d, patch.object(installer.subprocess, 'run') as run:
            output = Path(d) / 'companion.vsix'
            installer.main(['--output', str(output), '--code', '/bin/code-test', '--force',
                            '--user-data-dir', '/tmp/user-data', '--extensions-dir', '/tmp/extensions'])
            run.assert_called_once_with(['/bin/code-test', '--install-extension', str(output), '--force',
                                         '--user-data-dir', '/tmp/user-data', '--extensions-dir', '/tmp/extensions'], check=True, timeout=90)

    def test_package_only_main_does_not_call_code(self):
        with tempfile.TemporaryDirectory() as d, patch.object(installer.subprocess, 'run') as run:
            installer.main(['--package-only', '--output', str(Path(d) / 'x.vsix')])
            run.assert_not_called()

if __name__ == '__main__':
    unittest.main()
