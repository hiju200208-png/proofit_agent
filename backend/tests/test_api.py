"""API 서버: 게스트 세션 발급·초기화, 세션 분리, 승인 중복 방지를 HTTP로 확인한다.

가짜 에이전트를 쓰므로 판단 결과가 실제 실행 결과는 아니다. PostgreSQL로 같은 테스트를 test_db.py에서 다시 돌린다.
"""
import threading
import unittest
from dataclasses import replace

from fastapi.testclient import TestClient

from backend.app.agents.experience import StaleEvidence
from backend.app.agents.fake import FAKE_AGENTS, example_event
from backend.app.api import COOKIE, _Serial, create_app
from backend.app.db import ConversationBusy
from backend.app.graph.orchestrator import Orchestrator, memory_checkpointer
from backend.app.services.outbox import MemoryOutbox
from backend.app.services.profiles import MemoryProfiles
from backend.app.services.sessions import MemorySessions
from contracts import ApprovalStatus, Decision

JOB = "learning-agent-junior"
CONVERSATION = f"/api/conversations/A/{JOB}"


def body(event_id: str, version: int = 2, user: str = "A") -> dict:
    """화면이 보낼 사건 본문. session_id는 없다."""
    data = example_event(event_id, user, JOB, version).model_dump(mode="json")
    del data["session_id"]
    return data


