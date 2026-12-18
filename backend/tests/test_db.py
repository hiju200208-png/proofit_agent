"""S10: Supabase PostgreSQL에 저장한 상태로 재시작 복구, 세션 분리, 대화별 잠금을 확인한다.

TEST_DATABASE_URL이 있어야 돈다(CI는 postgres 서비스 컨테이너를 쓴다). 테스트마다 proofit_private 스키마를
지우고 supabase/migrations를 다시 적용하므로, 지워도 되는 로컬 DB(localhost)만 받는다.
"""
import os
import threading
import time
import unittest
import unittest.mock
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from urllib.parse import urlsplit

from backend.app.agents.fake import FAKE_AGENTS, example_event
from backend.tests import test_api as api_base
from backend.tests import test_orchestrator as base
from contracts import ApprovalRequest, ApprovalStatus, Decision, Evidence, EvidenceKind

URL = os.environ.get("TEST_DATABASE_URL", "")
LOCAL = urlsplit(URL).hostname in ("localhost", "127.0.0.1", "::1")
MIGRATIONS = sorted((Path(__file__).resolve().parents[2] / "supabase" / "migrations").glob("*.sql"))
TABLES = ("checkpoints", "checkpoint_blobs", "checkpoint_writes", "sessions", "submissions", "profiles", "account_logins")
JOB = base.JOB

if URL and LOCAL:
    import psycopg

    from backend.app import db
    from backend.app.graph.orchestrator import FAILED, ApprovalError, Orchestrator
    from backend.app.services.outbox import PostgresOutbox
    from backend.app.services.profiles import PostgresProfiles
    from backend.app.services.sessions import PostgresSessions
    from fastapi.testclient import TestClient

    from backend.app.api import COOKIE, create_app


def setUpModule():
    if not URL:
        raise unittest.SkipTest("TEST_DATABASE_URL이 없어 PostgreSQL 테스트를 건너뛴다.")
    if not LOCAL:
        raise unittest.SkipTest("TEST_DATABASE_URL은 지워도 되는 localhost DB만 받는다.")
    global POOL, LOCKS, APPLIED
    with psycopg.connect(URL, autocommit=True) as conn:
        conn.execute("drop schema if exists proofit_private cascade")
        for path in MIGRATIONS:
            conn.execute(path.read_text(encoding="utf-8"))
        APPLIED = conn.execute("select count(*) from proofit_private.checkpoint_migrations").fetchone()[0]
    POOL, LOCKS = db.pool(URL), db.pool(URL, max_size=4)


def tearDownModule():
    for name in ("POOL", "LOCKS"):
        if name in globals():
            globals()[name].close()


def clear():
    with POOL.connection() as conn:
        conn.execute("truncate github_watches, work_reassessments, greenhouse_alerts, greenhouse_watches, greenhouse_postings, "
                     + ", ".join(TABLES))


def count(table: str, where: str = "true", params=()) -> int:
    with POOL.connection() as conn:
        return conn.execute(f"select count(*) as n from {table} where {where}", params).fetchone()["n"]


class PostgresOrchestratorTest(base.OrchestratorTest):
    """총괄 테스트 전체를 PostgreSQL 체크포인터와 모의 지원함으로 다시 돌린다."""

    def setUp(self):
        clear()
        self.outbox, self.saver = PostgresOutbox(POOL), db.checkpointer(POOL)
        self.app = self.make()

    def test_agent_failure_names_the_failed_step(self):
        for name in FAILED:
            with self.subTest(name):
                clear()
                self.app = self.make(**{name: base.fail})
                self.assertEqual(self.app.handle(example_event("e1", "A", JOB, 2)).reason, FAILED[name])

    def test_unread_new_posting_invalidates_waiting_approval(self):
        for version, expected in ((3, ApprovalStatus.INVALIDATED), (2, ApprovalStatus.APPROVED)):
            with self.subTest(version=version):
                clear()
                self.app = self.make()
                self.app.handle(example_event("e1", "A", JOB, 2))
                approval = self.state()["approval"]
                self.app = self.make(posting=base.fail)
                self.app.handle(example_event("e2", "A", JOB, version))
                self.assertEqual(self.click(approval), expected)
                self.assertEqual(self.sent(), int(expected == ApprovalStatus.APPROVED))

    def test_expected_failure_on_first_event_leaves_no_rows(self):
        """첫 사건이 실패하면 delete_thread로 대화의 체크포인트가 모두 지워진다."""
        self.app = self.make(posting=base.fail)
        self.app.handle(example_event("e1", "A", JOB, 2))
        for table in ("checkpoints", "checkpoint_blobs", "checkpoint_writes"):
            self.assertEqual(count(table), 0, table)


