"""Required backend-fast entrypoint: pinned upstream, packaged normal-loader recovery.

No workflow change, production initialization, runtime dependency install or skip.
Network/source/dependency failures fail this required test, not fall back to stubs.
"""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import xml.etree.ElementTree as ET

import pytest

ROOT = Path(__file__).resolve().parents[2]
HOSTS = ('1f2b9e08644c6de4a5b5c50d0e4676a19c5577c5', 'c57331677d7fc46298a7159cf3a650853f0966c5')
UPSTREAM = 'https://github.com/NousResearch/hermes-agent.git'
# The shallow fetch moves about 87MB of pack: 55s on a fast link, over 90s
# when GitHub egress runs near 1MB/s. Give each attempt 240s, abort a stalled
# transfer (under 1KB/s for 30s) so the retry can reconnect, and retry once
# from a clean directory. A real upstream failure still fails the gate.
# Two revisions at two attempts each stay inside the 30 minute Backend fast
# job timeout with the rest of the suite.
FETCH_TIMEOUT_SECONDS = 240
FETCH_ATTEMPTS = 2


def _checkout_pinned_host(host, revision):
    last_error = None
    for _attempt in range(FETCH_ATTEMPTS):
        if host.exists():
            shutil.rmtree(host)
        subprocess.run(['git', 'init', '-q', str(host)], check=True, timeout=10)
        try:
            subprocess.run(
                ['git', '-C', str(host), '-c', 'http.lowSpeedLimit=1000', '-c', 'http.lowSpeedTime=30',
                 'fetch', '--depth=1', UPSTREAM, revision],
                check=True, capture_output=True, text=True, timeout=FETCH_TIMEOUT_SECONDS)
            subprocess.run(['git', '-C', str(host), 'checkout', '-q', '--detach', 'FETCH_HEAD'],
                           check=True, capture_output=True, text=True, timeout=10)
            head = subprocess.run(['git', '-C', str(host), 'rev-parse', 'HEAD'],
                                  check=True, capture_output=True, text=True, timeout=10)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
            last_error = error
            continue
        assert head.stdout.strip() == revision
        return
    detail = getattr(last_error, 'stderr', '') or ''
    if isinstance(detail, bytes):
        detail = detail.decode('utf-8', 'replace')
    raise AssertionError(
        f'git fetch of hermes-agent {revision} failed after {FETCH_ATTEMPTS} attempts: '
        + (detail.strip() or repr(last_error)))


