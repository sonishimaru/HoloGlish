// HoloGlish フロントエンド
// - /api/search を叩いて結果を表示
// - YouTube IFrame Player で該当秒から再生、prev/next で用例を巡回、連続再生に対応
// - 再生速度・ループ・リプレイ・キーボード操作・前後トランスクリプト（/api/context）
// - 検索条件は URL ハッシュに反映され、共有・リロードで復元できる

const state = {
  results: [],
  index: -1,
  page: 1,
  pageSize: 20,
  total: 0,
  partial: false, // 打ち切って返した（total は下限）
  query: "",
  sort: "date",
  speed: 1,
  loop: false,
  clipMode: false, // ±5秒クリップ: 該当箇所の前後を強調ループ
  clipRadius: 5,
  preroll: 2,      // 既定の再生開始を該当語の何秒前にするか（頭出しの余裕）
  player: null,
  playerReady: false,
  pollTimer: null,
  ctxToken: 0,
  pendingClip: null, // 共有リンクで指定された用例 {v, t}
  searchToken: 0,    // 検索の世代。古い検索の結果・進捗を捨てるのに使う
  expand: true,      // 表記ゆれ（漢字⇔かな・のばし棒）も含めて探すか
  inflect: false,    // 活用形も含めて探すか（楽しい → 楽しかった）
  aliases: true,     // メンバーの愛称も含めて探すか（すいせい → すいちゃん・星街）
  variants: [],      // 語ごとに、入力以外に含めた表記（ハイライト・表示用）
};

const $ = (id) => document.getElementById(id);

// ---------- YouTube IFrame API ----------
window.onYouTubeIframeAPIReady = function () {
  state.player = new YT.Player("player", {
    playerVars: { playsinline: 1, rel: 0 },
    events: {
      onReady: () => {
        state.playerReady = true;
        applySpeed();
      },
    },
  });
};

function applySpeed() {
  if (state.playerReady && state.player && state.player.setPlaybackRate) {
    try { state.player.setPlaybackRate(state.speed); } catch (_) { /* noop */ }
  }
}

// 再生開始位置: クリップモードなら該当箇所の clipRadius 秒前、
// 通常は該当語の preroll 秒前（頭出しの余裕）から始める。
function clipStartSeconds(r) {
  const lead = state.clipMode ? state.clipRadius : state.preroll;
  return Math.max(0, Math.floor(r.start - lead));
}

// 再生終端: クリップモードなら「該当箇所の clipRadius 秒後」、
// それ以外はセグメント終端＋余韻
function clipEndSeconds(r) {
  if (state.clipMode) return r.start + state.clipRadius;
  return r.start + Math.max(r.dur || 0, 2) + 1.0;
}

function playCurrent() {
  const r = state.results[state.index];
  if (!r) return;
  $("player-area").classList.remove("hidden");
  renderNowPlaying(r);
  markActiveRow();
  loadContext(r);
  writeHash(); // 再生中の用例（＋クリップ状態）を共有URLへ反映

  const startSeconds = clipStartSeconds(r);
  const doLoad = () => {
    state.player.loadVideoById({ videoId: r.video_id, startSeconds });
    applySpeed();
  };
  if (state.playerReady && state.player && state.player.loadVideoById) {
    doLoad();
  } else {
    // プレイヤー未準備なら準備でき次第再生
    const wait = setInterval(() => {
      if (state.playerReady) { clearInterval(wait); doLoad(); }
    }, 120);
  }
  startSegmentWatch(r);
}

// 終端の監視: クリップモード or ループなら区間の先頭へ、連続再生なら次の用例へ
function startSegmentWatch(r) {
  if (state.pollTimer) clearInterval(state.pollTimer);
  const startSeconds = clipStartSeconds(r);
  const end = clipEndSeconds(r);
  state.pollTimer = setInterval(() => {
    if (!state.playerReady || !state.player.getCurrentTime) return;
    const t = state.player.getCurrentTime();
    if (t >= end) {
      // クリップモードとループは区間を繰り返す
      if (state.clipMode || state.loop) {
        state.player.seekTo(startSeconds, true);
        return;
      }
      clearInterval(state.pollTimer);
      if ($("autoplay").checked && state.index < state.results.length - 1) {
        goNext();
      }
    }
  }, 300);
}

