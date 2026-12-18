"""등록한 GitHub 프로필의 새 작업 감지(#118). 정기 확인과 채팅 요청이 같은 check()를 부른다.

- 프로필을 등록하면 register()가 지금 활동 위치부터 보게 한다. 그 전 커밋은 등록이 이미 읽었다
- 공개 활동 목록에서 마지막으로 본 활동 시각 이후의 push를 찾는다. 활동은 늦게(최대 6시간) 나타날 수 있어
  LAG만큼 겹쳐 읽고, 이미 처리한 push는 ID로 건너뛴다. 활동 ID는 종류마다 번호 체계가 달라 순서로 쓰지 않는다. push 기록에는 커밋이 없어서(2025-10 GitHub 변경)
  push마다 before...head를 비교해 커밋을 받는다. 기능 브랜치, 조직 저장소, 등록 뒤 새로 만든 저장소도 잡힌다.
  등록 때 고르지 않은 저장소만 뺀다
- 활동 목록 한도(300건·90일)를 넘겨 이어지지 않으면 받은 push에 더해 기여 목록으로 마지막 확인 이후 커밋을 다시 훑는다
- 등록 전에 작성한 커밋은 새 작업으로 보지 않는다. 등록이 최근 1년 기준으로 이미 판단했다
- 확인에 실패해도 시도 시각을 남겨, 실패하는 사용자가 정기 확인의 앞자리를 계속 차지하지 않는다
- 상세의 작성자가 등록한 계정일 때만 넣는다. 이미 저장한 커밋은 건너뛰어, 같은 커밋으로 새 근거·사건·알림이 생기지 않는다
- 한 번에 MAX_PICKED개까지 넣고 나머지는 pending에 남겨 다음 확인이 먼저 넣는다
- 근거를 저장한 뒤 확인 위치를 옮긴다. 도중에 멈추면 같은 push를 다시 보지만 저장한 커밋은 건너뛴다
- 같은 사용자의 확인은 한 번에 하나만 돈다. 돌고 있으면 running으로 바로 돌려준다
"""
import json
import threading
from collections.abc import Callable, Collection, Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Protocol

import psycopg
from psycopg.types.json import Jsonb
from pydantic import BaseModel

from backend.app.services.profiles import Profiles
from backend.app.services.works import MAX_PENDING, MAX_PICKED, PENDING, Added, Fetched, Works
from backend.app.tools.github import GitHub, GitHubError, Link, NotFound, Profile, Pushes
from contracts import EvidenceKind

Key = tuple[str, str]  # (session_id, user_id)
EVENT_DAYS = 80  # 공개 활동은 90일까지만 남는다. 이보다 오래 확인하지 않았으면 활동 목록을 믿지 않고 다시 훑는다
LAG = timedelta(hours=6)  # GitHub 공개 활동이 목록에 늦게 나타날 수 있는 시간
WAIT = timedelta(seconds=120)  # 등록이 돌고 있는 확인을 기다리는 시간. 확인은 보통 수 초에서 수십 초다
OVERLAP = timedelta(days=1)  # 다시 훑을 때 마지막 확인보다 조금 앞부터 본다. 커밋 시각과 push 시각이 어긋날 수 있다


def _now() -> datetime:
    return datetime.now(timezone.utc)


class NotWatching(GitHubError):
    """프로필을 등록하지 않았다."""


class Watch(BaseModel):
    login: str
    author_id: str  # github:번호. 계정 이름이 바뀌어도 같다
    excluded: list[str] = []  # 등록 때 고르지 않은 저장소(소문자 owner/name)
    last_event_at: datetime | None = None  # 마지막으로 읽은 공개 활동의 시각. 없으면 등록 시각부터 본다
    seen: list[str] = []  # LAG 안에서 이미 처리한 push 활동 ID
    checked_at: datetime  # 마지막으로 확인을 끝낸 시각
    registered_at: datetime | None = None  # 감지를 등록한 시각. 이보다 앞서 작성한 커밋은 등록이 이미 판단했다
    pending: list[str] = []  # 상한 때문에 아직 넣지 못한 커밋(저장소@SHA)

    @property
    def floor(self) -> datetime:
        """새 작업으로 볼 커밋의 작성 시각 하한. 커밋 시각과 push 시각이 어긋날 수 있어 OVERLAP만큼 앞부터 본다."""
        return (self.registered_at or self.checked_at) - OVERLAP