class ApiTest(unittest.TestCase):
    def setUp(self):
        self.outbox, profiles, saver = MemoryOutbox(), MemoryProfiles(), memory_checkpointer()
        self.sessions = MemorySessions(self.outbox, profiles, saver)
        self.orchestrator = _Serial(Orchestrator(FAKE_AGENTS, self.outbox, saver), self.sessions)
        self.api = create_app(self.orchestrator, self.outbox, self.sessions, secure_cookie=False)

    def expire(self, session_id: str) -> None:
        self.sessions._expires[session_id] = self.sessions._now()

    def guest(self) -> TestClient:
        client = TestClient(self.api)
        self.assertEqual(client.post("/api/session").json(), {"new": True})
        return client

    def pending(self, client: TestClient) -> dict:
        """사건을 보내 승인 대기 문장을 만든다."""
        response = client.post("/api/events", json=body("e1"))
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["approval_status"], ApprovalStatus.PENDING.value)
        approval = client.get(CONVERSATION).json()["approval"]
        return {"approval_id": approval["approval_id"], "document_hash": approval["document_hash"], "approve": True}

    def test_requests_without_session_are_refused(self):
        client = TestClient(self.api)
        for method, path, payload in (("post", "/api/events", body("e1")), ("get", CONVERSATION, None),
                                      ("post", f"{CONVERSATION}/approval", {}), ("get", "/api/outbox", None)):
            with self.subTest(path):
                self.assertEqual(client.request(method, path, json=payload).status_code, 401)

    def test_made_up_cookie_is_refused(self):
        client = TestClient(self.api, cookies={COOKIE: "made-up"})
        self.assertEqual(client.post("/api/events", json=body("e1")).status_code, 401)
        self.assertEqual(client.get("/api/outbox").status_code, 401)

    def test_expired_session_is_refused(self):
        client = self.guest()
        self.expire(client.cookies[COOKIE])
        self.assertEqual(client.get("/api/outbox").status_code, 401)
        self.assertEqual(client.post("/api/session").json(), {"new": True})
        self.assertEqual(client.get("/api/outbox").status_code, 200)

    def test_session_cookie_is_http_only_and_kept(self):
        client = TestClient(self.api)
        response = client.post("/api/session")
        cookie = response.headers["set-cookie"].lower()
        self.assertIn("httponly", cookie)
        self.assertIn("samesite=lax", cookie)
        first = client.cookies[COOKIE]
        again = client.post("/api/session")
        self.assertEqual(again.json(), {"new": False})
        self.assertNotIn("set-cookie", again.headers)
        self.assertEqual(client.cookies[COOKIE], first)

    def test_secure_cookie_by_default(self):
        api = create_app(self.orchestrator, self.outbox, self.sessions)
        self.assertIn("secure", TestClient(api).post("/api/session").headers["set-cookie"].lower())

    def test_session_id_in_body_is_refused(self):
        """화면이 다른 세션의 ID를 보내도 그 세션에 사건이 들어가지 않는다."""
        owner, other = self.guest(), self.guest()
        response = other.post("/api/events", json={**body("e1"), "session_id": owner.cookies[COOKIE]})
        self.assertEqual(response.status_code, 422)
        self.assertEqual(owner.get(CONVERSATION).status_code, 404)

    def test_invalid_event_is_refused(self):
        client = self.guest()
        broken = {k: v for k, v in body("e1").items() if k != "evidence_hash"}
        self.assertEqual(client.post("/api/events", json=broken).status_code, 422)
        self.assertEqual(client.post("/api/events", json={**body("e1"), "posting_version": 0}).status_code, 422)

    def test_invalid_event_does_not_echo_session_id(self):
        """HttpOnly 쿠키의 세션 ID가 422 본문으로 화면 JavaScript에 돌아가지 않는다."""
        client = self.guest()
        session_id = client.cookies[COOKIE]
        missing = {k: v for k, v in body("e1").items() if k != "event_id"}
        for broken in ({}, missing, {**body("e1"), "posting_version": 0}):
            response = client.post("/api/events", json=broken)
            self.assertEqual(response.status_code, 422)
            self.assertNotIn(session_id, response.text)

    def test_approve_twice_sends_once(self):
        """S02: 승인을 두 번 눌러도 모의 지원함은 1건이다."""
        client = self.guest()
        request = self.pending(client)
        for _ in range(2):
            response = client.post(f"{CONVERSATION}/approval", json=request)
            self.assertEqual(response.json()["status"], ApprovalStatus.APPROVED.value)
        sent = client.get("/api/outbox").json()
        self.assertEqual([s["approval_id"] for s in sent], [request["approval_id"]])

    def test_conversation_coverage_survives_duplicate(self):
        client = self.guest()
        self.pending(client)
        first = client.get(CONVERSATION).json()["coverage"]
        self.assertIn("required", first)
        client.post("/api/events", json=body("e1"))
        self.assertEqual(client.get(CONVERSATION).json()["coverage"], first)

    def test_duplicate_event_is_silent(self):
        client = self.guest()
        self.pending(client)
        self.assertEqual(client.post("/api/events", json=body("e1")).json()["decision"], Decision.SILENT.value)

    def test_conversation_shows_pack_and_posting(self):
        client = self.guest()
        self.pending(client)
        conversation = client.get(CONVERSATION).json()
        self.assertEqual(conversation["pack"]["posting_version"], 2)
        self.assertEqual(conversation["posting"]["posting_id"], JOB)
        self.assertEqual(conversation["response"]["event_id"], "e1")

    def test_changed_sentence_is_refused(self):
        client = self.guest()
        request = {**self.pending(client), "document_hash": "x" * 64}
        self.assertEqual(client.post(f"{CONVERSATION}/approval", json=request).status_code, 409)
        self.assertEqual(client.get("/api/outbox").json(), [])

    def test_other_session_sees_nothing(self):
        """S10: 다른 세션은 대화를 조회하거나 승인할 수 없고, 모의 지원함도 따로다."""
        owner, other = self.guest(), self.guest()
        request = self.pending(owner)
        self.assertEqual(other.get(CONVERSATION).status_code, 404)
        self.assertEqual(other.post(f"{CONVERSATION}/approval", json=request).status_code, 404)
        self.assertEqual(owner.post(f"{CONVERSATION}/approval", json=request).status_code, 200)
        self.assertEqual(other.get("/api/outbox").json(), [])
        self.assertEqual(len(owner.get("/api/outbox").json()), 1)

    def test_reset_removes_only_that_session(self):
        owner, other = self.guest(), self.guest()
        for client in (owner, other):
            client.post(f"{CONVERSATION}/approval", json=self.pending(client))
        old = owner.cookies[COOKIE]
        response = owner.delete("/api/session")
        self.assertEqual(response.status_code, 204)
        self.assertNotIn(COOKIE, owner.cookies)
        self.assertEqual(TestClient(self.api, cookies={COOKIE: old}).get("/api/outbox").status_code, 401)
        self.assertIsNone(self.orchestrator.state(old, "A", JOB))
        self.assertEqual(self.outbox.list(old), [])
        self.assertEqual(len(other.get("/api/outbox").json()), 1)
        self.assertEqual(other.get(CONVERSATION).status_code, 200)

    def test_reset_between_session_check_and_request(self):
        """초기화가 세션 확인과 처리 사이에 끝나면, 요청은 지운 세션에 대화를 다시 쓰지 않고 401이다."""
        client = self.guest()
        old, valid = client.cookies[COOKIE], self.sessions.valid

        def reset_after_check(session_id):
            ok = valid(session_id)
            self.sessions.delete(session_id)
            return ok

        self.sessions.valid = reset_after_check
        try:
            self.assertEqual(client.post("/api/events", json=body("e1")).status_code, 401)
        finally:
            self.sessions.valid = valid
        self.assertIsNone(self.orchestrator.state(old, "A", JOB))
        self.assertFalse(self.sessions.valid(old))

    def test_reset_without_session_only_clears_cookie(self):
        self.assertEqual(TestClient(self.api).delete("/api/session").status_code, 204)

    def test_busy_and_stale_evidence_are_conflicts(self):
        for error in (ConversationBusy("앞 요청이 처리 중"), StaleEvidence("근거가 바뀜")):
            with self.subTest(type(error).__name__):
                class Raises:
                    def handle(self, event):
                        raise error

                    def state(self, *args):
                        return {}

                api = create_app(Raises(), self.outbox, self.sessions, secure_cookie=False)
                client = TestClient(api)
                client.post("/api/session")
                self.assertEqual(client.post("/api/events", json=body("e1")).status_code, 409)

    def test_unexpected_error_does_not_leak(self):
        class Breaks:
            def handle(self, event):
                raise RuntimeError("secret detail")

        client = TestClient(create_app(Breaks(), self.outbox, self.sessions, secure_cookie=False),
                            raise_server_exceptions=False)
        client.post("/api/session")
        response = client.post("/api/events", json=body("e1"))
        self.assertEqual(response.status_code, 500)
        self.assertNotIn("secret", response.text)



