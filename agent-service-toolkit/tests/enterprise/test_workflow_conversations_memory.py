import pytest

from service.workflow_conversations import (
    ConversationStore, ThreadBusy, ThreadCapacity, ThreadNotFound)


def test_confirmed_employee_id_roundtrip_and_clear():
    store = ConversationStore()
    thread_id, pending = store.begin("u", "s", None)
    assert pending is None
    store.finish(thread_id, "u", "s", "q", None, success=True,
                 confirmed_employee_id=1030)
    assert store.confirmed_employee_id("u", "s", thread_id) == 1030
    store.begin("u", "s", thread_id)
    store.finish(thread_id, "u", "s", "q2", None, success=True,
                 confirmed_employee_id=None)
    assert store.confirmed_employee_id("u", "s", thread_id) is None


def test_invalid_employee_id_is_not_stored():
    store = ConversationStore()
    for invalid in ("1030", True, -1, 0):
        thread_id, _ = store.begin("u", "s", None)
        store.finish(thread_id, "u", "s", "q", None, success=True,
                     confirmed_employee_id=invalid)
        assert store.confirmed_employee_id("u", "s", thread_id) is None


def test_owner_is_session_bound():
    store = ConversationStore()
    thread_id, _ = store.begin("u", "s1", None)
    store.finish(thread_id, "u", "s1", "q", None, success=True,
                 confirmed_employee_id=1030)
    with pytest.raises(ThreadNotFound):
        store.confirmed_employee_id("u", "s2", thread_id)
    with pytest.raises(ThreadNotFound):
        store.history("u", "s2", thread_id)


def test_busy_thread_rejects_concurrent_begin():
    store = ConversationStore()
    thread_id, _ = store.begin("u", "s", None)
    with pytest.raises(ThreadBusy):
        store.begin("u", "s", thread_id)
    store.finish(thread_id, "u", "s", "q", None, success=True)
    assert store.begin("u", "s", thread_id)[0] == thread_id


def test_capacity_is_bounded():
    store = ConversationStore(capacity=1)
    first, _ = store.begin("u", "s", None)
    with pytest.raises(ThreadCapacity):
        store.begin("u", "s", None)
    store.finish(first, "u", "s", "q", None, success=True)
    store.delete("u", "s", first)
    assert store.begin("u", "s", None)[0]


def test_ttl_prunes_idle_threads():
    now = [0.0]
    store = ConversationStore(ttl_seconds=10, clock=lambda: now[0])
    thread_id, _ = store.begin("u", "s", None)
    store.finish(thread_id, "u", "s", "q", None, success=True,
                 confirmed_employee_id=1030)
    now[0] = 11.0
    with pytest.raises(ThreadNotFound):
        store.history("u", "s", thread_id)


def test_pending_clarification_is_thread_scoped():
    store = ConversationStore()
    thread_id, _ = store.begin("u", "s", None)
    store.finish(thread_id, "u", "s", "查林舟", "查林舟", success=True)
    _, pending = store.begin("u", "s", thread_id)
    assert pending == "查林舟"
    store.finish(thread_id, "u", "s", "1998-04-12", None, success=True,
                 confirmed_employee_id=1030)
    _, pending = store.begin("u", "s", thread_id)
    assert pending is None


def test_mt07_thread_state_limits():
    now = [0.0]
    store = ConversationStore(ttl_seconds=10, capacity=2, clock=lambda: now[0])
    first, _ = store.begin("u", "s", None)
    with pytest.raises(ThreadBusy):
        store.begin("u", "s", first)
    store.finish(first, "u", "s", "q", None, success=True,
                 confirmed_employee_id=1030)
    second, _ = store.begin("u", "s", None)
    with pytest.raises(ThreadCapacity):
        store.begin("u", "s", None)
    store.finish(second, "u", "s", "q", None, success=True)
    now[0] = 11.0
    with pytest.raises(ThreadNotFound):
        store.history("u", "s", first)
