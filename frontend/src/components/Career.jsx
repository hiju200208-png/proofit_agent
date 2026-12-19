import { useEffect, useRef, useState } from "react";
import { ChevronDown, FileText, GitBranch, Link2, Plus, Upload } from "lucide-react";
import { api, conversation, works } from "../lib/api.mjs";
import { category, facets, matching, notionLink } from "../lib/career.mjs";
import "./career.css";

export function JobFilters({ jobs, query, search, selected, change }) {
  return <div className="jobFilters">
    <input type="search" placeholder="기업명 또는 직무 검색" aria-label="공고 검색" value={query} onChange={e => search(e.target.value)} />
    {Object.entries(facets).map(([key, label]) => {
      const values = selected[key] || [];
      const options = [...new Set(jobs.map(j => category(j, key)))].sort();
      return <details key={key}>
        <summary>{label}{values.length > 0 && " · " + values.length}<ChevronDown size={14} /></summary>
        <div>{options.map(o => <label key={o}>
          <input type="checkbox" checked={values.includes(o)} onChange={e => change({ ...selected,
            [key]: e.target.checked ? [...values, o] : values.filter(v => v !== o) })} />{o}
        </label>)}</div>
      </details>;
    })}
    <button type="button" className="plain" onClick={() => { search(""); change({}); }}>초기화</button>
    <small role="status">{matching(jobs, query, selected).length}건</small>
  </div>;
}

export function Recommendations({ jobs, children }) {
  const [query, search] = useState("");
  const [selected, change] = useState({});
  const results = matching(jobs, query, selected);
  return <>
    <JobFilters {...{ jobs, query, search, selected, change }} />
    {results.length ? results.map(children) : <p>조건에 맞는 추천 공고가 없어요.</p>}
  </>;
}

const sources = [
  ["github", "GitHub", "공개 프로필 · 저장소 · 커밋", GitBranch],
  ["notion", "Notion", "링크만 등록 · 본문 분석은 추후 지원", FileText],
  ["web", "블로그 · 웹사이트", "공개 링크에서 본문 가져오기", Link2],
  ["file", "파일 첨부", "PDF · DOCX · TXT · MD", Upload],
  ["portfolio", "제출용 포트폴리오", "추천과 문장 검토에 쓰는 대표 문서 1개", FileText],
];

export function Library({ choose, items, busy, links, setLinks }) {
  const [editing, edit] = useState(false);
  const [url, setUrl] = useState("");
  const link = notionLink(url);
  const [tab, setTab] = useState("전체");
  return <section className="connections">
    <div className="row">{["전체", "경험 자료", "제출용"].map(t =>
      <button key={t} className="plain" aria-pressed={t === tab} onClick={() => setTab(t)}>{t}</button>)}</div>
    <p>GitHub는 본인 커밋을 확인해요. 블로그와 파일은 한 번만 읽어요. Notion은 링크만 등록해요.</p>
    {sources.filter(([id]) => tab === "전체" || (id === "portfolio") === (tab === "제출용")).map(([id, label, hint, Icon]) =>
      <button className="item" key={id} disabled={busy} onClick={() => id === "notion" ? edit(!editing) : choose(id)}>
        <Icon /><span>{label}<small>{hint}</small></span><Plus />
      </button>)}
    {tab !== "제출용" && <>
      {editing && <form className="importer" onSubmit={e => {
        e.preventDefault();
        if (!link || links.includes(link) || busy) return;
        setLinks([...links, link]);
        setUrl("");
        edit(false);
      }}>
        <label>Notion 링크 등록
          <input type="url" aria-label="Notion 링크" placeholder="https://www.notion.so/…"
            value={url} onChange={e => setUrl(e.target.value)} maxLength={2048} />
        </label>
        <button className="plain" disabled={busy || !link || links.includes(link)}>링크 등록</button>
        <small role="status">{url && !link ? "Notion 페이지의 HTTPS 주소를 입력해 주세요." :
          links.includes(link) ? "이미 등록한 링크예요." : "본문 분석은 추후 지원해요."}</small>
      </form>}
      {(editing || links.length > 0) && <p>링크는 이 탭에서만 유지되며 새로고침하면 사라져요.</p>}
      {links.map(item => <div className="row" key={item}>
        <a style={{ overflowWrap: "anywhere" }} href={item} target="_blank" rel="noopener noreferrer">{item}</a>
        <button className="plain" onClick={() => setLinks(links.filter(v => v !== item))}>삭제</button>
      </div>)}
    </>}
    <h3>분석용 자료 · {items.length}</h3>
  </section>;
}

function encode(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve({ name: file.name, data: reader.result.split(",")[1] });
    reader.onerror = () => reject(Error("파일을 읽을 수 없어요."));
    reader.readAsDataURL(file);
  });
}

export function Importer({ onRead, limit, disabled }) {
  const [url, setUrl] = useState("");
  const [loading, setLoading] = useState(false);
  const [note, setNote] = useState("");
  const live = useRef(false);
  useEffect(() => {
    live.current = true;
    return () => { live.current = false; };
  }, []);
  async function load(file) {
    if (disabled || loading) return;
    setLoading(true);
    try {
      if (file && file.size > 3 * 1024 ** 2) throw Error("3MB 이하의 파일을 선택하세요.");
      if (!file && notionLink(url)) throw Error("자료실의 Notion에서 링크만 등록할 수 있어요.");
      const { text, warning } = await api("/tools/document-preview", "POST", file ? await encode(file) : { url: url.trim() });
      if (!live.current) return;
      if (text.length > limit) throw Error("본문이 " + limit.toLocaleString() + "자를 넘어요. 파일을 나눠 주세요.");
      onRead(text, file?.name || url.trim());
      setNote(warning || "가져온 본문을 확인해 주세요. " + text.length.toLocaleString() + "자");
    } catch (e) { setNote(e.message); }
    finally { setLoading(false); }
  }
  return <fieldset className="importer" disabled={disabled || loading}
    onDragOver={e => e.preventDefault()} onDrop={e => { e.preventDefault(); if (e.dataTransfer.files.length) load(e.dataTransfer.files[0]); }}
    onPaste={e => { if (e.clipboardData.files.length) { e.preventDefault(); load(e.clipboardData.files[0]); } }}>
    <legend>링크 또는 파일에서 가져오기</legend>
    <div><input type="text" inputMode="url" aria-label="공개 링크" placeholder="https://" value={url}
      onChange={e => setUrl(e.target.value)} onKeyDown={e => { if (e.key === "Enter") { e.preventDefault(); if (url.trim()) load(); } }} />
      <button type="button" className="plain" disabled={!url.trim()} onClick={() => load()}>가져오기</button></div>
    <label>파일 선택 · 드롭 · 붙여넣기
      <input type="file" accept=".pdf,.docx,.txt,.md" onChange={e => { if (e.target.files.length) load(e.target.files[0]); e.target.value = ""; }} />
    </label>
    <small>PDF · DOCX · TXT · MD / 최대 3MB. 원본 파일은 저장하지 않아요. PDF는 60쪽까지 글자만 분석해요. 동적 페이지는 PDF로 내보내 주세요.</small>
    <p role="status">{loading ? "본문을 읽고 있어요…" : note}</p>
  </fieldset>;
}
