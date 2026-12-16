#!/usr/bin/env python3
"""Session registry behind `cct` — what to bring back after a reboot.

`cct` records every session it launches in
``~/.claude/plugin-data/cc-vitals/cct/<slot>.json`` (folder, claude args or
--exec command, dump dir). The producer side (ingest.py) separately keeps
``<dump-dir>/<slot>.session.json`` up to date with the CC session id running
in that slot. When `claude` exits normally, the pane's command line runs
``cct_sessions.py forget <slot>``; a reboot or crash kills the pane first,
so the record survives and `cct --restore` can relaunch it with
``claude -r <session-id>`` in the same folder and slot.

Subcommands (all output is for `bin/cct`, not for humans):
  record SLOT CWD EXEC_CMD DUMP_DIR -- [claude args...]
  launch-cmd SLOT [--resume]   print the tmux pane command; exit 3 when
                               --resume is asked but no session id is known
  list                         TSV: slot, cwd, last_seen, has_session_id,
                               kind (claude|exec), summary
  forget SLOT...               drop record, session-id file and manifests
"""
import json
import os
import shlex
import sys
import time
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(_HERE, 'lib'))

from publish import published_dir  # noqa: E402
from session_discovery import _safe_slot  # noqa: E402
from state import DATA_DIR, load_json, save_json_atomic  # noqa: E402

REGISTRY_DIR = DATA_DIR / 'cct'

# claude flags that pick which conversation to open. On restore they are
# replaced by `-r <current session id>`. Value: None = no value,
# 'optional' = takes the next arg if it doesn't look like a flag,
# 'required' = always takes the next arg.
_RESUME_FLAGS = {
    '-c': None, '--continue': None, '--fork-session': None,
    '-r': 'optional', '--resume': 'optional', '--from-pr': 'optional',
    '--session-id': 'required',
}


def registry_path(slot):
    return REGISTRY_DIR / f'{slot}.json'


def strip_resume_args(args):
    out = []
    i = 0
    while i < len(args):
        a = args[i]
        name = a.split('=', 1)[0]
        if name in _RESUME_FLAGS:
            kind = _RESUME_FLAGS[name]
            i += 1
            if '=' not in a and kind == 'required' and i < len(args):
                i += 1
            elif ('=' not in a and kind == 'optional' and i < len(args)
                  and not args[i].startswith('-')):
                i += 1
            continue
        out.append(a)
        i += 1
    return out


def _dump_env(rec):
    d = rec.get('dump_dir') or ''
    return {'CC_VITALS_DUMP_DIR': d} if d else {}


def session_id_for(rec):
    p = published_dir(_dump_env(rec)) / f"{rec['slot']}.session.json"
    sid = load_json(p).get('session_id')
    return sid if isinstance(sid, str) and sid.strip() else None


def last_seen(rec):
    p = published_dir(_dump_env(rec)) / f"{rec['slot']}.session.json"
    try:
        return max(p.stat().st_mtime, rec.get('created', 0))
    except OSError:
        return rec.get('created', 0)


def launch_cmd(rec, resume=False, plugin_root=_HERE):
    """The command string tmux runs in the pane (via its default shell).

    Shape: `sh -c 'env VARS... <shell> -c <inner> || <pause>; python3
    cct_sessions.py forget SLOT'`.
    The inner command runs in a child shell so that `$CC_VITALS_SLOT` etc.
    in an --exec string expand to the values set by `env` (they didn't
    when the string was the outer command itself). The trailing `forget`
    only runs when the inner command exits; a reboot kills the pane
    shell before it gets there, which is what keeps the record around."""
    slot = rec['slot']
    env = {'CC_VITALS_SLOT': slot}
    env.update(_dump_env(rec))
    if resume:
        sid = session_id_for(rec)
        if not sid:
            return None
    exec_cmd = rec.get('exec') or ''
    if exec_cmd:
        inner = exec_cmd
        if resume:
            env['CC_VITALS_RESUME_ID'] = sid
    else:
        args = list(rec.get('args') or [])
        if resume:
            args = strip_resume_args(args) + ['-r', sid]
        inner = ' '.join(shlex.quote(a) for a in ['claude'] + args)
    shell = os.environ.get('SHELL') or '/bin/sh'
    q = shlex.quote
    env_part = ' '.join(f'{k}={q(v)}' for k, v in env.items())
    forget = ' '.join(q(x) for x in (
        'python3', os.path.join(plugin_root, 'cct_sessions.py'), 'forget', slot))
    # On failure (e.g. claude rejecting an unknown flag), keep the pane
    # open so the error stays readable instead of tmux printing just
    # "[exited]". 130 is Ctrl-C: no pause for that.
    on_fail = ('{ s=$?; [ "$s" -eq 130 ] || { printf \'\\ncct: exited with '
               'status %s. Press Enter to close.\' "$s"; read -r _; }; }')
    script = f'env {env_part} {q(shell)} -c {q(inner)} || {on_fail}; {forget}'
    # Run under sh so the pane command doesn't depend on tmux's default
    # shell (which may be fish or similar).
    return f'sh -c {q(script)}'


def load_records():
    out = []
    try:
        paths = sorted(REGISTRY_DIR.glob('*.json'))
    except OSError:
        return out
    for p in paths:
        rec = load_json(p)
        if _safe_slot(rec.get('slot')) == p.stem:
            out.append(rec)
    return out


def forget(slot):
    rec = load_json(registry_path(slot))
    try:
        registry_path(slot).unlink()
    except OSError:
        pass
    d = published_dir(_dump_env(rec))
    for p in [d / f'{slot}.session.json', *d.glob(f'{slot}.line*.json')]:
        try:
            p.unlink()
        except OSError:
            pass


def _summary(rec):
    if rec.get('exec'):
        return '--exec ' + rec['exec']
    return ' '.join(['claude'] + list(rec.get('args') or []))


def main(argv):
    if not argv:
        print(__doc__, file=sys.stderr)
        return 2
    cmd, rest = argv[0], argv[1:]
    if cmd == 'record':
        if len(rest) < 5 or rest[4] != '--' or not _safe_slot(rest[0]):
            return 2
        slot, cwd, exec_cmd, dump_dir = rest[:4]
        rec = {'slot': slot, 'cwd': cwd, 'exec': exec_cmd,
               'dump_dir': dump_dir, 'args': rest[5:], 'created': time.time()}
        save_json_atomic(registry_path(slot), rec)
        return 0
    if cmd == 'launch-cmd':
        if not rest or not _safe_slot(rest[0]):
            return 2
        rec = load_json(registry_path(rest[0]))
        if not rec:
            return 4
        out = launch_cmd(rec, resume='--resume' in rest[1:])
        if out is None:
            return 3
        print(out)
        return 0
    if cmd == 'list':
        for rec in sorted(load_records(), key=last_seen, reverse=True):
            print('\t'.join([
                rec['slot'], rec.get('cwd', ''), str(int(last_seen(rec))),
                '1' if session_id_for(rec) else '0',
                'exec' if rec.get('exec') else 'claude',
                _summary(rec).replace('\t', ' ').replace('\n', ' '),
            ]))
        return 0
    if cmd == 'forget':
        for s in rest:
            if _safe_slot(s):
                forget(s)
        return 0
    return 2


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
