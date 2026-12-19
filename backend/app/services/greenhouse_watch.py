"""Greenhouse 공고 수집과 사용자별 재평가. PostgreSQL에 남은 미처리 버전은 다음 주기에 재시도한다."""
import json
import logging
import re
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timezone

import httpx
import psycopg
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from backend.app import db
from backend.app.agents.base import Agents
from backend.app.agents.posting_changes import changed_requirement_ids
from backend.app.graph.orchestrator import Orchestrator
from backend.app.services.developer_jobs import BOARDS, eligible
from backend.app.services.greenhouse_sync import sync_posting
from backend.app.services.judgment_changes import judgment_changes
from backend.app.services.outbox import PostgresOutbox
from backend.app.services.profiles import PostgresProfiles
from backend.app.services.recommendations import BatchStats, recommend_all
from backend.app.tools.greenhouse import list_postings
from contracts import AgentResponse, AgentState, Decision, Event, EventType, Posting, hash_evidence

log = logging.getLogger(__name__)


class EvaluationPending(Exception):
    """저장은 끝났고 다음 주기에 재평가해야 한다."""


# 맞춤 공고 추천에 쓸 시간. 승인 전 재평가와 남은 재평가를 마친 뒤 이 안에서만 새 사용자를 시작한다
RECOMMEND_SECONDS = 120


def collect(url: str, client: httpx.Client, boards: list[str], fresh: list | None = None) -> int:
    """boards 중 developer_jobs.BOARDS에 있는 보드와, DB에 공고가 남아 있는 보드를 조회한다.

    - DB에 있는 공고는 보드·직무 필터와 마감에 상관없이 갱신한다. 정정과 마감 변경을 그대로 저장해야
      승인 흐름이 실제 마감일로 판단한다(#110 리뷰).
    - 새 공고는 boards에서 고른 보드의 국내 개발자 공고(eligible)이고 마감 전인 것만 넣는다.
    - BOARDS 밖의 보드는 새 공고를 가져오지 않고 경고만 남긴다.
    - fresh에는 갱신한 공고 중 eligible을 통과한 것만 담는다. 필터 밖 저장 공고는 갱신만 하고 추천 후보가 되지 않는다.
      맞춤 공고 추천은 여기서 하지 않고 recommend_fresh가 뒤에서 한다(#86 리뷰).
    """
    failures = 0
    fresh = fresh if fresh is not None else []
    configured = {name.strip().lower() for name in boards if name.strip()}
    if unknown := sorted(configured - set(BOARDS)):
        log.warning("정기 수집 대상이 아닌 보드는 새 공고를 가져오지 않음: %s", ", ".join(unknown))
    with psycopg.connect(url, autocommit=True, prepare_threshold=None, connect_timeout=10) as conn:
        known = {row[0] for row in conn.execute("select posting_id from proofit_private.greenhouse_postings")}
        existing = {key.removeprefix("greenhouse-").rsplit("-", 1)[0] for key in known}
        for board in sorted(configured.intersection(BOARDS) | existing):
            try:
                sources = list_postings(client, board)
            except (httpx.HTTPError, ValueError, KeyError, TypeError) as error:
                log.warning("Greenhouse 보드 %s 조회 실패 (%s)", board, type(error).__name__)
                failures += 1
                continue
            for source in sources:
                if source.posting_id not in known and not (
                    source.board in configured and eligible(source)
                    and not (source.deadline and source.deadline <= datetime.now(timezone.utc))
                ):
                    continue
                try:
                    sync_posting(conn, source)
                    if eligible(source):
                        fresh.append(source)
                except Exception as error:
                    log.warning("공고 %s 수집 실패 (%s)", source.posting_id, type(error).__name__)
                    failures += 1
    return failures


def recommend_fresh(url: str, fresh: list, seconds: float = RECOMMEND_SECONDS) -> int:
    """수집한 원문으로 희망 조건을 정한 사용자의 맞춤 공고를 갱신한다. 실패 수를 돌려준다.

    seconds가 지나면 새 사용자를 시작하지 않는다. 남은 사용자는 이력이 바뀌지 않아 다음 주기에 이어서 한다.
    """
    if not fresh:
        return 0
    stats = BatchStats()
    try:
        with db.pool(url, max_size=1) as pool:
            for _ in recommend_all(pool, fresh, checked_at=datetime.now(timezone.utc), onboarded=True,
                                   stats=stats, deadline=time.monotonic() + seconds):
                pass
    except Exception as error:
        log.warning("추천 갱신 실패 (%s)", type(error).__name__)
        return 1
    if stats.deferred_users:
        log.info("맞춤 공고 추천 %d명은 다음 주기로 넘김", stats.deferred_users)
    return stats.failed_users


