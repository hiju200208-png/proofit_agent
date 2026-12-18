import assert from "node:assert/strict";
import test from "node:test";
import { MAX_ROUNDS, addAll, addedNote, checkedNote, githubRequest, isProfile, previewGithub } from "../src/lib/github.mjs";

const form = (values) => ({ getAll: (name) => values[name] || [] });

test("프로필 주소와 계정 이름은 프로필로, 저장소·커밋 주소는 기존 경로로 본다", () => {
  for (const text of ["https://github.com/me", "github.com/me/", " http://www.github.com/me?tab=repositories ", "me", "@me"])
    assert.equal(isProfile(text), true, text);
  for (const text of ["https://github.com/team/app", "https://github.com/team/app/commit/abc1234", "https://gitlab.com/me", "-me", ""])
    assert.equal(isProfile(text), false, text);
});

test("미리보기는 입력에 맞는 API를 부른다", async () => {
  const calls = [];
  const api = async (path, method, body) => (calls.push([path, method, body]), { ok: path });
  assert.deepEqual(await previewGithub(api, "/w", " github.com/me "), { profile: { ok: "/w/github/profile/preview" } });
  await previewGithub(api, "/w", "https://github.com/team/app");
  assert.deepEqual(calls, [
    ["/w/github/profile/preview", "POST", { url: "github.com/me" }],
    ["/w/github/preview", "POST", { url: "https://github.com/team/app" }],
  ]);
});

test("등록 요청은 고른 저장소나 작성자를 담고, 고른 것이 없으면 null이다", () => {
  const profile = { profile: { login: "me", repos: [] } };
  assert.deepEqual(githubRequest(profile, "me", form({ repos: ["org/app"] })),
    { path: "/github/profile", body: { url: "me", repos: ["org/app"] }, label: "@me" });
  assert.equal(githubRequest(profile, "me", form({})), null);
  const repo = { repo: "team/app", authors: [] };
  assert.deepEqual(githubRequest(repo, "u", form({ authors: ["github:1"] })),
    { path: "/github", body: { url: "u", author_ids: ["github:1"] }, label: "team/app" });
  assert.equal(githubRequest(repo, "u", form({})), null);
});

const page = (ids, left, reassessing = true) => ({ evidence_ids: ids, left, reassessing });

test("남은 커밋이 없을 때까지 이어서 넣고 진행 상황을 알린다", async () => {
  const answers = [page(["a", "b"], 3), page(["c", "d"], 1), page(["e"], 0)];
  const sent = [], steps = [];
  const total = await addAll(async (path, body) => (sent.push([path, body]), answers.shift()),
    { path: "/github/profile", body: { url: "me", repos: ["o/r"] } }, (n, left) => steps.push([n, left]));
  assert.equal(sent.length, 3);
  assert.deepEqual(sent[2], ["/github/profile", { url: "me", repos: ["o/r"] }]);
  assert.deepEqual(steps, [[2, 3], [4, 1]]);
  assert.deepEqual(total, { evidence_ids: ["a", "b", "c", "d", "e"], left: 0, reassessing: true, error: null });
  assert.equal(addedNote(total), "작업물 5건을 추가했어요.");
});

test("남은 커밋 목록을 받으면 다음 요청에 싣고, 없으면 빼고 보낸다", async () => {
  const answers = [
    { ...page(["a"], 3), pending: ["o/r@1", "o/r@2", "o/r@3"] },
    { ...page(["b"], 2), pending: null },
    page(["c"], 1),
    page(["d"], 0),
  ];
  const sent = [];
  await addAll(async (path, body) => (sent.push(body), answers.shift()), { path: "/github/profile", body: { url: "me", repos: ["o/r"] } });
  assert.deepEqual(sent, [
    { url: "me", repos: ["o/r"] },
    { url: "me", repos: ["o/r"], pending: ["o/r@1", "o/r@2", "o/r@3"] },
    { url: "me", repos: ["o/r"] },
    { url: "me", repos: ["o/r"] },
  ]);
});

test("새로 들어간 것이 없으면 멈추고 남은 수를 알린다", async () => {
  const answers = [page(["a"], 2), page([], 2, false)];
  const total = await addAll(async () => answers.shift(), { path: "/github", body: {} });
  assert.deepEqual([total.evidence_ids, total.left], [["a"], 2]);
  assert.equal(addedNote(total), "작업물 1건을 추가했어요. 남은 커밋 2건은 같은 주소로 다시 넣으면 이어서 등록돼요.");
});

test("중간에 실패하면 넣은 것은 남기고 오류를 함께 돌려준다. 처음부터 실패하면 그대로 던진다", async () => {
  const boom = Object.assign(new Error("한도"), { status: 422 });
  let calls = 0;
  const total = await addAll(async () => { if (calls++) throw boom; return page(["a"], 5); }, { path: "/github", body: {} });
  assert.deepEqual([total.evidence_ids, total.left, total.error], [["a"], 5, boom]);
  await assert.rejects(addAll(async () => { throw boom; }, { path: "/github", body: {} }), boom);
});

test("너무 많이 돌지 않는다", async () => {
  let calls = 0;
  await addAll(async () => (calls++, page(["x" + calls], 1)), { path: "/github", body: {} });
  assert.equal(calls, MAX_ROUNDS);
});

test("새 작업 확인 결과는 돌고 있음, 없음, 넣은 수와 남은 수로 알린다", () => {
  assert.match(checkedNote({ running: true, added: 0 }), /이미 새 작업을 확인하고 있어요/);
  assert.match(checkedNote({ added: 0, left: 0 }), /새로 올린 작업이 없어요/);
  assert.equal(checkedNote({ added: 2, left: 0 }), "새 커밋 2건을 작업물로 넣었어요.");
  assert.equal(checkedNote({ added: 30, left: 5 }), "새 커밋 30건을 작업물로 넣었어요. 남은 5건은 다음 확인 때 이어서 넣어요.");
});
