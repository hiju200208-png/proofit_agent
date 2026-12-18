"""저장한 판단으로만 계산하는 요건 충족률. 기술 목록은 분모에서 제외한다."""
import re

from contracts import EvidenceKind, MatchStatus, RequirementLevel

# 반 점 단위 정수로 합산한 뒤 표시할 때만 반올림한다.
UNITS = {MatchStatus.CONFIRMED: 2, MatchStatus.PARTIAL: 1,
         MatchStatus.SELF_REPORTED: 1, MatchStatus.UNVERIFIED: 0}


def coverage(state: dict) -> dict[str, int]:
    posting = state.get("done_posting") or state.get("posting")
    if not posting or not state.get("matches"):
        return {}
    scores = {m.requirement_id: UNITS[m.status] for m in state["matches"]}
    result = {}
    for level in (RequirementLevel.REQUIRED, RequirementLevel.PREFERRED):
        ids = {r.requirement_id for r in posting.requirements if r.level == level}
        if ids:
            result[level.value] = (sum(scores.get(key, 0) for key in ids) * 50 + len(ids) // 2) // len(ids)
    return result


def coverage_change(before, after):
    old, new = coverage(before), coverage(after)
    return {key: {"before": old[key], "after": value} for key, value in new.items()
            if key in old and old[key] != value}


def commit_sources(state):
    """현재 판단에 연결된 GitHub 커밋 원문만 알림에 남긴다."""
    urls = {}
    for item in state.get("evidence") or []:
        if item.kind != EvidenceKind.COMMIT or not item.author_id or not item.url:
            continue
        match = re.fullmatch(r"https://github[.]com/([\w.-]+/[\w.-]+)/commit/([a-f0-9]{40})", item.url)
        if match and match[2] == item.version:
            urls[item.evidence_id] = {"label": f"{match[1]} · {match[2][:7]}", "url": item.url}
    return {m.requirement_id: [urls[k] for k in dict.fromkeys(m.evidence_ids) if k in urls]
            for m in state.get("matches") or [] if m.status in (MatchStatus.CONFIRMED, MatchStatus.PARTIAL)}
