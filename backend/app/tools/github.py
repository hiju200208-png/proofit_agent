"""공개 GitHub 저장소의 커밋을 읽어 근거(Evidence)로 바꾼다.

작성자는 PR을 올린 계정이 아니라 커밋 작성자로 정한다. 이메일은 저장하지 않는다.
"""
import base64
import binascii
import hashlib
import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timezone

import httpx

from contracts import Evidence, EvidenceKind

API = "https://api.github.com"
LINK = re.compile(r"https://github\.com/([\w-]+)/([\w.-]+?)(?:\.git)?"
                  r"(?:/commit/([0-9a-fA-F]{7,40})|/pull/(\d+)(?:/(?:commits|files|changes))?)?/?(?:[?#].*)?", re.ASCII)
# 프로필 주소(github.com/계정) 또는 계정 이름. 계정은 영문·숫자·하이픈 39자까지이고 하이픈으로 시작하지 않는다
PROFILE = re.compile(r"(?:(?:https?://)?(?:www\.)?github\.com/)?@?([A-Za-z0-9][A-Za-z0-9-]{0,38})/?(?:[?#].*)?", re.ASCII)
EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
HUNK = re.compile(r"@@ -\d+(?:,\d+)? \+(\d+)")
SKIP_FILES = re.compile(r"(^|/)(\.env[^/]*|package-lock\.json|[^/]+\.(lock|min\.js|min\.css|map|svg))$")
MAX_FILES, MAX_LINES, MAX_LINE_LENGTH = 8, 20, 300  # 커밋 하나에서 인용할 코드의 양
MAX_COMMITS = 1000  # 작성자 목록을 만들 때 읽는 최근 커밋 수. 100개마다 요청을 1번 쓴다
MAX_EVENTS = 300  # GitHub가 공개 활동 목록에서 주는 최대 개수(100개씩 3쪽). 90일보다 오래된 활동도 주지 않는다
ZERO = "0" * 40  # 새 브랜치를 처음 push하면 before가 이 값이다


class GitHubError(Exception):
    """사용자에게 그대로 보여줄 수 있는 오류."""


class NotFound(GitHubError):
    """저장소·커밋이 없거나 공개되지 않았다. 요청 한도나 연결 오류와 달리 다시 시도해도 같다."""


@dataclass(frozen=True)
class Link:
    owner: str
    name: str
    sha: str | None = None
    pull: int | None = None


@dataclass(frozen=True)
class Commit:
    sha: str
    author_id: str | None  # 누구인지 구분할 수 없으면 None
    author_label: str  # 화면에서 본인을 고를 때만 쓴다
    title: str
    at: datetime | None = None  # 작성 시각. 새 작업 감지(#118)가 등록 전 커밋을 거를 때 쓴다


class Commits(list[Commit]):
    """more가 True면 더 오래된 커밋을 읽지 못했다. 화면에서 알리고 커밋 링크로 넣게 한다."""
    more = False


@dataclass(frozen=True)
class Author:
    author_id: str
    label: str
    commits: int


@dataclass(frozen=True)
class Contributed:
    repo: str  # owner/name
    commits: int  # 최근 1년간 기본 브랜치에 남긴 본인 커밋 수


@dataclass(frozen=True)
class Profile:
    login: str
    author_id: str  # 저장소 링크의 작성자 목록과 같은 형식(github:번호)
    repos: list[Contributed]


@dataclass(frozen=True)
class Push:
    event_id: str  # 활동 종류마다 번호 체계가 달라 크기로 순서를 정할 수 없다. 같은 활동인지만 본다
    at: datetime
    repo: str  # owner/name
    before: str  # push 전 브랜치 끝. 새 브랜치면 ZERO
    head: str


