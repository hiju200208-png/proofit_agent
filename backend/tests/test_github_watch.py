"""등록한 프로필의 새 작업 감지(#118, S08·S02). GitHub의 공개 활동 목록·비교·커밋 상세를 흉내 낸다."""
import json
import os
import threading
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from backend.app.api import github_watch as github_watch_routes
from backend.app.api.live import create_live_app
from backend.app.services import github_watch
from backend.app.services.github_watch import GitHubWatch, MemoryWatches, NotWatching
from backend.app.services.profiles import MemoryProfiles
from backend.app.services.works import Works
from backend.app.tools.github import ZERO, GitHub, GitHubError
from backend.tests.test_github import commit
from contracts import EvidenceKind

ME, MATE = {"id": 1, "login": "me"}, {"id": 2, "login": "mate"}
USER = "s", "guest"
START = datetime(2026, 12, 18, tzinfo=timezone.utc)


class World:
    """GitHub 흉내. repos는 저장소마다 커밋을 오래된 것부터 쌓는다. events는 최근 것부터다."""

    def __init__(self):
        self.repos: dict[str, list[dict]] = {}
        self.private: set[str] = set()
        self.events: list[dict] = []
        self.requests: list[str] = []
        self.clock = START - timedelta(days=1)
        self.count = 0
        self.compare_cap = 250  # GitHub 비교는 커밋 250개까지만 준다

    def event(self, kind="WatchEvent", repo="me/side", late=None, **payload):
        """late를 주면 그만큼 앞선 시각의 활동이 지금 나타난다(GitHub 목록 지연)."""
        self.clock += timedelta(minutes=1)
        self.count += 1
        # 실제처럼 활동 종류마다 번호 체계가 달라 ID가 시간 순서와 맞지 않는다
        event_id = str((30_000_000_000 if kind == "PushEvent" else 20_000_000_000) + self.count)
        at = self.clock - (late or timedelta())
        self.events.append({"id": event_id, "type": kind, "public": True, "repo": {"name": repo},
                            "payload": payload, "created_at": at.strftime("%Y-%m-%dT%H:%M:%SZ")})
        self.events.sort(key=lambda e: e["created_at"], reverse=True)

    def push(self, repo, *commits, before=None, late=None, branch=False):
        """커밋을 쌓고 push 활동을 남긴다. before를 주지 않으면 앞 커밋이 before다.

        branch면 기능 브랜치 커밋이다. 기본 브랜치 목록과 기여 수에는 나오지 않고, 비교·상세·head 목록에만 나온다.
        """
        listed = self.repos.setdefault(repo, [])
        if before is None:
            before = listed[-1]["sha"] if listed else ZERO
        for c in commits:
            c["_branch"] = branch
        listed += commits
        self.event("PushEvent", repo, late=late, ref="refs/heads/main", before=before, head=commits[-1]["sha"])

    def handle(self, request):
        path, params = request.url.path, request.url.params
        self.requests.append(path)
        if path == "/users/me/events/public":
            page, size = int(params.get("page", 1)), int(params.get("per_page", 30))
            items = self.events[(page - 1) * size:page * size][:300]
            more = page * size < min(len(self.events), 300)
            headers = {"link": f'<https://api.github.com{path}?per_page={size}&page={page + 1}>; rel="next"'} if more else {}
            return httpx.Response(200, json=items, headers=headers)
        if path == "/user/1":
            return httpx.Response(200, json={"login": "me", "id": 1})
        if path == "/graphql":
            found = [{"repository": {"nameWithOwner": name, "isPrivate": name in self.private},
                      "contributions": {"totalCount": sum(c["author"] == ME and not c.get("_branch")
                                                          for c in commits)}}
                     for name, commits in self.repos.items()]
            return httpx.Response(200, json={"data": {"user": {"databaseId": 1, "login": "me", "contributionsCollection": {
                "commitContributionsByRepository": found}}}})
        for name, commits in self.repos.items():
            shas = [c["sha"] for c in commits]
            if path == f"/repos/{name}":
                return httpx.Response(200, json={"private": name in self.private, "full_name": name})
            if path.startswith(f"/repos/{name}/compare/"):
                before, head = path.rsplit("/", 1)[1].split("...")
                if before not in shas or head not in shas:
                    return httpx.Response(404)
                between = commits[shas.index(before) + 1:shas.index(head) + 1]
                return httpx.Response(200, json={"total_commits": len(between), "commits": between[:self.compare_cap]})
            if path == f"/repos/{name}/commits":
                upto = (commits[:shas.index(params["sha"]) + 1] if params.get("sha") in shas
                        else [c for c in commits if not c.get("_branch")])
                author, since = params.get("author"), params.get("since", "")
                listed = [c for c in reversed(upto) if (c["author"] or {}).get("login") == author
                          and c["commit"]["author"].get("date", "9999") >= since]
                return httpx.Response(200, json=listed)
            for c in commits:
                if path == f"/repos/{name}/commits/{c['sha']}":
                    return httpx.Response(200, json=c)
        return httpx.Response(404)

    def github(self, token="t"):
        return GitHub(token, httpx.MockTransport(self.handle))


