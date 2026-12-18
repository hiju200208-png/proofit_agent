"""작업물 추가 경로(S08, S09). GitHub 링크와 붙여넣은 TIL을 본인 근거로 등록하고 보류 공고를 다시 본다.

live.create_live_app이 install로 붙인다. 쿠키 세션은 app.state.current_session으로 받는다.
- GitHub 요청은 잠금 밖에서 하고, 저장만 app.state.session_guard 안에서 한다.
  처리 중에 초기화된 세션에 근거가 다시 남지 않고, GitHub를 기다리는 동안 초기화를 막지 않는다
- 재평가는 등록 응답을 돌려준 뒤 뒤에서 돌린다. 실제 모델은 공고 하나에 몇 분 걸려서
  요청 안에서 돌리면 프록시가 끊고, 근거는 저장됐는데 화면에는 실패로 보인다(#58).
  화면은 GET works/reassess로 끝났는지 보고, 공고별 결과는 대화 조회로 본다

- POST /api/users/{user_id}/works/github/preview  링크의 작성자 목록. 이메일은 내보내지 않는다
- POST /api/users/{user_id}/works/github          고른 본인 작성자의 커밋만 근거로 넣는다
- POST /api/users/{user_id}/works/github/profile/preview  프로필의 본인 커밋이 있는 공개 저장소와 커밋 수(#116)
- POST /api/users/{user_id}/works/github/profile  고른 저장소에서 그 계정의 커밋만 근거로 넣는다. 처음 요청이 새 작업 감지를 등록한다
- POST /api/users/{user_id}/works/github/check    등록한 프로필에서 마지막 확인 이후 새 본인 커밋을 넣는다(#118)
- POST /api/users/{user_id}/works/til             붙여넣은 글을 본인 기록(til)으로 넣는다
- GET  /api/users/{user_id}/works/reassess        재평가가 도는 중인지, 끝났으면 공고별 결과
- POST /api/users/{user_id}/works/reassess        재평가가 실패했을 때 다시 돌린다
- GET  /api/users/{user_id}/works                 등록한 본인 근거. 팀원 커밋과 팀 자료는 넣지 않는다
- POST /api/users/{user_id}/works/portfolio       제출용 포트폴리오 한 편. 근거가 아니라서 재평가하지 않는다(#67)
- GET  /api/users/{user_id}/works/portfolio       지금 등록된 제출용 포트폴리오. 없으면 null

기본 서버는 메모리, Vercel은 PostgresJobs에 상태를 둔다.
"""
import logging
import threading
from dataclasses import dataclass, field
from typing import Annotated, Callable

from fastapi import BackgroundTasks, Depends, FastAPI
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from backend.app.services.github_watch import GitHubWatch, MemoryWatches
from backend.app.services.works import MAX_PENDING, MAX_PORTFOLIO, MAX_TIL, Added, Works
from backend.app.tools.github import GitHub, GitHubError
from contracts import AgentResponse, Evidence, EvidenceKind, hash_evidence

OWN = (EvidenceKind.COMMIT, EvidenceKind.TIL)  # 작업물 추가로 넣는 본인 근거의 종류
log = logging.getLogger(__name__)


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class LinkInput(_Input):
    url: str = Field(min_length=1, max_length=500)


class GitHubInput(LinkInput):
    author_ids: list[str] = Field(min_length=1, max_length=20)


class ProfileInput(LinkInput):
    repos: list[str] = Field(min_length=1, max_length=100)
    # 앞 응답의 pending을 그대로 보낸다. 있으면 커밋 목록을 다시 읽지 않는다. 처음 요청에는 보내지 않는다
    pending: list[Annotated[str, Field(max_length=250)]] | None = Field(default=None, max_length=MAX_PENDING)


class TilInput(_Input):
    title: str = Field(min_length=1, max_length=200)
    text: str = Field(min_length=1, max_length=MAX_TIL + 1000)  # 앞뒤 공백을 뺀 길이는 Works가 확인한다


class PortfolioInput(_Input):
    title: str = Field(min_length=1, max_length=200)
    text: str = Field(min_length=1, max_length=MAX_PORTFOLIO + 1000)


class PortfolioOut(BaseModel):
    changed: bool  # 같은 내용을 다시 붙여넣었으면 False
    portfolio: Evidence


class AuthorOut(BaseModel):
    author_id: str
    label: str
    commits: int