class Pushes(list[Push]):
    """since 이후의 공개 push. 오래된 것부터.

    complete가 False면 since까지 이어서 읽지 못했다(300건 한도). 부르는 쪽이 기여 목록으로 다시 훑는다.
    latest는 읽은 활동 중 가장 최근 시각이다. push가 아닌 활동도 포함한다. 활동이 없으면 None이다.
    """
    complete = True
    latest: datetime | None = None

def parse_profile(text: str) -> str | None:
    """프로필 주소나 계정 이름이면 계정 이름. 저장소·커밋·PR 주소면 None이다."""
    match = PROFILE.fullmatch(text.strip())
    return match[1] if match else None


def parse_link(url: str) -> Link:
    """저장소, 커밋, PR 주소만 받는다."""
    match = LINK.fullmatch(url.strip())
    if not match or match[2] in (".", ".."):
        raise GitHubError("GitHub 저장소, 커밋 또는 PR 주소를 넣어 주세요.")
    owner, name, sha, pull = match.groups()
    return Link(owner, name, sha, int(pull) if pull else None)


def authors(commits: Iterable[Commit]) -> list[Author]:
    """사용자가 본인을 고를 목록. 이메일을 여러 개 쓴 사람은 여러 줄로 나온다. 작성자 미확인은 고를 수 없다."""
    commits = [c for c in commits if c.author_id]
    counts = Counter(c.author_id for c in commits)
    labels = {c.author_id: c.author_label for c in commits}
    return [Author(author_id, labels[author_id], n) for author_id, n in counts.most_common()]


def _author(data: dict) -> tuple[str | None, str]:
    """GitHub 계정과 연결된 커밋은 계정, 아니면 이메일의 해시로 구분한다.

    둘 다 없으면 이름이 같은 다른 사람일 수 있어 미확인(None)으로 둔다.
    """
    if data.get("author"):  # 계정 이름은 바뀔 수 있어 번호를 쓴다
        return f"github:{data['author']['id']}", data["author"]["login"]
    raw = data["commit"]["author"]
    email = (raw.get("email") or "").strip().lower()
    author_id = f"git:{hashlib.sha256(email.encode()).hexdigest()[:16]}" if email else None
    return author_id, EMAIL.sub("", raw.get("name") or "").strip() or "이름 없음"


