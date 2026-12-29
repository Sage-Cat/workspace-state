import errno
import json
import tomllib
import os
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from workspace_state import deployment as release


class DeploymentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.locations = release.Locations(self.root / 'home', self.root / 'data', self.root / 'config',
                                          self.root / 'state', self.root / 'prefix', self.root / 'runtime')
        self.source = self.root / 'checkout/component'
        self.source.mkdir(parents=True)
        (self.source / 'bin').mkdir()
        self.tool = self.source / 'bin/tool'
        self.tool.write_text('#!/bin/sh\nprintf first\n')
        self.tool.chmod(0o755)
        (self.source / 'extension.js').write_text("import {BUILD_REVISION} from './buildInfo.js';\n")
        (self.source / 'buildInfo.js').write_text("export const BUILD_REVISION = 'development';\n")
        self.manifest = self.root / 'manifest.toml'
        self.manifest.write_text('''schema_version = 1
[[components]]
name = "tool"
source = "component"
files = ["bin/*", "*.js"]
protocol = 1
capabilities = ["runtime_build"]
stamps = [{path="buildInfo.js", format="esm"}]
install = [{source="bin/*", target="{prefix}/bin/{name}"}, {source=".", target="{data}/extensions/tool"}]
runtime = {destination="org.gnome.Shell", path="/org/sagecat/Tool", interface="org.sagecat.Tool"}
''')

    def stage(self):
        return release.stage(self.manifest, self.source.parent, self.locations)

    def require_version(self, version, minimum='min_version = 19\n'):
        (self.source / 'metadata.json').write_text(json.dumps({'version': version}))
        text = self.manifest.read_text().replace('files = ["bin/*", "*.js"]',
                                                  'files = ["bin/*", "*.js", "metadata.json"]\n' + minimum)
        self.manifest.write_text(text)

    def test_wsctl_stages_a_release(self):
        environment = {**os.environ, 'HOME': str(self.locations.home), 'XDG_DATA_HOME': str(self.locations.data),
                       'XDG_CONFIG_HOME': str(self.locations.config), 'XDG_STATE_HOME': str(self.locations.state),
                       'XDG_RUNTIME_DIR': str(self.locations.runtime)}
        command = [str(Path(__file__).parents[1] / 'bin/wsctl'), 'deployment', '--manifest', str(self.manifest),
                   '--source-root', str(self.source.parent), 'stage']
        result = subprocess.run(command, env=environment, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        answer = json.loads(result.stdout)
        self.assertEqual((answer['components'], answer['installed']), (['tool'], False))
        self.assertTrue((self.locations.releases / answer['revision'] / 'release.json').is_file())

    def test_min_version_refuses_an_older_component(self):
        self.require_version(18)
        with self.assertRaisesRegex(ValueError, 'must be version 19 or newer'):
            self.stage()

    def test_min_version_accepts_a_current_component(self):
        self.require_version(19)
        self.assertIn('components/tool/metadata.json', self.stage()['files'])

    def test_a_component_without_min_version_is_unchanged(self):
        self.require_version(1, minimum='')
        self.assertTrue(self.stage()['revision'])

    def test_min_version_must_be_a_positive_integer(self):
        self.require_version(19, minimum='min_version = "19"\n')
        with self.assertRaisesRegex(ValueError, 'min_version'):
            self.stage()

    def test_doctor_reports_a_stale_hud_and_keeps_the_other_sources(self):
        self.require_version(18)
        hud = self.manifest.read_text().replace('name = "tool"', 'name = "login-hud"')
        other = self.root / 'checkout/other'
        (other / 'bin').mkdir(parents=True)
        (other / 'bin/other').write_text('#!/bin/sh\n')
        self.manifest.write_text(hud + '\n[[components]]\nname = "other"\nsource = "other"\nfiles = ["bin/*"]\n')
        with self.assertRaisesRegex(ValueError, 'login-hud must be version 19'):
            self.stage()
        info = release.doctor(self.manifest, self.source.parent, self.locations, runtime_reader=lambda _: {})
        self.assertIsNone(info['source_error'])
        self.assertIn('login-hud must be version 19', info['stale_components']['login-hud'])
        entries = {entry['component']: entry for entry in info['components']}
        self.assertIsNone(entries['login-hud']['source'])
        self.assertTrue(entries['other']['source']['content_digest'])

    def test_verify_release_rechecks_the_staged_component_version(self):
        self.require_version(19)
        staged = self.stage()
        path = self.locations.releases / staged['revision']
        self.assertEqual(release.verify_release(path)['revision'], staged['revision'])

    def test_unpinned_chrome_workers_have_unique_urls_and_inline_release_identity(self):
        manifest_path = self.source / 'manifest.json'
        manifest_path.write_text(json.dumps({'background': {'service_worker': 'worker.js'}}))
        (self.source / 'worker.js').write_text('const loaded = globalThis.WSCTL_BUILD_REVISION;\n')
        self.manifest.write_text(self.manifest.read_text().replace(
            'files = ["bin/*", "*.js"]',
            'files = ["bin/*", "*.js", "manifest.json"]\n'
            'chrome_worker = {manifest="manifest.json", source="worker.js"}'))
        first = self.stage()
        directory = self.locations.releases / first['revision'] / 'components/tool'
        first_url = json.loads((directory / 'manifest.json').read_text())['background']['service_worker']
        self.assertIn(first['revision'], first_url)
        self.assertEqual((directory / first_url).read_text(),
                         f"globalThis.WSCTL_BUILD_REVISION = {first['revision']!r};\n"
                         + (self.source / 'worker.js').read_text())
        self.assertIn('components/tool/' + first_url, first['files'])
        self.tool.write_text('#!/bin/sh\nprintf newer\n')
        second = self.stage()
        directory = self.locations.releases / second['revision'] / 'components/tool'
        second_manifest = json.loads((directory / 'manifest.json').read_text())
        second_url = second_manifest['background']['service_worker']
        first_manifest = json.loads((self.locations.releases / first['revision'] / 'components/tool/manifest.json').read_text())
        self.assertNotEqual(first_manifest['version'], second_manifest['version'])
        self.assertIn(second['revision'], second_manifest['version_name'])
        self.assertTrue(all(0 <= int(part) <= 65535 for part in second_manifest['version'].split('.')))
        self.assertNotEqual(first_url, second_url)
        self.assertEqual(json.loads(manifest_path.read_text())['background']['service_worker'], 'worker.js')

    def managed_chrome_fixture(self):
        directory = self.source / 'chrome-extension'
        directory.mkdir()
        (directory / 'manifest.json').write_text(json.dumps({'background': {'service_worker': 'worker.js'}}))
        (directory / 'worker.js').write_text('const loaded = globalThis.WSCTL_BUILD_REVISION;\n')
        self.manifest.write_text('''schema_version = 1
[[components]]
name = "workspace-state"
source = "component"
files = ["bin/*", "chrome-extension/*"]
containers = ["{data}/workspace-state/chrome-extension"]
chrome_worker = {manifest="chrome-extension/manifest.json", source="chrome-extension/worker.js"}
install = [{source="chrome-extension/*", target="{data}/workspace-state/chrome-extension/{name}"}]
''')
        return self.locations.data / 'workspace-state/chrome-extension'

    def chrome_preferences(self, directory, profile, revision):
        path = self.locations.config / f'google-chrome/{profile}/Preferences'
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({'extensions': {'settings': {'gnccboicpdhhhpdcogeleiegokieocmn': {
            'path': str(directory),
            'service_worker_registration_info': {'version': release._chrome_worker_version(revision)},
        }}}}))
        return path

    def pinned_chrome_fixture(self):
        directory = self.managed_chrome_fixture()
        pin = 'r-' + 'a' * 24
        sources = {name: release._file_info(path) for name, path in
                   release._source_files(self.source, ['chrome-extension/*']).items()}
        self.manifest.write_text(self.manifest.read_text().replace(
            'source="chrome-extension/worker.js"}',
            f'source="chrome-extension/worker.js", revision="{pin}", sha256="{release._digest(sources)}"}}\n'
            'stamps = [{path="chrome-extension/build-info.json", format="json"}, {path="buildInfo.js", format="esm"}]\n'
            'probes = [{name="chrome", runtime={kind="chrome"}}]'))
        return directory, pin

    def extension_bytes(self, revision):
        directory = self.locations.releases / revision / 'components/workspace-state/chrome-extension'
        return {path.name: path.read_bytes() for path in directory.iterdir()}

    def test_pinned_chrome_companion_is_identical_across_releases_until_its_sources_change(self):
        _, pin = self.pinned_chrome_fixture()
        first = self.stage()['revision']
        self.tool.write_text('newer')
        second = self.stage()
        self.assertNotEqual(first, second['revision'])
        self.assertEqual(release.companion_revision(second), pin)
        self.assertEqual(self.extension_bytes(first), self.extension_bytes(second['revision']))
        self.assertIn(f'service-worker-{pin}.js', self.extension_bytes(first))
        self.assertEqual(json.loads(self.extension_bytes(first)['build-info.json']), {'revision': pin})
        stamped = self.locations.releases / second['revision'] / 'components/workspace-state/buildInfo.js'
        self.assertIn(second['revision'], stamped.read_text())
        (self.source / 'chrome-extension/worker.js').write_text('changed\n')
        with self.assertRaisesRegex(ValueError, 'chrome_worker pin'):
            self.stage()

    def test_install_removes_a_previously_managed_worker_alias_and_keeps_other_files(self):
        directory, pin = self.pinned_chrome_fixture()
        release.install(self.stage()['revision'], self.locations)
        worker = directory / f'service-worker-{pin}.js'
        alias = directory / f'service-worker-{"r-" + "b" * 24}.js'
        alias.symlink_to(os.readlink(worker))
        state_path = self.locations.releases / 'installation.json'
        state = release._load(state_path)
        state['bindings'][str(alias)] = os.readlink(worker)
        release._json(state_path, state)
        unrelated = directory / 'unrelated.js'
        unrelated.write_text('unrelated file')
        self.tool.write_text('second')
        installed = release.install(self.stage()['revision'], self.locations)
        self.assertFalse(alias.is_symlink())
        self.assertNotIn(str(alias), installed['bindings'])
        self.assertEqual(worker.read_bytes(), self.extension_bytes(installed['revision'])[worker.name])
        self.assertEqual(unrelated.read_text(), 'unrelated file')

    def test_chrome_doctor_compares_the_companion_with_its_own_revision(self):
        directory, pin = self.pinned_chrome_fixture()
        release.install(self.stage()['revision'], self.locations)
        self.tool.write_text('second')
        current = self.stage()['revision']
        release.install(current, self.locations)
        prefs = self.chrome_preferences(directory, 'Default', pin)
        before = prefs.read_bytes()
        report = release.doctor(self.manifest, self.source.parent, self.locations,
                                runtime_reader=lambda _: {'build': {'revision': pin}})
        entry = next(item for item in report['components'] if item['component'] == 'workspace-state/chrome')
        self.assertEqual(entry['installed_revision'], pin)
        self.assertFalse(entry['pending_activation'])
        self.assertTrue(report['chrome_registration'][0]['managed'])
        self.assertIsNone(report['chrome_registration'][0]['activation_action'])
        self.assertEqual(prefs.read_bytes(), before)

    def test_roundtrip_stage_install_upgrade_rollback_preserves_custom_config(self):
        target = self.locations.prefix / 'bin/tool'
        target.parent.mkdir(parents=True)
        target.write_text('old local command')
        custom = self.locations.config / 'custom.toml'
        custom.parent.mkdir(parents=True)
        custom.write_text('# custom\nvalue = 7\n')
        first = self.stage()
        self.assertFalse((self.locations.releases / 'current').exists(), 'staging cannot install')
        self.assertEqual(first['revision'], self.stage()['revision'])
        installed = release.install(first['revision'], self.locations)
        self.assertIn('first', target.read_text())
        self.assertEqual(Path(installed['backups'][str(target)]).read_text(), 'old local command')
        self.assertIn(first['revision'], (self.locations.data / 'extensions/tool/buildInfo.js').read_text())
        self.assertIn('development', (self.source / 'buildInfo.js').read_text())
        self.tool.write_text('#!/bin/sh\nprintf second\n')
        second = self.stage()
        self.assertNotEqual(first['revision'], second['revision'])
        release.install(second['revision'], self.locations)
        self.assertIn('second', target.read_text())
        self.assertEqual((self.locations.releases / 'previous').resolve().name, first['revision'])
        release.rollback(self.locations)
        self.assertIn('first', target.read_text())
        self.assertEqual(custom.read_text(), '# custom\nvalue = 7\n')
        self.assertEqual((self.locations.releases / 'current').resolve().name, first['revision'])

    def test_install_and_rollback_preserve_unmanaged_read_only_extension(self):
        original_manifest = self.manifest.read_text()
        self.manifest.write_text(original_manifest.replace(
            ', {source=".", target="{data}/extensions/tool"}', ''))
        first = self.stage()
        release.install(first['revision'], self.locations)
        target = self.locations.data / 'extensions/tool'
        target.mkdir(parents=True)
        payload = target / 'original.js'
        payload.write_text('original extension')
        payload.chmod(0o444)
        target.chmod(0o555)
        original = target.stat()
        self.manifest.write_text(original_manifest)
        second = self.stage()
        installed = release.install(second['revision'], self.locations)
        backup = Path(installed['originals'][str(target)])
        self.assertTrue(target.is_symlink())
        self.assertTrue(os.path.samestat(backup.stat(), original))
        self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o555)
        self.assertEqual(stat.S_IMODE((backup / payload.name).stat().st_mode), 0o444)
        self.assertEqual((backup / payload.name).read_text(), 'original extension')
        release.rollback(self.locations)
        self.assertFalse(target.is_symlink())
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o555)
        self.assertEqual(stat.S_IMODE(payload.stat().st_mode), 0o444)
        self.assertEqual(payload.read_text(), 'original extension')

    def test_read_only_extension_restored_exactly_after_install_failure(self):
        target = self.locations.data / 'extensions/tool'
        target.mkdir(parents=True)
        payload = target / 'original.js'
        payload.write_text('original extension')
        payload.chmod(0o444)
        target.chmod(0o555)
        original = target.stat()
        staged = self.stage()
        original_json = release._json

        def fail_state(path, value):
            if path.name == 'installation.json':
                raise OSError('disk full')
            return original_json(path, value)

        with patch.object(release, '_json', side_effect=fail_state):
            with self.assertRaisesRegex(OSError, 'disk full'):
                release.install(staged['revision'], self.locations)
        self.assertFalse(target.is_symlink())
        self.assertTrue(os.path.samestat(target.stat(), original))
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o555)
        self.assertEqual(stat.S_IMODE(payload.stat().st_mode), 0o444)
        self.assertEqual(payload.read_text(), 'original extension')
        self.assertFalse((self.locations.releases / 'current').exists())

    def test_failed_release_rollback_restores_binding_after_copying_read_only_original(self):
        original_manifest = self.manifest.read_text()
        self.manifest.write_text(original_manifest.replace(
            ', {source=".", target="{data}/extensions/tool"}', ''))
        first = self.stage()
        release.install(first['revision'], self.locations)
        target = self.locations.data / 'extensions/tool'
        target.mkdir(parents=True)
        nested = target / 'nested'
        nested.mkdir()
        payload = nested / 'original.js'
        payload.write_text('original extension')
        payload.chmod(0o444)
        nested.chmod(0o555)
        target.chmod(0o555)
        self.manifest.write_text(original_manifest)
        second = self.stage()
        installed = release.install(second['revision'], self.locations)
        link = os.readlink(target)
        backup = Path(installed['originals'][str(target)])
        original_json = release._json

        def fail_state(path, value):
            if path.name == 'installation.json':
                raise OSError('disk full')
            return original_json(path, value)

        with patch.object(release, '_json', side_effect=fail_state):
            with self.assertRaisesRegex(OSError, 'disk full'):
                release.rollback(self.locations)
        self.assertTrue(target.is_symlink())
        self.assertEqual(os.readlink(target), link)
        self.assertEqual((self.locations.releases / 'current').resolve().name, second['revision'])
        self.assertEqual((self.locations.releases / 'previous').resolve().name, first['revision'])
        self.assertEqual(json.loads((self.locations.releases / 'installation.json').read_text()), installed)
        self.assertEqual((backup / 'nested/original.js').read_text(), 'original extension')
        discarded = list(self.locations.releases.glob('backups/*/discard/*'))
        self.assertEqual(len(discarded), 1)
        for directory in (discarded[0], discarded[0] / 'nested'):
            self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o555)
        self.assertEqual((discarded[0] / 'nested/original.js').read_text(), 'original extension')
        self.assertEqual(stat.S_IMODE((discarded[0] / 'nested/original.js').stat().st_mode), 0o444)

    def test_failed_mode_reset_after_move_is_recorded_and_rolled_back(self):
        target = self.locations.data / 'extensions/tool'
        target.mkdir(parents=True)
        payload = target / 'original.js'
        payload.write_text('original extension')
        payload.chmod(0o444)
        target.chmod(0o555)
        original = target.stat()
        staged = self.stage()
        original_rename = Path.rename
        original_fchmod = os.fchmod
        attempts = []
        mode_changes = []

        def deny_first_rename(path, destination):
            if path == target:
                attempts.append(path)
                if len(attempts) == 1:
                    raise PermissionError(errno.EACCES, 'permission denied')
            return original_rename(path, destination)

        def fail_mode_reset(fd, mode):
            if os.path.samestat(os.fstat(fd), original):
                mode_changes.append(mode)
                if len(mode_changes) == 2:
                    raise OSError('mode reset failed')
            return original_fchmod(fd, mode)

        with (patch.object(Path, 'rename', autospec=True, side_effect=deny_first_rename),
              patch.object(os, 'fchmod', side_effect=fail_mode_reset)):
            with self.assertRaisesRegex(OSError, 'mode reset failed'):
                release.install(staged['revision'], self.locations)
        self.assertEqual(mode_changes, [0o755, 0o555, 0o555])
        self.assertFalse(target.is_symlink())
        self.assertTrue(os.path.samestat(target.stat(), original))
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o555)
        self.assertEqual(stat.S_IMODE(payload.stat().st_mode), 0o444)
        self.assertEqual(payload.read_text(), 'original extension')
        self.assertFalse((self.locations.releases / 'current').exists())

    def test_read_only_directory_mode_restored_when_retry_fails(self):
        source = self.root / 'source' / 'extension'
        source.mkdir(parents=True)
        source.chmod(0o555)
        target = self.root / 'destination' / 'backup'
        target.parent.mkdir()
        modes = []

        def fail_rename(path, destination):
            self.assertEqual(path, source)
            self.assertEqual(destination, target)
            modes.append(stat.S_IMODE(path.stat().st_mode))
            raise PermissionError(errno.EACCES, 'permission denied')

        with patch.object(Path, 'rename', autospec=True, side_effect=fail_rename):
            with self.assertRaises(PermissionError):
                release._rename_preserving_mode(source, target)
        self.assertEqual(modes, [0o555, 0o755])
        self.assertEqual(stat.S_IMODE(source.stat().st_mode), 0o555)
        self.assertFalse(target.exists())

    def test_move_refusal_never_changes_directory_through_symlink(self):
        original = self.root / 'extension'
        original.mkdir()
        original.chmod(0o555)
        source = self.root / 'source' / 'link'
        source.parent.mkdir()
        source.symlink_to(original, target_is_directory=True)
        target = self.root / 'destination' / 'backup'
        target.parent.mkdir()
        with patch.object(Path, 'rename', side_effect=PermissionError(errno.EACCES, 'permission denied')) as rename:
            with self.assertRaises(PermissionError):
                release._rename_preserving_mode(source, target)
        rename.assert_called_once()
        self.assertTrue(source.is_symlink())
        self.assertEqual(stat.S_IMODE(original.stat().st_mode), 0o555)

    def test_install_refuses_user_replacement_of_owned_link(self):
        first = self.stage()
        release.install(first['revision'], self.locations)
        target = self.locations.prefix / 'bin/tool'
        target.unlink()
        target.write_text('my replacement')
        with self.assertRaisesRegex(ValueError, 'changed; preserved'):
            release.install(first['revision'], self.locations)
        self.assertEqual(target.read_text(), 'my replacement')

    def unit_fixture(self):
        (self.source / 'systemd').mkdir()
        (self.source / 'systemd/tool.service').write_text('[Service]\nExecStart=/bin/true\n')
        (self.source / 'systemd/tool.timer').write_text('[Timer]\nOnBootSec=1min\n')
        self.manifest.write_text(self.manifest.read_text().replace('files = [', 'files = ["systemd/*", ')
                                 .replace('install = [', 'install = [{source="systemd/*", target="{config}/systemd/user/{name}"}, '))
        return [self.locations.config / 'systemd/user' / name for name in ('tool.service', 'tool.timer')]

    @staticmethod
    def mask_unit(path):
        path.unlink()
        path.symlink_to('/dev/null')

    def test_recorded_user_unit_masks_survive_upgrade_and_rollback_and_are_reported(self):
        units = self.unit_fixture()
        first = self.stage()
        initial = release.install(first['revision'], self.locations, activation='applied')
        expected = {str(path): initial['bindings'][str(path)] for path in units}
        for path in units:
            self.mask_unit(path)
        inodes = [path.lstat().st_ino for path in units]
        info = release.doctor(self.manifest, self.source.parent, self.locations, runtime_reader=lambda _: {})
        self.assertEqual(info['preserved_unit_masks'], expected)
        self.assertEqual(info['changed_installed_paths'], [])
        self.assertTrue(info['applied_receipt_matches_installation'])
        self.assertIn('user unit masks preserved: tool.service, tool.timer', release.summarize(info)[0])

        self.tool.write_text('next release')
        second = self.stage()
        upgraded = release.install(second['revision'], self.locations, activation='applied')
        self.assertEqual(upgraded['preserved_unit_masks'], expected)
        self.assertEqual({str(path): upgraded['bindings'][str(path)] for path in units}, expected)
        rolled = release.rollback(self.locations)
        self.assertEqual(rolled['preserved_unit_masks'], expected)
        self.assertEqual([os.readlink(path) for path in units], ['/dev/null', '/dev/null'])
        self.assertEqual([path.lstat().st_ino for path in units], inodes)

        # An explicit unmask plus the recorded canonical link restores management.
        for path in units:
            path.unlink()
            path.symlink_to(expected[str(path)])
        info = release.doctor(self.manifest, self.source.parent, self.locations, runtime_reader=lambda _: {})
        self.assertEqual(info['preserved_unit_masks'], {})
        self.assertEqual(info['changed_installed_paths'], [])
        repaired = release.install(first['revision'], self.locations, activation='applied')
        self.assertEqual(repaired['preserved_unit_masks'], {})

    def test_removed_unit_mask_is_preserved_and_reintroduced_by_rollback(self):
        service, timer = self.unit_fixture()
        first = self.stage()
        initial = release.install(first['revision'], self.locations, activation='applied')
        expected = initial['bindings'][str(service)]
        self.mask_unit(service)
        inode = service.lstat().st_ino
        (self.source / 'systemd/tool.service').unlink()
        second = self.stage()
        newer = release.install(second['revision'], self.locations, activation='applied')
        self.assertNotIn(str(service), newer['bindings'])
        self.assertEqual(newer['preserved_unit_masks'], {str(service): expected})
        self.assertTrue(timer.is_symlink())
        info = release.doctor(self.manifest, self.source.parent, self.locations, runtime_reader=lambda _: {})
        self.assertEqual(info['preserved_unit_masks'], {str(service): expected})
        self.assertEqual(info['changed_installed_paths'], [])
        self.assertTrue(info['applied_receipt_matches_installation'])
        rolled = release.rollback(self.locations)
        self.assertEqual(rolled['bindings'][str(service)], expected)
        self.assertEqual(rolled['preserved_unit_masks'], {str(service): expected})
        self.assertEqual(os.readlink(service), '/dev/null')
        self.assertEqual(service.lstat().st_ino, inode)

    def test_only_a_literal_mask_of_a_direct_previously_managed_unit_is_accepted(self):
        service, timer = self.unit_fixture()
        first = self.stage()
        service.parent.mkdir(parents=True)
        service.symlink_to('/dev/null')
        with self.assertRaisesRegex(ValueError, 'unrecorded user unit mask; preserved'):
            release.install(first['revision'], self.locations)
        self.assertEqual(os.readlink(service), '/dev/null')
        service.unlink()
        release.install(first['revision'], self.locations)
        service.unlink()
        service.symlink_to('/dev/./null')
        with self.assertRaisesRegex(ValueError, 'installed path changed; preserved'):
            release.install(first['revision'], self.locations)
        self.assertEqual(os.readlink(service), '/dev/./null')
        service.unlink()
        service.symlink_to('/dev/null')
        target = self.locations.prefix / 'bin/tool'
        self.mask_unit(target)
        with self.assertRaisesRegex(ValueError, 'installed path changed; preserved'):
            release.install(first['revision'], self.locations)
        info = release.doctor(self.manifest, self.source.parent, self.locations, runtime_reader=lambda _: {})
        self.assertEqual(info['changed_installed_paths'], [str(target)])
        self.assertEqual(set(info['preserved_unit_masks']), {str(service)})
        self.assertTrue(timer.is_symlink())

    def test_applied_receipt_can_repair_metadata_with_a_preserved_unit_mask(self):
        self.scheduling_fixture()
        service, _timer = self.unit_fixture()
        staged = self.stage()
        release.schedule(staged['revision'], self.locations)
        release.apply_pending(self.locations, blocker_reader=lambda _: [])
        self.mask_unit(service)
        path = self.locations.releases / 'installation.json'
        state = json.loads(path.read_text())
        state['activation'] = 'pending'
        release._json(path, state)
        with patch.object(release, 'install') as install, patch.object(release, '_reload_user_manager') as reload_manager:
            release.apply_pending(self.locations, blocker_reader=lambda _: ['live desktop'], reload_manager=True)
        install.assert_not_called()
        reload_manager.assert_not_called()
        self.assertEqual(json.loads(path.read_text())['activation'], 'applied')
        info = release.doctor(self.manifest, self.source.parent, self.locations, runtime_reader=lambda _: {})
        self.assertTrue(info['applied_receipt_matches_installation'])
        self.assertEqual(info['preserved_unit_masks'], {str(service): state['bindings'][str(service)]})
        self.assertEqual(os.readlink(service), '/dev/null')

    def test_install_failure_rolls_back_prior_links_and_pointer(self):
        first = self.stage()
        release.install(first['revision'], self.locations)
        self.tool.write_text('#!/bin/sh\nprintf second\n')
        second = self.stage()
        original = release._json
        def fail_state(path, value):
            if path.name == 'installation.json':
                raise OSError('disk full')
            return original(path, value)
        with patch.object(release, '_json', side_effect=fail_state):
            with self.assertRaisesRegex(OSError, 'disk full'):
                release.install(second['revision'], self.locations)
        self.assertIn('first', (self.locations.prefix / 'bin/tool').read_text())
        self.assertEqual((self.locations.releases / 'current').resolve().name, first['revision'])

    def test_stage_rejects_source_change_and_symlinks(self):
        original = release.shutil.copyfile
        def changed(source, target):
            result = original(source, target)
            if Path(source) == self.tool:
                self.tool.write_text('changed concurrently')
            return result
        with patch.object(release.shutil, 'copyfile', side_effect=changed):
            with self.assertRaisesRegex(ValueError, 'changed while staging'):
                self.stage()
        self.assertFalse(list(self.locations.releases.glob('r-*')))
        self.tool.unlink()
        self.tool.symlink_to('/etc/passwd')
        with self.assertRaisesRegex(ValueError, 'source symlink'):
            self.stage()

    def test_runtime_build_and_unknown_identity_are_not_inferred_from_install(self):
        first = self.stage()
        release.install(first['revision'], self.locations)
        (self.locations.runtime / 'workspace-state').mkdir(parents=True)
        (self.locations.runtime / 'workspace-state/login-hud-status.json').write_text(json.dumps({'operation_context': {'operation_id': 'exact'}}))
        checkpoint = self.locations.data / 'workspace-state/snapshots/current.json'
        checkpoint.parent.mkdir(parents=True)
        checkpoint.write_text('damaged')  # The older commands left it; nothing but the migration reads it.
        reader = lambda spec: {'build': {'revision': 'development'}, 'capabilities': []}
        unknown = release.doctor(self.manifest, self.source.parent, self.locations, runtime_reader=reader)
        self.assertTrue(unknown['components'][0]['pending_activation'])
        self.assertIsNone(unknown['components'][0]['running_revision'])
        self.assertEqual(unknown['components'][0]['missing_capabilities'], ['runtime_build'])
        self.assertEqual(unknown['operation_context'], {'operation_id': 'exact'})
        self.assertEqual(unknown['diagnostic_errors'], {})
        reader = lambda spec: {'build': {'revision': first['revision']}, 'capabilities': ['runtime_build']}
        known = release.doctor(self.manifest, self.source.parent, self.locations, runtime_reader=reader)
        self.assertFalse(known['components'][0]['pending_activation'])
        self.assertEqual(known['components'][0]['missing_capabilities'], [])

    def test_release_tampering_is_detected_before_install(self):
        staged = self.stage()
        file = self.locations.releases / staged['revision'] / 'components/tool/bin/tool'
        file.chmod(0o755)
        file.write_text('tampered')
        with self.assertRaisesRegex(ValueError, 'content changed'):
            release.install(staged['revision'], self.locations)
        self.assertFalse((self.locations.releases / 'current').exists())

    def test_private_profiles_and_node_modules_are_not_staged(self):
        for name in ('profiles', 'node_modules', '.git', 'logs'):
            directory = self.source / name
            directory.mkdir()
            (directory / 'private.js').write_text('secret')
        self.manifest.write_text(self.manifest.read_text().replace('"*.js"', '"**/*.js"'))
        staged = self.stage()
        self.assertFalse(any('private.js' in path for path in staged['files']))

    def test_development_mode_is_explicit_and_does_not_claim_release_identity(self):
        staged = self.stage()
        release.install(staged['revision'], self.locations, development=True)
        target = self.locations.prefix / 'bin/tool'
        self.assertEqual(target.resolve(), self.tool)
        self.tool.write_text('changed in checkout')
        self.assertEqual(target.read_text(), 'changed in checkout')
        info = release.doctor(self.manifest, self.source.parent, self.locations, runtime_reader=lambda _: {})
        self.assertEqual(info['mode'], 'development')
        self.assertIsNone(info['components'][0]['installed_revision'])

    def test_inventory_migration_preserves_comments_custom_fields_and_is_idempotent(self):
        path = self.root / 'inventory.toml'
        original = '''# user heading
schema_version = 1
[[sources]]
id = "input-source-popup-guard"
kind = "gnome-extension"
ownership = "first-party"
uuid = "input-source-popup-guard@sagecat.local" # keep this comment
source_ref = "~/.local/share/gnome-shell/extensions/input-source-popup-guard@sagecat.local" # keep path comment
custom = "leave me"
[[sources]]
id = "mine"
uuid = "input-source-popup-guard@sagecat.local"
'''
        path.write_text(original)
        self.assertTrue(release.migrate_inventory(path))
        self.assertFalse(release.migrate_inventory(path))
        self.assertEqual(path.read_text(), original.replace('input-source-popup-guard@sagecat.local" #', 'input-source-popup-guard-v2@sagecat.local" #'))
        self.assertEqual(path.with_name(path.name + '.before-input-guard-v2').read_text(), original)

    OLDER_SOURCES = """# my heading
schema_version = 1

[[sources]]
id = "coordinator" # mine
label = "My words"
kind = "systemd"
unit = "wsctl-gnome-session.service"
ownership = "first-party"
source_ref = "~/custom/path"
# a note between the entries

[[sources]]
id = "startup"
kind = "systemd"
unit = "wsctl-login-finalize.service"
expected = "on-demand"
ownership = "first-party"
source_ref = "x"

[[sources]]
id = "workspace-checkpoint"
kind = "systemd"
unit = "wsctl-checkpoint.service"
ownership = "first-party"
source_ref = "x"

[[sources]]
id = "other"
kind = "systemd"
unit = "other.service"
ownership = "first-party"
source_ref = "~/other" # kept
"""

    def test_inventory_migration_names_the_lifecycle_units_and_keeps_everything_else(self):
        path = self.root / 'inventory.toml'
        path.write_text(self.OLDER_SOURCES)
        path.chmod(0o600)
        self.assertTrue(release.migrate_inventory(path))
        migrated = path.read_text()
        self.assertTrue(migrated.startswith('# my heading\nschema_version = 1\n\n[[sources]]\n'))
        self.assertIn('# a note between the entries\n', migrated)
        self.assertTrue(migrated.endswith(self.OLDER_SOURCES[self.OLDER_SOURCES.index('[[sources]]\nid = "other"'):]))
        sources = tomllib.loads(migrated)['sources']
        self.assertEqual([(entry['id'], entry['unit']) for entry in sources], [
            ('workspace-final-save', 'wsctl-lifecycle-shutdown.service'),
            ('workspace-restore', 'wsctl-lifecycle-restore.service'),
            ('workspace-save', 'wsctl-lifecycle-checkpoint.service'), ('other', 'other.service')])
        self.assertEqual({entry.get('expected') for entry in sources[:3]}, {'on-demand'})
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(path.with_name(path.name + '.before-lifecycle-sources').read_text(), self.OLDER_SOURCES)
        self.assertFalse(release.migrate_inventory(path))
        self.assertEqual(path.read_text(), migrated)

    def test_your_own_fields_of_an_older_entry_stay(self):
        own = 'interval = 60\nhosts = [\n  "desk",\n]\n'
        migrated = release._with_lifecycle_sources(self.OLDER_SOURCES.replace(
            'unit = "wsctl-checkpoint.service"\n', 'unit = "wsctl-checkpoint.service"\n' + own))
        entry = tomllib.loads(migrated)['sources'][2]
        self.assertEqual(('workspace-save', 60, ['desk']), (entry['id'], entry['interval'], entry['hosts']))

    def test_an_older_entry_goes_when_its_successor_is_already_listed(self):
        # The previous release lists its checkpoint again after a rollback.
        migrated = release._with_lifecycle_sources(self.OLDER_SOURCES)
        older = self.OLDER_SOURCES[self.OLDER_SOURCES.index('[[sources]]\nid = "workspace-checkpoint"'):
                                   self.OLDER_SOURCES.index('[[sources]]\nid = "other"')]
        again = release._with_lifecycle_sources(migrated + '\n' + older)
        self.assertEqual(tomllib.loads(again), tomllib.loads(migrated))

    def test_a_custom_entry_and_an_empty_inventory_stay_as_they_are(self):
        custom = ('[[sources]]\nid = "mine"\nkind = "systemd"\nunit = "wsctl-checkpoint.service"\n'
                  'ownership = "third-party"\nsource_ref = "x"\n')
        self.assertEqual(release._with_lifecycle_sources(custom), custom)
        self.assertEqual(release._with_lifecycle_sources(''), '')

    def test_the_release_path_applies_both_inventory_migrations(self):
        self.scheduling_fixture()
        inventory = self.locations.config / 'workspace-state/alerts.d/owned-systems.toml'
        inventory.parent.mkdir(parents=True)
        original = ('[[sources]]\nid = "input-source-popup-guard"\nkind = "gnome-extension"\nownership = "first-party"\n'
                    'uuid = "input-source-popup-guard@sagecat.local"\n[[sources]]\nid = "s"\nkind = "systemd"\n'
                    'unit = "wsctl-login-finalize.service"\nownership = "first-party"\nsource_ref = "x"\n')
        inventory.write_text(original)
        (self.source / 'config').mkdir()
        (self.source / 'config/owned-systems.toml').write_text(original)
        self.manifest.write_text(self.manifest.read_text().replace('"scripts/*"]', '"scripts/*", "config/*.toml"]'))
        release.install(self.stage()['revision'], self.locations)
        sources = tomllib.loads(inventory.read_text())['sources']
        self.assertIn('input-source-popup-guard-v2@sagecat.local', {entry.get('uuid') for entry in sources})
        self.assertIn('wsctl-lifecycle-restore.service', {entry.get('unit') for entry in sources})

    def test_both_inventory_backups_hold_the_original_when_both_migrations_apply(self):
        path = self.root / 'inventory.toml'
        original = ('[[sources]]\nid = "input-source-popup-guard"\nkind = "gnome-extension"\nownership = "first-party"\n'
                    'uuid = "input-source-popup-guard@sagecat.local"\n[[sources]]\nid = "s"\nkind = "systemd"\n'
                    'unit = "wsctl-login-finalize.service"\nownership = "first-party"\nsource_ref = "x"\n')
        path.write_text(original)
        self.assertTrue(release.migrate_inventory(path))
        for suffix in ('.before-input-guard-v2', '.before-lifecycle-sources'):
            self.assertEqual(path.with_name(path.name + suffix).read_text(), original)
        self.assertIn('wsctl-lifecycle-restore.service', path.read_text())

    def test_the_shipped_inventory_already_names_the_lifecycle_units(self):
        shipped = (Path(__file__).resolve().parents[1] / 'config/owned-systems.toml').read_text()
        self.assertEqual(release._with_lifecycle_sources(shipped), shipped)
        self.assertEqual(release._with_lifecycle_sources(self.OLDER_SOURCES).count('expected = "on-demand"'),
                         len(tomllib.loads(shipped)['sources']) and 3)

    def test_inventory_migration_repairs_partial_migration_and_preserves_custom_paths(self):
        old_path = '~/.local/share/gnome-shell/extensions/input-source-popup-guard@sagecat.local'
        new_path = '~/.local/share/gnome-shell/extensions/input-source-popup-guard-v2@sagecat.local'
        for uuid in ('input-source-popup-guard@sagecat.local', 'input-source-popup-guard-v2@sagecat.local'):
            for source_ref in (old_path, '/custom/input-source-popup-guard@sagecat.local'):
                with self.subTest(uuid=uuid, source_ref=source_ref):
                    original = ("[[sources]]\nid = 'input-source-popup-guard'\n"
                                "kind = 'gnome-extension'\nownership = 'first-party'\n"
                                f"uuid = '{uuid}' # identity\nsource_ref = '{source_ref}' # location\n"
                                "custom = 'preserved'\n")
                    expected = original.replace(f"uuid = '{uuid}'", "uuid = 'input-source-popup-guard-v2@sagecat.local'")
                    if source_ref == old_path:
                        expected = expected.replace(old_path, new_path)
                    updated = release._migrated_inventory(original)
                    self.assertEqual(updated, expected)
                    self.assertEqual(release._migrated_inventory(updated), updated)
        unrelated = ("[[sources]]\nid = 'mine'\nkind = 'gnome-extension'\n"
                     "ownership = 'first-party'\nuuid = 'input-source-popup-guard-v2@sagecat.local'\n"
                     f"source_ref = '{old_path}'\n")
        self.assertEqual(release._migrated_inventory(unrelated), unrelated)

    def test_real_manifest_never_installs_cleaner_and_host_policy_is_opt_in(self):
        manifest = release.load_manifest(Path(__file__).resolve().parents[1] / 'config/desktop-release.toml')
        components = {item['name']: item for item in manifest['components']}
        self.assertEqual(components['codex-cache-cleaner']['install'], [])
        self.assertEqual(components['host-integration']['profile'], 'host')
        self.assertEqual(components['lg-edge-warp']['profile'], 'host')
        self.assertNotIn('50-nvidia-kms-compat.conf', str(components['host-integration']['install']))

    def test_real_manifest_chrome_pin_matches_the_extension_sources(self):
        repository = Path(__file__).resolve().parents[1]
        manifest = release.load_manifest(repository / 'config/desktop-release.toml')
        component = next(item for item in manifest['components'] if item['name'] == 'workspace-state')
        records, _ = release._inventory({'components': [{**component, 'source': str(repository)}]}, repository)
        release._check_chrome_pin(component, records['workspace-state']['files'])

    def test_runtime_query_is_only_scoped_get_state(self):
        response = type('Response', (), {'returncode': 0, 'stdout': '(\'{"build":{"revision":"x"}}\',)', 'stderr': ''})()
        with patch.object(release.subprocess, 'run', return_value=response) as run:
            result = release._runtime_state({'destination': 'org.gnome.Shell', 'path': '/org/sagecat/Tool', 'interface': 'org.sagecat.Tool'})
        self.assertEqual(result['build']['revision'], 'x')
        self.assertEqual(run.call_args.args[0][-1], 'org.sagecat.Tool.GetState')
        self.assertGreater(run.call_args.kwargs['timeout'], 0)
        self.assertLessEqual(run.call_args.kwargs['timeout'], 2)

    def test_generated_launcher_render_and_missing_asset_are_validated(self):
        (self.source / 'worker.py').write_text("print('isolated worker')\n")
        (self.source / 'host.in').write_text('{"path":"@PREFIX@/bin/tool"}')
        self.manifest.write_text(self.manifest.read_text().replace('"*.js"]', '"*.js", "worker.py", "host.in"]') +
            '\nlaunchers = [{path="bin/worker", python="worker.py"}]\n' +
            'renders = [{source="host.in", target="host.json", replacements={"@PREFIX@"="{prefix}"}}]\n')
        staged = self.stage()
        directory = self.locations.releases / staged['revision'] / 'components/tool'
        self.assertTrue(os.access(directory / 'bin/worker', os.X_OK))
        self.assertEqual(json.loads((directory / 'host.json').read_text())['path'], str(self.locations.prefix / 'bin/tool'))
        self.manifest.write_text(self.manifest.read_text().replace('source="bin/*"', 'source="missing"'))
        broken = self.stage()
        with self.assertRaisesRegex(ValueError, 'asset missing'):
            release.install(broken['revision'], self.locations)
        self.assertFalse((self.locations.releases / 'current').exists())

    def test_doctor_reports_missing_source_and_damaged_installed_code(self):
        staged = self.stage()
        release.install(staged['revision'], self.locations)
        file = self.locations.releases / staged['revision'] / 'components/tool/bin/tool'
        file.chmod(0o755)
        file.write_text('tampered')
        result = release.doctor(self.manifest, self.root / 'absent', self.locations, runtime_reader=lambda _: {})
        self.assertIn('missing required', result['source_error'])
        self.assertIn('content changed', result['installed_integrity_error'])
        self.assertIsNone(result['components'][0]['installed_revision'])

    def test_rollback_restores_original_file_for_newly_removed_owned_path(self):
        first = self.stage()
        release.install(first['revision'], self.locations)
        custom = self.locations.prefix / 'bin/extra'
        custom.write_text('user original')
        (self.source / 'bin/extra').write_text('new managed tool')
        second = self.stage()
        release.install(second['revision'], self.locations)
        self.assertEqual(custom.read_text(), 'new managed tool')
        release.rollback(self.locations)
        self.assertFalse(custom.is_symlink())
        self.assertEqual(custom.read_text(), 'user original')

    def test_an_older_copy_of_wsctl_does_not_come_back_with_a_removed_command(self):
        name = 'wsctl-old-command'
        command = self.locations.prefix / 'bin' / name
        command.parent.mkdir(parents=True)
        command.symlink_to('/an/older/checkout/bin/' + name)
        (self.source / 'bin' / name).write_text('managed command')
        first = self.stage()
        initial = release.install(first['revision'], self.locations)
        self.assertIn(str(command), initial['originals'])
        (self.source / 'bin' / name).unlink()
        second = self.stage()
        newer = release.install(second['revision'], self.locations)
        self.assertFalse(command.is_symlink() or command.exists())
        self.assertNotIn(str(command), newer['bindings'])
        rolled = release.rollback(self.locations)
        self.assertEqual(command.read_text(), 'managed command')
        self.assertEqual(rolled['originals'], initial['originals'])

    def test_real_container_replaces_only_alias_and_keeps_checkout_unchanged(self):
        original = self.tool.read_text()
        container = self.locations.data / 'stable-unpacked'
        container.parent.mkdir(parents=True)
        container.symlink_to(self.source / 'bin', target_is_directory=True)
        self.manifest.write_text(self.manifest.read_text().replace('install = [', 'containers = ["{data}/stable-unpacked"]\ninstall = [{source="bin/*", target="{data}/stable-unpacked/{name}"}, '))
        staged = self.stage()
        release.install(staged['revision'], self.locations)
        self.assertTrue(container.is_dir())
        self.assertFalse(container.is_symlink())
        self.assertTrue((container / 'tool').is_symlink())
        self.assertEqual(self.tool.read_text(), original)
        self.assertFalse(self.tool.is_symlink())

    def test_coordinator_receipt_requires_private_file_exact_boot_and_process_start(self):
        # Only the coordinator of an older release writes this receipt.
        path = self.locations.runtime / 'workspace-state/coordinator-build.json'
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({'schema_version': 1, 'boot_id': 'this-boot', 'pid': 4242, 'start_tick': '123',
                                    'login_key': 'generation-one', 'build': {'revision': 'loaded-coordinator'}}))
        path.chmod(0o600)
        with patch.object(release, '_boot_id', return_value='this-boot'), patch.object(release, '_process_start', return_value='123'):
            self.assertEqual(release._coordinator_state(path)['build']['revision'], 'loaded-coordinator')
            with patch.object(release, '_process_start', return_value='456'):
                self.assertIn('expired', release._coordinator_state(path)['unavailable'])
            with patch.object(release, '_boot_id', return_value='other-boot'):
                self.assertIn('expired', release._coordinator_state(path)['unavailable'])
            path.chmod(0o644)
            self.assertIn('private', release._coordinator_state(path)['unavailable'])

    def test_companion_endpoint_scan_shares_absolute_budget(self):
        from workspace_state import browser
        now = [0.0]
        def request(path, action, *, timeout):
            now[0] += min(.6, timeout)
            return {'build': {'revision': 'one'}}
        with patch.object(release.time, 'monotonic', side_effect=lambda: now[0]), patch.object(browser, '_host_paths', return_value=[Path(f'endpoint-{i}') for i in range(20)]), patch.object(browser, '_request_path', side_effect=request) as probe:
            result = release._runtime_state({'kind': 'chrome', '_deadline': 8})
        self.assertLessEqual(now[0], 2)
        self.assertLess(probe.call_count, 20)
        self.assertIn('deadline', result['unavailable'])
        self.assertNotIn('build', result)

    def test_vscode_runtime_ignores_refused_socket_beside_real_live_peer(self):
        from workspace_state import vscode
        root = self.locations.runtime / 'workspace-state/vscode'
        root.parent.mkdir(parents=True, mode=0o700)
        root.mkdir(mode=0o700)
        stale = root / ('a' * 32 + '.sock')
        live = root / ('b' * 32 + '.sock')
        with socket.socket(socket.AF_UNIX) as closed:
            closed.bind(str(stale))
            stale.chmod(0o600)
        spec = {'kind': 'vscode', 'runtime_directory': str(root.parent)}
        with patch.object(vscode, 'runtime_root', return_value=root):
            self.assertIn('unavailable', release._runtime_state(spec))
            with socket.socket(socket.AF_UNIX) as server:
                server.bind(str(live))
                live.chmod(0o600)
                server.listen()
                server.settimeout(2)
                requests = []

                def serve_state():
                    with server.accept()[0] as connection:
                        with connection.makefile('rb') as stream:
                            requests.append(json.loads(stream.readline()))
                        reply = {'ok': True, 'result': {'instance': live.stem, 'pid': os.getpid(),
                            'version': 1, 'build': {'revision': 'loaded-editor'},
                            'capabilities': ['runtime_build']}}
                        connection.sendall((json.dumps(reply) + '\n').encode())

                worker = threading.Thread(target=serve_state)
                worker.start()
                try:
                    result = release._runtime_state(spec)
                finally:
                    worker.join(timeout=3)
                self.assertFalse(worker.is_alive())
                self.assertEqual(requests, [{'version': 1, 'method': 'state'}])
                self.assertEqual(result['build']['revision'], 'loaded-editor')
                self.assertEqual(result['instances'], 1)
                self.assertNotIn('unavailable', result)
        self.assertTrue(stale.is_socket())  # diagnostics must not remove endpoints

    def test_vscode_runtime_skips_vanished_endpoints_but_keeps_real_errors_and_mixed_builds(self):
        from workspace_state import vscode
        root = self.locations.runtime / 'workspace-state/vscode'
        root.mkdir(parents=True)
        for name in ('a', 'b', 'c'):
            (root / (name * 32 + '.sock')).touch()
        spec = {'kind': 'vscode', 'runtime_directory': str(root.parent)}
        one = {'build': {'revision': 'one'}, 'version': 1}
        two = {'build': {'revision': 'two'}, 'version': 1}
        vanished = FileNotFoundError(errno.ENOENT, 'vanished endpoint')
        with patch.object(vscode, '_request', side_effect=[vanished, one, two]):
            result = release._runtime_state(spec)
        self.assertTrue(result['mixed_builds'])
        self.assertEqual(result['instances'], 2)
        self.assertIsNone(result['build']['revision'])
        denied = PermissionError(errno.EACCES, 'unsafe endpoint')
        with patch.object(vscode, '_request', side_effect=[vanished, one, denied]):
            result = release._runtime_state(spec)
        self.assertIn('unsafe endpoint', result['unavailable'])
        self.assertEqual(result['instances'], 1)
        self.assertNotIn('build', result)

    def test_doctor_flags_checkout_registered_chrome_for_reregistration(self):
        prefs = self.locations.config / 'google-chrome/Default/Preferences'
        prefs.parent.mkdir(parents=True)
        prefs.write_text(json.dumps({'extensions': {'settings': {'gnccboicpdhhhpdcogeleiegokieocmn': {'path': str(self.source)}}}}))
        result = release._chrome_registration(self.locations)
        self.assertFalse(result[0]['managed'])
        self.assertIn('Re-register', result[0]['activation_action'])
        self.assertIn('cannot activate', result[0]['activation_action'])

    def test_old_python_gets_explicit_prerequisite_error_before_imports(self):
        import runpy
        import sys
        script = Path(__file__).resolve().parents[1] / 'scripts/desktop-release'
        with patch.object(sys, 'version_info', (3, 10)):
            with self.assertRaisesRegex(SystemExit, 'Python 3.11'):
                runpy.run_path(str(script), run_name='__main__')

    def scheduling_fixture(self):
        (self.source / 'scripts').mkdir(exist_ok=True)
        (self.source / 'scripts/desktop-release').write_text('#!/usr/bin/python3\n# isolated fixture\n')
        self.manifest.write_text(self.manifest.read_text().replace('name = "tool"', 'name = "workspace-state"').replace('"*.js"]', '"*.js", "scripts/*"]'))

    def test_schedule_is_deferred_and_reapplies_on_same_boot_next_login(self):
        self.scheduling_fixture()
        first = self.stage()
        release.install(first['revision'], self.locations)
        self.tool.write_text('second release')
        second = self.stage()
        with patch.object(release.subprocess, 'run') as commands:
            pending = release.schedule(second['revision'], self.locations)
        commands.assert_not_called()
        self.assertEqual(pending['state'], 'scheduled')
        self.assertEqual((self.locations.releases / 'current').resolve().name, first['revision'])
        unit = (self.locations.config / 'systemd/user/wsctl-release-activate.service').read_text()
        dropin = (self.locations.config / 'systemd/user/org.gnome.Shell@wayland.service.d/40-wsctl-release-activation.conf').read_text()
        self.assertIn('Before=graphical-session-pre.target', unit)
        self.assertIn('PartOf=graphical-session.target', unit)
        self.assertNotIn('RemainAfterExit=yes', unit)
        self.assertIn('Wants=wsctl-release-activate.service', dropin)
        self.assertNotIn('Requires=', dropin)
        info = release.doctor(self.manifest, self.source.parent, self.locations, runtime_reader=lambda _: {})
        self.assertEqual(info['current'], first['revision'])
        self.assertEqual(info['scheduled_revision'], second['revision'])
        self.assertTrue(info['activation_pending'])
        self.assertIn('scheduled for next graphical login', info['activation'])
        self.assertTrue(info['components'][0]['source_matches_scheduled'])
        release.apply_pending(self.locations, blocker_reader=lambda _: [])
        self.assertEqual((self.locations.releases / 'current').resolve().name, second['revision'])
        applied_info = release.doctor(self.manifest, self.source.parent, self.locations, runtime_reader=lambda _: {})
        self.assertFalse(applied_info['activation_pending'])
        self.assertIn('release installation applied', applied_info['activation'])
        self.tool.write_text('third release, same boot')
        third = self.stage()
        release.schedule(third['revision'], self.locations)
        release.apply_pending(self.locations, blocker_reader=lambda _: [])
        self.assertEqual((self.locations.releases / 'current').resolve().name, third['revision'])

    def test_the_installation_file_is_the_receipt_of_when_and_on_which_boot_it_was_applied(self):
        self.scheduling_fixture()
        path = self.locations.releases / 'installation.json'
        first = self.stage()
        release.install(first['revision'], self.locations)
        state = json.loads(path.read_text())
        self.assertEqual((state['activation'], state['applied_at']), ('pending', None))
        self.assertEqual(state['boot_id'], release._boot_id())
        self.tool.write_text('#!/bin/sh\nprintf second\n')
        second = self.stage()
        release.schedule(second['revision'], self.locations)
        release.apply_pending(self.locations, blocker_reader=lambda _: [])
        state = json.loads(path.read_text())
        self.assertEqual(state['activation'], 'applied')
        self.assertRegex(state['applied_at'], r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+00:00$')
        info = release.doctor(self.manifest, self.source.parent, self.locations, runtime_reader=lambda _: {})
        self.assertEqual(info['installation_activation'], 'applied')
        self.assertEqual(info['receipt'], {'revision': second['revision'], 'activation': 'applied',
                                           'applied_at': state['applied_at'], 'boot_id': state['boot_id'],
                                           'matches_current': True, 'same_boot': True})

    def test_a_direct_install_records_itself_as_applied(self):
        self.scheduling_fixture()
        first = self.stage()
        release.install(first['revision'], self.locations, activation='applied')
        state = json.loads((self.locations.releases / 'installation.json').read_text())
        self.assertEqual(state['activation'], 'applied')
        self.assertTrue(state['applied_at'])
        info = release.doctor(self.manifest, self.source.parent, self.locations, runtime_reader=lambda _: {})
        self.assertEqual(info['installation_activation'], 'applied')
        self.assertTrue(info['applied_receipt_matches_installation'])

    def releases_for_retention(self, count=7):
        self.scheduling_fixture()
        revisions = []
        for number in range(count):
            self.tool.write_text(f'#!/bin/sh\nprintf release-{number}\n')
            revisions.append(self.stage()['revision'])
        release.install(revisions[-2], self.locations)
        release.install(revisions[-1], self.locations)
        backups = self.locations.releases / 'backups'
        backups.mkdir(exist_ok=True)
        (backups / 'kept').mkdir()
        return revisions

    def stored(self):
        return {path.name for path in self.locations.releases.glob('r-*')}

    @staticmethod
    def idle(_spec):
        return {'unavailable': 'no running companion endpoints'}

    def test_retention_keeps_current_previous_pending_running_and_the_newest_three(self):
        revisions = self.releases_for_retention()
        release.schedule(revisions[1], self.locations)
        running = lambda spec: {'build': {'revision': revisions[2]}} if spec.get('kind') != 'x' else {}
        result = release.prune_releases(self.locations, runtime_reader=running)
        self.assertEqual(sorted(result['removed']), sorted([revisions[0], revisions[3]]))
        self.assertEqual(self.stored(), set(revisions[1:3] + revisions[4:]))
        self.assertTrue((self.locations.releases / 'backups/kept').is_dir())
        self.assertEqual((self.locations.releases / 'current').resolve().name, revisions[-1])
        self.assertEqual((self.locations.releases / 'previous').resolve().name, revisions[-2])
        release.verify_release(self.locations.releases / revisions[-1])

    def test_retention_counts_a_scheduled_release_once_it_is_applied(self):
        revisions = self.releases_for_retention()
        release.schedule(revisions[0], self.locations)
        release.apply_pending(self.locations, blocker_reader=lambda _: [])
        self.assertIn(revisions[0], self.stored())  # now current, never removed
        self.assertEqual((self.locations.releases / 'current').resolve().name, revisions[0])
        self.assertEqual((self.locations.releases / 'previous').resolve().name, revisions[-1])

    GDBUS_NOT_RUNNING = ('Error: GDBus.Error:org.freedesktop.DBus.Error.ServiceUnknown: '
                         'The name org.gnome.Shell was not provided by any .service files')

    def test_a_bus_name_without_an_owner_means_not_running(self):
        for message in (self.GDBUS_NOT_RUNNING,
                        'Error: GDBus.Error:org.freedesktop.DBus.Error.NameHasNoOwner: Could not get owner of name',
                        'Could not connect: No such file or directory'):
            with self.subTest(message=message[-40:]):
                result = release._running_revisions({'manifest': {'components': [
                    {'name': 'shell', 'runtime': {'destination': 'org.gnome.Shell'}}]}}, self.locations,
                    lambda _: {'unavailable': message})
                self.assertEqual(result, set())

    def test_a_component_is_not_running_only_when_every_endpoint_says_so(self):
        revisions = self.releases_for_retention()
        some = lambda _: {'unavailable': 'gone; connection refused', 'instances': 0,
                          'errors': ['No such file or directory', 'connection refused']}
        result = release.prune_releases(self.locations, runtime_reader=some)
        self.assertEqual((result['removed'], result['skipped']), ([], 'running builds unreadable'))
        every = lambda _: {'unavailable': 'a; b', 'instances': 0,
                           'errors': ['No such file or directory', 'no running companion endpoints']}
        self.assertEqual(sorted(release.prune_releases(self.locations, runtime_reader=every)['removed']), sorted(revisions[:4]))

    def test_apply_prunes_in_production_where_the_shell_is_not_on_the_bus(self):
        revisions = self.releases_for_retention()
        release.schedule(revisions[-3], self.locations)
        with patch.object(release, '_runtime_state', return_value={'unavailable': self.GDBUS_NOT_RUNNING}):
            result = release.apply_pending(self.locations, blocker_reader=lambda _: [])
        self.assertIsNone(result['retention']['skipped'])
        self.assertEqual(sorted(result['retention']['removed']), sorted(revisions[:4]))

    def test_an_incomplete_release_directory_is_cleaned_and_does_not_stop_the_pass(self):
        revisions = self.releases_for_retention()
        broken = self.locations.releases / ('r-' + 'a' * 24)
        broken.mkdir()
        (broken / 'leftover').write_text('x')
        result = release.prune_releases(self.locations, runtime_reader=self.idle)
        self.assertIn(broken.name, result['removed'])
        self.assertFalse(broken.exists())
        self.assertEqual(self.stored(), set(revisions[4:]))

    def test_a_directory_that_cannot_be_removed_is_reported_and_the_rest_continue(self):
        revisions = self.releases_for_retention()
        real = release.shutil.rmtree
        def refuse(path, *args, **kwargs):
            if Path(path).name == revisions[0]:
                raise PermissionError('busy')
            return real(path, *args, **kwargs)
        with patch.object(release.shutil, 'rmtree', side_effect=refuse):
            result = release.prune_releases(self.locations, runtime_reader=self.idle)
        self.assertEqual(result['failed'], [revisions[0]])
        self.assertEqual(sorted(result['removed']), sorted(revisions[1:4]))

    def test_retention_removes_the_unprotected_when_nothing_runs(self):
        revisions = self.releases_for_retention()
        result = release.prune_releases(self.locations, runtime_reader=self.idle)
        self.assertEqual(sorted(result['removed']), sorted(revisions[:4]))
        self.assertEqual(self.stored(), set(revisions[4:]))

    def test_retention_skips_everything_when_a_running_build_cannot_be_read(self):
        revisions = self.releases_for_retention()
        for reader in (lambda _: (_ for _ in ()).throw(TimeoutError('slow')),
                       lambda _: {'unavailable': 'permission denied'},
                       lambda _: {'unavailable': 'one endpoint failed', 'instances': 1}):
            result = release.prune_releases(self.locations, runtime_reader=reader)
            self.assertEqual(result['removed'], [])
            self.assertTrue(result['skipped'])
        self.assertEqual(self.stored(), set(revisions))

    def test_retention_skips_when_the_installation_state_is_unreadable(self):
        revisions = self.releases_for_retention()
        (self.locations.releases / 'installation.json').write_text('{broken')
        result = release.prune_releases(self.locations, runtime_reader=self.idle)
        self.assertEqual((result['removed'], result['skipped']), ([], 'installation state unreadable'))
        self.assertEqual(self.stored(), set(revisions))

    def test_retention_never_removes_a_mixed_running_revision(self):
        revisions = self.releases_for_retention()
        mixed = lambda _: {'build': {'revision': None}, 'mixed_builds': True, 'revisions': [revisions[0], revisions[3]]}
        result = release.prune_releases(self.locations, runtime_reader=mixed)
        self.assertEqual(sorted(result['removed']), sorted(revisions[1:3]))
        self.assertTrue({revisions[0], revisions[3]} <= self.stored())

    def test_retention_ignores_foreign_directories_and_doctor_counts_what_is_stored(self):
        revisions = self.releases_for_retention(5)
        for name in ('r-short', 'current-old', '.stage-x'):
            (self.locations.releases / name).mkdir()
        release.prune_releases(self.locations, runtime_reader=self.idle)
        for name in ('r-short', 'current-old', '.stage-x'):
            self.assertTrue((self.locations.releases / name).is_dir())
        info = release.doctor(self.manifest, self.source.parent, self.locations, runtime_reader=lambda _: {})
        self.assertEqual((info['stored_releases'], info['backup_directories']), (3, 1))

    def doctor_summary(self, runtime=lambda _: {}):
        info = release.doctor(self.manifest, self.source.parent, self.locations, runtime_reader=runtime)
        return release.summarize(info)

    def test_summary_is_one_line_with_a_meaningful_exit_code(self):
        self.scheduling_fixture()
        line, code = self.doctor_summary()
        self.assertEqual(code, 1)
        self.assertIn('no release installed', line)
        first = self.stage()
        release.install(first['revision'], self.locations, activation='applied')
        line, code = self.doctor_summary()
        self.assertEqual((code, line.count('\n')), (0, 0), line)
        self.assertRegex(line, r'^ok: release r-[0-9a-f]{24}, applied \d{4}-.*, 1 stored$')
        self.tool.write_text('newer')
        release.schedule(self.stage()['revision'], self.locations)
        line, code = self.doctor_summary()
        self.assertEqual(code, 1)
        self.assertIn('waits for the next login', line)

    def test_summary_reports_an_older_running_build_as_a_warning_and_damage_as_an_error(self):
        self.scheduling_fixture()
        first = self.stage()
        release.install(first['revision'], self.locations, activation='applied')
        line, code = self.doctor_summary(lambda spec: {'build': {'revision': 'r-' + '0' * 24}})
        self.assertEqual(code, 1)
        self.assertIn('older build', line)
        installed = next((self.locations.releases / first['revision']).rglob('tool'))
        installed.parent.chmod(0o755)
        installed.chmod(0o755)
        installed.write_text('tampered')
        line, code = self.doctor_summary()
        self.assertEqual(code, 2)
        self.assertIn('installed release damaged', line)

    def test_the_summary_option_prints_the_line_and_returns_its_code_while_json_stays_zero(self):
        self.scheduling_fixture()
        release.install(self.stage()['revision'], self.locations, activation='applied')
        base = ['--manifest', str(self.manifest), '--source-root', str(self.source.parent)]
        with patch.object(release.Locations, 'environment', return_value=self.locations), \
             patch.object(release, '_runtime_state', return_value={}), patch('builtins.print') as shown:
            self.assertEqual(release.main(['deployment', *base, 'doctor', '--summary']), 0)
            self.assertEqual(shown.call_count, 1)
            shown.reset_mock()
            self.assertEqual(release.main(['deployment', *base, 'doctor']), 0)
            self.assertIn('"schema_version"', shown.call_args.args[0])

    def test_doctor_reports_the_private_host_configuration_and_an_invalid_one_is_an_error(self):
        self.scheduling_fixture()
        release.install(self.stage()['revision'], self.locations, activation='applied')
        path = self.locations.config / 'workspace-state/host.toml'
        info = release.doctor(self.manifest, self.source.parent, self.locations, runtime_reader=lambda _: {})
        self.assertEqual((info['host_config']['present'], info['host_config']['drives'], info['host_config']['error']),
                         (False, [], None))
        self.assertEqual(release.summarize(info)[1], 0)
        path.parent.mkdir(parents=True)
        path.write_text('[[drives]]\nstage = "drive-a"\nlabel = "A"\nunit = "example-a.service"\n'
                        'mountpoint = "/home/example/Drives/a"\n')
        info = release.doctor(self.manifest, self.source.parent, self.locations, runtime_reader=lambda _: {})
        self.assertEqual(info['host_config']['drives'], ['drive-a'])
        path.write_text('[[drives]]\nstage = "BAD"\n')
        info = release.doctor(self.manifest, self.source.parent, self.locations, runtime_reader=lambda _: {})
        self.assertIn('needs a non-empty text label', info['host_config']['error'])
        line, code = release.summarize(info)
        self.assertEqual(code, 2)
        self.assertIn('host.toml invalid', line)

    def orphan_dropins(self):
        units = self.locations.config / 'systemd/user'
        for unit, name in (('example-drive-a.service', '50-workspace-restore.conf'),
                           ('example-drive-a.service', '60-shutdown-unmount.conf')):
            (units / f'{unit}.d').mkdir(parents=True, exist_ok=True)
            (units / f'{unit}.d' / name).write_text('[Service]\n')

    def test_install_and_schedule_refuse_when_mount_dropins_exist_without_host_toml(self):
        self.scheduling_fixture()
        staged = self.stage()
        self.orphan_dropins()
        for action in (lambda: release.install(staged['revision'], self.locations),
                       lambda: release.schedule(staged['revision'], self.locations)):
            with self.assertRaisesRegex(ValueError, r'host\.toml is missing.*example-drive-a\.service\.d/50-workspace-restore\.conf'
                                                    r'.*example-drive-a\.service\.d/60-shutdown-unmount\.conf.*\[\[drives\]\]'):
                action()
        self.assertFalse((self.locations.releases / 'current').exists())
        self.assertFalse((self.locations.releases / 'pending-install.json').exists())

    def test_the_apply_step_refuses_too_and_leaves_the_old_release(self):
        self.scheduling_fixture()
        first = self.stage()
        release.install(first['revision'], self.locations)
        self.tool.write_text('second')
        second = self.stage()
        release.schedule(second['revision'], self.locations)
        self.orphan_dropins()
        with self.assertRaisesRegex(ValueError, 'host.toml is missing'):
            release.apply_pending(self.locations, blocker_reader=lambda _: [])
        self.assertEqual((self.locations.releases / 'current').resolve().name, first['revision'])
        self.assertEqual(json.loads((self.locations.releases / 'pending-install.json').read_text())['state'], 'failed')

    def test_a_host_toml_or_the_absence_of_dropins_lets_the_installation_continue(self):
        self.scheduling_fixture()
        staged = self.stage()
        release.install(staged['revision'], self.locations)  # no drop-ins, no host.toml: nothing to protect
        self.orphan_dropins()
        (self.locations.config / 'workspace-state').mkdir(parents=True)
        (self.locations.config / 'workspace-state/host.toml').write_text('')  # present, no drives: allowed
        self.tool.write_text('next')
        release.install(self.stage()['revision'], self.locations)
        # An unrelated mount drop-in name is not ours.
        (self.locations.config / 'workspace-state/host.toml').unlink()
        for path in (self.locations.config / 'systemd/user').glob('*.d/*.conf'):
            path.unlink()
        other = self.locations.config / 'systemd/user/some.service.d/40-other.conf'
        other.parent.mkdir()
        other.write_text('[Service]\n')
        self.tool.write_text('third')
        release.install(self.stage()['revision'], self.locations)

    def test_alacritty_launcher_template_carries_no_home_path(self):
        template = (Path(__file__).resolve().parents[1] / 'applications/Alacritty.desktop.in').read_text()
        self.assertNotIn('/home/', template)
        rendered = template.replace('@PREFIX@', '/home/user/.local')
        self.assertIn('Exec=/home/user/.local/bin/alacritty', rendered)
        self.assertNotIn('@', rendered)

    def test_rollback_records_itself_as_applied_and_is_never_blocked_by_host_configuration(self):
        self.scheduling_fixture()
        first = self.stage()
        release.install(first['revision'], self.locations)
        self.tool.write_text('second')
        release.install(self.stage()['revision'], self.locations)
        self.orphan_dropins()
        release.rollback(self.locations)
        state = json.loads((self.locations.releases / 'installation.json').read_text())
        self.assertEqual((state['revision'], state['activation']), (first['revision'], 'applied'))
        self.assertTrue(state['applied_at'])
        info = release.doctor(self.manifest, self.source.parent, self.locations, runtime_reader=lambda _: {})
        self.assertEqual(info['installation_activation'], 'applied')

    def test_applied_receipt_repairs_legacy_status_without_reinstall_or_runtime_claim(self):
        self.scheduling_fixture()
        staged = self.stage()
        release.schedule(staged['revision'], self.locations)
        release.apply_pending(self.locations, blocker_reader=lambda _: [])
        path = self.locations.releases / 'installation.json'
        state = json.loads(path.read_text())
        self.assertEqual(state['activation'], 'applied')
        state['activation'] = 'pending'  # Receipt produced by the previous helper.
        release._json(path, state)
        before = path.read_bytes()
        info = release.doctor(self.manifest, self.source.parent, self.locations, runtime_reader=lambda _: {})
        self.assertEqual(info['installation_activation'], 'applied')
        self.assertEqual(info['installation_activation_recorded'], 'pending')
        self.assertTrue(info['components'][0]['pending_activation'])
        self.assertEqual(path.read_bytes(), before)  # Doctor remains read-only.
        with patch.object(release, 'install') as install, patch.object(release, '_reload_user_manager') as reload_manager:
            release.apply_pending(self.locations, blocker_reader=lambda _: ['live desktop'], reload_manager=True)
        install.assert_not_called()
        reload_manager.assert_not_called()
        repaired = path.read_bytes()
        self.assertEqual(json.loads(repaired)['activation'], 'applied')
        release.apply_pending(self.locations, blocker_reader=lambda _: ['live desktop'])
        self.assertEqual(path.read_bytes(), repaired)

    def test_applied_status_does_not_hide_corrupt_release(self):
        self.scheduling_fixture()
        staged = self.stage()
        release.schedule(staged['revision'], self.locations)
        release.apply_pending(self.locations, blocker_reader=lambda _: [])
        installed_tool = self.locations.releases / staged['revision'] / 'components/workspace-state/bin/tool'
        installed_tool.chmod(0o755)
        installed_tool.write_text('changed')
        info = release.doctor(self.manifest, self.source.parent, self.locations, runtime_reader=lambda _: {})
        self.assertFalse(info['applied_receipt_matches_installation'])
        self.assertEqual(info['installation_activation'], 'unknown')
        self.assertTrue(info['installed_integrity_error'])
        with self.assertRaises(ValueError):
            release.apply_pending(self.locations, blocker_reader=lambda _: [])

    def test_old_applied_receipt_does_not_relabel_new_installation(self):
        self.scheduling_fixture()
        first = self.stage()
        release.schedule(first['revision'], self.locations)
        release.apply_pending(self.locations, blocker_reader=lambda _: [])
        self.tool.write_text('new direct install')
        second = self.stage()
        release.install(second['revision'], self.locations)
        path = self.locations.releases / 'installation.json'
        before = path.read_bytes()
        release.apply_pending(self.locations, blocker_reader=lambda _: [])
        self.assertEqual(path.read_bytes(), before)
        info = release.doctor(self.manifest, self.source.parent, self.locations, runtime_reader=lambda _: {})
        self.assertFalse(info['applied_receipt_matches_installation'])
        self.assertEqual(info['installation_activation'], 'pending')

    def test_applied_receipt_cannot_repair_changed_bindings_or_wrong_roots(self):
        self.scheduling_fixture()
        staged = self.stage()
        release.schedule(staged['revision'], self.locations)
        release.apply_pending(self.locations, blocker_reader=lambda _: [])
        path = self.locations.releases / 'installation.json'
        state = json.loads(path.read_text())
        state['activation'] = 'pending'
        release._json(path, state)
        target = Path(next(iter(state['bindings'])))
        target.unlink()
        target.write_text('user edit')
        release.apply_pending(self.locations, blocker_reader=lambda _: [])
        self.assertEqual(json.loads(path.read_text())['activation'], 'pending')
        info = release.doctor(self.manifest, self.source.parent, self.locations, runtime_reader=lambda _: {})
        self.assertFalse(info['applied_receipt_matches_installation'])
        receipt = self.locations.releases / 'pending-install.json'
        value = json.loads(receipt.read_text())
        value['locations']['home'] = '/different/root'
        release._json(receipt, value)
        with self.assertRaisesRegex(ValueError, 'different installation roots'):
            release.apply_pending(self.locations, blocker_reader=lambda _: [])

    def test_failed_or_live_session_activation_keeps_previous_and_can_retry(self):
        self.scheduling_fixture()
        first = self.stage()
        release.install(first['revision'], self.locations)
        self.tool.write_text('next')
        second = self.stage()
        release.schedule(second['revision'], self.locations)
        with self.assertRaisesRegex(release.ActivationDeferred, 'deferred') as deferred:
            release.apply_pending(self.locations, blocker_reader=lambda _: ['old coordinator is running'])
        receipt = self.locations.releases / 'pending-install.json'
        self.assertEqual(json.loads(receipt.read_text())['state'], 'waiting')
        self.assertEqual(deferred.exception.pending, json.loads(receipt.read_text()))
        with patch.object(release, 'install', side_effect=OSError('disk full')):
            with self.assertRaisesRegex(OSError, 'disk full'):
                release.apply_pending(self.locations, blocker_reader=lambda _: [])
        self.assertEqual((self.locations.releases / 'current').resolve().name, first['revision'])
        self.assertEqual(json.loads(receipt.read_text())['state'], 'failed')
        self.assertEqual(release.apply_pending(self.locations, blocker_reader=lambda _: [])['state'], 'applied')
        self.assertEqual(json.loads(receipt.read_text())['attempts'], 2)

    def test_apply_pending_cli_defers_cleanly_but_installation_failures_remain_nonzero(self):
        self.scheduling_fixture()
        first = self.stage()
        release.install(first['revision'], self.locations)
        self.tool.write_text('next release')
        second = self.stage()
        receipt = self.locations.releases / 'pending-install.json'
        installation = (self.locations.releases / 'installation.json').read_bytes()
        # Exercise the actual CLI process and receipt path while replacing only
        # desktop probes/install actions; this test cannot touch the live host.
        script = '''
import sys
from unittest.mock import patch
from workspace_state import deployment as release
apply = release.apply_pending
blockers = ['GNOME Shell is still running'] if sys.argv[2] == 'blocked' else []
def isolated_apply(locations, **kwargs):
    return apply(locations, blocker_reader=lambda _: blockers, **kwargs)
with patch.object(release, 'apply_pending', side_effect=isolated_apply), \\
     patch.object(release, 'install', side_effect=OSError('injected installation failure')), \\
     patch.object(release, '_reload_user_manager', side_effect=AssertionError('unexpected manager reload')):
    raise SystemExit(release.main(['deployment', 'apply-pending', '--receipt', sys.argv[1]]))
'''
        for mode in ('blocked', 'install-failure'):
            with self.subTest(mode=mode):
                release.schedule(second['revision'], self.locations)
                result = subprocess.run([sys.executable, '-c', script, str(receipt), mode],
                                        capture_output=True, text=True, timeout=5,
                                        env={**os.environ, 'PYTHONPATH': str(Path(__file__).resolve().parents[1] / 'src')})
                pending = json.loads(receipt.read_text())
                self.assertEqual((self.locations.releases / 'current').resolve().name, first['revision'])
                self.assertEqual((self.locations.releases / 'installation.json').read_bytes(), installation)
                if mode == 'blocked':
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stderr, '')
                    self.assertEqual(json.loads(result.stdout), {**pending, 'deferred': True})
                    self.assertEqual(pending['state'], 'waiting')
                    self.assertEqual(pending['attempts'], 0)
                    self.assertNotIn('installed_revision', pending)
                else:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn('injected installation failure', result.stderr)
                    self.assertEqual(pending['state'], 'failed')
                    self.assertEqual(pending['attempts'], 1)

    def test_activation_guard_allows_queued_shell_with_no_process(self):
        def response(command, **kwargs):
            stdout = '(false,)' if command[0] == 'gdbus' else 'LoadState=loaded\nActiveState=activating\nMainPID=0\n'
            return type('Result', (), {'returncode': 0, 'stdout': stdout, 'stderr': ''})()
        with patch.object(release.subprocess, 'run', side_effect=response), patch.object(release, '_coordinator_state', return_value={'unavailable': 'absent'}):
            self.assertEqual(release._activation_blockers(self.locations), [])

    def test_make_install_rejects_nondefault_prefix_before_writes(self):
        import subprocess
        repo = Path(__file__).resolve().parents[1]
        target = self.root / 'rejected-prefix'
        result = subprocess.run(['make', 'install', f'PREFIX={target}'], cwd=repo, capture_output=True, text=True, timeout=5)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('requires PREFIX=', result.stderr)
        self.assertFalse(target.exists())

    def test_manager_reload_failure_retries_without_reinstall_or_losing_previous(self):
        self.scheduling_fixture()
        first = self.stage()
        release.install(first['revision'], self.locations)
        self.tool.write_text('next release')
        second = self.stage()
        release.schedule(second['revision'], self.locations)
        with patch.object(release, '_reload_user_manager', side_effect=RuntimeError('manager unavailable')):
            with self.assertRaisesRegex(RuntimeError, 'manager unavailable'):
                release.apply_pending(self.locations, blocker_reader=lambda _: [], reload_manager=True)
        receipt = self.locations.releases / 'pending-install.json'
        self.assertEqual(json.loads(receipt.read_text())['state'], 'installed-pending-reload')
        self.assertEqual(json.loads((self.locations.releases / 'installation.json').read_text())['activation'], 'pending')
        self.assertEqual((self.locations.releases / 'previous').resolve().name, first['revision'])
        with patch.object(release, '_reload_user_manager') as reload_manager, patch.object(release, 'install') as install:
            release.apply_pending(self.locations, blocker_reader=lambda _: [], reload_manager=True)
        install.assert_not_called()
        reload_manager.assert_called_once()
        self.assertEqual((self.locations.releases / 'previous').resolve().name, first['revision'])
        self.assertEqual(json.loads(receipt.read_text())['state'], 'applied')
        release.install(second['revision'], self.locations)
        self.assertEqual((self.locations.releases / 'previous').resolve().name, first['revision'])
