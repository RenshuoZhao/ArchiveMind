"""Exercise actual SQLite rollback/read-only behavior at the ledger boundary."""
import asyncio
import sqlite3
from unittest.mock import AsyncMock

import pytest

from enterprise_agents.contracts import TaskInput
from enterprise_agents.engine import Engine
from enterprise_agents.store import Ledger, LedgerError


def unavailable(exc):
    assert exc.value.code == 'TASK_STORAGE_UNAVAILABLE' and exc.value.status == 503
    assert str(exc.value) == 'TASK_STORAGE_UNAVAILABLE'


@pytest.mark.asyncio
async def test_readonly_claim_does_not_consume_attempt_or_call_model(tmp_path, monkeypatch):
    ledger = Ledger(tmp_path / 'tasks.sqlite3')
    task = ledger.create('hr', TaskInput(business='access_handover', transfer_id=10, request_key='readonly-claim'))
    original = sqlite3.connect

    def readonly(*args, **kwargs):
        connection = original(*args, **kwargs)
        connection.execute('PRAGMA query_only=ON')
        return connection

    model = AsyncMock()
    async def get(path):
        return {'/api/me': {'username': 'hr', 'role': 'HR'},
                '/api/transfer-requests/10': {'employeeId': 1}, '/api/employees/1': {'id': 1}}[path]

    with monkeypatch.context() as patch:
        patch.setattr('enterprise_agents.store.sqlite3.connect', readonly)
        assert ledger.get(task['id'], 'hr')['state'] == 'CREATED'
        with pytest.raises(LedgerError) as exc:
            await Engine(ledger, model).run(task['id'], 'hr', 'HR', 0, get)
        unavailable(exc)
    row = ledger.get(task['id'], 'hr')
    assert (row['state'], row['attempts'], row['version']) == ('CREATED', 0, 0)
    model.ainvoke.assert_not_awaited()
    assert ledger.claim(task['id'], 'hr', 0)  # Restoring writes permits a real claim.


def test_connect_failure_is_safe_503(tmp_path, monkeypatch, caplog):
    ledger = Ledger(tmp_path / 'tasks.sqlite3')
    def denied(*args, **kwargs):
        raise sqlite3.OperationalError('PRIVATE_SQL_AND_FILESYSTEM_PATH')
    monkeypatch.setattr('enterprise_agents.store.sqlite3.connect', denied)
    with pytest.raises(LedgerError) as exc:
        ledger.list('hr')
    unavailable(exc)
    assert 'stage=connect' in caplog.text
    assert 'PRIVATE_SQL_AND_FILESYSTEM_PATH' not in caplog.text


def test_real_sqlite_failure_logs_code_and_stage_without_sql(tmp_path, caplog):
    ledger = Ledger(tmp_path / 'tasks.sqlite3')
    with pytest.raises(LedgerError) as exc:
        with ledger.db() as db:
            db.execute('SELECT PRIVATE_TABLE_AND_SQL')
    unavailable(exc)
    assert 'stage=transaction' in caplog.text
    assert f'sqlite_errorcode={sqlite3.SQLITE_ERROR}' in caplog.text
    assert 'PRIVATE_TABLE_AND_SQL' not in caplog.text
    assert str(tmp_path) not in caplog.text


def test_setup_failure_closes_open_connection(tmp_path, monkeypatch):
    ledger = Ledger(tmp_path / 'tasks.sqlite3')
    original = sqlite3.connect
    closed = []
    class BrokenSetup(sqlite3.Connection):
        def execute(self, *args, **kwargs):
            raise sqlite3.OperationalError('private setup failure')
        def close(self):
            super().close()
            closed.append(True)
    monkeypatch.setattr('enterprise_agents.store.sqlite3.connect',
                        lambda *a, **kw: original(*a, factory=BrokenSetup, **kw))
    with pytest.raises(LedgerError) as exc:
        ledger.list('hr')
    unavailable(exc)
    assert closed == [True]


def test_failed_commit_rolls_back_transaction(tmp_path, monkeypatch, caplog):
    ledger = Ledger(tmp_path / 'tasks.sqlite3')
    original = sqlite3.connect
    class BrokenCommit(sqlite3.Connection):
        def commit(self):
            raise sqlite3.OperationalError('private commit failure')
    with monkeypatch.context() as patch:
        patch.setattr('enterprise_agents.store.sqlite3.connect',
                      lambda *a, **kw: original(*a, factory=BrokenCommit, **kw))
        with pytest.raises(LedgerError) as exc:
            with ledger.db() as db:
                db.execute('INSERT INTO simulated_access(employee_id,department_id,active) VALUES(1,1,1)')
        unavailable(exc)
        assert 'stage=commit' in caplog.text
        assert 'private commit failure' not in caplog.text
    with ledger.db() as db:
        assert db.execute('SELECT COUNT(*) FROM simulated_access').fetchone()[0] == 0


@pytest.mark.parametrize('primary', [LedgerError('STALE_TASK'), asyncio.CancelledError()])
def test_cleanup_failure_preserves_primary_error(tmp_path, monkeypatch, primary):
    ledger = Ledger(tmp_path / 'tasks.sqlite3')
    original = sqlite3.connect
    class BrokenCleanup(sqlite3.Connection):
        def rollback(self):
            super().rollback()
            raise sqlite3.OperationalError('private rollback failure')
        def close(self):
            super().close()
            raise sqlite3.OperationalError('private close failure')
    monkeypatch.setattr('enterprise_agents.store.sqlite3.connect',
                        lambda *a, **kw: original(*a, factory=BrokenCleanup, **kw))
    with pytest.raises(type(primary)) as exc:
        with ledger.db():
            raise primary
    assert exc.value is primary


def test_unusable_storage_directory_is_safe_503(tmp_path):
    parent = tmp_path / 'occupied'
    parent.write_text('keep existing file', encoding='utf-8')
    with pytest.raises(LedgerError) as exc:
        Ledger(parent / 'tasks.sqlite3')
    unavailable(exc)
    assert parent.read_text(encoding='utf-8') == 'keep existing file'
