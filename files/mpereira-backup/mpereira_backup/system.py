"""The installed tool: a system side that runs as root and can hold Full Disk Access, and a user side that cannot.

Any program that runs as the owner must not be able to borrow the access. So everything that the system side runs or
believes belongs to root: this package, the settings, restic, the passwords, the state, and the repositories on disks.
This module checks that, hands commands over to sudo, and carries what the two sides tell each other:

  ROOT/state/requests/       the owner's "run JOB" for the scheduled side, whose launcher takes no arguments
  ROOT/public/notifications/ what the system side wants to show; the user's agent shows it, because a program that the
                             system side started would have the access too

See "Full Disk Access" in the README for what this protects against, and what it does not.
"""
from __future__ import annotations

import contextlib
import ctypes
import glob
import os
import re
import stat
import subprocess
import sys
import time

from .util import Fail, Log, iso, mounted, read_json, write_json, write_public

SUDO = '/usr/bin/sudo'
COMMAND = 'bin/mpereira-backup'
UNTRUSTED = 78             # the exit code: the settings or what they name cannot be trusted
OWNER, GROUP = 0, 0        # root:wheel. The tests, which run as a user, set their own
TOP = '/'                  # the last folder whose owner is checked. The tests set their temporary folder

O_NOFOLLOW_ANY = 0x20000000        # <sys/fcntl.h>: refuse a path with a link anywhere in it
MNT_IGNORE_OWNERSHIP = 0x00200000  # <sys/mount.h>: the file system shows every file as the caller's
ACL_TYPE_EXTENDED = 0x100          # <sys/acl.h>
STATFS_FLAGS = 64                  # where f_flags is in struct statfs, and more than its whole size
STATFS_SIZE = 4096

_libc = ctypes.CDLL(None, use_errno=True)


# --- who may change a file ---

def _acl_text(acl) -> str:
    if not acl:
        return ''
    try:
        _libc.acl_to_text.restype = ctypes.c_void_p
        text = _libc.acl_to_text(ctypes.c_void_p(acl), None)
        if not text:
            return ':allow'   # an ACL that cannot be read is not trusted
        try:
            return ctypes.string_at(text).decode('utf-8', 'replace')
        finally:
            _libc.acl_free(ctypes.c_void_p(text))
    finally:
        _libc.acl_free(ctypes.c_void_p(acl))


def acl_allows(path: str | int) -> bool:
    """True if an access-control entry gives someone access to PATH (or an open folder) beyond its owner and mode."""
    if sys.platform != 'darwin':
        return False
    if isinstance(path, int):
        _libc.acl_get_fd_np.restype = ctypes.c_void_p
        acl = _libc.acl_get_fd_np(path, ACL_TYPE_EXTENDED)
    else:
        _libc.acl_get_link_np.restype = ctypes.c_void_p
        acl = _libc.acl_get_link_np(os.fsencode(path), ACL_TYPE_EXTENDED)
    return ':allow' in _acl_text(acl)


def untrusted(path: str, secret: bool = False) -> str:
    """Why someone other than root could change PATH, or '': it, or a folder above it, is a link, belongs to someone
    else, or can be written by others. SECRET: nor may others read it."""
    p = path
    if not os.path.isabs(p) or os.path.normpath(p) != p:
        return f'{p} is not a plain absolute path'
    while True:
        try:
            st = os.lstat(p)
        except OSError as e:
            return f'{p}: {e.strerror}'
        if stat.S_ISLNK(st.st_mode):
            return f'{p} is a link'
        if st.st_uid != OWNER:
            return f'{p} does not belong to root'
        if st.st_mode & 0o022:
            return f'{p} can be written by others'
        if secret and p == path and st.st_mode & 0o077:
            return f'{p} can be read by others'
        if acl_allows(p):
            return f'{p} has an access-control entry that lets others in'
        if p in (TOP, '/'):
            return ''
        p = os.path.dirname(p)


