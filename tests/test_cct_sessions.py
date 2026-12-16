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


def pane_parts(cmd):
    """Words of the pane command before the `; python3 … forget` tail."""
    head, _, tail = cmd.rpartition('; python3 ')
    assert 'cct_sessions.py forget' in tail, cmd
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
            cmd,
            "env CC_VITALS_SLOT=a-1 /bin/sh -c 'claude --model opus'; "
            "python3 /p/scripts/cct_sessions.py forget a-1")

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
