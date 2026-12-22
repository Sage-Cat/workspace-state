"""Content-addressed desktop releases. Installation never activates applications."""
from __future__ import annotations

import sys
if sys.version_info < (3, 11):
    raise RuntimeError("workspace-state deployment requires Python 3.11 or later")

import argparse
import ast
import contextlib
import errno
import fcntl
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
import tomllib
import uuid
from datetime import datetime, timezone
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from . import host_config
from .util import runtime_home

try:
    from ._build_info import BUILD_REVISION
except ImportError:
    BUILD_REVISION = 'development'

SCHEMA_VERSION = 1
_EXCLUDED = {'.git', 'node_modules', '__pycache__', 'profiles', 'logs', 'snapshots', 'sessions', '.env'}
_CHROME_WORKER_NAME = re.compile(r'service-worker-(r-[0-9a-f]{24})\.js')
_CHROME_WORKER_ALIAS_LIMIT = 64
_CHROME_RELEASE_SCAN_LIMIT = 128


class ActivationDeferred(RuntimeError):
    """Activation is still pending because the current desktop must be preserved."""

    def __init__(self, pending: dict[str, Any]):
        self.pending = dict(pending)
        super().__init__('desktop activation deferred: ' + str(pending['error']))


def build_fingerprint() -> dict[str, Any]:
    """Import-time identity: a later current-symlink change cannot relabel this code."""
    return {'revision': BUILD_REVISION, 'source_identity_known': BUILD_REVISION != 'development'}


@dataclass(frozen=True)
class Locations:
    home: Path
    data: Path
    config: Path
    state: Path
    prefix: Path
    runtime: Path | None = None

    @classmethod
    def environment(cls):
        home = Path.home()
        return cls(home, Path(os.environ.get('XDG_DATA_HOME', home / '.local/share')),
                   Path(os.environ.get('XDG_CONFIG_HOME', home / '.config')),
                   Path(os.environ.get('XDG_STATE_HOME', home / '.local/state')), home / '.local',
                   runtime_home())

    @property
    def releases(self):
        return self.data / 'workspace-state/desktop-releases'

    def substitutions(self):
        return {key: str(getattr(self, key)) for key in ('home', 'data', 'config', 'state', 'prefix')}


def _json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name('.' + path.name + '.' + uuid.uuid4().hex)
    try:
        with temp.open('x') as stream:
            temp.chmod(0o600)
            json.dump(value, stream, indent=2, sort_keys=True)
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def _load(path: Path, default=None):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return default


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def _relative(value: str) -> Path:
    path = Path(value)
    if path.is_absolute() or '..' in path.parts:
        raise ValueError(f'release path must be relative: {value}')
    return path


def _source_files(root: Path, patterns: list[str]) -> dict[str, Path]:
    selected = {}
    for pattern in patterns:
        _relative(pattern)
        for path in root.glob(pattern):
            relative = path.relative_to(root)
            if any(part in _EXCLUDED for part in relative.parts):
                continue
            if path.is_symlink():
                raise ValueError(f'refusing source symlink: {path}')
            if path.is_file():
                # A symlinked parent could point at unrelated private data.
                if any(parent.is_symlink() for parent in path.parents if parent != root and root in parent.parents):
                    raise ValueError(f'refusing source through symlink: {path}')
                selected[relative.as_posix()] = path
    return dict(sorted(selected.items()))


def _file_info(path: Path) -> dict[str, Any]:
    return {'sha256': hashlib.sha256(path.read_bytes()).hexdigest(),
            'executable': bool(path.stat().st_mode & 0o111)}


def _git_revision(root: Path) -> str | None:
    try:
        value = subprocess.run(['git', '-C', str(root), 'rev-parse', 'HEAD'],
                               capture_output=True, text=True, timeout=2)
        return value.stdout.strip() if value.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def load_manifest(path: Path) -> dict:
    value = tomllib.loads(path.read_text())
    if value.get('schema_version') != SCHEMA_VERSION:
        raise ValueError('unsupported desktop release manifest')
    seen = set()
    for component in value.get('components', []):
        name = component.get('name', '')
        if not re.fullmatch(r'[a-z][a-z0-9-]*', name) or name in seen:
            raise ValueError('component names must be unique safe identifiers')
        seen.add(name)
        if not isinstance(component.get('files'), list) or not component['files']:
            raise ValueError(f'component {name} has no explicit file inventory')
        minimum = component.get('min_version')
        if minimum is not None and (type(minimum) is not int or minimum < 1):
            raise ValueError(f'component {name} min_version must be a positive integer')
    if not seen:
        raise ValueError('release has no components')
    return value


@contextlib.contextmanager
def _lock(locations: Locations):
    locations.releases.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (locations.releases / '.lock').open('a') as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        yield


class StaleComponent(ValueError):
    """A component checkout is older than the manifest's ``min_version``."""


def _check_min_version(component: dict, root: Path) -> None:
    """Refuse a component whose metadata.json version is older than the manifest requires."""
    minimum = component.get('min_version')
    if minimum is None:
        return
    name = component['name']
    try:
        version = json.loads((root / 'metadata.json').read_text()).get('version')
    except (OSError, ValueError, AttributeError):
        version = None
    if type(version) is not int or version < minimum:
        if name == 'login-hud':
            raise StaleComponent(
                f'Login HUD older than {minimum} intercepts GNOME power-off and cancels it, '
                'because this wsctl no longer runs the shutdown transaction '
                f'(found version {version!r})')
        raise StaleComponent(f'component {name} must be version {minimum} or newer (found {version!r})')


def _inventory(manifest: dict, source_root: Path, stale: dict | None = None) -> tuple[dict, dict]:
    """Inventory the sources. With ``stale``, record too-old components there instead of failing."""
    records, sources = {}, {}
    for component in manifest['components']:
        name = component['name']
        root = Path(component['source']).expanduser()
        root = root if root.is_absolute() else source_root / root
        if not root.is_dir():
            if component.get('optional'):
                continue
            raise ValueError(f'missing required component: {root}')
        if root.is_symlink():
            raise ValueError(f'refusing component source symlink: {root}')
        files = _source_files(root, component['files'])
        if not files:
            if component.get('optional'):
                continue
            raise ValueError(f'empty required component: {name}')
        try:
            _check_min_version(component, root)
        except StaleComponent as error:
            if stale is None:
                raise
            stale[name] = str(error)
            continue
        file_info = {key: _file_info(path) for key, path in files.items()}
        records[name] = {'git_revision': _git_revision(root), 'content_digest': _digest(file_info),
                         'files': file_info, 'source': str(root.resolve())}
        sources[name] = files
    return records, sources


def _chrome_worker_version(revision: str) -> str:
    version = [int(revision[index:index + 4], 16) for index in range(2, 18, 4)]
    if not any(version):
        version[-1] = 1
    return '.'.join(str(part) for part in version)


def _package_chrome_worker(root: Path, spec: dict[str, str], revision: str) -> None:
    """Give each sealed worker a fresh URL and embed its identity in the same bytes."""
    manifest_path = root / _relative(spec['manifest'])
    source = root / _relative(spec['source'])
    manifest = json.loads(manifest_path.read_text())
    worker = manifest_path.parent / f'service-worker-{revision}.js'
    worker.write_text(f'globalThis.WSCTL_BUILD_REVISION = {revision!r};\n' + source.read_text())
    manifest['background']['service_worker'] = worker.name
    # Chrome can retain the old registration on restart when only the worker URL
    # changes. A distinct unpacked version makes it register the new entrypoint.
    manifest['version_name'] = f"{manifest.get('version', '0')} ({revision})"
    manifest['version'] = _chrome_worker_version(revision)
    manifest_path.write_text(json.dumps(manifest, indent=2) + '\n')