function replayCurrent() {
  const r = state.results[state.index];
  if (!r || !state.playerReady) return;
  state.player.seekTo(clipStartSeconds(r), true);
  state.player.playVideo();
  startSegmentWatch(r);
}

// ±5秒クリップの ON/OFF。ON にすると即その区間の先頭から再生し直す。
function toggleClip(force) {
  state.clipMode = (typeof force === "boolean") ? force : !state.clipMode;
  const btn = $("clip-btn");
  btn.classList.toggle("active", state.clipMode);
  btn.setAttribute("aria-pressed", String(state.clipMode));
  if (state.index >= 0) { replayCurrent(); writeHash(); }
}

// ループの ON/OFF（用例をそのまま繰り返す）。
function toggleLoop(force) {
  state.loop = (typeof force === "boolean") ? force : !state.loop;
  const btn = $("loop-btn");
  btn.classList.toggle("active", state.loop);
  btn.setAttribute("aria-pressed", String(state.loop));
}

// 再生中の用例へのリンクをコピー（YouGlish の共有相当）
async function shareCurrent() {
  if (state.index < 0) return;
  writeHash(); // 最新のクリップ情報を URL に反映
  const url = location.href;
  const btn = $("share-btn");
  const done = (msg) => { btn.textContent = msg; setTimeout(() => { btn.textContent = "🔗 共有"; }, 1500); };
  try {
    await navigator.clipboard.writeText(url);
    done("✓ コピーしました");
  } catch (_) {
    // clipboard 不可の環境ではプロンプトで手動コピー
    window.prompt("この用例へのリンク:", url);
  }
}

function togglePlay() {
  if (!state.playerReady || !state.player.getPlayerState) return;
  const s = state.player.getPlayerState();
  if (s === YT.PlayerState.PLAYING) state.player.pauseVideo();
  else state.player.playVideo();
}

function goNext() {
  if (state.index < state.results.length - 1) { state.index++; playCurrent(); }
  else { loadPage(state.page + 1, true); } // 次ページの先頭へ
}
function goPrev() {
  if (state.index > 0) { state.index--; playCurrent(); }
}

// ---------- レンダリング ----------
// クエリ語の全出現箇所をハイライト（大小文字無視）
// ハイライトする語: 入力した各語 + 表記ゆれで含めた表記（「たのしい」なら「楽しい」も）
function hlNeedles() {
  const words = (state.query || "").trim().split(/\s+/).filter(Boolean);
  return words.concat(...(state.variants || []));
}

function highlight(text, needles) {
  // 正規化の影響で生テキストに出現しない語はハイライトされないが、結果自体は正しい。
  needles = (needles || []).map((s) => s.toLowerCase()).filter(Boolean);
  if (!needles.length) return escapeHtml(text);
  const lower = text.toLowerCase();
  let out = "";
  let i = 0;
  while (i < text.length) {
    let best = -1, blen = 0;
    for (const nd of needles) {
      const hit = lower.indexOf(nd, i);
      // 同じ位置なら長い方（「楽しい」と「楽」なら「楽しい」）
      if (hit >= 0 && (best < 0 || hit < best || (hit === best && nd.length > blen))) {
        best = hit; blen = nd.length;
      }
    }
    if (best < 0) { out += escapeHtml(text.slice(i)); break; }
    out += escapeHtml(text.slice(i, best));
    out += "<mark>" + escapeHtml(text.slice(best, best + blen)) + "</mark>";
    i = best + blen;
  }
  return out;
}
function escapeHtml(s) {
  return s.replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}
function fmtTime(sec) {
  sec = Math.floor(sec);
  const m = Math.floor(sec / 60), s = sec % 60;
  return `${m}:${String(s).padStart(2, "0")}`;
}

// ---------- 検索中の見せ方 ----------
// 静的モードの検索は索引と本文を都度ダウンロードするので、回線によっては数秒かかる。
// 何も起きていないように見せないため、行の骨組みと取得の進み具合を出す。
const SKELETON_ROWS = 6;

