"""The scheduled side: which jobs are due, the hourly run, the state of each job and source, the reminders, pause and
resume, status, and eject.

launchd starts `mpereira-backup run` every hour and when a drive mounts. Each run goes through the jobs by kind (backups,
then copy-media, then checks, then health, so health reports on this run's results), in the order of the settings
within a kind, and runs those that are due and whose drives are mounted. A job whose drive is away is skipped, not
failed. One notification goes out when a job starts failing, and one when it passes again; the daily health job
reminds about sources that have had no backup for longer than their "remind_after_days".
"""
from __future__ import annotations

import calendar
import datetime
import math
import os
import re
import subprocess
import sys

from . import public, restic, system, units, verify
from .units import local_folder
from .config import Config, Job, drive_of_path
from .util import Fail, Lock, Log, clear_running, full_disk_access, human_age, human_bytes, iso, mounted, note_step, \
    notify, now, parse_iso, read_json, running_path, write_json, write_public, write_running

SLACK = datetime.timedelta(minutes=10)   # launchd's hourly start drifts; a job due "every hour" runs at each start
CONTINUE_WITHIN_HOURS = 24               # a backup that stopped less than this ago continues where it stopped
# A check that failed tries again a day later, not at each hourly run: each try of "check-data" downloads a twelfth of
# the B2 repository, and a lock or a full disk fails it again at once. A backup that failed tries again every hour.
CHECK_RETRY = datetime.timedelta(hours=24)
RUN_INTERVAL = 3600                      # launchd's StartInterval (mpereira_backup_interval_seconds), for status
TITLE = 'mpereira-backup'


class State:
    """STATE_DIR/state.json. Written only while the lock is held. The system side also writes the part of it that
    everyone may read to public/state.json."""

    def __init__(self, cfg: Config):
        self.public = os.path.join(cfg.public_dir, 'state.json') if cfg.side == 'system' else ''
        self.path = os.path.join(cfg.state_dir, 'state.json')
        self.data = read_json(self.path, {})
        for k in ('jobs', 'sources', 'repos'):
            self.data.setdefault(k, {})

    def job(self, name: str) -> dict:
        return self.data['jobs'].setdefault(name, {})

    def source(self, repo: str, source: str) -> dict:
        s = self.data['sources'].setdefault(f'{repo}/{source}', {})
        s.setdefault('first_seen', iso())
        return s

    def repo(self, name: str) -> dict:
        return self.data['repos'].setdefault(name, {})

    def save(self) -> None:
        write_json(self.path, self.data)
        if self.public:
            write_public(self.public, public.state(self.data))


def view(cfg: Config) -> State:
    """The state that status shows. The user's side reads what the system side publishes, and adds its own jobs."""
    st = State(cfg)
    if cfg.side == 'user':
        own = st.data['jobs']
        st.data = read_json(cfg.shared_state, {})
        for k in ('jobs', 'sources', 'repos'):
            st.data.setdefault(k, {})
        for name in cfg.side_jobs():
            st.data['jobs'].pop(name, None)
            if name in own:
                st.data['jobs'][name] = own[name]
    return st


# --- when a job is due ---

def boundary(due: dict, t: datetime.datetime) -> datetime.datetime | None:
    """For a job due at a time of day or a day of the month: the last such time at or before T."""
    if 'daily_at' in due:
        h, m = map(int, due['daily_at'].split(':'))
        b = t.replace(hour=h, minute=m, second=0, microsecond=0)
        return b if b <= t else b - datetime.timedelta(days=1)
    if 'monthly_on' in due:
        d = due['monthly_on']
        b = t.replace(day=d, hour=0, minute=0, second=0, microsecond=0)
        if b <= t:
            return b
        year, month = (t.year, t.month - 1) if t.month > 1 else (t.year - 1, 12)
        return b.replace(year=year, month=month, day=min(d, calendar.monthrange(year, month)[1]))
    return None


def is_due(job: Job, last: datetime.datetime | None, t: datetime.datetime) -> bool:
    if last is None:
        return True
    due = job.due
    if 'every_hours' in due:
        return t - last >= datetime.timedelta(hours=due['every_hours']) - SLACK
    if 'every_days' in due:
        return t - last >= datetime.timedelta(days=due['every_days']) - SLACK
    b = boundary(due, t)
    return b is not None and last < b


def next_due(job: Job, last: datetime.datetime | None, t: datetime.datetime) -> datetime.datetime:
    if last is None:
        return t
    due = job.due
    if 'every_hours' in due:
        return last + datetime.timedelta(hours=due['every_hours'])
    if 'every_days' in due:
        return last + datetime.timedelta(days=due['every_days'])
    b = boundary(due, t)
    if b is not None and last < b:
        return b
    if 'daily_at' in due:
        return (b or t) + datetime.timedelta(days=1)
    d = due['monthly_on']
    year, month = (t.year, t.month + 1) if t.month < 12 else (t.year + 1, 1)
    return t.replace(year=year, month=month, day=d, hour=0, minute=0, second=0, microsecond=0)


def period_start(job: Job, t: datetime.datetime) -> datetime.datetime:
    """The start of the period that T is in: a check that passed on a repository after it does not check it again."""
    due = job.due
    if 'every_hours' in due:
        return t - datetime.timedelta(hours=due['every_hours'])
    if 'every_days' in due:
        return t - datetime.timedelta(days=due['every_days'])
    return boundary(due, t) or t


def retry_after(job: Job, j: dict) -> datetime.datetime | None:
    """For a check that failed: the time it tries again (see CHECK_RETRY). None for any other job."""
    last = parse_iso(j.get('last_attempt'))
    if job.kind != 'check' or j.get('result') != 'failed' or last is None:
        return None
    return last + CHECK_RETRY - SLACK


# --- pause ---

def own_pause_file(cfg: Config) -> str:
    return os.path.join(cfg.public_dir or cfg.state_dir, 'PAUSED')   # both sides stop for the same file


def paused(cfg: Config) -> str:
    """Why the scheduled runs are paused, or '' if they are not."""
    for p in [own_pause_file(cfg)] + cfg.pause_files:
        if os.path.lexists(p):
            if cfg.side == 'system' and p != own_pause_file(cfg):
                return p   # not its text: the file could be a link to one that only the system side can read
            try:
                with open(p, errors='replace') as f:
                    why = f.read().strip().replace('\t', ' ')
            except OSError:
                why = ''
            return f'{p}: {why}' if why else p
    return ''