def check_trust(cfg) -> None:
    """Fails unless everything that the system side runs or believes belongs to root."""
    plain = [cfg.path, cfg.restic, cfg.public_dir, os.path.dirname(os.path.abspath(__file__))]
    plain += sorted(glob.glob(os.path.join(os.path.dirname(os.path.abspath(__file__)), '**/*'), recursive=True))
    secret = [cfg.state_dir]
    for r in cfg.repositories.values():
        secret += [r.password_file] + ([r.env_file] if r.env_file else []) + ([r.cache_dir] if r.cache_dir else [])
        plain += r.exclude_files + r.iexclude_files
    for paths, hidden in ((plain, False), (secret, True)):
        for p in dict.fromkeys(paths):
            why = untrusted(p, secret=hidden)
            if why:
                raise Fail(f'not safe to run as root: {why}; run the playbook\'s backup tag again', UNTRUSTED)


# --- repositories on disks ---

def owners_ignored(fd: int) -> bool:
    """True if the file system of the open folder FD ignores who owns a file, as macOS does for external disks."""
    if sys.platform != 'darwin':
        return False
    buf = ctypes.create_string_buffer(STATFS_SIZE)
    if _libc.fstatfs(fd, buf) != 0:
        raise Fail(f'cannot read the mount of a repository: {os.strerror(ctypes.get_errno())}', UNTRUSTED)
    return bool(int.from_bytes(buf.raw[STATFS_FLAGS:STATFS_FLAGS + 4], sys.byteorder) & MNT_IGNORE_OWNERSHIP)


def _open_folder(name: str, dir_fd: int | None = None) -> int:
    links = O_NOFOLLOW_ANY if sys.platform == 'darwin' and dir_fd is None else os.O_NOFOLLOW
    return os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | links, dir_fd=dir_fd)


def _folder_fault(fd: int) -> str:
    st = os.fstat(fd)
    if st.st_uid != OWNER:
        return 'does not belong to root'
    if st.st_mode & 0o077:
        return 'is open to others'
    if acl_allows(fd):
        return 'has an access-control entry that lets others in'
    return ''


def open_repo(cfg, repo) -> int:
    """Opens the folder of a repository on a disk, after a check that only root can change its folders, and returns the
    descriptor. restic then works in that open folder, whatever happens to the path: the folders above it can belong to
    the user, who could move it away and put another in its place. The caller closes it."""
    path = repo.repository
    advice = f'run: mpereira-backup adopt {repo.name}'
    try:
        fd = _open_folder(path)
    except OSError as e:
        raise Fail(f'{repo.name}: cannot open {path}: {e.strerror}; {advice}', UNTRUSTED, public=True)
    try:
        if owners_ignored(fd):
            raise Fail(f'{repo.name}: the drive of {path} ignores who owns a file; {advice}', UNTRUSTED, public=True)
        why = _folder_fault(fd)
        if why:
            raise Fail(f'{repo.name}: {path} {why}; {advice}', UNTRUSTED, public=True)
        # A repository has its folders at the top, and 256 in data/
        for parent in ('.', 'data'):
            try:
                pfd = _open_folder(parent, dir_fd=fd)
            except FileNotFoundError:
                continue      # a new repository
            try:
                for n in os.listdir(pfd):
                    st = os.stat(n, dir_fd=pfd, follow_symlinks=False)
                    if stat.S_ISREG(st.st_mode):
                        continue
                    why = 'is not a folder or a file' if not stat.S_ISDIR(st.st_mode) else ''
                    if not why:
                        sub = _open_folder(n, dir_fd=pfd)
                        try:
                            why = _folder_fault(sub)
                        finally:
                            os.close(sub)
                    if why:
                        raise Fail(f'{repo.name}: {os.path.normpath(os.path.join(path, parent, n))} {why}; {advice}',
                                   UNTRUSTED, public=True)
            finally:
                os.close(pfd)
        return fd
    except BaseException:
        os.close(fd)
        raise


REPO_NAMES = {'config', 'data', 'index', 'keys', 'locks', 'snapshots'}