function renderSkeleton(n = SKELETON_ROWS) {
  const ul = $("results");
  ul.innerHTML = "";
  for (let i = 0; i < n; i++) {
    const li = document.createElement("li");
    li.className = "result skeleton";
    li.setAttribute("aria-hidden", "true");
    li.innerHTML =
      '<div class="time"><span class="sk sk-time"></span></div>' +
      '<div class="body"><div class="who"><span class="sk sk-who"></span></div>' +
      '<div class="snippet"><span class="sk sk-line"></span>' +
      '<span class="sk sk-line short"></span></div></div>';
    ul.appendChild(li);
  }
}

function setSearching(on) {
  $("search-btn").disabled = on;
  $("results").setAttribute("aria-busy", on ? "true" : "false");
}

// 進捗の文言。候補動画の総数が分かっているので「あと何本か」が伝わる。
function progressLabel(p) {
  if (!p || p.phase === "index") return "索引を読み込み中…";
  if (!p.candidates) return "検索中…";
  const seen = Math.min(p.scanned, p.candidates);
  return `候補 ${p.candidates.toLocaleString()} 本を新しい順に確認中… ` +
    `${seen.toLocaleString()} 本目・用例 ${p.hits.toLocaleString()} 件`;
}

function renderResults() {
  const ul = $("results");
  ul.innerHTML = "";
  state.results.forEach((r, i) => {
    const li = document.createElement("li");
    li.className = "result";
    li.dataset.i = i;
    li.innerHTML = `
      <div class="time">${fmtTime(r.start)}</div>
      <div class="body">
        <div class="who"><span class="who-name">${escapeHtml(memberName(r))}</span>
          <span class="badge">${escapeHtml(r.branch || "")}</span>
          <span class="badge">${escapeHtml(r.sub_kind || "")}</span>
        </div>
        <div class="snippet">${highlight(r.snippet || r.text || "", hlNeedles())}</div>
      </div>`;
    li.addEventListener("click", () => { state.index = i; playCurrent(); });
    ul.appendChild(li);
  });
  markActiveRow();
}

function markActiveRow() {
  document.querySelectorAll(".result").forEach((el) => {
    el.classList.toggle("active", Number(el.dataset.i) === state.index);
  });
}

function renderNowPlaying(r) {
  $("now-member").textContent = memberName(r);
  $("now-tags").innerHTML =
    `<span class="tag">${escapeHtml(r.branch || "")}</span>` +
    `<span class="tag">${escapeHtml(r.lang || "")}</span>`;
  $("now-title").textContent = r.title || "";
  $("now-caption").innerHTML = highlight(r.text || "", hlNeedles());
  $("counter").textContent = `${state.index + 1} / ${state.results.length}（全 ${totalLabel()}）`;
  $("prev-btn").disabled = state.index <= 0;
}

// 前後のトランスクリプト（YouGlish 風）
async function loadContext(r) {
  const box = $("context");
  const token = ++state.ctxToken;
  box.innerHTML = "";
  try {
    const data = await Api.context({ video_id: r.video_id, start: r.start, window: 3 });
    if (token !== state.ctxToken) return; // 古いレスポンスは破棄
    (data.segments || []).forEach((s) => {
      const li = document.createElement("li");
      li.className = "ctx-line" + (s.is_current ? " current" : "");
      li.innerHTML = `<span class="ctx-t">${fmtTime(s.start)}</span>` +
        `<span class="ctx-x">${highlight(s.text || "", hlNeedles())}</span>`;
      li.addEventListener("click", () => {
        if (state.playerReady) {
          state.player.seekTo(Math.max(0, Math.floor(s.start)), true);
          state.player.playVideo();
        }
      });
      box.appendChild(li);
    });
  } catch (_) { /* 文脈は補助情報なので失敗しても本体は動く */ }
}

// 表記ゆれ・活用形で含めた表記を明示する（何を探したのかが見えないと結果を信用できない）
const VARIANTS_SHOWN = 6;
function variantsLabel() {
  const all = [...new Set((state.variants || []).flat())];
  if (!all.length) return "";
  const shown = all.slice(0, VARIANTS_SHOWN).join("・");
  const more = all.length > VARIANTS_SHOWN ? ` ほか${all.length - VARIANTS_SHOWN}件` : "";
  return `（${shown}${more} も含む）`;
}

// ローマ字入力への「もしかして」。押すとその語で検索し直す（勝手に置き換えはしない）
function renderSuggestion(text) {
  const box = $("dym");
  box.innerHTML = "";
  if (!text || text === state.query) { box.classList.add("hidden"); return; }
  const b = document.createElement("button");
  b.type = "button";
  b.className = "linklike";
  b.textContent = text;
  b.addEventListener("click", () => { $("q").value = text; doSearch(); });
  box.append("もしかして: ", b);
  box.classList.remove("hidden");
}

