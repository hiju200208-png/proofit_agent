"use client";

import { Importer } from "./Career";
import { useState } from "react";
import { ArrowUp, FileText, X } from "lucide-react";
import "./resume-review.css";

const limit = 20000;
const kinds = { required: "필수", preferred: "우대", duty: "주요 업무", inferred: "해석" };
const matches = { shown: "이력서에 있음", needs_detail: "구체화 필요", not_shown: "이력서에서 확인되지 않음" };
const levels = { required: "필수", preferred: "우대", tech: "사용 기술" };
const statuses = {
  confirmed: "근거 확인",
  partial: "일부 확인",
  self_reported: "본인 진술",
  unverified: "자료에서 미확인",
};
const evidenceKinds = { commit: "커밋", pr: "PR", til: "TIL" };
const criteria = {
  ats_text: "ATS 텍스트 가독성",
  keywords: "키워드 일치",
  achievements: "성과의 구체성",
  readability: "구성과 가독성",
  summary: "자기소개 요약",
  fit: "직무 관련성",
  length: "분량",
};

// saved(저장 공고)가 있으면 저장 공고 상세에서 연 진단이다. 공고 원문은 서버가 저장된 것을 쓴다(#113)
export function ResumeReviewForm({ initial = "", busy, onCancel, onSubmit, saved }) {
  const [resume, setResume] = useState(initial);
  const [posting, setPosting] = useState("");
  return (
    <form className="composer resumeForm" onSubmit={(event) => {
      event.preventDefault();
      if (!busy && resume.trim() && (saved || posting.trim())) onSubmit(saved ? { resume } : { resume, posting });
    }}>
      <div className="resumeFormHead">
        <strong><FileText aria-hidden="true" /> 이력서 진단</strong>
        <button type="button" className="icon" onClick={onCancel} disabled={busy} aria-label="이력서 진단 닫기">
          <X />
        </button>
      </div>
      <Importer limit={limit} onRead={setResume} disabled={busy} />
      <div className="resumeFields">
        <label>
          이력서
          <textarea autoFocus value={resume} onChange={(event) => setResume(event.target.value)}
            maxLength={limit} disabled={busy} required placeholder="경력과 성과가 적힌 원문을 붙여넣으세요." />
        </label>
        {saved ? (
          <p className="resumeTarget">
            지원할 채용 공고 · <strong>{saved.company} {saved.position}</strong>
            <small>저장된 공고의 최신 원문으로 대조해요.</small>
          </p>
        ) : (
          <label>
            지원할 채용 공고
            <textarea value={posting} onChange={(event) => setPosting(event.target.value)}
              maxLength={limit} disabled={busy} required placeholder="담당 업무와 자격 요건을 붙여넣으세요." />
          </label>
        )}
      </div>
      <div className="resumeFormFoot">
        <small>연락처는 빼고 붙여넣어도 돼요. Proofit의 대화 기록에는 원문을 저장하지 않아요.</small>
        <button className="primary" disabled={busy || !resume.trim() || (!saved && !posting.trim())}>
          <ArrowUp aria-hidden="true" /> 진단 요청
        </button>
      </div>
    </form>
  );
}

export function ResumeReviewResult({ review, anchor }) {
  return (
    <article className="resumeResult" ref={anchor} aria-label="이력서 진단 결과">
      <header>
        <FileText aria-hidden="true" />
        <h2>이력서 진단 결과</h2>
      </header>
      <section aria-label="수정 전과 수정 후">
        <h3>수정 전·후</h3>
        {review.edits.length ? review.edits.map((edit, index) => (
          <div className="resumeEdit" key={index}>
            <dl>
              <div><dt>수정 전</dt><dd>{edit.before}</dd></div>
              <div><dt>수정 후</dt><dd>{edit.after}</dd></div>
            </dl>
            <p>{edit.reason}</p>
            <small>연결된 공고 요건</small>
            <blockquote>{edit.posting_quote}</blockquote>
            {review.support?.[index] ? <EditSupport support={review.support[index]} />
              : edit.metric_to_confirm && <p className="resumeMetric">{edit.metric_to_confirm}</p>}
          </div>
        )) : <p>원문에서 근거를 확인할 수 있는 문장 수정안이 없어요. 아래 보완점을 확인해 보세요.</p>}
      </section>
      <details open>
        <summary>서류에서 보완할 점</summary>
        {review.risks.length ? <ul>{review.risks.map((risk, index) => (
          <li key={index}>
            <strong>{risk.issue}</strong>
            {risk.resume_quote && <blockquote>{risk.resume_quote}</blockquote>}
            <p>{risk.fix}</p>
          </li>
        ))}</ul> : <p>이력서 원문에서 뚜렷한 보완점을 찾지 못했어요.</p>}
      </details>
      <details>
        <summary>공고 핵심 요건과 키워드</summary>
        <ol>{review.requirements.map((item, index) => (
          <li key={index}>
            <strong>{kinds[item.kind]} · {matches[item.match]}</strong>
            <blockquote>{item.posting_quote}</blockquote>
            <p>{item.interpretation}</p>
            {item.keywords.length > 0 && <small>관련 키워드 · {item.keywords.join(", ")}</small>}
            {item.resume_quote && <blockquote>{item.resume_quote}</blockquote>}
          </li>
        ))}</ol>
      </details>
      <details>
        <summary>6초 첫인상</summary>
        <dl className="resumeImpression">
          <dt>먼저 보이는 내용</dt><dd>{review.first_impression.first_seen}</dd>
          <dt>놓치기 쉬운 내용</dt><dd>{review.first_impression.easy_to_miss}</dd>
          <dt>가장 먼저 바꿀 점</dt><dd>{review.first_impression.next_change}</dd>
        </dl>
      </details>
      <details>
        <summary>최종 점검 · 7개 기준</summary>
        <p>붙여넣은 텍스트를 기준으로 한 자체 점검이에요. 파일의 ATS 호환성은 별도로 확인해야 해요.</p>
        <ul>{review.checklist.map((item) => (
          <li key={item.criterion}>
            <strong>{criteria[item.criterion]} · {item.score}/10</strong>
            <p>{item.reason} {item.improvement}</p>
          </li>
        ))}</ul>
      </details>
    </article>
  );
}

// 수정안을 뒷받침하는 공고 요건과 본인 근거. 근거가 없으면 지어내지 않고 채울 것을 안내한다(#113)
function EditSupport({ support }) {
  return (
    <div className="resumeSupport">
      {support.requirements.length > 0 && (
        <ul className="resumeRequirements" aria-label="판단 요건">
          {support.requirements.map((item) => (
            <li key={item.requirement_id}>
              {levels[item.level]} · {item.text} · {item.status ? statuses[item.status] : "아직 평가 전"}
            </li>
          ))}
        </ul>
      )}
      {support.evidence.length ? (
        <>
          <small>뒷받침하는 본인 근거</small>
          <ul className="resumeEvidence">
            {support.evidence.map((item) => (
              <li key={item.evidence_id}>
                <strong>{evidenceKinds[item.kind]} · {item.title}</strong>
                {item.url ? (
                  <a href={item.url} rel="noopener noreferrer" target="_blank">{item.location}</a>
                ) : (
                  <code>{item.location}</code>
                )}
                <blockquote>{item.excerpt}</blockquote>
              </li>
            ))}
          </ul>
        </>
      ) : (
        <div className="resumeGap">
          <small>아직 연결된 본인 근거가 없어요</small>
          <p>{support.add_work}</p>
          {support.metric_to_confirm && <p className="resumeMetric">{support.metric_to_confirm}</p>}
        </div>
      )}
    </div>
  );
}