def adopt(cfg, repo, log: Log) -> bool:
    """Makes the repository folder on a disk root's alone. Returns False if it was already."""
    path = repo.repository
    if not path.startswith('/'):
        raise Fail(f'{repo.name} is not on a disk', 64)
    if repo.drive and not mounted(cfg.drives[repo.drive].mount):
        raise Fail(f'{cfg.drives[repo.drive].mount} is not mounted', 69)
    made = False
    if not os.path.lexists(path):
        try:
            above = _open_folder(os.path.dirname(path))
            try:
                os.mkdir(os.path.basename(path), 0o700, dir_fd=above)
            finally:
                os.close(above)
        except OSError as e:
            raise Fail(f'{repo.name}: cannot make {path}: {e.strerror} (a link in the path is refused)', 66)
        made = True
    try:
        os.close(open_repo(cfg, repo))
        log(f'{repo.name}: {path} is root\'s alone{"" if made else " already"}')
        return made
    except Fail as e:
        log(f'{repo.name}: {str(e).split("; run:")[0]}')
    try:
        fd = _open_folder(path)
    except OSError as e:
        raise Fail(f'{repo.name}: cannot open {path}: {e.strerror} (a link in the path is refused)', UNTRUSTED)
    try:
        extra = set(os.listdir(fd)) - REPO_NAMES - {'.DS_Store'}
        if extra:
            raise Fail(f'{path} holds more than a restic repository ({sorted(extra)[0]}); it stays as it is', UNTRUSTED)
        if owners_ignored(fd):
            drive = cfg.drives.get(repo.drive)
            if not drive or drive.kind != 'disk':
                raise Fail(f'{repo.name}: its file system ignores who owns a file', UNTRUSTED)
            log(f'{repo.name}: turning owners on for {drive.mount}')
            subprocess.run(['/usr/sbin/diskutil', 'enableOwnership', drive.mount], check=False, stdin=subprocess.DEVNULL)
            if owners_ignored(fd):
                raise Fail(f'{repo.name}: {drive.mount} still ignores who owns a file', UNTRUSTED)
        here = lambda: os.fchdir(fd)   # noqa: E731
        os.fchown(fd, OWNER, GROUP)    # the top first: from here on no one else gets in by the path
        os.fchmod(fd, 0o700)
        if sys.platform == 'darwin':   # before and after: the owner of a folder can give access until it is root's
            subprocess.run(['/bin/chmod', '-RN', '.'], check=True, preexec_fn=here, stdin=subprocess.DEVNULL)
        n = _take(fd, path)
        if sys.platform == 'darwin':
            subprocess.run(['/bin/chmod', '-RN', '.'], check=True, preexec_fn=here, stdin=subprocess.DEVNULL)
    finally:
        os.close(fd)
    os.close(open_repo(cfg, repo))
    log(f'{repo.name}: {path} is root\'s alone now ({n:,} files and folders)')
    return True


def _take(fd: int, path: str) -> int:
    """Gives what is in the open folder FD to root, each folder before its content is read."""
    n = 0
    for name in os.listdir(fd):
        st = os.stat(name, dir_fd=fd, follow_symlinks=False)
        p = os.path.join(path, name)
        if stat.S_ISDIR(st.st_mode):
            sub = _open_folder(name, dir_fd=fd)
            try:
                os.fchown(sub, OWNER, GROUP)
                os.fchmod(sub, 0o700)
                n += 1 + _take(sub, p)
            finally:
                os.close(sub)
        elif not stat.S_ISREG(st.st_mode):
            raise Fail(f'{p} is not a file or a folder: look at it, and remove it if it does not belong there', UNTRUSTED)
        elif st.st_nlink > 1:
            raise Fail(f'{p} has another name elsewhere: look at it, and copy it in its place', UNTRUSTED)
        else:
            os.chown(name, OWNER, GROUP, dir_fd=fd, follow_symlinks=False)
            os.chmod(name, stat.S_IMODE(st.st_mode) & 0o700, dir_fd=fd)
            n += 1
    return n


# --- sudo ---

def sudo_argv(root: str, args: list) -> list:
    """ARGS of this command again, as root. -H: root's home, not the user's."""
    return [SUDO, '-H', os.path.join(root, COMMAND)] + list(args)


def hand_over(root: str, args: list) -> int:
    """Replaces this process with the same command as root."""
    sys.stdout.flush()
    sys.stderr.flush()
    argv = sudo_argv(root, args)
    os.execv(argv[0], argv)


