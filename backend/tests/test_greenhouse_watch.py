"""S02·03·10. 실제 PostgreSQL과 총괄을 사용하고 외부 보드와 모델은 대체한다."""
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import httpx

from backend.app import db
from backend.app.agents.base import AgentFailure
from backend.app.agents.experience import experience_agent
from backend.app.agents.fake import FAKE_AGENTS
from backend.app.graph.orchestrator import Orchestrator
from backend.app.graph.reassessment import reassessment_agent
from backend.app.services.greenhouse_sync import sync_posting
from backend.app.services.greenhouse_watch import GreenhouseWatch, catalog_filters, collect
from backend.app.services.profiles import PostgresProfiles, Profile
from backend.app.tools.greenhouse import GreenhousePosting
from backend.tests import test_db
from contracts import ApprovalRequest, ApprovalStatus, Decision, Evidence, EvidenceKind, Requirement

class CatalogFiltersTest(unittest.TestCase):
    def test_ignore_incidental_words(self):
        result = catalog_filters("Staffing Engineer", "인턴 경험 우대\n서울·도쿄 오피스 소개")
        self.assertEqual(result, dict(location=None, seniority=None, employment=None))

    def test_labeled_fields_and_title(self):
        result = catalog_filters("Senior Engineer", "인턴 경험 우대\n근무지: 판교\n고용 형태: 정규직")
        self.assertEqual(result, dict(location="판교", seniority="Senior", employment="정규직"))

    def test_korean_suffix_and_abbreviation(self):
        self.assertEqual(catalog_filters("Sr. Backend Engineer", "근무지: 서울시 강남구")["location"], "서울")
        self.assertEqual(catalog_filters("Sr. Backend Engineer", "")["seniority"], "Senior")
        self.assertEqual(catalog_filters("Jr Engineer", "근무지: 판교역 인근"),
                         dict(location="판교", seniority="Junior", employment=None))
        self.assertEqual(catalog_filters("Engineer", "고용 형태: 비정규직")["employment"], None)
        self.assertEqual(catalog_filters("Strategy Lead", "")["seniority"], "Lead")
        self.assertEqual(catalog_filters("Engineer", "경력: 경력무관")["seniority"], None)
        self.assertEqual(catalog_filters("Engineer", "경력: 경력 3년 이상")["seniority"], "경력")


SOURCE = GreenhousePosting("sample", 10, "Example", "Analyst", "https://example.org/job",
                           "우대 설문 분석", None, datetime(2026, 12, 16, tzinfo=timezone.utc))
KEY = SOURCE.posting_id


def extract(text, previous):
    return [Requirement(requirement_id="survey", text="설문 분석",
                        level="required" if "필수" in text else "preferred")]


