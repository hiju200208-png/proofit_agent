"""Vercel 한 프로젝트 배포(#80). 설정 파일 모양, cron 인증과 중복 실행 방지, 서버리스 진입점을 본다."""
import importlib
import json
import os
import sys
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from backend.app.agents.experience import experience_agent
from backend.app.agents.fake import FAKE_AGENTS
from backend.app.graph.reassessment import reassessment_agent
from backend.tests import test_db

ROOT = Path(__file__).resolve().parents[2]
CRON = "/api/cron/greenhouse"


class VercelConfigTest(unittest.TestCase):
    def setUp(self):
        self.config = json.loads((ROOT / "vercel.json").read_text(encoding="utf-8"))

    def test_api_goes_to_fastapi_before_the_web_catch_all(self):
        services = self.config["services"]
        self.assertEqual((services["web"]["root"], services["api"]["root"]), ("frontend", "."))
        self.assertEqual(services["api"]["entrypoint"], "main:app")
        self.assertIn("PROOFIT_INTEGRATED=1", services["web"]["buildCommand"])
        targets = [(r["source"], r["destination"]["service"]) for r in self.config["rewrites"]]
        self.assertEqual(targets, [("/api/(.*)", "api"), ("/(.*)", "web")])  # 순서가 바뀌면 /api가 화면으로 간다

    def test_cron_matches_the_server_collection_interval(self):
        """팀은 Pro 요금제라 30분 cron을 쓴다(GREENHOUSE_INTERVAL_SECONDS 기본 1800초와 같다).
        Hobby로 옮기면 하루 한 번보다 잦은 cron 때문에 배포가 실패하니 schedule을 하루 한 번으로 바꾼다."""
        crons = {c["path"]: c["schedule"] for c in self.config["crons"]}
        # GitHub 새 작업 감지(#118)도 30분마다, Greenhouse와 15분 엇갈려 돈다
        self.assertEqual(crons, {CRON: "*/30 * * * *", "/api/cron/github": "15,45 * * * *"})

    def test_root_requirements_list_packages_without_includes(self):
        """Vercel은 루트 requirements.txt의 -r 포함을 읽지 못해 빌드가 멈춘다(#92). 패키지는 루트에 직접 적는다."""
        lines = [line.strip() for line in (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()]
        packages = [line for line in lines if line and not line.startswith("#")]
        self.assertTrue(packages)
        self.assertFalse([line for line in packages if line.startswith("-")])
        self.assertIn("fastapi", " ".join(packages))

    def test_backend_requirements_include_the_root_list(self):
        """CI와 AGENTS.md의 pip install -r backend/requirements.txt가 같은 목록을 설치한다."""
        lines = (ROOT / "backend" / "requirements.txt").read_text(encoding="utf-8").splitlines()
        self.assertEqual([line for line in lines if line and not line.startswith("#")], ["-r ../requirements.txt"])


@unittest.skipUnless(test_db.URL and test_db.LOCAL, "로컬 PostgreSQL 필요")
class CronTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        test_db.setUpModule()
        cls.addClassCleanup(test_db.tearDownModule)

    def setUp(self):
        from fastapi.testclient import TestClient

        from backend.app.api import greenhouse

        test_db.clear()
        self.enterContext(patch.dict(os.environ, DATABASE_URL=test_db.URL, COOKIE_SECURE="0", CRON_SECRET="s3cret"))
        self.collect = self.enterContext(patch("backend.app.api.greenhouse.collect", return_value=0))
        self.recommend = self.enterContext(patch("backend.app.api.greenhouse.recommend_fresh", return_value=0))
        agents = lambda profiles: replace(FAKE_AGENTS, experience=experience_agent(profiles),  # noqa: E731
                                          fit=reassessment_agent(profiles, {}))
        self.enterContext(patch("backend.app.api.live.live_agents", agents))
        self.enterContext(patch("backend.app.api.greenhouse.live_agents", agents))
        self.app = greenhouse.create_app(serverless=True)
        self.client = self.enterContext(TestClient(self.app))

    def cron(self, token="s3cret"):
        return self.client.get(CRON, headers={"Authorization": f"Bearer {token}"} if token else {})

    def test_needs_cron_secret(self):
        for token in (None, "wrong", "s3cret "):
            with self.subTest(token=token):
                self.assertEqual(self.cron(token).status_code, 401)
        self.collect.assert_not_called()
        with patch.dict(os.environ, CRON_SECRET=""):  # 비밀값을 안 넣고 배포하면 누구도 부를 수 없다
            self.assertEqual(self.client.get(CRON, headers={"Authorization": "Bearer "}).status_code, 401)

    def test_github_cron_needs_secret_and_runs_once(self):
        """#118: GitHub 새 작업 감지 cron도 같은 비밀값을 쓰고, 겹쳐 불리면 한 번만 돈다."""
        import psycopg

        github = "/api/cron/github"
        for token in (None, "wrong"):
            with self.subTest(token=token):
                headers = {"Authorization": f"Bearer {token}"} if token else {}
                self.assertEqual(self.client.get(github, headers=headers).status_code, 401)
        ok = {"Authorization": "Bearer s3cret"}
        answer = self.client.get(github, headers=ok)
        self.assertEqual((answer.status_code, answer.json()), (200, {"checked": 0, "added": 0, "failures": 0}))
        with psycopg.connect(test_db.URL) as other:
            other.execute("select pg_advisory_xact_lock(80, 2)")
            self.assertEqual(self.client.get(github, headers=ok).json(), {"skipped": True})
        self.collect.assert_not_called()  # Greenhouse 수집과 따로 돈다

    def test_collects_once(self):
        response = self.cron()
        self.assertEqual((response.status_code, response.json()), (200, {"failures": 0}))
        self.collect.assert_called_once()

    def test_overlapping_cron_is_skipped(self):
        """앞선 cron이 아직 수집 중이면 모델 호출과 알림을 두 번 하지 않는다."""
        import psycopg

        with psycopg.connect(test_db.URL) as other:
            other.execute("select pg_advisory_xact_lock(80, 1)")
            self.assertEqual(self.cron().json(), {"skipped": True})
        self.collect.assert_not_called()

    def test_collection_failure_is_503(self):
        """Vercel cron은 실패해도 다시 부르지 않는다. 503은 로그 표시이고 다음 cron이 이어서 한다."""
        self.collect.return_value = 2
        self.assertEqual(self.cron().status_code, 503)

    def test_collects_before_leftover_jobs_and_caps_them(self):
        """남은 재평가가 시간을 다 써서 수집이 밀리지 않게 수집을 먼저 하고, 재평가는 한 번에 몇 개만 돌린다."""
        from fastapi.testclient import TestClient

        from backend.app.api import greenhouse

        jobs, order = self.app.state.work_jobs, []
        for _ in range(greenhouse.CRON_JOBS + 2):
            other = TestClient(self.app)
            other.post("/api/session")
            jobs.start((other.cookies["proofit_session"], "guest"))
        self.collect.side_effect = lambda *_: order.append("collect") or 0
        self.recommend.side_effect = lambda *_: order.append("recommend") or 0
        pending = self.app.state.watch.pending

        def run(key):
            order.append("job")
            if order.count("job") == 1:
                raise RuntimeError("잠금 연결 실패")  # 하나가 실패해도 나머지는 돈다

        with patch.object(self.app.state, "run_work_job", side_effect=run), \
                patch.object(self.app.state.watch, "pending", side_effect=lambda: order.append("pending") or pending()):
            response = self.cron()
        # 맞춤 공고 추천은 승인 전 재평가(pending)와 남은 재평가 뒤에 한다(#86 리뷰)
        self.assertEqual(order, ["collect", "pending"] + ["job"] * greenhouse.CRON_JOBS + ["recommend"])
        self.assertEqual((response.status_code, response.json()), (503, {"failures": 1}))
        self.assertEqual(len(jobs.pending()), greenhouse.CRON_JOBS + 2)  # 나머지는 다음 cron이나 상태 조회가 한다

    def test_busy_login_lookup_on_approval_is_503(self):
        """#84 리뷰(P1): 승인 미들웨어의 로그인 확인이 DB 풀을 기다리다 실패하면 500이 아니라 503이다."""
        from psycopg_pool import PoolTimeout

        with patch.object(self.app.state, "resolve_session", side_effect=PoolTimeout("busy")):
            response = self.client.post("/api/conversations/guest/greenhouse-sample-1/approval",
                                        json={"approval_id": "a", "document_hash": "h", "approve": True})
        self.assertEqual((response.status_code, response.json()["detail"]), (503, "요청이 많아요. 잠시 후 다시 시도해 주세요."))
        self.assertEqual(response.headers["cache-control"], "no-store")

    def test_approval_is_refused_when_lifespan_did_not_run(self):
        """시작 단계가 돌지 않아 공고 감시가 없으면 바뀐 공고 확인 없이 승인하지 않는다."""
        self.client.post("/api/session")
        with patch.object(self.app.state, "watch", None):
            response = self.client.post("/api/conversations/guest/greenhouse-sample-1/approval",
                                        json={"approval_id": "a", "document_hash": "h", "approve": True})
        self.assertEqual(response.status_code, 503)

    def test_runs_unfinished_work_reassessments(self):
        """화면을 닫아 아무도 상태를 묻지 않은 재평가도 cron이 끝낸다."""
        self.client.post("/api/session")
        key = (self.client.cookies["proofit_session"], "guest")
        jobs = self.app.state.work_jobs
        jobs.start(key)
        self.assertEqual(jobs.pending(), [key])
        self.assertEqual(self.cron().status_code, 200)
        self.assertEqual((jobs.pending(), jobs.status(key).running), ([], False))


class EntrypointTest(unittest.TestCase):
    def test_vercel_needs_a_database(self):
        """서버리스 인스턴스는 요청마다 바뀔 수 있어 메모리 저장으로 띄우지 않는다."""
        from backend.app.api.live import create_live_app

        with patch.dict(os.environ, {"COOKIE_SECURE": "0"}, clear=False):
            os.environ.pop("DATABASE_URL", None)
            with self.assertRaisesRegex(RuntimeError, "DATABASE_URL"):
                create_live_app(serverless=True)

    @unittest.skipUnless(test_db.URL and test_db.LOCAL, "로컬 PostgreSQL 필요")
    def test_main_builds_the_serverless_app(self):
        from fastapi.testclient import TestClient

        test_db.setUpModule()
        self.addCleanup(test_db.tearDownModule)
        self.addCleanup(sys.modules.pop, "main", None)  # 다음 시험이 이 DB 주소로 만든 앱을 다시 쓰지 않게 한다
        agents = lambda profiles: replace(FAKE_AGENTS, experience=experience_agent(profiles),  # noqa: E731
                                          fit=reassessment_agent(profiles, {}))
        with patch.dict(os.environ, DATABASE_URL=test_db.URL, COOKIE_SECURE="0"), \
                patch("backend.app.api.live.live_agents", agents), \
                patch("backend.app.api.greenhouse.live_agents", agents):
            sys.modules.pop("main", None)
            main = importlib.import_module("main")
            routes = {r.path for r in main.app.routes}
            self.assertIn(CRON, routes)
            self.assertIn("/api/users/{user_id}/works/reassess", routes)
            self.assertTrue(main.app.state.work_jobs.resumable)
            # 시작 단계가 돌아야 승인 전 공고 확인이 붙는다. 끝나면 연결 풀을 닫는다
            with TestClient(main.app) as client:
                self.assertIsNotNone(main.app.state.watch)
                self.assertEqual(client.get("/api/health").status_code, 200)


if __name__ == "__main__":
    unittest.main()