def pause(cfg: Config, reason: str) -> None:
    from .util import write_atomic
    write_atomic(own_pause_file(cfg), f'{iso()} {reason}\n', 0o644 if cfg.side else None)


def resume(cfg: Config) -> bool:
    try:
        os.remove(own_pause_file(cfg))
        return True
    except FileNotFoundError:
        return False


# --- the jobs ---

class Skip(Exception):
    """The job cannot run now, and that is not a failure: its drive is away."""


def drive_away(cfg: Config, name: str) -> str:
    d = cfg.drives[name]
    return '' if mounted(d.mount) else f'{d.mount} is not mounted'


def run_backup(cfg: Config, job: Job, st: State, log: Log) -> str:
    repo = cfg.repositories[job.repository]
    if repo.drive and drive_away(cfg, repo.drive):
        raise Skip(f'{repo.name} is on {repo.drive}: {drive_away(cfg, repo.drive)}')
    again = units.can_continue(cfg, repo.name, CONTINUE_WITHIN_HOURS)
    if again:
        log(f'{repo.name}: the last backup stopped before its end; this one continues from there')
    res = units.backup(cfg, repo.name, log, continuing=again, nice=job.nice)
    for s in res.done:
        st.source(repo.name, s)['last_backup'] = iso()
    if not res.done and res.skipped and res.rc == 0:
        raise Skip('; '.join(f'{k}: {v}' for k, v in res.skipped.items()))
    if res.rc not in (0, 3):
        raise Fail(exit_message('restic', res.rc, repo.name), res.rc, public=True)
    message = f'{len(res.done)} sources backed up in {res.units} snapshots'
    if res.skipped:
        message += '; skipped: ' + '; '.join(f'{k} ({v})' for k, v in res.skipped.items())
    if repo.forget_after_backup:
        note_step(cfg, f'forgetting old snapshots in {repo.name}')
        rc = restic.run(cfg, repo, restic.forget_args(repo, dry_run=False), log, nice=job.nice)
        if rc != 0:
            raise Fail(exit_message('forget', rc, repo.name), rc, public=True)
        r = st.repo(repo.name)
        last = parse_iso(r.get('last_prune'))
        if repo.prune_every_days and (last is None or now() - last >= datetime.timedelta(days=repo.prune_every_days)):
            note_step(cfg, f'pruning {repo.name}')
            rc = restic.run(cfg, repo, ['prune'] + repo.prune_args, log, nice=job.nice)
            if rc != 0:
                raise Fail(exit_message('prune', rc, repo.name), rc, public=True)
            r['last_prune'] = iso()
    if res.rc == 3 and not (res.attribute_errors and not res.other_errors):
        raise Fail(f'{message}, but restic could not read some files (exit 3); see the log', 3, public=True)
    warnings = []
    if res.rc == 3:
        # restic backed up every file; only some extended attributes are missing from the snapshots
        warnings.append(f'restic could not read the extended attributes of {res.attribute_errors} files; see the log')
    if repo.max_added_bytes and res.added_bytes > repo.max_added_bytes:
        # most often a new cache or build folder that no exclude covers yet
        grew = (f'this backup added {human_bytes(res.added_bytes)} to {repo.name}, over its limit of '
                f'{human_bytes(repo.max_added_bytes)}; look in the log for what it added, and exclude what can be '
                f'rebuilt')
        warnings.append(grew)
        notify(cfg, f'{TITLE}: {repo.name} grew', grew[0].upper() + grew[1:] + '.', log)
    for w in warnings:
        log(f'{repo.name}: warning: {w}')
    return '; '.join([message] + [f'warning: {w}' for w in warnings])


def exit_message(what: str, rc: int, repo_name: str) -> str:
    """Why restic failed, in one line: the lock that held it back, if a lock did."""
    lock = restic.locks.get(repo_name)
    if rc == restic.LOCK_EXIT and lock:
        return f'{repo_name} is {restic.lock_text(lock)}; see mpereira-backup status'
    return f'{what} exited with {rc}; see the log'


def run_check(cfg: Config, job: Job, st: State, log: Log) -> str:
    """Checks each repository of the job. A repository that passed in this period ("passed" in the job's state) is
    not checked again when the job tries again after another repository failed: each check of B2 downloads data."""
    j = st.job(job.name)
    start = period_start(job, now()) - SLACK
    passed = {n: s for n, s in j.get('passed', {}).items()
              if n in job.repositories and (parse_iso(s) or datetime.datetime.min.replace(tzinfo=start.tzinfo)) >= start}
    done, failed, away, earlier = [], [], [], []
    for name in job.repositories:
        repo = cfg.repositories[name]
        if name in passed:
            earlier.append(name)
            log(f'{name}: skipped, it passed this check at {passed[name]}')
            continue
        if not restic.drive_ready(cfg, repo):
            away.append(name)
            log(f'{name}: skipped, {cfg.drives[repo.drive].mount} is not mounted')
            continue
        args = ['check']
        if job.read_data_subset:
            args += ['--read-data-subset', f'{now().month}/12']
        note_step(cfg, f'checking {name}')
        log(f'{name}: checking')
        rc = restic.run(cfg, repo, args, log, nice=job.nice)
        if rc == 0:
            st.repo(name)['last_check'] = iso()
        if rc == 0 and job.read_new and local_folder(repo.repository):
            note_step(cfg, f'reading back what {name} gained since the last check')
            rc = read_new_since_last(cfg, repo, st, log)
        if rc == 0:
            passed[name] = iso()
        (done if rc == 0 else failed).append(name)
    if failed:
        j['passed'] = passed
        why = [f'{n} (locked)' if n in restic.locks else n for n in failed]
        raise Fail(f'check failed for {", ".join(why)}; see the log', public=True)
    j.pop('passed', None)
    if not done and not earlier:
        raise Skip('no repository is reachable: ' + ', '.join(away))
    return f'checked {", ".join(done + earlier)}' + (f'; away: {", ".join(away)}' if away else '')


