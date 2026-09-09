"""Passive inspector safety tests; no Windows or desktop actions."""
import json
from pathlib import Path
import subprocess
import sys
import time

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import inspect_copier_structure as inspector

IDENTITY = (42, 3, '638900000000000000', 123)


def report():
    return dict(version=3, traversal_view='control', coverage='bounded_prefix', sample_limit=128, truncated=True, status='diagnostic_sample', authoritative_topology=False, complete=False,
                process_id=42, session_id=3, process_start_ticks=IDENTITY[2], window_handle=123,
                captured_at='2026-09-08T20:00:00Z', nodes=[dict(
                    index=0, parent=-1, depth=0, process_id=42, control_type='ControlType.Window',
                    known_label='Apex Copier', name_token='a'*64, automation_id_token='b'*64,
                    class_token='c'*64, automation_id='CopierRoot', class_name='ControlCenter',
                    bounds={'x': 10, 'y': 20, 'width': 800, 'height': 600},
                    password=False, enabled=True, offscreen=False,
                    patterns=['WindowPatternIdentifiers.Pattern'])])


def test_fixed_command_has_no_arbitrary_script_or_command():
    argv = inspector.command(*IDENTITY)
    assert argv[:6] == [inspector.POWERSHELL, '-NoLogo', '-NoProfile', '-NonInteractive', '-File', str(inspector.CHILD)]
    assert '-Command' not in argv and '-EncodedCommand' not in argv
    for identity in ((True, 3, IDENTITY[2], 123), (42, 0, IDENTITY[2], 123),
                     (42, 3, '1;Invoke-Expression x', 123), (42, 3, IDENTITY[2], -1)):
        with pytest.raises(ValueError):
            inspector.command(*identity)


@pytest.mark.parametrize('field,value', [('process_id', 99), ('session_id', 4),
    ('process_start_ticks', '638900000000000001'), ('window_handle', 124),
    ('complete', True), ('authoritative_topology', True), ('version', 1), ('traversal_view', 'raw'), ('traversal_view', None), ('coverage', 'full'), ('sample_limit', 512), ('truncated', 'false'), ('status', 'discovery_only')])
def test_identity_and_partial_results_fail_closed(field, value):
    value_report = report(); value_report[field] = value
    with pytest.raises(ValueError):
        inspector.validate(json.dumps(value_report).encode(), *IDENTITY)


def test_structure_bounds_and_redaction():
    valid = inspector.validate(json.dumps(report()).encode(), *IDENTITY)
    assert valid['status'] == 'diagnostic_sample'
    assert valid['nodes'][0]['automation_id'] == 'CopierRoot'
    assert valid['nodes'][0]['class_name'] == 'ControlCenter'
    assert valid['nodes'][0]['bounds']['width'] == 800
    offscreen = report()
    offscreen['nodes'][0]['bounds'] = None
    assert inspector.validate(json.dumps(offscreen).encode(), *IDENTITY)['nodes'][0]['bounds'] is None
    for mutation in ('foreign', 'depth', 'parent', 'count', 'secret', 'password', 'selector', 'bounds', 'nonfinite'):
        data = report()
        if mutation == 'foreign': data['nodes'][0]['process_id'] = 99
        if mutation == 'depth': data['nodes'][0]['depth'] = 17
        if mutation == 'parent': data['nodes'][0]['parent'] = 0
        if mutation == 'count': data['nodes'] *= 129
        if mutation == 'secret': data['nodes'][0]['name'] = 'unredacted'
        if mutation == 'password': data['nodes'][0]['password'] = True
        if mutation == 'selector': data['nodes'][0]['automation_id'] = 'button with spaces'
        if mutation == 'bounds': data['nodes'][0]['bounds']['width'] = 10001
        if mutation == 'nonfinite': data['nodes'][0]['bounds']['width'] = float('inf')
        with pytest.raises(ValueError):
            inspector.validate(json.dumps(data).encode(), *IDENTITY)
    with pytest.raises(ValueError):
        inspector.validate(b'x' * (inspector.MAX_BYTES + 1), *IDENTITY)