@contextlib.contextmanager
def hold(cfg):
    """Keeps the system side's lock while a user-side command removes files that its check found in the snapshots, so
    that no forget or prune comes between. Gives a function to call right before each removal: it fails if the lock is
    gone. Does nothing when there are no two sides: the command's own lock does it."""
    if cfg.side != 'user':
        yield lambda: None
        return
    p = subprocess.Popen(sudo_argv(cfg.root, ['hold']), stdin=subprocess.PIPE, stdout=subprocess.PIPE)

    def still_held() -> None:
        if p.poll() is not None:
            raise Fail('the backups could change again, so nothing more is removed; run the same command again', 75)

    try:
        if p.stdout.readline() != b'held\n':
            raise Fail('cannot keep the backups from changing meanwhile; nothing was removed', 75)
        yield still_held
    finally:
        p.stdin.close()
        p.stdout.close()
        p.wait()


def serve_hold(stdin=None, stdout=None) -> None:
    """The root half of hold: says that it has the lock, and keeps it until the other half goes."""
    stdout = stdout or sys.stdout
    print('held', file=stdout, flush=True)
    stdin = stdin or sys.stdin
    while stdin.read(4096):
        pass


# --- notifications ---

NOTICE_DAYS = 7
NOTICE = re.compile(r'\d+-\d+\.json')


def notices_dir(cfg) -> str:
    return os.path.join(cfg.public_dir, 'notifications')


def put_notice(cfg, title: str, message: str) -> None:
    """Leaves a notification for the user's agent. It starts no program."""
    folder = notices_dir(cfg)
    os.makedirs(folder, exist_ok=True)
    os.chmod(folder, 0o755)
    for n in os.listdir(folder):
        p = os.path.join(folder, n)
        if time.time() - os.lstat(p).st_mtime > NOTICE_DAYS * 86400:
            os.unlink(p)
    write_public(os.path.join(folder, f'{time.time_ns()}-{os.getpid()}.json'),
                 {'title': title, 'message': message, 'time': iso()})


def show_notices(cfg, log: Log) -> int:
    """Shows each notification of the system side once. Returns how many it showed."""
    from .util import run_notifier
    shown_path = os.path.join(cfg.state_dir, 'shown-notifications.json')
    try:
        names = sorted(n for n in os.listdir(notices_dir(cfg)) if NOTICE.fullmatch(n))
    except FileNotFoundError:
        names = []
    before = read_json(shown_path, [])
    shown = [n for n in before if n in names]
    count = 0
    for n in names:
        if n in shown:
            continue
        try:
            d = read_json(os.path.join(notices_dir(cfg), n), None)
        except ValueError:
            d = None
        if d is None or run_notifier(cfg.notify, str(d.get('title')), str(d.get('message')), log):
            shown.append(n)
            count += d is not None
    if shown != before:
        write_json(shown_path, shown)
    return count


# --- "run JOB" by hand ---
#
# Only what the launcher starts has the access, and the launcher takes no arguments. So the command leaves a request in
# a folder that only root can write to, and starts the launchd job.

PATIENCE = 60                  # seconds until a request that no run takes counts as lost


def requests_dir(cfg) -> str:
    return os.path.join(cfg.state_dir, 'requests')


def _active(cfg) -> bool:
    from .restic import pid_alive
    pid = read_json(os.path.join(cfg.state_dir, 'scheduled.json'), {}).get('pid')
    return bool(pid) and pid_alive(pid)


def _gone(path: str) -> bool:
    try:
        os.unlink(path)
        return True
    except FileNotFoundError:
        return False


def kickstart(label: str) -> int:
    return subprocess.run(['/bin/launchctl', 'kickstart', f'system/{label}'], stdin=subprocess.DEVNULL,
                          stdout=subprocess.DEVNULL).returncode


