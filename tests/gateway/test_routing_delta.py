import json
from datetime import datetime, timedelta
from unittest.mock import patch

import pytest
import hermes_state
from gateway.config import GatewayConfig, Platform
from gateway.session import SessionEntry, SessionStore


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(hermes_state, "DEFAULT_DB_PATH", tmp_path / "state.db")
    obj = SessionStore(tmp_path, GatewayConfig(write_sessions_json=False))
    obj._ensure_loaded()
    yield obj
    obj._db.close()


def item(key, platform=Platform.WEBHOOK):
    then = datetime.now() - timedelta(days=100)
    return SessionEntry(key, "session-" + key, then, then, platform=platform)


def test_one_change_and_noop(store, tmp_path):
    store._entries = {str(i): item(str(i)) for i in range(250)}
    store._save()
    start = store._db._conn.total_changes
    store._entries["2"].input_tokens += 1
    store._save()
    assert store._db._conn.total_changes == start + 1
    store._save()
    assert store._db._conn.total_changes == start + 1
    assert not (tmp_path / "sessions.json").exists()
    store._db.sync_gateway_routing({"other": "{}"}, [], scope="other")
    del store._entries["2"]
    store._save()
    assert store._db.load_gateway_routing_entries(scope="other") == {"other": "{}"}


def test_crash_recovery_and_stale_json(store, tmp_path):
    store._entries["a"] = item("a")
    store._save()
    (tmp_path / "sessions.json").write_text(json.dumps({"a": item("a").to_dict()}))
    with patch.object(
        store._db, "sync_gateway_routing", side_effect=RuntimeError("busy")
    ):
        del store._entries["a"]
        store._entries["b"] = item("b")
        store._save()
    assert (tmp_path / "routing.pending.json").exists()
    for _ in range(2):
        fresh = SessionStore(tmp_path, store.config)
        fresh._ensure_loaded()
        assert set(fresh._entries) == {"b"}
        fresh._save()
        fresh._db.close()
    assert not (tmp_path / "routing.pending.json").exists()


def test_prune_protects_active_pending_and_feishu(store):
    store._entries = {
        k: item(k) for k in ["old", "suspended", "pending", "process", "open", "owed"]
    }
    store._entries["feishu"] = item("feishu", Platform.FEISHU)
    store._entries["pending"].resume_pending = True
    store._entries["suspended"].suspended = True
    store._has_active_processes_fn = lambda k: k == "process"
    store._db.create_session("session-open", source="webhook")
    store._db._conn.execute(
        "CREATE TABLE IF NOT EXISTS delivery_obligations(session_key TEXT,state TEXT)"
    )
    store._db._conn.execute(
        "INSERT INTO delivery_obligations(session_key,state) VALUES ('owed','pending')"
    )
    store._db._conn.commit()
    assert store.prune_old_entries(90) == 1
    assert "old" not in store._entries


def test_failed_lookup_does_not_resurrect_legacy_file(store, tmp_path):
    (tmp_path / "sessions.json").write_text(json.dumps({"old": item("old").to_dict()}))
    fresh = SessionStore(tmp_path, store.config)
    with patch.object(
        fresh._db,
        "load_gateway_routing_entries",
        side_effect=RuntimeError("unavailable"),
    ):
        fresh._ensure_loaded()
    assert "old" not in fresh._entries
    fresh._db.close()


def test_recovery_cannot_delete_changed_keys(store, tmp_path):
    store._entries["old"] = item("old")
    store._save()
    with patch.object(
        store._db, "sync_gateway_routing", side_effect=RuntimeError("busy")
    ):
        store._entries.clear()
        store._save()
    updated = item("old")
    updated.session_id = "replacement"
    store._db.sync_gateway_routing(
        {"old": json.dumps(updated.to_dict())}, [], scope=store._routing_scope()
    )
    fresh = SessionStore(tmp_path, GatewayConfig(write_sessions_json=True))
    fresh._ensure_loaded()
    assert fresh._entries["old"].session_id == "replacement"
    fresh._save()
    assert not (tmp_path / "routing.pending.json").exists()
    fresh._db.close()