@dataclass(frozen=True)
class Checked:
    added: list[str]  # 이번에 새로 넣은 근거
    left: int = 0  # 다음 확인으로 넘긴 커밋 수
    running: bool = False  # 이미 다른 확인이 돌고 있어 이번에는 하지 않았다
    result: Added | None = None  # 재평가 예약에 쓴다. 저장하지 않았으면 None


class Watches(Protocol):
    def get(self, key: Key) -> Watch | None: ...

    def put(self, key: Key, watch: Watch) -> None: ...

    def delete(self, key: Key) -> None: ...

    def keys(self, limit: int | None = None) -> list[Key]:
        """정기 확인 대상. 마지막 시도가 오래된 사용자부터."""

    def attempted(self, key: Key, at: datetime) -> None:
        """확인에 실패해도 시도 시각을 남긴다. 실패하는 사용자가 정기 확인의 앞자리를 계속 차지하지 않는다(#131 리뷰)."""

    def claim(self, key: Key, wait: bool = False) -> AbstractContextManager[bool]:
        """그 사용자의 확인·등록을 시작해도 되면 True. 다른 쪽이 쥐고 있으면 False.

        wait면 풀릴 때까지 WAIT만큼 기다린다. 등록은 버리면 안 돼서 기다린다(#131 리뷰). 그래도 바쁘면 False다.
        """


class MemoryWatches:
    """서버를 끄면 사라진다. 로컬 개발과 테스트용이다. 배포는 DB 테이블을 쓴다."""

    def __init__(self) -> None:
        self._items: dict[Key, Watch] = {}
        self._attempted: dict[Key, datetime] = {}
        self._busy: set[Key] = set()
        self._lock = threading.Lock()
        self._freed = threading.Condition(self._lock)

    def get(self, key: Key) -> Watch | None:
        with self._lock:
            watch = self._items.get(key)
            return watch.model_copy(deep=True) if watch else None

    def put(self, key: Key, watch: Watch) -> None:
        with self._lock:
            self._items[key] = watch.model_copy(deep=True)
            self._attempted[key] = watch.checked_at

    def delete(self, key: Key) -> None:
        with self._lock:
            self._items.pop(key, None)
            self._attempted.pop(key, None)

    def attempted(self, key: Key, at: datetime) -> None:
        with self._lock:
            if key in self._items:
                self._attempted[key] = at

    def keys(self, limit: int | None = None) -> list[Key]:
        with self._lock:
            return sorted(self._items, key=lambda k: (self._attempted[k], k))[:limit]

    @contextmanager
    def claim(self, key: Key, wait: bool = False) -> Iterator[bool]:
        with self._freed:
            if wait:
                self._freed.wait_for(lambda: key not in self._busy, timeout=WAIT.total_seconds())
            claimed = key not in self._busy
            if claimed:
                self._busy.add(key)
        try:
            yield claimed
        finally:
            if claimed:
                with self._freed:
                    self._busy.discard(key)
                    self._freed.notify_all()


