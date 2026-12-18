"""Runs restic against a repository from the settings: its environment, its cache, and its output in the log."""
from __future__ import annotations

import datetime
import json
import re
import os
import shlex
import socket
import subprocess

from . import system
from .config import Config, Repository
from .util import Fail, Log, iso, mounted

# Restic reads these from the environment. They are removed before a run, so only the settings say which repository it is.
RESTIC_VARS = ('RESTIC_REPOSITORY', 'RESTIC_REPOSITORY_FILE', 'RESTIC_PASSWORD', 'RESTIC_PASSWORD_FILE',
               'RESTIC_PASSWORD_COMMAND', 'RESTIC_CACHE_DIR', 'RESTIC_KEY_HINT')
PROGRESS_FPS = '0.0167'   # one progress line a minute when the output is not a terminal


def read_env_file(path: str) -> dict:
    """The KEY=VALUE lines of a file such as b2.env, with or without "export", values quoted as a shell quotes them.
    The file is read, never run, so it can hold only settings."""
    env = {}
    try:
        with open(path, encoding='utf-8') as f:
            lines = f.read().splitlines()
    except FileNotFoundError:
        raise Fail(f'the environment file {path} does not exist', 78)
    for n, line in enumerate(lines, 1):
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        if line.startswith('export '):
            line = line[len('export '):].lstrip()
        key, eq, value = line.partition('=')
        if not eq or not key.replace('_', 'a').isalnum():
            raise Fail(f'{path}, line {n}: not a KEY=VALUE line', 78)
        try:
            parts = shlex.split(value, comments=True)
        except ValueError:
            raise Fail(f'{path}, line {n}: the value is not quoted correctly', 78)
        env[key] = parts[0] if parts else ''
    return env


def drive_ready(cfg: Config, repo: Repository) -> bool:
    return not repo.drive or mounted(cfg.drives[repo.drive].mount)


def environment(cfg: Config, repo: Repository) -> dict:
    if cfg.side == 'system':
        # Built from nothing: restic runs as root with the access, and must look for nothing in the user's folders.
        env = {'HOME': '/var/root', 'LANG': 'en_US.UTF-8', 'TMPDIR': os.path.join(cfg.state_dir, 'tmp'),
               'RESTIC_PROGRESS_FPS': PROGRESS_FPS}
        os.makedirs(env['TMPDIR'], exist_ok=True)
    else:
        env = {k: v for k, v in os.environ.items() if k not in RESTIC_VARS}
        env['HOME'] = cfg.home
        env['RESTIC_PROGRESS_FPS'] = env.get('RESTIC_PROGRESS_FPS', PROGRESS_FPS)
    env['PATH'] = cfg.env_path
    if repo.env_file:
        env.update(read_env_file(repo.env_file))
    env['RESTIC_REPOSITORY'] = repo.repository
    env['RESTIC_PASSWORD_FILE'] = repo.password_file
    return env


def global_args(cfg: Config, repo: Repository) -> list:
    """The cache folder. A repository on a drive has no cache unless the settings name one: restic reads the drive about
    as fast as the cache, and a cache of a home folder's trees grows to gigabytes on the Mac's disk. A repository
    elsewhere (B2, S3) uses restic's cache. A cache folder on a drive that is not mounted is not used: making it would
    put a folder where the drive mounts, and the drive could then not mount there."""
    if not repo.cache_dir:
        return ['--no-cache'] if repo.drive else []
    from .config import drive_of_path
    d = drive_of_path(cfg, repo.cache_dir)
    if d and not mounted(d.mount):
        return ['--no-cache']
    return ['--cache-dir', repo.cache_dir]


def command(cfg: Config, repo: Repository, args: list) -> list:
    return [cfg.restic] + global_args(cfg, repo) + list(args)


