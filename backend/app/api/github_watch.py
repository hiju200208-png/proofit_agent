"""등록한 GitHub 프로필의 정기 확인(#118). Vercel cron이 GET /api/cron/github를 부른다(vercel.json).

Greenhouse cron(api/greenhouse.py)과 같은 CRON_SECRET으로 확인한다. 함수가 따로라 서로의 시간 한도를 쓰지 않는다.
- 오래 확인하지 않은 사용자부터 CRON_USERS명을 확인한다. 나머지는 다음 cron이 한다
- 새 근거를 저장하면 같은 트랜잭션에서 재평가가 예약된다(profiles.on_work). 남은 재평가를 몇 개 이어서 돌리고,
  나머지는 화면의 상태 조회나 다음 cron이 이어받는다
- 같은 사용자의 확인은 채팅 요청과 겹쳐도 한 번만 돈다(GitHubWatch.check)
"""
import logging
import os
import secrets

import psycopg
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from backend.app import db
from backend.app.api.work_jobs import hold
from backend.app.services.github_watch import NotWatching

log = logging.getLogger(__name__)
CRON_USERS = 20  # cron 한 번에 확인할 사용자 수. 사용자마다 GitHub 요청이 보통 1~수십 번이다
CRON_JOBS = 3  # cron 한 번에 이어서 돌릴 남은 작업물 재평가 수. Greenhouse cron과 같다


def authorized(request: Request) -> bool:
    token = os.getenv("CRON_SECRET", "")
    auth = request.headers.get("authorization", "")
    return bool(token) and secrets.compare_digest(auth.encode(), f"Bearer {token}".encode())


def check_all(app: FastAPI, limit: int = CRON_USERS) -> dict:
    """확인 대상 사용자를 차례로 확인한다. 한 사용자의 실패가 다른 사용자를 막지 않는다."""
    watch, watches = app.state.github_watch, app.state.github_watches
    stats = {"checked": 0, "added": 0, "failures": 0}
    for key in watches.keys(limit):
        try:
            checked = watch.check(*key)
        except (db.SessionGone, NotWatching):
            continue  # 그사이 초기화된 세션이다. 행은 세션과 함께 지워진다
        except Exception as error:
            log.warning("GitHub 새 작업 확인 실패 (%s)", type(error).__name__)
            stats["failures"] += 1
            continue
        stats["checked"] += not checked.running
        stats["added"] += len(checked.added)
    return stats


def install(app: FastAPI, url: str) -> None:
    @app.get("/api/cron/github", include_in_schema=False)
    def cron(request: Request):
        if not authorized(request):
            raise HTTPException(401)
        # cron이 겹쳐 불려도 한 번만 돈다. Greenhouse cron(80, 1)과 다른 잠금이다
        with psycopg.connect(url, connect_timeout=10) as lock:
            if not lock.execute("select pg_try_advisory_xact_lock(80, 2)").fetchone()[0]:
                return {"skipped": True}
            hold(lock)
            stats = check_all(app)
            for key in app.state.work_jobs.pending()[:CRON_JOBS]:
                try:
                    app.state.run_work_job(key)
                except Exception as error:
                    log.warning("남은 작업물 재평가 실패 (%s)", type(error).__name__)
                    stats["failures"] += 1
        # Vercel cron은 실패를 다시 부르지 않는다. 503은 로그에 남기는 표시이고, 재시도는 다음 cron이다
        return JSONResponse(stats, status_code=503 if stats["failures"] else 200)
