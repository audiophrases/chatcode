"""Regression tests for shell outcomes and their relay status."""

import json
import subprocess
from types import SimpleNamespace

import pytest

from win_gemini_cli.models import ApprovalMode, ExecutionContext, ToolCall
from win_gemini_cli.runner import RelayRunner
from win_gemini_cli.tools import shell
from win_gemini_cli.protocol import prepare_tool_results


@pytest.mark.parametrize('tool', ['win_powershell', 'win_cmd'])
@pytest.mark.parametrize('code,stdout,stderr,expected', [
    (0, '', '', 'ok'),
    (0, 'result', 'diagnostic', 'ok'),
    (1, 'partial result', 'failure', 'warning'),
    (7, 'partial result', '', 'warning'),
    (2, '', 'failure', 'error'),
    (3, '  \n', '', 'error'),
    (4, '', '', 'error'),
])
def test_exit_status(tmp_path, monkeypatch, tool, code, stdout, stderr, expected):
    ctx = ExecutionContext(tmp_path, tmp_path, tmp_path)
    monkeypatch.setattr(shell, 'powershell_label', lambda _: 'PowerShell test')
    monkeypatch.setattr(shell, 'execute_powershell', lambda *a, **k: (code, stdout, stderr, 10))
    monkeypatch.setattr(shell.subprocess, 'run', lambda *a, **k: SimpleNamespace(returncode=code, stdout=stdout, stderr=stderr))
    handler = shell.handle_win_powershell if tool == 'win_powershell' else shell.handle_win_cmd
    result = handler({'command': 'test'}, ctx)
    assert result.ok == (code == 0)
    assert result.exit_code == code
    runner = RelayRunner(ctx, ApprovalMode.AUTO)
    outcome, = runner.execute_batch([ToolCall('c1', tool, {'command': 'test'})], lambda *_: 'yes')
    assert outcome.status == expected
    assert outcome.exit_code == code
    assert f'exit_code: {code}' in outcome.output
    assert runner.total_errors == int(code != 0)
    if stdout.strip():
        assert stdout.strip() in outcome.output
    if stderr.strip():
        assert stderr.strip() in outcome.output
    audit = json.loads(runner.log_path.read_text(encoding='utf-8').splitlines()[-1])
    assert audit['status'] == expected
    assert audit['exit_code'] == code
    block, _ = prepare_tool_results([outcome], ctx)
    assert f'-> {expected.upper()}' in block
    assert f'exit_code: {code}' in block


@pytest.mark.parametrize('tool', ['win_powershell', 'win_cmd'])
def test_timeout_preserves_partial_streams(tmp_path, monkeypatch, tool):
    ctx = ExecutionContext(tmp_path, tmp_path, tmp_path)
    monkeypatch.setattr(shell, 'powershell_label', lambda _: 'PowerShell test')
    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired('test', 1, output=b'partial output', stderr=b'partial error')
    monkeypatch.setattr(shell, 'execute_powershell', timeout)
    monkeypatch.setattr(shell.subprocess, 'run', timeout)
    handler = shell.handle_win_powershell if tool == 'win_powershell' else shell.handle_win_cmd
    result = handler({'command': 'test', 'timeout_sec': 1}, ctx)
    assert not result.ok
    assert result.status == 'timeout'
    assert result.exit_code is None
    runner = RelayRunner(ctx, ApprovalMode.AUTO)
    outcome, = runner.execute_batch([ToolCall('c1', tool, {'command': 'test', 'timeout_sec': 1})], lambda *_: 'yes')
    assert outcome.status == 'timeout'
    assert outcome.exit_code is None
    assert 'partial output' in outcome.output
    assert 'partial error' in outcome.output
    assert runner.total_errors == 1
    block, _ = prepare_tool_results([outcome], ctx)
    assert '-> TIMEOUT' in block
    assert 'exit_code: unavailable' in block


@pytest.mark.parametrize('tool', ['win_powershell', 'win_cmd'])
def test_launch_failure(tmp_path, monkeypatch, tool):
    ctx = ExecutionContext(tmp_path, tmp_path, tmp_path)
    monkeypatch.setattr(shell, 'powershell_label', lambda _: 'PowerShell test')
    def fail(*args, **kwargs):
        raise FileNotFoundError('missing executable')
    monkeypatch.setattr(shell, 'execute_powershell', fail)
    monkeypatch.setattr(shell.subprocess, 'run', fail)
    runner = RelayRunner(ctx, ApprovalMode.AUTO)
    outcome, = runner.execute_batch([ToolCall('c1', tool, {'command': 'test'})], lambda *_: 'yes')
    assert outcome.status == 'error'
    assert outcome.exit_code is None
    assert 'missing executable' in outcome.output
