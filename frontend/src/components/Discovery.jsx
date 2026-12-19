import { Recommendations } from "./Career";
import { useEffect, useState } from "react";
import { api, user } from "../lib/api.mjs";
import { fields, preferences, proof } from "../lib/preferences.mjs";
import "./discovery.css";

const path = user + "/preferences";

function Candidate({ job, save, busy }) {
  return (
    <article>
      <small>{[job.company, job.location, job.seniority, job.employment].filter(Boolean).join(" · ")}</small>
      <h3>{job.position}</h3>
      <dl>
        <dt>내 포트폴리오에서 찾은 방향</dt>
        <dd>{job.portfolio_line}</dd>
        <dt>연결된 공고 요건</dt>
        <dd>{job.requirement}</dd>
        <dt>이 요건의 근거</dt>
        <dd>{proof[job.interest_status]}
          {job.evidence_titles?.map((title, i) => <small key={i}>{title}</small>)}
        </dd>
      </dl>
      <small>{new Date(job.checked_at).toLocaleString("ko-KR")} 분석
        {job.deadline && " · " + new Date(job.deadline).toLocaleString("ko-KR") + " 마감"}
      </small>
      <div className="discoveryActions">
        {job.source_url.startsWith("https://") &&
          <a href={job.source_url} target="_blank" rel="noreferrer">공고 원문 ↗</a>}
        <button disabled={busy} className="primary" onClick={() => save(job)}>저장하고 분석하기</button>
      </div>
    </article>
  );
}

export function Discovery({ portfolio, save, browse, busy }) {
  const [data, setData] = useState(null);
  const [edit, setEdit] = useState(false);
  const [message, setMessage] = useState("");
  const [loading, setLoading] = useState("추천 설정을 확인하고 있어요.");

  async function refresh(method = "GET", body, active = () => true) {
    setMessage("");
    try {
      setLoading("추천 설정을 확인하고 있어요.");
      const state = await api(path, method, body);
      if (!active()) return;
      setData(state);
      setEdit(!state.preferences);
      if (state.preferences && state.portfolio) {
        setLoading("희망 조건을 확인하고 포트폴리오를 공고 요건과 대조하고 있어요.");
        const results = await api(user + "/recommendations", "POST");
        if (active()) {
          setData(results);
          setEdit(!results.preferences);
        }
      }
    } catch (e) {
      if (active()) setMessage(e.status ? e.message : "연결을 확인하고 다시 시도해 주세요.");
    } finally {
      if (active()) setLoading("");
    }
  }
  useEffect(() => {
    let active = true;
    refresh("GET", undefined, () => active);
    return () => { active = false; };
  }, []);

  function submit(event) {
    event.preventDefault();
    try {
      refresh("PUT", preferences(new FormData(event.currentTarget)));
    } catch (error) {
      setMessage(error.message);
    }
  }
  const prefs = data?.preferences;
  const disabled = !!loading || busy;
  return (
    <section className="discovery">
      {edit ? (
        <form onSubmit={submit}>
          <strong>어떤 일을 하고 싶으세요?</strong>
          <p>직무만 필수예요. 여러 조건은 쉼표로 구분해 주세요. 한 항목 안에서는 하나만 맞아도 돼요.</p>
          {fields.map(([key, label, example]) => (
            <label key={key}>{label}
              <input name={key} placeholder={"예) " + example} defaultValue={prefs?.[key].join(", ")}
                required={key === "positions"} disabled={disabled} maxLength={372} />
            </label>
          ))}
          <small>입력한 항목이 공고에 명시된 경우만 추천해요. 영문 직무명도 함께 적으면 좋아요.
            저장하면 포트폴리오와 내 작업물을 바탕으로 수집 때마다 자동으로 추천해요.</small>
          <button className="primary" disabled={disabled}>조건 저장하고 계속</button>
          {prefs && <button type="button" disabled={disabled} onClick={() => refresh("DELETE")}>
            조건 삭제하고 자동 추천 끄기
          </button>}
        </form>
      ) : prefs && (
        <>
          <div className="discoveryActions">
            <strong>{fields.flatMap(([key]) => prefs[key]).join(" · ")}</strong>
            <button disabled={disabled} onClick={() => { setEdit(true); setMessage(""); }}>조건 수정</button>
          </div>
          {!data.portfolio ? (
            <>
              <p>이제 포트폴리오를 등록해 주세요. 원하는 일과 이어지는 문장을 찾고, 실제 경험은 연결 자료와 별도로 대조해요.</p>
              <button className="primary" disabled={disabled} onClick={portfolio}>포트폴리오 등록하기</button>
            </>
          ) : (
            <>
              {data.incomplete && <p>일부 기업의 공고를 불러오지 못했어요.</p>}
              {data.busy && <p>추천을 분석하고 있어요. 잠시 후 다시 확인해 주세요.</p>}
              {data.items?.length === 0 && !data.busy && !data.incomplete &&
                <p>이번에 확인한 공고 중 조건과 관심 업무에 맞는 새 공고가 없어요. 조건을 넓히거나 포트폴리오에 희망 업무를 적어 보세요.</p>}
              {!!data.items?.length && <Recommendations jobs={data.items}>
                {job => <Candidate key={job.posting_id} job={job} save={save} busy={disabled} />}
              </Recommendations>}
            </>
          )}
        </>
      )}
      {loading && <p role="status">{loading}</p>}
      {message && <p role="alert">{message}</p>}
      <div className="discoveryActions">
        <button disabled={disabled} onClick={browse}>전체 공고 보기</button>
        {!edit && !loading && (message || data?.busy || data?.incomplete) &&
          <button disabled={disabled} onClick={() => refresh()}>다시 확인</button>}
      </div>
    </section>
  );
}
