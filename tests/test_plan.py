import json
import os
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import tests  # noqa: F401
import plan
import segments
from config import load_default_config

TEAM = {
    'loggedIn': True, 'authMethod': 'claude.ai', 'apiProvider': 'firstParty',
    'subscriptionType': 'team', 'email': 'someone@example.com',
    'orgName': 'Example Org',
}


def _result(payload, code=0):
    out = payload if isinstance(payload, str) else json.dumps(payload)
    return subprocess.CompletedProcess([], code, stdout=out, stderr='')


class PlanCase(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cache = Path(tmp.name) / 'plan.json'
        clean = {k: v for k, v in os.environ.items()
                 if not k.startswith(('ANTHROPIC_', 'CLAUDE_'))}
        self.now = 1_000_000.0
        for p in (
            mock.patch.object(plan, '_CACHE_FILE', self.cache),
            mock.patch.dict(os.environ, clean, clear=True),
            mock.patch.object(plan.time, 'time', lambda: self.now),
        ):
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(plan.subprocess, 'run', return_value=_result(TEAM))
        self.run_mock = p.start()
        self.addCleanup(p.stop)


class AuthInfoCache(PlanCase):
    def test_second_call_served_from_cache_until_ttl(self):
        self.assertEqual(plan.get_auth_info()['subscriptionType'], 'team')
        self.now += 299
        plan.get_auth_info()
        self.assertEqual(self.run_mock.call_count, 1)
        self.now += 2
        plan.get_auth_info()
        self.assertEqual(self.run_mock.call_count, 2)

    def test_personal_details_and_credentials_not_stored(self):
        os.environ['ANTHROPIC_API_KEY'] = 'sk-secret'
        plan.get_auth_info()
        stored = self.cache.read_text()
        for private in ('someone@example.com', 'Example Org', 'sk-secret'):
            self.assertNotIn(private, stored)

    def test_provider_flag_and_project_get_own_entries(self):
        plan.get_auth_info('/a')
        plan.get_auth_info('/b')
        os.environ['CLAUDE_CODE_USE_BEDROCK'] = '1'
        plan.get_auth_info('/a')
        self.assertEqual(self.run_mock.call_count, 3)

    def test_failure_keeps_last_answer_and_retries_after_a_minute(self):
        plan.get_auth_info()
        self.now += 301
        self.run_mock.side_effect = subprocess.TimeoutExpired('claude', 2)
        self.assertEqual(plan.get_auth_info()['subscriptionType'], 'team')
        plan.get_auth_info()
        self.assertEqual(self.run_mock.call_count, 2)
        self.now += 61
        plan.get_auth_info()
        self.assertEqual(self.run_mock.call_count, 3)

    def test_missing_binary_bad_output_and_logged_out_are_empty(self):
        cases = (
            {'side_effect': FileNotFoundError()},
            {'return_value': _result('unknown command')},
            {'return_value': _result('[]')},
            {'return_value': _result({'loggedIn': False, 'authMethod': 'none'}, 1)},
        )
        for i, kw in enumerate(cases):
            with self.subTest(i):
                self.run_mock.configure_mock(**{'side_effect': None, **kw})
                self.assertEqual(plan.get_auth_info(f'/p{i}'), {})

    def test_corrupt_cache_is_ignored(self):
        for text in ('nope', '[]', '{"entries": {"x": 1}}'):
            with self.subTest(text):
                self.cache.write_text(text)
                self.assertEqual(plan.get_auth_info()['subscriptionType'], 'team')


class PlanLabel(PlanCase):
    def _label(self, auth, provider, sub=None):
        return plan.plan_label({
            'authMethod': auth, 'apiProvider': provider, 'subscriptionType': sub})

    def test_labels(self):
        for args, want in (
            (('claude.ai', 'firstParty', 'team'), 'Team'),
            (('claude.ai', 'firstParty', 'max'), 'Max'),
            (('claude.ai', 'firstParty'), 'claude.ai'),
            (('api_key', 'firstParty'), 'API key'),
            (('oauth_token', 'firstParty'), 'Token'),
            (('third_party', 'bedrock'), 'Bedrock'),
            (('third_party', 'vertex'), 'Vertex'),
            (('third_party', 'somethingNew'), 'somethingNew'),
        ):
            with self.subTest(want):
                self.assertEqual(self._label(*args), want)
        self.assertEqual(plan.plan_label({}), '')

    def test_gateway_marker(self):
        os.environ['ANTHROPIC_BASE_URL'] = 'http://localhost:4000'
        self.assertEqual(self._label('claude.ai', 'firstParty', 'max'),
                         'Max via gateway')
        self.assertEqual(self._label('third_party', 'bedrock'), 'Bedrock')
        os.environ['ANTHROPIC_BASE_URL'] = 'https://api.anthropic.com'
        self.assertEqual(self._label('claude.ai', 'firstParty', 'max'), 'Max')


class RenderPlan(PlanCase):
    def test_renders_label_and_hides_when_unknown(self):
        cfg = {'icons': 'ascii'}
        self.assertIn('[P] Team', segments.render_segment('plan', {}, cfg, {}))
        self.run_mock.side_effect = FileNotFoundError()
        self.assertEqual(
            segments.render_segment('plan', {'cwd': '/other'}, cfg, {}), '')

    def test_color_follows_provider(self):
        colors = load_default_config()['colors']
        for provider, key in (
            ('firstParty', 'plan.anthropic'),
            ('bedrock', 'plan.aws'),
            ('mantle', 'plan.aws'),
            ('anthropicAws', 'plan.aws'),
            ('vertex', 'plan.google'),
            ('anthropicGoogleCloud', 'plan.google'),
            ('foundry', 'plan.azure'),
            ('somethingNew', 'plan.third_party'),
        ):
            with self.subTest(provider):
                self.assertEqual(plan.plan_color_key({'apiProvider': provider}), key)
                self.assertIn(key, colors)
        os.environ['ANTHROPIC_BASE_URL'] = 'http://localhost:4000'
        self.assertEqual(plan.plan_color_key({'apiProvider': 'firstParty'}),
                         'plan.gateway')
        self.assertIn('plan.gateway', colors)

    def test_render_uses_provider_color_unless_overridden(self):
        cfg = load_default_config()
        with mock.patch.object(segments, 'paint',
                               side_effect=lambda t, col, theme: col):
            self.assertEqual(segments.render_plan({}, cfg, {}), '#D97757')
            cfg['colors']['plan'] = 'accent'
            self.assertEqual(segments.render_plan({}, cfg, {}), 'accent')

    def test_default_layout_places_plan_after_effort(self):
        self.assertEqual(load_default_config()['lines'][0][:3],
                         ['model', 'effort', 'plan'])


if __name__ == '__main__':
    unittest.main()
