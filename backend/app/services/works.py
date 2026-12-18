"""작업물 추가. GitHub 링크나 붙여넣은 TIL을 본인 근거로 등록하고, 공고마다 재평가 사건을 만든다(S08, S09).

1. preview(링크): 커밋 작성자 목록을 보여준다. 이메일은 내보내지 않는다
2. add_github(링크, 고른 작성자): 고른 작성자의 커밋만 근거로 바꿔 등록한다. 팀원 커밋과 작성자 미확인 커밋은 넣지 않는다
   preview_profile(프로필) → add_profile(프로필, 고른 저장소): 계정이 최근 1년간 커밋한 공개 저장소에서
   그 계정의 커밋만 넣는다(#116). 계정에 연결되지 않은 이메일로 남긴 커밋은 들어가지 않는다
3. add_til(제목, 본문): 붙여넣은 글을 본인 기록 근거로 등록한다
   add_portfolio(제목, 본문): 사용자가 만든 제출용 포트폴리오 한 편을 등록한다. 근거가 아니라서 재평가하지 않는다
4. event(공고, 등록 결과): 그 공고를 다시 보게 하는 evidence_added 사건. 같은 내용이면 같은 event_id라 다시 보내도 SILENT다
"""
import hashlib
import re
from collections.abc import Callable, Collection
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone

from backend.app.services.profiles import Profiles
from backend.app.tools.github import Author, GitHub, GitHubError, Link, Profile, authors, parse_link, parse_profile
from contracts import Event, EventType, Evidence, EvidenceKind, hash_evidence

MAX_PICKED = 30  # 한 번에 근거로 바꾸는 커밋 수. 커밋마다 GitHub 요청을 1번 쓴다
MAX_PENDING = 3000  # 응답에 담아 넘기는 남은 커밋 수의 상한. 넘으면 넘기지 않고 다음 요청에서 목록을 다시 읽는다
PENDING = re.compile(r"([\w.-]+/[\w.-]+)@([0-9a-f]{40})", re.ASCII)  # 남은 커밋 한 개: 저장소@SHA
PROFILE_DAYS = 365  # 프로필 등록이 보는 기간. GitHub 기여 기록(저장소 목록과 커밋 수)과 같은 최근 1년이다
MAX_TIL = 20_000  # 붙여넣은 글의 최대 글자 수
MAX_PORTFOLIO = 30_000  # 제출용 포트폴리오의 최대 글자 수. 추천(#66)과 제안이 문서 전체를 모델에 넘긴다
PORTFOLIO_ID = "portfolio"  # 사용자마다 한 편이라 ID가 하나다. 다시 붙여넣으면 같은 ID의 새 버전이 된다
SELF = "self"  # 사용자가 직접 넣은 기록의 작성자. 본인 작성자로 함께 저장한다


@dataclass(frozen=True)
class Preview:
    repo: str
    authors: list[Author]
    more: bool  # 읽을 수 있는 커밋 수를 넘어 오래된 커밋은 목록에 없다


@dataclass(frozen=True)
class Added:
    evidence_ids: list[str]  # 이번에 새로 들어가거나 바뀐 근거. 비어 있으면 사건을 만들지 않는다
    evidence_hash: str  # 등록 뒤 사용자의 전체 근거로 계산한 값
    left: int = 0  # 상한 때문에 이번에 넣지 못한 본인 커밋 수. 화면이 다시 넣으라고 안내한다


@dataclass(frozen=True)
class Fetched:
    """GitHub에서 받아 둔 본인 커밋. 저장은 save로 따로 해서, GitHub 요청 동안 세션 잠금을 쥐지 않게 한다."""
    items: list[Evidence]
    author_ids: list[str]
    left: int = 0
    pending: list[str] | None = None  # 프로필 등록에서 아직 넣지 않은 커밋(저장소@SHA). 다음 요청에 그대로 돌려받는다
    profile: Profile | None = None  # 프로필 등록에서 읽은 계정과 기여 저장소. 새 작업 감지를 등록할 때 쓴다(#118)
    chosen: list[str] | None = None  # 프로필 등록에서 사용자가 고른 저장소(정식 이름)


def _login(url: str) -> str:
    if not (login := parse_profile(url)):
        raise GitHubError("GitHub 프로필 주소(github.com/계정)나 계정 이름을 넣어 주세요.")
    return login


def _now() -> datetime:
    return datetime.now(timezone.utc)