def mine(sha, message="feat: 새 작업"):
    return commit(sha, message, account=ME)


class WatchTest(unittest.TestCase):
    def setUp(self):
        self.world = World()
        self.world.push("org/team-app", mine("1", "feat: 등록 전 작업"))
        self.world.push("me/side", mine("2", "feat: 개인 작업"))
        self.world.push("me/old", mine("3", "chore: 고르지 않은 저장소"))
        self.now = START
        self.profiles = MemoryProfiles()
        github = self.world.github()
        self.works = Works(self.profiles, github, lambda: self.now)
        self.watches = MemoryWatches()
        self.watch = GitHubWatch(self.watches, self.profiles, self.works, github, now=lambda: self.now)

    def register(self, repos=("org/team-app", "me/side")):
        self.works.add_profile(*USER, "me", list(repos))
        found = self.works.fetch_profile(*USER, "me", list(repos), pending=[])
        self.watch.register(*USER, found.profile, found.chosen)

    def check(self):
        self.now += timedelta(minutes=30)
        self.world.clock = max(self.world.clock, self.now)
        return self.watch.check(*USER)

    def ids(self):
        return [e.evidence_id for e in self.profiles.get(*USER).evidence]

    def test_new_push_after_registration_is_added_once(self):
        """S08: 등록 뒤 push한 본인 커밋이 다음 확인에서 근거로 들어간다. S02: 다시 확인하면 0건이다."""
        self.register()
        self.assertEqual(self.check().added, [])  # 등록 전 push는 다시 보지 않는다
        self.world.push("org/team-app", mine("4"), mine("5"))
        checked = self.check()
        self.assertEqual(checked.added, [f"org/team-app@{'4' * 40}", f"org/team-app@{'5' * 40}"])
        self.assertIsNotNone(checked.result)
        again = self.check()
        self.assertEqual((again.added, again.result), ([], None))
        self.assertEqual(len(self.ids()), 4)

    def test_team_commits_in_the_same_push_stay_out(self):
        """S09: develop을 받아 push하면 팀원 커밋도 비교에 섞이지만 본인 커밋만 들어간다."""
        self.register()
        team = commit("6", "docs: 팀원 작업", account=MATE, email="mate@example.com", name="팀원")
        self.world.push("org/team-app", team, mine("7"))
        self.assertEqual(self.check().added, [f"org/team-app@{'7' * 40}"])
        self.assertNotIn(f"/repos/org/team-app/commits/{'6' * 40}", self.world.requests)
        self.assertEqual({e.author_id for e in self.profiles.get(*USER).evidence}, {"github:1"})

    def test_late_activity_is_found_and_pushes_are_not_compared_twice(self):
        """GitHub 목록에 몇 시간 늦게 나타난 push도 잡는다. 겹쳐 읽은 push는 다시 비교하지 않는다."""
        self.register()
        self.world.push("me/side", mine("4"))
        self.assertEqual(len(self.check().added), 1)
        self.world.push("org/team-app", mine("5"), late=timedelta(hours=2))
        self.world.requests.clear()
        self.assertEqual(self.check().added, [f"org/team-app@{'5' * 40}"])
        self.assertEqual(len([p for p in self.world.requests if "/compare/" in p]), 1)

    def test_unchosen_repo_is_skipped_but_new_repo_is_added(self):
        self.register()
        self.world.push("me/old", mine("8"))
        self.world.push("me/brand-new", mine("9"))
        self.assertEqual(self.check().added, [f"me/brand-new@{'9' * 40}"])
        self.assertFalse([p for p in self.world.requests if p.startswith("/repos/me/old/")])

    def test_new_branch_reads_commits_from_head(self):
        self.register()
        branch = mine("a", "feat: 기능 브랜치")
        self.world.push("me/side", branch, before=ZERO)
        self.assertEqual(self.check().added, [f"me/side@{'a' * 40}"])

    def test_force_push_with_missing_before_falls_back_to_head(self):
        self.register()
        self.world.push("me/side", mine("b"), before="f" * 40)
        self.assertEqual(self.check().added, [f"me/side@{'b' * 40}"])

    def test_repo_made_private_after_push_is_not_read(self):
        self.register()
        self.world.push("me/side", mine("c"))
        self.world.private.add("me/side")
        self.assertEqual(self.check().added, [])
        self.assertNotIn(f"/repos/me/side/commits/{'c' * 40}", self.world.requests)

    def test_gap_in_activity_rescans_contributions(self):
        """활동 목록 300건을 넘기면 마지막 확인 위치가 잘린다. 기여 목록으로 확인 시점 이후 커밋을 다시 훑는다."""
        self.register()
        late = mine("d")
        late["commit"]["author"]["date"] = (START + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.world.push("me/side", late)
        for _ in range(300):
            self.world.event()
        self.assertEqual(self.check().added, [f"me/side@{'d' * 40}"])
        self.assertIn("/graphql", self.world.requests)

    def test_long_unchecked_watch_rescans_contributions(self):
        self.register()
        self.now += timedelta(days=github_watch.EVENT_DAYS)
        self.world.requests.clear()
        self.check()
        self.assertIn("/graphql", self.world.requests)

    def test_over_the_limit_continues_on_next_check(self):
        self.register()
        self.world.push("org/team-app", mine("4"), mine("5"), mine("6"))
        with mock.patch.object(github_watch, "MAX_PICKED", 2):
            first = self.check()
            self.assertEqual((len(first.added), first.left), (2, 1))
            self.world.requests.clear()
            second = self.check()
        self.assertEqual((second.added, second.left), ([f"org/team-app@{'6' * 40}"], 0))
        self.assertFalse([p for p in self.world.requests if "/compare/" in p])  # 남은 커밋은 다시 비교하지 않는다

    def test_new_branch_does_not_bring_back_commits_from_before_registration(self):
        """#131 리뷰: 등록이 1년 기준으로 뺀 옛 커밋이 새 브랜치 push 한 번에 새 작업으로 들어오지 않는다."""
        old = mine("0", "feat: 2024년 작업")
        old["commit"]["author"]["date"] = "2024-01-01T00:00:00Z"
        self.world.repos["me/side"].insert(0, old)
        self.register()
        self.assertNotIn(f"me/side@{'0' * 40}", self.ids())
        self.world.push("me/side", mine("a"), before=ZERO)
        self.assertEqual(self.check().added, [f"me/side@{'a' * 40}"])
        # 비교로 받은 커밋도 작성 시각으로 거른다
        self.world.push("me/side", old | {"sha": "9" * 40}, mine("b"))
        self.assertEqual(self.check().added, [f"me/side@{'b' * 40}"])

    def test_truncated_comparison_reads_the_rest_from_head(self):
        """#131 리뷰: 비교가 250개에서 잘리면 나머지를 head에서 이어 읽는다."""
        self.register()
        self.world.compare_cap = 1
        self.world.push("org/team-app", mine("4"), mine("5"), mine("6"))
        self.assertEqual(sorted(self.check().added), [f"org/team-app@{c * 40}" for c in "456"])

    def test_cut_off_activity_still_handles_the_pushes_it_read(self):
        """#131 리뷰: 활동 목록이 끊겨도 받은 push는 처리한다. 기여 목록은 기능 브랜치 커밋을 세지 않는다."""
        self.register()
        for _ in range(300):
            self.world.event()
        self.world.push("me/side", mine("c", "feat: 기능 브랜치"), before=ZERO, branch=True)
        self.assertEqual(self.check().added, [f"me/side@{'c' * 40}"])
        self.assertIn("/graphql", self.world.requests)  # 끊긴 구간은 기여 목록으로 다시 훑는다

    def test_renamed_account_is_found_by_its_number(self):
        """#131 리뷰: 계정 이름을 바꾸면 옛 이름의 활동 목록이 없다. 작성자 번호로 지금 이름을 찾아 이어 본다."""
        self.register()
        self.watches.put(USER, self.watches.get(USER).model_copy(update={"login": "old-name"}))
        self.world.push("me/side", mine("d"))
        self.assertEqual(self.check().added, [f"me/side@{'d' * 40}"])
        self.assertEqual(self.watches.get(USER).login, "me")

    def test_failed_check_moves_to_the_back_of_the_queue(self):
        """#131 리뷰: 실패해도 시도 시각을 남겨 다음 정기 확인이 다른 사용자부터 본다. 확인 위치는 그대로다."""
        self.register()
        other = ("s", "other")
        self.watches.put(other, self.watches.get(USER).model_copy(update={"checked_at": START + timedelta(minutes=10)}))
        broken = self.watches.get(USER).model_copy(update={"login": "nobody", "author_id": "github:999"})
        self.watches.put(USER, broken)
        self.assertEqual(self.watches.keys(1), [USER])
        with self.assertRaises(GitHubError):
            self.check()
        self.assertEqual(self.watches.keys(1), [other])
        self.assertEqual(self.watches.get(USER), broken)

    def test_registering_during_a_check_waits_and_keeps_the_new_choice(self):
        """#131 리뷰: 확인 도중 저장소 선택을 바꿔 다시 등록해도, 확인이 끝난 뒤 바꾼 선택이 남는다."""
        self.register(("org/team-app", "me/side"))
        found = self.works.fetch_profile(*USER, "me", ["org/team-app"], pending=[])
        reading, release = threading.Event(), threading.Event()
        pushes = self.watch._github.pushes

        def slow(*args):
            reading.set()
            release.wait(5)
            return pushes(*args)

        self.now += timedelta(minutes=30)
        with patch.object(self.watch._github, "pushes", slow):
            checking = threading.Thread(target=self.watch.check, args=USER)
            checking.start()
            reading.wait(5)  # 확인이 활동 목록을 읽는 중이다
            registering = threading.Thread(target=self.watch.register, args=(*USER, found.profile, found.chosen))
            registering.start()
            registering.join(0.2)
            self.assertTrue(registering.is_alive())  # 등록은 버려지지 않고 확인이 끝나기를 기다린다
            release.set()
            checking.join(5)
            registering.join(5)
        self.assertEqual(self.watches.get(USER).excluded, ["me/old", "me/side"])
        self.world.push("me/side", mine("e"))
        self.world.push("org/team-app", mine("f"))
        self.assertEqual(self.check().added, [f"org/team-app@{'f' * 40}"])  # 제외한 저장소의 커밋은 들어오지 않는다

    def test_registration_gives_up_after_waiting(self):
        self.register()
        found = self.works.fetch_profile(*USER, "me", ["org/team-app"], pending=[])
        with mock.patch.object(github_watch, "WAIT", timedelta(milliseconds=50)), self.watches.claim(USER):
            with self.assertRaises(GitHubError):
                self.watch.register(*USER, found.profile, found.chosen)
        self.assertEqual(self.watches.get(USER).excluded, ["me/old"])  # 등록 전 선택 그대로다

    def test_one_check_at_a_time_per_user(self):
        self.register()
        with self.watches.claim(USER):
            self.assertTrue(self.watch.check(*USER).running)
        self.assertFalse(self.watch.check(*USER).running)

    def test_check_without_registration(self):
        with self.assertRaises(NotWatching):
            self.watch.check(*USER)

    def test_registering_again_keeps_position_and_updates_repos(self):
        self.register()
        before = self.watches.get(USER).last_event_at
        self.register(("org/team-app", "me/side", "me/old"))
        watch = self.watches.get(USER)
        self.assertEqual((watch.last_event_at, watch.excluded), (before, []))
        self.world.push("me/old", mine("e"))
        self.assertEqual(self.check().added, [f"me/old@{'e' * 40}"])

    def test_session_gone_keeps_the_position(self):
        """저장하지 못하면 확인 위치를 옮기지 않는다. 다음 확인이 같은 push를 다시 본다."""
        def gone(*_):
            raise RuntimeError("세션 없음")
        self.register()
        before = self.watches.get(USER).last_event_at
        self.world.push("me/side", mine("f"))
        watch = GitHubWatch(self.watches, self.profiles, self.works, self.world.github(), guard=gone)
        with self.assertRaises(RuntimeError):
            watch.check(*USER)
        self.assertEqual(self.watches.get(USER).last_event_at, before)
        self.assertEqual(self.check().added, [f"me/side@{'f' * 40}"])


class CronTest(WatchTest):
    def app(self):
        return SimpleNamespace(state=SimpleNamespace(github_watch=self.watch, github_watches=self.watches))

    def test_check_all_continues_past_failures(self):
        self.register()
        self.watches.put(("s", "broken"), self.watches.get(USER).model_copy(update={"login": "nobody", "author_id": "github:999"}))
        self.world.push("org/team-app", mine("4"))
        self.now += timedelta(minutes=30)
        self.world.clock = self.now
        stats = github_watch_routes.check_all(self.app())
        self.assertEqual(stats, {"checked": 1, "added": 1, "failures": 1})

    def test_cron_needs_the_secret(self):
        def request(auth):
            return SimpleNamespace(headers={"authorization": auth} if auth else {})
        with patch.dict(os.environ, CRON_SECRET="secret"):
            self.assertTrue(github_watch_routes.authorized(request("Bearer secret")))
            self.assertFalse(github_watch_routes.authorized(request("Bearer wrong")))
            self.assertFalse(github_watch_routes.authorized(request(None)))
        with patch.dict(os.environ, CRON_SECRET=""):
            self.assertFalse(github_watch_routes.authorized(request("Bearer ")))


class WatchApiTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, DATABASE_URL="", COOKIE_SECURE="0"))
        self.world = World()
        self.world.push("org/team-app", mine("1"))
        self.enterContext(patch("backend.app.api.live.GitHub", return_value=self.world.github()))
        self.client = self.enterContext(TestClient(create_live_app()))
        self.client.post("/api/session")

    def test_check_after_profile_registration(self):
        check = "/api/users/guest/works/github/check"
        self.assertEqual(self.client.post(check).status_code, 422)  # 프로필을 등록하지 않았다
        self.client.post("/api/users/guest/works/github/profile", json={"url": "me", "repos": ["org/team-app"]})
        self.assertEqual(self.client.post(check).json(),
                         {"added": 0, "left": 0, "running": False, "reassessing": False})
        self.world.push("org/team-app", mine("2"))
        answer = self.client.post(check).json()
        self.assertEqual((answer["added"], answer["reassessing"]), (1, True))
        self.assertEqual(self.client.post(check).json()["added"], 0)
        listed = self.client.get("/api/users/guest/works").json()
        self.assertEqual(len(listed), 2)

    def test_failed_registration_is_reported_and_commits_stay(self):
        """#131 리뷰: 감지 등록이 실패하면 숨기지 않고 알린다. 넣은 커밋은 남고, 다시 넣으면 등록만 다시 한다."""
        app = self.client.app
        body = {"url": "me", "repos": ["org/team-app"]}
        failing = GitHubError("새 작업을 확인하는 중이에요. 잠시 후 프로필을 다시 등록해 주세요.")
        with patch.object(app.state.github_watch, "_register", side_effect=failing):
            answer = self.client.post("/api/users/guest/works/github/profile", json=body)
        self.assertEqual((answer.status_code, answer.json()["detail"]), (422, str(failing)))
        self.assertEqual(len(self.client.get("/api/users/guest/works").json()), 1)
        again = self.client.post("/api/users/guest/works/github/profile", json=body)
        self.assertEqual((again.status_code, again.json()["evidence_ids"]), (200, []))
        self.assertEqual(self.client.post("/api/users/guest/works/github/check").status_code, 200)

    def test_continuing_rounds_do_not_register_again(self):
        self.client.post("/api/users/guest/works/github/profile", json={"url": "me", "repos": ["org/team-app"]})
        self.world.requests.clear()
        self.client.post("/api/users/guest/works/github/profile",
                         json={"url": "me", "repos": ["org/team-app"], "pending": []})
        self.assertNotIn("/users/me/events/public", self.world.requests)


if __name__ == "__main__":
    unittest.main()
