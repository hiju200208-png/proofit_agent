"use client";
import { Fragment, useEffect, useRef, useState } from "react";
import {
  ArrowUp,
  Bell,
  BookOpen,
  BriefcaseBusiness,
  ChevronDown,
  ChevronRight,
  CircleHelp,
  FileText,
  FolderOpen,
  GitBranch,
  Inbox,
  Menu,
  MessageSquareText,
  PanelLeft,
  Plus,
  RotateCcw,
  Search,
  Compass,
  SquarePen,
  UserRound,
  X,
} from "lucide-react";
import { ResumeReviewForm, ResumeReviewResult } from "../components/ResumeReview";
import { Flight } from "../components/Flight";
import { openSession } from "../lib/api.mjs";
import { alertInfo } from "../lib/alerts.mjs";
import { Result } from "../components/Result";
import ExperienceCard from "../components/ExperienceCard";
import { uniqueWorks } from "../lib/experience.mjs";
import { addAll, addedNote, githubRequest, previewGithub } from "../lib/github.mjs";
import { ChatAction } from "../components/ChatAction";
import { MAX_CHARS, outgoing, withSource } from "../lib/chat.mjs";
import { api, user, works, conversation, statuses, approvalBody, submitPosting, gatewayTimeout } from "../lib/api.mjs";

import { Discovery } from "../components/Discovery";

import { Library, Importer, JobFilters } from "../components/Career";
import { matching } from "../lib/career.mjs";

const modes = {
  chat: ["대화", MessageSquareText, "취업 준비에 관해 무엇이든 물어보세요."],
  job: ["공고 분석", BriefcaseBusiness, "관심 있는 채용 공고 내용을 붙여넣어 주세요."],
  til: ["경험 자료", FileText, "자료를 가져와 주세요."],
  portfolio: ["포트폴리오", FileText, "현재 작성한 포트폴리오 내용을 붙여넣어 주세요."],
  github: ["GitHub", GitBranch, "공개 GitHub 저장소·커밋 주소나 프로필 주소(github.com/계정)를 입력하세요."],
};
const sections = {
  discover: ["맞춤 공고", Compass],
  jobs: ["공고 찾기", Search],
  saved: ["저장한 공고", BookOpen],
  library: ["포트폴리오 연동", FolderOpen],
  manage: ["이력서 관리", FileText],
  review: ["이력서 진단", FileText],
  job: ["공고 직접 분석", BriefcaseBusiness],
  outbox: ["모의 지원함", Inbox],
  alerts: ["새 소식", Bell],
  guide: ["사용 가이드", CircleHelp],
  reset: ["기록 초기화", RotateCcw],
};
const groups = [
  ["채용 공고", ["jobs", "discover", "saved", "job"]],
  ["내 커리어", ["library", "manage"]],
  ["지원 준비", ["review", "outbox"]],
];
const limits = { chat: MAX_CHARS, til: 20000, portfolio: 30000, github: 500 };
// 대화가 고른 행동을 실행할 입력 모드
const actionModes = { analyze_posting: "job", add_portfolio: "portfolio", add_github: "github" };
const failure = "서버에 연결할 수 없습니다. 잠시 후 다시 시도해 주세요.";

function Dialog({ title, close, children }) {
  const ref = useRef(null);
  useEffect(() => {
    const element = ref.current;
    element.showModal();
    return () => element.close();
  }, []);
  return (
    <dialog
      ref={ref}
      aria-label={title}
      onCancel={(e) => {
        e.preventDefault();
        close();
      }}
      onClick={(e) => {
        if (e.target === ref.current) close();
      }}
    >
      <div className="sheet">
        <div className="sheetTitle">
          <h2>{title}</h2>
          <button className="icon" aria-label="닫기" onClick={close}>
            <X />
          </button>
        </div>
        {children}
      </div>
    </dialog>
  );
}

const previewOnly = process.env.PROOFIT_PREVIEW_ONLY === "1";

