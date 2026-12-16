"""Unit tests for `scripts/cct_sessions.py` (the registry behind
`cct --restore`) and `publish.publish_session`."""
import importlib
import json
import os
import shlex
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

_ROOT = os.path.join(os.path.dirname(__file__), '..', 'scripts')
sys.path.insert(0, os.path.join(_ROOT, 'lib'))
sys.path.insert(0, _ROOT)

import cct_sessions  # noqa: E402
import publish  # noqa: E402


def pane_script(cmd):
    """The POSIX script inside the pane command's `sh -c '…'`."""
    parts = shlex.split(cmd)
    assert parts[:2] == ['sh', '-c'] and len(parts) == 3, cmd
    return parts[2]


def pane_parts(cmd):
    """Words of the launch part of the pane script (before `|| …`)."""
    head, sep, _ = pane_script(cmd).partition(' || ')
    assert sep, cmd
    return shlex.split(head)


class StripResumeArgs(unittest.TestCase):
    def test_strips_resume_flags_and_values(self):
        self.assertEqual(
            cct_sessions.strip_resume_args(
                ['-r', 'abc', '--model', 'opus', '-c', '--fork-session']),
            ['--model', 'opus'])

    def test_optional_value_not_swallowing_next_flag(self):
        self.assertEqual(
            cct_sessions.strip_resume_args(['--resume', '--effort', 'high']),
            ['--effort', 'high'])

    def test_equals_forms(self):
        self.assertEqual(
            cct_sessions.strip_resume_args(
                ['--resume=abc', '--session-id=x', '--model=opus']),
            ['--model=opus'])

    def test_required_value(self):
        self.assertEqual(
            cct_sessions.strip_resume_args(['--session-id', '-weird', 'p']),
            ['p'])


class RegistryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.reg = base / 'cct'
        self.pub = base / 'published'
        p1 = mock.patch.object(cct_sessions, 'REGISTRY_DIR', self.reg)
        p2 = mock.patch.dict(os.environ, {'SHELL': '/bin/sh'})
        p3 = mock.patch.object(publish, 'DEFAULT_PUBLISHED_DIR', self.pub)
        for p in (p1, p2, p3):
            p.start()
            self.addCleanup(p.stop)

    def record(self, slot, exec_cmd='', dump_dir='', args=()):
        rc = cct_sessions.main(['record', slot, '/work/' + slot, exec_cmd,
                                dump_dir, '--', *args])
        self.assertEqual(rc, 0)
        return json.loads((self.reg / f'{slot}.json').read_text())

    def test_record_rejects_bad_slot(self):
        self.assertEqual(
            cct_sessions.main(['record', '../x', '/w', '', '', '--']), 2)

    def test_launch_cmd_fresh(self):
        rec = self.record('a-1', args=['--model', 'opus'])
        cmd = cct_sessions.launch_cmd(rec, plugin_root='/p/scripts')
        self.assertEqual(
            pane_parts(cmd),
            ['env', 'CC_VITALS_SLOT=a-1', '/bin/sh', '-c', 'claude --model opus'])
        self.assertTrue(pane_script(cmd).endswith(
            '; python3 /p/scripts/cct_sessions.py forget a-1'))

    def test_pane_script_behaviour(self):
        """Run the real pane script with a stub claude: success forgets
        silently, failure pauses for Enter then forgets, Ctrl-C (130)
        doesn't pause."""
        import subprocess
        with TemporaryDirectory() as d:
            stub = Path(d, 'claude')
            stub.write_text('#!/bin/sh\necho "claude $*"; exit "$1"\n')
            stub.chmod(0o755)
            fake_root = Path(d, 'root')
            fake_root.mkdir()
            Path(fake_root, 'cct_sessions.py').write_text(
                'import sys; print("forgot", sys.argv[2])\n')
            env = dict(os.environ, PATH=f'{d}:{os.environ["PATH"]}')
            for code, pauses in (('0', False), ('3', True), ('130', False)):
                rec = self.record('p-1', args=[code])
                cmd = cct_sessions.launch_cmd(rec, plugin_root=str(fake_root))
                out = subprocess.run(['sh', '-c', cmd], input='\n', env=env,
                                     capture_output=True, text=True,
                                     timeout=10).stdout
                self.assertIn(f'claude {code}', out)
                self.assertIn('forgot p-1', out)
                self.assertEqual('Press Enter' in out, pauses, out)

    def test_launch_cmd_resume_needs_session_id(self):
        rec = self.record('a-1')
        self.assertIsNone(cct_sessions.launch_cmd(rec, resume=True))

    def test_launch_cmd_resume_replaces_old_resume(self):
        rec = self.record('a-1', args=['-r', 'old', '--effort', 'high'])
        publish.publish_session('a-1', 'new-id')
        cmd = cct_sessions.launch_cmd(rec, resume=True)
        inner = pane_parts(cmd)[4]
        self.assertEqual(inner, 'claude --effort high -r new-id')

    def test_launch_cmd_exec_resume_sets_env_and_dump_dir(self):
        dump = os.path.join(self.tmp.name, 'mounted')
        rec = self.record('c-1', exec_cmd='docker exec -it x claude',
                          dump_dir=dump)
        publish.publish_session('c-1', 'sid9',
                                env={'CC_VITALS_DUMP_DIR': dump})
        parts = pane_parts(cct_sessions.launch_cmd(rec, resume=True))
        self.assertIn('CC_VITALS_RESUME_ID=sid9', parts)
        self.assertIn(f'CC_VITALS_DUMP_DIR={dump}', parts)
        self.assertIn('docker exec -it x claude', parts)

    def test_quoting_survives_shell(self):
        rec = self.record('q-1', args=["it's", '$HOME', 'a b'])
        inner = pane_parts(cct_sessions.launch_cmd(rec))[4]
        self.assertEqual(shlex.split(inner), ['claude', "it's", '$HOME', 'a b'])

    def test_forget_removes_record_session_and_manifests(self):
        self.record('f-1')
        publish.publish_session('f-1', 'sid')
        publish.publish_line('f-1', 0, {'items': []})
        publish.publish_line('f-1', 1, {'items': []})
        publish.publish_line('f-10', 0, {'items': []})
        cct_sessions.main(['forget', 'f-1'])
        self.assertFalse((self.reg / 'f-1.json').exists())
        self.assertEqual(sorted(p.name for p in self.pub.iterdir()),
                         ['f-10.line0.json'])

    def test_list_reports_session_id_presence(self):
        self.record('l-1')
        self.record('l-2', exec_cmd='x')
        publish.publish_session('l-2', 'sid')
        with mock.patch('builtins.print') as pr:
            cct_sessions.main(['list'])
        rows = {c.args[0].split('\t')[0]: c.args[0].split('\t')
                for c in pr.call_args_list}
        self.assertEqual(rows['l-1'][3:5], ['0', 'claude'])
        self.assertEqual(rows['l-2'][3:5], ['1', 'exec'])