def start(cfg: Config, repo: Repository, args: list, nice: int = 0, **popen) -> subprocess.Popen:
    """Starts restic on REPO. Every restic of this tool starts here, but for those by hand (exec_restic).

    The system side starts it inside the repository's open folder, if it is on a disk (system.open_repo). The user's side
    cannot read the passwords or the repositories: it asks the system side, through sudo."""
    check_ready(cfg, repo)
    if cfg.side == 'user':
        return subprocess.Popen(system.sudo_argv(cfg.root, ['restic', repo.name, '--'] + args),
                                stdin=subprocess.DEVNULL, **popen)
    env, folder = environment(cfg, repo), None
    if cfg.side == 'system' and repo.repository.startswith('/'):
        folder = system.open_repo(cfg, repo)
        env['RESTIC_REPOSITORY'] = 'local:.'

    def prepare() -> None:
        if folder is not None:
            os.fchdir(folder)
        if nice:
            os.nice(nice)

    try:
        return subprocess.Popen(command(cfg, repo, args), env=env, stdin=subprocess.DEVNULL,
                                preexec_fn=prepare if nice or folder is not None else None, **popen)
    except OSError as e:
        raise Fail(f'cannot run {cfg.restic}: {e.strerror}', 69, public=True)
    finally:
        if folder is not None:
            os.close(folder)


def check_ready(cfg: Config, repo: Repository) -> None:
    if not drive_ready(cfg, repo):
        d = cfg.drives[repo.drive]
        raise Fail(f'{repo.name} is on {d.name}, and {d.mount} is not mounted', 69, public=True)
    if cfg.side == 'user':
        return
    if not os.path.isfile(repo.password_file):
        raise Fail(f'{repo.name}: the password file {repo.password_file} does not exist', 78)


ADDED = re.compile(r'Added to the repository: ([0-9.]+) (B|KiB|MiB|GiB|TiB)\b')
UNITS = {'B': 1, 'KiB': 1 << 10, 'MiB': 1 << 20, 'GiB': 1 << 30, 'TiB': 1 << 40}

# What restic prints when another process holds a lock on the repository, and the exit code it then ends with:
#   unable to create lock in backend: repository is already locked exclusively by PID 78306 on pluto by mpereira (...)
#   lock was created at 2026-12-05 22:02:35 (62h49m19.426702s ago)
LOCK_EXIT = 11
LOCKED_BY = re.compile(r'repository is already locked (exclusively )?by PID (\d+) on (\S+) by (\S+)')
LOCK_CREATED = re.compile(r'lock was created at (\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)')

# The locks restic refused on, by repository name, since the last clear(): each job clears it before it starts, and
# records what is left when it ends, so status can say what holds a job back.
locks: dict = {}


def this_host() -> str:
    return socket.gethostname().split('.')[0]


def pid_alive(pid: int) -> bool:
    """True unless no process PID exists here. A process of another user counts as alive."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def dead_here(lock: dict) -> bool:
    """True if restic made LOCK on this computer, in a process that is gone: no one will ever release it. A crash, a
    reboot, or a full disk leaves such a lock, and it then blocks every backup and check of the repository."""
    return bool(lock.get('pid')) and lock.get('host', '').split('.')[0] == this_host() and not pid_alive(lock['pid'])


def lock_text(lock: dict, since: str = '') -> str:
    """LOCK in words, such as: locked since 2026-12-05 22:02 by restic 78306 on pluto, a process that is gone. SINCE,
    if given, says when in place of the lock's time."""
    when = since or (lock['created'][:16].replace('T', ' ') if lock.get('created') else '')
    text = f'locked{" since " + when if when else ""} by restic {lock.get("pid", "?")} on {lock.get("host", "?")}'
    if lock.get('host', '').split('.')[0] == this_host() and lock.get('pid'):
        text += ', a process that still runs' if pid_alive(lock['pid']) else ', a process that is gone'
    return text