export default function Home() {
  const [side, setSide] = useState(false);
  const [mode, setMode] = useState("chat");
  const [drafts, setDrafts] = useState({});
  const text = drafts[mode] || "";
  function setText(value) {
    setDrafts((old) => ({ ...old, [mode]: value }));
  }
  const [panel, setPanel] = useState("");
  const [prefill, setPrefill] = useState({});
  const [problem, setProblem] = useState("");
  const [busy, setBusy] = useState("");
  const [online, setOnline] = useState(null);
  const [account, setAccount] = useState(null);
  const [posts, setPosts] = useState([]);
  const [alerts, setAlerts] = useState([]);
  const [items, setItems] = useState([]);
  const [chat, setChat] = useState([]);
  const [authors, setAuthors] = useState(null);
  const [retry, setRetry] = useState(false);
  const [selected, change] = useState({});
  const [resume, remember] = useState("");
  const [notionLinks, setNotionLinks] = useState([]);
  const [filter, setFilter] = useState("");
  const [checking, setChecking] = useState(false);
  // false: 닫힘, true: 공고도 붙여넣는 진단, 공고 객체: 저장 공고 상세에서 연 진단(#113)
  const [resumeOpen, setResumeOpen] = useState(false);
  const resumeSaved = typeof resumeOpen === "object" ? resumeOpen : null;
  const resumeAnchor = useRef(null);
  const input = useRef(null),
    bottom = useRef(null);
  const pendingPosting = useRef(null);
  const fromDiscovery = useRef(false);
  const runId = useRef(0),
    reading = useRef(0),
    session = useRef(null);
  const count = alerts.filter((a) => !a.read_at).length;
  const [modeLabel, , placeholder] = modes[mode];

  function append(...messages) {
    setChat((old) => [...old, ...messages]);
  }
  function clear() {
    setNotionLinks([]);
    remember("");
    setResumeOpen(false);
    fromDiscovery.current = false;
    pendingPosting.current = null;
    runId.current++;
    reading.current++;
    setChat([]);
    setAlerts([]);
    setPosts([]);
    setItems([]);
    setChecking(false);
    setRetry(false);
    setDrafts({});
    setMode("chat");
    setPanel("");
    setSide(false);
    setProblem("");
    setAuthors(null);
    setPrefill({});
  }
  async function syncAlerts() {
    const n = ++reading.current;
    try {
      const data = await api(user + "/alerts");
      if (n === reading.current) setAlerts(data);
    } catch (e) {
      if (n !== reading.current) return;
      if (e.status === 401) {
        clear();
        setOnline(false);
      }
      if (e.status !== 404) throw e;
    }
  }
  async function start() {
    setOnline(null);
    setProblem("");
    try {
      session.current ??= openSession();
      setAccount(await session.current);
      setPosts(await api(user + "/postings"));
      setOnline(true);
      syncAlerts().catch(() => {});
      const state = await api(works + "/reassess").catch(() => null);
      if (state) {
        setChecking(state.running);
        setRetry(state.failed);
      }
    } catch {
      session.current = null;
      setOnline(false);
    }
  }
  useEffect(() => {
    if (previewOnly) return;
    const channel = typeof BroadcastChannel === "function" ? new BroadcastChannel("proofit-auth") : null;
    if (channel) channel.onmessage = () => window.location.reload();
    function restore(event) {
      if (event.persisted) window.location.reload();
    }
    window.addEventListener("pageshow", restore);
    const login = new URLSearchParams(window.location.search).get("login");
    if (login) {
      window.history.replaceState(null, "", "/");
      if (login === "failed") setPanel("loginFailed");
      if (login === "success" || login === "logout") channel?.postMessage("changed");
    }
    start();
    const timer = setInterval(() => {
      if (!document.hidden) syncAlerts().catch(() => {});
    }, 15000);
    return () => {
      clearInterval(timer);
      channel?.close();
      window.removeEventListener("pageshow", restore);
    };
  }, []);
  useEffect(() => {
    if (!checking) return;
    const n = runId.current;
    let timer;
    let lost = 0;
    async function poll() {
      try {
        const state = await api(works + "/reassess");
        if (n !== runId.current) return;
        if (state.running) {
          timer = setTimeout(poll, 2200);
          return;
        }
        const ids = Object.keys(state.results);
        const results = await Promise.all(ids.map((id) => api(conversation(id))));
        if (n !== runId.current) return;
        setChecking(false);
        setRetry(state.failed);
        if (ids.length) void syncAlerts();
        if (results.length)
          append(
            { note: "새 작업물을 반영해 공고를 다시 검토했어요." },
            ...results.map((data) => ({ data })),
          );
        else if (!state.failed) append({ note: "지금 다시 검토할 보류 공고가 없어요." });
      } catch (error) {
        if (n !== runId.current) return;
        // Vercel에서는 상태 조회가 남은 재평가를 이어서 돌린다. 함수 시간 한도에 걸린 응답(502~504)은
        // 재평가 실패가 아니므로 몇 번 더 묻는다. 서버는 같은 재평가를 정해진 횟수 넘게 다시 돌리지 않는다.
        if (gatewayTimeout(error) && ++lost < 3) {
          timer = setTimeout(poll, 2200);
          return;
        }
        setChecking(false);
        setRetry(true);
      }
    }
    timer = setTimeout(poll, 800);
    return () => clearTimeout(timer);
  }, [checking]);
  useEffect(() => {
    if (chat.at(-1)?.resume) resumeAnchor.current?.scrollIntoView({ block: "start" });
    else bottom.current?.scrollIntoView({ block: "end" });
  }, [chat, checking]);

  async function task(label, fn) {
    if (busy || previewOnly) return;
    setBusy(label);
    setProblem("");
    try {
      await fn();
    } catch (e) {
      if (e.status === 401) {
        clear();
        setOnline(false);
      }
      setProblem(e.status ? e.message : failure);
    } finally {
      setBusy("");
    }
  }
  function choose(id) {
    const key = ["web", "file"].includes(id) ? "til" : id;
    if (key === "til") setDrafts(old => ({...old, til: ""}));
    fromDiscovery.current = panel === "discover" && key === "portfolio";
    setPrefill({});
    setMode(key);
    setPanel("entry");
    setSide(false);
    setProblem("");
    setAuthors(null);
    input.current?.focus();
  }
  function home() {
    fromDiscovery.current = false;
    pendingPosting.current = null;
    setChat([]);
    setResumeOpen(false);
    setDrafts({});
    setSide(false);
    setPanel("");
    setMode("chat");
    setPrefill({});
    setProblem("");
    input.current?.focus();
  }
  function open(key) {
    if (key === "job") return choose("job");
    if (key === "review") {
      setSide(false);
      setProblem("");
      setResumeOpen(true);
      setPanel("review");
      return;
    }
    change({});
    setItems([]);
    setFilter("");
    setProblem("");
    setPanel(key);
    setSide(false);
    if (key === "alerts") task("알림 확인 중", syncAlerts);
    if (key === "saved") task("공고 확인 중", async () => setPosts(await api(user + "/postings")));
    if (key === "jobs") task("공고를 불러오는 중", async () => setItems(await api(user + "/greenhouse")));
    if (key === "outbox") task("지원함 확인 중", async () => setItems(await api("/outbox")));
    if (key === "library")
      task("작업물 확인 중", async () => {
        const [list, doc] = await Promise.all([api(works), api(works + "/portfolio")]);
        // S08: 같은 근거는 카드 한 장만 보인다
        const cards = uniqueWorks(list);
        setItems(doc ? [doc, ...cards] : cards);
      });
  }
  async function view(id, alertId) {
    const data = await api(conversation(id));
    if (alertId) {
      await api(user + "/alerts/" + alertId + "/read", "PUT");
      await syncAlerts();
    }
    setPosts((old) => [data.posting, ...old.filter((p) => p.posting_id !== id)]);
    setPanel("");
    setSide(false);
    setChat([{ data }]);
  }
  function selectPosting(item) {
    task("공고를 확인하고 있어요.", async () => {
      if (["jobs", "discover"].includes(panel) && !item.saved) {
        await api(user + "/greenhouse/" + encodeURIComponent(item.posting_id), "PUT");
        setPosts(await api(user + "/postings"));
      }
      await view(item.posting_id, panel === "alerts" && !item.read_at ? item.id : null);
    });
  }
  function send() {
    if (!text.trim()) {
      input.current?.focus();
      return;
    }
    setProblem("");
    if (mode === "chat") {
      const value = text.trim();
      const jump = /이력서.*(진단|검토|분석)/.test(value) ? "review" : /맞춤\s*공고/.test(value) ? "discover" : null;
      if (jump && value.length < 80 && /해\s*줘|하자|시작|열어|보고 싶/.test(value)) {
        setText("");
        append({ mine: value }, { note: "아래 버튼으로 시작할 수 있어요.", jump });
        return;
      }
      const messages = outgoing(chat, value);
      task("답을 준비하고 있어요.", async () => {
        // 답을 받은 뒤에만 대화에 남기고 입력창을 비운다. 실패하면 입력이 그대로 남아 다시 보낼 수 있다
        const result = await api("/chat", "POST", { messages });
        setText("");
        append({ mine: value, say: messages.at(-1) });
        append({
          note: result.reply,
          say: { role: "assistant", content: result.reply },
          action: withSource(result.action, messages),
        });
      });
      return;
    }
    if (mode === "github") {
      task("GitHub 작업물을 확인하고 있어요.", async () => {
        setAuthors(await previewGithub(api, works, text));
        setPanel("submit");
      });
    } else setPanel("submit");
  }
  // 대화가 고른 행동은 기존 양식을 채워 열기만 한다. 저장과 분석은 사용자가 양식에서 확인해야 실행된다.
  function run(action) {
    setProblem("");
    if (action.type === "find_postings") {
      open("jobs");
      setFilter(action.query || "");
      return;
    }
    if (action.type === "add_til") return open("library");
    const key = actionModes[action.type];
    const value = key === "github" ? action.url : action.source;
    if (!value) return;
    if (value.length > (limits[key] ?? Infinity)) {
      setProblem("내용이 너무 길어요. 입력 모드를 바꿔 나눠서 등록해 주세요.");
      return;
    }
    const show = () => {
      setMode(key);
      // 그 모드에 쓰던 초안은 양식을 닫을 때 되돌린다
      setPrefill({ company: action.company, position: action.position, title: action.title,
        fromChat: true, draft: drafts[key] });
      setDrafts((old) => ({ ...old, [key]: value }));
      setPanel("submit");
    };
    if (key === "github")
      task("GitHub 작업물을 확인하고 있어요.", async () => {
        setAuthors(await previewGithub(api, works, value));
        show();
      });
    else show();
  }
  function submit(event) {
    event.preventDefault();
    const fields = new FormData(event.currentTarget);
    task(mode === "job" ? "공고와 내 경험을 대조하고 있어요." : "작업물을 저장하고 있어요.", async () => {
      const value = text.trim();
      if (mode === "job") {
        const company = fields.get("company").trim(),
          position = fields.get("position").trim();
        const data = await submitPosting(pendingPosting, { company, position, raw_text: value });
        setChat((old) => [
          ...old.filter((m) => m.data?.posting?.posting_id !== data.posting.posting_id),
          { mine: company + " · " + position + " 공고를 분석해 주세요." },
          { data },
        ]);
        setPosts((old) => [data.posting, ...old.filter((p) => p.posting_id !== data.posting.posting_id)]);
      } else {
        const github = mode === "github" && githubRequest(authors, value, fields);
        if (mode === "github" && !github) {
          setProblem(authors.profile ? "가져올 저장소를 선택해 주세요." : "본인 작성자를 선택해 주세요.");
          return;
        }
        const payload = github ? github.body : { title: fields.get("title").trim(), text: value };
        // GitHub는 30개씩 들어가서, 남은 커밋이 없을 때까지 화면이 이어서 보낸다
        const result = github
          ? await addAll((path, body) => api(works + path, "POST", body), github, (n, left) =>
              setBusy("작업물을 가져오고 있어요. " + n + "건 추가, 남은 커밋 " + left + "건"))
          : await api(works + "/" + mode, "POST", payload);
        append({ mine: modeLabel + " · " + (github ? github.label : payload.title) });
        if (mode === "portfolio")
          append({
            note: result.changed
              ? "저장했어요. 맞춤 공고에서 희망 조건과 이 문서에 맞는 공고를 확인해 보세요."
              : "이미 같은 문서가 등록돼 있어요.",
          });
        else {
          append({ note: addedNote(result) });
          if (result.error) setProblem(result.error.status ? result.error.message : failure);
          if (result.reassessing) {
            setRetry(false);
            setChecking(true);
          }
        }
      }
      setPanel(mode === "portfolio" && fromDiscovery.current ? "discover" : "");
      fromDiscovery.current = false;
      setText("");
      setMode("chat");
      setAuthors(null);
      setPrefill({});
    });
  }
  function answer(data, approve) {
    task("승인 상태를 확인하고 있어요.", async () => {
      const path = conversation(data.posting.posting_id);
      let result;
      try {
        result = await api(path + "/approval", "POST", approvalBody(data.approval, approve));
      } catch (e) {
        if (e.status === 409) await view(data.posting.posting_id);
        throw e;
      }
      setChat((old) =>
        old.map((m) =>
          m.data?.approval?.approval_id === result.approval_id
            ? { data: { ...m.data, approval: result } }
            : m,
        ),
      );
      append({ note: statuses[result.status] || "최신 공고를 확인해 주세요." });
    });
  }
  function close() {
    if (!busy) {
      if (panel === "submit" && prefill.fromChat) {
        setDrafts((old) => ({ ...old, [mode]: prefill.draft || "" }));
        setAuthors(null);
      }
      setPrefill({});
      setResumeOpen(false);
      setMode("chat");
      setPanel("");
      setProblem("");
    }
  }
  const tip = problem && (
    <p role="alert" className="error">
      {problem}
    </p>
  );
  const pending = busy && (
    <p role="status" className="pending">
      {busy}
    </p>
  );
  const list = panel === "alerts" ? alerts : panel === "saved" ? posts : items;
  const visible = matching(list, filter, selected);
  function reviewResume(fields) {
    const current = runId.current;
    const saved = resumeSaved;
    task("이력서와 공고를 대조하고 있어요.", async () => {
      const review = saved
        ? await api(conversation(saved.posting_id) + "/resume-review", "POST", fields)
        : await api("/tools/resume-review", "POST", fields);
      if (current !== runId.current) return;
      const mine = saved ? `${saved.company} ${saved.position} 공고로 이력서 진단 요청` : "지원 공고에 맞춰 이력서 진단 요청";
      append({ mine }, { resume: review });
      setResumeOpen(false);
      setPanel("");
    });
  }

  const recent = posts.slice(0, 5);
  const nav = (key) => {
    const [name, Icon] = sections[key];
    return (
      <button key={key} disabled={!!busy || (previewOnly && key !== "guide")} onClick={() => open(key)}>
        <Icon />
        {name}
      </button>
    );
  };
  return (
    <div className={"shell" + (side ? " switched" : "")}>
      {side && <button className="scrim" aria-label="메뉴 닫기" onClick={() => setSide(false)} />}
      <aside>
        <div className="brand">
          <img alt="" src="/icon.svg" width="34" height="34" />
          Proofit
          <button className="icon" aria-label="사이드바 접기" onClick={() => setSide(!side)}>
            <PanelLeft />
          </button>
        </div>
        <button className="new" onClick={home} disabled={!!busy}>
          <SquarePen />새 대화
          <Plus />
        </button>
        <nav className="careerNav">{groups.map(([label, keys]) =>
          <details open key={label}>
            <summary>{label}<ChevronDown size={15} /></summary>
            {keys.map(nav)}
          </details>)}</nav>
        <div className="recent">
          <small>공고별 대화</small>
          {recent.length ? (
            recent.map((p) => (
              <button key={p.posting_id} disabled={!!busy} onClick={() => selectPosting(p)}>
                <MessageSquareText />
                <span>
                  {p.company} · {p.position}
                </span>
              </button>
            ))
          ) : (
            <p>
              공고를 분석하면 여기에
              <br />
              대화가 저장돼요.
            </p>
          )}
        </div>
        <nav className="bottom">
          {nav("alerts")}
          {nav("guide")}
          {!account?.label && nav("reset")}
        </nav>
        <div className="profile">
          <span>
            <UserRound />
          </span>
          <div>
            {account?.label || "게스트"}<small>{account?.label ? "내 계정" : "이 브라우저에서만 저장"}</small>
          </div>
        </div>
      </aside>
      <main>
        <header>
          <button className="icon toggle" aria-label="메뉴 열기" onClick={() => setSide(!side)}>
            <Menu />
          </button>
          <div className="mainTitle">
            <span>Proofit</span> 커리어 코치
          </div>
          <button className="account" disabled={!!busy} onClick={() => open("account")}>
            {account?.label ? "내 계정" : "로그인"}
          </button>
          <button
            className="icon bell"
            onClick={() => open("alerts")}
            disabled={!!busy || previewOnly}
            aria-label={"새 소식 " + count + "건"}
          >
            <Bell />
            {count > 0 && <b>{count}</b>}
          </button>
        </header>
        <div className={chat.length ? "stage active" : "stage"}>
          {!chat.length ? (
            <div className="welcome">
              <Flight />
              <h1>
                오늘은 어떤 <em>준비</em>를 해볼까요?
              </h1>
              <p>
                {previewOnly ? (
                  <>화면 미리보기 중이에요. <span>입력한 내용은 전송되거나 저장되지 않아요.</span></>
                ) : (
                  <>채용 공고와 내 경험을 비교하고, <span>다음에 할 일을 함께 찾아봐요.</span></>
                )}
              </p>
            </div>
          ) : (
            <div className="thread" aria-live="polite">
              {chat.map((m, i) =>
                m.resume ? (
                  <ResumeReviewResult key={i} review={m.resume}
                    anchor={i === chat.length - 1 ? resumeAnchor : undefined} />
                ) : m.data ? (
                  <Fragment key={i}>
                    <Result data={m.data} busy={!!busy} onAnswer={(yes) => answer(m.data, yes)} />
                    {m.data.posting && (
                      <button className="resumeEntry" disabled={!online || !!busy}
                        onClick={() => { setResumeOpen(m.data.posting); setPanel("review"); }}>
                        <FileText aria-hidden="true" /> 이 공고로 이력서 진단
                      </button>
                    )}
                  </Fragment>
                ) : (
                  <Fragment key={i}>
                    <div className={(m.mine ? "mine" : "note") + (m.say ? " said" : "")}>{m.mine || m.note}</div>
                    {m.jump && <button className="plain" disabled={!!busy} onClick={() => open(m.jump)}>{sections[m.jump][0]} 열기</button>}
                    {m.action && <ChatAction action={m.action} busy={!!busy} onRun={() => run(m.action)} />}
                  </Fragment>
                ),
              )}
              {checking && <p className="pending">추가한 작업물로 보류 공고를 다시 검토하고 있어요.</p>}
              <div ref={bottom} />
            </div>
          )}
          <div className="composeWrap">
            {!panel && (
              <>
                {pending}
                {tip}
              </>
            )}
            {online === false && (
              <p className="error">
                세션에 연결하지 못했어요.{" "}
                <button
                  onClick={() => {
                    session.current = null;
                    start();
                  }}
                >
                  다시 연결
                </button>
              </p>
            )}
            {retry && (
              <button
                className="plain"
                onClick={() =>
                  task("재평가 요청 중", async () => {
                    await api(works + "/reassess", "POST");
                    setRetry(false);
                    setChecking(true);
                  })
                }
              >
                재평가 다시 시도
              </button>
            )}
            <div className="composer">
              <textarea
                ref={input}
                aria-label="대화"
                placeholder={modes.chat[2]}
                value={drafts.chat || ""}
                maxLength={limits.chat}
                disabled={!!busy}
                onChange={(e) => setDrafts(old => ({ ...old, chat: e.target.value }))}
                onKeyDown={(e) => {
                  if (e.key !== "Enter" || e.nativeEvent.isComposing || !online) return;
                  if (e.ctrlKey || e.metaKey || (mode === "chat" && !e.shiftKey)) {
                    e.preventDefault();
                    send();
                  }
                }}
              />
              <div className="tools">
                <button className="send" disabled={!online || !!busy} onClick={send} aria-label="입력 보내기">
                  <ArrowUp />
                </button>
              </div>
            </div>
          </div>
        </div>
        <footer>Proofit은 지원 준비를 도와드려요. 실제 지원은 직접 진행해 주세요.</footer>
      </main>
      {panel && (
        <Dialog
          title={
            (panel === "account" || panel === "loginFailed" ? (account?.label ? "내 계정" : "Proofit 로그인") : null) ||
            sections[panel]?.[0] ||
            modeLabel
          }
          close={close}
        >
          {(panel === "account" || panel === "loginFailed") && (
            <div className="accountSheet">
              {panel === "loginFailed" && <p role="alert">로그인을 완료하지 못했어요. 같은 브라우저에서 다시 시도해 주세요.</p>}
              {account?.label ? (
                <>
                  <strong>{account.label}</strong>
                  <p>로그아웃해도 계정에 저장한 공고와 작업물은 유지돼요. 이 브라우저의 게스트 기록으로 돌아갑니다.</p>
                  <button className="primary" disabled={!!busy} onClick={() => task("로그아웃 중", async () => {
                    await api("/auth/logout", "POST");
                    window.location.replace("/?login=logout");
                  })}>이 기기에서 로그아웃</button>
                </>
              ) : (
                <>
                  <p>저장한 공고와 작업물을 다른 기기에서도 이어서 확인하세요. 처음 로그인하면 계정이 만들어져요.</p>
                  <button className="primary" disabled={!account?.enabled || !!busy}
                    onClick={() => task("Google로 이동 중", async () => {
                      const { url } = await api("/auth/google", "POST");
                      window.location.assign(url);
                    })}>Google로 계속하기</button>
                  {!account?.enabled && <small>지금은 게스트로만 이용할 수 있어요.</small>}
                  <button className="plain" onClick={close}>게스트로 계속하기</button>
                  <small>게스트 기록은 계정에 합쳐지지 않아요. 이동하면 작성 중인 초안은 사라집니다.</small>
                </>
              )}
            </div>
          )}
          {panel === "review" && resumeOpen && (
            <ResumeReviewForm key={resumeSaved?.posting_id || "paste"} initial={resume} saved={resumeSaved}
              busy={!!busy} onSubmit={reviewResume} onCancel={close} />
          )}
          {panel === "manage" && <>
            <p>이 탭에서만 이력서를 유지하고 진단할 때 불러와요. 새로고침하면 지워져요.</p>
            <Importer limit={20000} onRead={remember} />
            <textarea aria-label="이력서 본문" value={resume} onChange={e => remember(e.target.value)} maxLength={20000}
              placeholder="가져온 본문을 확인하거나 이력서를 붙여넣으세요." />
            <div className="row"><button className="plain" onClick={() => remember("")}>비우기</button>
              <button className="primary" disabled={!resume.trim()} onClick={() => open("review")}>이력서 진단</button></div>
          </>}
          {panel === "entry" && <>
            {["portfolio", "til"].includes(mode) &&
              <Importer limit={limits[mode]} disabled={!!busy}
                onRead={(body, name) => {
                  setText(body);
                  setPrefill({ title: (name.startsWith("https://") ? new URL(name).hostname : name).slice(0, 200) });
                }} />}
            {mode === "github" ?
              <input aria-label="GitHub 주소" placeholder={placeholder} value={text} onChange={e => setText(e.target.value)} maxLength={500} /> :
              <textarea aria-label={modeLabel} value={text} onChange={e => setText(e.target.value)}
                readOnly={mode === "til"} placeholder={placeholder} maxLength={limits[mode]} />}
            <p>{text.length.toLocaleString()}{limits[mode] && " / " + limits[mode].toLocaleString()}자</p>
            <button className="primary" disabled={!!busy || !text.trim()} onClick={send}>내용 확인하기</button>
          </>}
          {panel === "submit" && (
            <form onSubmit={submit}>
              {mode === "job" ? (
                <>
                  <label>
                    기업명
                    <input name="company" required pattern=".*\S.*" placeholder="예) 프루핏" defaultValue={prefill.company} />
                  </label>
                  <label>
                    직무명
                    <input name="position" required pattern=".*\S.*" placeholder="예) 콘텐츠 마케터" defaultValue={prefill.position} />
                  </label>
                </>
              ) : mode === "github" && authors.profile ? (
                <>
                  <p>@{authors.profile.login} 계정이 최근 1년간 커밋한 공개 저장소예요. 가져올 저장소를 선택하세요.</p>
                  {authors.profile.repos.map((r) => (
                    <label className="author" key={r.repo}>
                      <input type="checkbox" name="repos" value={r.repo} defaultChecked />
                      {r.repo} · {r.commits}건
                    </label>
                  ))}
                  {!authors.profile.repos.length && <p>최근 1년간 커밋한 공개 저장소가 없어요.</p>}
                  <p>
                    이 계정으로 작성한 커밋만 가져와요. 커밋 수는 GitHub 기여 기록 기준이라 병합 커밋도 세지만, 병합 커밋은
                    직접 한 작업이 아니라서 가져오지 않아요. 계정에 연결되지 않은 이메일로 남긴 커밋도 빠지니, 그런 커밋은
                    저장소 주소로 넣고 작성자를 골라 주세요.
                  </p>
                </>
              ) : mode === "github" ? (
                <>
                  <p>본인이 작성한 커밋의 작성자만 선택하세요.</p>
                  {authors.authors.map((a) => (
                    <label className="author" key={a.author_id}>
                      <input type="checkbox" name="authors" value={a.author_id} />
                      {a.label} · {a.commits}건<small>{a.author_id}</small>
                    </label>
                  ))}
                  {authors.more && (
                    <p>일부 작성자만 표시돼요. 찾는 사람이 없으면 커밋 주소로 시도해 주세요.</p>
                  )}
                </>
              ) : (
                <>
                  <label>
                    제목
                    <input
                      name="title"
                      required
                      pattern=".*\S.*"
                      placeholder={mode === "til" ? "예) 고객 인터뷰 분석" : "예) 콘텐츠 마케팅 포트폴리오"}
                      maxLength={200}
                      defaultValue={prefill.title}
                    />
                  </label>
                  <p>
                    {mode === "portfolio"
                      ? "저장하면 기존 제출용 문서가 교체됩니다. 문서 자체는 성과를 입증하는 근거가 되지 않아요."
                      : "가져온 경험 자료는 본인 진술로 표시돼요. 본인 자료만 등록하세요. 추가하면 보류 공고를 다시 검토합니다."}
                  </p>
                </>
              )}
              <p className="preview">{text}</p>
              <button disabled={!!busy} className="primary">
                {mode === "job" ? "공고 분석하기" : mode === "github" ? (authors?.profile ? "선택한 저장소에서 커밋 추가" : "선택한 커밋 추가") : "저장하기"}
              </button>
            </form>
          )}
          {panel === "discover" && (
            <Discovery busy={!!busy} save={selectPosting} portfolio={() => choose("portfolio")} browse={() => open("jobs")} />
          )}
          {panel === "guide" && (
            <>
              <ol>
                <li>대화에서 제안한 기능은 버튼을 눌러 열 수 있어요.</li>
                <li>채용 공고에서 공고를 찾거나 직접 분석할 수 있어요.</li>
                <li>내 커리어에서 GitHub와 경험 자료를 추가하면 보류 공고를 다시 검토해요.</li>
                <li>지원 준비에서 이력서를 진단하거나 저장한 공고의 면접 질문을 연습하세요.</li>
                <li>포트폴리오는 수정할 원문으로 사용해요. 검토 후 승인한 문장만 모의 지원함에 남아요.</li>
              </ol>
              <p>개인정보와 비밀 키는 입력하지 마세요. 게스트 기록은 이 브라우저에서만 이어집니다.</p>
            </>
          )}
          {panel === "reset" && (
            <>
              <p>
                이 브라우저의 게스트 공고, 작업물, 알림, 모의 지원 기록을 모두 삭제합니다. 되돌릴 수 없어요.
              </p>
              <button
                disabled={!!busy}
                className="primary danger"
                onClick={() =>
                  task("초기화하는 중", async () => {
                    await api("/session", "DELETE");
                    clear();
                    setResumeOpen(false);
                    session.current = null;
                    await start();
                  })
                }
              >
                모두 삭제하고 새로 시작
              </button>
            </>
          )}
          {panel === "library" && <Library links={notionLinks} setLinks={setNotionLinks} choose={choose} items={items} busy={!!busy} />}
          {panel === "jobs" && <JobFilters jobs={items} query={filter} search={setFilter} selected={selected} change={change} />}
          {panel === "saved" && <input type="search" placeholder="기업명 또는 직무 검색" aria-label="공고 검색"
            value={filter} onChange={e => setFilter(e.target.value)} />}
          {["saved", "jobs", "library", "alerts", "outbox"].includes(panel) && !busy && !problem && (
            <>
              {!visible.length && !(panel === "library" && notionLinks.length) && (
                <p className="empty">
                  {filter || Object.values(selected).some(v => v.length)
                    ? "검색 결과가 없어요."
                    : {
                        saved: "아직 저장한 공고가 없어요.",
                        jobs: "현재 수집된 공고가 없어요.",
                        library: "위에서 첫 자료를 추가해 보세요.",
                        alerts: "저장한 공고에 중요한 변화가 생기면 알려드릴게요.",
                        outbox: "검토 후 승인한 문장이 여기에 표시돼요.",
                      }[panel]}
                </p>
              )}
              {visible.map((i) =>
                panel === "library" && i.proof ? (
                  <ExperienceCard key={i.evidence_id} work={i} />
                ) : panel === "library" ? (
                  <details key={i.evidence_id}>
                    <summary>
                      {i.title}
                      <ChevronDown />
                    </summary>
                    <p className="original">{i.excerpt}</p>
                  </details>
                ) : panel === "outbox" ? (
                  <div className="savedText" key={i.approval_id}>
                    <strong>
                      {posts.find((p) => p.posting_id === i.posting_id)?.company || "모의 지원"} · v
                      {i.posting_version}
                    </strong>
                    <p>{i.sentence}</p>
                  </div>
                ) : (
                  <div key={i.id || i.posting_id} className="listing">
                    <button className="item" onClick={() => selectPosting(i)}>
                      <span>
                        {i.company} · {i.position}
                        {panel === "jobs" && <small>{[i.location, i.seniority, i.employment].filter(Boolean).join(" · ")}</small>}
                        <small>
                          {panel === "alerts"
                            ? (i.read_at ? "읽음 · " : "새 소식 · ") + alertInfo(i).cause
                            : panel === "jobs" && !i.saved
                              ? "저장하고 분석하기"
                              : "대화 열기"}
                        </small>
                      </span>
                      <ChevronRight />
                    </button>
                    {panel === "alerts" && <AlertChanges alert={i} />}
                    {panel === "jobs" && i.source_url?.startsWith("https://") && (
                      <a href={i.source_url} rel="noopener noreferrer" target="_blank">
                        원문 보기 ↗
                      </a>
                    )}
                  </div>
                ),
              )}
            </>
          )}
          {pending}
          {tip}
        </Dialog>
      )}
    </div>
  );
}

// 알림 한 건에서 판단이 바뀐 요건과 이유(#111). 판단 자체는 적합도 검증이 내리고, 여기서는 이전·이후만 보인다
function AlertChanges({ alert }) {
  const info = alertInfo(alert);
  return (
    <div className="alertChanges">
      <p>
        {info.decision && <strong>{info.decision} · </strong>}
        {alert.reason}
      </p>
      {info.requirements.length > 0 && (
        <ul>
          {info.requirements.map((r) => (
            <li key={r.key}>
              <span>{r.text}</span>
              <small>
                {r.before} → {r.after}
                {r.postingChanged && " · 공고 문구가 바뀜"}
              </small>
              {r.note && <small className="note">{r.note}</small>}
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