class MemoryResetTest(unittest.TestCase):
    """메모리 모드: 초기화는 처리 중인 요청이 끝나기를 기다리고, 그 뒤에는 대화가 남지 않는다."""

    def test_reset_waits_for_running_request(self):
        started, release = threading.Event(), threading.Event()

        def slow_strategy(state):
            started.set()
            release.wait(5)
            return FAKE_AGENTS.strategy(state)

        outbox, profiles, saver = MemoryOutbox(), MemoryProfiles(), memory_checkpointer()
        sessions = MemorySessions(outbox, profiles, saver)
        serial = _Serial(Orchestrator(replace(FAKE_AGENTS, strategy=slow_strategy), outbox, saver), sessions)
        client = TestClient(create_app(serial, outbox, sessions, secure_cookie=False))
        client.post("/api/session")
        old = client.cookies[COOKIE]
        results = {}
        event = threading.Thread(target=lambda: results.update(event=client.post("/api/events", json=body("e1"))))
        event.start()
        self.assertTrue(started.wait(5))
        reset = threading.Thread(target=lambda: results.update(reset=sessions.delete(old) or "done"))
        reset.start()
        reset.join(0.3)
        self.assertTrue(reset.is_alive(), "초기화가 처리 중인 요청을 기다리지 않았다")
        release.set()
        event.join(5)
        reset.join(5)
        self.assertEqual(results["event"].status_code, 200)
        self.assertEqual(results["reset"], "done")
        self.assertIsNone(serial.state(old, "A", JOB))


if __name__ == "__main__":
    unittest.main()
