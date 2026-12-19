const roles = [
  ["모바일", /android|ios\b|mobile|모바일/i],
  ["프론트엔드", /front[ -]?end|프론트/i],
  ["백엔드", /back[ -]?end|서버|백엔드/i],
  ["풀스택", /full[ -]?stack|풀스택/i],
  ["AI·데이터", /\b(ai|ml|data|llm|nlp)\b|machine learning|데이터|인공지능/i],
  ["인프라·보안", /devops|sre\b|cloud|infra|security|보안|인프라/i],
  ["디자인", /design|디자인/i],
  ["기획·PM", /product manager|기획|\bpm\b/i],
  ["마케팅", /marketing|마케팅/i],
  ["개발 기타", /engineer|developer|개발/i],
];

export const facets = { role: "직무", company: "기업", location: "근무 지역", seniority: "경력", employment: "고용 형태" };

const aliases = { seoul: "서울", busan: "부산", "full time": "풀타임", "part time": "파트타임" };
// 고용 형태에서만 인턴 표기를 하나로 묶는다. 경력의 Intern은 그대로 둔다.
const employment = { intern: "인턴", internship: "인턴" };

export function category(job, key) {
  if (key === "role") return roles.find(([, rule]) => rule.test(job.position))?.[0] || "기타";
  const value = job[key]?.trim() || "미표기";
  if (key === "company") return value;
  const name = value.toLowerCase().replaceAll("-", " ");
  return (key === "employment" && employment[name]) || aliases[name] || value;
}

export function matching(jobs, query, selected) {
  const term = query.trim().toLowerCase();
  return jobs.filter(job => [job.company, job.position].join(" ").toLowerCase().includes(term)
    && Object.entries(selected).every(([key, values]) => !values.length || values.includes(category(job, key))));
}

export function notionLink(input) {
  try {
    const url = new URL(input.trim());
    if (url.protocol === "https:" && !url.username && !url.password && !url.port &&
        /(^|\.)notion\.(so|site|com)$/.test(url.hostname) &&
        (url.pathname !== "/" || url.hostname.endsWith(".notion.site"))) return url.href;
  } catch { /* 입력 중인 주소 */ }
  return "";
}
