"""What the system side may tell everyone.

The scheduled backups run as root and can read what macOS keeps from other programs. Their state and logs name files
(restic prints the file it reads, and each one it cannot read), so both are private to root. `status`, which runs as the
user, needs some of it: this module makes the copy in ROOT/public, and lets through only text that cannot hold the name
of a file. What is not known to be safe is left out.
"""
from __future__ import annotations

import re

PUBLIC_JOB = ('last_attempt', 'last_success', 'result', 'failing_since', 'locks', 'last_skip', 'skip_reason')
PUBLIC_SOURCE = ('first_seen', 'last_backup')
PUBLIC_REPO = ('last_check', 'last_prune', 'read_new_since')
PUBLIC_TOP = ('last_run', 'full_disk_access')
HIDDEN = 'failed; see the log'

SIZE = r'[\d.]+ (?:B|KB|MB|GB|TB)'
WHOLE = [re.compile(p) for p in (
    r'--- \S+ \([a-z-]+\) started',
    r'\S+: checking',
    r'\S+: [\d,]+ files in the repository; [\d,]+ written since \S+, ' + SIZE + r': reading them back',
    r'\S+: read back ' + SIZE + ' of ' + SIZE,
    r'\S+: read back [\d,]+ files, ' + SIZE + r'; [\d,]+ do not match',
    r'restic exited with \d+',
)]
# Only the start of these is let through: the rest names files, folders or errors.
START = [re.compile(p) for p in (
    r'[\w.-]+ (?:passed|failed|skipped)\b',
    r'[\w.-]+: skipped\b',
    r'restic (?:backup|check|unlock|forget|prune)\b',
    r'  (?:load indexes|check all packs|check snapshots, trees and blobs|read group|read all data|read \d+/\d+|'
    r'start scan|start backup|scan finished|repository [0-9a-f]+ opened)\b',
)]
UNIT = re.compile(r'(\S+: \d+ of \d+: ).*?(: finished by the last run|: gone)?')
PROGRESS = re.compile(r'(  \[\d+(?::\d\d){1,2}\] [\d.]+%)(.*)')
PROGRESS_WORD = re.compile(r'[\d.,:/]+|(?:B|KiB|MiB|GiB|TiB|files|dirs|total|errors?|ETA|snapshots|packs),?')


def line(text: str) -> str:
    """The part of one line of a job's log that everyone may read, or ''."""
    for p in WHOLE:
        if p.fullmatch(text):
            return text
    m = UNIT.fullmatch(text)
    if m:
        return m.group(1) + (m.group(2) or '')
    m = PROGRESS.fullmatch(text)
    if m:
        return text if all(PROGRESS_WORD.fullmatch(w) for w in m.group(2).split()) else m.group(1)
    for p in START:
        m = p.match(text)
        if m:
            return m.group(0)
    return ''


def state(data: dict) -> dict:
    """The copy of state.json that everyone may read."""
    def only(d: dict, keys: tuple) -> dict:
        return {k: d[k] for k in keys if k in d}

    jobs = {}
    for name, j in data.get('jobs', {}).items():
        jobs[name] = only(j, PUBLIC_JOB)
        jobs[name]['message'] = j.get('public', HIDDEN if j.get('result') == 'failed' else '')
    return {**only(data, PUBLIC_TOP), 'jobs': jobs,
            'sources': {n: only(s, PUBLIC_SOURCE) for n, s in data.get('sources', {}).items()},
            'repos': {n: only(r, PUBLIC_REPO) for n, r in data.get('repos', {}).items()}}