@unittest.skipUnless(test_db.URL and test_db.LOCAL, "로컬 PostgreSQL 필요")
class WatchTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        test_db.setUpModule()
        cls.addClassCleanup(test_db.tearDownModule)

    def setUp(self):
        test_db.clear()
        self.profiles = PostgresProfiles(test_db.POOL)
        self.agents = replace(FAKE_AGENTS, experience=experience_agent(self.profiles),
                              fit=reassessment_agent(self.profiles, {"survey": ["응답 집계"]}))
        self.watch = GreenhouseWatch(test_db.POOL, test_db.LOCKS, self.agents)
        with test_db.POOL.connection() as conn:
            conn.execute("insert into sessions(session_id,expires_at) values "
                         "('first',now()+interval '1 day'),('second',now()+interval '1 day')")
        evidence = Evidence(evidence_id="own", version="1", kind=EvidenceKind.COMMIT, author_id="me",
                            title="설문", excerpt="응답 집계", location="survey.py:1")
        self.profiles.put("first", "A", Profile(evidence=[evidence], confirmed_author_ids=["me"]))
        self.sync(SOURCE)

    def sync(self, source):
        import psycopg
        with psycopg.connect(test_db.URL, autocommit=True) as conn:
            return sync_posting(conn, source, extract)

    def save(self, session="first", user="A"):
        result = self.watch.evaluate(session, user, KEY, save=True)
        self.assertEqual(result.decision, Decision.HOLD)

    def test_collect_and_deliver_only_to_matching_subscriber(self):
        self.save()
        self.save("second")
        self.save(user="B")
        self.assertEqual(self.watch.alerts("first", "A"), [])
        row = dict(id=10, title="Analyst", company_name="Example", absolute_url=SOURCE.url,
                   content="필수 설문 분석", updated_at="2026-12-17T00:00:00Z")
        transport = httpx.MockTransport(lambda request: httpx.Response(200, json={"jobs": [row]}))
        with httpx.Client(transport=transport) as client, patch(
                "backend.app.services.greenhouse_watch.sync_posting",
                side_effect=lambda conn, source: sync_posting(conn, source, extract)):
            self.assertEqual(collect(test_db.URL, client, []), 0)
            self.assertEqual(collect(test_db.URL, client, []), 0)
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(list(pool.map(lambda _: self.watch.pending(), range(2))), [0, 0])
        [alert] = self.watch.alerts("first", "A")
        self.assertEqual(alert["version"], 2)
        # #111: 공고 정정으로 어떤 요건의 판단이 어떻게 바뀌었는지 알림에 남는다
        self.assertEqual((alert["cause"], alert["decision"]), ("posting", "ACTION"))
        self.assertEqual((alert["changes"]["decision_before"], alert["changes"]["decision_after"]), ("HOLD", "ACTION"))
        self.assertIsNone(alert["read_at"])
        self.assertNotIn("session_id", alert)
        self.assertEqual(self.watch.alerts("second", "A"), [])
        self.assertEqual(self.watch.alerts("first", "B"), [])
        self.assertEqual(test_db.count("greenhouse_watches", "evaluated_version=2"), 3)
        self.assertFalse(self.watch.read("second", "A", alert["id"]))
        self.assertFalse(self.watch.read("first", "B", alert["id"]))
        self.assertTrue(self.watch.read("first", "A", alert["id"]))
        again = GreenhouseWatch(test_db.POOL, test_db.LOCKS, self.agents)
        self.assertIsNotNone(again.alerts("first", "A")[0]["read_at"])
        self.assertIsNone(again.evaluate("first", "A", KEY, save=True))
        self.sync(replace(SOURCE, raw_text="필수 설문 분석 · 회사 소개 변경", updated_at=None))
        self.assertEqual(again.pending(), 0)
        self.assertEqual(len(again.alerts("first", "A")), 1)
        db.delete_session(test_db.POOL, test_db.LOCKS, "first")
        self.assertEqual(test_db.count("greenhouse_alerts"), 0)
        self.assertEqual(test_db.count("greenhouse_watches"), 1)

    def test_stale_until_new_version_is_evaluated(self):
        """P1: 새 버전을 수집한 뒤 재평가 전에는 이전 버전 승인을 막고, 재평가가 끝나면 그 승인은 무효다."""
        self.save()
        self.assertFalse(self.watch.stale("first", "A", KEY))
        self.sync(replace(SOURCE, raw_text="필수 설문 분석"))
        self.assertEqual(self.watch.pending(), 0)
        graph = Orchestrator(self.agents, self.watch.outbox, self.watch.saver)
        approval = graph.state("first", "A", KEY)["approval"]
        self.assertEqual((approval.status, approval.posting_version), (ApprovalStatus.PENDING, 2))
        self.assertFalse(self.watch.stale("first", "A", KEY))
        self.sync(replace(SOURCE, raw_text="우대 설문 분석 · 요건 수준 변경"))  # 요건 수준이 바뀐 V3
        self.assertTrue(self.watch.stale("first", "A", KEY))
        self.assertFalse(self.watch.stale("second", "A", KEY))  # 저장하지 않은 대화는 막을 승인이 없다
        self.assertFalse(self.watch.stale("first", "A", "manual-job"))
        self.watch.evaluate("first", "A", KEY)
        self.assertFalse(self.watch.stale("first", "A", KEY))
        request = ApprovalRequest(approval_id=approval.approval_id, document_hash=approval.document_hash, approve=True)
        self.assertEqual(graph.answer("first", "A", KEY, request).status, ApprovalStatus.INVALIDATED)
        self.assertEqual(self.watch.outbox.list("first"), [])

    def test_failure_retries_without_new_source_change(self):
        self.save()
        self.save("second")
        self.sync(replace(SOURCE, raw_text="필수 설문 분석"))

        def fail(state):
            raise AgentFailure("일시적 실패")

        broken = GreenhouseWatch(test_db.POOL, test_db.LOCKS, replace(self.agents, strategy=fail))
        self.assertEqual(broken.pending(), 1)
        self.assertEqual(test_db.count("greenhouse_watches", "evaluated_version=2"), 1)
        self.assertEqual(self.watch.pending(), 0)
        self.assertEqual(test_db.count("greenhouse_alerts"), 1)
        # 체크포인트 직후 알림 쓰기가 취소된 상태를 재현한다.
        with test_db.POOL.connection() as conn:
            conn.execute("delete from greenhouse_alerts")
            conn.execute("update greenhouse_watches set evaluated_version=1 where session_id='first'")
        self.assertEqual(broken.pending(), 0)
        self.assertEqual(test_db.count("greenhouse_alerts"), 1)

    def test_recover_saved_conversation_before_first_poll(self):
        self.save()
        with test_db.POOL.connection() as conn:
            conn.execute("delete from greenhouse_watches")
        self.sync(replace(SOURCE, raw_text="필수 설문 분석"))
        self.watch.recover()
        self.watch.recover()
        self.assertEqual(self.watch.pending(), 0)
        self.assertEqual(test_db.count("greenhouse_alerts"), 1)

    def test_recover_skips_a_conversation_in_use(self):
        """Vercel에서는 cron마다 이어받기를 돈다(#80). 사용자가 쓰는 대화를 만나도 수집을 멈추지 않고 다음에 한다."""
        import psycopg

        self.save()
        with test_db.POOL.connection() as conn:
            conn.execute("delete from greenhouse_watches")
            thread = conn.execute("select distinct thread_id from checkpoints "
                                  "where thread_id like '%greenhouse-%'").fetchone()["thread_id"]
        with psycopg.connect(test_db.URL) as other, patch.object(db, "LOCK_WAIT", timedelta(milliseconds=200)):
            other.execute("select pg_advisory_xact_lock(hashtextextended(%s, 0))", (thread,))
            self.watch.recover()
            self.assertEqual(test_db.count("greenhouse_watches"), 0)
        self.watch.recover()
        self.assertEqual(test_db.count("greenhouse_watches"), 1)

    def test_work_added_alerts_only_saved_greenhouse_posting_once(self):
        """#111·S08: 저장한 Greenhouse 공고가 작업물로 판단이 바뀌면 요건별 변화를 알린다. 붙여넣은 공고는 알림이 없다."""
        import threading
        from types import SimpleNamespace

        from backend.app.services.postings import SavedPostings
        from contracts import Event, EventType, Posting, hash_evidence

        self.sync(replace(SOURCE, raw_text="필수 설문 분석"))
        self.profiles.put("second", "A", Profile(confirmed_author_ids=["me"]))
        self.save("second")
        service = SavedPostings(self.agents, self.profiles, self.watch.outbox, self.watch.saver,
                                SimpleNamespace(valid=lambda sid: True, lock=threading.RLock()), locks=test_db.LOCKS)
        manual = Posting(posting_id="manual-job", version=1, company="c", position="p", raw_text="설문 분석",
                         requirements=[Requirement(requirement_id="survey", text="설문 분석", level="required")])
        self.assertEqual(service.receive("second", "A", manual).decision, Decision.HOLD)

        def event(session_id, user_id, posting_id, version, added):
            return Event(event_id=f"work-{version}-{added.evidence_hash}", type=EventType.EVIDENCE_ADDED,
                         session_id=session_id, user_id=user_id, posting_id=posting_id, posting_version=version,
                         evidence_ids=added.evidence_ids, evidence_hash=added.evidence_hash,
                         received_at=datetime.now(timezone.utc))

        def add(key, text):
            item = Evidence(evidence_id=key, version="1", kind=EvidenceKind.COMMIT, author_id="me",
                            title=key, excerpt=text, location="survey.py:1")
            ids = self.profiles.add_evidence("second", "A", [item])
            return SimpleNamespace(evidence_ids=ids,
                                   evidence_hash=hash_evidence(self.profiles.get("second", "A").evidence))

        works = SimpleNamespace(event=event)
        service.reassess("second", "A", works, add("memo", "회의 기록"), after_event=self.watch.reassessed)
        self.assertEqual(self.watch.alerts("second", "A"), [])  # 판단이 그대로면 알리지 않는다
        added = add("own", "응답 집계")
        result = service.reassess("second", "A", works, added, after_event=self.watch.reassessed)
        self.assertEqual(result[KEY].decision, Decision.ACTION)
        self.assertEqual(result["manual-job"].decision, Decision.ACTION)
        [alert] = self.watch.alerts("second", "A")
        self.assertEqual((alert["posting_id"], alert["cause"], alert["version"]), (KEY, "work", 2))
        [row] = alert["changes"]["requirements"]
        self.assertEqual((row["requirement_id"], row["text"], row["before"]), ("survey", "설문 분석", "unverified"))
        self.assertIn(row["after"], ("confirmed", "partial"))
        self.assertFalse(row["posting_changed"])
        # 같은 사건을 다시 기록해도 하나다. 다른 세션·사용자에게는 보이지 않는다
        graph = Orchestrator(self.agents, self.watch.outbox, self.watch.saver)
        state = graph.state("second", "A", KEY)
        self.watch.reassessed(state["event"], {}, state, state["response"])
        self.assertEqual(len(self.watch.alerts("second", "A")), 1)
        self.assertEqual(self.watch.alerts("first", "A"), [])
        self.assertEqual(test_db.count("greenhouse_alerts"), 1)

    def test_expired_and_closed(self):
        self.save()
        with test_db.POOL.connection() as conn:
            conn.execute("update sessions set expires_at=now() where session_id='second'")
        with self.assertRaises(PermissionError):
            self.save("second")
        self.sync(replace(SOURCE, raw_text="필수 설문 분석", deadline=datetime.now(timezone.utc)-timedelta(seconds=1)))
        self.assertEqual(self.watch.pending(), 0)
        self.assertEqual(self.watch.catalog("first", "A"), [])
        self.assertEqual(test_db.count("greenhouse_alerts"), 0)