class DatabaseTest(unittest.TestCase):
    def setUp(self):
        clear()

    def orchestrator(self, connections, locks=None, **agents):
        return db.LockedOrchestrator(Orchestrator(replace(FAKE_AGENTS, **agents), PostgresOutbox(connections),
                                                  db.checkpointer(connections)), locks or LOCKS)

    def test_migration_matches_the_package(self):
        """마이그레이션만 적용한 직후 단계 수가 설치된 패키지와 같다. 다르면 마이그레이션을 더한다."""
        from langgraph.checkpoint.postgres.base import BasePostgresSaver

        self.assertEqual(APPLIED, len(BasePostgresSaver.MIGRATIONS))

    def test_every_table_has_row_level_security(self):
        with POOL.connection() as conn:
            rows = conn.execute("select relname, relrowsecurity from pg_class c join pg_namespace n "
                                "on n.oid = c.relnamespace where nspname = 'proofit_private' and relkind = 'r'").fetchall()
        self.assertTrue(rows)
        self.assertEqual([r["relname"] for r in rows if not r["relrowsecurity"]], [])

    def test_restart_with_new_connections(self):
        """S10: 연결과 저장소를 모두 새로 만들어도 같은 세션에서 승인 대기가 이어지고, 다른 세션은 볼 수 없다."""
        first, first_locks = db.pool(URL, max_size=3), db.pool(URL, max_size=2)
        self.orchestrator(first, first_locks).handle(example_event("e1", "A", JOB, 2))
        approval = self.orchestrator(first, first_locks).state("session-1", "A", JOB)["approval"]
        first.close(), first_locks.close()

        second, second_locks = db.pool(URL, max_size=3), db.pool(URL, max_size=2)
        self.addCleanup(second.close), self.addCleanup(second_locks.close)
        app, outbox = self.orchestrator(second, second_locks), PostgresOutbox(second)
        self.assertEqual(app.state("session-1", "A", JOB)["approval"].status, ApprovalStatus.PENDING)
        self.assertIsNone(app.state("session-2", "A", JOB))
        request = ApprovalRequest(approval_id=approval.approval_id, document_hash=approval.document_hash, approve=True)
        with self.assertRaises(ApprovalError):
            app.answer("session-2", "A", JOB, request)
        self.assertEqual(app.answer("session-1", "A", JOB, request).status, ApprovalStatus.APPROVED)
        self.assertEqual(app.answer("session-1", "A", JOB, request).status, ApprovalStatus.APPROVED)
        self.assertEqual(len(outbox.list("session-1")), 1)
        self.assertEqual(outbox.list("session-2"), [])

    def test_same_conversation_runs_one_at_a_time(self):
        """같은 대화의 사건 두 개는 하나씩, 다른 대화는 함께 처리한다."""
        active, peak, guard = [0], [0], threading.Lock()

        def slow_posting(state):
            with guard:
                active[0] += 1
                peak[0] = max(peak[0], active[0])
            time.sleep(0.4)
            with guard:
                active[0] -= 1
            return FAKE_AGENTS.posting(state)

        def run(events):
            active[0] = peak[0] = 0
            app, results = self.orchestrator(POOL, posting=slow_posting), {}

            def go(event):
                try:
                    results[event.event_id] = app.handle(event).decision
                except Exception as error:  # 스레드 안의 실패도 테스트 실패로 드러낸다
                    results[event.event_id] = error

            threads = [threading.Thread(target=go, args=(e,)) for e in events]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(sorted(results), sorted(e.event_id for e in events))
            for value in results.values():
                self.assertIsInstance(value, Decision)
            return peak[0]

        self.assertEqual(run([example_event("e1", "A", JOB, 2), example_event("e2", "A", JOB, 3)]), 1)
        self.assertEqual(run([example_event("e3", "A", JOB, 2, session_id="session-2"),
                              example_event("e4", "A", JOB, 2, session_id="session-3")]), 2)

    def test_more_waiting_requests_than_connections(self):
        """#50 리뷰: 같은 대화를 기다리는 요청이 작업용 연결 수보다 많아도 멈추지 않는다."""
        small = db.pool(URL, max_size=2)
        self.addCleanup(small.close)
        app = self.orchestrator(small, db.pool(URL, max_size=8))
        self.addCleanup(app._locks.close)
        errors = []

        def go(i):
            try:
                app.handle(example_event(f"e{i}", "A", JOB, 2))
            except Exception as error:
                errors.append(error)

        threads = [threading.Thread(target=go, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)
        self.assertFalse(any(t.is_alive() for t in threads))
        self.assertEqual(errors, [])
        self.assertEqual(app.state("session-1", "A", JOB)["approval"].status, ApprovalStatus.PENDING)

    def test_busy_conversation_gives_up(self):
        """앞 요청이 LOCK_WAIT 안에 끝나지 않으면 기다리지 않고 ConversationBusy를 낸다."""
        started, release = threading.Event(), threading.Event()

        def stuck_posting(state):
            started.set()
            release.wait(10)
            return FAKE_AGENTS.posting(state)

        app = self.orchestrator(POOL, posting=stuck_posting)
        first = threading.Thread(target=app.handle, args=(example_event("e1", "A", JOB, 2),))
        first.start()
        self.assertTrue(started.wait(10))
        try:
            with unittest.mock.patch.object(db, "LOCK_WAIT", timedelta(milliseconds=200)):
                with self.assertRaises(db.ConversationBusy):
                    self.orchestrator(POOL).handle(example_event("e2", "A", JOB, 2))
        finally:
            release.set()
            first.join()

    def test_reset_waits_for_running_request(self):
        """세션 초기화는 그 세션에서 처리 중인 요청이 끝난 뒤 지운다. 끝난 요청의 체크포인트가 되살아나지 않는다."""
        started, release = threading.Event(), threading.Event()

        def slow_posting(state):
            started.set()
            release.wait(10)
            return FAKE_AGENTS.posting(state)

        app = self.orchestrator(POOL, posting=slow_posting)
        first = threading.Thread(target=app.handle, args=(example_event("e1", "A", JOB, 2),))
        first.start()
        self.assertTrue(started.wait(10))
        reset = threading.Thread(target=db.delete_session, args=(POOL, LOCKS, "session-1"))
        reset.start()
        time.sleep(0.3)
        self.assertTrue(reset.is_alive())  # 요청이 끝나기를 기다린다
        release.set()
        first.join(), reset.join(10)
        self.assertIsNone(app.state("session-1", "A", JOB))
        self.assertEqual(count("checkpoints"), 0)

    def test_profiles_are_kept_per_session(self):
        profiles = PostgresProfiles(POOL)
        item = Evidence(evidence_id="c1", version="v1", kind=EvidenceKind.COMMIT, author_id="me", title="커밋",
                        excerpt="feat: 청킹", location="커밋 메시지")
        self.assertEqual(profiles.add_evidence("session-1", "A", [item]), ["c1"])
        self.assertEqual(profiles.add_evidence("session-1", "A", [item]), [])
        self.assertEqual(profiles.add_evidence("session-1", "A", [item.model_copy(update={"version": "v2"})]), ["c1"])
        self.assertEqual([e.version for e in profiles.get("session-1", "A").evidence], ["v2"])
        self.assertEqual(profiles.get("session-2", "A").evidence, [])

    def test_confirmed_authors_are_saved_with_evidence(self):
        """작업물 추가: 고른 본인 작성자는 근거와 함께 저장되고, 근거가 이미 있어도 새 작성자는 남는다."""
        profiles = PostgresProfiles(POOL)
        item = Evidence(evidence_id="c1", version="v1", kind=EvidenceKind.COMMIT, author_id="me", title="커밋",
                        excerpt="feat: 청킹", location="커밋 메시지")
        self.assertEqual(profiles.add_evidence("session-1", "A", [item], ["me"]), ["c1"])
        self.assertEqual(profiles.add_evidence("session-1", "A", [item], ["me", "self"]), [])
        self.assertEqual(profiles.get("session-1", "A").confirmed_author_ids, ["me", "self"])
        self.assertEqual(profiles.get("session-2", "A").confirmed_author_ids, [])

    def test_delete_session_removes_only_that_session(self):
        app, profiles = self.orchestrator(POOL), PostgresProfiles(POOL)
        for session in ("session-1", "session-2"):
            app.handle(example_event("e1", "A", JOB, 2, session_id=session))
            profiles.add_evidence(session, "A", [Evidence(evidence_id="c1", version="v1", kind=EvidenceKind.COMMIT,
                                                          author_id="me", title="t", excerpt="x", location="l")])
            approval = app.state(session, "A", JOB)["approval"]
            app.answer(session, "A", JOB, ApprovalRequest(approval_id=approval.approval_id,
                                                          document_hash=approval.document_hash, approve=True))
            with POOL.connection() as conn:
                conn.execute("insert into sessions (session_id) values (%s)", (session,))
        db.delete_session(POOL, LOCKS, "session-1")
        self.assertIsNone(app.state("session-1", "A", JOB))
        self.assertIsNotNone(app.state("session-2", "A", JOB))
        for table in ("submissions", "profiles", "sessions"):
            self.assertEqual(count(table, "session_id = %s", ("session-1",)), 0, table)
            self.assertEqual(count(table, "session_id = %s", ("session-2",)), 1, table)
        self.assertEqual(count("checkpoints", "thread_id like %s", ('["session-1",%',)), 0)



class PostgresApiTest(api_base.ApiTest):
    """API 테스트 전체를 PostgreSQL 세션·체크포인터·모의 지원함과 대화별 잠금으로 다시 돌린다."""

    def setUp(self):
        clear()
        self.api = self.make_api(POOL)

    def make_api(self, connections):
        self.outbox, self.sessions = PostgresOutbox(connections), PostgresSessions(connections, LOCKS)
        self.orchestrator = db.LockedOrchestrator(
            Orchestrator(FAKE_AGENTS, self.outbox, db.checkpointer(connections)), LOCKS, check_session=True)
        return create_app(self.orchestrator, self.outbox, self.sessions, secure_cookie=False)

    def expire(self, session_id):
        with POOL.connection() as conn:
            conn.execute("update sessions set expires_at = now() where session_id = %s", (session_id,))

    def test_restart_keeps_session_and_approval(self):
        """S10: 서버를 새 연결로 다시 띄워도 같은 쿠키로 승인 대기를 이어서 누를 수 있다."""
        client = self.guest()
        request = self.pending(client)
        with db.pool(URL, max_size=2) as fresh:
            restarted = TestClient(self.make_api(fresh), cookies={COOKIE: client.cookies[COOKIE]})
            self.assertEqual(restarted.post(f"{api_base.CONVERSATION}/approval", json=request).json()["status"],
                             ApprovalStatus.APPROVED.value)
            self.assertEqual(len(restarted.get("/api/outbox").json()), 1)

    def test_lock_pool_needs_no_search_path(self):
        """잠금용 연결은 search_path 없이도 세션을 확인하고 초기화한다(#54 리뷰)."""
        with unittest.mock.patch.object(db, "_configure", lambda conn: None):
            bare = db.pool(URL, max_size=2)
        with bare:
            self.outbox, self.sessions = PostgresOutbox(POOL), PostgresSessions(POOL, bare)
            self.orchestrator = db.LockedOrchestrator(
                Orchestrator(FAKE_AGENTS, self.outbox, db.checkpointer(POOL)), bare, check_session=True)
            client = TestClient(create_app(self.orchestrator, self.outbox, self.sessions, secure_cookie=False))
            client.post("/api/session")
            self.pending(client)
            old = client.cookies[COOKIE]
            self.assertEqual(client.delete("/api/session").status_code, 204)
            self.assertEqual(count("sessions", "session_id = %s", (old,)), 0)

    def test_reset_removes_session_rows(self):
        client = self.guest()
        client.post(f"{api_base.CONVERSATION}/approval", json=self.pending(client))
        old = client.cookies[COOKIE]
        PostgresProfiles(POOL).add_evidence(old, "A", [Evidence(
            evidence_id="E1", kind=EvidenceKind.TIL, title="t", author_id="me", version="v1", location="l", excerpt="x")])
        threads = ("checkpoints", "checkpoint_blobs", "checkpoint_writes")
        self.assertTrue(all(count(t, "left(thread_id, length(%s)) = %s", (db.thread_prefix(old),) * 2) for t in threads))
        client.delete("/api/session")
        for table in ("sessions", "submissions", "profiles"):
            self.assertEqual(count(table, "session_id = %s", (old,)), 0, table)
        for table in threads:
            self.assertEqual(count(table, "left(thread_id, length(%s)) = %s", (db.thread_prefix(old),) * 2), 0, table)


if __name__ == "__main__":
    unittest.main()
