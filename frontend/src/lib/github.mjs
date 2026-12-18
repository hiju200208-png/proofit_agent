// GitHub 입력. 저장소·커밋·PR 주소는 작성자를 고르고, 프로필 주소나 계정 이름은 저장소를 고른다(#116).
// 백엔드 parse_profile과 같은 규칙이다. 계정은 영문·숫자·하이픈 39자까지이고 하이픈으로 시작하지 않는다.
const PROFILE = /^(?:(?:https?:\/\/)?(?:www\.)?github\.com\/)?@?([A-Za-z0-9][A-Za-z0-9-]{0,38})\/?(?:[?#].*)?$/;

export const isProfile = (text) => PROFILE.test(text.trim());

// 양식에 보여 줄 선택지. 프로필이면 { profile: { login, repos } }, 저장소면 기존 작성자 목록을 그대로 돌려준다.
export async function previewGithub(api, works, url) {
  url = url.trim();
  if (isProfile(url)) return { profile: await api(works + "/github/profile/preview", "POST", { url }) };
  return api(works + "/github/preview", "POST", { url });
}

// 등록 요청. 고른 것이 없으면 null을 돌려주고, 화면이 다시 고르라고 알린다.
export function githubRequest(found, url, fields) {
  if (found.profile) {
    const repos = fields.getAll("repos");
    return repos.length ? { path: "/github/profile", body: { url, repos }, label: "@" + found.profile.login } : null;
  }
  const author_ids = fields.getAll("authors");
  return author_ids.length ? { path: "/github", body: { url, author_ids }, label: found.repo } : null;
}

// 서버는 한 번에 30개씩 넣고 남은 수(left)를 알려 준다. 남은 것이 없을 때까지 같은 요청을 이어서 보낸다.
// 이미 넣은 커밋은 서버가 건너뛰어서 다시 보내도 안전하다. 재평가는 서버가 묶어서 한 번 더 돌린다.
// 프로필 등록은 남은 커밋 목록(pending)을 돌려준다. 다음 요청에 그대로 실으면 서버가 커밋 목록을 다시 읽지 않는다.
// pending이 없으면(저장소 링크, 또는 너무 많을 때) 빼고 보내서 서버가 목록을 새로 읽게 한다.
// 새로 들어간 것이 없거나 너무 많이 돌면 멈춘다. 중간에 실패하면 그때까지 넣은 결과와 오류를 함께 돌려준다.
export const MAX_ROUNDS = 40;

export async function addAll(send, request, onStep = () => {}) {
  const total = { evidence_ids: [], left: 0, reassessing: false, error: null };
  let body = request.body;
  for (let round = 0; round < MAX_ROUNDS; round++) {
    let result;
    try {
      result = await send(request.path, body);
    } catch (error) {
      if (!total.evidence_ids.length) throw error;
      total.error = error;
      return total;
    }
    total.evidence_ids.push(...result.evidence_ids);
    total.left = result.left || 0;
    total.reassessing ||= !!result.reassessing;
    if (!total.left || !result.evidence_ids.length) break;
    body = { ...request.body };
    if (result.pending) body.pending = result.pending;
    onStep(total.evidence_ids.length, total.left);
  }
  return total;
}

// 등록을 마친 뒤 대화에 남길 문장
export function addedNote(total) {
  const n = total.evidence_ids.length;
  return (
    (n ? "작업물 " + n + "건을 추가했어요." : "새로 추가된 작업물이 없어요.") +
    (total.left ? " 남은 커밋 " + total.left + "건은 같은 주소로 다시 넣으면 이어서 등록돼요." : "")
  );
}

// 등록한 프로필의 새 작업 확인(#118) 결과를 대화에 남길 문장
export function checkedNote(result) {
  if (result.running) return "이미 새 작업을 확인하고 있어요. 잠시 후 다시 물어봐 주세요.";
  if (!result.added) return "새로 올린 작업이 없어요. 마지막 확인 이후 push한 본인 커밋이 없어요.";
  return (
    "새 커밋 " + result.added + "건을 작업물로 넣었어요." +
    (result.left ? " 남은 " + result.left + "건은 다음 확인 때 이어서 넣어요." : "")
  );
}
