import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from fastapi import HTTPException
from fastapi.testclient import TestClient

from backend.app.agents.interview import TOTAL, InterviewError, InterviewInput, Prompt, Review, conduct, materials
from backend.app.api.live import create_live_app
from backend.app.services.profiles import Profile
from backend.app.tools.interview_company import official_domain, research
from contracts import Evidence, Posting


def posting():
    return Posting(posting_id="demo", company="예시 기업", position="검색 개발", version=2,
                   requirements=[], raw_text="검색 서비스 API 개발")


def item(key, kind, author, text):
    return Evidence(evidence_id=key, kind=kind, version="v", author_id=author, title=key, excerpt=text, location="source")


def profile():
    return Profile(confirmed_author_ids=["mine"], evidence=[
        item("code", "commit", "mine", "검색 API 구현"),
        item("team", "team_doc", "mine", "팀 비공개 내용"),
        item("other", "commit", "other", "타인의 성과"),
        item("unknown", "pr", None, "미확인 작성자"),
        item("portfolio", "portfolio", "self", "검색 대시보드"),
    ])


class InterviewTest(unittest.TestCase):
    def test_source_boundary(self):
        result = materials({"posting": posting()}, profile(), InterviewInput(version=2, resume="이력서 내용"))
        self.assertEqual(set(result), {"job", "portfolio", "work0", "resume"})
        self.assertIn("검색 API 구현", result["work0"][1])
        self.assertIn("진술", result["portfolio"][0])

    def test_complete_session(self):
        mine = profile()
        mine.evidence.append(item("trouble", "commit", "mine", "검색 타임아웃 오류 원인 분석"))
        history = []
        answers = ["지원 동기", "가치", "코드 리뷰", "검토", "커넥션 풀 조정", "오류 수정", "재현"]
        model = Mock()
        call = model.with_structured_output.return_value.invoke
        for i, (key, quote) in enumerate([
            ("company", "고객 중심"), ("last", "지원 동기"), ("work0", "검색 API 구현"), ("last", "코드 리뷰"),
            ("work1", "타임아웃 오류"), ("portfolio", "검색 대시보드"), ("last", "오류 수정"),
        ]):
            body = InterviewInput(version=2, history=history, resume="검색 프로젝트", company_notes="고객 중심")
            call.return_value = Prompt(question=f"질문 {chr(65+i)}?", source_id=key, quote=quote)
            result = conduct({"posting": posting()}, mine, body, model)
            self.assertEqual(result["follow_up"], i in {1, 3, 6})
            data = json.loads(call.call_args.args[0][1][1])
            self.assertEqual(data["history"], history)
            self.assertIn("검색 프로젝트", data["sources"]["resume"])
            self.assertEqual("last" in data["sources"], result["follow_up"])
            if i == 4:
                self.assertEqual(result["topic"], "시행착오와 막힌 문제 해결")
                self.assertEqual(data["allowed_sources"], ["work1"])
                self.assertIn("타임아웃 오류", data["sources"]["work1"][1])
            history.append({"question": result["question"], "answer": answers[i]})
        self.assertEqual(len(history), TOTAL)
        call.return_value = Review(strength="사례", improvement="검증", practice="연습", answer_quote="오류 수정")
        body = InterviewInput(version=2, history=history)
        self.assertEqual(conduct({"posting": posting()}, mine, body, model)["report"]["strength"], "사례")
        self.assertEqual(len(json.loads(call.call_args.args[0][1][1])["history"]), TOTAL)
        call.return_value.answer_quote = "없는 답변"
        with self.assertRaises(InterviewError):
            conduct({"posting": posting()}, mine, body, model)

    def test_trouble_question_falls_back_to_personal_sources(self):
        model = Mock()
        call = model.with_structured_output.return_value.invoke
        call.return_value = Prompt(question="가장 막혔던 점은?", source_id="work0", quote="검색 API 구현")
        body = InterviewInput(version=2, history=[{"question": "질문?", "answer": "답변"}] * 4)
        result = conduct({"posting": posting()}, profile(), body, model)
        self.assertFalse(result["follow_up"])
        data = json.loads(call.call_args.args[0][1][1])
        self.assertEqual(set(data["allowed_sources"]), {"portfolio", "work0"})

    def test_ungrounded_and_stale_replies_fail_closed(self):
        for quote, question in [("없는 자료", "구현 방법은?"), ("검색", "성과가 85%인가요?"), ("검색", "이유는?")]:
            model = Mock()
            model.with_structured_output.return_value.invoke.return_value = Prompt(
                question=question, source_id="last", quote=quote)
            body = InterviewInput(version=2, history=[{"question": "이유는?", "answer": "검색"}])
            with self.assertRaises(InterviewError):
                conduct({"posting": posting()}, profile(), body, model)

    def test_company_metric_is_not_personal(self):
        model = Mock()
        call = model.with_structured_output.return_value.invoke
        turn = {"question": "무엇을 했나요?", "answer": "검색 API를 구현했습니다."}
        for step, draft in [
            (0, Prompt(question="검색 성능을 37% 개선하셨나요?", source_id="company", quote="매출이 37% 성장")),
            (2, Prompt(question="검색 성능을 37% 개선하셨나요?", source_id="work0", quote="검색 API 구현")),
            (TOTAL, Review(strength="지원자가 검색 성능을 37% 개선했습니다.", improvement="사례", practice="설명",
                       answer_quote="검색 API를 구현했습니다.")),
        ]:
            with self.subTest(step=step):
                call.reset_mock()
                call.return_value = draft
                body = InterviewInput(version=2, company_notes="회사의 매출이 37% 성장", history=[turn] * step)
                with self.assertRaises(InterviewError):
                    conduct({"posting": posting()}, profile(), body, model)
                self.assertEqual(call.call_count, 2)

    def test_company_metric_in_answer_is_not_personal(self):
        model = Mock()
        call = model.with_structured_output.return_value.invoke
        said = "회사의 매출이 37% 성장했습니다."
        turn = {"question": "회사에서 무엇이 바뀌었나요?", "answer": said}
        for step, draft in [
            (1, Prompt(question="매출을 37% 성장시킨 본인의 기여는?", source_id="last", quote=said)),
            (TOTAL, Review(strength="지원자가 매출을 37% 성장시켰습니다.", improvement="사례", practice="설명",
                       answer_quote=said)),
        ]:
            with self.subTest(step=step):
                call.reset_mock()
                call.return_value = draft
                with self.assertRaises(InterviewError):
                    conduct({"posting": posting()}, profile(), InterviewInput(version=2, history=[turn] * step), model)
                self.assertEqual(call.call_count, 2)
        call.reset_mock()
        call.return_value = Prompt(question="매출 성장에서 본인이 맡은 일은 무엇인가요?", source_id="last", quote=said)
        result = conduct({"posting": posting()}, profile(), InterviewInput(version=2, history=[turn]), model)
        self.assertEqual(result["reference"]["quote"], said)

    def test_number_must_come_from_the_quote_and_not_another_sentence(self):
        model = Mock()
        call = model.with_structured_output.return_value.invoke
        body = InterviewInput(version=2, history=[{"question": "목표는?", "answer": "검색 API 구현. 팀 매출은 37% 성장"}])
        call.side_effect = [Prompt(question="37%를 어떻게 측정했나요?", source_id="last", quote="검색 API 구현"),
                            Prompt(question="API는 어떻게 구현했나요?", source_id="last", quote="검색 API 구현")]
        result = conduct({"posting": posting()}, profile(), body, model)
        self.assertEqual(result["question"], "API는 어떻게 구현했나요?")
        self.assertEqual(call.call_count, 2)

    def test_answer_metrics_whitespace_and_thousands(self):
        model = Mock()
        call = model.with_structured_output.return_value.invoke
        turn = {"question": "성과는?", "answer": "검색\n  요청 1,000건을 분석해 37% 개선했습니다."}
        quote = "검색 요청 1000건을 분석해 37% 개선했습니다."
        call.return_value = Prompt(question="1,000건에서 37%를 어떻게 측정했나요?", source_id="last", quote=quote)
        body = InterviewInput(version=2, history=[turn])
        self.assertTrue(conduct({"posting": posting()}, profile(), body, model)["follow_up"])
        body = InterviewInput(version=2, history=[turn] * TOTAL)
        call.return_value = Review(strength="1000건을 분석한 과정", improvement="37%의 기준", practice="설명",
                                   answer_quote=quote)
        self.assertEqual(conduct({"posting": posting()}, profile(), body, model)["report"]["answer_quote"], quote)

    def test_partial_numbers_are_not_quotes(self):
        from backend.app.agents.interview import quoted
        for source in ("137%", "3.37%", "-37%", "1,037%"):
            self.assertFalse(quoted("37%", source))
        self.assertFalse(quoted("37", "37%"))
        self.assertTrue(quoted("1000건", "1,000건"))

    def test_official_sources_only(self):
        self.assertEqual(official_domain("greenhouse-krafton-22", "malicious.example"), "krafton.com")
        self.assertEqual(official_domain("demo", "https://example.com/path?query"), "example.com")
        with self.assertRaises(ValueError):
            official_domain("demo", "https://user@example.com")
        client = Mock()
        citation = SimpleNamespace(type="url_citation", url="https://news.example.com/post")
        part = SimpleNamespace(type="output_text", text="기업의 방향", annotations=[citation])
        client.responses.create.return_value.output = [SimpleNamespace(type="message", content=[part])]
        self.assertEqual(research("example.com", client)["links"], [citation.url])
        self.assertFalse(client.responses.create.call_args.kwargs["store"])
        citation.url = "https://fakeexample.com/"
        self.assertFalse(research("example.com", client)["summary"])
        part.annotations = []
        self.assertFalse(research("example.com", client)["summary"])