class PublishSession(unittest.TestCase):
    def test_writes_once_and_on_change(self):
        with TemporaryDirectory() as d:
            env = {'CC_VITALS_DUMP_DIR': d}
            self.assertTrue(publish.publish_session('s', 'a', env=env))
            self.assertFalse(publish.publish_session('s', 'a', env=env))
            self.assertTrue(publish.publish_session('s', 'b', env=env))
            self.assertEqual(
                json.loads(Path(d, 's.session.json').read_text()),
                {'session_id': 'b'})

    def test_ignores_missing_id(self):
        with TemporaryDirectory() as d:
            env = {'CC_VITALS_DUMP_DIR': d}
            self.assertFalse(publish.publish_session('s', None, env=env))
            self.assertFalse(publish.publish_session('s', ' ', env=env))
            self.assertEqual(os.listdir(d), [])


if __name__ == '__main__':
    unittest.main()


class Shim(unittest.TestCase):
    """bin/cct-shim must follow the install path recorded by Claude Code,
    picking the most recently updated cc-vitals install."""

    SHIM = os.path.join(os.path.dirname(__file__), '..', 'bin', 'cct-shim')

    def make_install(self, base, version):
        root = Path(base, 'cache', version)
        (root / 'bin').mkdir(parents=True)
        cct = root / 'bin' / 'cct'
        cct.write_text(f'#!/bin/sh\necho "{version} $*"\n')
        cct.chmod(0o644)  # installs may drop the exec bit; shim must cope
        return str(root)

    def run_shim(self, config_dir, *args):
        import subprocess
        env = dict(os.environ, CLAUDE_CONFIG_DIR=config_dir)
        return subprocess.run(['sh', self.SHIM, *args], env=env,
                              capture_output=True, text=True, timeout=10)

    def test_runs_latest_install(self):
        with TemporaryDirectory() as d:
            old = self.make_install(d, '1.6.1')
            new = self.make_install(d, '1.7.1')
            Path(d, 'plugins').mkdir()
            Path(d, 'plugins', 'installed_plugins.json').write_text(json.dumps({
                'version': 2,
                'plugins': {
                    'other@m': [{'installPath': old, 'lastUpdated': '2030'}],
                    'cc-vitals@m': [
                        {'installPath': old, 'lastUpdated': '2026-05-14T10:00:00Z'},
                        {'installPath': new, 'lastUpdated': '2026-12-16T10:00:00Z'},
                        {'installPath': '/gone', 'lastUpdated': '2027'},
                    ]}}))
            r = self.run_shim(d, '--ls', 'a b')
            self.assertEqual(r.stdout, '1.7.1 --ls a b\n')

    def test_statusline_runs_mode_script_with_stdin(self):
        import subprocess
        with TemporaryDirectory() as d:
            root = self.make_install(d, '1.7.1')
            Path(root, 'scripts').mkdir()
            for name in ('statusline', 'ingest'):
                Path(root, 'scripts', f'{name}.py').write_text(
                    f'import sys; print("{name}", sys.stdin.read())\n')
            Path(d, 'plugins').mkdir()
            Path(d, 'plugins', 'installed_plugins.json').write_text(json.dumps(
                {'plugins': {'cc-vitals@m': [{'installPath': root}]}}))
            env = dict(os.environ, CLAUDE_CONFIG_DIR=d)
            for mode, name in (('native', 'statusline'), ('tmux', 'ingest')):
                r = subprocess.run(['sh', self.SHIM, '--statusline', mode],
                                   input='{"x":1}', env=env,
                                   capture_output=True, text=True, timeout=10)
                self.assertEqual(r.stdout, f'{name} {{"x":1}}\n')
            r = subprocess.run(['sh', self.SHIM, '--statusline', 'bogus'],
                               env=env, capture_output=True, text=True,
                               timeout=10)
            self.assertEqual(r.returncode, 2)

    def test_missing_install_explains(self):
        with TemporaryDirectory() as d:
            r = self.run_shim(d)
            self.assertEqual(r.returncode, 127)
            self.assertIn('not found', r.stderr)
