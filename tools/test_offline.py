"""Run regressions with temporary instances and all external connections blocked."""
from pathlib import Path
import hashlib
import json
import os
import socket
import sys
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))
os.environ['PYTEST_DISABLE_PLUGIN_AUTOLOAD'] = '1'
for name in ('DATABASE_URL', 'DATABASE_REMOTE_HOST', 'LLM_API_KEY',
             'FEISHU_WEBHOOK_URL', 'FEISHU_APP_SECRET', 'SECRET_KEY', 'CREDENTIAL_KEY'):
    os.environ.pop(name, None)
os.environ['DATABASE_REMOTE_ENABLED'] = 'false'
os.environ['MAILPILOT_SKIP_INIT_DB'] = 'false'

OUTPUT = ROOT / 'artifacts' / 'tests'
OUTPUT.mkdir(parents=True, exist_ok=True)


def protected_fingerprints():
    files = [p for p in ROOT.glob('.env*') if p.name != '.env.example']
    files += [p for p in (ROOT / 'instance').rglob('*') if p.is_file()]
    return {str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in files if p.is_file()}


before = protected_fingerprints()
network_attempts = []
wakeups = []


def offline_guard(event, args):
    if event != 'socket.connect' or args[0].family not in (socket.AF_INET, socket.AF_INET6):
        return
    frame = sys._getframe(1)
    while frame:
        if (frame.f_globals.get('__name__') == 'socket'
                and frame.f_code.co_name in {'socketpair', '_socketpair', '_fallback_socketpair'}
                and args[1][0] in ('127.0.0.1', '::1')):
            wakeups.append(event)
            return
        frame = frame.f_back
    network_attempts.append(event)
    raise RuntimeError('Real external network connections are disabled in offline tests')


sys.addaudithook(offline_guard)

import pytest
import email_system
from email_system.runtime import ServiceRuntime


class Isolation:
    @pytest.fixture(autouse=True)
    def isolated_instance(self, tmp_path, monkeypatch):
        original_init = ServiceRuntime.__init__
        instance = tmp_path / 'instance'
        instance.mkdir(exist_ok=True)

        def init(runtime, *args, **kwargs):
            if not kwargs.get('instance_path'):
                kwargs['instance_path'] = str(instance)
            original_init(runtime, *args, **kwargs)

        monkeypatch.setattr(ServiceRuntime, '__init__', init)
        monkeypatch.setattr(email_system, '_load_dotenv', lambda _path: None)


with TemporaryDirectory(prefix='rentflow-tests-') as temporary:
    args = sys.argv[1:] or ['tests']
    code = pytest.main([*args, '-q', '--basetemp', temporary,
                        '--junitxml', str(OUTPUT / 'results.xml')], plugins=[Isolation()])

after = protected_fingerprints()
unchanged = before == after
# Keep the protection strict, and make concurrent runtime changes diagnosable
# without printing protected file contents or configuration values.
changes = {'added':sorted(set(after)-set(before)), 'removed':sorted(set(before)-set(after)),
           'changed':sorted(path for path in set(before)&set(after) if before[path]!=after[path])}
(OUTPUT / 'isolation-changes.json').write_text(json.dumps(changes,indent=2),encoding='utf-8')
summary = {
    'exit_code': int(code),
    'external_network_connections_allowed': 0,
    'blocked_external_network_attempts': len(network_attempts),
    'windows_event_loop_wakeups': len(wakeups),
    'existing_runtime_files_unchanged': unchanged,
}
(OUTPUT / 'summary.json').write_text(json.dumps(summary, indent=2) + '\n', encoding='utf-8')
print(json.dumps(summary))
raise SystemExit(int(code) if unchanged else 1)
