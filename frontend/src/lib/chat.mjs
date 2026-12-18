// 채팅 홈 대화(#95). 서버는 대화를 저장하지 않으므로 화면이 최근 메시지를 보낸다.
export const MAX_MESSAGES = 20;
export const MAX_CHARS = 30000;
const MAX_TOTAL = 60000;

export const actionLabels = {
  analyze_posting: "이 공고 분석하기",
  find_postings: "공고 찾기 열기",
  add_til: "작업 기록으로 저장하기",
  add_portfolio: "포트폴리오로 등록하기",
  add_github: "GitHub 작업물 추가하기",
  check_github: "새 작업 확인하기",
};

// 대화 메시지(say가 있는 항목)만 골라 서버 한도 안으로 자른다. 마지막은 이번 사용자 메시지다.
export function outgoing(chat, text) {
  const messages = [...chat.filter((m) => m.say).map((m) => m.say), { role: "user", content: text }];
  let start = Math.max(0, messages.length - MAX_MESSAGES);
  const size = (from) => messages.slice(from).reduce((n, m) => n + m.content.length, 0);
  while (start < messages.length - 1 && size(start) > MAX_TOTAL) start++;
  return messages.slice(start);
}

// 행동이 가리키는 원문은 보낸 메시지에서 그대로 꺼낸다. 모델이 다시 쓴 글은 쓰지 않는다.
export function withSource(action, messages) {
  if (!action) return null;
  const source = messages[action.source_index];
  return { ...action, source: source?.role === "user" ? source.content : "" };
}