class Works:
    def __init__(self, profiles: Profiles, github: GitHub, now: Callable[[], datetime] = _now) -> None:
        self._profiles, self._github, self._now = profiles, github, now

    def preview(self, url: str) -> Preview:
        link = parse_link(url)
        commits = self._github.commits(link)
        return Preview(self._github.repo(link), authors(commits), commits.more)

    def add_github(self, session_id: str, user_id: str, url: str, author_ids: Collection[str]) -> Added:
        """author_ids는 preview에서 사용자가 고른 본인 작성자다. 최근 커밋부터 MAX_PICKED개를 넣는다.

        이미 등록한 커밋은 다시 받지 않아서, 같은 링크를 다시 넣으면 남은 커밋이 이어서 들어간다.
        """
        return self.save(session_id, user_id, self.fetch_github(session_id, user_id, url, author_ids))

    def fetch_github(self, session_id: str, user_id: str, url: str, author_ids: Collection[str]) -> Fetched:
        """GitHub에서 고른 작성자의 커밋을 받는다. 저장하지 않는다. 이미 저장한 커밋은 받지 않는다."""
        author_ids = [a for a in dict.fromkeys(author_ids) if a and a != SELF]
        if not author_ids:
            raise GitHubError("본인 작성자를 하나 이상 골라 주세요.")
        link = parse_link(url)
        commits = self._github.commits(link)
        # 이 링크에 커밋이 없는 작성자는 본인으로 저장하지 않는다. 화면이 목록에 없던 ID를 보내도 남지 않게 한다
        author_ids = [a for a in author_ids if a in {c.author_id for c in commits}]
        if not author_ids:
            raise GitHubError("고른 작성자의 커밋이 이 링크에 없어요. 작성자 목록을 다시 불러와 주세요.")
        saved = {e.version for e in self._profiles.get(session_id, user_id).evidence if e.kind == EvidenceKind.COMMIT}
        mine = [c.sha for c in commits if c.author_id in author_ids and c.sha not in saved]
        items = self._github.evidence(replace(link, sha=None), mine[:MAX_PICKED]) if mine else []
        # 목록과 상세가 어긋나도 팀원 커밋이 들어가지 않게 상세의 작성자로 다시 거른다
        items = [e for e in items if e.author_id in author_ids]
        return Fetched(items, author_ids, left=max(len(mine) - MAX_PICKED, 0))

    def preview_profile(self, url: str) -> Profile:
        """프로필 주소나 계정 이름으로 본인 커밋이 있는 공개 저장소와 커밋 수를 보여준다."""
        return self._github.profile(_login(url))

    def add_profile(self, session_id: str, user_id: str, url: str, repos: Collection[str],
                    pending: Collection[str] | None = None) -> Added:
        return self.save(session_id, user_id, self.fetch_profile(session_id, user_id, url, repos, pending))

    def fetch_profile(self, session_id: str, user_id: str, url: str, repos: Collection[str],
                      pending: Collection[str] | None = None) -> Fetched:
        """고른 저장소에서 그 계정의 커밋을 받는다. 저장하지 않는다. 이미 저장한 커밋은 받지 않는다.

        기여 목록에 없는 저장소는 넣지 않는다. 화면이 다른 저장소 이름을 보내도 남의 저장소를 통째로 읽지 않게 한다.
        저장소는 기여 목록 순서(커밋이 많은 순)로 채우고, 모두 합쳐 MAX_PICKED개까지 넣는다.
        목록과 같은 최근 1년의 커밋만 읽는다. 화면의 숫자와 맞추고, 오래된 커밋 목록을 읽는 요청을 줄인다.

        넣지 못한 커밋은 pending(저장소@SHA)으로 돌려준다. 다음 요청에서 그대로 받으면 커밋 목록을 다시 읽지 않는다(#123).
        화면이 보낸 값이라 믿지 않는다. 고른 기여 저장소의 커밋만 받고, 상세의 작성자로 다시 거른다.
        그사이 새로 push한 커밋은 이번에 들어가지 않고, pending 없이 다시 넣으면 목록을 새로 읽어 들어간다.
        """
        profile = self._github.profile(_login(url))
        picked = {r.lower() for r in repos}
        chosen = [r.repo for r in profile.repos if r.repo.lower() in picked]
        if not chosen:
            raise GitHubError("고른 저장소에 이 계정의 커밋이 없어요. 저장소 목록을 다시 불러와 주세요.")
        saved = {e.version for e in self._profiles.get(session_id, user_id).evidence if e.kind == EvidenceKind.COMMIT}
        mine = {}  # 커밋 SHA → 저장소. 포크처럼 같은 커밋이 여러 저장소에 있으면 먼저 나온 저장소 하나로 넣는다
        if pending is None:
            since = self._now() - timedelta(days=PROFILE_DAYS)
            for repo in chosen:
                for c in self._github.commits_by(repo, profile.login, since):
                    if c.author_id == profile.author_id and c.sha not in saved:
                        mine.setdefault(c.sha, repo)
        else:
            canonical = {r.lower(): r for r in chosen}
            for item in pending:
                if (found := PENDING.fullmatch(item)) and (repo := canonical.get(found[1].lower())):
                    if found[2] not in saved:
                        mine.setdefault(found[2], repo)
        mine = [(repo, sha) for sha, repo in mine.items()]
        items = []
        for repo in chosen:
            if shas := [sha for r, sha in mine[:MAX_PICKED] if r == repo]:
                owner, _, name = repo.partition("/")
                items += self._github.evidence(Link(owner, name), shas, public=repo)
        # 목록과 상세가 어긋나도 다른 사람의 커밋이 들어가지 않게 상세의 작성자로 다시 거른다
        items = [e for e in items if e.author_id == profile.author_id]
        rest = [f"{repo}@{sha}" for repo, sha in mine[MAX_PICKED:]]
        return Fetched(items, [profile.author_id], left=len(rest), pending=rest if len(rest) <= MAX_PENDING else None,
                       profile=profile, chosen=chosen)

    def save(self, session_id: str, user_id: str, fetched: Fetched) -> Added:
        """받아 둔 커밋을 근거로 저장한다. 그사이 다른 요청이 같은 커밋을 넣었어도 새 근거로 다시 세지 않는다."""
        return self._add(session_id, user_id, fetched.items, fetched.author_ids, left=fetched.left)

    def add_til(self, session_id: str, user_id: str, title: str, text: str) -> Added:
        """근거 ID는 본문으로 정한다. 같은 글을 다시 넣으면 새 근거가 없다.

        본문이 같고 제목만 바꾸면 같은 근거의 새 버전이 되어 제목이 바뀐다. 본문을 고치면 새 근거가 되고 이전 글도 남는다.
        """
        title, text = title.strip(), text.strip()
        if not title or not text:
            raise ValueError("제목과 본문을 모두 넣어 주세요.")
        if len(text) > MAX_TIL:
            raise ValueError(f"본문은 {MAX_TIL:,}자까지 넣을 수 있어요.")
        digest = hashlib.sha256(text.encode()).hexdigest()
        version = hashlib.sha256(f"{title}\n{text}".encode()).hexdigest()[:16]
        item = Evidence(evidence_id=f"til-{digest[:12]}", version=version, kind=EvidenceKind.TIL, author_id=SELF,
                        title=title, excerpt=text, location="사용자 입력")
        return self._add(session_id, user_id, [item], [SELF])

    def add_portfolio(self, session_id: str, user_id: str, title: str, text: str) -> bool:
        """제출용 포트폴리오를 등록하거나 바꾼다. 바뀌었으면 True다.

        kind=portfolio라서 hash_evidence에 들어가지 않는다. 그래서 공고를 다시 보는 사건을 만들지 않는다(#37).
        """
        title, text = title.strip(), text.strip()
        if not title or not text:
            raise ValueError("제목과 본문을 모두 넣어 주세요.")
        if len(text) > MAX_PORTFOLIO:
            raise ValueError(f"포트폴리오는 {MAX_PORTFOLIO:,}자까지 넣을 수 있어요.")
        version = hashlib.sha256(f"{title}\n{text}".encode()).hexdigest()[:16]
        item = Evidence(evidence_id=PORTFOLIO_ID, version=version, kind=EvidenceKind.PORTFOLIO, author_id=SELF,
                        title=title, excerpt=text, location="붙여넣은 제출용 포트폴리오")
        return bool(self._profiles.add_evidence(session_id, user_id, [item], [SELF]))

    def portfolio(self, session_id: str, user_id: str) -> Evidence | None:
        """지금 등록된 제출용 포트폴리오. 지원 전략(#60)과 추천(#66)처럼 마지막 한 편을 읽는다."""
        items = self._profiles.get(session_id, user_id).evidence
        return next((e for e in reversed(items) if e.kind == EvidenceKind.PORTFOLIO), None)

    def _add(self, session_id: str, user_id: str, items: list[Evidence], author_ids: list[str], left: int = 0) -> Added:
        added = self._profiles.add_evidence(session_id, user_id, items, author_ids)
        evidence_hash = hash_evidence(self._profiles.get(session_id, user_id).evidence)
        return Added(added, evidence_hash, left)

    def event(self, session_id: str, user_id: str, posting_id: str, posting_version: int, added: Added) -> Event:
        """그 공고를 다시 보게 하는 사건. 공고마다 하나씩 만든다. 새 근거가 없으면 만들지 않는다."""
        if not added.evidence_ids:
            raise ValueError("새로 등록한 근거가 없어서 다시 볼 것이 없어요.")
        key = f"{posting_id}\n{posting_version}\n{added.evidence_hash}"
        return Event(event_id="evidence-" + hashlib.sha256(key.encode()).hexdigest()[:16], type=EventType.EVIDENCE_ADDED,
                     session_id=session_id, user_id=user_id, posting_id=posting_id, posting_version=posting_version,
                     evidence_ids=added.evidence_ids, evidence_hash=added.evidence_hash, received_at=self._now())
