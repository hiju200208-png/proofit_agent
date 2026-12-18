// 저장 공고 알림(#111): 재평가로 어떤 요건의 판단이 어떻게 바뀌었는지 화면 문구로 바꾼다.
export const statusLabels = {
  confirmed: "근거 확인",
  partial: "일부 확인",
  self_reported: "본인 진술",
  unverified: "미확인",
};
const decisionLabels = { ACTION: "지원 준비", HOLD: "보류", SILENT: "변화 없음" };
const causeLabels = { posting: "공고가 바뀌어 다시 봤어요", work: "새 작업물로 다시 봤어요" };

export function coverageRows(coverage) {
  return [["required", "필수"], ["preferred", "우대"]].flatMap(([key, label]) => {
    const entry = coverage?.[key];
    const value = entry?.after ?? entry;
    if (!Number.isInteger(value) || value < 0 || value > 100) return [];
    const before = Number.isInteger(entry?.before) ? entry.before + "% → " : "";
    return [{ key, label, value, text: before + value + "%" }];
  });
}

export function alertInfo(alert) {
  const changes = alert.changes || {};
  // 이전 판단이 SILENT면 그 전의 실제 판단을 알 수 없어 "→"를 보이지 않는다
  const before = changes.decision_before !== "SILENT" && decisionLabels[changes.decision_before];
  const after = decisionLabels[changes.decision_after || alert.decision];
  return {
    cause: causeLabels[alert.cause] || causeLabels.posting,
    decision: before && after && before !== after ? `${before} → ${after}` : after || "",
    requirements: (changes.requirements || []).map((r) => ({
      key: r.requirement_id,
      commits: (r.commits || []).filter(c =>
        /^https:\/\/github\.com\/[\w.-]+\/[\w.-]+\/commit\/[a-f0-9]{40}$/.test(c.url)),
      text: r.text || r.requirement_id,
      before: r.before ? statusLabels[r.before] || r.before : "새 요건",
      after: r.after ? statusLabels[r.after] || r.after : "공고에서 빠짐",
      note: r.note || "",
      postingChanged: Boolean(r.posting_changed),
    })),
  };
}
