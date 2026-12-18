import { ChevronDown, Check, Sparkles } from "lucide-react";
import { DeepInterview } from "./DeepInterview";
import { reviewable, statuses } from "../lib/api.mjs";

export function Result({ data, onAnswer, busy, online }) {
  const { posting, response, approval } = data;
  const current = data.pack?.posting_version === posting?.version;
  const pack = current || reviewable(data) ? data.pack : null;
  const sentence = pack?.sentence;
  const label = { ACTION: "검토할 제안", HOLD: "근거 보완 필요", SILENT: "변경 없음" };
  return (
    <article className="result">
      <div className="resultHead">
        <Sparkles size={19} />
        Proofit
        <span className={response?.decision}>{label[response?.decision] || "확인 중"}</span>
      </div>
      <h2>
        {posting.company} · {posting.position}
      </h2>
      <p>{response?.reason}</p>
      <DeepInterview key={JSON.stringify([posting.posting_id, posting.version])} posting={posting} disabled={!online || busy} />
      {response?.ask_user && <p className="ask">{response.ask_user}</p>}
      <details>
        <summary>
          공고 원문과 판단 근거 <ChevronDown size={16} />
        </summary>
        <p className="original">{posting.raw_text}</p>
        {response?.citations?.map((c, i) => (
          <blockquote key={i}>
            <small>
              {c.source_type === "posting" ? "공고 요건" : "내 작업물"} · {c.location}
            </small>
            <p>{c.quote}</p>
          </blockquote>
        ))}
      </details>
      {sentence && (
        <section className="review">
          <h3>포트폴리오 문장 제안</h3>
          {!current && (
            <p className="hint">
              공고 v{pack.posting_version}에서 작성해 승인을 기다리는 문장입니다. 최신 공고 원문을 확인해
              주세요.
            </p>
          )}
          {sentence.before && (
            <>
              <small>기존 문장</small>
              <p>{sentence.before}</p>
            </>
          )}
          <small>제안 문장</small>
          <p>{sentence.after}</p>
          {reviewable(data) ? (
            <>
              <p className="hint">승인하면 모의 지원함에만 저장됩니다. 기업에 전송되지 않습니다.</p>
              <div className="row">
                <button disabled={busy} className="primary" onClick={() => onAnswer(true)}>
                  <Check size={16} /> 승인하고 저장
                </button>
                <button disabled={busy} className="plain" onClick={() => onAnswer(false)}>
                  거절
                </button>
              </div>
            </>
          ) : (
            <p className="hint">{statuses[approval?.status] || "현재 승인할 수 없는 문장입니다."}</p>
          )}
        </section>
      )}
      {current && pack?.questions?.length > 0 && (
        <details>
          <summary>
            예상 면접 질문 {pack.questions.length}개 <ChevronDown size={16} />
          </summary>
          <ol>
            {pack.questions.map((q) => (
              <li key={q.question_id}>{q.text}</li>
            ))}
          </ol>
        </details>
      )}
      {current && pack?.gap && <p className="ask">보완할 점 · {pack.gap}</p>}
    </article>
  );
}
