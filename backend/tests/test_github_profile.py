"""GitHub 프로필 등록(#116, S08). 계정이 커밋한 공개 저장소에서 그 계정의 커밋만 근거로 넣는다. GitHub는 흉내 낸다."""
import json
import os
import unittest
from datetime import datetime, timezone
from unittest import mock
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from backend.app.api.live import create_live_app
from backend.app.services import works
from backend.app.services.profiles import MemoryProfiles
from backend.app.services.works import Works
from backend.app.tools.github import GitHub, GitHubError, parse_profile
from backend.tests.test_github import commit
from contracts import EvidenceKind

NOW = datetime(2026, 12, 18, tzinfo=timezone.utc)
ME, MATE = {"id": 1, "login": "me"}, {"id": 2, "login": "mate"}
USER = "s", "guest"


def profile_github(repos, requests=None, token="t", private=(), filter_author=True, user=ME):
    """repos: 저장소 이름 → 커밋 목록. GraphQL 기여 목록은 me의 커밋 수로 만든다."""
    def handle(request):
        path = request.url.path
        if requests is not None:
            requests.append(path)
        if path == f"/users/{user['login']}/events/public":  # 새 작업 감지 등록(#118)이 지금 활동 위치를 읽는다
            return httpx.Response(200, json=[])
        if path == "/graphql":
            asked = json.loads(request.content)["variables"]["login"]
            if asked != user["login"]:
                return httpx.Response(200, json={"data": {"user": None}, "errors": [{"type": "NOT_FOUND"}]})
            found = [{"repository": {"nameWithOwner": name, "isPrivate": name in private},
                      "contributions": {"totalCount": sum(c["author"] == user for c in commits)}}
                     for name, commits in repos.items()]
            return httpx.Response(200, json={"data": {"user": {
                "databaseId": user["id"], "login": user["login"],
                "contributionsCollection": {"commitContributionsByRepository": found}}}})
        for name, commits in repos.items():
            if path == f"/repos/{name}":
                return httpx.Response(200, json={"private": name in private, "full_name": name})
            if path == f"/repos/{name}/commits":
                author, since = request.url.params.get("author"), request.url.params.get("since", "")
                listed = [c for c in commits if not filter_author or (c["author"] or {}).get("login") == author]
                listed = [c for c in listed if c["commit"]["author"].get("date", "9999") >= since]
                return httpx.Response(200, json=listed)
            for c in commits:
                if path == f"/repos/{name}/commits/{c['sha']}":
                    return httpx.Response(200, json=c)
        return httpx.Response(404)

    return GitHub(token, httpx.MockTransport(handle))


class ParseProfileTest(unittest.TestCase):
    def test_profile_urls_and_names(self):
        for text in ("https://github.com/me", "github.com/me/", " http://www.github.com/me?tab=repositories ",
                     "me", "@me"):
            with self.subTest(text):
                self.assertEqual(parse_profile(text), "me")

    def test_repo_links_are_not_profiles(self):
        for text in ("https://github.com/team/app", "https://github.com/team/app/commit/" + "a" * 40,
                     "https://gitlab.com/me", "-me", "me@example.com", ""):
            with self.subTest(text):
                self.assertIsNone(parse_profile(text))