// 打ち切って返した場合、total は下限なので「N+ 件」と表す
function totalLabel() {
  return `${state.total}${state.partial ? "+" : ""} 件`;
}

function renderPager() {
  const pager = $("pager");
  const known = Math.ceil(state.total / state.pageSize) || 1;
  // 打ち切った場合はこの先にも一致があり得るので、次ページへ進めるようにする
  const pages = state.partial ? Math.max(known, state.page + 1) : known;
  pager.innerHTML = "";
  if (state.total === 0) return;
  const prev = document.createElement("button");
  prev.textContent = "← 前のページ";
  prev.disabled = state.page <= 1;
  prev.onclick = () => loadPage(state.page - 1);
  const info = document.createElement("span");
  info.textContent = ` ${state.page} / ${pages}${state.partial ? "+" : ""} `;
  info.style.alignSelf = "center";
  const next = document.createElement("button");
  next.textContent = "次のページ →";
  next.disabled = state.page >= pages;
  next.onclick = () => loadPage(state.page + 1);
  pager.append(prev, info, next);
}

// ---------- URL 同期（共有・復元） ----------
// includeClip=true のとき、再生中の用例(video_id + 秒)も URL に載せ、
// 共有リンクからその用例へ直接ジャンプできるようにする（YouGlish 風）。
function writeHash(includeClip = true) {
  const p = new URLSearchParams();
  if (state.query) p.set("q", state.query);
  const branch = $("f-branch").value, member = $("f-member").value, lang = $("f-lang").value;
  if (branch) p.set("branch", branch);
  if (member) p.set("member", member);
  if (lang) p.set("lang", lang);
  if (state.sort && state.sort !== "date") p.set("sort", state.sort);
  if (!state.expand) p.set("nv", "1"); // 表記ゆれを含めない（既定は含める）
  if (state.inflect) p.set("infl", "1"); // 活用形も含める（既定は含めない）
  if (!state.aliases) p.set("na", "1"); // 愛称を含めない（既定は含める）
  const r = includeClip ? state.results[state.index] : null;
  if (r) {
    p.set("v", r.video_id);
    p.set("t", Math.floor(r.start));
    if (state.clipMode) p.set("clip", "1"); // 共有リンクを±5秒クリップで開く
  }
  const s = p.toString();
  const next = s ? `#${s}` : "#";
  if (location.hash !== next) history.replaceState(null, "", next);
}