@unittest.skipUnless(test_db.URL and test_db.LOCAL, "로컬 PostgreSQL 필요")
class ApprovalHttpTest(unittest.TestCase):
    """#62 P1. 승인 요청과 새 버전 수집이 겹쳐도 바뀐 공고에 이전 버전 문장이 제출되지 않는다."""

    serverless = False

    @classmethod
    def setUpClass(cls):
        test_db.setUpModule()
        cls.addClassCleanup(test_db.tearDownModule)

    def setUp(self):
        import os
        from fastapi.testclient import TestClient
        from backend.app.api import COOKIE, greenhouse

        test_db.clear()
        self.enterContext(patch.dict(os.environ, DATABASE_URL=test_db.URL, COOKIE_SECURE="0",
                                     GREENHOUSE_INTERVAL_SECONDS="3600"))
        self.enterContext(patch("backend.app.api.greenhouse.collect"))  # 외부 보드에 가지 않는다
        agents = lambda profiles: replace(FAKE_AGENTS, experience=experience_agent(profiles),
                                          fit=reassessment_agent(profiles, {"survey": ["응답 집계"]}))
        self.enterContext(patch("backend.app.api.live.live_agents", agents))
        self.enterContext(patch("backend.app.api.greenhouse.live_agents", agents))
        self.app = greenhouse.create_app(serverless=self.serverless)
        self.client = self.enterContext(TestClient(self.app))
        self.client.post("/api/session")
        self.sid = self.client.cookies[COOKIE]
        evidence = Evidence(evidence_id="own", version="1", kind=EvidenceKind.COMMIT, author_id="me",
                            title="설문", excerpt="응답 집계", location="survey.py:1")
        PostgresProfiles(test_db.POOL).put(self.sid, "A", Profile(evidence=[evidence], confirmed_author_ids=["me"]))
        WatchTest.sync(self, SOURCE)
        self.conversation = f"/api/conversations/A/{KEY}"
        self.assertEqual(self.client.put(f"/api/users/A/greenhouse/{KEY}").status_code, 200)
        WatchTest.sync(self, replace(SOURCE, raw_text="필수 설문 분석"))  # V2: 요건이 필수로 바뀌어 ACTION
        self.app.state.watch.pending()
        approval = self.client.get(self.conversation).json()["approval"]
        self.assertEqual((approval["status"], approval["posting_version"]), ("pending", 2))
        self.request = {"approval_id": approval["approval_id"], "document_hash": approval["document_hash"],
                        "approve": True}

    def approve(self):
        return self.client.post(self.conversation + "/approval", json=self.request)

    def submitted(self):
        return len(self.client.get("/api/outbox").json())

    def settle(self):
        import time
        for _ in range(80):  # 409와 함께 시작한 백그라운드 재평가를 기다린다
            if not self.app.state.watch.stale(self.sid, "A", KEY):
                return
            time.sleep(0.25)
        self.fail("재평가가 끝나지 않았다")

    def test_collection_waits_for_approval_after_check(self):
        """확인 직후 V3 수집이 끼어들려 해도 승인이 끝날 때까지 커밋하지 못한다."""
        import threading
        original, seen = GreenhouseWatch.stale, {}

        def stale_then_collect(watch, *args, **kwargs):
            result = original(watch, *args, **kwargs)
            if not seen:  # 승인 요청의 첫 확인 직후
                worker = threading.Thread(target=WatchTest.sync, args=(self, replace(SOURCE, raw_text="우대 설문 분석")))
                worker.start()
                worker.join(1)
                seen["blocked"], seen["worker"] = worker.is_alive(), worker
            return result

        with patch.object(GreenhouseWatch, "stale", stale_then_collect):
            response = self.approve()
        seen["worker"].join(10)
        self.assertTrue(seen["blocked"])  # V3는 승인이 끝난 뒤에야 들어갔다
        self.assertEqual(response.json()["status"], "approved")  # 수집 전에 승인한 것과 같다
        self.assertEqual(self.submitted(), 1)
        with test_db.POOL.connection() as conn:
            version = conn.execute("select (posting_json->>'version')::int as v from greenhouse_postings").fetchone()
        self.assertEqual(version["v"], 3)

    def test_new_version_first_records_nothing(self):
        WatchTest.sync(self, replace(SOURCE, raw_text="우대 설문 분석"))  # V3가 먼저 커밋
        self.assertEqual(self.approve().status_code, 409)
        self.settle()
        self.assertEqual(self.approve().json()["status"], "invalidated")
        self.assertEqual(self.submitted(), 0)

    def test_same_requirements_keep_approval(self):
        WatchTest.sync(self, replace(SOURCE, raw_text="필수 설문 분석 · 회사 소개 변경"))  # 요건은 그대로인 V3
        self.assertEqual(self.approve().status_code, 409)
        self.settle()
        self.assertEqual(self.approve().json()["status"], "approved")
        self.assertEqual(self.submitted(), 1)

    def test_double_click_records_once(self):
        with ThreadPoolExecutor(4) as pool:
            results = list(pool.map(lambda _: self.approve(), range(4)))
        self.assertEqual({r.status_code for r in results}, {200})
        self.assertEqual(self.submitted(), 1)

    def test_reject_old_draft_after_new_version(self):
        """거절은 최신 버전 확인을 거치지 않는다. 재평가 전이나 재평가가 계속 실패해도 거절할 수 있다."""
        WatchTest.sync(self, replace(SOURCE, raw_text="우대 설문 분석"))
        response = self.client.post(self.conversation + "/approval", json={**self.request, "approve": False})
        self.assertEqual((response.status_code, response.json()["status"]), (200, "rejected"))
        self.assertEqual(self.submitted(), 0)
        self.assertNotEqual(self.approve().json().get("status"), "approved")  # 거절한 뒤 승인해도 제출되지 않는다
        self.assertEqual(self.submitted(), 0)

    def test_pool_timeout_while_waiting_is_503(self):
        from contextlib import contextmanager
        from psycopg_pool import PoolTimeout

        @contextmanager
        def crowded(*args):
            raise PoolTimeout("couldn't get a connection")
            yield

        with patch.object(GreenhouseWatch, "approving", crowded):
            response = self.approve()
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(self.submitted(), 0)