class InterviewApiTest(unittest.TestCase):
    def test_session_version_validation_and_privacy(self):
        with patch.dict(os.environ, DATABASE_URL="", COOKIE_SECURE="0"):
            app = create_live_app()
        path = "/api/conversations/guest/demo/interview"
        with TestClient(app) as client, patch("backend.app.api.interview.conduct") as generate:
            self.assertEqual(client.post(path, json={"version": 2}).status_code, 401)
            client.post("/api/session")
            self.assertEqual(client.post(path, json={"version": 2}).status_code, 404)
            app.state.conversation_state = Mock(return_value={"posting": posting()})
            self.assertEqual(client.get(path + "/options").status_code, 200)
            self.assertEqual(client.post(path, json={"version": 1}).status_code, 409)
            invalid = client.post(path, json={"version": 2, "resume": "private", "history": [{}]})
            self.assertEqual(invalid.status_code, 422)
            self.assertNotIn("private", invalid.text)
            generate.assert_not_called()
            generate.return_value = {"question": "질문"}
            response = client.post(path, json={"version": 2})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers["cache-control"], "no-store")
            app.state.conversation_state.side_effect = [{"posting": posting()}, HTTPException(404)]
            self.assertEqual(client.post(path, json={"version": 2}).status_code, 404)