def run(cfg: Config, repo: Repository, args: list, log: Log, nice: int = 0, errors: list | None = None,
        added: list | None = None) -> int:
    """Runs restic and writes each line it prints to the log. Returns its exit code. If ERRORS is a list, the lines that
    start with "error: " (the files that restic could not read) are added to it. If ADDED is a list, the bytes that
    each backup says it added to the repository (before compression) are added to it.

    If restic refuses because of a lock that a process on this computer left and that process is gone, "restic unlock"
    removes it and restic runs once more. Unlock removes only the locks that restic itself sees as stale, so it never
    takes a lock from a restic that still runs. A lock that stays is kept in LOCKS for the job's record."""
    lock = {}
    rc = _run(cfg, repo, args, log, nice, errors, added, lock)
    if rc == LOCK_EXIT and lock and dead_here(lock):
        log(f'{repo.name}: a lock from {lock["created"] or "an unknown time"} holds the repository; restic '
            f'{lock["pid"]} made it on this computer, and that process is gone: removing it')
        if _run(cfg, repo, ['unlock'], log, 0, None, None, {}) == 0:
            lock = {}
            rc = _run(cfg, repo, args, log, nice, errors, added, lock)
    if rc == LOCK_EXIT and lock:
        locks[repo.name] = lock
    else:
        locks.pop(repo.name, None)
    return rc


