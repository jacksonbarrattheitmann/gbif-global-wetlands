"""Tests for run_pipeline stage invocation."""

import sys

import pytest

from run_pipeline import _call_stage_main


def test_call_stage_main_supports_known_signatures():
    calls = []

    def with_config_path(config_path="config.yaml"):
        calls.append(('config_path', config_path))

    def with_argv(argv=None):
        calls.append(('argv', list(argv)))
        return 0

    def with_sys_argv():
        calls.append(('sys.argv', sys.argv[1:]))

    for func in (with_config_path, with_argv, with_sys_argv):
        _call_stage_main(func, 'mod', 'cfg.yaml')
    assert calls == [('config_path', 'cfg.yaml'), ('argv', ['--config', 'cfg.yaml']),
                     ('sys.argv', ['--config', 'cfg.yaml'])]


@pytest.mark.parametrize("outcome", [2, SystemExit(1), SystemExit("bad years")])
def test_call_stage_main_fails_on_error_exit(outcome):
    def stage(argv=None):
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    with pytest.raises(RuntimeError):
        _call_stage_main(stage, 'mod', 'cfg.yaml')
