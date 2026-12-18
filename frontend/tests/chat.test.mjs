import assert from "node:assert/strict";
import test from "node:test";
import { MAX_MESSAGES, actionLabels, outgoing, withSource } from "../src/lib/chat.mjs";

const said = (role, content) => ({ say: { role, content } });

test("대화 메시지만 보내고 분석 결과와 안내는 빼다", () => {
  const chat = [said("user", "안녕"), { note: "작업물 1건을 추가했어요." }, { data: {} }, said("assistant", "네")];
  assert.deepEqual(outgoing(chat, "공고 보여 줘"), [
    { role: "user", content: "안녕" },
    { role: "assistant", content: "네" },
    { role: "user", content: "공고 보여 줘" },
  ]);
});

test("최근 메시지만 서버 한도 안에서 보낸다", () => {
  const chat = Array.from({ length: 30 }, (_, i) => said(i % 2 ? "assistant" : "user", "m" + i));
  const messages = outgoing(chat, "마지막");
  assert.equal(messages.length, MAX_MESSAGES);
  assert.deepEqual(messages.at(-1), { role: "user", content: "마지막" });
  const big = [said("user", "가".repeat(30000)), said("assistant", "네"), said("user", "나".repeat(30000))];
  const trimmed = outgoing(big, "다");
  assert.ok(trimmed.reduce((n, m) => n + m.content.length, 0) <= 60000);
  assert.deepEqual(trimmed.at(-1), { role: "user", content: "다" });
});

test("행동의 원문은 보낸 사용자 메시지에서 그대로 꺼낸다", () => {
  const messages = [
    { role: "user", content: "공고 원문" },
    { role: "assistant", content: "답" },
  ];
  assert.equal(withSource({ type: "analyze_posting", source_index: 0 }, messages).source, "공고 원문");
  assert.equal(withSource({ type: "add_til", source_index: 1 }, messages).source, "");
  assert.equal(withSource({ type: "add_til", source_index: 9 }, messages).source, "");
  assert.equal(withSource(null, messages), null);
});

test("모든 행동에 버튼 이름이 있다", () => {
  for (const type of ["analyze_posting", "find_postings", "add_til", "add_portfolio", "add_github", "check_github"])
    assert.ok(actionLabels[type], type);
});