def stage(manifest_path: Path, source_root: Path, locations: Locations) -> dict:
    manifest = load_manifest(manifest_path)
    records, sources = _inventory(manifest, source_root)
    # The absolute checkout location is diagnostic, not part of release identity.
    identity = {'manifest': manifest, 'host_paths': locations.substitutions(), 'components': {name: {key: value for key, value in item.items() if key != 'source'}
                for name, item in records.items()}}
    revision = 'r-' + _digest(identity)[:24]
    destination = locations.releases / revision
    with _lock(locations):
        if destination.exists():
            return verify_release(destination)
        temporary = Path(tempfile.mkdtemp(prefix='.stage-', dir=locations.releases))
        try:
            for component in manifest['components']:
                name = component['name']
                if name not in sources:
                    continue
                root = temporary / 'components' / name
                for relative, source in sources[name].items():
                    target = root / relative
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(source, target)
                    target.chmod(0o755 if records[name]['files'][relative]['executable'] else 0o644)
                    if _file_info(target) != records[name]['files'][relative]:
                        raise ValueError(f'source changed while staging: {source}')
                for launcher in component.get('launchers', []):
                    target = root / _relative(launcher['path'])
                    entrypoint = _relative(launcher['python'])
                    target.parent.mkdir(parents=True, exist_ok=True)
                    depth = len(Path(launcher['path']).parts) - 1
                    target.write_text('#!/usr/bin/python3\nimport runpy\nfrom pathlib import Path\n' +
                                      f'runpy.run_path(str(Path(__file__).resolve().parents[{depth}] / {str(entrypoint)!r}), run_name="__main__")\n')
                    target.chmod(0o755)
                for render in component.get('renders', []):
                    content = (root / _relative(render['source'])).read_text()
                    for token, replacement in render.get('replacements', {}).items():
                        content = content.replace(token, replacement.format(**locations.substitutions()))
                    target = root / _relative(render['target'])
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text(content)
                for stamp in component.get('stamps', []):
                    target = root / _relative(stamp['path'])
                    target.parent.mkdir(parents=True, exist_ok=True)
                    formats = {'python': f'BUILD_REVISION = {revision!r}\n',
                               'esm': f'export const BUILD_REVISION = {revision!r};\n',
                               'chrome': f'globalThis.WSCTL_BUILD_REVISION = {revision!r};\n',
                               'json': json.dumps({'revision': revision}) + '\n'}
                    target.write_text(formats[stamp['format']])
                if component.get('chrome_worker'):
                    _package_chrome_worker(root, component['chrome_worker'], revision)
            # Recheck the input inventory after copying to reject mixed generations.
            if _inventory(manifest, source_root)[0] != records:
                raise ValueError('source changed while staging; retry with a stable checkout')
            files = {path.relative_to(temporary).as_posix(): _file_info(path)
                     for path in sorted(temporary.rglob('*')) if path.is_file()}
            release = {'schema_version': SCHEMA_VERSION, 'revision': revision,
                       'manifest': manifest, 'components': records, 'identity': identity, 'files': files}
            _json(temporary / 'release.json', release)
            for path in temporary.rglob('*'):
                path.chmod(0o555 if path.is_dir() or path.stat().st_mode & 0o111 else 0o444)
            temporary.chmod(0o555)
            temporary.rename(destination)
            return release
        finally:
            if temporary.exists():
                for path in temporary.rglob('*'):
                    if path.is_dir(): path.chmod(0o755)
                temporary.chmod(0o755)
                shutil.rmtree(temporary)


def verify_release(path: Path) -> dict:
    release = _load(path / 'release.json')
    if not isinstance(release, dict) or release.get('schema_version') != SCHEMA_VERSION:
        raise ValueError('invalid staged release')
    if 'r-' + _digest(release.get('identity'))[:24] != release.get('revision') or release.get('identity', {}).get('manifest') != release.get('manifest'):
        raise ValueError('release identity changed')
    if path.name != release.get('revision'):
        raise ValueError('release directory/revision mismatch')
    actual = {item.relative_to(path).as_posix() for item in path.rglob('*') if item.is_file() and item.name != 'release.json'}
    if actual != set(release['files']):
        raise ValueError('release inventory changed')
    for relative, expected in release['files'].items():
        candidate = path / _relative(relative)
        if candidate.is_symlink() or _file_info(candidate) != expected:
            raise ValueError(f'release content changed: {relative}')
    for component in release['manifest']['components']:
        if component['name'] in release['components']:
            _check_min_version(component, path / 'components' / component['name'])
    return release


def _pointer(locations: Locations, name: str) -> Path | None:
    path = locations.releases / name
    if not path.exists():
        return None
    if not path.is_symlink():
        raise ValueError(f'{name} release pointer is not a symlink')
    target = path.resolve()
    if target.parent != locations.releases.resolve():
        raise ValueError(f'{name} pointer escapes release directory')
    return target