class PreviewOut(BaseModel):
    repo: str
    authors: list[AuthorOut]
    more: bool  # 오래된 커밋은 목록에 없다. 커밋 링크로 넣으라고 안내한다


class RepoOut(BaseModel):
    repo: str
    commits: int  # 최근 1년간 기본 브랜치에 남긴 본인 커밋 수(GitHub 기여 기록). 병합 커밋도 세지만 등록하지 않는다


class ProfileOut(BaseModel):
    login: str
    repos: list[RepoOut]  # 커밋이 많은 순. 계정에 연결되지 않은 이메일로 남긴 커밋은 세지 않는다


class AddedOut(BaseModel):
    evidence_ids: list[str]  # 이번에 새로 들어가거나 바뀐 근거
    left: int = 0  # 상한 때문에 넣지 못한 본인 커밋 수. 같은 링크를 다시 넣으면 이어서 들어간다
    reassessing: bool = False  # 새 근거로 보류 공고를 뒤에서 다시 보는 중이다. GET works/reassess로 끝났는지 본다


class ProfileAddedOut(AddedOut):
    # 아직 넣지 않은 커밋(저장소@SHA). 다음 요청에 그대로 보내면 커밋 목록을 다시 읽지 않는다.
    # 너무 많으면 null이고, 그때는 pending 없이 다시 보낸다
    pending: list[str] | None = None


class CheckOut(BaseModel):
    added: int  # 새로 넣은 본인 커밋 수. 0이면 새 작업이 없다
    left: int = 0  # 상한 때문에 다음 확인으로 넘긴 커밋 수
    running: bool = False  # 이미 확인이 돌고 있어 이번에는 하지 않았다
    reassessing: bool = False  # 새 근거로 저장한 공고를 다시 보는 중이다. GET works/reassess로 끝났는지 본다


class LinkOut(BaseModel):
    posting_id: str
    company: str = ""
    position: str = ""
    requirement_id: str
    requirement: str = ""
    status: str


class WorkOut(Evidence):
    """경험 카드(#87). Evidence 필드는 그대로 두고 증빙 상태와 연결 요건만 더한다."""

    proof: str  # verified(자료 확인: 본인 작성자 커밋) / stated(본인 진술: TIL)
    links: list[LinkOut] = []


class ReassessOut(BaseModel):
    running: bool = False
    failed: bool = False  # 마지막 재평가가 끝까지 돌지 못했다. POST works/reassess로 다시 돌린다
    results: dict[str, AgentResponse] = {}  # 마지막 재평가에서 다시 본 공고 ID별 응답


@dataclass
class _Job:
    running: bool = False
    again: bool = False  # 도는 중에 근거가 더 들어왔다. 끝나면 한 번 더 돈다
    failed: bool = False
    results: dict[str, AgentResponse] = field(default_factory=dict)