class ServerlessApprovalHttpTest(ApprovalHttpTest):
    """Vercel(#80). 응답 뒤 작업이 이어진다는 보장이 없어 409를 돌려주기 전에 요청 안에서 재평가를 끝낸다."""

    serverless = True

    def test_stale_approval_is_evaluated_before_answering(self):
        WatchTest.sync(self, replace(SOURCE, raw_text="필수 설문 분석과 보고서"))  # V3, 아직 평가 전
        self.assertTrue(self.app.state.watch.stale(self.sid, "A", KEY))
        self.assertEqual(self.approve().status_code, 409)
        self.assertFalse(self.app.state.watch.stale(self.sid, "A", KEY))  # 응답 전에 이미 끝났다
        self.assertEqual(self.submitted(), 0)

    def test_repeated_clicks_wait_for_one_evaluation(self):
        """여러 번 눌러도 한 요청만 평가를 기다린다. 나머지는 대화 잠금을 붙잡고 기다리지 않고 바로 409다."""
        import threading
        import time

        WatchTest.sync(self, replace(SOURCE, raw_text="필수 설문 분석과 보고서"))
        watch, started, release, calls = self.app.state.watch, threading.Event(), threading.Event(), []
        evaluate = watch.evaluate

        def slow(*args, **kwargs):
            calls.append(args)
            started.set()
            release.wait(10)
            return evaluate(*args, **kwargs)

        with patch.object(watch, "evaluate", slow), ThreadPoolExecutor(2) as pool:
            first = pool.submit(self.approve)
            self.assertTrue(started.wait(10))
            begin = time.monotonic()
            second = self.approve()
            self.assertEqual((second.status_code, len(calls)), (409, 1))
            self.assertLess(time.monotonic() - begin, 5)
            self.assertFalse(first.done())  # 첫 요청은 평가가 끝나기를 기다린다
            release.set()
            self.assertEqual(first.result(10).status_code, 409)
        self.assertFalse(watch.stale(self.sid, "A", KEY))
        self.assertEqual(self.submitted(), 0)
