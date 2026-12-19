from __future__ import annotations

import pytest

from pss_client import api as pss_api
from pss_client import auth as pss_auth


@pytest.fixture(autouse=True)
def _isolate_global_state(monkeypatch, tmp_path):
    monkeypatch.setattr(pss_auth, "TOKENS_FILE", str(tmp_path / "tokens.json"))
    monkeypatch.setattr(pss_api, "_start_heartbeat", lambda *_a, **_k: None)

    sessions = dict(pss_api.active_sessions)
    tasks = dict(pss_api._heartbeat_tasks)
    locks = dict(pss_api._session_refresh_locks)
    fails = dict(pss_api._refresh_fails)
    pss_api.active_sessions.clear()
    pss_api._heartbeat_tasks.clear()
    pss_api._session_refresh_locks.clear()
    pss_api._refresh_fails.clear()
    yield
    pss_api.active_sessions.clear()
    pss_api.active_sessions.update(sessions)
    pss_api._heartbeat_tasks.clear()
    pss_api._heartbeat_tasks.update(tasks)
    pss_api._session_refresh_locks.clear()
    pss_api._session_refresh_locks.update(locks)
    pss_api._refresh_fails.clear()
    pss_api._refresh_fails.update(fails)
