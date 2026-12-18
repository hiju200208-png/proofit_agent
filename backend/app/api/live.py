"""실제 공고 입력 서버. uvicorn --factory backend.app.api.live:create_live_app

공고 등록·정정은 PUT /api/users/{user_id}/postings/{posting_id}로 보낸다.
최초 expected_version은 0이다. 대화 조회, 승인과 초기화는 기존 API를 쓴다.

작업물 경로(/api/users/{user_id}/works...)는 backend/app/api/works.py가 붙인다(#63).
등록은 app.state.session_guard 안에서 하고, 등록 직후 아래 함수로 보류 공고를 다시 본다.
    results = app.state.reassess(session_id, user_id, works, added)
results는 공고 ID별 AgentResponse다. 새 작업물이 없으면 빈 사전이다.
"""
import json
import os
from contextlib import asynccontextmanager, contextmanager
from typing import TYPE_CHECKING, Annotated

from fastapi import Depends, FastAPI, HTTPException
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints

from backend.app import db
from backend.app.agents.base import Agents
from backend.app.agents.experience import experience_agent
from backend.app.agents.fit_search import check_model_config
from backend.app.agents.strategy import strategy_agent
from backend.app.api import _Serial, create_app
from backend.app.api import chat as chat_routes
from backend.app.api import works as work_routes
from backend.app.graph.orchestrator import Orchestrator, memory_checkpointer
from backend.app.graph.reassessment import fit_agent
from backend.app.services.outbox import MemoryOutbox, PostgresOutbox
from backend.app.services.postings import SavedPostings
from backend.app.services.profiles import MemoryProfiles, PostgresProfiles, Profiles
from backend.app.services.sessions import MemorySessions, PostgresSessions
from backend.app.tools.github import GitHub
from backend.app.api.resume import install as install_resume_review
from contracts import AgentResponse, AgentState, Event, EvidenceKind, Posting

if TYPE_CHECKING:
    from backend.app.services.works import Added, Works

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class PostingInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    company: Text
    position: Text
    raw_text: str = Field(pattern=r"\S")
    deadline: AwareDatetime | None = None
    expected_version: int = Field(ge=0, strict=True)


def live_agents(profiles: Profiles) -> Agents:
    def saved(state: AgentState) -> AgentState:
        # 새 공고는 SavedPostings가 이 자리에 원문 추출기를 주입한다.
        previous = state.get("previous_posting")
        if not previous or previous.version != state["event"].posting_version:
            raise LookupError("저장된 공고 버전을 찾을 수 없어요.")
        return {"posting": previous, "changed_requirement_ids": []}

    def portfolio_text(event: Event) -> str:
        # 문장 선택은 적합도 판단과 준비 상태를 함께 볼 수 있는 지원 전략 단계에서 한다.
        items = profiles.get(event.session_id, event.user_id).evidence
        return next((item.excerpt for item in reversed(items) if item.kind == EvidenceKind.PORTFOLIO), "")

    return Agents(posting=saved, experience=experience_agent(profiles), fit=fit_agent(profiles),
                  strategy=strategy_agent(portfolio_text))


class _Conversation(Orchestrator):
    """실제 서버에서 사건은 SavedPostings만 만든다. 브라우저는 원문과 작업물을 보낸다."""

    def handle(self, event: Event) -> AgentResponse:
        raise HTTPException(422, "공고 또는 작업물 등록 API를 사용해 주세요.")


