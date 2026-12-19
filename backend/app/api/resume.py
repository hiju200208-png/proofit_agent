"""로그인/게스트 세션에서 이력서와 공고를 받아 저장 없이 비교한다.

저장 공고 상세에서는 이력서만 받고, 공고 원문은 이 세션의 대화 상태에서 읽는다(#113).
수정안마다 그 공고 문구가 담긴 요건과 적합도 검증이 이미 찾은 본인 근거를 붙인다. 새로 판단하지 않는다.
"""
import re
from typing import Annotated, Optional

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from openai import OpenAIError
from pydantic import BaseModel, ConfigDict, StringConstraints, ValidationError
from starlette.concurrency import run_in_threadpool

from backend.app.agents.resume_review import MAX_DOCUMENT, ResumeEdit, ResumeReview, ResumeReviewError, review_resume
from contracts import Evidence, EvidenceKind, MatchStatus, Posting, RequirementLevel, RequirementMatch

Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_DOCUMENT)]
# JSON escapes can encode one non-BMP character as two six-byte escapes.
MAX_REQUEST_BYTES = 2 * MAX_DOCUMENT * 12 + 512
NO_STORE = {"Cache-Control": "no-store"}
# 근거로 보여 줄 수 있는 판정. 자료에서 확인하지 못한 요건(unverified)의 근거는 보여 주지 않는다
SUPPORTED = {MatchStatus.CONFIRMED, MatchStatus.PARTIAL, MatchStatus.SELF_REPORTED}
# 팀 문서와 제출용 포트폴리오는 본인 성과의 근거가 아니다(S09, contracts EvidenceKind)
OWN_KINDS = {EvidenceKind.COMMIT, EvidenceKind.PR, EvidenceKind.TIL}
ADD_WORK = "이 요건을 보여 줄 본인 커밋·PR·TIL을 작업물에 추가하면 근거로 연결돼요."
NO_REQUIREMENT = "이 공고 문구와 이어진 판단 요건을 찾지 못했어요. 관련 작업물을 추가하면 다음 평가에서 연결돼요."


class ResumeInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    resume: Text
    posting: Text


class SavedPostingInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    resume: Text


class SupportRequirement(BaseModel):
    requirement_id: str
    text: str
    level: RequirementLevel
    status: Optional[MatchStatus]  # 아직 평가하지 않은 요건이면 None


class SupportEvidence(BaseModel):
    evidence_id: str
    kind: EvidenceKind
    title: str
    location: str
    url: Optional[str]
    excerpt: str


class EditSupport(BaseModel):
    """수정안 하나를 뒷받침하는 공고 요건과 본인 근거. 근거가 없으면 무엇을 채울지 안내한다."""

    requirements: list[SupportRequirement]
    evidence: list[SupportEvidence]
    add_work: Optional[str]  # 근거가 없을 때만
    metric_to_confirm: Optional[str]  # 근거가 없을 때만. 수정안의 metric_to_confirm을 그대로 쓴다


class PostingResumeReview(ResumeReview):
    posting_id: str
    posting_version: int
    support: list[EditSupport]  # edits와 같은 순서