function readHash() {
  const p = new URLSearchParams(location.hash.replace(/^#/, ""));
  return {
    q: p.get("q") || "",
    branch: p.get("branch") || "",
    member: p.get("member") || "",
    lang: p.get("lang") || "",
    sort: p.get("sort") || "date",
    v: p.get("v") || "",
    t: p.get("t") || "",
    clip: p.get("clip") === "1",
    expand: p.get("nv") !== "1",
    inflect: p.get("infl") === "1",
    aliases: p.get("na") !== "1",
  };
}

// ---------- API ----------
async function loadPage(page, playFirst = false) {
  page = Math.max(1, page);
  const branch = $("f-branch").value, member = $("f-member").value, lang = $("f-lang").value;

  writeHash();
  hideLanding();
  closeSuggest();

  // 世代を進める。これ以降に古い検索が返ってきても、その結果と進捗は捨てる。
  const token = ++state.searchToken;
  const fresh = () => token === state.searchToken;

  setSearching(true);
  renderSuggestion(null); // 前の検索の「もしかして」を残さない
  $("status").textContent = progressLabel(null);
  renderSkeleton();
  $("pager").innerHTML = "";

  let data;
  try {
    data = await Api.search({
      q: state.query, page, page_size: state.pageSize,
      branch, member, lang, sort: state.sort, expand: state.expand, inflect: state.inflect,
      aliases: state.aliases,
    }, (p) => { if (fresh()) $("status").textContent = progressLabel(p); });
  } catch (_) {
    if (!fresh()) return;
    setSearching(false);
    $("results").innerHTML = "";
    $("status").textContent = "検索に失敗しました。通信状況を確認して、もう一度お試しください。";
    return;
  }
  if (!fresh()) return;  // より新しい検索が始まっている
  setSearching(false);

  state.results = data.results || [];
  state.variants = data.variants || [];
  renderSuggestion(data.suggestion);
  state.total = data.total || 0;
  state.partial = !!data.partial;
  state.page = data.page || page;
  state.index = -1;

  $("status").textContent = state.total
    ? `「${state.query}」の用例: ${totalLabel()}${variantsLabel()}`
    : `「${state.query}」は見つかりませんでした${variantsLabel()}`;

  renderResults();
  renderPager();

  // 共有リンク由来の用例指定があれば、その用例を選んで再生
  let startIndex = -1;
  if (state.pendingClip && state.results.length) {
    const { v, t } = state.pendingClip;
    startIndex = state.results.findIndex(
      (r) => r.video_id === v && Math.abs(Math.floor(r.start) - t) <= 1
    );
    state.pendingClip = null;
  }

  if (state.results.length && startIndex >= 0) {
    state.index = startIndex;
    playCurrent();
  } else if (state.results.length && (playFirst || page === 1)) {
    state.index = 0;
    playCurrent();
  } else if (!state.results.length) {
    $("player-area").classList.add("hidden");
  }
}

async function doSearch(e) {
  if (e) e.preventDefault();
  state.query = $("q").value.trim();
  if (!state.query) return;
  saveRecent(state.query);
  await loadPage(1, true);
}

async function loadFacets() {
  try {
    const data = await Api.facets();
    fill($("f-branch"), data.branches, "全ブランチ");
    fill($("f-member"), data.members, "全メンバー");
    fill($("f-lang"), data.langs, "全言語");
  } catch (_) { /* DB 未生成でも UI は動く */ }
}
function fill(sel, items, allLabel) {
  const keep = sel.value;
  sel.innerHTML = `<option value="">${allLabel}</option>`;
  (items || []).forEach((v) => {
    // 文字列（ブランチ・言語）と {value,label}（メンバー）の両方を許容
    const value = (v && typeof v === "object") ? v.value : v;
    const label = (v && typeof v === "object") ? v.label : v;
    const o = document.createElement("option");
    o.value = value; o.textContent = label; sel.appendChild(o);
  });
  if (keep) sel.value = keep;
}

// 表示名（日本語優先、無ければ英語表記）
function memberName(r) {
  return (r && (r.member_ja || r.member)) || "";
}

// ---------- 検索履歴（localStorage、最近の検索を再利用） ----------
const RECENT_KEY = "hologlish:recent";
const RECENT_MAX = 10;

function getRecent() {
  try { return JSON.parse(localStorage.getItem(RECENT_KEY) || "[]"); }
  catch (_) { return []; }
}
function saveRecent(q) {
  q = (q || "").trim();
  if (!q) return;
  try {
    const list = getRecent().filter((x) => x !== q);
    list.unshift(q);
    localStorage.setItem(RECENT_KEY, JSON.stringify(list.slice(0, RECENT_MAX)));
  } catch (_) { /* localStorage 不可でも本体は動く */ }
}
function clearRecent() {
  try { localStorage.removeItem(RECENT_KEY); } catch (_) { /* noop */ }
  renderRecent();
}
function renderRecent() {
  const wrap = $("recent-wrap"), box = $("recent");
  const list = getRecent();
  box.innerHTML = "";
  if (!list.length) { wrap.classList.add("hidden"); return; }
  list.forEach((w) => {
    const b = document.createElement("button");
    b.type = "button"; b.className = "chip"; b.textContent = w;
    b.addEventListener("click", () => { $("q").value = w; doSearch(); });
    box.appendChild(b);
  });
  wrap.classList.remove("hidden");
}

// ---------- 入力補完（サジェスト） ----------
// 「何を検索できるのか分からない」を減らすため、実際に配信で話されている
// 言い回しを前方一致で出す。候補は必ずヒットする（本文から作った語彙なので）。
// IME 変換中は Enter / ↑↓ を横取りしない（変換確定を邪魔しない）。
const AC_MAX = 8;
const AC_DEBOUNCE = 80;
const ac = { items: [], active: -1, token: 0, timer: null };

function acOpen() {
  return !$("ac").classList.contains("hidden");
}

function closeSuggest() {
  // 保留中の更新（デバウンス待ち・取得中）を無効にする。
  // これを忘れると、検索を始めた直後に古い候補が開き直してしまう。
  clearTimeout(ac.timer);
  ac.token++;
  const box = $("ac");
  box.classList.add("hidden");
  box.innerHTML = "";
  ac.items = [];
  ac.active = -1;
  $("q").setAttribute("aria-expanded", "false");
  $("q").removeAttribute("aria-activedescendant");
}

function markActiveSuggest() {
  const box = $("ac");
  [...box.children].forEach((li, i) => {
    const on = i === ac.active;
    li.classList.toggle("active", on);
    li.setAttribute("aria-selected", on ? "true" : "false");
  });
  const cur = box.children[ac.active];
  if (cur) {
    $("q").setAttribute("aria-activedescendant", cur.id);
    cur.scrollIntoView({ block: "nearest" });
  } else {
    $("q").removeAttribute("aria-activedescendant");
  }
}

function chooseSuggest(i) {
  const word = ac.items[i];
  if (!word) return;
  $("q").value = word.t;
  closeSuggest();
  doSearch();
}

function renderSuggest(items) {
  const box = $("ac");
  if (!items.length) { closeSuggest(); return; }
  ac.items = items;
  ac.active = -1;
  box.innerHTML = "";
  items.forEach((w, i) => {
    const li = document.createElement("li");
    li.id = `ac-opt-${i}`;
    li.className = "ac-item";
    li.setAttribute("role", "option");
    li.setAttribute("aria-selected", "false");
    li.textContent = w.t;
    // 読みで当たった候補は読みを添える（「たの」→ 楽しい たのしい）。
    // 愛称はだれの呼び方かを添える（「ふぶ」→ フブちゃん 白上フブキ）
    if (w.reading || w.hint) {
      const rd = document.createElement("span");
      rd.className = "ac-reading";
      rd.textContent = w.reading || w.hint;
      li.appendChild(rd);
    }
    // blur より先に拾う（クリックしたときに候補が閉じて空振りしないように）
    li.addEventListener("mousedown", (e) => { e.preventDefault(); chooseSuggest(i); });
    box.appendChild(li);
  });
  box.classList.remove("hidden");
  $("q").setAttribute("aria-expanded", "true");
}

async function updateSuggest() {
  if (!Api.suggest) return;
  const prefix = $("q").value;
  const token = ++ac.token;
  let items = [];
  try { items = await Api.suggest(prefix, AC_MAX); } catch (_) { items = []; }
  // 打ち直しの途中で返ってきた古い候補は捨てる
  if (token !== ac.token || $("q").value !== prefix) return;
  renderSuggest(items);
}

function scheduleSuggest() {
  clearTimeout(ac.timer);
  ac.timer = setTimeout(updateSuggest, AC_DEBOUNCE);
}

function onSuggestKey(e) {
  if (e.isComposing) return;  // IME 変換中はすべて入力欄に任せる
  if (e.key === "Escape") { if (acOpen()) { e.preventDefault(); closeSuggest(); } return; }
  if (e.key === "Enter") {
    if (acOpen() && ac.active >= 0) { e.preventDefault(); chooseSuggest(ac.active); }
    return;
  }
  if (e.key !== "ArrowDown" && e.key !== "ArrowUp") return;
  if (!acOpen()) { if (e.key === "ArrowDown") scheduleSuggest(); return; }
  if (!ac.items.length) return;
  e.preventDefault();
  const step = e.key === "ArrowDown" ? 1 : -1;
  ac.active = (ac.active + step + ac.items.length) % ac.items.length;
  markActiveSuggest();
}

// ---------- ランディング（検索前）: カバレッジ統計 + おすすめ検索 ----------
const SUGGESTED = ["おはよ", "ありがと", "ぺこ", "こんにちは", "hello", "です", "配信", "ました"];

async function loadLanding() {
  const landing = $("landing");
  const sug = $("suggestions");
  sug.innerHTML = "";
  SUGGESTED.forEach((w) => {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "chip";
    b.textContent = w;
    b.addEventListener("click", () => {
      $("q").value = w;
      doSearch();
    });
    sug.appendChild(b);
  });
  try {
    const s = await Api.stats();
    if (s.videos > 0) {
      $("coverage").textContent =
        `${s.members} メンバー・${s.videos} 本の配信・${s.segments.toLocaleString()} 発話から検索`;
    } else {
      $("coverage").textContent =
        "まだ字幕が収集されていません（pipeline.run collect / ingest で取り込めます）";
    }
  } catch (_) { /* 統計は補助情報 */ }
  renderRecent();
  landing.classList.remove("hidden");
}

function hideLanding() {
  $("landing").classList.add("hidden");
}

// ---------- キーボード操作 ----------
function onKey(e) {
  // 入力欄では横取りしない（← → で文字カーソルを動かせるように）
  const tag = (e.target.tagName || "").toLowerCase();
  if (tag === "input" || tag === "textarea" || tag === "select") return;
  if (state.index < 0) return;
  switch (e.key) {
    case "ArrowRight": e.preventDefault(); goNext(); break;
    case "ArrowLeft": e.preventDefault(); goPrev(); break;
    case " ": e.preventDefault(); togglePlay(); break;
    case "r": case "R": e.preventDefault(); replayCurrent(); break;
    case "l": case "L": e.preventDefault(); toggleLoop(); break;
    case "c": case "C": e.preventDefault(); toggleClip(); break;
  }
}

// ---------- 初期化 ----------
function init() {
  const h = readHash();
  if (h.sort === "relevance") { state.sort = "relevance"; $("f-sort").value = "relevance"; }
  state.expand = h.expand;
  $("f-variants").checked = state.expand;
  state.inflect = h.inflect;
  $("f-inflect").checked = state.inflect;
  $("f-inflect").addEventListener("change", () => {
    state.inflect = $("f-inflect").checked;
    if (state.query) loadPage(1, true); else writeHash(false);
  });
  state.aliases = h.aliases;
  $("f-alias").checked = state.aliases;
  $("f-alias").addEventListener("change", () => {
    state.aliases = $("f-alias").checked;
    if (state.query) loadPage(1, true); else writeHash(false);
  });
  $("f-variants").addEventListener("change", () => {
    state.expand = $("f-variants").checked;
    if (state.query) loadPage(1, true); else writeHash(false);
  });

  $("search-form").addEventListener("submit", doSearch);
  $("next-btn").addEventListener("click", goNext);
  $("prev-btn").addEventListener("click", goPrev);
  $("replay-btn").addEventListener("click", replayCurrent);
  $("clip-btn").addEventListener("click", () => toggleClip());
  $("loop-btn").addEventListener("click", () => toggleLoop());
  $("share-btn").addEventListener("click", shareCurrent);
  $("recent-clear").addEventListener("click", clearRecent);
  $("q").addEventListener("input", scheduleSuggest);
  $("q").addEventListener("focus", () => {
    if (Api.prefetch) Api.prefetch(); // 1打鍵目から候補を出せるよう語彙を先読み
    scheduleSuggest();
  });
  $("q").addEventListener("keydown", onSuggestKey);
  $("q").addEventListener("blur", closeSuggest);
  $("speed").addEventListener("change", () => {
    state.speed = parseFloat($("speed").value) || 1;
    applySpeed();
  });
  $("f-sort").addEventListener("change", () => {
    state.sort = $("f-sort").value;
    if (state.query) loadPage(1, true);
  });
  ["f-branch", "f-member", "f-lang"].forEach((id) =>
    $(id).addEventListener("change", () => { if (state.query) loadPage(1, true); }));
  document.addEventListener("keydown", onKey);

  // 共有リンクで用例が指定されていれば、検索後にその用例へジャンプする
  if (h.v && h.t) state.pendingClip = { v: h.v, t: parseInt(h.t, 10) || 0 };
  // 共有リンクが±5秒クリップ指定ならクリップモードで開く
  if (h.clip) toggleClip(true);

  loadFacets().then(() => {
    // ハッシュにフィルタがあれば復元して自動検索
    if (h.branch) $("f-branch").value = h.branch;
    if (h.member) $("f-member").value = h.member;
    if (h.lang) $("f-lang").value = h.lang;
    if (h.q) {
      $("q").value = h.q;
      state.query = h.q;
      loadPage(1, true);
    } else {
      loadLanding(); // 検索前はカバレッジ統計とおすすめ検索を表示
    }
  });
}

init();
