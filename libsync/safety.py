from contextlib import contextmanager
import ctypes
import errno
import fcntl
import hashlib
from itertools import chain
import json
import os
from pathlib import Path
import shutil
import sqlite3
import struct
import tempfile
import subprocess
import threading


# copyfile(3): the data, access list, flags and extended attributes such as Finder tags.
COPYFILE_ALL = 0xF
COPYFILE_CLONE = 1 << 24
ATTR_BIT_MAP_COUNT = 5
ATTR_CMN_CRTIME = 0x200
RENAME_SWAP = 2
SIDECARS = ('-wal', '-shm', '-journal')


class SyncError(Exception):
    # True when restore(keep_changes=True) gets past this problem.
    can_keep = False
    # What that would leave: {'kind', 'path', 'message'} for each song, the library or the crate record.
    kept = ()


def keepable(message, kept=()):
    error = SyncError(message)
    error.can_keep, error.kept = True, kept
    return error


class OperationCancelled(SyncError):
    pass


class LibraryChanged(SyncError):
    """Another program was busy with the Serato library, so it was not replaced."""


class CratesChanged(SyncError):
    """Saved crates can't be updated safely. Syncing to new crates still works."""
    def __init__(self):
        super().__init__('Crates that Cloud9Music made in Serato DJ were changed or removed since the last sync, so '
                         'nothing was written. Sync to new crates instead. The ones you have now stay as they are.')


def file_stamp(path):
    p = Path(path)
    try:
        s = p.stat()
        return stat_stamp(s)
    except FileNotFoundError:
        return None


def stat_stamp(info):
    return {'size': info.st_size, 'mtime': info.st_mtime_ns, 'ctime': info.st_ctime_ns,
            'inode': info.st_ino, 'device': info.st_dev}


def same_file(saved, current):
    """Compare a stamp from an earlier session. macOS may renumber a drive each time it is connected."""
    if saved is None or current is None:
        return saved is current
    return all(saved[key] == current[key] for key in current if key != 'device')


def same_data(saved, now):
    """Whether only a file's details can differ: its lock, its permissions or its Finder tags."""
    return bool(saved and now) and all(saved[key] == now[key] for key in ('inode', 'size', 'mtime'))


def fingerprint(path):
    return {suffix: file_stamp(str(path) + suffix) for suffix in ('', *SIDECARS)}


def has_journals(path):
    return any(Path(str(path) + suffix).exists() for suffix in SIDECARS)


def require_no_journals(path):
    if has_journals(path):
        raise LibraryChanged("Serato DJ hasn't finished saving its library. "
                             'Open Serato DJ, quit it, then check the changes again.')


def fsync_file(path):
    with open(path, 'rb') as handle:
        os.fsync(handle.fileno())


def snapshot(source, destination):
    source, destination = Path(source).resolve(), Path(destination).resolve()
    if source == destination:
        raise SyncError('Snapshot destination must differ from its source.')
    if not source.is_file():
        raise SyncError(f"Cloud9Music can't find {source}. Open the DJ app once, quit it, then try again.")
    before = fingerprint(source)
    for suffix, stamp in before.items():
        original = Path(str(source) + suffix)
        if stamp and cloud_only(original.stat()):
            raise SyncError(f'{original.name} is in the cloud, not on this Mac. '
                            'Make it available offline, then try again.')
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    for suffix, stamp in before.items():
        target = Path(str(destination) + suffix)
        if stamp:
            shutil.copyfile(str(source) + suffix, target)
            target.chmod(0o600)
        elif target.exists():
            target.unlink()
    if before != fingerprint(source):
        raise SyncError('Library changed while being read. Close the DJ apps and retry.')
    return before


def digest(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for block in iter(lambda: f.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def durable_mkdir(path):
    path=Path(path)
    missing = []
    parent = path
    while not parent.exists():
        missing.append(parent)
        parent = parent.parent
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    for directory in reversed(missing):
        fsync_dir(directory.parent)


def atomic_json(path, data):
    path = Path(path)
    durable_mkdir(path.parent)
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush(); os.fsync(f.fileno())
        durable_replace(tmp, path)
    finally:
        if os.path.exists(tmp): os.unlink(tmp)


def fsync_dir(path):
    fd = os.open(path, os.O_RDONLY)
    try: os.fsync(fd)
    finally: os.close(fd)


def durable_replace(source, destination):
    os.replace(source, destination)
    fsync_dir(Path(destination).parent)


def swap_files(source, destination):
    """Exchange two files in one step. Only APFS can: on other disks source replaces destination and is gone."""
    system = ctypes.CDLL(None, use_errno=True)
    if system.renamex_np(os.fsencode(source), os.fsencode(destination), RENAME_SWAP):
        code = ctypes.get_errno()
        if code not in (errno.ENOTSUP, errno.EINVAL):
            raise OSError(code, os.strerror(code), str(destination))
        os.replace(source, destination)


def replace_unchanged(source, destination, expected, still_free=lambda: True):
    """Put source in destination's place. False when another app changed destination, which then stays as it is.

    A change can come after any check, so the file that came out is checked too, where the disk can swap files.
    """
    if file_stamp(destination) != expected:
        return False
    try:
        swap_files(source, destination)
    except FileNotFoundError:
        if file_stamp(destination) is None:
            return False
        raise
    came_out = file_stamp(source)
    replaced = came_out is None or same_data(expected, came_out) and still_free()
    if not replaced:
        swap_files(source, destination)
    fsync_dir(Path(destination).parent)
    return replaced


def clone_file(source, target):
    """Copy a file with everything macOS keeps about it. On APFS this takes almost no extra space."""
    system = ctypes.CDLL(None, use_errno=True)
    copyfile = system.copyfile
    copyfile.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_void_p, ctypes.c_uint32)
    if copyfile(os.fsencode(source), os.fsencode(target), None, COPYFILE_ALL | COPYFILE_CLONE):
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code), str(target))
    created = os.stat(source).st_birthtime
    if os.stat(target).st_birthtime != created:
        # Only a clone keeps the creation date. A drive that can't store it is no reason to stop.
        wanted = struct.pack('=HHIIIII', ATTR_BIT_MAP_COUNT, 0, ATTR_CMN_CRTIME, 0, 0, 0, 0)
        value = struct.pack('=qq', int(created), int(created % 1 * 10 ** 9))
        system.setattrlist(os.fsencode(target), wanted, value, ctypes.c_size_t(len(value)), 0)