def _run(cfg: Config, repo: Repository, args: list, log: Log, nice: int, errors: list | None, added: list | None,
         lock: dict) -> int:
    """One run of restic. Fills LOCK with what restic says of a lock that refused it: repository, pid, host, user,
    exclusive, created (ISO 8601), and seen."""
    check_ready(cfg, repo)
    log('restic', ' '.join(shlex.quote(a) for a in args))
    with start(cfg, repo, args, nice, stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as p:
        assert p.stdout
        for raw in p.stdout:
            line = raw.decode('utf-8', 'replace').rstrip('\n')
            log('  ' + line)
            if errors is not None and line.startswith('error: '):
                errors.append(line)
            m = ADDED.match(line) if added is not None else None
            if m and added is not None:
                added.append(int(float(m.group(1)) * UNITS[m.group(2)]))
            m = LOCKED_BY.search(line)
            if m:
                lock.update(repository=repo.name, pid=int(m.group(2)), host=m.group(3), user=m.group(4),
                            exclusive=bool(m.group(1)), created='', seen=iso())
            m = LOCK_CREATED.search(line)
            if m and lock:
                t = datetime.datetime.strptime(m.group(1), '%Y-%m-%d %H:%M:%S').astimezone()
                lock['created'] = iso(t)
    rc = p.returncode
    if rc < 0:
        rc = 128 - rc   # stopped by a signal: the shell's number
    log(f'restic exited with {rc}')
    return rc


def attribute_error(line: str) -> bool:
    """True if the error line says only that restic could not read an extended attribute of a file: restic then still
    backs up the file, its contents and its other metadata."""
    return line.startswith('error: can not obtain extended attribute ')


def capture(cfg: Config, repo: Repository, args: list) -> str:
    """Runs restic and returns what it prints on stdout. Fails on any exit other than 0."""
    with start(cfg, repo, args, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as p:
        out, errors = p.communicate()
    if p.returncode != 0:
        err = errors.decode('utf-8', 'replace').strip().splitlines()
        raise Fail(f'restic {args[0]} on {repo.name} exited with {p.returncode}: {err[-1] if err else "no message"}',
                   p.returncode)
    return out.decode('utf-8', 'replace')


def snapshots(cfg: Config, repo: Repository) -> list:
    return json.loads(capture(cfg, repo, ['--no-lock', 'snapshots', '--json']) or '[]')


# The options of restic that take a file or a folder of this Mac, and those whose value comes from the settings.
PATH_OPTIONS = ('--target', '--files-from', '--files-from-verbatim', '--files-from-raw', '--exclude-file',
                '--iexclude-file', '--include-file', '--iinclude-file', '--new-password-file', '--from-password-file',
                '--from-repository-file', '--cacert', '--tls-client-cert')
OUR_OPTIONS = re.compile(r'--(repo|repository-file|password-file|password-command|cache-dir)(=|$)|-[rp]')
TARGET = re.compile(r'(-[vqhlcnmxd]*t)=?(.*)', re.S)        # -t FOLDER, -tFOLDER, -vt FOLDER
BEFORE_COMMAND = ('--no-lock', '--json', '-v', '--verbose', '-q', '--quiet')


def absolute(args: list) -> list:
    """restic's ARGS with the paths of this Mac made absolute, because restic starts in the repository's folder. Refuses
    what it cannot read for sure: a path that stays relative would be taken as one inside the repository."""
    def path(p: str) -> str:
        if not p:
            raise Fail('an empty path', 64)
        return os.path.abspath(p)

    n = next((i for i, a in enumerate(args) if a not in BEFORE_COMMAND), len(args))
    name = args[n] if n < len(args) else ''
    if name.startswith('-') and name not in ('-h', '--help', '--version'):
        raise Fail(f'give the restic command first, then {name}', 64)
    if name in ('backup', 'generate', 'self-update', 'copy'):
        raise Fail('back up with: mpereira-backup backup' if name == 'backup' else f'restic {name} is not for here', 64)
    out, rest = args[:n + 1], args[n + 1:]
    while rest:
        a = rest.pop(0)
        option, eq, value = a.partition('=')
        short = TARGET.fullmatch(a) if not a.startswith('--') else None
        if a == '--':
            out += [a] + rest
            break
        if OUR_OPTIONS.match(a):
            raise Fail(f'{a}: that comes from the settings', 64)
        if short and short.group(2):
            out.append(short.group(1) + path(short.group(2)))
        elif option in PATH_OPTIONS and eq:
            out.append(f'{option}={path(value)}')
        elif short or option in PATH_OPTIONS:
            if not rest:
                raise Fail(f'{a} needs a path', 64)
            out += [a, path(rest.pop(0))]
        else:
            out.append(a)
    if name == 'mount' and not {'-h', '--help'} & set(out):
        # the folder comes last, or right after "mount"; elsewhere it looks like the value of an option
        at = len(out) - 1 if len(out) > n + 1 and not out[-1].startswith('-') else n + 1
        if at >= len(out) or out[at].startswith('-'):
            raise Fail('give the folder to mount on as the last argument', 64)
        out[at] = path(out[at])
    return out


def exec_restic(cfg: Config, repo: Repository, args: list) -> None:
    """Replaces this process with restic, for commands by hand: restore, ls, find, mount. On the system side it starts
    inside the repository's checked folder, as in start(), so the paths in ARGS become absolute first."""
    check_ready(cfg, repo)
    env = environment(cfg, repo)
    if cfg.side == 'system' and repo.repository.startswith('/'):
        args = absolute(args)
        folder = system.open_repo(cfg, repo)
        os.fchdir(folder)
        os.close(folder)
        env['RESTIC_REPOSITORY'] = 'local:.'
    if cfg.side == 'system':
        env.update({k: os.environ[k] for k in ('TERM', 'TZ') if k in os.environ})
    if 'RESTIC_PROGRESS_FPS' not in os.environ:
        del env['RESTIC_PROGRESS_FPS']   # in a terminal, restic's own progress display
    argv = command(cfg, repo, args)
    os.execve(argv[0], argv, env)


def forget_args(repo: Repository, dry_run: bool) -> list:
    if not repo.retention:
        raise Fail(f'{repo.name} has no "retention" settings', 78)
    args = ['forget']
    if repo.group_by:
        args += ['--group-by', repo.group_by]
    for key, value in repo.retention.items():
        for v in (value if isinstance(value, list) else [value]):
            args += [f'--{key}', str(v)]
    if dry_run:
        args.append('--dry-run')
    return args