class ProfileTest(unittest.TestCase):
    def setUp(self):
        self.mine = commit("b", "feat: 문서 처리", account=ME)
        self.team = commit("a", "docs: 팀 README", account=MATE, email="mate@example.com", name="팀원")
        self.side = commit("c", "feat: 개인 프로젝트", account=ME)
        self.merge = commit("d", "Merge pull request", account=ME, parents=2)
        self.repos = {"org/team-app": [self.team, self.mine, self.merge], "me/side": [self.side]}
        self.requests = []
        self.profiles = MemoryProfiles()
        self.works = Works(self.profiles, profile_github(self.repos, self.requests), lambda: NOW)

    def test_preview_lists_contributed_public_repos_with_org(self):
        found = self.works.preview_profile("https://github.com/me")
        self.assertEqual((found.login, found.author_id), ("me", "github:1"))
        self.assertEqual([(r.repo, r.commits) for r in found.repos], [("org/team-app", 2), ("me/side", 1)])

    def test_private_repos_are_left_out(self):
        app = Works(self.profiles, profile_github(self.repos, private={"me/side"}), lambda: NOW)
        self.assertEqual([r.repo for r in app.preview_profile("me").repos], ["org/team-app"])

    def test_needs_server_token_and_existing_account(self):
        with self.assertRaises(GitHubError):
            Works(self.profiles, profile_github(self.repos, token=None)).preview_profile("me")
        with self.assertRaises(GitHubError):
            self.works.preview_profile("someone-else")
        with self.assertRaises(GitHubError):
            self.works.preview_profile("https://github.com/team/app")  # 저장소 주소는 기존 경로로 넣는다

    def test_only_own_commits_from_chosen_repos(self):
        """S09: 팀원 커밋은 0건이다. 조직 저장소와 개인 저장소의 본인 커밋이 함께 들어간다."""
        added = self.works.add_profile(*USER, "me", ["org/team-app", "me/side"])
        profile = self.profiles.get(*USER)
        self.assertEqual(added.evidence_ids, [f"org/team-app@{self.mine['sha']}", f"me/side@{self.side['sha']}"])
        self.assertEqual({e.author_id for e in profile.evidence}, {"github:1"})
        self.assertEqual(profile.confirmed_author_ids, ["github:1"])
        self.assertTrue(all(e.kind == EvidenceKind.COMMIT for e in profile.evidence))
        self.assertNotIn(f"/repos/org/team-app/commits/{self.team['sha']}", self.requests)

    def test_team_commits_stay_out_even_if_github_does_not_filter(self):
        app = Works(self.profiles, profile_github(self.repos, filter_author=False), lambda: NOW)
        app.add_profile(*USER, "me", ["org/team-app"])
        self.assertEqual([e.author_id for e in self.profiles.get(*USER).evidence], ["github:1"])

    def test_unchosen_or_unknown_repos_are_not_read(self):
        self.works.add_profile(*USER, "me", ["ME/SIDE", "other/repo"])
        self.assertEqual([e.evidence_id for e in self.profiles.get(*USER).evidence], [f"me/side@{self.side['sha']}"])
        self.assertFalse(any(p.startswith("/repos/org/") or p.startswith("/repos/other/") for p in self.requests))
        with self.assertRaises(GitHubError):
            self.works.add_profile(*USER, "me", ["other/repo"])

    def test_limit_across_repos_then_continue_without_refetching(self):
        more = {"org/team-app": [commit(c, f"feat: {c}", account=ME) for c in "efg"],
                "me/side": [commit("h", "feat: h", account=ME)]}
        requests = []
        app = Works(self.profiles, profile_github(more, requests), lambda: NOW)
        with mock.patch.object(works, "MAX_PICKED", 2):
            first = app.add_profile(*USER, "me", ["org/team-app", "me/side"])
            requests.clear()
            second = app.add_profile(*USER, "me", ["org/team-app", "me/side"])
            third = app.add_profile(*USER, "me", ["org/team-app", "me/side"])
        self.assertEqual((len(first.evidence_ids), first.left), (2, 2))
        self.assertEqual((second.evidence_ids, second.left), ([f"org/team-app@{'g' * 40}", f"me/side@{'h' * 40}"], 0))
        self.assertEqual((third.evidence_ids, third.left), ([], 0))
        details = [p for p in requests if "/commits/" in p]
        self.assertEqual(details, [f"/repos/org/team-app/commits/{'g' * 40}", f"/repos/me/side/commits/{'h' * 40}"])

    def test_reads_only_last_year_like_the_repo_list(self):
        """#123 리뷰: 화면의 목록·커밋 수와 같은 최근 1년의 커밋만 넣는다."""
        old = commit("e", "feat: 2년 전 작업", account=ME)
        old["commit"]["author"]["date"] = "2024-12-01T00:00:00Z"
        recent = commit("f", "feat: 올해 작업", account=ME)
        recent["commit"]["author"]["date"] = "2026-06-01T00:00:00Z"
        requests = []
        github = profile_github({"me/side": [old, recent]})
        original = github._http.request

        def spy(method, url, **kwargs):
            requests.append((url, (kwargs.get("params") or {}).get("since")))
            return original(method, url, **kwargs)
        github._http.request = spy
        added = Works(self.profiles, github, lambda: NOW).add_profile(*USER, "me", ["me/side"])
        self.assertEqual(added.evidence_ids, [f"me/side@{'f' * 40}"])
        self.assertIn(("/repos/me/side/commits", "2025-12-18T00:00:00Z"), requests)

    def test_does_not_ask_again_whether_listed_repos_are_public(self):
        """#123 리뷰: 기여 목록에서 공개로 확인한 저장소는 저장소 정보를 다시 요청하지 않는다."""
        self.works.add_profile(*USER, "me", ["org/team-app", "me/side"])
        self.assertNotIn("/repos/org/team-app", self.requests)
        self.assertNotIn("/repos/me/side", self.requests)
        self.assertEqual(self.requests.count("/graphql"), 1)

    def test_pending_continues_without_reading_lists_again(self):
        """#123 리뷰: 넣지 못한 커밋을 돌려받으면 커밋 목록을 다시 읽지 않고 이어서 넣는다."""
        more = {"org/team-app": [commit(c, f"feat: {c}", account=ME) for c in "ef1"],
                "me/side": [commit("2", "feat: 2", account=ME)]}
        requests = []
        app = Works(self.profiles, profile_github(more, requests), lambda: NOW)
        repos = ["org/team-app", "me/side"]
        with mock.patch.object(works, "MAX_PICKED", 2):
            first = app.fetch_profile(*USER, "me", repos)
            app.save(*USER, first)
            requests.clear()
            second = app.fetch_profile(*USER, "me", repos, first.pending)
        self.assertEqual(first.pending, [f"org/team-app@{'1' * 40}", f"me/side@{'2' * 40}"])
        self.assertEqual(first.left, 2)
        self.assertEqual([e.evidence_id for e in second.items], first.pending)
        self.assertEqual((second.left, second.pending), (0, []))
        self.assertFalse([p for p in requests if p.endswith("/commits")])  # 목록은 다시 읽지 않는다

    def test_pending_from_screen_is_not_trusted(self):
        """화면이 보낸 pending에 남의 저장소·팀원 커밋·이상한 값이 있어도 본인 커밋만 들어간다."""
        pending = [f"org/team-app@{self.team['sha']}", f"other/repo@{'9' * 40}", "org/team-app@xyz",
                   f"ORG/TEAM-APP@{self.mine['sha']}", f"me/side@{self.mine['sha']}"]
        fetched = self.works.fetch_profile(*USER, "me", ["org/team-app"], pending)
        self.assertEqual([e.evidence_id for e in fetched.items], [f"org/team-app@{self.mine['sha']}"])
        self.assertFalse([p for p in self.requests if "/other/" in p or "/me/side" in p])

    def test_too_many_pending_falls_back_to_reading_lists(self):
        mine = {"me/side": [commit(c, f"feat: {c}", account=ME) for c in "efgh"]}
        app = Works(self.profiles, profile_github(mine), lambda: NOW)
        with mock.patch.object(works, "MAX_PICKED", 1), mock.patch.object(works, "MAX_PENDING", 2):
            fetched = app.fetch_profile(*USER, "me", ["me/side"])
        self.assertEqual((fetched.left, fetched.pending), (3, None))

    def test_same_commit_in_fork_is_added_once(self):
        app = Works(self.profiles, profile_github({"org/team-app": [self.mine], "me/team-app-fork": [self.mine]}),
                    lambda: NOW)
        added = app.add_profile(*USER, "me", ["org/team-app", "me/team-app-fork"])
        self.assertEqual(added.evidence_ids, [f"org/team-app@{self.mine['sha']}"])


class ProfileApiTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, DATABASE_URL="", COOKIE_SECURE="0"))
        mine = commit("b", "feat: 응답 집계", account=ME)
        team = commit("a", "docs: 팀 README", account=MATE, email="mate@example.com", name="팀원")
        self.enterContext(patch("backend.app.api.live.GitHub",
                                return_value=profile_github({"org/team-app": [team, mine]})))
        self.client = self.enterContext(TestClient(create_live_app()))
        self.client.post("/api/session")

    def test_preview_then_add(self):
        preview = self.client.post("/api/users/guest/works/github/profile/preview", json={"url": "github.com/me"})
        self.assertEqual(preview.json(), {"login": "me", "repos": [{"repo": "org/team-app", "commits": 1}]})
        added = self.client.post("/api/users/guest/works/github/profile",
                                 json={"url": "github.com/me", "repos": ["org/team-app"]}).json()
        self.assertEqual((added["evidence_ids"], added["left"]), ([f"org/team-app@{'b' * 40}"], 0))
        self.assertEqual(added["pending"], [])
        again = self.client.post("/api/users/guest/works/github/profile",
                                 json={"url": "github.com/me", "repos": ["org/team-app"], "pending": []}).json()
        self.assertEqual((again["evidence_ids"], again["left"], again["pending"]), ([], 0, []))
        listed = self.client.get("/api/users/guest/works").json()
        self.assertEqual([w["author_id"] for w in listed], ["github:1"])

    def test_errors_are_shown_as_422(self):
        for path, body in (("/github/profile/preview", {"url": "https://github.com/team/app"}),
                           ("/github/profile", {"url": "me", "repos": ["other/repo"]})):
            with self.subTest(path):
                answer = self.client.post("/api/users/guest/works" + path, json=body)
                self.assertEqual(answer.status_code, 422)
                self.assertIn("detail", answer.json())


if __name__ == "__main__":
    unittest.main()