def discard_copy(path):
    """Remove a temporary copy of a song, also when it took over a lock or an access list that forbids it."""
    try:
        path.unlink(missing_ok=True)
    except PermissionError:
        if not path.exists():
            raise
        os.chflags(path, 0)
        subprocess.run(['/bin/chmod', '-N', str(path)], capture_output=True, check=False)
        path.unlink(missing_ok=True)


def disk_full(error):
    return (getattr(error, 'errno', None) in (errno.ENOSPC, errno.EDQUOT)
            or getattr(error, 'sqlite_errorcode', None) == sqlite3.SQLITE_FULL)


def plain_error(error, path):
    """Name the disk when it is full, or the file that can't be opened. mutagen wraps the system's error.

    path is where the work was, for an error that names no file.
    """
    if isinstance(error, SyncError):
        return error
    cause = error
    while cause is not None and not disk_full(cause):
        inner = cause.args[0] if cause.args and isinstance(cause.args[0], BaseException) else None
        cause = inner or cause.__cause__
    if cause is None:
        if isinstance(error, PermissionError):
            return SyncError(f"Cloud9Music isn't allowed to open {error.filename or path}. In Finder, check Sharing & "
                             'Permissions for it and its folder, then try again.')
        return error
    file = getattr(cause, 'filename2', None) or getattr(cause, 'filename', None)
    named = Path(os.fsdecode(file)) if isinstance(file, (str, bytes)) else Path()
    full = named if named.is_absolute() else Path(path)
    mount = next(folder for folder in (full, *full.parents) if os.path.ismount(folder))
    disk = "This Mac's disk" if mount in (Path('/'), Path('/System/Volumes/Data')) else f'The disk “{mount.name}”'
    return SyncError(f'{disk} is full. Free some space on it, then try again.')


def available(path):
    try: return Path(path).is_file()
    except OSError: return False


def cloud_only(info: os.stat_result) -> bool:
    return bool(getattr(info, 'st_flags', 0) & 0x40000000)


def running_dj_apps():
    names = {'rekordbox', 'rekordboxagent', 'serato dj pro', 'serato dj lite', 'lexicon', 'serato studio'}
    # ps, not psutil: psutil.name() may read cmdline, which on macOS can raise SystemError for an
    # unrelated process. An incomplete process scan is never swallowed.
    try:
        result = subprocess.run(['/bin/ps', '-axo', 'comm='], capture_output=True,
                                text=True, errors='replace', check=True, timeout=10)
        if not result.stdout.strip():raise ValueError('Empty process list')
    except (OSError, subprocess.SubprocessError, ValueError) as e:
        raise SyncError('Could not check running apps. No further writes were attempted; '
                        'retry after closing DJ apps.') from e
    found = {Path(line.strip()).name for line in result.stdout.splitlines()}
    # People know rekordbox's background helper only as rekordbox.
    return sorted({'rekordbox' if name.lower() == 'rekordboxagent' else name
                   for name in found if name.lower() in names})


def require_apps_closed():
    apps = running_dj_apps()
    if apps: raise SyncError(f'Quit {" and ".join(apps)} first, then try again.')


class OperationLock:
    """A local thread lock plus a process lock shared by all app instances."""
    def __init__(self, path):
        self.path=Path(path);self.thread=threading.Lock();self.handle=None

    def acquire(self, blocking=False):
        if not self.thread.acquire(blocking):return False
        try:
            self.path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
            self.handle=open(self.path,'a+b')
            fcntl.flock(self.handle,fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
            return True
        except BlockingIOError:
            self.handle.close();self.handle=None;self.thread.release();return False
        except Exception:
            if self.handle:self.handle.close()
            self.handle=None;self.thread.release();raise

    def release(self):
        try:
            fcntl.flock(self.handle, fcntl.LOCK_UN)
        finally:
            self.handle.close()
            self.handle = None
            self.thread.release()


def _lock_directory():
    # Another app shares these locks, so the two never write the same library at once. The name must stay the same.
    return Path(tempfile.gettempdir()) / f'rb-to-serato-locks-{os.getuid()}'


def destination_lock(path):
    key = hashlib.sha256(str(Path(path).resolve()).encode()).hexdigest()
    return OperationLock(_lock_directory() / key)


@contextmanager
def locked_media_file(path):
    # Older writers reserve individual paths. Use their lock through each file change.
    lock = destination_lock(path)
    if not lock.acquire(False):
        raise SyncError('Another operation is using this music file.')
    try:
        yield
    finally:
        lock.release()


def acquire_media_batch(paths):
    """Hold one cross-process lock through commit or rollback, regardless of track count."""
    paths = iter(paths)
    first = next(paths, None)
    if first is None:
        return None
    batch = OperationLock(_lock_directory() / 'media-writer.lock')
    if not batch.acquire(False):
        raise SyncError('Another operation is updating music files. Retry after it finishes.')
    try:
        # Detect an existing legacy writer before starting to change this batch.
        for path in chain((first,), paths):
            with locked_media_file(path):
                pass
    except BaseException:
        batch.release()
        raise
    return batch
