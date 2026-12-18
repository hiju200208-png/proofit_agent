"""새 작업 감지(#118)를 PostgreSQL 저장소로 확인한다. TEST_DATABASE_URL(지워도 되는 localhost DB)이 있어야 돈다."""
import os
import threading
import unittest
from datetime import timedelta
from pathlib import Path
from urllib.parse import urlsplit

from backend.tests.test_github_watch import START, USER, World, mine

URL = os.environ.get("TEST_DATABASE_URL", "")
LOCAL = urlsplit(URL).hostname in ("localhost", "127.0.0.1", "::1")
MIGRATIONS = sorted((Path(__file__).resolve().parents[2] / "supabase" / "migrations").glob("*.sql"))

if URL and LOCAL:
    import psycopg

    from backend.app import db
    from backend.app.services.github_watch import GitHubWatch, PostgresWatches, Watch
    from backend.app.services.profiles import PostgresProfiles
    from backend.app.services.works import Works


def setUpModule():
    if not URL:
        raise unittest.SkipTest("TEST_DATABASE_URL이 없어 PostgreSQL 테스트를 건너뛴다.")
    if not LOCAL:
        raise unittest.SkipTest("TEST_DATABASE_URL은 지워도 되는 localhost DB만 받는다.")
    global POOL, LOCKS
    with psycopg.connect(URL, autocommit=True) as conn:
        conn.execute("drop schema if exists proofit_private cascade")
        for path in MIGRATIONS:
            conn.execute(path.read_text(encoding="utf-8"))
    POOL, LOCKS = db.pool(URL), db.pool(URL, max_size=4)


def tearDownModule():
    for name in ("POOL", "LOCKS"):
        if name in globals():
            globals()[name].close()


class PostgresWatchesTest(unittest.TestCase):
    def setUp(self):
        with POOL.connection() as conn:
            conn.execute("truncate sessions, profiles cascade")
            conn.execute("insert into sessions(session_id, expires_at) values ('s', now()+interval '1 day'),"
                         " ('old', now()-interval '1 day')")
        self.watches = PostgresWatches(POOL, LOCKS)
        self.world = World()
        self.world.push("org/team-app", mine("1"))
        self.now = START
        self.profiles = PostgresProfiles(POOL)
        github = self.world.github()
        self.works = Works(self.profiles, github, lambda: self.now)
        self.watch = GitHubWatch(self.watches, self.profiles, self.works, github, now=lambda: self.now)

    def watched(self, key, at=START):
        self.watches.put(key, Watch(login="me", author_id="github:1", checked_at=at))

    def test_put_get_and_keys_skip_expired_sessions(self):
        self.watched(("s", "b"), START)
        self.watched(("s", "a"), START + timedelta(hours=1))
        self.watched(("old", "a"))
        self.watched(("gone", "a"))  # 세션 행이 없으면 만들지 않는다
        self.assertEqual(self.watches.keys(), [("s", "b"), ("s", "a")])
        self.assertEqual(self.watches.keys(1), [("s", "b")])
        self.assertEqual(self.watches.get(("s", "a")).checked_at, START + timedelta(hours=1))
        self.assertIsNone(self.watches.get(("gone", "a")))

    def test_failed_attempt_moves_to_the_back_without_changing_the_watch(self):
        self.watched(("s", "a"), START)
        self.watched(("s", "b"), START + timedelta(hours=1))
        before = self.watches.get(("s", "a"))
        self.watches.attempted(("s", "a"), START + timedelta(hours=2))
        self.assertEqual(self.watches.keys(), [("s", "b"), ("s", "a")])
        self.assertEqual(self.watches.get(("s", "a")), before)

    def test_session_delete_removes_the_watch(self):
        self.watched(USER)
        db.delete_session(POOL, LOCKS, "s")
        self.assertIsNone(self.watches.get(USER))

    def test_claim_is_exclusive_across_connections(self):
        with self.watches.claim(USER) as first:
            seen = []

            def other():
                with self.watches.claim(USER) as ok:
                    seen.append(ok)

            thread = threading.Thread(target=other)
            thread.start()
            thread.join()
            self.assertEqual((first, seen), (True, [False]))
        with self.watches.claim(USER) as again:
            self.assertTrue(again)

    def test_waiting_claim_gets_the_lock_once_it_is_free(self):
        """#131 리뷰: 등록은 돌고 있는 확인을 기다린다. 너무 오래 걸리면 포기한다."""
        from unittest import mock

        from backend.app.services import github_watch

        seen = []

        def other(wait_for):
            with self.watches.claim(USER, wait=True) as ok:
                seen.append(ok)

        with mock.patch.object(github_watch, "WAIT", timedelta(milliseconds=200)):
            with self.watches.claim(USER):
                thread = threading.Thread(target=other, args=(None,))
                thread.start()
                thread.join(5)
            self.assertEqual(seen, [False])
        with self.watches.claim(USER):
            thread = threading.Thread(target=other, args=(None,))
            thread.start()
            thread.join(0.3)
            self.assertTrue(thread.is_alive())  # 기다리는 중이다
        thread.join(5)
        self.assertEqual(seen, [False, True])

    def test_check_saves_evidence_and_moves_position(self):
        found = self.works.fetch_profile(*USER, "me", ["org/team-app"])
        self.works.save(*USER, found)
        self.watch.register(*USER, found.profile, found.chosen)
        self.world.push("org/team-app", mine("2"))
        self.now += timedelta(minutes=30)
        self.world.clock = max(self.world.clock, self.now)
        self.assertEqual(self.watch.check(*USER).added, [f"org/team-app@{'2' * 40}"])
        self.assertEqual(self.watch.check(*USER).added, [])
        self.assertEqual(len(self.profiles.get(*USER).evidence), 2)
        self.assertEqual(self.watches.get(USER).checked_at, self.now)


if __name__ == "__main__":
    unittest.main()