ABBREVIATIONS = {"sr": "Senior", "sr.": "Senior", "jr": "Junior", "jr.": "Junior"}


def catalog_filters(position: str, body: str) -> dict:
    """본문의 우대 조건이나 회사 소개는 필터 근거로 사용하지 않는다."""
    def field(labels, choices):
        labeled = re.search(rf"^[ \t•*-]*(?:{labels})[ \t]*[:：][ \t]*(.+)$", body, re.I | re.M)
        # 한국어는 '서울시', '판교역'처럼 뒤에 글자가 붙으므로 뒤쪽은 영문 글자만 막는다(Staffing ≠ Staff).
        match = re.search(rf"\b({choices})(?![A-Za-z])", labeled[1] if labeled else position, re.I)
        return ABBREVIATIONS.get(match[1].lower(), match[1]) if match else None

    return {
        "location": field(r"근무지|근무 지역|근무 장소|location",
                          r"서울(?:특별시)?|Seoul|부산(?:광역시)?|Busan|성남|판교|인천|대전|제주|원격근무|remote work"),
        "seniority": field(r"경력|경력 구분|seniority|experience level",
                           r"신입|경력(?![ \t]*무관)|Junior|Senior|Sr\.?|Jr\.?|Staff|Principal|Lead|Intern"),
        "employment": field(r"고용 형태|고용형태|근무 형태|근무형태|employment type|job type",
                            r"정규직|계약직|인턴|Full[ -]time|Part[ -]time|Internship|Intern"),
    }