def submit(cfg, names: list, force: bool, start=None, sleep=time.sleep, say=print) -> int:
    """Asks the scheduled side to run NAMES (the due jobs if empty), waits for it, and returns its exit code."""
    start = start or (lambda: kickstart(cfg.label))
    base = os.path.join(requests_dir(cfg), f'{time.time_ns()}-{os.getpid()}')
    asked, taken, result = base + '.json', base + '.taken', base + '.result'
    write_json(asked, {'jobs': names, 'force': force})
    patience, next_start, told = time.monotonic() + PATIENCE, 0.0, False
    try:
        while True:
            r = read_json(result, None)
            if r is not None:
                _gone(result)
                for line in r['lines']:
                    say(line)
                return r['rc']
            t = time.monotonic()
            if os.path.exists(asked):
                if _active(cfg):
                    patience = t + PATIENCE
                    if not told:
                        say('a run goes on; yours starts after it ("mpereira-backup status" shows how far it is)')
                        told = True
                if t >= next_start:
                    next_start = t + 10
                    if start() != 0 and _gone(asked):
                        raise Fail(f'launchd cannot start {cfg.label}; is it installed? '
                                   f'Look at: launchctl print system/{cfg.label}', 69)
                if t > patience and _gone(asked):
                    raise Fail(f'{cfg.label} started no run within {PATIENCE} seconds; look in '
                               f'{cfg.state_dir}/logs/launchd.log (with sudo)', 69)
            elif not os.path.exists(result) and not (os.path.exists(taken) and _active(cfg)) \
                    and not os.path.exists(result):   # it can come between the first two looks
                _gone(taken)
                raise Fail('the run stopped before its end; see the log', 70)
            sleep(1)
    except KeyboardInterrupt:
        if not _gone(asked):
            say('the run goes on; "mpereira-backup status" shows how far it is')
        raise


def tell(outcomes: dict, names: list, say) -> int:
    """Says what a run by hand did. Returns 75 if a job of NAMES was skipped."""
    for job, (result, text) in outcomes.items():
        if names or result != 'not due':
            say(f'{job}: {result}: {text}')
    return 75 if any(outcomes[j][0] == 'skipped' for j in names) else 0


def scheduled(cfg) -> int:
    """What the launcher starts: the jobs that are due. A start that finds requests runs only those: the next start, an
    hour later at most, does what is due. Requests that come during the run are served at its end."""
    from . import jobs
    folder = requests_dir(cfg)
    os.makedirs(folder, exist_ok=True)
    write_json(os.path.join(cfg.state_dir, 'scheduled.json'), {'pid': os.getpid(), 'started': iso()})
    for n in os.listdir(folder):
        p = os.path.join(folder, n)
        try:
            old = time.time() - os.lstat(p).st_mtime > 86400
        except FileNotFoundError:
            continue
        if n.endswith('.result') and old:   # the one who asked is gone
            _gone(p)
        elif n.endswith('.taken'):   # the run that took it stopped before its end
            write_json(p[:-len('.taken')] + '.result',
                       {'rc': 70, 'lines': ['the run stopped before its end; ask again, or wait for the next one']})
            _gone(p)

    def serve() -> bool:
        any_ = False
        for n in sorted(x for x in os.listdir(folder) if x.endswith('.json')):
            base = os.path.join(folder, n[:-len('.json')])
            try:
                os.rename(base + '.json', base + '.taken')
            except FileNotFoundError:
                continue      # its caller gave up
            any_ = True
            try:
                r = read_json(base + '.taken', {})
                names = r.get('jobs') or []
                done = {}
                rc = jobs.run(cfg, names, bool(r.get('force')), wait=True, outcomes=done)
                lines = []
                skipped = tell(done, names, lines.append)
                rc = rc or skipped   # a failure counts more than a skip
            except Fail as e:
                rc, lines = e.code, [str(e)]
            write_json(base + '.result', {'rc': rc, 'lines': lines})
            _gone(base + '.taken')
        return any_

    rc = 0 if serve() else jobs.run(cfg, [])
    while serve():
        pass
    return rc


# --- what runs now, for status ---

def public_running(cfg) -> dict | None:
    """The record of what holds the system side's lock now; None if nothing does."""
    from .restic import pid_alive
    try:
        r = read_json(os.path.join(cfg.public_dir, 'running.json'), None)
    except ValueError:
        return None
    return r if isinstance(r, dict) and r.get('pid') and pid_alive(r['pid']) else None


@contextlib.contextmanager
def noted(cfg, what: str):
    """Says in public/running.json that the command WHAT has the lock."""
    if cfg.side != 'system':
        yield
        return
    path = os.path.join(cfg.public_dir, 'running.json')
    write_public(path, {'what': what, 'pid': os.getpid(), 'started': iso()})
    try:
        yield
    finally:
        _gone(path)