def _plain(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().casefold()


def _within(part: str, whole: str) -> bool:
    """낱말 경계에서 시작하고 끝나는 포함만 센다. "SQL"이 "NoSQL"에, "Java"가 "JavaScript"에 걸리지 않게 한다."""
    # 한국어 조사("SQL을")는 붙어도 되므로 앞뒤의 로마자·숫자만 막는다
    return re.search(r"(?<![a-z0-9])" + re.escape(part) + r"(?![a-z0-9])", whole) is not None


def _requirements_for(quote: str, posting: Posting) -> list:
    """공고 인용과 겹치는 요건. 요건 문장이 인용을 담거나 인용이 요건 문장을 담으면 같은 요건으로 본다."""
    target = _plain(quote)
    return [r for r in posting.requirements if (text := _plain(r.text)) and (_within(target, text) or _within(text, target))]


def support_for(edit: ResumeEdit, posting: Posting, matches: list[RequirementMatch],
                evidence: list[Evidence], mine: set[str]) -> EditSupport:
    """mine은 지금 확인된 본인 작성자 id. 저장된 판정이 오래됐어도 팀원 작업을 본인 근거로 보이지 않는다(S09)."""
    by_requirement = {m.requirement_id: m for m in matches}
    by_id = {e.evidence_id: e for e in evidence}
    requirements, found = [], {}
    for requirement in _requirements_for(edit.posting_quote, posting):
        match = by_requirement.get(requirement.requirement_id)
        requirements.append(SupportRequirement(requirement_id=requirement.requirement_id, text=requirement.text,
                                                level=requirement.level, status=match.status if match else None))
        if match is None or match.status not in SUPPORTED:
            continue
        for evidence_id in match.evidence_ids:
            item = by_id.get(evidence_id)
            # 상태에 없는 id는 지어낸 근거일 수 있어 버린다
            if item is not None and item.kind in OWN_KINDS and item.author_id is not None and item.author_id in mine:
                found.setdefault(evidence_id, SupportEvidence(
                    evidence_id=item.evidence_id, kind=item.kind, title=item.title, location=item.location,
                    url=item.url, excerpt=item.excerpt))
    if found:
        return EditSupport(requirements=requirements, evidence=list(found.values()), add_work=None,
                           metric_to_confirm=None)
    return EditSupport(requirements=requirements, evidence=[], add_work=ADD_WORK if requirements else NO_REQUIREMENT,
                       metric_to_confirm=edit.metric_to_confirm)


async def _body(request: Request, model, message: str, limit: int):
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > limit:
            raise HTTPException(413, "이력서나 공고가 너무 길어요.", headers=NO_STORE)
        data.extend(chunk)
    try:
        return model.model_validate_json(data)
    except ValidationError:
        # 기본 422 응답에 입력한 개인 문서가 그대로 포함되지 않게 한다.
        raise HTTPException(422, message, headers=NO_STORE) from None


def install(app: FastAPI) -> None:
    from backend.app.api import documents
    documents.install(app)
    Session = Annotated[str, Depends(app.state.current_session)]
    # 큰 모델 호출을 최대 4번 하므로 세션마다 한 번에 하나만 진단한다(이 서버 인스턴스 기준).
    running: set[str] = set()

    async def diagnose(session: str, resume: str, posting: str) -> ResumeReview:
        if session in running:
            raise HTTPException(429, "이미 이력서를 진단하고 있어요. 끝난 뒤 다시 시도해 주세요.", headers=NO_STORE)
        running.add(session)
        try:
            return await run_in_threadpool(review_resume, resume, posting)
        except (ResumeReviewError, OpenAIError):
            # OpenAIError는 API 오류와 구조화 출력의 길이 초과·콘텐츠 필터 중단을 함께 포함한다.
            raise HTTPException(503, "이력서 진단을 완료하지 못했어요. 입력을 확인하고 다시 시도해 주세요.",
                                headers=NO_STORE) from None
        finally:
            running.discard(session)

    @app.post("/api/tools/resume-review")
    async def review(session: Session, request: Request, response: Response) -> ResumeReview:
        response.headers.update(NO_STORE)
        body = await _body(request, ResumeInput, "이력서와 공고를 각각 1~20,000자로 입력해 주세요.", MAX_REQUEST_BYTES)
        return await diagnose(session, body.resume, body.posting)

    @app.post("/api/conversations/{user_id}/{posting_id}/resume-review")
    async def review_saved(session: Session, user_id: str, posting_id: str, request: Request,
                           response: Response) -> PostingResumeReview:
        """저장 공고 상세에서 연 진단. 다른 세션의 공고는 대화가 없어 404다."""
        response.headers.update(NO_STORE)
        state = await run_in_threadpool(app.state.conversation_state, session, user_id, posting_id)
        posting = state.get("posting")
        if posting is None:
            raise HTTPException(404, "대화를 찾을 수 없어요.", headers=NO_STORE)
        if len(posting.raw_text.strip()) > MAX_DOCUMENT:
            raise HTTPException(422, "저장된 공고 원문이 너무 길어 진단할 수 없어요.", headers=NO_STORE)
        body = await _body(request, SavedPostingInput, "이력서를 1~20,000자로 입력해 주세요.",
                           MAX_DOCUMENT * 12 + 512)
        result = await diagnose(session, body.resume, posting.raw_text)
        matches, evidence = state.get("matches") or [], state.get("evidence") or []
        profile = await run_in_threadpool(app.state.profiles.get, session, user_id)
        mine = set(profile.confirmed_author_ids)
        return PostingResumeReview(
            **result.model_dump(), posting_id=posting.posting_id, posting_version=posting.version,
            support=[support_for(edit, posting, matches, evidence, mine) for edit in result.edits])
