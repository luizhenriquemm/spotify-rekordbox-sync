"""The sidecar keeps a log file, so a failure in the shipped app can be traced.

Before this, logs went only to stderr, which the packaged app discards: a sync
that failed with "'NoneType' object has no attribute 'ID'" left no traceback
anywhere.
"""

import logging

import pytest

from rbsync import paths
from rbsync.__main__ import configure_logging


@pytest.fixture
def isolated_logging(tmp_path, monkeypatch):
    monkeypatch.setenv("RBSYNC_HOME", str(tmp_path))
    root = logging.getLogger()
    saved = (root.handlers[:], root.level)
    root.handlers = []
    yield tmp_path
    for handler in root.handlers:
        handler.close()
    root.handlers, root.level = saved


def test_log_file_lives_in_the_config_dir(isolated_logging):
    assert paths.log_path() == isolated_logging / "logs" / "core.log"


def test_exceptions_reach_the_log_file_with_traceback(isolated_logging):
    configure_logging()
    try:
        raise AttributeError("'NoneType' object has no attribute 'ID'")
    except AttributeError:
        logging.getLogger("rbsync.rpc").exception("rpc handler failed: sync.apply")
    for handler in logging.getLogger().handlers:
        handler.flush()

    text = paths.log_path().read_text(encoding="utf-8")
    assert "rpc handler failed: sync.apply" in text
    assert "Traceback (most recent call last)" in text
    assert "'NoneType' object has no attribute 'ID'" in text


def test_log_file_is_size_capped(isolated_logging):
    configure_logging()
    handlers = [h for h in logging.getLogger().handlers
                if isinstance(h, logging.handlers.RotatingFileHandler)]
    assert len(handlers) == 1
    assert 0 < handlers[0].maxBytes <= 5 * 1024 * 1024
    assert handlers[0].backupCount >= 1


def test_unwritable_log_dir_does_not_stop_the_sidecar(isolated_logging, monkeypatch):
    def refuse():
        raise PermissionError("read-only")

    monkeypatch.setattr(paths, "log_path", refuse)
    configure_logging()  # must not raise: stderr logging still works
    assert any(isinstance(h, logging.StreamHandler) for h in logging.getLogger().handlers)
