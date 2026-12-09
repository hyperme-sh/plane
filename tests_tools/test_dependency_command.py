"""Offline contracts for repository-scoped Git authentication."""
import base64
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
API = 'https://github.com/hyperme-sh/controlplane-api.git'
TOKEN = 'unit-only-dependency-token'


def invoke(tmp_path, command, extra=None):
    config = tmp_path/'global.gitconfig'
    config.write_text('[url "https://stale.invalid/"]\n\tinsteadOf = https://github.com/\n'
                      '[http "https://github.com/"]\n\textraHeader = Authorization: stale-runner-token\n')
    env = {key:value for key,value in os.environ.items()
           if not key.startswith(('GIT_', 'DEPENDENCY_'))}
    env.update(DEPENDENCY_READ_TOKEN=TOKEN, GIT_CONFIG_GLOBAL=str(config), GIT_CONFIG_NOSYSTEM='1')
    env.pop('GITHUB_ACTIONS', None)
    env.update(extra or {})
    return subprocess.run([sys.executable, str(ROOT/'scripts/dependency-command.py'), *command],
                          env=env, capture_output=True, text=True, timeout=10)


def test_inherited_url_rewrite_cannot_redirect_dependency_token(tmp_path):
    result = invoke(tmp_path, ['git', 'ls-remote', '--get-url', API])
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == API


def test_only_selected_authorization_header_reaches_the_private_origin(tmp_path):
    result = invoke(tmp_path, ['git', 'config', '--get-urlmatch', 'http.extraheader', API])
    assert result.returncode == 0, result.stderr
    expected = base64.b64encode(('x-access-token:'+TOKEN).encode()).decode()
    assert result.stdout.splitlines() == ['AUTHORIZATION: basic '+expected]
    other = invoke(tmp_path, ['git', 'config', '--get-urlmatch', 'http.extraheader', 'https://github.com/unrelated/repo.git'])
    assert other.returncode == 1 and not other.stdout


def test_inherited_command_configuration_is_removed(tmp_path):
    result = invoke(tmp_path, ['git', 'ls-remote', '--get-url', API],
                    {'GIT_CONFIG_PARAMETERS': "'url.https://stale.invalid/.insteadOf=https://github.com/'"})
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == API


def test_raw_token_is_removed_from_child_environment(tmp_path):
    result = invoke(tmp_path, [sys.executable, '-c',
        'import os; assert "DEPENDENCY_READ_TOKEN" not in os.environ'])
    assert result.returncode == 0, result.stderr