def test_child_timeout_and_output_cap_kill_and_reap(monkeypatch):
    original = subprocess.Popen
    children = []
    program = ["import time; time.sleep(5)"]
    def launch(argv, **kwargs):
        assert argv == inspector.command(*IDENTITY)
        child = original([sys.executable, '-c', program[0]], **kwargs)
        children.append(child)
        return child
    monkeypatch.setattr(inspector.subprocess, 'Popen', launch)
    monkeypatch.setattr(inspector, 'DEADLINE_SECONDS', 0.15)
    started = time.monotonic()
    with pytest.raises(inspector.PassiveInspectionError, match='child_timeout'):
        inspector.read_child(*IDENTITY)
    assert time.monotonic() - started < 2
    assert children[-1].poll() is not None
    program[0] = "import sys; sys.stdout.write('x' * 300000); sys.stdout.flush()"
    monkeypatch.setattr(inspector, 'DEADLINE_SECONDS', 3)
    with pytest.raises(inspector.PassiveInspectionError, match='child_output_bound'):
        inspector.read_child(*IDENTITY)
    assert children[-1].poll() is not None


@pytest.mark.parametrize('exit_code,classification', [
    (10, 'child_identity'), (20, 'child_window'), (30, 'child_bounds'),
    (40, 'child_time_bound'), (41, 'child_foreign_process'),
    (42, 'child_repeated_element'), (43, 'child_text_bound'),
    (44, 'child_walk_failure'), (45, 'child_node_bound'),
    (46, 'child_depth_bound'), (47, 'child_pattern_bound'),
    (50, 'child_output_bound'),
    (51, 'child_output_failure'), (1, 'child_failure'),
])
def test_fixed_child_exit_codes_are_sanitized(monkeypatch,exit_code,classification):
    original=subprocess.Popen
    def launch(argv, **kwargs):
        return original([sys.executable, '-c', f'import sys;sys.exit({exit_code})'], **kwargs)
    monkeypatch.setattr(inspector.subprocess, 'Popen', launch)
    with pytest.raises(inspector.PassiveInspectionError, match=classification):
        inspector.read_child(*IDENTITY)


def test_powershell_has_only_passive_uia_method_allowlist():
    import re
    source = inspector.CHILD.read_text()
    assert not re.search(r'(?i)mouse_event|SendKeys|SetCursorPos|SetFocus|\.Invoke\(|\.Toggle\(|\.SetValue\(|\.Scroll\(|Start-Process|Invoke-Expression', source)
    # Explicit list means introducing a new UIA method requires test review.
    calls = set(re.findall(r'\$(?:root|element|child|walker)\.([A-Za-z]+)\(', source))
    assert calls == {'GetRuntimeId', 'GetSupportedPatterns', 'GetFirstChild', 'GetNextSibling'}
    assert '$cached.ProcessId -ne $ExpectedProcessId' in source
    assert '$child.Cached.ProcessId -ne $ExpectedProcessId' in source
    assert 'CacheRequest' in source
    assert 'GetFirstChild($element, $cache)' in source
    assert 'GetNextSibling($child, $cache)' in source
    assert 'TreeScope]::Element' in source
    assert 'CachedChildren' not in source
    assert '$element.Current' not in source and '$child.Current' not in source
    assert 'inspection_time_bound' in source and 'node_bound_exceeded' in source
    assert 'depth_bound_exceeded' in source and 'pattern_bound_exceeded' in source
    assert 'Assert-Identity' in source and 'UserInteractive' in source


def test_only_collector_pipe_accepts_output(tmp_path):
    import os
    read_fd, write_fd = os.pipe()
    try:
        inspector.require_private_pipe(write_fd)
    finally:
        os.close(read_fd); os.close(write_fd)
    with (tmp_path / 'ordinary-file').open('wb') as stream:
        with pytest.raises(RuntimeError, match='collector pipe'):
            inspector.require_private_pipe(stream.fileno())
