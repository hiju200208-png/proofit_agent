"""채팅 홈의 대화 응답(#95). Luna가 답을 하고, 필요하면 기존 기능 하나를 다음 행동으로 고른다.

행동은 서버에서 실행하지 않는다. 화면이 사용자의 확인을 받은 뒤 기존 API로 실행한다.
공고·기록 원문은 모델이 다시 쓰지 않는다. 원문이 담긴 사용자 메시지의 번호만 받는다.
"""
import logging
from typing import Literal

from pydantic import BaseModel, Field, field_validator

from backend.app.agents.posting_extract import default_llm

log = logging.getLogger(__name__)

MAX_MESSAGES = 20
MAX_CHARS = 30000  # 포트폴리오 입력 한도와 같다
MAX_TOTAL = 60000
MIN_POSTING = 100  # 이보다 짧으면 공고 원문이 아니라 요청 문장으로 본다
MIN_RECORD = 20

Kind = Literal["none", "analyze_posting", "find_postings", "add_til", "add_portfolio", "add_github", "check_github"]

SYSTEM = """너는 Proofit의 커리어 코치다. 사용자는 취업을 준비하며 채용 공고와 자기 작업물을 비교한다.
한국어로 짧고 분명하게 답한다. 화면은 글자를 그대로 보여 주므로 **, # 같은 마크다운 기호는 쓰지 않고 줄바꿈과 "- " 목록만 쓴다.
모르는 사실, 사용자가 말하지 않은 경력, 근거 없는 수치는 만들지 않는다.
실제 지원서를 내거나 회사에 연락하지 않는다. 지원은 사용자가 직접 한다고 안내한다.

Proofit의 기능 중 하나가 필요하면 action으로 고른다. 화면이 사용자에게 확인을 받은 뒤 실행한다.
- analyze_posting: 사용자가 채용 공고 본문을 붙여넣었고 분석을 원할 때. source_index는 공고 본문이 담긴 사용자 메시지 번호, company와 position은 본문에서 읽은 기업명과 직무명(없으면 빈 문자열).
- find_postings: 수집된 공고를 둘러보거나 찾고 싶을 때. query는 공고의 기업명이나 제목에 들어갈 검색어 하나(없으면 빈 문자열). 수집된 공고 제목은 대부분 영어라서 직무는 영어 단어로 쓴다(예: 데이터 분석 → Data).
- add_til: 사용자가 자기가 한 일이나 학습 기록을 적고 저장을 원할 때. source_index는 기록이 담긴 메시지 번호, title은 짧은 제목.
- add_portfolio: 사용자가 제출용 포트폴리오 문서를 붙여넣었을 때. source_index와 title을 채운다.
- add_github: 사용자가 공개 GitHub 저장소나 커밋 주소를 주며 작업물로 추가하려 할 때. url은 사용자가 쓴 주소를 그대로 옮긴다.
- check_github: 사용자가 등록한 GitHub 프로필에 새로 올린 작업(커밋)이 있는지 지금 확인해 달라고 할 때. 칸은 채우지 않는다. 확인 결과는 아직 모르므로 reply에 결과를 미리 말하지 않는다.
- none: 질문에 답하거나 정보가 더 필요할 때. 공고 분석을 원하지만 본문이 없으면 본문을 붙여넣어 달라고 한다.
쓰지 않는 칸은 빈 문자열, source_index는 -1로 둔다. reply에는 사용자에게 보일 답을 쓴다. 행동을 고르면 무엇을 할지 한 문장으로 알린다."""


class ChatMessage(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=MAX_CHARS)


class ChatRequest(BaseModel):
    messages: list[ChatMessage] = Field(min_length=1, max_length=MAX_MESSAGES)

    @field_validator("messages")
    @classmethod
    def _checked(cls, messages: list[ChatMessage]) -> list[ChatMessage]:
        if messages[-1].role != "user" or not messages[-1].content.strip():
            raise ValueError("마지막 메시지는 사용자 메시지여야 합니다.")
        if sum(len(m.content) for m in messages) > MAX_TOTAL:
            raise ValueError("대화가 너무 깁니다. 새 대화로 시작해 주세요.")
        return messages


class ChatAction(BaseModel):
    type: Kind
    source_index: int = -1  # 원문이 담긴 사용자 메시지 번호. 화면은 이 메시지를 그대로 쓴다
    company: str = ""
    position: str = ""
    title: str = ""
    query: str = ""
    url: str = ""


class ChatReply(BaseModel):
    reply: str
    action: ChatAction | None = None


class _Turn(BaseModel):
    reply: str = Field(description="사용자에게 보일 답")
    action: Kind = Field(description="고른 행동. 없으면 none")
    source_index: int = Field(description="원문이 담긴 사용자 메시지 번호. 없으면 -1")
    company: str = Field(description="analyze_posting의 기업명")
    position: str = Field(description="analyze_posting의 직무명")
    title: str = Field(description="add_til, add_portfolio의 제목")
    query: str = Field(description="find_postings의 검색어")
    url: str = Field(description="add_github의 주소")


# 원문이 필요한 행동과 최소 길이. 짧으면 원문 대신 요청 문장을 고른 것이다
SOURCES = {"analyze_posting": MIN_POSTING, "add_til": MIN_RECORD, "add_portfolio": MIN_POSTING}
MISSING = {
    "analyze_posting": "분석할 공고 본문을 이 대화에 붙여넣어 주세요.",
    "add_til": "저장할 작업 기록을 조금 더 자세히 적어 주세요.",
    "add_portfolio": "등록할 포트폴리오 본문을 이 대화에 붙여넣어 주세요.",
    "add_github": "공개 GitHub 저장소나 커밋 주소를 그대로 보내 주세요.",
}


def _prompt(messages: list[ChatMessage]) -> list[tuple[str, str]]:
    # 번호를 붙여 모델이 원문 메시지를 다시 쓰지 않고 가리키게 한다
    return [("system", SYSTEM)] + [
        ("human" if m.role == "user" else "ai", f"[{i}] {m.content}" if m.role == "user" else m.content)
        for i, m in enumerate(messages)
    ]


def _action(turn: _Turn, messages: list[ChatMessage]) -> ChatAction | None:
    """모델이 고른 행동이 대화에 실제로 있는 원문과 주소를 가리킬 때만 받아들인다."""
    if turn.action == "none":
        return None
    action = ChatAction(type=turn.action, **{k: getattr(turn, k).strip() for k in
                                              ("company", "position", "title", "query", "url")})
    if turn.action in SOURCES:
        i = turn.source_index
        if not (0 <= i < len(messages) and messages[i].role == "user"
                and len(messages[i].content.strip()) >= SOURCES[turn.action]):
            return None
        action.source_index = i
    if turn.action == "check_github":
        return ChatAction(type="check_github")  # 입력이 필요 없다. 모델이 채운 칸은 버린다
    if turn.action == "add_github":
        said = " ".join(m.content for m in messages if m.role == "user")
        if not action.url.startswith("https://github.com/") or action.url not in said:
            return None
    return action


def respond(messages: list[ChatMessage], llm=None) -> ChatReply:
    turn = (llm or default_llm()).with_structured_output(_Turn).invoke(_prompt(messages))
    action = _action(turn, messages)
    reply = turn.reply.strip()
    if turn.action != "none" and action is None:
        log.info("채팅 행동 %s를 원문 없이 골라 버립니다", turn.action)
        reply = MISSING[turn.action]
    return ChatReply(reply=reply or "다시 한 번 말씀해 주세요.", action=action)