def read_new_since_last(cfg: Config, repo, st: State, log: Log) -> int:
    """Reads back what a local repository gained since the last read-back that passed. The first time, it only
    records the time: "check-data" (--read-data-subset) covers what was there before."""
    r = st.repo(repo.name)
    start = now()
    since = parse_iso(r.get('read_new_since'))
    if not since:
        r['read_new_since'] = iso(start)
        log(f'{repo.name}: from now on, each check reads back what the repository gained since the last one')
        return 0
    _, _, bad = verify.read_new(cfg, repo, since, log)
    if bad:
        return 1
    r['read_new_since'] = iso(start)
    return 0


def reminders(cfg: Config, st: State) -> list:
    """(source key, days without a backup, the limit) for each source past its limit."""
    out = []
    t = now()
    for repo in cfg.repositories.values():
        for s in repo.sources:
            if not s.remind_after_days:
                continue
            rec = st.source(repo.name, s.name)
            last = parse_iso(rec.get('last_backup')) or parse_iso(rec['first_seen']) or t
            days = (t - last).total_seconds() / 86400
            if days > s.remind_after_days:
                out.append((repo.name, s.name, days, s.remind_after_days, rec.get('last_backup')))
    return out


def run_health(cfg: Config, job: Job, st: State, log: Log) -> str:
    late = reminders(cfg, st)
    for repo, source, days, limit, last in late:
        what = f'No backup of {source} in {repo} for {days:.0f} days' if last else \
            f'No backup of {source} in {repo} since this tool started {days:.0f} days ago'
        log(what)
        notify(cfg, f'{TITLE}: backup overdue', f'{what} (the limit is {limit:g}).', log)
    why = paused(cfg)
    if why:
        log(f'backups are paused: {why}')
        notify(cfg, f'{TITLE}: backups paused', f'Scheduled backups are paused ({why}). Run mpereira-backup resume.',
               log)
    no_access = st.data.get('full_disk_access') is False
    if no_access:
        log('the scheduled runs do not have Full Disk Access')
        notify(cfg, f'{TITLE}: no Full Disk Access',
               'The scheduled backups cannot read some folders. Give Full Disk Access to the launcher (see the README).', log)
    failing = [(n, j) for n, j in st.data['jobs'].items() if j.get('failing_since')]
    for n, j in failing:
        log(f'{n} has failed since {j["failing_since"]}: {j.get("message", "")}')
    return f'{len(late)} overdue, {len(failing)} failing' + (', paused' if why else '') + \
        (', no Full Disk Access' if no_access else '')


def run_copy_media(cfg: Config, job: Job, st: State, log: Log) -> str:
    from . import transfer
    m = cfg.media
    assert m
    if m.drive and drive_away(cfg, m.drive):
        raise Skip(drive_away(cfg, m.drive))
    return transfer.copy_media(cfg, log)


KINDS = {'backup': run_backup, 'check': run_check, 'health': run_health, 'copy-media': run_copy_media}


def record(cfg: Config, st: State, job: Job, ok: bool, message: str, log: Log, shown: str | None = None) -> None:
    """Records how JOB ended. SHOWN is what everyone may read of MESSAGE: a message of a failure can name files."""
    j = st.job(job.name)
    j['last_attempt'] = iso()
    j['message'] = message
    if cfg.side == 'system':
        j['public'] = message = message if shown is None else shown
    if ok:
        j['last_success'] = iso()
        j['result'] = 'ok'
        if j.get('failure_notified'):
            notify(cfg, f'{TITLE}: {job.name} passed', f'{job.name} passes again: {message}', log)
        j.pop('failing_since', None)
        j.pop('failure_notified', None)
        if job.notify_success:
            notify(cfg, f'{TITLE}: {job.name}', job.notify_success, log)
    else:
        j['result'] = 'failed'
        j.setdefault('failing_since', iso())
        # one notification for each failure; one that did not go out is tried again at the next failed run
        if not j.get('failure_notified') and notify(cfg, f'{TITLE}: {job.name} failed', message, log):
            j['failure_notified'] = iso()


def keep_locks(st: State, job: Job) -> None:
    """Records in the job's state the restic locks that held it back in this run, for status; clears them otherwise."""
    j = st.job(job.name)
    if restic.locks:
        j['locks'] = list(restic.locks.values())
    else:
        j.pop('locks', None)


def run_job(cfg: Config, job: Job, st: State, runlog: Log, then: tuple = ()) -> str:
    """Runs one job now, records it, and returns 'ok', 'failed', or 'skipped'. While it runs, STATE/running.json names
    it, with what it does now (util.note_step), its log, and the jobs that can follow (THEN), for status."""
    log = Log(os.path.join(cfg.state_dir, 'logs'), job.name, public=cfg.public_logs)
    log(f'--- {job.name} ({job.kind}) started')
    restic.locks.clear()
    write_running(cfg, {'job': job.name, 'pid': os.getpid(), 'started': iso(), 'step': '',
                        'log': getattr(log, 'path', ''), 'then': list(then)})
    try:
        return _run_job(cfg, job, st, runlog, log)
    finally:
        clear_running(cfg)


def _run_job(cfg: Config, job: Job, st: State, runlog: Log, log: Log) -> str:
    try:
        message = KINDS[job.kind](cfg, job, st, log)
    except Skip as e:
        log(f'{job.name} skipped: {e}')
        runlog(f'{job.name}: skipped: {e}')
        st.job(job.name).update(last_skip=iso(), skip_reason=str(e))
        st.save()
        return 'skipped'
    except Fail as e:
        log(f'{job.name} failed: {e}')
        runlog(f'{job.name}: failed: {e}')
        keep_locks(st, job)
        record(cfg, st, job, False, str(e), log, e.public)
        st.save()
        return 'failed'
    except Exception as e:   # a bug: recorded and notified as a failure, so it does not fail in silence
        log(f'{job.name} failed with an error in mpereira-backup: {e!r}')
        import traceback
        log(traceback.format_exc().rstrip())
        keep_locks(st, job)
        record(cfg, st, job, False, f'error in mpereira-backup: {e!r}', log,
               'failed with an error in mpereira-backup; see the log')
        st.save()
        return 'failed'
    log(f'{job.name} passed: {message}')
    runlog(f'{job.name}: passed: {message}')
    keep_locks(st, job)
    record(cfg, st, job, True, message, log)
    st.save()
    return 'ok'


