"""화면이 부르는 FastAPI 서버.

    uvicorn --factory backend.app.api:create_app_from_env

DATABASE_URL이 있으면 Supabase PostgreSQL에 상태를 저장하고, 없으면 메모리에 둔다(서버를 끄면 사라짐).
세션 ID는 서버가 발급해 HttpOnly 쿠키로만 주고 받는다. 화면이 본문으로 session_id를 보내면 거절한다.
다른 세션의 대화는 없는 것처럼 404이고, 모의 지원함은 이 세션의 것만 보인다.

에이전트는 agents 인자로 주입한다. 기본은 가짜 에이전트라서 실제 실행 결과가 아니다.
"""
import os
from collections.abc import Callable
from contextlib import asynccontextmanager, contextmanager
from typing import Annotated, Optional

from fastapi import Body, Depends, FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from psycopg_pool import PoolTimeout
from pydantic import BaseModel, ValidationError

from backend.app.services.coverage import coverage
from backend.app.agents.base import Agents
from backend.app.agents.experience import StaleEvidence
from backend.app.agents.fake import FAKE_AGENTS
from backend.app.api import auth
from backend.app.db import ConversationBusy, SessionGone
from backend.app.graph.orchestrator import ApprovalError, GraphState, Orchestrator, memory_checkpointer
from backend.app.services.outbox import MemoryOutbox, Submission
from backend.app.services.profiles import MemoryProfiles, Profiles
from backend.app.services.sessions import MemorySessions, Sessions
from contracts import AgentResponse, Approval, ApprovalRequest, Event, Posting, PrepPack

COOKIE = "proofit_session"


class Conversation(BaseModel):
    """대화 하나의 현재 모습. 화면이 대비 팩과 승인 버튼을 그리는 데 쓴다."""

    response: Optional[AgentResponse] = None  # 마지막으로 끝까지 처리한 사건의 응답
    posting: Optional[Posting] = None
    pack: Optional[PrepPack] = None
    approval: Optional[Approval] = None
    coverage: Optional[dict[str, int]] = None


class SessionStarted(BaseModel):
    new: bool  # False면 쿠키의 세션을 그대로 쓴다


class _Serial:
    """메모리 저장소용. 요청과 초기화를 세션 저장소의 lock 하나로 차례로 처리한다.

    lock을 쥔 뒤 세션이 아직 유효한지 다시 본다. 초기화를 기다린 요청이 지운 세션에 대화를 다시 쓰지 않게 한다.
    PostgreSQL에서는 db.LockedOrchestrator(check_session=True)가 대화별로 나눠 같은 일을 한다.
    """

    def __init__(self, orchestrator: Orchestrator, sessions: MemorySessions) -> None:
        self._inner, self._sessions = orchestrator, sessions

    @contextmanager
    def _turn(self, session_id: str):
        with self._sessions.lock:
            if not self._sessions.valid(session_id):
                raise SessionGone("세션이 초기화됐거나 끝났어요.")
            yield

    def handle(self, event: Event) -> AgentResponse:
        with self._turn(event.session_id):
            return self._inner.handle(event)

    def answer(self, session_id: str, user_id: str, posting_id: str, request: ApprovalRequest) -> Approval:
        with self._turn(session_id):
            return self._inner.answer(session_id, user_id, posting_id, request)

    def state(self, session_id: str, user_id: str, posting_id: str) -> GraphState | None:
        return self._inner.state(session_id, user_id, posting_id)


def _detail(status: int, message: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"detail": message})