@pytest.mark.parametrize('revision', HOSTS)
def test_packaged_normal_loader_recovery_required(tmp_path, revision):
    host = tmp_path / 'official-host'
    _checkout_pinned_host(host, revision)
    spec = importlib.util.spec_from_file_location('recovery_packager', ROOT / 'scripts/package_hermes_recovery.py')
    assert spec is not None and spec.loader is not None
    packager = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(packager)
    first, second = tmp_path / 'first.tar', tmp_path / 'second.tar'
    inventory = packager.build(first)
    assert packager.build(second) == inventory and first.read_bytes() == second.read_bytes()
    # The packaged version tracks plugin.yaml; read it instead of hard-coding.
    plugin_yaml = ROOT / 'third_party_plugins' / 'hermes' / 'memory' / 'palaceoftruth' / 'plugin.yaml'
    expected_version = next(
        line.split(':', 1)[1].strip()
        for line in plugin_yaml.read_text(encoding='utf-8').splitlines()
        if line.startswith('version:')
    )
    assert inventory['version'] == expected_version
    home = tmp_path / 'home'
    plugins = home / 'plugins'
    plugins.mkdir(parents=True)
    with tarfile.open(first) as archive:
        archive.extractall(tmp_path / 'package', filter='data')
    shutil.copytree(tmp_path / 'package/palaceoftruth', plugins / 'palaceoftruth')
    for name, digest in inventory['files'].items():
        assert hashlib.sha256((tmp_path / 'package' / name).read_bytes()).hexdigest() == digest
    env = {'PATH': os.environ.get('PATH', ''), 'HOME': str(home), 'HERMES_HOME': str(home),
           'TMPDIR': str(tmp_path), 'PYTHONPATH': str(ROOT / 'backend') + os.pathsep + str(host),
           'SAR1406_NORMAL_LOADER': '1', 'SAR1406_HOST_SOURCE': str(host),
           'HERMES_CONTRACT_ROOT': str(host), 'HERMES_PROVENANCE_HOST_ROOT': str(host)}
    receipt = tmp_path / 'recovery.xml'
    # Explicit required module set, all matching the outbox selection pattern.
    outbox_dir = ROOT / 'backend' / 'tests'
    files = sorted(outbox_dir.glob('test_hermes_outbox*.py'))
    assert [f.name for f in files] == [
        'test_hermes_outbox.py',
        'test_hermes_outbox_auth.py',
        'test_hermes_outbox_auth_routes.py',
        'test_hermes_outbox_contract.py',
        'test_hermes_outbox_fifo_barrier.py',
        'test_hermes_outbox_recovery.py',
    ], [f.name for f in files]
    result = subprocess.run([sys.executable, '-m', 'pytest', *map(str, files), '-q', '-o', 'addopts=',
                             '--junitxml=' + str(receipt)], env=env, cwd=tmp_path, capture_output=True, text=True, timeout=180)
    assert result.returncode == 0, result.stdout + result.stderr
    suites = list(ET.parse(receipt).getroot().iter('testsuite'))
    counts = {key: sum(int(s.get(key, 0)) for s in suites) for key in ('tests', 'failures', 'errors', 'skipped')}
    assert counts == {'tests': 81, 'failures': 0, 'errors': 0, 'skipped': 0}, counts
    env['SAR1402_EXTRACTED_PACKAGE'] = str(tmp_path / 'package')
    artifact_receipt = tmp_path / 'artifact-cli.xml'
    artifact_result = subprocess.run([sys.executable, '-m', 'pytest',
        str(ROOT / 'backend/tests/artifact_cli_acceptance.py'), '-q', '-o', 'addopts=',
        '--junitxml=' + str(artifact_receipt)], env=env, cwd=tmp_path,
        capture_output=True, text=True, timeout=90)
    assert artifact_result.returncode == 0, artifact_result.stdout + artifact_result.stderr
    artifact_suites = list(ET.parse(artifact_receipt).getroot().iter('testsuite'))
    artifact_counts = {key: sum(int(s.get(key, 0)) for s in artifact_suites) for key in ('tests', 'failures', 'errors', 'skipped')}
    assert artifact_counts == {'tests': 13, 'failures': 0, 'errors': 0, 'skipped': 0}, artifact_counts
    tenant_receipt = tmp_path / 'tenant.xml'
    tenant_result = subprocess.run([sys.executable, '-m', 'pytest', str(ROOT / 'backend/tests/tenant_acceptance.py'),
        '-q', '-o', 'addopts=', '--junitxml=' + str(tenant_receipt)], env=env, cwd=tmp_path,
        capture_output=True, text=True, timeout=60)
    assert tenant_result.returncode == 0, tenant_result.stdout + tenant_result.stderr
    tenant_suites = list(ET.parse(tenant_receipt).getroot().iter('testsuite'))
    tenant_counts = {key: sum(int(s.get(key, 0)) for s in tenant_suites) for key in ('tests', 'failures', 'errors', 'skipped')}
    assert tenant_counts == {'tests': 30, 'failures': 0, 'errors': 0, 'skipped': 0}, tenant_counts
    assert not subprocess.check_output(['git', '-C', str(host), 'status', '--porcelain'], text=True).strip()
    # Visible under the unchanged hosted pytest -q lane, no secret-bearing output.
    import warnings
    warnings.warn('REVISED_RECOVERY_RECEIPT ' + json.dumps({'host': revision, 'package': inventory['archive_sha256'], **counts}, sort_keys=True), UserWarning)
    warnings.warn('ARTIFACT_ONLY_CLI_RECEIPT ' + json.dumps({'host': revision, 'package': inventory['archive_sha256'], **artifact_counts}, sort_keys=True), UserWarning)
    warnings.warn('OPAQUE_TENANT_RECEIPT ' + json.dumps({'host': revision, **tenant_counts}, sort_keys=True), UserWarning)


def test_pinned_host_checkout_retries_one_failed_fetch(tmp_path, monkeypatch):
    revision = HOSTS[0]
    fetches = []
    inits = []

    def fake_run(args, **kwargs):
        if args[:2] == ['git', 'init']:
            inits.append(args)
        if 'fetch' in args:
            fetches.append(args)
            if len(fetches) == 1:
                raise subprocess.TimeoutExpired(args, FETCH_TIMEOUT_SECONDS)
        if 'rev-parse' in args:
            return subprocess.CompletedProcess(args, 0, revision + '\n', '')
        return subprocess.CompletedProcess(args, 0, '', '')

    monkeypatch.setattr(subprocess, 'run', fake_run)
    _checkout_pinned_host(tmp_path / 'official-host', revision)
    assert len(fetches) == 2
    assert len(inits) == 2
    assert fetches[0] == fetches[1]
    assert 'http.lowSpeedLimit=1000' in fetches[0] and 'http.lowSpeedTime=30' in fetches[0]
    assert fetches[0][-1] == revision and fetches[0][-2] == UPSTREAM


def test_pinned_host_checkout_fails_after_final_attempt(tmp_path, monkeypatch):
    revision = HOSTS[0]
    fetches = []

    def fake_run(args, **kwargs):
        if 'fetch' in args:
            fetches.append(args)
            raise subprocess.CalledProcessError(128, args, stderr='fatal: unable to access repository')
        return subprocess.CompletedProcess(args, 0, '', '')

    monkeypatch.setattr(subprocess, 'run', fake_run)
    with pytest.raises(AssertionError, match='unable to access repository'):
        _checkout_pinned_host(tmp_path / 'official-host', revision)
    assert len(fetches) == FETCH_ATTEMPTS