# The order of a run: the backups first, so a check never holds back a backup; health last, so it sees this run.
# Ansible writes config.json with its keys sorted, so the order of the settings alone is not kept.
KIND_ORDER = {'backup': 0, 'copy-media': 1, 'check': 2, 'health': 3}


def ordered(selected: list) -> list:
    """SELECTED jobs by kind, in the order of the settings within a kind."""
    return sorted(selected, key=lambda job: KIND_ORDER.get(job.kind, len(KIND_ORDER)))


def run(cfg: Config, names: list, force: bool = False, wait: bool = False, outcomes: dict | None = None) -> int:
    """What launchd starts. Runs the jobs in NAMES (all if empty) that are due, or all of them with FORCE.
    Exit 0 unless a job failed (1). In an installed tool, only the jobs of this side (see system.py). WAIT waits for the
    lock: for a run that someone asked for. OUTCOMES, if given, gets (result, text) for each job selected: "ok", "failed",
    "skipped", or "not due", of this run and no earlier one."""
    outcomes = {} if outcomes is None else outcomes
    runlog = Log(os.path.join(cfg.state_dir, 'logs'), 'run')
    for n in names:
        if n not in cfg.jobs:
            raise Fail(f'no job named "{n}"; the jobs are: {", ".join(cfg.jobs)}', 64)
        if not cfg.on_this_side(cfg.jobs[n].kind):
            raise Fail(f'{n} does not run on this side', 64)
    selected = ordered([cfg.jobs[n] for n in (names or cfg.side_jobs())])
    why = paused(cfg)
    user = cfg.side == 'user'   # the system side tells of a pause and of the access, for both
    access = None if user else full_disk_access(cfg.home)
    failed = 0
    started = iso()
    for i, job in enumerate(selected):
        if why and job.kind != 'health':
            runlog(f'{job.name}: skipped, paused: {why}')
            outcomes[job.name] = ('skipped', f'the backups are paused ({why})')
            continue
        lock = Lock(cfg.lock_file)
        if not lock.acquire(wait=wait):
            runlog(f'locked by {lock.holder() or "another process"}; the rest wait for the next run')
            for jb in selected[i:]:
                if not (why and jb.kind != 'health'):
                    outcomes[jb.name] = ('skipped', 'another command or job has the lock')
            break
        try:
            st = State(cfg)
            if not names and st.data.get('last_run') != started:
                st.data['last_run'] = started   # the start of the last scheduled run: status says when the next starts
                st.save()
            if why and not user and not st.data.get('paused_notified'):
                # a notification that did not go out is tried again at the next run
                if notify(cfg, f'{TITLE}: backups paused', f'Scheduled backups are paused ({why}).', runlog):
                    st.data['paused_notified'] = iso()
                    st.save()
            elif not why and st.data.pop('paused_notified', None):
                st.save()
            if access is not None and st.data.get('full_disk_access') is not access:
                runlog(f'Full Disk Access: {"yes" if access else "no"}')
                st.data['full_disk_access'] = access
                st.save()
            last = parse_iso(st.job(job.name).get('last_success'))
            retry = retry_after(job, st.job(job.name))
            if not force and (not is_due(job, last, now()) or retry and now() < retry):
                outcomes[job.name] = ('not due', '--force runs it now')
                continue
            result = run_job(cfg, job, st, runlog, following(st, selected[i + 1:], force))
            j = st.job(job.name)
            outcomes[job.name] = (result, j.get('skip_reason' if result == 'skipped' else 'message', ''))
            if result == 'failed':
                failed += 1
        finally:
            lock.release()
    return 1 if failed else 0


def following(st: State, jobs_left: list, force: bool) -> tuple:
    """The names of JOBS_LEFT that this run will also do, as far as it is known now."""
    t = now()
    out = []
    for jb in jobs_left:
        j = st.data['jobs'].get(jb.name, {})
        wait = retry_after(jb, j)
        if force or (is_due(jb, parse_iso(j.get('last_success')), t) and not (wait and t < wait)):
            out.append(jb.name)
    return tuple(out)


# --- status ---
#
# What status prints, from the state, the settings, the lock, and running.json; it runs no restic:
#
#   mpereira-backup, Tue 8 Dec 14:12
#
#   Running now: check, started 13:04 (68 min ago)
#     checking tankette
#     progress: 90.61%  251 / 277 snapshots (1 min ago)
#     then: check-data, health
#
#   Backups
#     ✓ Mac  → tank      1 h ago      every hour      next ~15:04
#     ✗ Mac  → B2        3 days ago   daily at 02:00  OVERDUE (reminder after 3 days), retry ~15:04
#   ...
#   Problems
#     LOCKED   B2 (offsite) since 5 Dec 22:02, by restic 78306 on pluto, a process that is gone
#              blocks: Mac → B2, tank → B2, check, check-data
#              the next run removes it; to remove it now: mpereira-backup restic offsite unlock

PROGRESS = re.compile(r'^\[(\d+(?::\d\d){1,2})\]\s+(.*)$')   # restic's progress line: [1:04:52] 89.53%  248 / 277 snapshots
SYMBOL = {'ok': '✓', 'failed': '✗', 'running': '…', 'away': '–', 'never': '·'}


def computer() -> str:
    return 'Mac' if sys.platform == 'darwin' else restic.this_host()


def source_label(cfg: Config, s) -> str:
    """Where a source is: the drive it is on, or the computer."""
    d = units.source_drive(cfg, s)
    if not d and s.kind == 'paths' and s.paths:
        d = drive_of_path(cfg, s.paths[0])
    return d.name if d else computer()


def repo_label(repo) -> str:
    """Where a repository is: its drive, B2, S3, or its name."""
    if repo.drive:
        return repo.drive
    r = repo.repository
    if 'backblazeb2.com' in r or r.startswith('b2:'):
        return 'B2'
    if r.startswith('s3:'):
        return 'S3'
    return repo.name


def schedule_text(cfg: Config, job: Job) -> str:
    due = job.due
    if 'every_hours' in due:
        n = due['every_hours']
        text = 'every hour' if n == 1 else f'every {n:g} hours'
    elif 'every_days' in due:
        n = due['every_days']
        text = {1: 'daily', 7: 'weekly'}.get(n, f'every {n:g} days')
    elif 'daily_at' in due:
        text = f'daily at {due["daily_at"]}'
    else:
        d = due['monthly_on']
        text = f'monthly on the {d}{"th" if 10 <= d % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(d % 10, "th")}'
    repo = cfg.repositories.get(job.repository) if job.kind == 'backup' else None
    if repo and repo.drive and cfg.drives[repo.drive].kind == 'disk':
        text += ', when plugged in'
    return text