def create_app(orchestrator, outbox, sessions: Sessions, *, secure_cookie: bool = True, lifespan=None) -> FastAPI:
    """orchestrator는 handle·answer·state를, outbox는 list(session_id)를 가진다.

    secure_cookie는 HTTPS에서만 쿠키를 보내게 한다. 로컬 http에서만 끈다.
    """
    app = FastAPI(title="PROOFIT", lifespan=lifespan)

    @app.exception_handler(ConversationBusy)
    def busy(request: Request, error: ConversationBusy) -> JSONResponse:
        return _detail(409, str(error))

    @app.exception_handler(SessionGone)
    def gone(request: Request, error: SessionGone) -> JSONResponse:
        return _detail(401, "세션이 없거나 끝났어요. 새로 시작해 주세요.")

    @app.exception_handler(StaleEvidence)
    def stale(request: Request, error: StaleEvidence) -> JSONResponse:
        return _detail(409, "등록한 근거가 바뀌었어요. 화면을 새로 고친 뒤 다시 보내 주세요.")

    @app.exception_handler(PoolTimeout)
    def crowded(request: Request, error: PoolTimeout) -> JSONResponse:
        return _detail(503, "요청이 많아요. 잠시 후 다시 시도해 주세요.")

    resolve = auth.install(app, sessions, secure_cookie, COOKIE)
    app.state.resolve_session = resolve

    def current_session(request: Request) -> str:
        proofit_session = resolve(request)
        if not proofit_session or not sessions.valid(proofit_session):
            raise HTTPException(401, "세션이 없거나 끝났어요. 새로 시작해 주세요.")
        return proofit_session

    Session = Annotated[str, Depends(current_session)]
    app.state.current_session = current_session

    @app.get("/api/health")
    def health() -> dict:
        return {"ok": True}

    @app.post("/api/session")
    def start(request: Request, response: Response) -> SessionStarted:
        """게스트 세션 발급. 유효한 쿠키가 있으면 그 세션을 그대로 쓴다."""
        proofit_session = resolve(request)
        if proofit_session and sessions.valid(proofit_session):
            return SessionStarted(new=False)
        response.set_cookie(COOKIE, sessions.create(), max_age=int(sessions.ttl.total_seconds()), httponly=True,
                            secure=secure_cookie, samesite="lax", path="/")
        return SessionStarted(new=True)

    @app.delete("/api/session", status_code=204)
    def reset(request: Request, response: Response) -> None:
        """게스트 초기화. 처리 중인 요청이 끝나기를 기다린 뒤 이 세션의 기록을 모두 지우고 쿠키를 없앤다."""
        proofit_session = resolve(request)
        if request.state.member:
            raise HTTPException(409, "게스트 기록은 로그아웃 후 초기화해 주세요.")
        if proofit_session:
            sessions.delete(proofit_session)
        response.delete_cookie(COOKIE, httponly=True, secure=secure_cookie, samesite="lax", path="/")

    @app.post("/api/events")
    def handle(session_id: Session, body: Annotated[dict, Body()]) -> AgentResponse:
        """사건 처리. 본문은 Event에서 session_id를 뺀 모양이다."""
        if "session_id" in body:
            raise HTTPException(422, "session_id는 보내지 않아요. 서버가 쿠키로 정해요.")
        try:
            event = Event.model_validate({**body, "session_id": session_id})
        except ValidationError as error:
            # 입력을 빼야 쿠키에서 넣은 session_id가 422 본문으로 돌아가지 않는다.
            raise RequestValidationError(
                error.errors(include_url=False, include_context=False, include_input=False)) from None
        return orchestrator.handle(event)

    def conversation_state(session_id: str, user_id: str, posting_id: str) -> GraphState:
        state = orchestrator.state(session_id, user_id, posting_id)
        if state is None:
            raise HTTPException(404, "대화를 찾을 수 없어요.")
        return state

    app.state.conversation_state = conversation_state

    @app.get("/api/conversations/{user_id}/{posting_id}")
    def conversation(session_id: Session, user_id: str, posting_id: str) -> Conversation:
        state = conversation_state(session_id, user_id, posting_id)
        return Conversation(response=state.get("response"), posting=state.get("posting"), pack=state.get("pack"),
                            approval=state.get("approval"), coverage=coverage(state) or None)

    @app.post("/api/conversations/{user_id}/{posting_id}/approval")
    def answer(session_id: Session, user_id: str, posting_id: str, request: ApprovalRequest) -> Approval:
        """승인 또는 거절. 이미 끝난 승인을 다시 누르면 현재 상태를 돌려주고 모의 지원함은 늘지 않는다."""
        conversation_state(session_id, user_id, posting_id)
        try:
            return orchestrator.answer(session_id, user_id, posting_id, request)
        except ApprovalError as error:
            raise HTTPException(409, str(error)) from None

    @app.get("/api/outbox")
    def submissions(session_id: Session) -> list[Submission]:
        return outbox.list(session_id)

    return app


def create_app_from_env(agents: Callable[[Profiles], Agents] = lambda profiles: FAKE_AGENTS) -> FastAPI:
    """환경변수로 저장소를 고른다. agents는 근거 저장소를 받아 에이전트 묶음을 돌려준다.

    DATABASE_URL: 있으면 PostgreSQL(작업용 연결 5개, 잠금용 연결 5개). 없으면 메모리
    COOKIE_SECURE: 0이면 http에서도 쿠키를 보낸다. 로컬 개발용이고 배포에서는 켜 둔다
    """
    secure = os.environ.get("COOKIE_SECURE", "1") != "0"
    url = os.environ.get("DATABASE_URL")
    if not url:
        outbox, profiles, saver = MemoryOutbox(), MemoryProfiles(), memory_checkpointer()
        sessions = MemorySessions(outbox, profiles, saver)
        return create_app(_Serial(Orchestrator(agents(profiles), outbox, saver), sessions), outbox, sessions,
                          secure_cookie=secure)

    from backend.app import db
    from backend.app.services.outbox import PostgresOutbox
    from backend.app.services.profiles import PostgresProfiles
    from backend.app.services.sessions import PostgresSessions

    # 잠금용 연결 하나가 요청 하나다. 같은 대화를 기다리는 요청도 쥐고 있어 동시 처리 상한이 된다
    connections, locks = db.pool(url, max_size=5), db.pool(url, max_size=5)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        yield
        locks.close()
        connections.close()

    outbox = PostgresOutbox(connections)
    inner = Orchestrator(agents(PostgresProfiles(connections)), outbox, db.checkpointer(connections))
    return create_app(db.LockedOrchestrator(inner, locks, check_session=True), outbox, PostgresSessions(connections, locks),
                      secure_cookie=secure, lifespan=lifespan)
