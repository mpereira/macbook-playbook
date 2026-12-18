"""Small pieces every command uses: the log, times, atomic writes, the lock, mounts, and notifications."""
from __future__ import annotations

import datetime
import errno
import fcntl
import json
import os
import subprocess
import sys
import time

from . import public as public_text

LOG_LIMIT = 10_000_000   # a log over 10 MB is renamed to NAME.log.1 when a command opens it


class Fail(Exception):
    """A failure the command reports in one line and exits with CODE. PUBLIC says that the message names no file that the
    backups read, so `status` and the notifications may show it (see public.py)."""

    def __init__(self, message: str, code: int = 1, public: bool = False):
        super().__init__(message)
        self.code = code
        self.public = message if public else public_text.HIDDEN


def now() -> datetime.datetime:
    return datetime.datetime.now().astimezone()


def iso(t: datetime.datetime | None = None) -> str:
    return (t or now()).isoformat(timespec='seconds')


def parse_iso(s: str | None) -> datetime.datetime | None:
    return datetime.datetime.fromisoformat(s) if s else None


def show(p: str) -> str:
    """A path as text that can be printed, whatever bytes its name has."""
    return p.encode('utf-8', 'surrogateescape').decode('utf-8', 'replace')


class Log:
    """Lines with an ISO 8601 time on the left, in STATE/logs/NAME.log, and on stderr when stderr is a terminal. With a
    PUBLIC folder, what everyone may read goes to a file there too (see public.py)."""

    def __init__(self, folder: str | None, name: str, echo: bool | None = None, public: str = ''):
        self.echo = sys.stderr.isatty() if echo is None else echo
        self.f = self.public = None
        if folder:
            self.path = os.path.join(folder, name + '.log')
            self.f = self._open(self.path)
        if public:
            self.public = self._open(os.path.join(public, name + '.log'))
            os.fchmod(self.public.fileno(), 0o644)
            os.chmod(public, 0o755)

    @staticmethod
    def _open(path: str):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        try:
            if os.path.getsize(path) > LOG_LIMIT:
                os.replace(path, path + '.1')
        except FileNotFoundError:
            pass
        return open(path, 'a', encoding='utf-8', errors='replace')

    def __call__(self, *parts: object) -> None:
        line = ' '.join(str(p) for p in parts)
        for i, one in enumerate(line.split('\n')):
            stamped = f'{iso()} {one}'
            if self.f:
                self.f.write(stamped + '\n')
                self.f.flush()
            # a line after the first is the rest of something, such as a file's name with a line break in it
            shown = public_text.line(one) if self.public and not i else ''
            if shown:
                self.public.write(f'{iso()} {shown}\n')
                self.public.flush()
            if self.echo or not self.f:
                print(stamped, file=sys.stderr, flush=True)


def write_atomic(path: str, text: str, mode: int | None = None) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f'{path}.tmp{os.getpid()}'
    with open(tmp, 'w', encoding='utf-8', errors='surrogateescape') as f:   # names as their bytes on disk
        f.write(text)
        f.flush()
        if mode is not None:
            os.fchmod(f.fileno(), mode)
        os.fsync(f.fileno())
    os.replace(tmp, path)


def read_json(path: str, default):
    try:
        with open(path, encoding='utf-8') as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def write_json(path: str, data) -> None:
    write_atomic(path, json.dumps(data, indent=2, sort_keys=True) + '\n')


def write_public(path: str, data) -> None:
    """For the files of the system side that everyone may read, whatever the umask."""
    write_atomic(path, json.dumps(data, indent=2, sort_keys=True) + '\n', 0o644)


