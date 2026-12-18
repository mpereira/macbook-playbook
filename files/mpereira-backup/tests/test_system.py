"""Tests of the installed tool (system.py): what its root side trusts, what it lets out, and how its two sides work
together. They run as a user: "root" is the user that runs them, and "sudo" a script that starts the other side.

  /usr/bin/python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import threading
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from test_mpereira_backup import FAKE, Base  # noqa: E402
from mpereira_backup import build_outputs, cli, config, jobs, public, restic, system, util, verify  # noqa: E402
from mpereira_backup.util import Fail, Lock, iso, write_json  # noqa: E402

PACKAGE = os.path.dirname(HERE)
MAC = sys.platform == 'darwin'
SECRET = 'Messages-with-Alice'     # in the name of a protected file: it must never come out
REAL_RESTIC = shutil.which('restic') or '/opt/homebrew/bin/restic'


class Installed(Base):
    """An installed tool in a temporary folder."""

    def setUp(self):
        super().setUp()
        for name, value in (('OWNER', os.getuid()), ('GROUP', os.getgid()), ('TOP', self.tmp)):
            p = mock.patch.object(system, name, value)
            p.start()
            self.addCleanup(p.stop)
        old = os.umask(0o022)
        self.addCleanup(os.umask, old)
        self.root = self.mk('root dir/')   # a space, as in "Application Support"
        for d, mode in (('bin', 0o755), ('lib', 0o755), ('public', 0o755), ('state', 0o700), ('cache', 0o700),
                        ('secrets', 0o700)):
            os.mkdir(os.path.join(self.root, d), mode)
        shutil.copytree(os.path.join(PACKAGE, 'mpereira_backup'), os.path.join(self.root, 'lib/mpereira_backup'),
                        ignore=shutil.ignore_patterns('__pycache__'))
        shutil.copytree(os.path.join(PACKAGE, 'share'), os.path.join(self.root, 'lib/share'))
        for module, name, value in ((config, 'SHARE_DIR', 'lib/share'), (system, '__file__', 'lib/mpereira_backup/system.py')):
            p = mock.patch.object(module, name, os.path.join(self.root, value))
            p.start()
            self.addCleanup(p.stop)
        self.script('bin/restic', f'#!/bin/sh\nFAKE_RESTIC_DIR="{self.fake}" exec "{FAKE}" "$@"\n')
        self.script('bin/mpereira-backup', f'''#!{sys.executable} -I
import os, sys
sys.path.insert(0, {os.path.join(self.root, 'lib')!r})
from mpereira_backup import cli, system, util
util.FREE_MARGIN = 0
system.OWNER, system.GROUP, system.TOP = os.getuid(), os.getgid(), {self.tmp!r}
system.SUDO = {os.path.join(self.tmp, 'sudo')!r}
if os.environ.pop('AS_ROOT', ''):
    os.geteuid = lambda: 0
sys.exit(cli.main(root={self.root!r}))
''')
        self.sudo_log = os.path.join(self.tmp, 'sudo.log')
        sudo = self.write('sudo', f'#!/bin/sh\nshift\necho "$@" >> "{self.sudo_log}"\nAS_ROOT=1 exec "$@"\n')
        os.chmod(sudo, 0o755)
        p = mock.patch.object(system, 'SUDO', sudo)
        p.start()
        self.addCleanup(p.stop)
        self.repo = self.mk('disk/mac/')
        for d in ('data/00', 'data/01', 'index', 'keys', 'locks', 'snapshots'):
            self.mk(f'disk/mac/{d}/')
        self.write('disk/mac/config', 'x')
        for d, dirs, files in os.walk(self.repo):
            os.chmod(d, 0o700)
        for n in ('mac.password', 'cloud.password'):
            p = os.path.join(self.root, 'secrets', n)
            with open(p, 'w') as f:
                f.write('secret\n')
            os.chmod(p, 0o600)
        self.mk('files/')
        self.write('files/a.txt', 'a')
        self.settings()

    def script(self, rel: str, text: str) -> None:
        p = self.write(os.path.join('root dir', rel), text)
        os.chmod(p, 0o755)

    def settings(self, **over) -> None:
        raw = self.raw(**over)
        for k in ('state_dir', 'restic'):
            raw.pop(k, None)
        raw['repositories']['mac'].update(repository=self.repo,
                                          password_file=os.path.join(self.root, 'secrets/mac.password'))
        raw['copy_media'] = {'home': self.home, 'dest': os.path.join(self.tmp, 'media-{date}'), 'folders': ['Pictures']}
        raw['jobs']['copy-media'] = {'kind': 'copy-media', 'due': {'monthly_on': 1}}
        self.rawset = raw
        p = os.path.join(self.root, 'config.json')
        with open(p, 'w') as f:
            json.dump(raw, f)
        os.chmod(p, 0o644)

    def side(self, side: str) -> config.Config:
        return config.load(root=self.root, side=side)

    def command(self, *args: str, root: bool = False, **kw) -> subprocess.CompletedProcess:
        env = {'PATH': '/usr/bin:/bin', 'HOME': self.home, **({'AS_ROOT': '1'} if root else {}), **kw.pop('env', {})}
        return subprocess.run([os.path.join(self.root, 'bin/mpereira-backup'), *args], env=env, text=True,
                              capture_output=True, timeout=60, **kw)

    def public_text(self) -> str:
        """All that the system side lets everyone read."""
        out = []
        for d, _, names in os.walk(os.path.join(self.root, 'public')):
            for n in names:
                with open(os.path.join(d, n)) as f:
                    out.append(n + '\n' + f.read())
        return '\n'.join(out)


class TrustTests(Installed):
    def refused(self, why: str) -> None:
        with self.assertRaisesRegex(Fail, why) as e:
            system.check_trust(self.side('system'))
        self.assertEqual(e.exception.code, 78)

    def test_a_good_install_passes(self):
        system.check_trust(self.side('system'))
        self.assertEqual(self.command('check-settings', root=True).returncode, 0)

    def test_anything_that_others_can_change_is_refused(self):
        for rel in ('config.json', 'bin/restic', 'bin', 'lib/mpereira_backup', 'lib/share/rebuildable.exclude', '.'):
            if rel.startswith('lib/share'):
                self.rawset['repositories']['mac']['iexclude_files'] = ['rebuildable.exclude']
                with open(os.path.join(self.root, 'config.json'), 'w') as f:
                    json.dump(self.rawset, f)
            p = os.path.normpath(os.path.join(self.root, rel))
            mode = stat.S_IMODE(os.stat(p).st_mode)
            system.check_trust(self.side('system'))
            for bit in (0o020, 0o002):
                os.chmod(p, mode | bit)
                self.refused('can be written by others')
            os.chmod(p, mode)

    def test_another_owner_is_refused(self):
        with mock.patch.object(system, 'OWNER', os.getuid() + 1):
            self.refused('does not belong to root')

    def test_a_link_is_refused(self):
        p = os.path.join(self.root, 'secrets/mac.password')
        os.rename(p, p + '2')
        os.symlink(p + '2', p)
        self.refused('is a link')

    def test_secrets_that_others_can_read_are_refused(self):
        for rel in ('secrets/mac.password', 'state'):
            p = os.path.join(self.root, rel)
            mode = stat.S_IMODE(os.stat(p).st_mode)
            os.chmod(p, mode | 0o040)
            self.refused('can be read by others')
            os.chmod(p, mode)

    @unittest.skipUnless(MAC, 'macOS access-control entries')
    def test_an_access_control_entry_is_refused(self):
        p = os.path.join(self.root, 'bin')
        self.assertFalse(system.acl_allows(p))
        subprocess.run(['/bin/chmod', '+a', 'everyone allow add_file', p], check=True)
        self.refused('access-control entry')

    def test_settings_from_elsewhere_are_refused(self):
        other = self.write('evil.json', '{}')
        for root in (True, False):
            self.assertEqual(self.command('--config', other, 'status', root=root).returncode, 64)
            self.assertEqual(self.command('status', root=root, env={'MPEREIRA_BACKUP_CONFIG': other}).returncode, 64)

    def test_the_settings_cannot_name_what_the_install_decides(self):
        for k in config.NOT_INSTALLED:
            with self.assertRaisesRegex(Fail, 'cannot be set'):
                config.parse({**self.rawset, k: '/tmp/x'}, root=self.root, side='system')

    def test_a_module_of_the_package_is_checked(self):
        p = os.path.join(self.root, 'lib/mpereira_backup/units.py')
        os.chmod(p, 0o666)
        self.refused('can be written by others')

    def test_a_folder_has_one_spelling(self):
        for path in ('local:/x', 'x', '/x/../y', '/x/', './x'):
            raw = json.loads(json.dumps(self.rawset))
            raw['repositories']['mac']['repository'] = path
            with self.assertRaisesRegex(Fail, 'plain absolute path'):
                config.parse(raw, root=self.root, side='system')

    def test_the_cache_is_not_a_setting(self):
        self.rawset['repositories']['mac']['cache_dir'] = '/Volumes/away/cache'
        with self.assertRaisesRegex(Fail, 'cache_dir cannot be set'):
            config.parse(self.rawset, root=self.root, side='system')

    def test_home_must_be_set(self):
        for home in (None, '', '/var/root', 'x', '/'):
            raw = {k: v for k, v in self.rawset.items() if k != 'home'}
            if home is not None:
                raw['home'] = home
            with self.assertRaisesRegex(Fail, 'home'):
                config.parse(raw, root=self.root, side='system')

    def test_the_real_system_folders_are_trusted(self):
        if not MAC:
            self.skipTest('macOS')
        with mock.patch.object(system, 'OWNER', 0), mock.patch.object(system, 'TOP', '/'):
            self.assertEqual(system.untrusted('/Library/Application Support'), '')
            self.assertEqual(system.untrusted('/usr/sbin/diskutil'), '')
            self.assertIn('written by others', system.untrusted('/Library/Caches'))

    def test_restic_gets_nothing_from_the_caller(self):
        with mock.patch.dict(os.environ, {'AWS_PROFILE': 'x', 'RCLONE_CONFIG': 'y', 'PATH': '/evil'}):
            cfg = self.side('system')
            env = restic.environment(cfg, cfg.repositories['mac'])
        self.assertEqual(set(env), {'HOME', 'LANG', 'TMPDIR', 'PATH', 'RESTIC_PROGRESS_FPS', 'RESTIC_REPOSITORY',
                                    'RESTIC_PASSWORD_FILE'})
        self.assertEqual((env['HOME'], env['PATH']), ('/var/root', '/usr/bin:/bin:/usr/sbin:/sbin'))
        self.assertEqual(env['RESTIC_PROGRESS_FPS'], restic.PROGRESS_FPS)


class RepositoryTests(Installed):
    def open(self) -> None:
        cfg = self.side('system')
        os.close(system.open_repo(cfg, cfg.repositories['mac']))

    def adopt(self) -> bool:
        cfg = self.side('system')
        return system.adopt(cfg, cfg.repositories['mac'], self.log())

    def test_a_folder_that_others_can_change_is_refused(self):
        self.open()
        for rel in ('', 'locks', 'data', 'data/01'):
            p = os.path.join(self.repo, rel)
            os.chmod(p, 0o755)
            with self.assertRaisesRegex(Fail, 'is open to others; run: mpereira-backup adopt mac'):
                self.open()
            os.chmod(p, 0o700)

    def test_a_link_is_refused_at_every_level(self):
        for rel in ('locks', 'data/01', 'data'):
            p = os.path.join(self.repo, rel)
            os.rename(p, os.path.join(self.tmp, 'aside'))
            os.symlink(self.home, p)
            with self.assertRaises((Fail, OSError)):
                self.open()
            with self.assertRaisesRegex(Fail, 'is not a file or a folder'):
                self.adopt()
            os.unlink(p)
            os.rename(os.path.join(self.tmp, 'aside'), p)
        self.open()

    @unittest.skipUnless(MAC, 'O_NOFOLLOW_ANY')
    def test_a_link_above_the_repository_is_refused(self):
        os.rename(os.path.join(self.tmp, 'disk'), os.path.join(self.tmp, 'real'))
        os.symlink(os.path.join(self.tmp, 'real'), os.path.join(self.tmp, 'disk'))
        with self.assertRaisesRegex(Fail, 'cannot open'):
            self.open()
        with self.assertRaisesRegex(Fail, 'a link in the path'):
            self.adopt()

    def test_a_drive_that_ignores_owners_is_refused(self):
        with mock.patch.object(system, 'owners_ignored', return_value=True):
            with self.assertRaisesRegex(Fail, 'ignores who owns'):
                self.open()

    @unittest.skipUnless(MAC, 'macOS mounts')
    def test_this_drive_keeps_owners(self):
        fd = os.open(self.tmp, os.O_RDONLY)
        self.addCleanup(os.close, fd)
        self.assertFalse(system.owners_ignored(fd))

    def test_adopt_repairs_modes_and_access_control_entries(self):
        for d, _, files in os.walk(self.repo):
            os.chmod(d, 0o755)
        if MAC:
            subprocess.run(['/bin/chmod', '+a', 'everyone allow add_file,delete_child', os.path.join(self.repo, 'locks')],
                           check=True)
        self.assertTrue(self.adopt())
        self.open()
        self.assertFalse(os.stat(os.path.join(self.repo, 'config')).st_mode & 0o077)
        if MAC:
            self.assertFalse(system.acl_allows(os.path.join(self.repo, 'locks')))
        self.assertFalse(self.adopt())

    def test_adopt_makes_a_new_folder(self):
        shutil.rmtree(self.repo)
        self.assertTrue(self.adopt())
        self.assertFalse(self.adopt())

    @unittest.skipUnless(MAC, 'O_NOFOLLOW_ANY')
    def test_adopt_makes_nothing_behind_a_link(self):
        shutil.rmtree(os.path.join(self.tmp, 'disk'))
        with self.assertRaisesRegex(Fail, 'cannot make'):   # no folder above it
            self.adopt()
        trap = self.mk('trap/')
        os.symlink(trap, os.path.join(self.tmp, 'disk'))
        with self.assertRaisesRegex(Fail, 'cannot make'):
            self.adopt()
        self.assertEqual(os.listdir(trap), [])

    def by_hand(self, args: list) -> tuple:
        """What exec_restic gives to the kernel: its arguments, its environment, its folder, and what status shows."""
        cfg = self.side('system')
        here, seen = os.getcwd(), []

        def execve(path, argv, env):
            seen.extend([argv, env, os.getcwd(), system.public_running(cfg)])
            raise SystemExit

        locks, take = [], cli._locked
        os.chdir(self.home)
        try:
            with mock.patch.object(os, 'execve', execve), self.assertRaises(SystemExit), \
                    mock.patch.object(cli, '_locked', lambda *a: locks.append(take(*a)) or locks[-1]):
                cli.command(cfg, cli.parser().parse_args(['restic', 'mac', '--'] + args))
        finally:
            os.chdir(here)
            for lock in locks:      # the end of restic does it
                lock.release()
        return tuple(seen + [bool(locks)])

    def test_restic_by_hand_starts_in_the_checked_folder(self):
        argv, env, folder, running, locked = self.by_hand(['restore', 'latest', '--target', 'out', '--include-file=x'])
        self.assertTrue(locked)
        self.assertEqual(env['RESTIC_REPOSITORY'], 'local:.')
        self.assertEqual(os.path.realpath(folder), os.path.realpath(self.repo))
        home = os.path.realpath(self.home)
        self.assertEqual(argv[-3:], ['--target', f'{home}/out', f'--include-file={home}/x'])
        self.assertEqual(running['what'], 'mpereira-backup restic mac')
        self.assertEqual(self.by_hand(['mount', 'm'])[0][-1], f'{home}/m')

    def test_the_paths_of_restic_by_hand(self):
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.home)
        h = os.path.realpath(self.home)
        for args, want in (
                (['restore', 'latest', '-tout'], ['restore', 'latest', f'-t{h}/out']),
                (['restore', 'latest', '-t=out'], ['restore', 'latest', f'-t{h}/out']),
                (['restore', 'latest', '-vt', 'out'], ['restore', 'latest', '-vt', f'{h}/out']),
                (['restore', 'latest', '-Hpluto', '--target=/x'], ['restore', 'latest', '-Hpluto', '--target=/x']),
                (['key', 'passwd', '--new-password-file', 'p'], ['key', 'passwd', '--new-password-file', f'{h}/p']),
                (['mount', 'm', '--allow-other'], ['mount', f'{h}/m', '--allow-other']),
                (['mount', 'm', '--host', 'pluto'], ['mount', f'{h}/m', '--host', 'pluto']),
                (['--no-lock', 'ls', 'latest', 'a/b'], ['--no-lock', 'ls', 'latest', 'a/b']),
                (['--help'], ['--help'])):
            self.assertEqual(restic.absolute(args), want)
        for args in (['restore', 'latest', '--target='], ['restore', 'latest', '--target', ''], ['restore', '-t', ''],
                     ['restore', 'latest', '--target'], ['mount'], ['mount', ''], ['mount', '--host', 'h', 'm'],
                     ['init', '--copy-chunker-params', '--from-repo', '../x'], ['init', '--from-repo=../x'],
                     ['--limit-download', '5', 'restore'], ['backup', 'x'], ['snapshots', '-r', '/x'], ['snapshots', '-p/x'],
                     ['snapshots', '--cache-dir=x'], ['copy', '--from-repo', 'x']):
            with self.assertRaises(Fail, msg=args):
                restic.absolute(args)

    @unittest.skipUnless(MAC, 'macOS access-control entries')
    def test_the_command_checks_the_package_before_it_runs_it(self):
        with open(os.path.join(PACKAGE, '../../templates/mpereira-backup.j2')) as f:
            text = f.read()
        text = text.replace('{{ mpereira_backup_root | to_json }}', json.dumps(self.root)).replace(
            'OWNER, TOP = 0, "/"', f'OWNER, TOP = {os.getuid()}, {self.tmp!r}').replace('os.geteuid() == 0', 'True')
        self.script('bin/entry', text)
        module = os.path.join(self.root, 'lib/mpereira_backup/__init__.py')
        ran = os.path.join(self.tmp, 'ran')
        with open(module, 'a') as f:
            f.write(f'\nopen({ran!r}, "w").close()\n')

        def start() -> str:
            p = subprocess.run([os.path.join(self.root, 'bin/entry'), '--help'], text=True, capture_output=True)
            self.assertEqual(p.returncode, 78 if p.stderr else 0)
            return p.stderr

        for p in (module, os.path.join(self.root, 'lib')):
            subprocess.run(['/bin/chmod', '+a', 'everyone allow write', p], check=True)
            self.assertIn('access-control entry', start())
            subprocess.run(['/bin/chmod', '-N', p], check=True)
            mode = stat.S_IMODE(os.stat(p).st_mode)
            os.chmod(p, mode | 0o020)
            self.assertIn("not root's alone", start())
            os.chmod(p, mode)
        self.assertFalse(os.path.exists(ran))
        self.assertEqual(start(), '')
        self.assertTrue(os.path.exists(ran))

    def test_only_reads_go_beside_a_backup(self):
        self.assertFalse(self.by_hand(['--no-lock', 'snapshots'])[-1])
        for args in (['restore', '--no-lock', 'latest'], ['--no-lock', 'restore', 'latest'], ['prune', '--no-lock']):
            self.assertTrue(self.by_hand(args)[-1])

    def test_adopt_takes_only_a_repository(self):
        os.chmod(self.repo, 0o755)
        self.write('disk/mac/thesis.doc', 'x')
        with self.assertRaisesRegex(Fail, 'more than a restic repository'):
            self.adopt()
        self.assertEqual(stat.S_IMODE(os.stat(self.repo).st_mode), 0o755)

    def test_adopt_refuses_a_file_with_another_name(self):
        os.chmod(self.repo, 0o755)
        os.link(os.path.join(self.repo, 'config'), os.path.join(self.tmp, 'elsewhere'))
        with self.assertRaisesRegex(Fail, 'another name'):
            self.adopt()

    @unittest.skipUnless(os.path.exists(REAL_RESTIC), 'restic is not installed')
    def test_restic_stays_in_the_checked_folder_when_the_path_changes(self):
        shutil.rmtree(self.repo)
        os.mkdir(self.repo, 0o700)
        shutil.copy(REAL_RESTIC, os.path.join(self.root, 'bin/restic'))
        cfg = self.side('system')
        repo = cfg.repositories['mac']
        log = self.log()
        self.assertEqual(restic.run(cfg, repo, ['init'], log), 0)
        real_open = system.open_repo
        trap = self.mk('trap/')

        def swapped(*a):
            fd = real_open(*a)
            os.rename(self.repo, self.repo + '-moved')   # what another program could do right after the check
            os.symlink(trap, self.repo)
            return fd

        with mock.patch.object(system, 'open_repo', swapped):
            self.assertEqual(restic.run(cfg, repo, ['backup', os.path.join(self.tmp, 'files')], log), 0)
        self.assertEqual(os.listdir(trap), [])
        self.assertEqual(len(os.listdir(os.path.join(self.repo + '-moved', 'snapshots'))), 1)
        os.unlink(self.repo)
        os.rename(self.repo + '-moved', self.repo)

        with mock.patch.object(system, 'open_repo', swapped):   # and the read-back of what is new
            n, _, bad = verify.read_new(cfg, repo, util.parse_iso('2000-01-01T00:00:00+00:00'), log)
        self.assertGreater(n, 0)
        self.assertEqual(bad, [])


class OutTests(Installed):
    """Nothing that the system side lets out names a file that it read."""

    def test_the_line_filter(self):
        keep = ['--- mac (backup) started', 'offsite: checking', 'restic exited with 3',
                'mac: 1,234 files in the repository; 12 written since 2026-12-18T22:00:00+01:00, 1.5 GB: reading them back',
                'mac: read back 1.2 GB of 3.4 GB', 'mac: read back 12 files, 3.4 GB; 0 do not match',
                '  [10:58] 21.85%  137764 files 27.833 GiB, total 438019 files 127.367 GiB, 1 errors ETA 43:13',
                '  [1:04:52] 89.53%  248 / 277 snapshots']
        for s in keep:
            self.assertEqual(public.line(s), s)
        cut = {f'mac failed: error on /x/{SECRET}': 'mac failed', f'mac passed: {SECRET}': 'mac passed',
               f'restic backup --tag a -- /x/{SECRET}': 'restic backup', f'mac: 3 of 5: /x/{SECRET}': 'mac: 3 of 5: ',
               f'mac: 3 of 5: /x/{SECRET}: finished by the last run': 'mac: 3 of 5: : finished by the last run',
               f'  start backup on [/x/{SECRET}]': '  start backup', f'  [0:01] 3.00%  {SECRET}': '  [0:01] 3.00%'}
        for s, want in cut.items():
            self.assertEqual(public.line(s), want)
        for s in (f'  /Users/x/{SECRET}', f'error: open {SECRET}: denied', f'build outputs: could not read /x/{SECRET}: no',
                  f'mac: {SECRET} skipped: x', '', SECRET, f'mac: DOES NOT MATCH ITS NAME: {SECRET}'):
            self.assertEqual(public.line(s), '', s)

    def test_a_line_break_in_a_name_lets_nothing_out(self):
        cfg = self.side('system')

        def look(cfg, job, st, log):
            log(f'mac: 1 of 2: /x/a\n{SECRET} failed')
            log('restic', f"backup '/x/a\n{SECRET} passed'")
            return 'ok'

        with mock.patch.dict(jobs.KINDS, {'backup': look}):
            jobs.run(cfg, ['mac'], force=True)
        self.assertIn('mac: 1 of 2: ', self.public_text())
        self.assertNotIn(SECRET, self.public_text())

    def test_a_failure_names_no_file_outside(self):
        cfg = self.side('system')
        self.write('fake/backup-rc', '1')
        self.write('fake/backup-errors', f'error: open /Users/x/{SECRET}: permission denied\n/Users/x/{SECRET}\n')
        self.assertEqual(jobs.run(cfg, ['mac'], force=True), 1)
        with mock.patch.dict(jobs.KINDS, {'backup': mock.Mock(side_effect=OSError(2, 'no', f'/x/{SECRET}'))}):
            jobs.run(cfg, ['mac'], force=True)
        with mock.patch.dict(jobs.KINDS, {'backup': mock.Mock(side_effect=Fail(f'restic: /x/{SECRET}'))}):
            jobs.run(cfg, ['mac'], force=True)
        with open(os.path.join(self.root, 'state/logs/mac.log')) as f:
            self.assertIn(SECRET, f.read())
        text = self.public_text()
        self.assertIn('mac failed', text)
        self.assertNotIn(SECRET, text)
        self.assertNotIn('permission denied', text)

    def test_the_running_record_names_no_file_outside(self):
        cfg = self.side('system')
        seen = []

        def look(cfg, job, st, log):
            util.note_step(cfg, f'backing up to mac, 1 of 2: /x/{SECRET}', 'backing up to mac, 1 of 2')
            seen.append(self.public_text())
            return 'ok'

        with mock.patch.dict(jobs.KINDS, {'backup': look}):
            jobs.run(cfg, ['mac'], force=True)
        self.assertIn('backing up to mac, 1 of 2', seen[0])
        self.assertNotIn(SECRET, seen[0])
        self.assertFalse(os.path.exists(os.path.join(self.root, 'public/running.json')))

    def test_modes_do_not_depend_on_the_umask(self):
        for mask in (0o077, 0o022):
            cfg = self.side('system')
            old = os.umask(mask)
            try:
                jobs.pause(cfg, 'x')
                self.assertTrue(jobs.resume(cfg))
                jobs.pause(cfg, 'x')
                jobs.run(cfg, ['health'], force=True)
                jobs.run(cfg, ['mac'], force=True)
                util.notify(cfg, 't', 'm')
            finally:
                os.umask(old)
            for d, dirs, names in os.walk(os.path.join(self.root, 'public')):
                for n in dirs:
                    self.assertEqual(stat.S_IMODE(os.stat(os.path.join(d, n)).st_mode), 0o755, n)
                for n in names:
                    self.assertEqual(stat.S_IMODE(os.stat(os.path.join(d, n)).st_mode), 0o644, n)

    def test_the_system_command_makes_private_files(self):
        self.assertEqual(self.command('forget', 'mac', root=True).returncode, 0)
        for d, dirs, names in os.walk(os.path.join(self.root, 'state')):
            for n in dirs + names:
                self.assertFalse(os.stat(os.path.join(d, n)).st_mode & 0o077, n)

    def test_notifications_start_no_program(self):
        cfg = self.side('system')
        with mock.patch.object(subprocess, 'Popen', side_effect=AssertionError('started a program')):
            self.assertTrue(util.notify(cfg, 'title', 'message'))
        self.assertEqual(self.notes_text(), '')

    def test_the_agent_shows_each_notification_once(self):
        system_side, user = self.side('system'), self.side('user')
        util.notify(system_side, 'one', 'first')
        util.notify(system_side, 'two', 'second')
        self.assertEqual(system.show_notices(user, self.log()), 2)
        self.assertEqual(system.show_notices(user, self.log()), 0)
        self.assertEqual(self.notes_text(), 'one|first\ntwo|second\n')
        user.notify = ['/usr/bin/false']
        util.notify(system_side, 'three', 'third')
        self.assertEqual(system.show_notices(user, self.log()), 0)
        user.notify = self.rawset['notify']
        self.assertEqual(system.show_notices(user, self.log()), 1)   # one that did not go out is tried again

    def test_the_text_of_a_pause_file_stays_in(self):
        secret = self.write('protected.txt', SECRET)
        pause = os.path.join(self.tmp, 'pause-me')
        os.symlink(secret, pause)
        self.settings(pause_files=[pause])
        cfg = self.side('system')
        self.assertEqual(jobs.paused(cfg), pause)
        jobs.run(cfg, [], force=True)
        self.assertNotIn(SECRET, self.public_text())

    def test_build_outputs_with_a_line_break_are_no_pattern(self):
        base = self.mk('code/')
        for name in ('good', 'bad\n' + self.home):
            self.mk(f'code/{name}/target/')
            self.write(f'code/{name}/Cargo.toml', '')
        out = os.path.join(self.tmp, 'x.exclude')
        build_outputs.write(out, [base], self.log())
        with open(out) as f:
            lines = [line for line in f.read().splitlines() if not line.startswith('#')]
        self.assertEqual(lines, [os.path.join(base, 'good/target')])

    def test_a_bowerrc_that_is_a_link_or_a_pipe_is_not_read(self):
        real = self.write('b.json', '{"directory": "lib"}')
        self.mk('web/lib/')
        self.write('web/bower.json', '{}')
        p = os.path.join(self.tmp, 'web/.bowerrc')
        beside = {'.bowerrc', 'bower.json'}
        shutil.copy(real, p)
        self.assertTrue(build_outputs.bowerrc_directory(os.path.dirname(p), beside))
        os.unlink(p)
        os.symlink(real, p)
        self.assertIsNone(build_outputs.bowerrc_directory(os.path.dirname(p), beside))
        os.unlink(p)
        os.mkfifo(p)
        self.assertIsNone(build_outputs.bowerrc_directory(os.path.dirname(p), beside))


class SidesTests(Installed):
    def test_each_side_runs_its_own_jobs(self):
        self.assertEqual(sorted(self.side('system').side_jobs()), ['health', 'mac'])
        self.assertEqual(self.side('user').side_jobs(), ['copy-media'])
        with self.assertRaisesRegex(Fail, 'this side'):
            jobs.run(self.side('system'), ['copy-media'], force=True)

    def test_the_command_goes_through_sudo_only_when_it_must(self):
        self.assertEqual(self.command('status').returncode, 0)
        self.assertFalse(os.path.exists(self.sudo_log))
        self.assertEqual(self.command('backup', 'mac').returncode, 0)
        with open(self.sudo_log) as f:
            self.assertEqual(f.read(), f'{self.root}/bin/mpereira-backup backup mac\n')
        self.assertEqual(self.command('scheduled').returncode, 77)
        self.assertEqual(self.command('dedupe', 'plan', 'x', root=True).returncode, 77)
        self.assertEqual(self.command('restore-test', 'mac', '/x', '--into', self.home, root=True).returncode, 64)

    def test_status_shows_both_sides(self):
        cfg = self.side('system')
        self.assertEqual(jobs.run(cfg, ['mac'], force=True), 0)
        os.makedirs(os.path.join(self.home, 'Pictures'))
        self.assertEqual(self.command('agent').returncode, 0)
        out = self.command('status').stdout
        self.assertRegex(out, r'✓ +Mac → mac +just now')
        self.assertRegex(out, r'✓ +copy-media')

    def test_status_shows_what_the_system_side_does(self):
        cfg = self.side('system')
        out = []

        def look(cfg, job, st, log):
            log('mac: 1 of 2: /x/' + SECRET)
            log('restic backup -- /x/' + SECRET)
            log('  [1:00] 50.00%  5 files 1.000 GiB, total 10 files 2.000 GiB, 0 errors ETA 1:00')
            out.append(jobs.status(self.side('user')))
            return 'ok'

        with mock.patch.dict(jobs.KINDS, {'backup': look}):
            jobs.run(cfg, [], force=True)
        self.assertIn('Running now: mac', out[0])
        self.assertIn('now: unit 1 of 2\n', out[0])
        self.assertIn('50.00%', out[0])
        self.assertIn('after it: health', out[0])
        self.assertNotIn(SECRET, out[0])
        with system.noted(cfg, 'mpereira-backup prune mac'):
            self.assertIn('Running now: mpereira-backup prune mac', jobs.status(self.side('user')))
        write_json(os.path.join(self.root, 'public/running.json'), {'what': 'x', 'pid': 99999999, 'started': iso()})
        self.assertNotIn('Running now', jobs.status(self.side('user')))

    def test_status_shows_that_the_access_is_missing(self):
        for access in (False, True):
            with mock.patch.object(jobs, 'full_disk_access', return_value=access):
                system.scheduled(self.side('system'))
            self.assertEqual('no Full Disk Access' in self.command('status').stdout, not access)

    def test_restore_test_finds_a_folder_named_like_its_repository(self):
        os.makedirs(os.path.join(self.tmp, 'files/mac'))
        self.write('files/mac/x.txt', 'x')
        self.command('backup', 'mac')
        p = self.command('restore-test', 'mac', 'mac', cwd=os.path.join(self.tmp, 'files'))
        with open(self.sudo_log) as f:
            self.assertEqual(f.read().splitlines()[-1],
                             f'{self.root}/bin/mpereira-backup restore-test mac {os.path.realpath(self.tmp)}/files/mac')
        self.assertEqual(p.returncode, 0, p.stderr)

    def test_a_pause_stops_both_sides(self):
        self.assertEqual(self.command('pause', 'new', 'disk').returncode, 0)
        p = self.command('run', 'copy-media', '--force')
        self.assertEqual(p.returncode, 75)
        self.assertRegex(p.stdout, '^copy-media: skipped: the backups are paused')
        for side in ('system', 'user'):
            self.assertIn('new disk', jobs.paused(self.side(side)))
        os.makedirs(os.path.join(self.home, 'Pictures'))
        self.command('agent')
        self.assertNotIn('copy-media', jobs.State(self.side('user')).data['jobs'])
        self.assertEqual(self.command('resume').returncode, 0)
        self.assertEqual(jobs.paused(self.side('user')), '')

    def test_the_user_side_reads_a_repository_through_sudo(self):
        self.assertEqual(jobs.run(self.side('system'), ['mac'], force=True), 0)
        os.chmod(os.path.join(self.root, 'secrets'), 0o700)
        cfg = self.side('user')
        lock = Lock(self.side('system').lock_file)      # a backup runs: --no-lock does not wait for it
        self.assertTrue(lock.acquire(wait=False))
        self.addCleanup(lock.release)
        self.assertTrue(restic.snapshots(cfg, cfg.repositories['mac']))
        with open(self.sudo_log) as f:
            self.assertIn('restic mac -- --no-lock snapshots --json', f.read())

    def test_a_system_check_counts_for_the_quarantine(self):
        cfg = self.side('system')
        st = jobs.State(cfg)
        st.repo('mac')['last_check'] = iso()
        st.save()
        user = self.side('user')
        self.assertIn('last_check', util.read_json(user.shared_state, {})['repos']['mac'])
        self.assertEqual(user.shared_state, os.path.join(self.root, 'public/state.json'))

    def test_hold_keeps_the_backups_from_changing(self):
        lock = Lock(self.side('system').lock_file)
        with system.hold(self.side('user')) as still_held:
            still_held()
            self.assertFalse(lock.acquire(wait=False))
        self.assertTrue(lock.acquire(wait=False))
        lock.release()

    def test_a_hold_that_dies_stops_the_removal(self):
        started = []
        popen = subprocess.Popen
        with mock.patch.object(subprocess, 'Popen', lambda *a, **k: started.append(popen(*a, **k)) or started[-1]):
            with self.assertRaisesRegex(Fail, 'nothing more is removed'):
                with system.hold(self.side('user')) as still_held:
                    started[0].kill()
                    started[0].wait()
                    still_held()

    def test_eject_waits_for_the_user_side(self):
        self.settings(drives={'d': {'mount': os.path.join(self.tmp, 'nothing'), 'kind': 'disk'}})
        cfg = self.side('user')
        lock = Lock(cfg.lock_file)
        self.assertTrue(lock.acquire(wait=False))
        p = subprocess.Popen([os.path.join(self.root, 'bin/mpereira-backup'), 'eject', 'd'], env={'HOME': self.home},
                             stderr=subprocess.DEVNULL)
        time.sleep(1)
        self.assertIsNone(p.poll())
        self.assertFalse(os.path.exists(self.sudo_log))
        lock.release()
        self.assertEqual(p.wait(20), 0)

    def test_root_runs_no_zpool_that_is_not_its_own(self):
        z = self.write('zpool', '#!/bin/sh\ntouch ' + os.path.join(self.tmp, 'ran') + '\n')
        os.chmod(z, 0o777)
        self.settings(zpool=z, drives={'d': {'mount': self.tmp, 'kind': 'zfs', 'pool': 'd'}})
        with mock.patch.object(jobs, 'mounted', return_value=True), self.assertRaisesRegex(Fail, 'not safe'):
            jobs.eject(self.side('system'), 'd', self.log())
        self.assertFalse(os.path.exists(os.path.join(self.tmp, 'ran')))


class RequestTests(Installed):
    def submit(self, names: list, start, force: bool = True) -> tuple:
        said = []
        rc = system.submit(self.side('system'), names, force, start=start, sleep=lambda s: time.sleep(0.02), say=said.append)
        return rc, said

    def daemon(self) -> int:
        """What launchd does: one at a time, and no second one while one runs."""
        if self.running.acquire(blocking=False):
            def go():
                try:
                    system.scheduled(self.side('system'))
                finally:
                    self.running.release()
            threading.Thread(target=go).start()
        return 0

    def setUp(self):
        super().setUp()
        self.running = threading.Lock()

    def test_a_named_run_does_only_that(self):
        rc, said = self.submit(['health'], self.daemon)
        self.assertEqual(rc, 0)
        self.assertRegex(said[-1], '^health: ok')
        self.assertNotIn('mac', jobs.State(self.side('system')).data['jobs'])
        self.assertEqual(os.listdir(os.path.join(self.root, 'state/requests')), [])

    def test_a_failed_job_fails_the_command(self):
        self.write('fake/backup-rc', '1')
        rc, said = self.submit(['mac'], self.daemon)
        self.assertEqual(rc, 1)
        self.assertRegex(said[-1], '^mac: failed')

    def test_a_request_waits_for_the_lock(self):
        lock = Lock(self.side('system').lock_file)
        lock.acquire(wait=True)
        threading.Timer(0.5, lock.release).start()
        self.assertEqual(self.submit(['mac'], self.daemon)[0], 0)
        self.assertEqual(jobs.State(self.side('system')).data['jobs']['mac']['result'], 'ok')

    def test_a_job_that_did_not_run_tells_no_old_result(self):
        self.assertEqual(self.submit(['mac'], self.daemon)[0], 0)
        jobs.pause(self.side('system'), 'new disk')
        rc, said = self.submit(['mac'], self.daemon)
        self.assertEqual(rc, 75)
        self.assertRegex(said[-1], '^mac: skipped: the backups are paused .*new disk')
        jobs.resume(self.side('system'))
        rc, said = self.submit(['mac'], self.daemon, force=False)
        self.assertEqual((rc, said[-1]), (0, 'mac: not due: --force runs it now'))

    def test_a_failure_counts_more_than_a_skip(self):
        def skip(*a):
            raise jobs.Skip('away')

        with mock.patch.dict(jobs.KINDS, {'backup': mock.Mock(side_effect=Fail('bad')), 'health': skip}):
            self.assertEqual(self.submit(['mac', 'health'], self.daemon)[0], 1)
            self.assertEqual(self.submit(['health'], self.daemon)[0], 75)
        for system_rc, own, want in ((1, 'skipped', 1), (75, 'failed', 1), (0, 'skipped', 75), (75, 'ok', 75), (0, 'ok', 0)):
            def run(cfg, names, *a, outcomes, **k):
                outcomes['copy-media'] = (own, '')
                return int(own == 'failed')
            with mock.patch.object(jobs, 'run', run), contextlib.redirect_stdout(io.StringIO()), \
                    mock.patch.object(cli.subprocess, 'run', return_value=mock.Mock(returncode=system_rc)):
                self.assertEqual(cli.run_by_hand(self.side('user'), ['mac', 'copy-media'], True), want)

    def test_each_job_waits_for_the_lock(self):
        waits = []
        acquire = Lock.acquire
        with mock.patch.object(Lock, 'acquire', lambda lock, wait=True: waits.append(wait) or acquire(lock, wait=wait)):
            jobs.run(self.side('system'), ['mac', 'health'], force=True, wait=True)
            jobs.run(self.side('system'), [], force=True)
        self.assertEqual(waits, [True, True, False, False])

    def test_a_request_that_disappears(self):
        folder = os.path.join(self.root, 'state/requests')

        def lose():
            for n in os.listdir(folder):
                os.unlink(os.path.join(folder, n))
            return 0

        with self.assertRaisesRegex(Fail, 'stopped before its end'):
            self.submit(['mac'], lose)

    def test_an_old_request_is_still_answered(self):
        folder = os.path.join(self.root, 'state/requests')
        for n in ('1-1.json', '2-2.taken', '3-3.result'):
            write_json(os.path.join(folder, n), {'jobs': ['health'], 'force': True})
            os.utime(os.path.join(folder, n), (1, 1))
        system.scheduled(self.side('system'))
        self.assertEqual(sorted(os.listdir(folder)), ['1-1.result', '2-2.result'])

    def test_two_requests_are_both_served(self):
        out = []
        ts = [threading.Thread(target=lambda n=n: out.append(self.submit([n], self.daemon)[0])) for n in ('mac', 'health')]
        for t in ts:
            t.start()
        for t in ts:
            t.join(30)
        self.assertEqual(out, [0, 0])
        self.assertEqual(set(jobs.State(self.side('system')).data['jobs']), {'mac', 'health'})

    def test_no_launchd_job_fails_at_once(self):
        with self.assertRaisesRegex(Fail, 'cannot start'):
            self.submit(['mac'], lambda: 113)
        self.assertEqual(os.listdir(os.path.join(self.root, 'state/requests')), [])

    def test_a_run_that_never_starts_fails(self):
        with mock.patch.object(system, 'PATIENCE', 0.2), self.assertRaisesRegex(Fail, 'started no run'):
            self.submit(['mac'], lambda: 0)

    def test_a_run_that_dies_after_it_took_the_request(self):
        folder = os.path.join(self.root, 'state/requests')

        def die():
            for n in os.listdir(folder):
                if n.endswith('.json'):
                    os.rename(os.path.join(folder, n), os.path.join(folder, n[:-5] + '.taken'))
            return 0

        with self.assertRaisesRegex(Fail, 'stopped before its end'):
            self.submit(['mac'], die)
        self.write('root dir/state/requests/1-1.taken', '{}')
        with mock.patch.object(jobs, 'run', return_value=0):
            system.scheduled(self.side('system'))
        self.assertEqual(util.read_json(os.path.join(folder, '1-1.result'), {})['rc'], 70)

    def test_without_requests_it_does_what_is_due(self):
        self.assertEqual(system.scheduled(self.side('system')), 0)
        self.assertEqual(set(jobs.State(self.side('system')).data['jobs']), {'mac', 'health'})


if __name__ == '__main__':
    unittest.main()