def ago(dt: datetime.datetime | None, t: datetime.datetime) -> str:
    if dt is None:
        return 'never'
    seconds = (t - dt).total_seconds()
    return 'just now' if seconds < 60 else f'{human_age(seconds)} ago'


def at(dt: datetime.datetime, t: datetime.datetime) -> str:
    """A time to come, as short as it can be said: ~15:04, tomorrow ~02:04, Wed ~10:04, Fri 1 Jan."""
    days = (dt.date() - t.date()).days
    if days <= 0:
        return f'~{dt:%H:%M}'
    if days == 1:
        return f'tomorrow ~{dt:%H:%M}'
    if days < 7:
        return f'{dt:%a} ~{dt:%H:%M}'
    return f'{dt:%a} {dt.day} {dt:%b}'


def when(dt: datetime.datetime, t: datetime.datetime) -> str:
    """A time gone by: today 13:03, 5 Dec 22:02, 5 Dec 2025."""
    if dt.date() == t.date():
        return f'today {dt:%H:%M}'
    if dt.year == t.year:
        return f'{dt.day} {dt:%b} {dt:%H:%M}'
    return f'{dt.day} {dt:%b} {dt.year}'


def next_start(st: State, t: datetime.datetime) -> datetime.datetime | None:
    """When the next scheduled run starts: launchd starts one every RUN_INTERVAL after the last."""
    last = parse_iso(st.data.get('last_run'))
    if last is None:
        return None
    k = int((t - last).total_seconds() // RUN_INTERVAL) + 1
    return last + datetime.timedelta(seconds=k * RUN_INTERVAL)


def next_run(job: Job, j: dict, st: State, t: datetime.datetime) -> datetime.datetime | None:
    """The scheduled run that will run JOB next: the first that starts once it is due, and for a check that failed,
    once its retry time has come."""
    due = next_due(job, parse_iso(j.get('last_success')), t)
    wait = retry_after(job, j)
    if wait and wait > due:
        due = wait
    start = next_start(st, t)
    if start is None:
        return due if due > t else None
    if due > start:
        start += datetime.timedelta(seconds=RUN_INTERVAL * math.ceil((due - start).total_seconds() / RUN_INTERVAL))
    return start


def table(rows: list) -> list:
    """ROWS as lines, each column as wide as its widest cell."""
    if not rows:
        return []
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    return ['  ' + '  '.join(c.ljust(w) for c, w in zip(r, widths)).rstrip() for r in rows]


LOG_TAIL = 512 * 1024         # what status reads of a job's log for the run that goes on: restic logs a line a minute
HISTORY_TAIL = 4 * 1024 * 1024  # what it reads for the earlier runs, to estimate how long this one takes
PHASE = re.compile(r'^(load indexes|check all packs|check snapshots, trees and blobs|read (?:group|all data|\d+/\d+).*|'
                   r'start (?:scan|backup).*|scan finished.*|repository [0-9a-f]+ opened.*)$')
READ_BACK = re.compile(r'^read back ([0-9.]+) (B|KB|MB|GB|TB) of ([0-9.]+) (B|KB|MB|GB|TB)$')
SIZE = {'B': 1, 'KB': 1e3, 'MB': 1e6, 'GB': 1e9, 'TB': 1e12}


def read_log(cfg: Config, name: str, tail: int) -> list:
    """The last TAIL bytes of job NAME's log, as (time, text) lines; the first line may be cut, and is dropped."""
    folder = cfg.state_dir if cfg.on_this_side(cfg.jobs[name].kind if name in cfg.jobs else '') else cfg.public_dir
    path = os.path.join(folder, 'logs', f'{name}.log')
    try:
        with open(path, 'rb') as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - tail))
            raw = f.read().decode('utf-8', 'replace').splitlines()
    except OSError:
        return []
    if size > tail and raw:
        raw = raw[1:]
    out = []
    for line in raw:
        stamp, _, text = line.partition(' ')
        out.append((stamp, text))
    return out


def runs_of(name: str, lines: list) -> list:
    """LINES cut into the runs of job NAME: (lines of the run, how it ended: 'passed', 'failed', 'skipped', or '')."""
    runs = []
    for stamp, text in lines:
        if text.startswith(f'--- {name} ('):
            runs.append([[(stamp, text)], ''])
        elif runs and not runs[-1][1]:
            runs[-1][0].append((stamp, text))
            for end in ('passed', 'failed', 'skipped'):
                if text.startswith(f'{name} {end}'):
                    runs[-1][1] = end
    return [(r[0], r[1]) for r in runs]


def job_log(cfg: Config, name: str) -> tuple:
    """The lines (time, text) that job NAME's log has from its last start on, and whether that run of it has ended."""
    runs = runs_of(name, read_log(cfg, name, LOG_TAIL))
    if not runs:
        return [], True
    return runs[-1][0], bool(runs[-1][1])


def the_time(stamp: str) -> datetime.datetime | None:
    try:
        return parse_iso(stamp)
    except ValueError:
        return None


def current_job(cfg: Config, since: datetime.datetime | None) -> str:
    """For a run that left no running.json (one from before it): the job whose log has a start and no end, the latest
    such; '' if none, as between two jobs."""
    best, best_t = '', None
    for name in cfg.jobs:
        lines, ended = job_log(cfg, name)
        if not lines or ended:
            continue
        t0 = the_time(lines[0][0])
        if t0 is None or (since and t0 < since - datetime.timedelta(minutes=5)):
            continue
        if best_t is None or t0 > best_t:
            best, best_t = name, t0
    return best


def place(cfg: Config, name: str) -> str:
    """A repository by name and place: "mac (on tank)", "offsite (B2)", "tankette"."""
    repo = cfg.repositories.get(name)
    if not repo:
        return name
    label = repo_label(repo)
    if label == name:
        return name
    return f'{name} (on {label})' if repo.drive else f'{name} ({label})'


