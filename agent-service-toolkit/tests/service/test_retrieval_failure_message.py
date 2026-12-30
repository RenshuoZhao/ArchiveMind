"""The two retrieval outcomes must reach the user as different messages (docs/67).

A broken search and a completed search that matched nothing are different facts about the
system. Collapsing them into one message makes the workbench say "no applicable policy" when
retrieval actually failed — a false claim about the corpus. This checks the HTTP layer, which
is what the user sees, rather than the mapping table in isolation.
"""

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from enterprise_agents.store import LedgerError
from service.enterprise import mount_enterprise


@pytest.fixture()
def client():
    app = FastAPI()
    mount_enterprise(app)

    @app.get("/boom-failed")
    def failed():
        raise LedgerError("RETRIEVAL_FAILED", 503)

    @app.get("/boom-empty")
    def empty():
        raise LedgerError("NO_EFFECTIVE_POLICY", 422)

    return TestClient(app)


def test_a_failed_search_says_it_is_not_an_empty_result(client):
    response = client.get("/boom-failed")
    assert response.status_code == 503
    body = response.json()
    assert body["code"] == "RETRIEVAL_FAILED"
    # The wording has to contradict the wrong reading explicitly, because that is the reading
    # the user made before: "there is no policy about this".
    assert "没有相关制度" in body["message"]
    assert "不是" in body["message"]


def test_an_empty_result_says_the_search_completed(client):
    response = client.get("/boom-empty")
    assert response.status_code == 422
    body = response.json()
    assert body["code"] == "NO_EFFECTIVE_POLICY"
    assert "不是检索失败" in body["message"]


def test_the_two_messages_are_distinguishable(client):
    failed = client.get("/boom-failed").json()["message"]
    empty = client.get("/boom-empty").json()["message"]
    assert failed != empty
    # Neither falls back to the generic "task not completed" text.
    assert "任务未完成" not in failed and "任务未完成" not in empty
