import assert from "node:assert/strict";
import test from "node:test";
import { alertInfo, coverageRows } from "../src/lib/alerts.mjs";

test("요건별 이전·이후 상태와 이유, 공고 문구 변경을 보인다", () => {
  const info = alertInfo({
    cause: "work", decision: "ACTION",
    changes: {
      decision_before: "HOLD", decision_after: "ACTION",
      requirements: [
        { requirement_id: "r1", text: "설문 분석", before: "unverified", after: "confirmed", note: "커밋에서 확인", posting_changed: false },
        { requirement_id: "r2", text: "SQL", before: null, after: "unverified", note: "", posting_changed: true },
        { requirement_id: "r3", text: "", before: "partial", after: null, note: "", posting_changed: true },
      ],
    },
  });
  assert.equal(info.cause, "새 작업물로 다시 봤어요");
  assert.equal(info.decision, "보류 → 지원 준비");
  assert.deepEqual(info.requirements.map((r) => [r.text, r.before, r.after, r.postingChanged]), [
    ["설문 분석", "미확인", "근거 확인", false],
    ["SQL", "새 요건", "미확인", true],
    ["r3", "일부 확인", "공고에서 빠짐", true],
  ]);
  assert.equal(info.requirements[0].note, "커밋에서 확인");
});

test("변화 기록이 없는 예전 알림은 원인과 판단만 보인다", () => {
  const info = alertInfo({ decision: "ACTION", changes: {} });
  assert.equal(info.cause, "공고가 바뀌어 다시 봤어요");
  assert.equal(info.decision, "지원 준비");
  assert.deepEqual(info.requirements, []);
});

test("이전 판단이 SILENT면 이후 판단만 보인다", () => {
  const info = alertInfo({ decision: "HOLD", changes: { decision_before: "SILENT", decision_after: "HOLD" } });
  assert.equal(info.decision, "보류");
});

test("충족률 0%와 없는 구간을 구분하고 전후 변화를 표시한다", () => {
  assert.deepEqual(coverageRows(null), []);
  assert.equal(coverageRows({ required: 0 })[0].text, "0%");
  assert.deepEqual(coverageRows({ preferred: { before: 50, after: 75 } }),
    [{ key: "preferred", label: "우대", value: 75, text: "50% → 75%" }]);
});

test("요건에 연결된 GitHub 커밋 원문만 표시한다", () => {
  const commit = { label: "org/demo", url: "https://github.com/org/demo/commit/" + "a".repeat(40) };
  const info = alertInfo({ changes: { requirements: [{ commits: [commit, { url: "javascript:void(0)" }] }] } });
  assert.deepEqual(info.requirements[0].commits, [commit]);
});