class PostgresWatches:
    """proofit_private.github_watches. 세션 행을 지우면 함께 지워진다.

    claim은 잠금용 풀의 연결에서 사용자별 권고 잠금을 트랜잭션 동안 쥔다. 인스턴스가 달라도 같은 사용자를
    동시에 확인하지 않고, 인스턴스가 꺼지면 연결이 끊겨 잠금이 풀린다.
    """

    def __init__(self, connections, locks) -> None:
        self._connections, self._locks = connections, locks

    def get(self, key: Key) -> Watch | None:
        with self._connections.connection() as conn:
            row = conn.execute("select watch from github_watches where session_id=%s and user_id=%s", key).fetchone()
        return Watch.model_validate(row["watch"]) if row else None

    def put(self, key: Key, watch: Watch) -> None:
        # 세션이 이미 지워졌으면 행을 만들지 않는다
        with self._connections.connection() as conn:
            conn.execute("""
                insert into github_watches (session_id, user_id, watch, attempted_at)
                select session_id, %s, %s, %s from sessions where session_id=%s
                on conflict (session_id, user_id) do update set watch=excluded.watch, attempted_at=excluded.attempted_at
            """, (key[1], Jsonb(watch.model_dump(mode="json")), watch.checked_at, key[0]))

    def delete(self, key: Key) -> None:
        with self._connections.connection() as conn:
            conn.execute("delete from github_watches where session_id=%s and user_id=%s", key)

    def attempted(self, key: Key, at: datetime) -> None:
        with self._connections.connection() as conn:
            conn.execute("update github_watches set attempted_at=%s where session_id=%s and user_id=%s", (at, *key))

    def keys(self, limit: int | None = None) -> list[Key]:
        with self._connections.connection() as conn:
            rows = conn.execute("""
                select session_id, user_id from github_watches join sessions using (session_id)
                where expires_at > now() order by attempted_at, session_id, user_id limit %s
            """, (limit,)).fetchall()
        return [(r["session_id"], r["user_id"]) for r in rows]

    @contextmanager
    def claim(self, key: Key, wait: bool = False) -> Iterator[bool]:
        name = json.dumps(list(key))
        with self._locks.connection() as conn, conn.transaction():
            # 확인이 멈춰도 DB가 연결을 끊어 잠금을 푼다. GitHub 요청은 각각 15초 안에 끝난다
            conn.execute("select set_config('idle_in_transaction_session_timeout', '600000', true)")
            if wait:
                conn.execute("select set_config('lock_timeout', %s, true)", (f"{int(WAIT.total_seconds() * 1000)}ms",))
                try:
                    with conn.transaction():  # 시간이 지나 실패해도 바깥 트랜잭션은 그대로 쓴다
                        conn.execute("select pg_advisory_xact_lock(hashtextextended(%s, 118))", (name,))
                except psycopg.errors.LockNotAvailable:
                    yield False
                    return
                yield True
                return
            row = conn.execute("select pg_try_advisory_xact_lock(hashtextextended(%s, 118)) as ok", (name,)).fetchone()
            yield bool(row["ok"])