def job_purpose(cfg: Config, job: Job, flows: list, t: datetime.datetime) -> str:
    """What JOB does, in a few words."""
    if job.kind == 'backup':
        return 'backs up ' + ' and '.join(f'{f[2]} → {f[3]}' for f in flows if f[4] is job)
    if job.kind == 'check':
        text = f'checks that each repository is whole ({", ".join(job.repositories)})'
        if job.read_data_subset:
            text += f', and reads part {t.month} of 12 of its data'
        if job.read_new:
            text += ', then reads back what a repository on a disk gained since the last check'
        return text
    if job.kind == 'copy-media':
        return f'copies new photos and videos to {cfg.media.dest}' if cfg.media else 'copies new photos and videos'
    return 'looks for overdue backups and failing jobs, and sends the reminders'


def repos_of_lines(repos: list, lines: list) -> list:
    """For the lines of one run of a check job: the repository each line is about ('' before the first). A check logs
    "NAME: checking" (or, before that line was logged, only "restic check", one for each repository in order),
    "NAME: skipped, ..." for one it does not check, and "NAME: ... reading them back" for a read-back."""
    out = []
    current, nxt, hold = '', 0, False   # hold: the next "restic check" is for the repository already named
    for _, text in lines:
        m = re.match(r'^(\S+): (skipped|checking$|.*reading them back|read back )', text)
        if m and m.group(1) in repos:
            i = repos.index(m.group(1))
            if m.group(2) == 'skipped':
                nxt = max(nxt, i + 1)
            else:
                current, nxt = m.group(1), max(nxt, i + 1)
                hold = m.group(2) == 'checking'
        elif text.startswith('restic unlock'):
            hold = True    # restic check runs again on the same repository after the unlock
        elif text.startswith('restic check'):
            if hold:
                hold = False
            elif nxt < len(repos):
                current = repos[nxt]
                nxt += 1
        out.append(current)
    return out


def check_times(cfg: Config, job: Job) -> dict:
    """How long each repository took, the last time this check passed on it: repository -> seconds."""
    times = {}
    for lines, end in runs_of(job.name, read_log(cfg, job.name, HISTORY_TAIL)):
        if not end:
            continue
        reps = repos_of_lines(list(job.repositories), lines)
        i = 0
        while i < len(lines):
            repo = reps[i]
            j = i
            while j < len(lines) and reps[j] == repo:
                j += 1
            if repo:
                seg = [text for _, text in lines[i:j]]
                exits = [text for text in seg if text.startswith('restic exited with ')]
                bad = any(re.search(r'\b[1-9][\d,]* do not match', text) for text in seg)
                t0, t1 = the_time(lines[i][0]), the_time(lines[min(j, len(lines) - 1)][0])
                if exits and exits[-1] == 'restic exited with 0' and not bad and t0 and t1:
                    times[repo] = (t1 - t0).total_seconds()
            i = j
    return times


