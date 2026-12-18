"""재평가 전후 대화 상태를 비교해 요건별로 판단이 어떻게 바뀌었는지 만든다(#111).

판단은 적합도 검증(A)이 정한다. 여기서는 그 결과(matches, decision)를 읽어 비교만 하고, 알림함이 보여 줄 값을 만든다.
"""
from contracts import Decision
from backend.app.services.coverage import commit_sources, coverage_change


def _decision(state: dict) -> Decision | None:
    decision = state.get("decision") or (state["response"].decision if state.get("response") else None)
    if decision is None:
        return None
    # 이미 처리한 사건이라 SILENT로 넘긴 대화도 보류는 그대로다(총괄의 held). 다음 재평가를 판단 변화로 보지 않는다
    return Decision.HOLD if decision == Decision.SILENT and state.get("held") else Decision(decision)


def _posting(state: dict):
    return state.get("done_posting") or state.get("posting")


def judgment_changes(before: dict, after: dict) -> dict | None:
    """요건 상태가 하나라도 바뀌었거나 전체 판단이 SILENT가 아닌 값으로 바뀌었으면 변화를, 아니면 None을 돌려준다.

    SILENT는 사용자에게 알릴 것이 없다는 판단이라, 그쪽으로 바뀐 것만으로는 알리지 않는다.
    요건마다 이전·이후 상태(없으면 None), 적합도 검증이 남긴 note, 이번 정정에서 공고 문구가 바뀌었는지를 담는다.
    """
    before, after = before or {}, after or {}
    old = {m.requirement_id: m for m in before.get("matches") or []}
    new = {m.requirement_id: m for m in after.get("matches") or []}
    posting, previous = _posting(after), _posting(before)
    texts = {r.requirement_id: r for r in (previous.requirements if previous else [])}
    texts |= {r.requirement_id: r for r in (posting.requirements if posting else [])}
    edited = set(after.get("changed_requirement_ids") or [])
    order = [r.requirement_id for r in (posting.requirements if posting else [])]
    order += [key for key in [*old, *new] if key not in order]
    requirements = []
    for key in order:
        was, now = old.get(key), new.get(key)
        if (was and was.status) == (now and now.status):
            continue
        requirement = texts.get(key)
        requirements.append({
            "requirement_id": key,
            "text": requirement.text if requirement else "",
            "level": requirement.level.value if requirement else None,
            "before": was.status.value if was else None,
            "after": now.status.value if now else None,
            "note": (now or was).note,
            "posting_changed": key in edited,
        })
    decision_before, decision_after = _decision(before), _decision(after)
    decided = decision_after not in (None, Decision.SILENT) and decision_after != decision_before
    delta = coverage_change(before, after)
    if not requirements and not decided and not delta:
        return None
    sources = commit_sources(after)
    for row in requirements:
        if links := sources.get(row["requirement_id"]):
            row["commits"] = links
    return {
        "coverage": delta,
        "decision_before": decision_before.value if decision_before else None,
        "decision_after": decision_after.value if decision_after else None,
        "requirements": requirements,
    }