class GitHubWatch:
    """guard는 근거를 저장하는 동안 쥐는 세션 잠금이다(app.state.session_guard). 세션이 끝났으면 예외를 낸다."""

    def __init__(self, watches: Watches, profiles: Profiles, works: Works, github: GitHub,
                 guard: Callable[[str, str], object] | None = None, now: Callable[[], datetime] = _now) -> None:
        self._watches, self._profiles, self._works, self._github = watches, profiles, works, github
        self._guard = guard or (lambda session_id, user_id: nullcontext())
        self._now = now

    def register(self, session_id: str, user_id: str, profile: Profile, chosen: Collection[str]) -> None:
        """프로필 등록 때 부른다. 같은 계정을 다시 등록하면 확인 위치는 두고 고른 저장소만 바꾼다.

        돌고 있는 확인이 끝날 때까지 기다린다. 확인은 처음 읽은 상태를 끝에 덮어써서, 그 사이에 등록하면
        바꾼 저장소 선택이 이전 값으로 돌아간다(#131 리뷰).
        """
        key = (session_id, user_id)
        with self._watches.claim(key, wait=True) as claimed:
            if not claimed:
                raise GitHubError("새 작업을 확인하는 중이에요. 잠시 후 프로필을 다시 등록해 주세요.")
            self._register(key, profile, chosen)

    def _register(self, key: Key, profile: Profile, chosen: Collection[str]) -> None:
        picked = {r.lower() for r in chosen}
        excluded = sorted(r.repo.lower() for r in profile.repos if r.repo.lower() not in picked)
        old = self._watches.get(key)
        if old and old.author_id == profile.author_id:
            self._watches.put(key, old.model_copy(update={"login": profile.login, "excluded": excluded}))
            return
        now = self._now()
        latest = self._github.pushes(profile.login, now - LAG)
        # 등록 직전 push는 등록이 읽었거나(기본 브랜치) 다음 확인이 다시 본다. 이미 저장한 커밋은 건너뛴다
        self._watches.put(key, Watch(login=profile.login, author_id=profile.author_id, excluded=excluded,
                                     last_event_at=latest.latest or now, checked_at=now, registered_at=now))

    def watching(self, session_id: str, user_id: str) -> Watch | None:
        return self._watches.get((session_id, user_id))

    def check(self, session_id: str, user_id: str) -> Checked:
        key = (session_id, user_id)
        with self._watches.claim(key) as claimed:
            if not claimed:
                return Checked([], running=True)
            watch = self._watches.get(key)
            if watch is None:
                raise NotWatching("먼저 GitHub 프로필을 등록해 주세요.")
            now = self._now()
            try:
                return self._check(key, watch, now)
            except Exception:
                # 확인 위치는 두고 시도 시각만 남긴다. 다음 확인이 같은 push를 다시 본다
                self._watches.attempted(key, now)
                raise

    def _pushes(self, key: Key, watch: Watch, since: datetime) -> tuple[Watch, Pushes]:
        """계정 이름을 바꾸면 옛 이름의 활동 목록이 없다. 작성자 번호로 지금 이름을 찾아 한 번 더 읽는다."""
        try:
            return watch, self._github.pushes(watch.login, since)
        except NotFound:
            login = self._github.login(watch.author_id)
            if not login or login == watch.login:
                raise
            watch = watch.model_copy(update={"login": login})
            return watch, self._github.pushes(login, since)

    def _check(self, key: Key, watch: Watch, now: datetime) -> Checked:
        session_id, user_id = key
        saved = {e.version for e in self._profiles.get(session_id, user_id).evidence
                 if e.kind == EvidenceKind.COMMIT}
        mine: dict[str, str] = {}  # 커밋 SHA → 저장소. 포크처럼 여러 저장소에 있으면 먼저 나온 곳 하나로 넣는다

        def keep(sha: str, repo: str) -> None:
            if sha not in saved and repo.lower() not in watch.excluded:
                mine.setdefault(sha, repo)

        for item in watch.pending:  # 지난 확인이 남긴 커밋을 먼저 넣는다
            if found := PENDING.fullmatch(item):
                keep(found[2], found[1])
        def new_work(commit) -> bool:
            # 등록 전에 작성한 커밋은 등록이 1년 기준으로 이미 판단했다. 새 브랜치 push로 다시 들어오지 않게 한다
            return commit.author_id == watch.author_id and (commit.at is None or commit.at >= watch.floor)

        watch, pushes = self._pushes(key, watch, (watch.last_event_at or watch.checked_at) - LAG)
        # 받은 push는 목록이 끊겼어도 처리한다. 기여 목록은 기본 브랜치만 세서 기능 브랜치 커밋을 놓친다(#131 리뷰)
        for push in pushes:
            if push.event_id in watch.seen or push.repo.lower() in watch.excluded:
                continue
            for commit in self._github.push_commits(push, watch.login, watch.floor):
                if new_work(commit):
                    keep(commit.sha, push.repo)
        if not pushes.complete or now - watch.checked_at >= timedelta(days=EVENT_DAYS):
            # 활동 목록이 끊겼다. 기여 목록의 저장소에서 마지막 확인 이후 커밋을 다시 훑는다
            since = max(watch.checked_at - OVERLAP, watch.floor)
            for repo in self._github.profile(watch.login).repos:
                if repo.repo.lower() in watch.excluded:
                    continue
                for commit in self._github.commits_by(repo.repo, watch.login, since):
                    if new_work(commit):
                        keep(commit.sha, repo.repo)

        picked = list(mine.items())
        items, gone = [], set()
        for repo in dict.fromkeys(r for _, r in picked[:MAX_PICKED]):
            owner, _, name = repo.partition("/")
            try:
                # push 뒤에 비공개로 바뀌었을 수 있다. 서버 토큰이 볼 수 있어도 공개 저장소만 넣는다
                public = self._github.repo(Link(owner, name))
            except NotFound:
                gone.add(repo)
                continue
            shas = [sha for sha, r in picked[:MAX_PICKED] if r == repo]
            items += self._github.evidence(Link(owner, name), shas, public=public)
        # 목록과 상세가 어긋나도 다른 사람의 커밋이 들어가지 않게 상세의 작성자로 다시 거른다
        items = [e for e in items if e.author_id == watch.author_id]
        rest = [f"{repo}@{sha}" for sha, repo in picked[MAX_PICKED:] if repo not in gone]
        result = None
        if items:
            with self._guard(session_id, user_id):
                result = self._works.save(session_id, user_id, Fetched(items, [watch.author_id], left=len(rest)))
        latest = max(filter(None, (watch.last_event_at, pushes.latest)), default=now)
        self._watches.put(key, watch.model_copy(update={
            "last_event_at": latest, "seen": [p.event_id for p in pushes if p.at >= latest - LAG],
            "checked_at": now,
            "pending": rest[:MAX_PENDING]}))
        return Checked(result.evidence_ids if result else [], left=len(rest), result=result)