def usual_time(cfg: Config, job: Job) -> float | None:
    """How long JOB took, in seconds: the middle of its last five runs that passed."""
    spans = []
    for lines, end in runs_of(job.name, read_log(cfg, job.name, HISTORY_TAIL)):
        t0, t1 = the_time(lines[0][0]), the_time(lines[-1][0])
        if end == 'passed' and t0 and t1:
            spans.append((t1 - t0).total_seconds())
    spans = sorted(spans[-5:])
    return spans[len(spans) // 2] if spans else None


def duration_text(seconds: float) -> str:
    m = max(1, round(seconds / 60))
    return f'{m} min' if m < 60 else f'{m // 60} h {m % 60} min' if m % 60 else f'{m // 60} h'


def clock(dt: datetime.datetime, t: datetime.datetime) -> str:
    """When something ends: "~15:25 (in 29 min)", or "any time now" when it is past."""
    left = (dt - t).total_seconds()
    if left < 60:
        return 'any time now'
    return f'{at(dt, t)} (in {duration_text(left)})'


def progress_eta(progress: str, elapsed: str, at_time: datetime.datetime | None) -> datetime.datetime | None:
    """When restic's step ends, from its progress line: restic's own ETA when it prints one (a backup), else the time
    so far divided by the share done."""
    if at_time is None:
        return None
    m = re.search(r'\bETA (\d+(?::\d\d){1,2})\b', progress)
    if m:
        return at_time + datetime.timedelta(seconds=clock_seconds(m.group(1)))
    m = re.match(r'^([0-9.]+)%', progress)
    if not m or not elapsed:
        return None
    done = float(m.group(1))
    if done <= 0 or done >= 100:
        return None
    spent = clock_seconds(elapsed)
    return at_time + datetime.timedelta(seconds=spent * (100 - done) / done)


def clock_seconds(text: str) -> int:
    """restic's durations: "20:57" (minutes, seconds) or "1:04:52" (hours, minutes, seconds)."""
    n = 0
    for part in text.split(':'):
        n = n * 60 + int(part)
    return n


def job_activity(cfg: Config, job: Job, lines: list, t: datetime.datetime) -> tuple:
    """What JOB does now, from its log since it started: which repository or unit, restic's phase and progress, and
    when the step ends. Returns (lines, when the job ends or None)."""
    out = []
    step_end = None
    current, current_from = '', None
    if job.kind == 'check':
        repos = list(job.repositories)
        reps = repos_of_lines(repos, lines)
        current = reps[-1] if reps else ''
        if current:
            current_from = the_time(lines[reps.index(current)][0])
            i = repos.index(current)
            text = f'now: {place(cfg, current)}, {i + 1} of {len(repos)}'
            if repos[i + 1:]:
                text += f'; then {", ".join(repos[i + 1:])}'
            out.append(text)
            # a read-back of what the repository gained: its pace so far says when it ends
            started_reading, last = None, None
            for k, (stamp, text) in enumerate(lines):
                if reps[k] != current or not text.startswith(f'{current}: '):
                    continue
                rest = text[len(current) + 2:]
                if rest.endswith('reading them back'):
                    started_reading, last = the_time(stamp), None
                m = READ_BACK.match(rest)
                if m:
                    last = (the_time(stamp), float(m.group(1)) * SIZE[m.group(2)], float(m.group(3)) * SIZE[m.group(4)],
                            rest)
            if started_reading and last and last[0] and last[1] > 0:
                pace = last[1] / max(1.0, (last[0] - started_reading).total_seconds())
                step_end = last[0] + datetime.timedelta(seconds=(last[2] - last[1]) / pace)
                out.append(f'reading back what it gained: {last[3]}; ends {clock(step_end, t)}')
    elif job.kind == 'backup':
        for _, text in lines:
            m = re.match(rf'^{re.escape(job.repository)}: (\d+) of (\d+): (.*)$', text)
            if m and not m.group(3).endswith((': finished by the last run', ': gone')):
                current = f'now: unit {m.group(1)} of {m.group(2)}' + (f', {m.group(3)}' if m.group(3) else '')
        if current:
            out.append(current)
    phase, progress, progress_at, elapsed = '', '', None, ''
    for stamp, text in lines:
        if not text.startswith('  '):
            if text.startswith('restic '):
                phase, progress = '', ''
            continue
        body = text.strip()
        m = PROGRESS.match(body)
        if m:
            elapsed, progress, progress_at = m.group(1), m.group(2), the_time(stamp)
        elif PHASE.match(body):
            phase, progress = body, ''
    if (phase or progress) and not (step_end and job.kind == 'check'):
        text = 'restic: ' + (phase or 'working')
        if progress:
            text += f', {progress} ({ago(progress_at, t)})'
            end = progress_eta(progress, elapsed, progress_at)
            if end:
                text += f'; this step ends {clock(end, t)}'
                step_end = step_end or end
        out.append(text)

    # when the whole job ends
    job_end = None
    if job.kind == 'check' and current:
        times = check_times(cfg, job)
        repos = list(job.repositories)
        later = repos[repos.index(current) + 1:]
        if current in times and all(r in times for r in later) and current_from:
            left = max(times[current] - (t - current_from).total_seconds(), 0.0)
            if step_end:
                left = max(left, (step_end - t).total_seconds())
            job_end = t + datetime.timedelta(seconds=left + sum(times[r] for r in later))
        else:
            unknown = [r for r in [current] + later if r not in times]
            out.append(f'no earlier check of {", ".join(unknown)} to say when the job ends')
    elif job.kind != 'check' and lines:
        usual, t0 = usual_time(cfg, job), the_time(lines[0][0])
        if usual and t0:
            job_end = t0 + datetime.timedelta(seconds=usual)
            if step_end and step_end > job_end:
                job_end = step_end
    return out, job_end


def running_lines(cfg: Config, st: State, t: datetime.datetime, flows: list) -> tuple:
    """The lines that say what holds the lock now and what it does, and the name of the job that runs, if a run
    holds it. A run names its job in running.json; a run from before running.json is read from the jobs' logs. The user's
    side cannot open the system side's lock: it reads the public record, whose process must still run."""
    r = system.public_running(cfg) if cfg.side == 'user' else None
    if r:
        started = parse_iso(r.get('started'))
        if r.get('job') not in cfg.jobs:
            head = f'Running now: {r.get("what", "a command")} (PID {r["pid"]}' + \
                (f', started {when(started, t)}' if started else '') + ')'
            return [head, '  the scheduled runs wait until it ends'], ''
        return job_lines(cfg, cfg.jobs[r['job']], r, t, flows), r['job']
    lock = Lock(cfg.lock_file)
    if lock.acquire(wait=False):
        lock.release()
        return [], ''
    holder = lock.holder()
    parts = holder.split(' ', 2)
    pid, since = (parts + ['', ''])[:2]
    args = parts[2] if len(parts) > 2 else ''
    started = parse_iso(since) if since[:1].isdigit() else None
    tokens = args.split()
    try:
        r = read_json(running_path(cfg.state_dir), None)
    except ValueError:
        r = None
    if not isinstance(r, dict) or str(r.get('pid')) != pid:
        r = None
    if r is None and 'run' not in tokens:
        what = f'mpereira-backup {args}'.strip()
        head = f'Running now: {what} (PID {pid}' + (f', started {when(started, t)}' if started else '') + ')'
        return [head, '  the scheduled runs wait until it ends'], ''
    name = r['job'] if r else current_job(cfg, started)
    if name not in cfg.jobs:
        return [f'Running now: a run (PID {pid}), between two jobs'], ''
    if r is None:
        # a run from before running.json: what follows it, from its arguments
        rest = tokens[tokens.index('run') + 1:]
        names = [x for x in rest if not x.startswith('-') and x in cfg.jobs]
        selected = ordered([cfg.jobs[n] for n in (names or cfg.side_jobs())])
        order = [jb.name for jb in selected]
        later = selected[order.index(name) + 1:] if name in order else []
        r = {'then': following(st, later, '--force' in rest)}
    return job_lines(cfg, cfg.jobs[name], r, t, flows), name


def job_lines(cfg: Config, job: Job, r: dict, t: datetime.datetime, flows: list) -> list:
    """The lines on the JOB that runs, from its record R and its log."""
    name = job.name
    lines_log, _ = job_log(cfg, name)
    begun = parse_iso(r.get('started'))
    if begun is None and lines_log:
        begun = the_time(lines_log[0][0])
    activity, job_end = job_activity(cfg, job, lines_log, t)
    head = f'Running now: {name}' + (f', started {begun:%H:%M} ({ago(begun, t)})' if begun else '')
    if job_end:
        head += f'; ends {clock(job_end, t)}'
    lines = [head, f'  {job_purpose(cfg, job, flows, t)}']
    if r.get('step') and not any(a.startswith('now:') for a in activity):
        activity.insert(0, r['step'])
    lines += [f'  {a}' for a in activity]
    if r.get('then'):
        lines.append('  after it: ' + ', '.join(r['then']))
    return lines


def job_state(cfg: Config, job: Job, j: dict, running: str) -> str:
    if job.name == running:
        return 'running'
    if j.get('result') == 'failed':
        return 'failed'
    if j.get('result') == 'ok':
        return 'ok'
    return 'never'


def status(cfg: Config) -> str:
    st = view(cfg)
    t = now()
    lines = [f'{TITLE}, {t:%a} {t.day} {t:%b %H:%M}', '']
    why = paused(cfg)
    if why:
        lines += [f'PAUSED: {why}', '']

    def job_note(job: Job, j: dict, state: str) -> str:
        if state == 'running':
            return 'running now'
        nr = next_run(job, j, st, t)
        if state == 'failed':
            return f'retry {at(nr, t)}' if nr else 'retry at the next run'
        return f'next {at(nr, t)}' if nr else 'at the next run'

    # Backups: one line for each source, from where it is to where its repository is.
    flows, seen = [], set()
    for repo in cfg.repositories.values():
        job = next((jb for jb in cfg.jobs.values() if jb.kind == 'backup' and jb.repository == repo.name), None)
        for s in repo.sources:
            frm, to = source_label(cfg, s), repo_label(repo)
            if (frm, to) in seen:
                frm = f'{frm} ({s.name})'
            seen.add((frm, to))
            flows.append((repo, s, frm, to, job))
    running, running_job = running_lines(cfg, st, t, flows)
    if running:
        lines += running + ['']
    width = max((len(f[2]) for f in flows), default=0)
    rows = []
    for repo, s, frm, to, job in flows:
        rec = st.data['sources'].get(f'{repo.name}/{s.name}', {})
        last = parse_iso(rec.get('last_backup'))
        notes = []
        if s.remind_after_days and last and (t - last).total_seconds() >= s.remind_after_days * 86400:
            notes.append(f'OVERDUE (reminder after {s.remind_after_days:g} days)')
        if job is None:
            state, schedule = 'never', '-'
            notes.append('no job backs it up')
        else:
            j = st.data['jobs'].get(job.name, {})
            state, schedule = job_state(cfg, job, j, running_job), schedule_text(cfg, job)
            away = units.source_missing(cfg, s) or (drive_away(cfg, repo.drive) if repo.drive else '')
            if away and state != 'running':
                state = 'away'
                notes.append(away)
            else:
                notes.append(job_note(job, j, state))
        if state == 'never' and last:
            state = 'ok'
        rows.append([SYMBOL[state], f'{frm:<{width}} → {to}', ago(last, t), schedule, ', '.join(notes)])
    lines += ['Backups'] + table(rows)

    for title, kinds in (('Checks', ('check',)), ('Other jobs', ('copy-media', 'health'))):
        rows = []
        for job in cfg.jobs.values():
            if job.kind not in kinds:
                continue
            j = st.data['jobs'].get(job.name, {})
            state = job_state(cfg, job, j, running_job)
            last = parse_iso(j.get('last_success'))
            rows.append([SYMBOL[state], job.name, schedule_text(cfg, job),
                         f'last passed {ago(last, t)}' if last else 'never passed', job_note(job, j, state)])
        if rows:
            lines += ['', title] + table(rows)

    # Problems: each lock once, with what it blocks and how to remove it; then each failing job that no lock explains.
    problems, failing = [], []
    blocked = {}
    for job in ordered(list(cfg.jobs.values())):
        j = st.data['jobs'].get(job.name, {})
        if j.get('result') != 'failed':
            continue
        for lock in j.get('locks', []):
            blocked.setdefault(lock.get('repository', ''), (lock, []))[1].append(job)
        if not j.get('locks'):
            what = ', '.join(f[2] + ' → ' + f[3] for f in flows if f[4] is job) or job.name
            message = j.get('message', '')
            if job.kind == 'backup' and message.startswith(f'{job.repository}: '):
                message = message[len(job.repository) + 2:]
            since = parse_iso(j.get('failing_since'))
            failing.append(('FAILING', f'{what}: {message}', [f'since {when(since, t)}'] if since else []))
    for name, (lock, js) in blocked.items():
        repo = cfg.repositories.get(name)
        label = repo_label(repo) if repo else name
        where = f'{label} ({name})' if label != name else name
        what = []
        for job in js:
            what += [f[2] + ' → ' + f[3] for f in flows if f[4] is job] or [job.name]
        detail = [f'blocks: {", ".join(what)}']
        fix = f'mpereira-backup restic {name} unlock'
        if restic.dead_here(lock):
            detail.append(f'the next job that uses it removes it; to remove it now: {fix}')
        elif lock.get('host', '').split('.')[0] == restic.this_host():
            detail.append(f'it goes when that restic ends; if it hangs, stop it, then: {fix}')
        else:
            detail.append(f'if no restic runs on {lock.get("host", "that computer")}: {fix}')
        created = parse_iso(lock.get('created'))
        text = restic.lock_text(lock, when(created, t) if created else '')
        problems.append(('LOCKED', f'{where} {text[len("locked "):]}', detail))
    if st.data.get('full_disk_access') is False:
        problems.append(('ACCESS', 'the scheduled backups have no Full Disk Access, and leave out what macOS keeps from them',
                         ['to give it: "Full Disk Access" in the README of mpereira-backup']))
    problems += failing
    if problems:
        lines += ['', 'Problems']
        for label, head, detail in problems:
            lines.append(f'  {label:8} {head}')
            lines += [f'  {"":8} {d}' for d in detail]

    drives = ' · '.join(f'{d.name} {"mounted" if mounted(d.mount) else "not mounted"}' for d in cfg.drives.values())
    if drives:
        lines += ['', f'Drives: {drives}']
    return '\n'.join(lines)


# --- eject ---

def eject(cfg: Config, name: str, log: Log) -> int:
    if name not in cfg.drives:
        raise Fail(f'no drive named "{name}"; the drives are: {", ".join(cfg.drives)}', 64)
    d = cfg.drives[name]
    if not mounted(d.mount):
        log(f'{d.mount} is not mounted; nothing to eject')
        return 0
    lock = Lock(cfg.lock_file)
    if not lock.acquire(wait=False):
        log(f'waiting for the running job to finish: {lock.holder()}')
        lock.acquire(wait=True)
    try:
        sudo = [] if cfg.side == 'system' else [system.SUDO]
        argv = d.eject or (sudo + [cfg.zpool, 'export', d.pool] if d.kind == 'zfs'
                           else ['/usr/sbin/diskutil', 'eject', d.mount])
        if cfg.side == 'system':
            why = system.untrusted(os.path.realpath(argv[0]))
            if why:
                raise Fail(f'not safe to run as root: {why}; run the playbook\'s zfs tag', 78)
        log('running: ' + ' '.join(argv))
        rc = subprocess.run(argv).returncode
        if rc != 0 or mounted(d.mount):
            raise Fail(f'{d.mount} is still mounted (exit {rc}); do not unplug it', rc or 1)
        log(f'{d.name} is ejected; you can unplug it')
        return 0
    finally:
        lock.release()
