"""Subscription plan / inference provider detection.

CC's statusline payload carries neither, so we ask `claude auth status`,
which reports `authMethod`, `apiProvider` and `subscriptionType`. It takes
~80ms, too slow for every render, so results are cached on disk.

CC passes its environment (including `env` from settings.json) on to the
statusline command, so the child process sees the same provider flags as the
session. Those flags are part of the cache key: a Bedrock session and a
subscription session running side by side never share an entry.

The command also prints the account's email and organization. Only the three
fields in `_FIELDS` are kept; nothing else reaches the disk.
"""
import json
import os
import shutil
import subprocess
import time
from pathlib import Path
from urllib.parse import urlparse

from state import DATA_DIR, load_json, save_json_atomic

_CACHE_FILE = DATA_DIR / 'plan.json'
DEFAULT_CACHE_TTL_SECONDS = 300.0
DEFAULT_TIMEOUT_SECONDS = 2.0
# Retry sooner after a failed lookup or while logged out.
_EMPTY_TTL_SECONDS = 60.0
_PRUNE_AFTER_SECONDS = 86400

_FIELDS = ('authMethod', 'apiProvider', 'subscriptionType')

_KEY_VARS = (
    'CLAUDE_CONFIG_DIR',
    'CLAUDE_CODE_USE_BEDROCK',
    'CLAUDE_CODE_USE_VERTEX',
    'CLAUDE_CODE_USE_FOUNDRY',
    'CLAUDE_CODE_USE_MANTLE',
    'CLAUDE_CODE_USE_ANTHROPIC_AWS',
    'CLAUDE_CODE_USE_ANTHROPIC_GOOGLE_CLOUD',
)
# Credentials: only whether they are set goes into the key, never the value.
_KEY_SECRETS = (
    'ANTHROPIC_API_KEY',
    'ANTHROPIC_AUTH_TOKEN',
    'CLAUDE_CODE_OAUTH_TOKEN',
)

_PROVIDER_LABELS = {
    'bedrock': 'Bedrock',
    'vertex': 'Vertex',
    'foundry': 'Foundry',
    'mantle': 'Mantle',
    'anthropicAws': 'Claude on AWS',
    'anthropicGoogleCloud': 'Claude on GCP',
}
# Provider -> config color key; the brand hex values live in default-config.json.
_PROVIDER_COLOR_KEYS = {
    'bedrock': 'plan.aws',
    'mantle': 'plan.aws',
    'anthropicAws': 'plan.aws',
    'vertex': 'plan.google',
    'anthropicGoogleCloud': 'plan.google',
    'foundry': 'plan.azure',
}
_AUTH_LABELS = {
    'claude.ai': 'claude.ai',
    'oauth_token': 'Token',
    'api_key': 'API key',
    'api_key_helper': 'API key',
}


def _cache_key(project_dir):
    parts = [f'{v}={os.environ.get(v, "")}' for v in _KEY_VARS]
    parts += [f'{v}={"set" if os.environ.get(v) else ""}' for v in _KEY_SECRETS]
    # Project settings can define an apiKeyHelper, so the answer may vary.
    parts.append(f'project={project_dir or ""}')
    return '|'.join(parts)


def _find_claude():
    override = os.environ.get('CC_VITALS_CLAUDE_BIN')
    if override:
        return override
    return shutil.which('claude') or str(Path.home() / '.local' / 'bin' / 'claude')


def _query_auth_status(project_dir, timeout):
    """Run `claude auth status`. Returns the kept fields, {} when logged out,
    or None when the lookup failed."""
    cwd = project_dir if project_dir and os.path.isdir(project_dir) else None
    try:
        r = subprocess.run(
            [_find_claude(), 'auth', 'status'],
            stdin=subprocess.DEVNULL, capture_output=True, text=True,
            timeout=timeout, cwd=cwd,
        )
        # Exits 1 when logged out but still prints JSON, so ignore the code.
        out = json.loads(r.stdout)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    if not isinstance(out, dict):
        return None
    if not out.get('loggedIn'):
        return {}
    return {k: out.get(k) for k in _FIELDS}


def get_auth_info(project_dir=None, cache_ttl=DEFAULT_CACHE_TTL_SECONDS,
                  timeout=DEFAULT_TIMEOUT_SECONDS):
    """Cached auth fields for this environment; {} when unknown."""
    key = _cache_key(project_dir)
    now = time.time()
    cache = load_json(_CACHE_FILE)
    entries = cache.get('entries') if isinstance(cache, dict) else None
    if not isinstance(entries, dict):
        entries = {}
    entries = {
        k: e for k, e in entries.items()
        if isinstance(e, dict) and isinstance(e.get('ts'), (int, float))
        and 0 <= now - e['ts'] < _PRUNE_AFTER_SECONDS
    }

    entry = entries.get(key)
    if entry:
        ttl = cache_ttl if entry.get('ok') else min(cache_ttl, _EMPTY_TTL_SECONDS)
        if now - entry['ts'] < ttl:
            return entry.get('info') or {}

    info = _query_auth_status(project_dir, timeout)
    ok = bool(info)
    if info is None:
        # Lookup failed: keep showing the last known answer, retry soon.
        info = (entry or {}).get('info') or {}
    entries[key] = {'ts': now, 'ok': ok, 'info': info}
    save_json_atomic(_CACHE_FILE, {'entries': entries})
    return info


def _uses_gateway():
    url = os.environ.get('ANTHROPIC_BASE_URL')
    if not url:
        return False
    try:
        host = urlparse(url).hostname
    except ValueError:
        return True
    return host != 'api.anthropic.com'


def plan_color_key(info):
    """Config color key for who serves inference: Anthropic, a cloud, or a
    custom gateway."""
    provider = (info or {}).get('apiProvider')
    if provider and provider != 'firstParty':
        return _PROVIDER_COLOR_KEYS.get(provider, 'plan.third_party')
    return 'plan.gateway' if _uses_gateway() else 'plan.anthropic'


def plan_label(info):
    """'Team', 'Bedrock', 'API key', 'Max via gateway'… or '' when unknown."""
    if not info:
        return ''
    provider = info.get('apiProvider')
    if provider and provider != 'firstParty':
        return _PROVIDER_LABELS.get(provider, str(provider))
    sub = info.get('subscriptionType')
    auth = info.get('authMethod')
    if sub:
        label = str(sub).replace('_', ' ').capitalize()
    else:
        label = _AUTH_LABELS.get(auth, str(auth or ''))
    # `claude auth status` reports a custom base URL as plain firstParty.
    if label and _uses_gateway():
        label += ' via gateway'
    return label