def _symlink(path: Path, target: str | Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name('.' + path.name + '.' + uuid.uuid4().hex)
    try:
        temporary.symlink_to(target)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _rename_preserving_mode(source: Path, destination: Path, *,
                            on_moved: Callable[[os.stat_result | None], None] | None = None) -> None:
    """Move an owned read-only directory without changing its saved permissions."""
    try:
        source.rename(destination)
    except PermissionError as error:
        # Linux needs write permission on a directory itself when updating its
        # parent. An existing immutable extension can therefore require a
        # temporary owner-write bit for the backup and the reverse move.
        if error.errno != errno.EACCES or source.parent == destination.parent:
            raise
        info = source.lstat()
        mode = stat.S_IMODE(info.st_mode)
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
                or mode & stat.S_IWUSR):
            raise
        # Preserve special permission bits too; an unprivileged owner cannot
        # necessarily restore set-group-ID for an unrelated group.
        if mode & stat.S_ISGID and info.st_gid not in {os.getegid(), *os.getgroups()}:
            raise
        fd = os.open(source, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            opened = os.fstat(fd)
            if (not os.path.samestat(info, opened) or opened.st_uid != info.st_uid
                    or opened.st_gid != info.st_gid or stat.S_IMODE(opened.st_mode) != mode):
                raise ValueError(f'directory changed before backup: {source}') from error
            os.fchmod(fd, mode | stat.S_IWUSR)
            try:
                if not os.path.samestat(source.lstat(), opened):
                    raise ValueError(f'directory changed before backup: {source}') from error
                source.rename(destination)
                # Record the actual move before restoring the directory mode,
                # so a permission error there still leaves a recoverable backup.
                if on_moved is not None:
                    on_moved(opened)
            finally:
                # The descriptor refers to the original inode whichever path
                # it occupies after the attempted rename.
                os.fchmod(fd, mode)
        finally:
            os.close(fd)
    else:
        if on_moved is not None:
            on_moved(None)


def _restore_directory_mode(path: Path, original: os.stat_result) -> None:
    """Repair permissions after rolling back a move that failed its mode reset."""
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        current = os.fstat(fd)
        if (not os.path.samestat(original, current) or current.st_uid != original.st_uid
                or current.st_gid != original.st_gid):
            raise ValueError(f'directory changed before mode recovery: {path}')
        mode = stat.S_IMODE(original.st_mode)
        if stat.S_IMODE(current.st_mode) != mode:
            os.fchmod(fd, mode)
    finally:
        os.close(fd)


def _containers(release: dict, locations: Locations, profiles: tuple[str, ...]) -> set[Path]:
    result = set()
    for component in release['manifest']['components']:
        if component['name'] not in release['components'] or (component.get('profile') and component['profile'] not in profiles):
            continue
        for value in component.get('containers', []):
            path = Path(value.format(**locations.substitutions()))
            if not path.is_absolute() or '..' in path.parts or not any(path.is_relative_to(base) and path != base for base in (locations.home, locations.data, locations.config, locations.prefix)):
                raise ValueError('container escapes owned user roots')
            if not any(path.parent.resolve().is_relative_to(base.resolve()) for base in (locations.home, locations.data, locations.config, locations.prefix)):
                raise ValueError('container parent escapes owned user roots')
            if path.exists() and not path.is_symlink() and not path.is_dir():
                raise ValueError(f'container is not a directory: {path}')
            result.add(path)
    return result


def _bindings(release: dict, release_path: Path, locations: Locations, profiles: tuple[str, ...]) -> dict[str, str]:
    result = {}
    containers = _containers(release, locations, profiles)
    for component in release['manifest']['components']:
        if component['name'] not in release['components'] or (component.get('profile') and component['profile'] not in profiles):
            continue
        root = release_path / 'components' / component['name']
        for entry in component.get('install', []):
            pattern = _relative(entry['source'])
            candidates = [root] if str(pattern) == '.' else sorted(root.glob(str(pattern)))
            if not candidates:
                raise ValueError(f'install asset missing from release: {component["name"]}/{pattern}')
            for source in candidates:
                target = Path(entry['target'].format(**locations.substitutions(), name=source.name))
                if not target.is_absolute() or '..' in target.parts:
                    raise ValueError('install destination must be an absolute owned path')
                if not any(target.is_relative_to(base) and target != base for base in (locations.home, locations.data, locations.config, locations.prefix)):
                    raise ValueError(f'install destination escapes user roots: {target}')
                if not any(target.is_relative_to(container) for container in containers) and not any(target.parent.resolve().is_relative_to(base.resolve()) for base in (locations.home, locations.data, locations.config, locations.prefix)):
                    raise ValueError(f'install destination parent escapes user roots: {target}')
                value = str(locations.releases / 'current' / source.relative_to(release_path))
                if str(target) in result and result[str(target)] != value:
                    raise ValueError(f'conflicting install destination: {target}')
                result[str(target)] = value
    targets = [Path(value) for value in result]
    if any(left != right and left.is_relative_to(right) for left in targets for right in targets):
        raise ValueError('nested owned install paths are ambiguous')
    return result


def _require_host_configuration(locations: Locations) -> None:
    """Refuse to switch releases while mount drop-ins exist but their private source does not.

    `make install-session` generates the drive drop-ins from host.toml. A release
    switch without that file would leave them orphaned and the next
    `make install-session` would never recreate them.
    """
    config = host_config.load(locations.config / 'workspace-state/host.toml')
    existing = host_config.existing_dropins(locations.config / 'systemd/user')
    if existing and not config.present:
        names = ', '.join(str(path.relative_to(locations.config / 'systemd/user')) for path in existing)
        raise ValueError(f'{config.path} is missing, but these mount drop-ins exist: {names}. '
                         'Create host.toml with a [[drives]] table for each of those units (see docs/deployment.md), '
                         'or remove the drop-ins, then retry.')


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def _direct_user_unit(path: Path, locations: Locations) -> bool:
    return (path.parent == locations.config / 'systemd/user'
            and path.suffix in {'.service', '.timer', '.target', '.socket', '.path', '.mount',
                                '.automount', '.slice', '.scope', '.device', '.swap'})


def _unit_mask(path: Path, locations: Locations) -> bool:
    return _direct_user_unit(path, locations) and path.is_symlink() and os.readlink(path) == '/dev/null'


def _canonical_unit_binding(target: str, link: str, locations: Locations) -> bool:
    path, intended = Path(target), Path(link)
    return (_direct_user_unit(path, locations) and '..' not in intended.parts
            and intended.is_relative_to(locations.releases / 'current/components')
            and path.name == intended.name)


def _preserved_unit_masks(state: dict, locations: Locations) -> dict[str, str]:
    # A removed unit is still recorded until its user mask is removed. Its old
    # intended link is evidence of prior ownership, including on a rollback.
    candidates = {**state.get('preserved_unit_masks', {}), **state.get('bindings', {})}
    return {target: link for target, link in candidates.items()
            if _canonical_unit_binding(target, link, locations) and _unit_mask(Path(target), locations)}


def _changed_bindings(state: dict, locations: Locations) -> list[str]:
    masked = _preserved_unit_masks(state, locations)
    return [target for target, link in state.get('bindings', {}).items()
            if target not in masked and (not Path(target).is_symlink() or os.readlink(target) != link)]


def _retained_chrome_workers(versions: set[str], locations: Locations) -> set[str]:
    """Recover a worker URL only from a unique matching sealed release."""
    if not versions:
        return set()
    matches: dict[str, list[Path]] = {}
    for count, path in enumerate(locations.releases.glob('r-*')):
        if count >= _CHROME_RELEASE_SCAN_LIMIT:
            return set()  # uniqueness cannot be established within the bound
        if not re.fullmatch(r'r-[0-9a-f]{24}', path.name) or path.is_symlink() or not path.is_dir():
            continue
        version = _chrome_worker_version(path.name)
        if version in versions:
            matches.setdefault(version, []).append(path)
    result = set()
    for version, paths in matches.items():
        if len(paths) != 1:
            continue
        path = paths[0]
        worker = f'service-worker-{path.name}.js'
        relative = Path('components/workspace-state/chrome-extension')
        try:
            release = verify_release(path)
            manifest = _load(path / relative / 'manifest.json', {})
            if ((relative / worker).as_posix() in release['files'] and manifest['version'] == version
                    and manifest['background']['service_worker'] == worker):
                result.add(worker)
        except (OSError, ValueError, TypeError, KeyError):
            continue
    return result


def _chrome_worker_aliases(bindings: dict[str, str], previous: dict, revision: str,
                           locations: Locations) -> dict[str, str]:
    """Keep registered worker URLs readable across installed release switches."""
    directory = locations.data / 'workspace-state/chrome-extension'
    source = locations.releases / 'current/components/workspace-state/chrome-extension'
    canonical = directory / f'service-worker-{revision}.js'
    destination = str(source / canonical.name)
    if bindings.get(str(canonical)) != destination or previous.get('mode') != 'release':
        return {}
    old_bindings = previous.get('bindings', {})
    prior = directory / f"service-worker-{previous.get('revision')}.js"
    if old_bindings.get(str(prior)) != str(source / prior.name):
        return {}

    # Only carry forward previously managed names. A cached registration can
    # also identify an exact missing URL from an earlier, pruned release. It
    # may create a new alias but can never replace an unowned file or symlink.
    candidates = {Path(target) for target, link in old_bindings.items()
                  if Path(target).parent == directory and _CHROME_WORKER_NAME.fullmatch(Path(target).name)
                  and Path(link).parent == source and _CHROME_WORKER_NAME.fullmatch(Path(link).name)}
    registrations = [entry for entry in _chrome_registration(locations) if entry['managed']]
    versions = {entry['registered_worker_version'] for entry in registrations if entry.get('registered_worker_version')}
    cached_workers = {entry['registered_worker'] for entry in registrations if entry.get('registered_worker')}
    known_versions = {_chrome_worker_version(_CHROME_WORKER_NAME.fullmatch(path.name).group(1))
                      for path in candidates | {canonical}}
    cached_workers |= _retained_chrome_workers(versions - known_versions, locations)
    for worker in cached_workers:
        path = directory / worker
        if not path.exists() and not path.is_symlink():
            candidates.add(path)
    candidates.discard(canonical)
    # Prioritize the most recently installed worker and registered URLs before
    # the bounded set of historical aliases (including currently closed profiles).
    ordered = sorted(candidates, key=lambda path: (
        path != prior, _chrome_worker_version(_CHROME_WORKER_NAME.fullmatch(path.name).group(1)) not in versions,
        path.name))
    return {str(path): destination for path in ordered[:_CHROME_WORKER_ALIAS_LIMIT]
            if str(path) not in bindings}


def install(revision: str, locations: Locations, *, profiles: tuple[str, ...] = (), development: bool = False,
            activation: str = 'pending', host_check: bool = True) -> dict:
    """Publish a release. `installation.json` is the installation receipt: with
    `activation='applied'` (a direct install) it also records when and on which
    boot the installation was applied; the next-login path records that in
    `_record_applied_installation` after the manager reload."""
    if not re.fullmatch(r'r-[0-9a-f]{24}', revision):
        raise ValueError('invalid release revision')
    if host_check:  # going back to a release that worked must never be blocked
        _require_host_configuration(locations)
    with _lock(locations):
        release_path = locations.releases / revision
        release = verify_release(release_path)
        containers = _containers(release, locations, profiles)
        bindings = _bindings(release, release_path, locations, profiles)
        if development:
            for target, link in list(bindings.items()):
                relative = Path(link).relative_to(locations.releases / 'current/components')
                component = next(item for item in release['manifest']['components'] if item['name'] == relative.parts[0])
                source = Path(release['components'][relative.parts[0]]['source']).joinpath(*relative.parts[1:])
                if source.exists():
                    bindings[target] = str(source)
                elif relative.as_posix().split('/', 1)[1] in {stamp['path'] for stamp in component.get('stamps', [])}:
                    bindings.pop(target)
        old = _pointer(locations, 'current')
        old_previous = _pointer(locations, 'previous')
        state_path = locations.releases / 'installation.json'
        previous_install = _load(state_path, {})
        old_bindings = previous_install.get('bindings', {})
        originals = dict(previous_install.get('originals', {}))
        old_containers = previous_install.get('containers', {})
        container_originals = {str(path): old_containers.get(str(path)) for path in containers}
        # A precise systemd unit mask is an intentional override of a recorded
        # release binding. Keep the canonical link in the receipt for recovery.
        masked = _preserved_unit_masks(previous_install, locations)
        for target in _changed_bindings(previous_install, locations):
            raise ValueError(f'installed path changed; preserved: {target}')
        worker_aliases = {} if development else _chrome_worker_aliases(bindings, previous_install, revision, locations)
        bindings.update(worker_aliases)
        for target in bindings:
            if target not in masked and _unit_mask(Path(target), locations):
                raise ValueError(f'unrecorded user unit mask; preserved: {target}')
            if target in masked and not _canonical_unit_binding(target, bindings[target], locations):
                raise ValueError(f'user unit mask requires a canonical release binding; preserved: {target}')
        masks = {target: bindings.get(target, link) for target, link in masked.items()}
        transaction = locations.releases / 'backups' / uuid.uuid4().hex
        changes = []

        def backup_path(path: Path) -> Path:
            backup = transaction / str(len(changes))
            backup.parent.mkdir(parents=True, exist_ok=True)
            _rename_preserving_mode(path, backup,
                                    on_moved=lambda original: changes.append((path, backup, original)))
            return backup

        inventory_path = locations.config / 'workspace-state/alerts.d/owned-systems.toml'
        inventory_source = release_path / 'components/workspace-state/config/owned-systems.toml'
        inventory_update = None
        if inventory_source.is_file():
            if inventory_path.is_symlink():
                raise ValueError('preserving symlinked inventory; migrate its authoritative target separately')
            current_text = inventory_path.read_text() if inventory_path.exists() else None
            inventory_update = _migrated_inventory_all(current_text if current_text is not None else inventory_source.read_text())
            if inventory_update == current_text:
                inventory_update = None
        if (old == release_path and previous_install.get('bindings') == bindings
                and previous_install.get('preserved_unit_masks', {}) == masks
                and previous_install.get('profiles', []) == list(profiles) and inventory_update is None
                and previous_install.get('mode') == ('development' if development else 'release')
                and all(path.is_dir() and not path.is_symlink() for path in containers)):
            return previous_install
        try:
            for path in sorted(containers):
                if path.is_symlink():
                    backup = backup_path(path)
                    container_originals[str(path)] = str(backup)
                    path.mkdir(parents=True)
                elif not path.exists():
                    changes.append((path, None, None))
                    path.mkdir(parents=True)
            for target in sorted(set(bindings) | set(old_bindings)):
                path = Path(target)
                if target in masks:
                    if not _unit_mask(path, locations):
                        raise ValueError(f'user unit mask changed during installation; preserved: {path}')
                    continue
                if _unit_mask(path, locations):
                    raise ValueError(f'user unit mask changed during installation; preserved: {path}')
                if target in worker_aliases and target not in old_bindings:
                    # A recovered cached URL adds a managed link only if the
                    # name is still free. Never back up and replace a new file.
                    path.symlink_to(bindings[target])
                    changes.append((path, None, None))
                    continue
                if path.is_symlink() and target in bindings and os.readlink(path) == bindings[target]:
                    continue
                backup = None
                if path.exists() or path.is_symlink():
                    backup = backup_path(path)
                else:
                    changes.append((path, None, None))
                if target in bindings:
                    if target not in old_bindings and backup is not None:
                        originals[target] = str(backup)
                    _symlink(path, bindings[target])
                elif target in originals:
                    original = Path(originals.pop(target))
                    if original.is_symlink():
                        _symlink(path, os.readlink(original))
                    elif original.is_dir():
                        shutil.copytree(original, path, symlinks=True)
                    else:
                        shutil.copy2(original, path)
            for old_container, original_path in old_containers.items():
                path = Path(old_container)
                if path in containers or not original_path:
                    continue
                backup_path(path)
                original = Path(original_path)
                if original.is_symlink():
                    _symlink(path, os.readlink(original))
                else:
                    shutil.copytree(original, path, symlinks=True)
            if inventory_update is not None:
                backup = None
                mode = 0o600
                if inventory_path.exists():
                    mode = stat.S_IMODE(inventory_path.stat().st_mode)
                    backup = backup_path(inventory_path)
                else:
                    changes.append((inventory_path, None, None))
                inventory_path.parent.mkdir(parents=True, exist_ok=True)
                inventory_path.write_text(inventory_update)
                inventory_path.chmod(mode)
            # The final pointer switch publishes all new component code together.
            if old and old != release_path:
                _symlink(locations.releases / 'previous', old.name)
            _symlink(locations.releases / 'current', revision)
            installed = {'revision': revision, 'mode': 'development' if development else 'release', 'profiles': list(profiles), 'bindings': bindings,
                         'preserved_unit_masks': masks,
                         'originals': originals, 'containers': container_originals, 'backup_directory': str(transaction), 'backups': {str(path): str(backup) for path, backup, _ in changes if backup is not None}, 'activation': activation,
                         'boot_id': _boot_id(), 'applied_at': _utc_now() if activation == 'applied' else None,
                         'previous': (old_previous.name if old_previous else None) if old == release_path else old.name if old else None}
            _json(state_path, installed)
        except BaseException:
            if old:
                _symlink(locations.releases / 'current', old.name)
            else:
                (locations.releases / 'current').unlink(missing_ok=True)
            if old_previous:
                _symlink(locations.releases / 'previous', old_previous.name)
            else:
                (locations.releases / 'previous').unlink(missing_ok=True)
            for index, (path, backup, original) in reversed(list(enumerate(changes))):
                if path.is_dir() and not path.is_symlink():
                    # A restored original may include read-only directories and
                    # files. Preserve the failed transaction's copy rather than
                    # attempting recursive deletion with insufficient rights.
                    discard = transaction / 'discard' / str(index)
                    discard.parent.mkdir(parents=True, exist_ok=True)
                    _rename_preserving_mode(path, discard)
                else:
                    path.unlink(missing_ok=True)
                if backup is not None:
                    _rename_preserving_mode(backup, path)
                    if original is not None:
                        _restore_directory_mode(path, original)
            raise
        return installed


@contextlib.contextmanager
def _activation_lock(locations: Locations):
    locations.releases.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (locations.releases / '.activation.lock').open('a') as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        yield


def _unit_quote(value: str | Path) -> str:
    return '"' + str(value).replace('\\', '\\\\').replace('"', '\\"').replace('%', '%%') + '"'


def _atomic_text(path: Path, text: str, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name('.' + path.name + '.' + uuid.uuid4().hex)
    try:
        temporary.write_text(text)
        temporary.chmod(mode)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _pending_record(path: Path) -> dict:
    details = path.lstat()
    if not stat.S_ISREG(details.st_mode) or details.st_uid != os.getuid() or details.st_mode & 0o077 or details.st_size > 65536:
        raise ValueError('pending release receipt must be a private regular file')
    value = json.loads(path.read_text())
    if not isinstance(value, dict) or value.get('schema_version') != 1 or not re.fullmatch(r'r-[0-9a-f]{24}', str(value.get('revision', ''))):
        raise ValueError('invalid pending release receipt')
    return value


def schedule(revision: str, locations: Locations, *, profiles: tuple[str, ...] = (), reload_manager: bool = False) -> dict:
    """Prepare next-login activation. Never starts/restarts any service."""
    with _activation_lock(locations), _lock(locations):
        if not re.fullmatch(r'r-[0-9a-f]{24}', revision):
            raise ValueError('invalid release revision')
        _require_host_configuration(locations)
        directory = locations.releases / revision
        verify_release(directory)
        helper = directory / 'components/workspace-state/scripts/desktop-release'
        if not helper.is_file():
            raise ValueError('scheduled release lacks its immutable activation helper')
        receipt = locations.releases / 'pending-install.json'
        command = ' '.join(_unit_quote(value) for value in ('/usr/bin/python3', '-I', helper, 'apply-pending', '--receipt', receipt))
        unit = ('[Unit]\nDescription=Apply a staged desktop release before the next graphical login\n'
                'DefaultDependencies=no\nAfter=basic.target\n'
                'Before=graphical-session-pre.target org.gnome.Shell@wayland.service org.gnome.Shell@x11.service wsctl-gnome-session.service\n'
                'PartOf=graphical-session.target\n\n[Service]\nType=oneshot\n'
                f'ExecStart={command}\nTimeoutStartSec=60s\nUMask=0077\n')
        dropin = '[Unit]\nWants=wsctl-release-activate.service\nAfter=wsctl-release-activate.service\n'
        files = {locations.config / 'systemd/user/wsctl-release-activate.service': unit}
        for name in ('org.gnome.Shell@wayland.service', 'org.gnome.Shell@x11.service', 'wsctl-gnome-session.service'):
            files[locations.config / f'systemd/user/{name}.d/40-wsctl-release-activation.conf'] = dropin
        backups = locations.releases / 'schedule-backups' / uuid.uuid4().hex
        changed = []
        old_receipt = receipt.read_bytes() if receipt.exists() else None
        try:
            for path, content in files.items():
                prior = None
                if path.exists() or path.is_symlink():
                    prior = backups / str(len(changed))
                    prior.parent.mkdir(parents=True, exist_ok=True)
                    if path.is_symlink():
                        prior.symlink_to(os.readlink(path))
                    else:
                        shutil.copy2(path, prior)
                changed.append((path, prior))
                _atomic_text(path, content)
            value = {'schema_version': 1, 'revision': revision, 'profiles': list(profiles),
                     'state': 'scheduled', 'attempts': 0,
                     'locations': {key: str(getattr(locations, key)) if getattr(locations, key) is not None else None
                                   for key in ('home', 'data', 'config', 'state', 'prefix', 'runtime')},
                     'unit_backups': {str(path): str(prior) for path, prior in changed if prior is not None}}
            _json(receipt, value)
        except BaseException:
            for path, prior in reversed(changed):
                path.unlink(missing_ok=True)
                if prior is not None:
                    if prior.is_symlink(): _symlink(path, os.readlink(prior))
                    else: shutil.copy2(prior, path)
            if old_receipt is not None:
                _atomic_text(receipt, old_receipt.decode(), 0o600)
            else:
                receipt.unlink(missing_ok=True)
            raise
    if reload_manager:
        _reload_user_manager()
    return value


def _reload_user_manager() -> None:
    result = subprocess.run(['systemctl', '--user', 'daemon-reload'], capture_output=True, text=True, timeout=5)
    if result.returncode:
        raise RuntimeError('user-manager definition reload failed: ' + result.stderr.strip())


def _activation_blockers(locations: Locations) -> list[str]:
    blockers = []
    for unit in ('org.gnome.Shell@wayland.service', 'org.gnome.Shell@x11.service', 'wsctl-gnome-session.service'):
        try:
            result = subprocess.run(['systemctl', '--user', 'show', '--property=LoadState', '--property=ActiveState', '--property=MainPID', unit],
                                    capture_output=True, text=True, timeout=2)
            values = dict(line.split('=', 1) for line in result.stdout.splitlines() if '=' in line)
            if values.get('LoadState') == 'not-found':
                continue
            if result.returncode or not values:
                blockers.append(f'cannot verify {unit}')
            elif int(values.get('MainPID', '0')) > 0:
                blockers.append(f'{unit} still has a running process')
        except (OSError, ValueError, subprocess.TimeoutExpired) as error:
            blockers.append(str(error))
    try:
        shell = subprocess.run(['gdbus', 'call', '--session', '--dest', 'org.freedesktop.DBus',
                                '--object-path', '/org/freedesktop/DBus', '--method',
                                'org.freedesktop.DBus.NameHasOwner', 'org.gnome.Shell'],
                               capture_output=True, text=True, timeout=1)
        if shell.returncode or shell.stdout.strip() not in {'(false,)', '(true,)'}:
            blockers.append('cannot verify the Shell bus owner')
        elif shell.stdout.strip() == '(true,)':
            blockers.append('a GNOME Shell process still owns its session bus name')
    except (OSError, subprocess.TimeoutExpired) as error:
        blockers.append(str(error))
    # A receipt also protects a coordinator registered outside the expected unit.
    root = (locations.runtime or locations.state / 'runtime') / 'workspace-state'
    coordinator = _coordinator_state(root / 'coordinator-build.json')
    if coordinator.get('pid'):
        blockers.append('a registered coordinator process is still alive')
    return blockers


def _applied_installation_matches(value: dict, state: dict, current: Path | None, locations: Locations) -> bool:
    """An applied receipt proves installation, never that every process reloaded."""
    expected = {key: str(getattr(locations, key)) if getattr(locations, key) is not None else None
                for key in ('home', 'data', 'config', 'state', 'prefix', 'runtime')}
    return bool(current and value.get('state') == 'applied' and value.get('locations') == expected
                and value.get('revision') == value.get('installed_revision') == current.name
                and state.get('revision') == current.name and state.get('mode') == 'release'
                and state.get('profiles', []) == value.get('profiles', []))


def _record_applied_installation(locations: Locations, value: dict) -> None:
    # Repair old successful receipts as well as a crash between the two atomic
    # writes. Do not relabel a later install/rollback or touch live services.
    with _lock(locations):
        current = _pointer(locations, 'current')
        path = locations.releases / 'installation.json'
        state = _load(path, {})
        if not _applied_installation_matches(value, state, current, locations):
            return
        verify_release(current)
        if _changed_bindings(state, locations):
            return
        if state.get('activation') != 'applied':
            _json(path, {**state, 'activation': 'applied', 'applied_at': _utc_now(), 'boot_id': _boot_id()})


def apply_pending(locations: Locations, *, blocker_reader: Callable[[Locations], list[str]] = _activation_blockers, reload_manager: bool = False) -> dict:
    """Transactional pre-login application; failure leaves the old desktop usable."""
    receipt = locations.releases / 'pending-install.json'
    with _activation_lock(locations):
        if not receipt.exists():
            return {'state': 'none'}
        value = _pending_record(receipt)
        expected = {key: str(getattr(locations, key)) if getattr(locations, key) is not None else None
                    for key in ('home', 'data', 'config', 'state', 'prefix', 'runtime')}
        if value.get('locations') != expected:
            raise ValueError('pending release belongs to different installation roots')
        if value.get('state') == 'applied':
            _record_applied_installation(locations, value)
            return value
        blockers = blocker_reader(locations)
        if blockers:
            value.update(state='waiting', error='; '.join(blockers))
            _json(receipt, value)
            raise ActivationDeferred(value)
        value.update(state='applying', attempts=int(value.get('attempts', 0)) + 1)
        _json(receipt, value)
        try:
            current = _pointer(locations, 'current')
            if value.get('installed_revision') == value['revision'] and current and current.name == value['revision']:
                verify_release(current)
                installed = {'revision': current.name}
            else:
                installed = install(value['revision'], locations, profiles=tuple(value.get('profiles', [])))
        except Exception as error:
            value.update(state='failed', error=str(error))
            _json(receipt, value)
            raise
        value.update(state='installed-pending-reload', installed_revision=installed['revision'])
        _json(receipt, value)
        if reload_manager:
            try:
                _reload_user_manager()
            except Exception as error:
                value.update(error=str(error), failure_phase='manager-reload')
                _json(receipt, value)
                raise
        value.update(state='applied')
        value.pop('failure_phase', None)
        value.pop('error', None)
        _json(receipt, value)
        _record_applied_installation(locations, value)
        return {**value, 'retention': prune_releases(locations)}


KEEP_NEWEST_RELEASES = 3
_REVISION = re.compile(r'r-[0-9a-f]{24}')
# What a probe says when the thing is simply not running: no bus owner, no such
# service, no socket or receipt. Anything else (timeouts, refusals, garbage) is unknown.
_NOT_RUNNING = ('no running companion endpoints', 'expired process or boot', 'No such file',
                'ServiceUnknown', 'NameHasNoOwner', 'was not provided by any', 'has no owner')


def _revisions_in(path: str | Path, releases: Path) -> set[str]:
    try:
        relative = Path(os.path.abspath(path)).relative_to(releases)
    except ValueError:
        return set()
    return {part for part in relative.parts[:1] if _REVISION.fullmatch(part)}


def _running_revisions(release: dict, locations: Locations, runtime_reader: Callable[[dict], dict]) -> set[str] | None:
    """Revisions of running components, or None when any of them cannot be read."""
    root = (locations.runtime or locations.state / 'runtime') / 'workspace-state'
    deadline = time.monotonic() + 8
    found: set[str] = set()
    specs = []
    for component in release['manifest']['components']:
        specs.append(component)
        specs.extend(component.get('probes', []))
    for spec in specs:
        if not spec.get('runtime'):
            continue
        try:
            if time.monotonic() >= deadline:
                return None
            runtime = runtime_reader({**spec['runtime'], '_deadline': deadline, 'runtime_directory': str(root)})
        except (OSError, ValueError, RuntimeError, SyntaxError, subprocess.TimeoutExpired):
            return None
        if runtime.get('unavailable') is not None:
            # Nothing running is a reading; a partial or failed answer is not.
            # Every endpoint of the component must be known not to run; one unclear answer
            # makes the whole reading unknown.
            answers = runtime.get('errors') or [runtime['unavailable']]
            if runtime.get('instances') or not all(any(text in str(answer) for text in _NOT_RUNNING)
                                                   for answer in answers):
                return None
            continue
        if runtime.get('mixed_builds'):
            found.update(runtime.get('revisions', []))
        found.add(str((runtime.get('build') or {}).get('revision')))
    return {value for value in found if _REVISION.fullmatch(value)}


def prune_releases(locations: Locations, *, keep: int = KEEP_NEWEST_RELEASES,
                   runtime_reader: Callable[[dict], dict] | None = None) -> dict:
    """Delete old staged releases. Never raises: the installation it follows already succeeded.

    Kept: current, previous, a release still scheduled, every installed binding
    target, every running component's release, and the `keep` newest. Any state
    that cannot be read skips the whole pass. `backups/` is not touched.
    """
    removed: list[str] = []
    try:
        with _lock(locations):
            releases = locations.releases.resolve()
            candidates = {path.name: path for path in releases.iterdir()
                          if _REVISION.fullmatch(path.name) and path.is_dir() and not path.is_symlink()}
            current, previous = _pointer(locations, 'current'), _pointer(locations, 'previous')
            if current is None:
                return {'removed': [], 'skipped': 'no current release'}
            state = _diagnostic_json(locations.releases / 'installation.json')
            pending = _diagnostic_json(locations.releases / 'pending-install.json')
            if '_read_error' in state or '_read_error' in pending:
                return {'removed': [], 'skipped': 'installation state unreadable'}
            protected = {current.name, previous.name if previous else None, state.get('revision'), state.get('previous')}
            if pending.get('state') != 'applied':
                protected.add(pending.get('revision'))
            for link in state.get('bindings', {}).values():
                protected |= _revisions_in(link, releases)
            # A directory without release.json is an interrupted removal or staging: it
            # is never one of the newest and is cleaned like any unprotected release.
            complete = [path for path in candidates.values() if (path / 'release.json').is_file()]
            newest = sorted(complete, key=lambda path: (path / 'release.json').stat().st_mtime_ns, reverse=True)
            protected |= {path.name for path in newest[:max(0, keep)]}
            doomed = sorted(name for name in candidates if name not in protected)
            if not doomed:
                return {'removed': [], 'skipped': None}
            running = _running_revisions(verify_release(current), locations, runtime_reader or _runtime_state)
            if running is None:
                return {'removed': [], 'skipped': 'running builds unreadable'}
            failed = []
            for name in doomed:
                if name in running:
                    continue
                path = candidates[name]
                try:
                    for entry in path.rglob('*'):
                        if entry.is_dir() and not entry.is_symlink():
                            entry.chmod(0o755)
                    path.chmod(0o755)
                    shutil.rmtree(path)
                except OSError:
                    failed.append(name)  # a later pass finishes it; the rest continue
                    continue
                removed.append(name)
            return {'removed': removed, 'skipped': None, **({'failed': failed} if failed else {})}
    except (OSError, ValueError, RuntimeError, KeyError) as error:
        return {'removed': removed, 'skipped': str(error)}


def rollback(locations: Locations) -> dict:
    previous = _pointer(locations, 'previous')
    if previous is None:
        raise ValueError('no previous installed release')
    state = _load(locations.releases / 'installation.json', {})
    return install(previous.name, locations, profiles=tuple(state.get('profiles', [])),
                   activation='applied', host_check=False)


def _migrated_inventory(original: str) -> str:
    tomllib.loads(original)
    blocks = re.split(r'(?=^\[\[sources\]\]\s*$)', original, flags=re.MULTILINE)
    changed = False
    old_uuid = 'input-source-popup-guard@sagecat.local'
    new_uuid = 'input-source-popup-guard-v2@sagecat.local'
    old_source = '~/.local/share/gnome-shell/extensions/' + old_uuid
    new_source = '~/.local/share/gnome-shell/extensions/' + new_uuid
    for index, block in enumerate(blocks):
        if not block.startswith('[[sources]]'):
            continue
        entry = tomllib.loads(block).get('sources', [{}])[0]
        if (entry.get('id') != 'input-source-popup-guard' or entry.get('kind') != 'gnome-extension'
                or entry.get('ownership') != 'first-party'
                or entry.get('uuid') not in {old_uuid, new_uuid}):
            continue
        for key, old, new in (('uuid', old_uuid, new_uuid), ('source_ref', old_source, new_source)):
            if entry.get(key) != old:
                continue
            pattern = r'(^\s*' + key + r'\s*=\s*)(["\'])' + re.escape(old) + r'\2'
            block, count = re.subn(pattern,
                lambda match: match[1] + match[2] + new + match[2], block, count=1, flags=re.MULTILINE)
            changed = changed or bool(count)
        blocks[index] = block
    if not changed:
        return original
    updated = ''.join(blocks)
    tomllib.loads(updated)
    return updated


_CHECKPOINT_SOURCE = (
    '[[sources]]\nid = "workspace-checkpoint"\nlabel = "Workspace checkpoint"\nkind = "systemd"\n'
    'unit = "wsctl-checkpoint.service"\nexpected = "on-demand"\nownership = "first-party"\n'
    'source_ref = "~/Projects/ubuntu-workspace/workspace-state/src/workspace_state/cli.py"\n')


def _with_checkpoint_source(original: str) -> str:
    """Add the periodic checkpoint unit to an inventory of ours that lacks it.

    Only an inventory that already lists first-party wsctl units is ours to extend;
    a custom file keeps exactly what it has. Everything present is kept verbatim.
    """
    sources = tomllib.loads(original).get('sources', [])
    units = {entry.get('unit') for entry in sources if isinstance(entry, dict)}
    ours = any(entry.get('ownership') == 'first-party' and str(entry.get('unit', '')).startswith('wsctl-')
               for entry in sources if isinstance(entry, dict))
    if not ours or 'wsctl-checkpoint.service' in units:
        return original
    updated = original + ('' if original.endswith('\n') or not original else '\n') + '\n' + _CHECKPOINT_SOURCE
    tomllib.loads(updated)
    return updated


def _replace_inventory(path: Path, updated: str) -> None:
    temporary = path.with_name('.' + path.name + '.' + uuid.uuid4().hex)
    try:
        temporary.write_text(updated)
        temporary.chmod(stat.S_IMODE(path.stat().st_mode))
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


_INVENTORY_MIGRATIONS = ((_migrated_inventory, '.before-input-guard-v2'),
                         (_with_checkpoint_source, '.before-checkpoint-source'))


def _migrated_inventory_all(original: str) -> str:
    """Every known migration, one after the other."""
    for migrate, _suffix in _INVENTORY_MIGRATIONS:
        original = migrate(original)
    return original


def migrate_inventory(path: Path) -> bool:
    """Migrate known owned UUID/source values, retaining comments/custom paths."""
    if not path.exists():
        return False
    original = path.read_text()
    updated = _migrated_inventory_all(original)
    if updated == original:
        return False
    # Each backup holds the file as it was before this run, whichever migrations apply.
    suffixes, text = [], original
    for migrate, suffix in _INVENTORY_MIGRATIONS:
        step = migrate(text)
        if step != text:
            suffixes.append(suffix)
        text = step
    for suffix in suffixes:
        backup = path.with_name(path.name + suffix)
        if not backup.exists():
            shutil.copy2(path, backup)
    _replace_inventory(path, updated)
    return True


def _runtime_state(spec: dict) -> dict:
    # Runtime probes share an absolute deadline, including every companion endpoint.
    deadline = min(float(spec.get('_deadline', time.monotonic() + 2)), time.monotonic() + 2)
    def remaining():
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError('runtime diagnostic deadline exceeded')
        return left
    if spec.get('kind') == 'coordinator':
        return _coordinator_state(Path(spec['runtime_directory']) / 'coordinator-build.json')
    if spec.get('kind') in {'chrome', 'native-host', 'vscode'}:
        if spec['kind'] == 'vscode':
            from .vscode import _request
            directory = Path(spec.get('runtime_directory', str(Locations.environment().runtime / 'workspace-state'))) / 'vscode'
            paths = sorted(directory.glob('*.sock'))
            if len(paths) > 64:
                return {'unavailable': 'too many VS Code endpoints to verify within the diagnostic budget'}
            request = lambda path: _request(path, 'state', timeout=min(1, remaining()))
        else:
            from .browser import _request_path, _host_paths
            paths = _host_paths()
            if len(paths) > 32:
                return {'unavailable': 'too many Chrome endpoints to verify within the diagnostic budget'}
            request = lambda path: _request_path(path, 'ping', timeout=min(1, remaining()))
        values, errors = [], []
        for path in paths:
            try:
                remaining()
                value = request(path)
                if not isinstance(value, dict):
                    raise ValueError('invalid companion diagnostic response')
                values.append(value)
            except OSError as error:
                # Match VS Code's live-state discovery: a vanished or refused
                # endpoint may remain after an abrupt editor shutdown. It
                # cannot identify a running companion, nor invalidate others.
                if spec['kind'] != 'vscode' or error.errno not in {errno.ENOENT, errno.ECONNREFUSED}:
                    errors.append(str(error))
            except (ValueError, RuntimeError) as error:
                errors.append(str(error))
            if time.monotonic() >= deadline:
                errors.append('runtime diagnostic deadline exceeded')
                break
        if errors:
            return {'unavailable': '; '.join(errors)[:500], 'instances': len(values), 'errors': errors}
        if spec.get('kind') == 'native-host':
            values = [{'build': value.get('native_host_build', {})} for value in values]
        return _combined_runtime(values)
    # No Eval, activation, or private Shell calls.
    result = subprocess.run(['gdbus', 'call', '--session', '--dest', spec['destination'],
                             '--object-path', spec['path'], '--method', spec['interface'] + '.GetState'],
                            capture_output=True, text=True, timeout=remaining())
    if result.returncode:
        return {'unavailable': result.stderr.strip()[:300]}
    value = ast.literal_eval(result.stdout.strip())
    state = json.loads(value[0])
    return state if isinstance(state, dict) else {'unavailable': 'invalid runtime state'}


def _process_start(pid: int) -> str:
    fields = Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()
    return str(int(fields[19]))


def _boot_id() -> str:
    return Path('/proc/sys/kernel/random/boot_id').read_text().strip()


def record_coordinator_build(login_key: str) -> dict:
    """Called by the coordinator itself; never infers another process's build."""
    root = Locations.environment().runtime / 'workspace-state'
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    details = root.lstat()
    if not stat.S_ISDIR(details.st_mode) or details.st_uid != os.getuid() or details.st_mode & 0o077:
        raise ValueError('coordinator receipt directory is not private')
    value = {'schema_version': 1, 'pid': os.getpid(), 'start_tick': _process_start(os.getpid()),
             'boot_id': _boot_id(), 'login_key': str(login_key), 'build': build_fingerprint()}
    _json(root / 'coordinator-build.json', value)
    return value


def _coordinator_state(path: Path) -> dict:
    try:
        details = path.lstat()
        if not stat.S_ISREG(details.st_mode) or details.st_uid != os.getuid() or details.st_mode & 0o077 or details.st_size > 32768:
            raise ValueError('coordinator receipt is not a private regular file')
        value = json.loads(path.read_text())
        if not isinstance(value, dict) or not isinstance(value.get('build'), dict) or value.get('schema_version') != 1 or type(value.get('pid')) is not int or value['pid'] <= 1:
            raise ValueError('invalid coordinator receipt')
        if value.get('boot_id') != _boot_id() or value.get('start_tick') != _process_start(value['pid']):
            raise ValueError('coordinator receipt belongs to an expired process or boot')
        return {'build': value.get('build', {}), 'pid': value['pid'], 'login_key': value.get('login_key')}
    except (OSError, ValueError, IndexError) as error:
        return {'unavailable': str(error)}


def _combined_runtime(values: list[dict]) -> dict:
    if not values:
        return {'unavailable': 'no running companion endpoints'}
    revisions = {(value.get('build') or {}).get('revision') for value in values}
    protocols = {value.get('protocol_version', value.get('version')) for value in values}
    capabilities = set.intersection(*(set(value.get('capabilities', [])) for value in values))
    return {'build': {'revision': next(iter(revisions)) if len(revisions) == 1 else None},
            'revisions': sorted(str(item) for item in revisions if item),
            'protocol_version': next(iter(protocols)) if len(protocols) == 1 else None,
            'capabilities': sorted(capabilities), 'instances': len(values),
            'mixed_builds': len(revisions) > 1,
            'activation_pending': any(value.get('activation_pending') is True for value in values)}


def _diagnostic_json(path: Path) -> dict:
    try:
        value = _load(path, {})
        return value if isinstance(value, dict) else {'_read_error': 'expected a JSON object'}
    except (OSError, ValueError) as error:
        return {'_read_error': str(error)}


def _chrome_registration(locations: Locations, installed_revision: str | None = None) -> list[dict]:
    expected = locations.data / 'workspace-state/chrome-extension'
    result = []
    for path in sorted((locations.config / 'google-chrome').glob('*/Preferences'))[:32]:
        try:
            if path.stat().st_size > 32 * 1024 * 1024:
                continue
            value = json.loads(path.read_text())
            entry = value.get('extensions', {}).get('settings', {}).get('gnccboicpdhhhpdcogeleiegokieocmn', {})
            registered = entry.get('path')
            if not registered:
                continue
            managed = Path(registered).absolute() == expected.absolute() and not expected.is_symlink()
            version = (entry.get('service_worker_registration_info') or {}).get('version')
            if not isinstance(version, str) or not re.fullmatch(r'[0-9]{1,5}(\.[0-9]{1,5}){0,3}', version) or any(int(part) > 65535 for part in version.split('.')):
                version = None
            worker = (entry.get('manifest') or {}).get('background', {}).get('service_worker')
            match = _CHROME_WORKER_NAME.fullmatch(worker) if isinstance(worker, str) else None
            # A manifest can describe different code from the registered worker.
            # Only use an exact generated URL when its registered version agrees.
            if not match or _chrome_worker_version(match.group(1)) != version:
                worker = None
            stale = bool(managed and version and installed_revision and
                         _chrome_worker_version(installed_revision) != version)
            action = None
            if not managed:
                action = ('Re-register Load unpacked from the managed directory using the unchanged manifest key/ID; '
                          'reloading the checkout path cannot activate this release.')
            elif stale:
                action = ('Chrome has an older worker registration. If the companion is unavailable, open Chrome '
                          'and use Reload in chrome://extensions when restoration is idle.')
            result.append({'profile': path.parent.name, 'registered_path': registered, 'managed_path': str(expected),
                           'managed': managed, 'registered_worker_version': version, 'registered_worker': worker,
                           'registration_stale': stale, 'activation_action': action})
        except (OSError, ValueError, TypeError, AttributeError):
            continue
    return result


def _host_config_report(locations: Locations) -> dict:
    config = host_config.load(locations.config / 'workspace-state/host.toml')
    return {'path': str(config.path), 'present': config.present, 'error': config.error,
            'drives': [drive.stage for drive in config.drives]}


def doctor(manifest_path: Path, source_root: Path, locations: Locations,
           *, runtime_reader: Callable[[dict], dict] = _runtime_state) -> dict:
    manifest = load_manifest(manifest_path)
    source_error = None
    stale_components: dict[str, str] = {}
    try:
        source, _ = _inventory(manifest, source_root, stale_components)
    except (OSError, ValueError) as error:
        source, source_error = {}, str(error)
    current = _pointer(locations, 'current')
    integrity_error = None
    try:
        installed = verify_release(current) if current else None
    except (OSError, ValueError) as error:
        installed, integrity_error = None, str(error)
    state = _diagnostic_json(locations.releases / 'installation.json')
    runtime_root = (locations.runtime or locations.state / 'runtime') / 'workspace-state'
    deadline = time.monotonic() + 8
    pending = _diagnostic_json(locations.releases / 'pending-install.json')
    scheduled = None
    if pending.get('state') != 'applied' and re.fullmatch(r'r-[0-9a-f]{24}', str(pending.get('revision', ''))):
        try:
            scheduled = verify_release(locations.releases / pending['revision'])
        except (OSError, ValueError) as error:
            pending = {**pending, 'integrity_error': str(error)}
    entries = []
    diagnostics = []
    for component in manifest['components']:
        diagnostics.append(component)
        diagnostics.extend({**probe, 'name': component['name'] + '/' + probe['name'], 'owner': component['name']} for probe in component.get('probes', []))
    for component in diagnostics:
        name = component['name']
        owner = component.get('owner', name)
        runtime = {}
        if component.get('runtime'):
            try:
                if time.monotonic() >= deadline:
                    raise TimeoutError('overall runtime diagnostic deadline exceeded')
                runtime = runtime_reader({**component['runtime'], '_deadline': deadline, 'runtime_directory': str(runtime_root)})
            except (OSError, ValueError, RuntimeError, SyntaxError, subprocess.TimeoutExpired) as error:
                runtime = {'unavailable': str(error)}
        revision = (runtime.get('build') or {}).get('revision')
        known = revision not in {None, '', 'development', 'unknown'}
        owner_definition = next(item for item in manifest['components'] if item['name'] == owner)
        installed_revision = installed['revision'] if owner_definition.get('install') and installed and owner in installed['components'] and not (component.get('profile') and component['profile'] not in state.get('profiles', [])) and state.get('mode') != 'development' else None
        capabilities = runtime.get('capabilities')
        missing = sorted(set(component.get('capabilities', [])) - set(capabilities)) if isinstance(capabilities, list) and all(isinstance(value, str) for value in capabilities) else None
        running_protocol = runtime.get('protocol_version', runtime.get('interface_version'))
        required_protocol = component.get('protocol')
        entries.append({'component': name, 'source': {key: value for key, value in source.get(owner, {}).items() if key != 'files'} or None,
                        'source_matches_installed': (source.get(owner, {}).get('content_digest') == (installed or {}).get('components', {}).get(owner, {}).get('content_digest')) if owner in source and installed and owner in installed['components'] else None,
                        'scheduled_revision': scheduled['revision'] if scheduled and owner in scheduled['components'] else None,
                        'source_matches_scheduled': (source.get(owner, {}).get('content_digest') == scheduled['components'].get(owner, {}).get('content_digest')) if scheduled and owner in source and owner in scheduled['components'] else None,
                        'installed_revision': installed_revision, 'running_revision': revision if known else None,
                        'running_identity': 'known' if known else 'unknown',
                        'pending_activation': installed_revision is not None and (not known or revision != installed_revision),
                        'required_protocol': required_protocol, 'running_protocol': running_protocol,
                        'protocol_compatible': (running_protocol >= required_protocol) if type(running_protocol) is int and type(required_protocol) is int else None,
                        'required_capabilities': component.get('capabilities', []), 'missing_capabilities': missing,
                        'runtime': {key: value for key, value in runtime.items() if key in {
                            'build', 'capabilities', 'protocol_version', 'interface_version', 'unavailable',
                            'instances', 'mixed_builds', 'activation_pending', 'enabled', 'enable_epoch', 'recovery_pending', 'pid', 'login_key'}}})
    runtime_root = (locations.runtime or locations.state / 'runtime') / 'workspace-state'
    status = _diagnostic_json(runtime_root / 'login-hud-status.json')
    operation = _diagnostic_json(runtime_root / 'current-operation.json')
    checkpoint = _diagnostic_json(locations.data / 'workspace-state/snapshots/current.json')
    changed = _changed_bindings(state, locations)
    masked = _preserved_unit_masks(state, locations)
    # The receipt is installation.json: a direct install records itself as applied,
    # the next-login path records it after the manager reload.
    direct = bool(current and state.get('activation') == 'applied' and state.get('applied_at')
                  and state.get('revision') == current.name and state.get('mode') in {'release', 'development'})
    applied = bool(installed and not changed and (_applied_installation_matches(pending, state, current, locations) or direct))
    receipt = {'revision': state.get('revision'), 'activation': state.get('activation'), 'applied_at': state.get('applied_at'),
               'boot_id': state.get('boot_id'), 'matches_current': bool(current and state.get('revision') == current.name),
               'same_boot': state.get('boot_id') == _boot_id() if state.get('boot_id') else None} if state else None
    return {'schema_version': SCHEMA_VERSION, 'python_build': build_fingerprint(),
            'source_error': source_error, 'stale_components': stale_components, 'installed_integrity_error': integrity_error,
            'scheduled_revision': pending.get('revision') if pending.get('state') != 'applied' else None,
            'installation_activation': 'applied' if applied else ('unknown' if state.get('activation') == 'applied' else state.get('activation', 'unknown')),
            'installation_activation_recorded': state.get('activation'),
            'applied_receipt_matches_installation': applied, 'receipt': receipt,
            'pending_install': pending or None, 'activation_pending': bool(pending and pending.get('state') != 'applied'),
            'mode': state.get('mode', 'uninstalled'), 'current': current.name if current else None, 'previous': (_pointer(locations, 'previous') or Path('')).name or None,
            'components': entries, 'changed_installed_paths': changed, 'preserved_unit_masks': masked, 'host_config': _host_config_report(locations),
            'stored_releases': sum(1 for path in locations.releases.glob('r-*') if _REVISION.fullmatch(path.name)) if locations.releases.is_dir() else 0,
            'backup_directories': sum(1 for _ in (locations.releases / 'backups').iterdir()) if (locations.releases / 'backups').is_dir() else 0,
            'chrome_registration': _chrome_registration(locations, installed['revision'] if installed else None),
            'operation_context': operation.get('operation_context', status.get('operation_context')), 'operation_state': status.get('operation_state'),
            'checkpoint_version': checkpoint.get('version'),
            'diagnostic_errors': {name: value['_read_error'] for name, value in
                                  {'installation': state, 'status': status, 'operation': operation, 'checkpoint': checkpoint}.items() if '_read_error' in value}, 'activation': ('release installation scheduled for next graphical login; current session is not restarted'
                                                 if pending and pending.get('state') != 'applied' else
                                                 'release installation applied; component running revisions must be checked separately' if applied else
                                                 'no release installation scheduled; runtime reload or next login may still be needed')}


def summarize(info: dict) -> tuple[str, int]:
    """One line and an exit code from a doctor report: 0 healthy, 1 warning, 2 error."""
    errors, warnings = [], []
    if info.get('installed_integrity_error'):
        errors.append('installed release damaged')
    if info.get('changed_installed_paths'):
        errors.append(f"{len(info['changed_installed_paths'])} installed path(s) changed")
    if info.get('preserved_unit_masks'):
        warnings.append('user unit masks preserved: ' + ', '.join(sorted(Path(path).name for path in info['preserved_unit_masks'])))
    if (info.get('host_config') or {}).get('error'):
        errors.append('host.toml invalid')
    if info.get('diagnostic_errors'):
        errors.append('unreadable: ' + ', '.join(sorted(info['diagnostic_errors'])))
    components = info.get('components', [])
    if any(item.get('protocol_compatible') is False or item.get('missing_capabilities') for item in components):
        errors.append('a running component is incompatible')
    if info.get('mode') == 'uninstalled':
        warnings.append('no release installed')
    if info.get('activation_pending'):
        warnings.append(f"release {info.get('scheduled_revision') or 'scheduled'} waits for the next login")
    elif info.get('installation_activation') != 'applied' and info.get('mode') != 'uninstalled':
        warnings.append('installation not applied')
    behind = [item['component'] for item in components
              if item.get('running_identity') == 'known' and item.get('installed_revision')
              and item.get('running_revision') != item['installed_revision']]
    if behind:
        warnings.append(f'{len(behind)} component(s) run an older build')
    if any((item.get('runtime') or {}).get('mixed_builds') for item in components):
        warnings.append('mixed running builds')
    if info.get('source_error'):
        warnings.append('source unreadable')
    if info.get('stale_components'):
        warnings.append('stale source component(s)')
    receipt = info.get('receipt') or {}
    state = 'error' if errors else 'warning' if warnings else 'ok'
    parts = [f"release {info.get('current') or 'none'}"]
    if receipt.get('applied_at'):
        parts.append(f"applied {receipt['applied_at']}")
    parts.append(f"{info.get('stored_releases', 0)} stored")
    line = f"{state}: " + ', '.join(parts) + ''.join('; ' + item for item in errors + warnings)
    return line, 2 if errors else 1 if warnings else 0


def _default_manifest() -> Path:
    return Path(__file__).resolve().parents[2] / 'config/desktop-release.toml'


def _command(args) -> int:
    locations = Locations.environment()
    if args.deployment_action == 'apply-pending' and args.receipt:
        receipt = Path(args.receipt)
        pending = _pending_record(receipt)
        locations = Locations(**{key: Path(value) if value is not None else None for key, value in pending['locations'].items()})
        if receipt.absolute() != locations.releases / 'pending-install.json':
            raise ValueError('pending receipt path does not match its installation roots')
    manifest = Path(args.manifest).expanduser()
    source_root = Path(args.source_root).expanduser() if args.source_root else manifest.resolve().parents[2]
    if not args.source_root and len(manifest.resolve().parents) > 3:
        packaged = _load(manifest.resolve().parents[3] / 'release.json', {})
        original = packaged.get('components', {}).get('workspace-state', {}).get('source')
        if original:
            source_root = Path(original).parent
    if args.deployment_action in {'dev-link', 'deploy'}:
        release = stage(manifest, source_root, locations)
        result = (install(release['revision'], locations, profiles=tuple(args.profile), development=True, activation='applied')
                  if args.deployment_action == 'dev-link' else schedule(release['revision'], locations, profiles=tuple(args.profile), reload_manager=True))
    elif args.deployment_action == 'schedule':
        result = schedule(args.revision, locations, profiles=tuple(args.profile), reload_manager=not args.no_daemon_reload)
    elif args.deployment_action == 'apply-pending':
        try:
            result = apply_pending(locations, reload_manager=True)
        except ActivationDeferred as error:
            # A dependency may run this helper again while the desktop is live.
            # Successful deferral is not an installation: retain the waiting
            # receipt and report it explicitly without failing the systemd unit.
            result = {**error.pending, 'deferred': True}
    elif args.deployment_action == 'stage':
        result = stage(manifest, source_root, locations)
        result = {'revision': result['revision'], 'components': list(result['components']), 'installed': False}
    elif args.deployment_action == 'install':
        blockers = _activation_blockers(locations)
        if blockers:
            raise RuntimeError('use deployment schedule while a desktop/coordinator is active: ' + '; '.join(blockers))
        result = install(args.revision, locations, profiles=tuple(args.profile), activation='applied')
        result = {**result, 'retention': prune_releases(locations)}
    elif args.deployment_action == 'rollback':
        blockers = _activation_blockers(locations)
        if blockers:
            raise RuntimeError('schedule the previous revision while a desktop/coordinator is active: ' + '; '.join(blockers))
        result = rollback(locations)
    elif args.deployment_action == 'migrate-inventory':
        path = Path(args.path) if args.path else locations.config / 'workspace-state/alerts.d/owned-systems.toml'
        result = {'changed': migrate_inventory(path), 'path': str(path)}
    elif args.deployment_action == 'fingerprint':
        result = build_fingerprint()
    else:
        result = doctor(manifest, source_root, locations)
        if args.summary:
            line, code = summarize(result)
            print(line)
            return code
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


def add_parser(subparsers):
    parser = subparsers.add_parser('deployment', help='stage, install, inspect or roll back desktop releases')
    parser.add_argument('--manifest', default=str(_default_manifest()))
    parser.add_argument('--source-root')
    commands = parser.add_subparsers(dest='deployment_action', required=True)
    doctor_parser = commands.add_parser('doctor')
    doctor_parser.add_argument('--summary', action='store_true', help='print one line; exit 0 healthy, 1 warning, 2 error')
    doctor_parser.set_defaults(func=_command)
    for name in ('stage', 'rollback', 'fingerprint'):
        commands.add_parser(name).set_defaults(func=_command)
    install_parser = commands.add_parser('install')
    install_parser.add_argument('revision')
    install_parser.add_argument('--profile', action='append', default=[], choices=['host'])
    install_parser.add_argument('--host-integration', action='append_const', const='host', dest='profile')
    install_parser.set_defaults(func=_command)
    scheduled = commands.add_parser('schedule', help='apply before the next graphical login, without restarting this session')
    scheduled.add_argument('revision')
    scheduled.add_argument('--profile', action='append', default=[], choices=['host'])
    scheduled.add_argument('--host-integration', action='append_const', const='host', dest='profile')
    scheduled.add_argument('--no-daemon-reload', action='store_true')
    scheduled.set_defaults(func=_command)
    apply = commands.add_parser('apply-pending')
    apply.add_argument('--receipt')
    apply.set_defaults(func=_command)
    deploy = commands.add_parser('deploy', help='stage and schedule one coherent production release')
    deploy.add_argument('--profile', action='append', default=[], choices=['host'])
    deploy.add_argument('--host-integration', action='append_const', const='host', dest='profile')
    deploy.set_defaults(func=_command)
    development = commands.add_parser('dev-link', help='explicitly link mutable checkouts; runtime identity remains development')
    development.add_argument('--profile', action='append', default=[], choices=['host'])
    development.add_argument('--host-integration', action='append_const', const='host', dest='profile')
    development.set_defaults(func=_command)
    migration = commands.add_parser('migrate-inventory')
    migration.add_argument('--path')
    migration.set_defaults(func=_command)
    return parser


def main(argv=None):
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest='command', required=True)
    add_parser(subparsers)
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == '__main__':
    raise SystemExit(main())