class Lock:
    """One lock for every command that reads or writes a repository, a drive, or the state. flock: the kernel lets it go
    when the process ends, so a crash leaves no stale lock."""

    def __init__(self, path: str):
        self.path = path
        self.fd = None

    def acquire(self, wait: bool) -> bool:
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            self.fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o644)
        except OSError as e:
            raise Fail(f'cannot open the lock file {self.path}: {e.strerror}', 69)
        try:
            fcntl.flock(self.fd, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except OSError as e:
            os.close(self.fd)
            self.fd = None
            if e.errno in (errno.EWOULDBLOCK, errno.EAGAIN):
                return False
            raise
        os.ftruncate(self.fd, 0)
        os.write(self.fd, f'{os.getpid()} {iso()} {" ".join(sys.argv[1:])}\n'.encode())
        return True

    def holder(self) -> str:
        try:
            with open(self.path) as f:
                return f.read().strip()
        except OSError:
            return ''

    def release(self) -> None:
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None


RUNNING = 'running.json'   # in the state folder: the job that holds the lock, and what it does now


def running_path(state_dir: str) -> str:
    return os.path.join(state_dir, RUNNING)


def write_running(cfg, record: dict) -> None:
    """Says in STATE/running.json what job runs and what it does now, such as "checking offsite", for status. The
    system side's copy in public/ has "public_step" for "step": a step can name a folder that the backup reads."""
    write_json(running_path(cfg.state_dir), record)
    if cfg.side == 'system':
        shown = {k: v for k, v in record.items() if k not in ('public_step', 'log')}
        shown['step'] = record.get('public_step', '')
        write_public(running_path(cfg.public_dir), shown)


def clear_running(cfg) -> None:
    for folder in [cfg.state_dir] + ([cfg.public_dir] if cfg.side == 'system' else []):
        try:
            os.remove(running_path(folder))
        except FileNotFoundError:
            pass


def note_step(cfg, step: str, public: str | None = None) -> None:
    """Sets what the running job does now. Only the process that wrote the record, the one that holds the lock, changes
    it. PUBLIC is the text for everyone, if STEP names a folder that the backup reads."""
    try:
        r = read_json(running_path(cfg.state_dir), None)
    except ValueError:
        return
    if not isinstance(r, dict) or r.get('pid') != os.getpid():
        return
    r.update(step=step, public_step=step if public is None else public, step_started=iso())
    write_running(cfg, r)


def mounted(mount: str) -> bool:
    """True if MOUNT is a mount point now. A folder left where a drive mounts is not one, so nothing writes into it."""
    try:
        return os.path.isdir(mount) and not os.path.islink(mount) and os.path.ismount(mount)
    except OSError:
        return False


def free_bytes(path: str) -> int:
    st = os.statvfs(path)
    return st.f_bavail * st.f_frsize


FREE_MARGIN = 10 * 1000 ** 3  # what a copy or a restore leaves free on its drive, at the least


def need_space(path: str, size: int, what: str) -> None:
    """Fails when the drive of PATH (or of its nearest folder that exists) has less free space than SIZE plus
    FREE_MARGIN: a Mac whose disk fills up stops working well, and a copy that stops for lack of space helps no one."""
    p = os.path.abspath(path)
    while not os.path.exists(p):
        p = os.path.dirname(p)
    free = free_bytes(p)
    if free < size + FREE_MARGIN:
        raise Fail(f'{what}: {human_bytes(size)} to write to {show(path)}, and its drive has {human_bytes(free)} free; '
                   f'it must keep {human_bytes(FREE_MARGIN)} free besides', 75)


# chflags(1): uchg/schg (immutable) and uappnd/sappnd (append only). Such a file, or a file in such a folder, cannot be
# renamed or removed until the flag is cleared.
LOCKED = 0x2 | 0x4 | 0x20000 | 0x40000


def locked(path: str) -> bool:
    """True if PATH or its folder has a flag that stops a rename or a removal."""
    for p in (path, os.path.dirname(path)):
        try:
            if getattr(os.lstat(p), 'st_flags', 0) & LOCKED:
                return True
        except FileNotFoundError:
            pass
    return False


# Folders that macOS lets a program read only with Full Disk Access. The first that exists tells whether this one has it.
FULL_DISK_ACCESS_PROBES = ['Library/Safari', 'Library/Mail', 'Library/Messages']


def full_disk_access(home: str) -> bool | None:
    """Whether this process has Full Disk Access, tried on the folders in HOME; None if it cannot tell (not macOS, or none of the folders exists)."""
    if sys.platform != 'darwin':
        return None
    for p in FULL_DISK_ACCESS_PROBES:
        p = os.path.join(home, p)
        if os.path.isdir(p):
            try:
                os.listdir(p)
                return True
            except PermissionError:
                return False
    return None


def notify(cfg, title: str, message: str, log: Log | None = None) -> bool:
    """Sends a notification. The system side leaves it for the user's agent: a program that it started would have its
    Full Disk Access."""
    if cfg.side == 'system':
        from . import system
        try:
            system.put_notice(cfg, title, message)
            return True
        except OSError as e:
            if log:
                log(f'notification failed ({e}): {title}: {message}')
            return False
    return run_notifier(cfg.notify, title, message, log)


def run_notifier(command: list[str], title: str, message: str, log: Log | None = None) -> bool:
    """Runs the notification command with {title} and {message} filled in, and says whether it went out. A notification
    that fails is logged, and never fails the command. With no command, nothing goes out and nothing is to retry: True."""
    if not command:
        return True
    argv = [a.replace('{title}', title).replace('{message}', message) for a in command]
    try:
        subprocess.run(argv, check=True, capture_output=True, timeout=30)
        return True
    except (OSError, subprocess.SubprocessError) as e:
        if log:
            log(f'notification failed ({e}): {title}: {message}')
        return False


def human_bytes(n: float) -> str:
    for unit in ('B', 'KB', 'MB', 'GB', 'TB'):
        if abs(n) < 1000 or unit == 'TB':
            return f'{n:.1f} {unit}' if unit != 'B' else f'{int(n)} B'
        n /= 1000
    return f'{n:.1f} TB'


def human_age(seconds: float) -> str:
    if seconds < 3600:
        return f'{int(seconds // 60)} min'
    if seconds < 172800:
        return f'{seconds / 3600:.0f} h'
    return f'{seconds / 86400:.0f} days'


class Every:
    """True once every SECONDS: for progress lines once a minute."""

    def __init__(self, seconds: float):
        self.seconds = seconds
        self.last = time.monotonic()

    def __call__(self) -> bool:
        if time.monotonic() - self.last >= self.seconds:
            self.last = time.monotonic()
            return True
        return False