def create_live_app(*, serverless=False) -> FastAPI:
    check_model_config()  # LLM_PROVIDER 오타나 hybrid 키 누락은 서버를 띄우기 전에 알린다
    url = os.environ.get("DATABASE_URL")
    if serverless and not url:
        # 서버리스 인스턴스는 요청마다 바뀔 수 있어 메모리에 세션과 재평가 상태를 둘 수 없다
        raise RuntimeError("Vercel에는 DATABASE_URL이 필요합니다.")
    locks = None
    lifespan = None
    if url:
        connections = db.pool(url, max_size=5)
        locks = db.pool(url, max_size=5)
        try:
            saver = db.checkpointer(connections)
        except Exception:
            locks.close()
            connections.close()
            raise
        profiles = PostgresProfiles(connections)
        outbox = PostgresOutbox(connections)
        sessions = PostgresSessions(connections, locks)

        @asynccontextmanager
        async def lifespan(app: FastAPI):
            try:
                yield
            finally:
                locks.close()
                connections.close()
    else:
        saver = memory_checkpointer()
        profiles, outbox = MemoryProfiles(), MemoryOutbox()
        sessions = MemorySessions(outbox, profiles, saver)

    agents = live_agents(profiles)
    inner = _Conversation(agents, outbox, saver)
    conversations = (db.LockedOrchestrator(inner, locks, check_session=True) if locks
                     else _Serial(inner, sessions))
    app = create_app(conversations, outbox, sessions, secure_cookie=os.getenv("COOKIE_SECURE") != "0",
                     lifespan=lifespan)
    postings = SavedPostings(agents, profiles, outbox, saver, sessions, locks=locks)

    current = app.state.current_session

    def reassess(session_id: str, user_id: str, works: "Works", added: "Added") -> dict[str, AgentResponse]:
        """A의 작업물 API에서 등록 직후 호출한다. 재시도에는 같은 Added를 전달한다."""
        if not sessions.valid(session_id):
            raise db.SessionGone()
        try:
            # Greenhouse 서버(greenhouse.create_app)가 판단 변화 알림을 연결한다(#111)
            return postings.reassess(session_id, user_id, works, added, before_event=jobs.remember if jobs else None,
                                     after_event=getattr(app.state, "on_reassessed", None))
        except PermissionError:
            raise db.SessionGone() from None

    @contextmanager
    def session_guard(session_id: str, user_id: str):
        """근거를 쓰는 동안 세션 초기화를 기다리게 하고, 잠금을 쥔 뒤 세션이 아직 있는지 본다."""
        if locks:
            with db._locked(locks, session_id, json.dumps(["works", session_id, user_id]), check_session=True):
                yield
        else:
            with sessions.lock:
                if not sessions.valid(session_id):
                    raise db.SessionGone()
                yield

    # 작업물 라우터도 같은 쿠키 의존성과 근거 저장소를 사용한다.
    app.state.profiles = profiles
    app.state.reassess = reassess
    app.state.session_guard = session_guard

    def evidence_links(session_id: str, user_id: str) -> dict[str, list[dict]]:
        """경험 카드(#87)의 연결 공고·요건. 저장한 공고에서 마지막으로 평가한 요건 중 이 근거를 찾은 요건(확인·부분·본인 진술)을 모은다.

        요건이 그대로라 판단을 건너뛴 정정은 이전 연결을 유지하고, 요건이 바뀌면 새 평가로 바뀐다(reassess).

        ACTION에 인용된 요건만이 아니라 HOLD 판단이나 우대 요건에서 찾은 근거도 포함한다. 공고마다 대화 상태를 한 번씩 읽는다."""
        links: dict[str, list[dict]] = {}
        for posting in postings.list(session_id, user_id):
            state = conversations.state(session_id, user_id, posting.posting_id) or {}
            texts = {r.requirement_id: r.text for r in (state.get("posting") or posting).requirements}
            for match in state.get("matches") or []:
                for evidence_id in match.evidence_ids:
                    links.setdefault(evidence_id, []).append({
                        "posting_id": posting.posting_id, "company": posting.company, "position": posting.position,
                        "requirement_id": match.requirement_id,
                        "requirement": texts.get(match.requirement_id, ""), "status": match.status})
        return links

    app.state.evidence_links = evidence_links
    # 토큰은 GitHub 요청 한도를 늘리는 데만 쓴다. 없으면 서버 전체가 시간당 60회를 나눠 쓴다
    jobs = None
    if serverless:
        from backend.app.api.work_jobs import PostgresJobs

        # 응답 뒤 인스턴스가 멈출 수 있어 재평가 상태를 DB에 둔다. 실행 잠금은 풀 밖의 연결로 쥔다
        jobs = PostgresJobs(connections, url, postings.recover_results)
        profiles.on_work = lambda key, conn: jobs.start(key, conn)
    if url:
        from backend.app.services.github_watch import PostgresWatches

        app.state.github_watches = PostgresWatches(connections, locks)  # 등록한 프로필의 새 작업 감지(#118)
    work_routes.install(app, GitHub(os.getenv("GITHUB_TOKEN") or None), jobs)
    if serverless:
        from backend.app.api import github_watch as github_watch_routes

        github_watch_routes.install(app, url)
    chat_routes.install(app, current)
    Session = Annotated[str, Depends(current)]

    @app.get("/api/users/{user_id}/postings")
    def saved(session_id: Session, user_id: str) -> list[Posting]:
        try:
            return postings.list(session_id, user_id)
        except PermissionError:
            raise db.SessionGone() from None

    @app.put("/api/users/{user_id}/postings/{posting_id}")
    def receive(session_id: Session, user_id: str, posting_id: str, body: PostingInput) -> AgentResponse | None:
        try:
            return postings.receive_text(session_id, user_id, posting_id=posting_id, **body.model_dump())
        except PermissionError:
            raise db.SessionGone() from None
        except ValueError as error:
            if str(error) == "공고가 변경됐어요. 최신 버전을 확인해 주세요.":
                raise HTTPException(409, str(error)) from None
            raise

    install_resume_review(app)
    return app