class _Jobs:
    """세션·사용자마다 재평가를 하나만 돌린다. 도는 중에 다시 요청하면 끝난 뒤 지금 근거로 한 번 더 돈다."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._jobs: dict[tuple[str, str], _Job] = {}

    def start(self, key: tuple[str, str]) -> bool:
        """새로 돌려야 하면 True. 이미 돌고 있으면 한 번 더 돌라고 표시만 한다."""
        with self._lock:
            job = self._jobs.setdefault(key, _Job())
            if job.running:
                job.again = True
                return False
            self._jobs[key] = _Job(running=True)
            return True

    def run(self, key: tuple[str, str], once: Callable[[], dict[str, AgentResponse]]) -> None:
        while True:
            try:
                results, failed = once(), False
            except Exception as error:  # 뒤에서 돌아서 요청으로 돌려줄 곳이 없다. 상태로 알리고 재시도하게 한다
                log.warning("작업물 재평가 실패 (%s)", type(error).__name__)
                results, failed = {}, True
            with self._lock:
                job = self._jobs[key]
                job.results.update(results)
                job.failed = failed
                if job.again and not failed:
                    job.again = False
                    continue
                job.running = job.again = False
                return

    def status(self, key: tuple[str, str]) -> ReassessOut:
        with self._lock:
            job = self._jobs.get(key, _Job())
            return ReassessOut(running=job.running, failed=job.failed, results=dict(job.results))


def _rejected(error: Exception) -> JSONResponse:
    return JSONResponse(status_code=422, content={"detail": str(error)})


def install(app: FastAPI, github: GitHub, jobs=None) -> None:
    works = Works(app.state.profiles, github)
    # 배포는 DB 저장소를 미리 app.state.github_watches에 둔다. 없으면 메모리
    watches = getattr(app.state, "github_watches", None) or MemoryWatches()
    app.state.github_watches = watches
    watch = GitHubWatch(watches, app.state.profiles, works, github, guard=app.state.session_guard)
    app.state.github_watch = watch
    jobs = jobs or _Jobs()
    app.state.work_jobs = jobs
    Session = Annotated[str, Depends(app.state.current_session)]

    def once(session_id: str, user_id: str) -> dict[str, AgentResponse]:
        # 지금 근거 전체로 묻는다. 지금 근거로 이미 처리한 공고는 SavedPostings가 건너뛰고,
        # 사건 ID가 근거 해시로 정해져서 같은 근거로 두 번 처리되지 않는다
        profile = app.state.profiles.get(session_id, user_id)
        mine = [e.evidence_id for e in profile.evidence if e.kind in OWN]
        return app.state.reassess(session_id, user_id, works, Added(mine, hash_evidence(profile.evidence)))

    def run_job(key):
        jobs.run(key, lambda: once(*key))

    app.state.run_work_job = run_job

    def schedule(tasks: BackgroundTasks, session_id: str, user_id: str) -> None:
        key = (session_id, user_id)
        if jobs.start(key):
            tasks.add_task(run_job, key)

    def added_out(tasks: BackgroundTasks, session_id: str, user_id: str, added: Added) -> AddedOut:
        if getattr(jobs, "resumable", False):
            # 저장 트랜잭션에서 이미 예약했다. 응답 유실 뒤 동일 입력을 보내도 남은 작업을 확인한다.
            key = (session_id, user_id)
            pending = bool(added.evidence_ids) or jobs.status(key).running
            if pending:
                tasks.add_task(run_job, key)
            return AddedOut(evidence_ids=added.evidence_ids, left=added.left, reassessing=pending)
        if added.evidence_ids:
            schedule(tasks, session_id, user_id)
        return AddedOut(evidence_ids=added.evidence_ids, left=added.left, reassessing=bool(added.evidence_ids))

    @app.post("/api/users/{user_id}/works/github/preview")
    def preview(session_id: Session, user_id: str, body: LinkInput) -> PreviewOut:
        try:
            found = works.preview(body.url)
        except GitHubError as error:
            return _rejected(error)
        return PreviewOut(repo=found.repo, more=found.more, authors=[
            AuthorOut(author_id=a.author_id, label=a.label, commits=a.commits) for a in found.authors])

    @app.post("/api/users/{user_id}/works/github")
    def add_github(session_id: Session, user_id: str, body: GitHubInput, tasks: BackgroundTasks) -> AddedOut:
        try:
            fetched = works.fetch_github(session_id, user_id, body.url, body.author_ids)
        except GitHubError as error:
            return _rejected(error)
        with app.state.session_guard(session_id, user_id):
            added = works.save(session_id, user_id, fetched)
        return added_out(tasks, session_id, user_id, added)

    @app.post("/api/users/{user_id}/works/github/profile/preview")
    def preview_profile(session_id: Session, user_id: str, body: LinkInput) -> ProfileOut:
        try:
            found = works.preview_profile(body.url)
        except GitHubError as error:
            return _rejected(error)
        return ProfileOut(login=found.login, repos=[RepoOut(repo=r.repo, commits=r.commits) for r in found.repos])

    @app.post("/api/users/{user_id}/works/github/profile")
    def add_profile(session_id: Session, user_id: str, body: ProfileInput, tasks: BackgroundTasks) -> ProfileAddedOut:
        try:
            fetched = works.fetch_profile(session_id, user_id, body.url, body.repos, body.pending)
        except GitHubError as error:
            return _rejected(error)
        with app.state.session_guard(session_id, user_id):
            added = works.save(session_id, user_id, fetched)
        out = ProfileAddedOut(**added_out(tasks, session_id, user_id, added).model_dump(), pending=fetched.pending)
        if body.pending is None and fetched.profile:
            # 이어 넣는 요청이 아닌 첫 요청에서만 등록한다. 실패를 숨기면 바꾼 저장소 선택이 조용히 버려진다(#131 리뷰).
            # 넣은 근거와 재평가 예약은 그대로 두고 알린다. 같은 프로필을 다시 넣으면 저장한 커밋은 건너뛰고 등록만 다시 한다
            try:
                watch.register(session_id, user_id, fetched.profile, fetched.chosen or [])
            except GitHubError as error:
                log.warning("새 작업 감지 등록 실패 (%s)", type(error).__name__)
                return _rejected(error)
        return out

    @app.post("/api/users/{user_id}/works/github/check")
    def check_github(session_id: Session, user_id: str, tasks: BackgroundTasks) -> CheckOut:
        # 채팅의 "새 작업 확인하기"와 정기 확인이 같은 함수를 부른다. 같은 사용자의 확인은 한 번에 하나만 돈다
        try:
            checked = watch.check(session_id, user_id)
        except GitHubError as error:
            return _rejected(error)
        reassessing = bool(checked.result) and added_out(tasks, session_id, user_id, checked.result).reassessing
        return CheckOut(added=len(checked.added), left=checked.left, running=checked.running, reassessing=reassessing)

    @app.post("/api/users/{user_id}/works/til")
    def add_til(session_id: Session, user_id: str, body: TilInput, tasks: BackgroundTasks) -> AddedOut:
        try:
            with app.state.session_guard(session_id, user_id):
                added = works.add_til(session_id, user_id, body.title, body.text)
        except ValueError as error:
            return _rejected(error)
        return added_out(tasks, session_id, user_id, added)

    @app.get("/api/users/{user_id}/works/reassess")
    def reassess_status(session_id: Session, user_id: str) -> ReassessOut:
        key = (session_id, user_id)
        status = jobs.status(key)
        if status.running and getattr(jobs, "resumable", False):
            # 서버리스는 응답 뒤 BackgroundTasks가 끝까지 돈다는 보장이 없다. 화면이 상태를 물을 때 남은 재평가를
            # 이어서 돌린다. 다른 요청이 이미 돌리고 있으면 잠금을 얻지 못해 바로 지금 상태를 돌려준다
            run_job(key)
            status = jobs.status(key)
        return status

    @app.post("/api/users/{user_id}/works/reassess", status_code=202)
    def retry(session_id: Session, user_id: str, tasks: BackgroundTasks) -> ReassessOut:
        # 같은 작업물을 다시 넣으면 새 근거가 없어 재평가가 일어나지 않는다. 그래서 지금 근거 전체로 다시 돌린다
        schedule(tasks, session_id, user_id)
        return jobs.status((session_id, user_id))

    @app.post("/api/users/{user_id}/works/portfolio")
    def add_portfolio(session_id: Session, user_id: str, body: PortfolioInput) -> PortfolioOut:
        try:
            with app.state.session_guard(session_id, user_id):
                changed = works.add_portfolio(session_id, user_id, body.title, body.text)
                saved = works.portfolio(session_id, user_id)  # 잠금 안에서 읽어 초기화와 엇갈리지 않게 한다
        except ValueError as error:
            return _rejected(error)
        return PortfolioOut(changed=changed, portfolio=saved)

    @app.get("/api/users/{user_id}/works/portfolio")
    def portfolio(session_id: Session, user_id: str) -> Evidence | None:
        return works.portfolio(session_id, user_id)

    @app.get("/api/users/{user_id}/works")
    def listed(session_id: Session, user_id: str) -> list[WorkOut]:
        profile = app.state.profiles.get(session_id, user_id)
        mine = set(profile.confirmed_author_ids)
        found = getattr(app.state, "evidence_links", None)
        try:
            links = found(session_id, user_id) if found else {}
        except Exception as error:  # 연결 정보가 없어도 카드 목록은 보여준다
            log.warning("경험 카드 연결 조회 실패 (%s)", type(error).__name__)
            links = {}
        out, seen = [], set()
        for e in profile.evidence:
            # S09: 팀원 커밋과 작성자를 확인하지 못한 근거는 카드가 아니다. S08: 같은 근거는 한 장만
            if e.kind not in OWN or e.author_id is None or e.author_id not in mine or e.evidence_id in seen:
                continue
            seen.add(e.evidence_id)
            unique = list({(l["posting_id"], l["requirement_id"]): l for l in links.get(e.evidence_id, [])}.values())
            out.append(WorkOut(**e.model_dump(), proof="verified" if e.kind == EvidenceKind.COMMIT else "stated",
                               links=unique))
        return out