def _iso(at: datetime) -> str:
    return at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _date(text: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")) if text else None
    except ValueError:
        return None


def _commit(data: dict) -> Commit:
    author_id, label = _author(data)
    return Commit(data["sha"], author_id, label, _message(data)[0], _date(data["commit"]["author"].get("date")))


def _is_merge(data: dict) -> bool:
    return len(data["parents"]) > 1


def _message(data: dict) -> list[str]:
    """커밋 메시지. 이메일이 나오면 그 앞까지만 인용한다."""
    lines = []
    for line in data["commit"]["message"].splitlines():
        found = EMAIL.search(line)
        line = (line[:found.start()].rstrip(" <(") if found else line).rstrip()
        if line:
            lines.append(line)
    return lines or ["(메시지 없음)"]


def _added_lines(patch: str) -> list[tuple[int, str]]:
    """바뀐 파일 기준 줄 번호와 추가한 줄. 빈 줄과 이메일이 있는 줄은 뺀다."""
    added, number = [], 0
    for line in patch.splitlines():
        if hunk := HUNK.match(line):
            number = int(hunk[1])
        elif line.startswith("+"):
            if line[1:].strip() and not EMAIL.search(line):
                added.append((number, line[1:][:MAX_LINE_LENGTH]))
            number += 1
        elif line.startswith(" ") or not line:
            number += 1
    return added


def _ranges(numbers: list[int]) -> str:
    """[3, 4, 5, 9] → 3-5,9"""
    spans: list[list[int]] = []
    for n in numbers:
        if spans and n == spans[-1][1] + 1:
            spans[-1][1] = n
        else:
            spans.append([n, n])
    return ",".join(f"{a}-{b}" if a != b else str(a) for a, b in spans)


def to_evidence(repo: str, data: dict) -> Evidence:
    """커밋 메시지와 추가한 코드 일부를 원문 그대로 담는다."""
    message = _message(data)
    excerpt, location = [*message], ["커밋 메시지"]
    files = [f for f in data.get("files", []) if f.get("patch") and not SKIP_FILES.search(f["filename"])]
    for file in files[:MAX_FILES]:
        if lines := _added_lines(file["patch"])[:MAX_LINES]:
            excerpt += [text for _, text in lines]
            location.append(f"{file['filename']}:{_ranges([n for n, _ in lines])}")
    return Evidence(evidence_id=f"{repo.lower()}@{data['sha']}", version=data["sha"], kind=EvidenceKind.COMMIT,
                    author_id=_author(data)[0], title=message[0], excerpt="\n".join(excerpt),
                    location=", ".join(location), url=f"https://github.com/{repo}/commit/{data['sha']}")


def readme_summary(text: str) -> str | None:
    """README의 첫 제목과 첫 문단의 첫 문장. 예: "Brother 기술지원 RAG Agent. Brother 프린터·…에 답하는 RAG Agent입니다."

    제목이나 문장 중 하나만 있으면 그것만. 둘 다 없으면 None. 목록, 표, 코드, 그림, 링크만 있는 줄은 문장으로 보지 않는다.
    """
    title = sentence = None
    fenced = False
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("```"):
            fenced = not fenced
            continue
        if fenced or not line or line.startswith(("<", "[", "!", "|", ">", "-", "*", "+")) or re.match(r"\d+\.\s", line):
            continue
        if line.startswith("#"):
            title = title or line.lstrip("#").strip() or None
            continue
        sentence = re.split(r"(?<=[.!?。])\s", line, maxsplit=1)[0]
        break
    title = title.rstrip(".") if title else None
    return ". ".join(part for part in (title, sentence) if part) or None


class GitHub:
    """token은 요청 한도를 늘리는 데만 쓴다. 토큰이 볼 수 있어도 비공개 저장소는 받지 않는다."""

    def __init__(self, token: str | None = None, transport: httpx.BaseTransport | None = None):
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        self._token = bool(token)
        self._http = httpx.Client(base_url=API, headers=headers, timeout=15, follow_redirects=True, transport=transport)

    def _get(self, url: str, **params) -> httpx.Response:
        return self._send("GET", url, params=params or None)

    def _send(self, method: str, url: str, **kwargs) -> httpx.Response:
        try:
            response = self._http.request(method, url, **kwargs)
        except httpx.HTTPError as error:
            raise GitHubError("GitHub에 연결하지 못했습니다. 잠시 후 다시 시도해 주세요.") from error
        if response.status_code == 429 or (response.status_code == 403
                                           and (response.headers.get("x-ratelimit-remaining") == "0"
                                                or "retry-after" in response.headers)):
            raise GitHubError("GitHub 요청 한도를 넘었습니다. 잠시 후 다시 시도해 주세요.")
        if response.status_code in (404, 409, 422):  # 409는 커밋이 없는 저장소
            raise NotFound("공개된 저장소나 커밋을 찾을 수 없습니다.")
        if response.is_error:
            raise GitHubError(f"GitHub에서 오류가 났습니다. ({response.status_code})")
        return response

    def _pages(self, url: str, limit: int, **query) -> tuple[list[dict], bool]:
        """읽은 항목과, 한도 때문에 못 읽은 항목이 남았는지. 다음 쪽 주소에는 query가 이미 들어 있다."""
        items, params = [], {"per_page": min(limit, 100), **query}
        while url and len(items) < limit:
            response = self._get(url, **params)
            items += response.json()
            url, params = response.links.get("next", {}).get("url"), {}
        return items[:limit], bool(url) or len(items) > limit

    def repo(self, link: Link) -> str:
        """공개 저장소인지 확인하고 정식 이름(owner/name)을 돌려준다."""
        data = self._get(f"/repos/{link.owner}/{link.name}").json()
        if data["private"]:
            raise NotFound("공개된 저장소나 커밋을 찾을 수 없습니다.")
        return data["full_name"]

    def describe(self, repo: str) -> str | None:
        """저장소 설명. GitHub의 description, 없으면 README의 제목과 첫 문장. 둘 다 없으면 None.

        repo는 repo()가 돌려준 정식 이름이다. 커밋 임베딩에 프로젝트 맥락으로 붙인다(#73).
        """
        if description := " ".join((self._get(f"/repos/{repo}").json().get("description") or "").split()):
            return description
        try:
            data = self._get(f"/repos/{repo}/readme").json()
            text = base64.b64decode(data.get("content", "")).decode("utf-8", errors="replace")
        except (GitHubError, binascii.Error, ValueError):
            return None
        return readme_summary(text)

    def commits(self, link: Link, limit: int = MAX_COMMITS) -> Commits:
        """최근 커밋, PR에 든 커밋, 또는 커밋 링크의 커밋 1개. 병합 커밋은 직접 한 작업이 아니라서 뺀다."""
        repo = self.repo(link)
        if link.sha:
            data, more = [self._get(f"/repos/{repo}/commits/{link.sha}").json()], False
        else:
            path = f"/repos/{repo}/pulls/{link.pull}/commits" if link.pull else f"/repos/{repo}/commits"
            data, more = self._pages(path, limit)
        found = Commits(_commit(c) for c in data if not _is_merge(c))
        found.more = more
        return found

    def profile(self, login: str) -> Profile:
        """최근 1년간 본인 커밋이 있는 공개 저장소. 조직 저장소도 나온다(#116).

        GitHub의 기여 기록을 쓰므로 기본 브랜치의 커밋 중 계정에 연결된 이메일로 남긴 것만 센다.
        GraphQL이라 토큰이 있어야 한다. 비공개 저장소는 토큰이 볼 수 있어도 빼고, 많은 순으로 100개까지다.
        """
        if not self._token:
            raise GitHubError("프로필 등록은 지금 쓸 수 없어요. 저장소 주소를 넣어 주세요.")
        query = """query($login: String!) { user(login: $login) { databaseId login
          contributionsCollection { commitContributionsByRepository(maxRepositories: 100) {
            repository { nameWithOwner isPrivate } contributions { totalCount } } } } }"""
        data = self._send("POST", "/graphql", json={"query": query, "variables": {"login": login}}).json()
        user = (data.get("data") or {}).get("user")
        if not user:  # 없는 계정이나 조직 이름이면 errors와 함께 null이 온다
            raise GitHubError("GitHub 계정을 찾을 수 없어요. 프로필 주소를 확인해 주세요.")
        found = user["contributionsCollection"]["commitContributionsByRepository"]
        repos = [Contributed(r["repository"]["nameWithOwner"], r["contributions"]["totalCount"])
                 for r in found if not r["repository"]["isPrivate"]]
        return Profile(user["login"], f"github:{user['databaseId']}", repos)

    def commits_by(self, repo: str, login: str, since: datetime | None = None, limit: int = MAX_COMMITS) -> Commits:
        """저장소에서 그 계정이 since 이후 작성한 커밋. 저장소 전체를 읽지 않아 요청이 적다. 병합 커밋은 뺀다.

        repo는 profile()이 공개 저장소로 확인한 정식 이름이다. 그래서 공개 여부를 다시 묻지 않는다.
        GitHub가 계정으로 거른 결과지만, 부르는 쪽이 작성자 번호로 한 번 더 거른다.
        """
        query = {"author": login}
        if since:
            query["since"] = _iso(since)
        data, more = self._pages(f"/repos/{repo}/commits", limit, **query)
        found = Commits(_commit(c) for c in data if not _is_merge(c))
        found.more = more
        return found

    def pushes(self, login: str, since: datetime | None = None) -> Pushes:
        """그 계정의 공개 활동 중 since 이후의 push(#118). 공개 저장소의 활동만 나온다.

        2025년 10월부터 push 기록에 커밋 목록이 없다. 커밋은 push_commits로 받는다.
        since가 없으면 읽을 수 있는 활동을 모두 본다. 등록 때는 latest만 쓴다.
        """
        found, seen, reached = Pushes(), 0, False
        url, params = f"/users/{login}/events/public", {"per_page": 100}
        while url and not reached and seen < MAX_EVENTS:
            response = self._get(url, **params)
            for event in response.json():
                seen += 1
                at = datetime.fromisoformat(event["created_at"].replace("Z", "+00:00"))
                found.latest = max(found.latest or at, at)
                if since and at < since:
                    reached = True
                    break
                payload = event.get("payload") or {}
                if event.get("type") == "PushEvent" and event.get("public") and payload.get("head"):
                    found.append(Push(str(event["id"]), at, event["repo"]["name"],
                                      payload.get("before") or ZERO, payload["head"]))
            url, params = response.links.get("next", {}).get("url"), {}
        # 한도까지 읽고도 since에 닿지 못했으면 그 사이 활동이 잘렸을 수 있다
        found.complete = reached or since is None or seen < MAX_EVENTS
        found.reverse()
        return found

    def login(self, author_id: str) -> str | None:
        """작성자 번호(github:번호)의 지금 계정 이름. 계정 이름을 바꾸면 활동 목록 주소가 바뀐다. 없으면 None."""
        number = author_id.removeprefix("github:")
        if not number.isdigit():
            return None
        try:
            return self._get(f"/user/{number}").json().get("login")
        except NotFound:
            return None

    def push_commits(self, push: Push, login: str, since: datetime) -> Commits:
        """push 하나로 올라간 커밋. 병합 커밋은 뺀다. 부르는 쪽이 작성자 번호와 작성 시각으로 다시 거른다.

        보통은 before...head 비교로 받는다. 비교는 250개까지만 줘서, 잘렸거나 새 브랜치·강제 push로 before가
        없으면 head에서 그 계정이 since 이후 작성한 커밋을 MAX_COMMITS개까지 이어 읽는다.
        since가 없으면 등록 때 1년 기준으로 뺀 옛 커밋까지 새 브랜치 push 한 번에 들어온다(#131 리뷰).
        저장소가 지워졌거나 비공개로 바뀌었으면 빈 목록이다.
        """
        if push.before != ZERO:
            try:
                data = self._get(f"/repos/{push.repo}/compare/{push.before}...{push.head}").json()
                if data.get("total_commits", 0) <= len(data["commits"]):
                    return Commits(_commit(c) for c in data["commits"] if not _is_merge(c))
            except NotFound:
                pass
        try:
            data, more = self._pages(f"/repos/{push.repo}/commits", MAX_COMMITS, sha=push.head, author=login,
                                     since=_iso(since))
        except NotFound:
            return Commits()
        found = Commits(_commit(c) for c in data if not _is_merge(c))
        found.more = more
        return found
    def evidence(self, link: Link, shas: Iterable[str] = (), public: str | None = None) -> list[Evidence]:
        """커밋 링크의 커밋, 또는 commits()에서 고른 커밋을 근거로 바꾼다. 커밋마다 요청을 1번 쓴다.

        public에 profile()이 공개 저장소로 확인한 정식 이름을 넘기면 공개 여부를 다시 묻지 않는다.
        """
        repo = public or self.repo(link)
        data = [self._get(f"/repos/{repo}/commits/{sha}").json() for sha in ([link.sha] if link.sha else shas)]
        if link.sha and _is_merge(data[0]):
            raise GitHubError("병합 커밋은 근거로 쓸 수 없습니다. 직접 작성한 커밋을 넣어 주세요.")
        return [to_evidence(repo, d) for d in data if not _is_merge(d)]