class GreenhouseWatch:
    def __init__(self, connections: ConnectionPool, locks: ConnectionPool, agents: Agents):
        self.connections = connections
        self.locks = locks
        self.agents = agents
        self.profiles = PostgresProfiles(connections)
        self.outbox = PostgresOutbox(connections)
        self.saver = db.checkpointer(connections)

    def recover(self) -> None:
        """알림 기능 도입 전 SavedPostings에 저장한 Greenhouse 대화도 이어받는다."""
        with self.connections.connection() as conn:
            rows = conn.execute("""
                select distinct thread_id from proofit_private.checkpoints
                where checkpoint_ns='' and thread_id like '%"greenhouse-%'
            """).fetchall()
        graph = Orchestrator(self.agents, self.outbox, self.saver)
        for row in rows:
            try:
                session, user, key = json.loads(row["thread_id"])
            except (TypeError, ValueError):
                continue
            if not all(isinstance(item, str) for item in (session, user, key)) or not key.startswith("greenhouse-"):
                continue
            with self.connections.connection() as conn:
                candidate = conn.execute("""
                    select 1 from proofit_private.sessions s, proofit_private.greenhouse_postings g
                    where s.session_id=%s and s.expires_at>now() and g.posting_id=%s
                      and not exists (select 1 from proofit_private.greenhouse_watches
                                      where session_id=s.session_id and user_id=%s and posting_id=g.posting_id)
                """, (session, key, user)).fetchone()
            if not candidate:
                continue
            try:
                with db._locked(self.locks, session, row["thread_id"]):
                    previous = (graph.state(session, user, key) or {}).get("done_posting")
                    if not previous or previous.posting_id != key:
                        continue
                    with self.connections.connection() as conn:
                        conn.execute("""
                            insert into proofit_private.greenhouse_watches
                            select s.session_id, %s, g.posting_id, %s
                            from proofit_private.sessions s, proofit_private.greenhouse_postings g
                            where s.session_id=%s and s.expires_at>now() and g.posting_id=%s
                              and (g.posting_json->>'version')::int >= %s
                            on conflict do nothing
                        """, (user, previous.version, session, key, previous.version))
            except db.ConversationBusy:
                continue  # 사용자가 이 대화를 쓰는 중이다. 다음 cron이나 다음 시작 때 이어받는다

    def catalog(self, session_id: str, user_id: str) -> list[dict]:
        with self.connections.connection() as conn:
            rows = conn.execute("""
                select g.posting_id, g.posting_json->>'company' as company,
                       g.posting_json->>'position' as position, g.source_url,
                       g.posting_json->>'raw_text' as body,
                       w.posting_id is not null as saved
                from proofit_private.greenhouse_postings g
                left join proofit_private.greenhouse_watches w
                  on w.posting_id=g.posting_id and w.session_id=%s and w.user_id=%s
                where coalesce((g.posting_json->>'deadline')::timestamptz, 'infinity') > now()
                order by company, position, g.posting_id
            """, (session_id, user_id)).fetchall()
        for row in rows:
            row.update(catalog_filters(row["position"], row.pop("body") or ""))
        return rows

    def evaluate(self, session_id: str, user_id: str, posting_id: str, *, save=False) -> AgentResponse | None:
        """최초 저장은 즉시 결과를 반환한다. 이후 정정으로 요건 판단이 바뀌었거나 ACTION이면 알림을 남긴다."""
        key = (session_id, user_id, posting_id)
        with db._locked(self.locks, session_id, db.thread_id(*key)):
            with self.connections.connection() as conn:
                if not conn.execute("select 1 from proofit_private.sessions where session_id=%s "
                                    "and expires_at > now()", (session_id,)).fetchone():
                    raise PermissionError("세션이 끝났어요.")
                row = conn.execute("select posting_json from proofit_private.greenhouse_postings "
                                   "where posting_id=%s", (posting_id,)).fetchone()
                if not row:
                    raise LookupError("등록되지 않은 공고입니다.")
                posting = Posting.model_validate(row["posting_json"])
                if save:
                    if posting.deadline and posting.deadline <= datetime.now(timezone.utc):
                        raise LookupError("마감된 공고입니다.")
                    conn.execute("insert into proofit_private.greenhouse_watches(session_id,user_id,posting_id) "
                                 "values (%s,%s,%s) on conflict do nothing", key)
                watch = conn.execute("select evaluated_version from proofit_private.greenhouse_watches "
                                     "where session_id=%s and user_id=%s and posting_id=%s", key).fetchone()
            if not watch or watch["evaluated_version"] >= posting.version:
                return None

            def load(state: AgentState) -> AgentState:
                return {"posting": posting,
                        "changed_requirement_ids": changed_requirement_ids(state["previous_posting"], posting)}

            graph = Orchestrator(replace(self.agents, posting=load), self.outbox, self.saver)
            state = graph.state(*key) or {}
            previous = state.get("done_posting")
            if previous and previous.version >= posting.version:
                # 체크포인트 기록 후 알림 트랜잭션 전에 중단된 경우 모델을 다시 호출하지 않는다.
                if previous != posting:
                    raise ValueError("저장된 공고와 Greenhouse 버전이 충돌합니다.")
                response, changes = state["response"], None  # 이전 상태는 이미 덮였다. ACTION일 때만 알린다
            else:
                profile = self.profiles.get(session_id, user_id)
                event = Event(event_id=f"greenhouse-{posting.version}", type=EventType.POSTING_RECEIVED,
                              session_id=session_id, user_id=user_id, posting_id=posting_id,
                              posting_version=posting.version, evidence_hash=hash_evidence(profile.evidence),
                              received_at=datetime.now(timezone.utc))
                response = graph.handle(event)
                after = graph.state(*key) or {}
                done = after.get("done_posting")
                changes = judgment_changes(state, after)
                if done != posting:
                    # 에이전트 실패로 되돌린 HOLD는 처리 완료가 아니다.
                    raise EvaluationPending("다음 수집 주기에 공고를 다시 평가합니다.")
            with self.connections.connection() as conn, conn.transaction():
                conn.execute("update proofit_private.greenhouse_watches set evaluated_version=%s "
                             "where session_id=%s and user_id=%s and posting_id=%s", (posting.version, *key))
                if watch["evaluated_version"] and (changes or response.decision == Decision.ACTION):
                    self._alert(conn, key, posting, response, changes, cause="posting")
            return response

    @staticmethod
    def _alert(conn, key: tuple[str, str, str], posting: Posting, response: AgentResponse, changes: dict | None,
               *, cause: str) -> None:
        """저장한(구독 중인) 공고에만 사건마다 한 번 남긴다. 끝난 세션과 마감된 공고는 건너뛴다."""
        conn.execute("""
            insert into proofit_private.greenhouse_alerts
                (session_id,user_id,posting_id,version,event_id,cause,company,position,reason,decision,changes)
            select w.session_id,w.user_id,w.posting_id,%s,%s,%s,%s,%s,%s,%s,%s
            from proofit_private.greenhouse_watches w join proofit_private.sessions s using (session_id)
            where w.session_id=%s and w.user_id=%s and w.posting_id=%s and s.expires_at > now()
              and coalesce(%s::timestamptz,'infinity') > now()
            on conflict do nothing
        """, (posting.version, response.event_id, cause, posting.company, posting.position, response.reason,
              response.decision.value, Jsonb(changes or {}), *key, posting.deadline))

    def reassessed(self, event: Event, before: AgentState, after: AgentState, response: AgentResponse) -> None:
        """작업물 추가로 다시 본 보류 공고(SavedPostings.reassess)에서 요건 판단이 바뀌었으면 알린다.

        저장하지 않은 공고나 붙여넣은 공고는 구독이 없어 남지 않는다. 대화 잠금 안에서 부른다.
        """
        if not event.posting_id.startswith("greenhouse-") or not (changes := judgment_changes(before, after)):
            return
        posting = after.get("done_posting") or after.get("posting")
        if not posting:
            return
        with self.connections.connection() as conn:
            self._alert(conn, (event.session_id, event.user_id, event.posting_id), posting, response, changes,
                        cause="work")

    def stale(self, session_id: str, user_id: str, posting_id: str, conn=None) -> bool:
        """수집한 최신 버전을 이 대화가 아직 평가하지 않았으면 True다.

        수집과 재평가 사이에 이전 버전의 문장을 승인하면 바뀐 공고에 지원하게 된다. 그동안은 승인을 막는다.
        """
        if not posting_id.startswith("greenhouse-"):
            return False
        if conn is None:
            with self.connections.connection() as conn:
                return self.stale(session_id, user_id, posting_id, conn)
        row = conn.execute("select (posting_json->>'version')::int as version "
                           "from proofit_private.greenhouse_postings where posting_id=%s", (posting_id,)).fetchone()
        if not row:
            return False
        graph = Orchestrator(self.agents, self.outbox, self.saver)
        done = (graph.state(session_id, user_id, posting_id) or {}).get("done_posting")
        return done is not None and done.version < row["version"]

    @contextmanager
    def approving(self, session_id: str, user_id: str, posting_id: str) -> Iterator[bool]:
        """승인 요청 동안 수집(sync_posting)과 같은 공고 잠금을 쥔다. 값은 stale()이다.

        확인부터 모의 지원함 기록까지 새 버전이 커밋되지 못한다. 새 버전은 승인이 끝난 뒤 들어오고,
        먼저 커밋된 새 버전은 이 확인에서 걸린다. 수집은 그동안 이 공고에서만 기다린다.
        기다리는 요청은 연결을 돌려주고 다시 시도한다. 연결을 쥔 채 기다리면 작은 풀이 바닥난다.
        """
        deadline = time.monotonic() + db.LOCK_WAIT.total_seconds()
        while True:
            with self.connections.connection() as conn, conn.transaction():
                if conn.execute("select pg_try_advisory_xact_lock(hashtextextended(%s, 38)) as ok",
                                (posting_id,)).fetchone()["ok"]:
                    yield self.stale(session_id, user_id, posting_id, conn)
                    return
            if time.monotonic() > deadline:
                raise db.ConversationBusy("같은 공고의 앞 요청이 아직 처리 중이에요.")
            time.sleep(0.2)

    def pending(self) -> int:
        """수집 성공 여부와 독립적으로 사용자별 미처리 버전을 찾는다."""
        with self.connections.connection() as conn:
            rows = conn.execute("""
                select w.session_id, w.user_id, w.posting_id
                from proofit_private.greenhouse_watches w
                join proofit_private.sessions s using (session_id)
                join proofit_private.greenhouse_postings g using (posting_id)
                where s.expires_at > now() and w.evaluated_version < (g.posting_json->>'version')::int
                order by w.posting_id, w.session_id, w.user_id
            """).fetchall()
        failures = 0
        for row in rows:
            try:
                self.evaluate(**row)
            except Exception as error:
                failures += 1
                log.warning("공고 %s 재평가 실패 (%s)", row["posting_id"], type(error).__name__)
        return failures

    def alerts(self, session_id: str, user_id: str) -> list[dict]:
        with self.connections.connection() as conn:
            return conn.execute("""
                select id, posting_id, company, position, version, cause, reason, decision, changes,
                       created_at, read_at
                from proofit_private.greenhouse_alerts
                where session_id=%s and user_id=%s order by id desc
            """, (session_id, user_id)).fetchall()

    def read(self, session_id: str, user_id: str, alert_id: int) -> bool:
        with self.connections.connection() as conn:
            return bool(conn.execute("update proofit_private.greenhouse_alerts set read_at=coalesce(read_at,now()) "
                                     "where session_id=%s and user_id=%s and id=%s",
                                     (session_id, user_id, alert_id)).rowcount)
