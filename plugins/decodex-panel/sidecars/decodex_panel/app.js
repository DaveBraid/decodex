"use strict";

const $ = (id) => document.getElementById(id);
const escape = (value) => String(value ?? "").replace(/[&<>"']/g, (ch) => ({
  "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
})[ch]);
const keyOf = (host, id) => JSON.stringify([host, id]);
const titleOf = (t) => t.name || t.preview || "未命名线程";
const blank = () => ({ turns: Object.create(null), notices: Object.create(null), queue: null, older: null });
const wide = matchMedia("(min-width: 760px)");
const reducedMotion = matchMedia("(prefers-reduced-motion: reduce)");
const token = new URLSearchParams(location.hash.slice(1)).get("token") || "";
const markdown = window.markdownit({ html: false, linkify: false });
const glyph = (name) => `<svg class="icon" aria-hidden="true"><use href="#icon-${name}"></use></svg>`;
const FAST_TITLES = {
  off: "标准速度 · 点击选择 Fast",
  thread: "Fast 已开启 · 点击关闭",
  turn: "仅本回合 Fast · 结束后恢复标准",
};
const MESSAGE_TYPES = new Set(["userMessage", "agentMessage", "plan"]);
const PROJECT_ICONS = { folder: "文件夹", book: "文档", terminal: "终端", function: "代码",
  flask: "实验", globe: "网络", wrench: "工具", plant: "生长" };
const openLink = markdown.renderer.rules.link_open;
useThreadMedia(markdown);
markdown.renderer.rules.link_open = (items, index, options, env, output) => {
  items[index].attrSet("target", "_blank");
  items[index].attrSet("rel", "noopener noreferrer");
  return openLink ? openLink(items, index, options, env, output) : output.renderToken(items, index, options);
};
markdown.renderer.rules.fence = (tokens, index) => {
  const { info, content } = tokens[index];
  const language = info.trim().split(/\s+/, 1)[0].toLowerCase();
  let output = escape(content);
  // 仅高亮已知语言，模型输出始终按代码文本处理。
  if (language && window.hljs?.getLanguage(language)) {
    output = window.hljs.highlight(content, { language }).value;
  }
  return `<figure class="code-block">${language ? `<figcaption>${escape(language)}</figcaption>` : ""}
    <pre tabindex="0"><code>${output}</code></pre></figure>`;
};

const themePixel = document.createElement("canvas").getContext("2d", { willReadFrequently: true });
function syncColorScheme() {
  // SDK 注入变量后，原生控件和代码配色也跟随宿主明暗。
  const root = document.documentElement;
  if (!root.style.getPropertyValue("--background") || !themePixel) return;
  themePixel.clearRect(0, 0, 1, 1);
  themePixel.fillStyle = getComputedStyle(document.body).backgroundColor;
  themePixel.fillRect(0, 0, 1, 1);
  const [r, g, b, opacity] = themePixel.getImageData(0, 0, 1, 1).data;
  if (opacity) root.dataset.theme = (r * .2126 + g * .7152 + b * .0722) < 128 ? "dark" : "light";
}
new MutationObserver(syncColorScheme).observe(document.documentElement, { attributes: true, attributeFilter: ["style"] });
syncColorScheme();

const state = {
  stream: "", cursor: 0, transport: "连接中", connected: false, refresh: false,
  hosts: new Map(), quota: { status: "loading" }, rows: new Map(), projects: [], filter: "", selected: null, inside: false,
  ...sidebarDefaults(), projectModal: null,
  tab: "stream", view: blank(), viewCursor: 0, loading: null, loadError: "", titleFocus: false,
  drafts: new Map(), fastQueued: new Set(), open: new Set(), follow: true, anchor: null, streamTop: 0, diffTurn: null,
  notice: "", noticeError: false, action: null, ready: false,
};
const rendered = new WeakMap();
const queueExits = new Map();
const viewAnimations = new WeakMap();
const markdownCache = new Map();
const liveItems = new WeakSet();
let renderTimer, displayedThread, displayedTab, displayedDiff, streamGrowth;
const streamScroll = new StreamScroll($("content"), (upward) => {
  const content = $("content");
  if (state.tab !== "stream" || content.dataset.tab !== "stream") return;
  streamScroll.stop();
  state.follow = !upward && streamScroll.bottom - content.scrollTop < 64;
  $("jump").hidden = state.follow;
});
const mediaView = new ThreadMediaView($("content"), fetchPanel, () => {
  if (state.tab !== "stream" || !state.follow) return;
  if (streamScroll.frame !== null) streamScroll.keepFollowing();
  else streamScroll.jump(streamScroll.bottom);
});

let threadTooltipAnchor, threadTooltipTimer, threadTooltipX, threadTooltipY;

function hideThreadTooltip() {
  /*
   * 清理当前标题的悬停计时，并立即开始浮层退场。
   */
  if (!threadTooltipAnchor) return;
  clearTimeout(threadTooltipTimer);
  threadTooltipAnchor = threadTooltipTimer = undefined;
  $("threadTooltip").hidden = true;
}

function threadTooltipHovered() {
  /*
   * 流式刷新可能移走或折叠被指向的标题，显示前确认它仍在鼠标下。
   */
  return threadTooltipAnchor?.isConnected && threadTooltipAnchor.matches(":hover") && !threadTooltipAnchor.closest("[inert]");
}

function positionThreadTooltip(tip) {
  /*
   * 优先放在指针右下方，各轴空间不足时独立翻转，再限制到视口内。
   */
  const { clientWidth, clientHeight } = document.documentElement;
  const { offsetWidth, offsetHeight } = tip;
  const inset = 10, gap = 13;
  const maxLeft = clientWidth - offsetWidth - inset;
  const maxTop = clientHeight - offsetHeight - inset;
  const placeAbove = threadTooltipY + gap > maxTop;
  const left = threadTooltipX + gap > maxLeft ? threadTooltipX - gap - offsetWidth : threadTooltipX + gap;
  const top = placeAbove ? threadTooltipY - gap - offsetHeight : threadTooltipY + gap;
  tip.classList.toggle("above", placeAbove);
  tip.style.left = `${Math.max(inset, Math.min(left, maxLeft))}px`;
  tip.style.top = `${Math.max(inset, Math.min(top, maxTop))}px`;
}

function showThreadTooltip() {
  /*
   * 用原始线程 ID 填写浮层。有截断时补充完整标题，并根据视口留白定位。
   */
  if (!threadTooltipHovered()) { hideThreadTooltip(); return; }
  const anchor = threadTooltipAnchor;
  const tip = $("threadTooltip");
  const title = tip.querySelector(".thread-tooltip-title");
  title.hidden = anchor.scrollWidth <= anchor.clientWidth;
  title.textContent = title.hidden ? "" : anchor.textContent;
  tip.querySelector("code").textContent = anchor.dataset.threadId;
  tip.hidden = false;
  // 极长的标题占满视口时优先保留完整 ID。
  if (!title.hidden && tip.scrollHeight > tip.clientHeight) title.hidden = true;
  positionThreadTooltip(tip);
}

document.addEventListener("pointerover", (event) => {
  if (event.pointerType !== "mouse") return;
  const anchor = event.target.closest("[data-thread-id]");
  if (!anchor?.dataset.threadId || anchor === threadTooltipAnchor) return;
  hideThreadTooltip();
  threadTooltipAnchor = anchor;
  threadTooltipX = event.clientX;
  threadTooltipY = event.clientY;
  threadTooltipTimer = setTimeout(showThreadTooltip, 600); // 同一标题内移动时沿用原计时。
});
document.addEventListener("pointermove", (event) => {
  if (event.pointerType !== "mouse" || !threadTooltipAnchor?.contains(event.target)) return;
  threadTooltipX = event.clientX;
  threadTooltipY = event.clientY;
  const tip = $("threadTooltip");
  if (!tip.hidden) positionThreadTooltip(tip);
});
document.addEventListener("pointerout", (event) => {
  if (event.pointerType === "mouse" && threadTooltipAnchor?.contains(event.target) &&
      !threadTooltipAnchor.contains(event.relatedTarget)) hideThreadTooltip();
});
for (const event of ["pointerdown", "pointercancel", "click", "scroll", "wheel", "visibilitychange"]) {
  document.addEventListener(event, hideThreadTooltip, { capture: true, passive: true });
}
window.addEventListener("blur", hideThreadTooltip);
window.addEventListener("resize", hideThreadTooltip);

function updateHTML(node, value) {
  if (rendered.get(node) === value) return false;
  rendered.set(node, value);
  node.innerHTML = value;
  return true;
}

function animateView(node, distance) {
  /*
   * 视图切换时用同一组缓动；连续切换会取消上一段过渡。
   */
  viewAnimations.get(node)?.cancel();
  const motion = getComputedStyle(document.documentElement);
  viewAnimations.set(node, node.animate([
    { opacity: .72, translate: reducedMotion.matches ? "none" : `0 ${distance}px` },
    { opacity: 1, translate: "none" },
  ], { id: "view-in", duration: reducedMotion.matches ? 1 : parseFloat(motion.getPropertyValue("--dur-base")),
    easing: motion.getPropertyValue("--ease-out-expo").trim() }));
}

function enterNodes(nodes) {
  /*
   * 仅为实际挂载的可见卡片播放入场；流式改写后的原有节点持续显示。
   */
  if (reducedMotion.matches) return;
  const fresh = new Set(nodes);
  const cards = nodes.filter((node) => node.matches?.(
    ".thread-row,.message,.activity-item,.activity-group,.review-file,.queue-entry,.callout,.media-card,.media-file,.empty"
  ) && !node.closest("[inert]") && !node.parentElement?.closest("details:not([open])") &&
    // 单项提升为一组时，组内已有卡片无需再次淡入。
    (!node.matches(".activity-group") || Array.from(node.querySelectorAll(".activity-item")).every((item) => fresh.has(item))));
  if (!cards.length) return;
  const motion = getComputedStyle(document.documentElement);
  const options = { id: "mount-in", duration: parseFloat(motion.getPropertyValue("--dur-base")),
    easing: motion.getPropertyValue("--ease-out-expo").trim() };
  const entering = new Set(cards);
  for (const card of cards) {
    let covered = false;
    for (let parent = card.parentElement; parent; parent = parent.parentElement) {
      if (entering.has(parent)) { covered = true; break; }
    }
    if (!covered) card.animate([{ opacity: .4, translate: "0 5px" }, { opacity: 1, translate: "none" }], options);
  }
}

function removeNode(node) {
  /*
   * 队列项离场时先移出交互，再淡出并收拢高度；其它过期节点直接清理。
   */
  if (!node.matches?.(".queue-entry") || reducedMotion.matches || !node.isConnected) { node.remove(); return; }
  if (queueExits.has(node)) return;
  node.inert = true;
  const motion = getComputedStyle(document.documentElement);
  const exit = node.animate([
    { gridTemplateRows: "1fr", opacity: 1 },
    { gridTemplateRows: "0fr", opacity: 0 },
  ], { duration: parseFloat(motion.getPropertyValue("--dur-fast")), easing: motion.getPropertyValue("--ease-standard").trim() });
  queueExits.set(node, exit);
  exit.onfinish = () => { queueExits.delete(node); node.remove(); };
}

function updateMarkup(node, value) {
  /*
   * 用模板增量更新可动区域，返回是否需要重新校准滚动位置。
   */
  if (rendered.get(node) === value) return false;
  rendered.set(node, value);
  const template = document.createElement("template");
  template.innerHTML = value;
  const focused = node.contains(document.activeElement) ? document.activeElement : null;
  const updated = reconcileMarkup(node, template.content, enterNodes, removeNode, !reducedMotion.matches);
  if (focused?.isConnected && document.activeElement === document.body) focused.focus({ preventScroll: true });
  for (const [card, exit] of queueExits) {
    // 同一队列项在离场途中回补时，恢复原节点。
    if (!updated.has(card)) continue;
    exit.cancel();
    card.inert = false;
    queueExits.delete(card);
  }
  return true;
}

reducedMotion.addEventListener("change", () => {
  if (!reducedMotion.matches) return;
  if (state.tab === "stream" && state.follow && streamScroll.target !== null) streamScroll.jump(streamScroll.bottom);
  else streamScroll.stop(true);
  for (const animation of document.getAnimations()) {
    if (["mount-in", "view-in", "stream-fade"].includes(animation.id)) animation.cancel();
  }
  for (const exit of queueExits.values()) exit.finish();
});

function paint() {
  // 合并网络增量，保留输入和当前展开状态。
  if (!renderTimer) {
    renderTimer = setTimeout(() => {
      renderTimer = null;
      renderOverview();
      renderThread();
      renderQuota();
      if (threadTooltipAnchor && !threadTooltipHovered()) hideThreadTooltip();
    }, 70);
  }
}

function fetchPanel(url, options = {}) {
  if (window.sidecar?.fetch) return window.sidecar.fetch(url, options);
  return fetch(url, {
    ...options, cache: "no-store",
    headers: { ...options.headers, "X-Sidecar-Token": token },
  });
}

async function json(url, body) {
  const options = body === undefined ? {} : {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  };
  const response = await fetchPanel(url, { ...options, signal: AbortSignal.timeout(35_000) });
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || "服务暂未响应");
  return data;
}

let quotaRequest = false, quotaRequestFailed = false;
let quotaAnchor = null;
const quotaDate = new Intl.DateTimeFormat("zh-CN", {
  month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit", hourCycle: "h23",
});
const quotaNumber = new Intl.NumberFormat("zh-CN", { maximumFractionDigits: 1 });
const quotaStatusText = {
  offline: "离线", connecting: "连接中", loading: "读取中", signedOut: "未登录",
  noSubscription: "无订阅额度", unsupported: "当前版本不支持", error: "暂无法刷新",
  unavailable: "请重新打开面板",
};
const quotaPlans = {
  free: "Free", go: "Go", plus: "Plus", pro: "Pro", prolite: "Pro Lite", team: "Team",
  business: "Business", business_prolite: "Business Pro Lite", self_serve_business_usage_based: "Business 按量",
  enterprise: "Enterprise", ent26: "Enterprise", enterprise_cbp_automation: "Enterprise Automation",
  enterprise_cbp_usage_based: "Enterprise 按量", edu: "Edu", edu_plus: "Edu Plus", edu_pro: "Edu Pro",
  sci: "Sci", sci_plus: "Sci Plus", unknown: "未知",
};

function quotaWindowName(minutes, compact = false) {
  /*
   * 以实际窗口时长命名。摘要用短标签，详情用完整时长。
   */
  if (minutes === 10080) return compact ? "周" : "周额度";
  if (!minutes) return compact ? "额度" : "用量窗口";
  const [value, unit, shortUnit] = minutes % 1440 === 0 ? [minutes / 1440, "天", "d"]
    : minutes % 60 === 0 ? [minutes / 60, "小时", "h"] : [minutes, "分钟", "m"];
  return compact ? `${value}${shortUnit}` : `${value} ${unit}额度`;
}

function quotaWindows(bucket) {
  // 主窗口和次窗口可以分别为空，顺序由时长决定。
  return [bucket?.primary, bucket?.secondary].filter(Boolean)
    .sort((a, b) => (a.windowDurationMins || Infinity) - (b.windowDurationMins || Infinity));
}

function quotaPercent(value) {
  return Number.isFinite(value) ? (value > 0 && value < .1 ? "<0.1%" : `${quotaNumber.format(value)}%`) : "—";
}

function quotaLevel(value) {
  return value === 0 ? "empty" : value <= 20 && value != null ? "low" : "normal";
}

function quotaMeter(value, label) {
  return Number.isFinite(value) ? `<progress class="quota-meter" max="100" value="${value}"
    data-level="${quotaLevel(value)}" aria-label="${escape(label)}"></progress>` : "";
}

function quotaStatus() {
  if (!state.connected && state.transport === "连接中断") return "offline";
  return state.quota.status;
}

function positionQuotaCard() {
  const card = $("quotaCard");
  if (!quotaAnchor || !card.matches(":popover-open")) return;
  const anchor = quotaAnchor.getBoundingClientRect();
  const edge = 10, gap = 6;
  const width = document.documentElement.clientWidth, height = document.documentElement.clientHeight;
  const left = quotaAnchor.id === "quotaSummary" ? anchor.left : anchor.right - card.offsetWidth;
  const top = anchor.bottom + gap + card.offsetHeight <= height - edge ? anchor.bottom + gap
    : anchor.top - gap - card.offsetHeight;
  card.style.left = `${Math.max(edge, Math.min(left, width - card.offsetWidth - edge))}px`;
  card.style.top = `${Math.max(edge, Math.min(top, height - card.offsetHeight - edge))}px`;
}

function quotaDetails(quota, status) {
  /*
   * 渲染全部净化后的额度桶。若数据过期，在旧数值上方标出状态。
   */
  const buckets = Object.values(quota.buckets || {});
  const warning = quotaStatusText[status];
  const notice = warning ? `<p class="muted" role="status">${warning}${buckets.length ? " · 上次数据" : ""}</p>` : "";
  const main = quota.buckets?.codex || buckets[0];
  const plan = main?.planType || quota.planType;
  const resets = quota.rateLimitResetCredits?.availableCount;
  const meta = [quotaPlans[plan] && `套餐 ${quotaPlans[plan]}`,
    Number.isInteger(resets) && `重置券 ${resets} 张`].filter(Boolean);
  const content = buckets.map((bucket) => {
    const name = bucket.limitName || (bucket.limitId === "codex" ? "Codex" : bucket.limitId);
    const windows = quotaWindows(bucket).map((window) => {
      const label = quotaWindowName(window.windowDurationMins);
      const value = window.remainingPercent;
      const time = window.resetsAt ? `<time class="muted" datetime="${new Date(window.resetsAt * 1000).toISOString()}">
        ${quotaDate.format(window.resetsAt * 1000)} 重置</time>` : "";
      return `<div class="quota-window"><div><span>${label}</span><strong class="numeric">${escape(quotaPercent(value))}</strong></div>
        ${quotaMeter(value, label)}${time}</div>`;
    }).join("");
    const credits = bucket.credits?.unlimited ? "无限" : bucket.credits?.balance;
    const bucketPlan = bucket.planType && bucket.planType !== plan && quotaPlans[bucket.planType];
    return `<section>${buckets.length > 1 ? `<h3>${escape(name)}</h3>` : ""}${windows || '<p class="muted">未返回额度窗口</p>'}
      ${bucketPlan ? `<p class="muted">套餐 ${bucketPlan}</p>` : ""}
      ${credits != null ? `<p class="muted">Credits ${escape(credits)}</p>` : ""}</section>`;
  }).join("");
  return notice + (meta.length ? `<p class="muted">${meta.join(" · ")}</p>` : "") +
    (content || (status === "ok" ? '<p class="muted">未返回额度窗口</p>' : ""));
}

function renderQuota() {
  const card = $("quotaCard");
  const quota = state.quota;
  const status = quotaStatus();
  const windows = quotaWindows(quota.buckets?.codex || Object.values(quota.buckets || {})[0]);
  const known = windows.filter((window) => Number.isFinite(window.remainingPercent));
  const minimum = known.length ? Math.min(...known.map((window) => window.remainingPercent)) : undefined;
  const values = known.map((window) => {
    const name = quotaWindowName(window.windowDurationMins, true);
    const short = name === "周" && known.length === 1 ? "周余" : name;
    return `${short} ${quotaPercent(window.remainingPercent)}`;
  }).join(" · ");
  const label = quotaStatusText[status];
  for (const anchor of [$("quotaSummary"), $("quotaPill")]) {
    const summary = anchor.id === "quotaSummary";
    anchor.hidden = summary ? !state.ready : wide.matches || !state.inside || !state.rows.has(state.selected);
    if (anchor.hidden) continue;
    anchor.title = ["Codex 额度", values, label].filter(Boolean).join(" · ");
    anchor.setAttribute("aria-label", anchor.title);
    anchor.dataset.level = quotaLevel(minimum);
    const compact = minimum === undefined ? "额度" : escape(quotaPercent(minimum));
    updateHTML(anchor, summary ? `<span class="numeric">${escape([values, label].filter(Boolean).join(" · ") || "额度 —")}</span>
      ${quotaMeter(minimum, "额度窗口最低剩余百分比")}` : compact);
  }
  if (!quotaAnchor || !card.matches(":popover-open")) return;
  if (!quotaAnchor.getClientRects().length) {
    card.hidePopover();
    return;
  }
  updateHTML($("quotaContent"), quotaDetails(quota, status) +
    (quotaRequestFailed ? '<p class="muted" role="status">刷新请求失败，请重试</p>' : ""));
  const updated = quota.updatedAt || quota.pulledAt;
  $("quotaUpdated").textContent = updated ? `${quotaDate.format(updated * 1000)} 更新` : "";
  const busy = status !== "offline" && Boolean(quota.refreshing || quotaRequest);
  const refresh = $("quotaRefresh");
  refresh.setAttribute("aria-busy", String(busy));
  refresh.setAttribute("aria-disabled", String(busy || ["offline", "unsupported", "unavailable"].includes(status)));
  refresh.textContent = busy ? "刷新中" : "刷新";
  positionQuotaCard();
}

async function requestQuota(force) {
  if (quotaRequest || ["offline", "unsupported", "unavailable"].includes(quotaStatus())) return;
  quotaRequestFailed = false;
  quotaRequest = true;
  renderQuota();
  try {
    await json("/api/quota/refresh", { force });
  } catch {
    quotaRequestFailed = force;
  } finally {
    quotaRequest = false;
    renderQuota();
  }
}

for (const id of ["quotaSummary", "quotaPill"]) {
  $(id).addEventListener("click", () => {
    const anchor = $(id), card = $("quotaCard");
    if (card.matches(":popover-open")) card.hidePopover();
    quotaAnchor?.setAttribute("aria-expanded", "false");
    quotaAnchor = anchor;
    anchor.setAttribute("aria-expanded", "true");
    card.showPopover({ source: anchor });
    renderQuota();
    void requestQuota(false);
  });
}
$("quotaCard").addEventListener("toggle", (event) => {
  if (event.newState !== "closed" || $("quotaCard").matches(":popover-open")) return;
  quotaAnchor?.setAttribute("aria-expanded", "false");
  quotaAnchor = null;
});
$("quotaClose").addEventListener("click", () => $("quotaCard").hidePopover());
$("quotaRefresh").addEventListener("click", () => {
  if (quotaAnchor && $("quotaRefresh").getAttribute("aria-disabled") !== "true")
    void requestQuota(true);
});
window.addEventListener("resize", positionQuotaCard);

function indicator(kind) {
  return `<span class="dot ${kind}" aria-hidden="true"></span>`;
}

function hostLabel(host) {
  return { online: "在线", offline: "离线", connecting: "连接中", unknown: "待连接" }[host?.state] || "待连接";
}

function threadStatus(row) {
  const type = row.status?.type;
  const flags = row.status?.activeFlags || [];
  if (state.hosts.get(row.host)?.state !== "online") return ["offline", "离线"];
  if (row.guardian) return ["guardian", "待拍板"];
  if (row.waiting || flags.includes("waitingOnApproval") || flags.includes("waitingOnUserInput")) return ["approval", "待拍板"];
  if (type === "systemError") return ["error", "出错"];
  if (sidebarRunning(row)) {
    if (row.hasQuestion) return ["question", "运行中有提问"];
    if (row.hasAsync) return ["question", "运行中有消息"];
    return ["running", "运行中"];
  }
  if (row.lastTurnStatus === "failed") return ["error", "出错"];
  if (row.archived) return ["idle", "已归档"];
  if (row.lastTurnStatus === "interrupted") return ["idle", "已停止"];
  if (row.lastTurnStatus === "completed") return ["idle", "已完成"];
  return ["idle", "空闲"];
}

function titleIsRunning(kind) {
  /*
   * 非阻塞的消息和提问仍可随回合推进，阻塞状态已由 threadStatus 单独分类。
   */
  return kind === "running" || kind === "question";
}

function labelModel(row) {
  return [row.model, row.reasoningEffort].filter(Boolean).map(escape).join(" / ");
}

function formatClock(seconds) {
  if (!seconds) return "";
  return new Date(seconds * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
}

function matchesSearch(fields, query) {
  return !query || fields.some((part) => typeof part === "string" && part.toLocaleLowerCase().includes(query));
}

function rowsForList(assigned) {
  const query = $("search").value.trim().toLocaleLowerCase();
  const rows = [...state.rows.values()];
  const projects = assigned || projectAssignments(state.projects, rows);
  return sortSidebarThreads(rows.filter((row) => (!state.filter || row.host === state.filter) &&
    matchesSearch([titleOf(row), row.cwd, row.host, projects.get(row)?.title], query)));
}

function reconnectCard(host) {
  const last = formatClock(host.lastSeen);
  if (host.state === "online" && !host.gap) return "";
  const description = host.state === "connecting" ? "正在连接，历史视图可继续查看" :
    host.state === "online" ? "正在回补断线期间的记录" :
    (host.state === "unknown" ? "首次连接后读取线程" : (last ? "离线，显示上次快照" : "离线，尚无快照"));
  const action = host.state === "connecting" ? "" :
    `<button type="button" data-reconnect="${escape(host.id)}">${host.state === "unknown" ? "连接" : "重新连接"}</button>`;
  return `<section class="callout gap connection-card" data-render-key="connection:${escape(host.id)}">
    <strong class="mono">${escape(host.id)}</strong><span>${description}${last ? ` · ${escape(last)}` : ""}</span>${action}</section>`;
}

function renderOverview() {
  const hosts = [...state.hosts.values()].sort((a, b) => Number(b.id === "local") - Number(a.id === "local") || a.id.localeCompare(b.id));
  const online = hosts.filter((h) => h.state === "online").length;
  const offline = hosts.filter((h) => h.state === "offline").length;
  $("hostTotals").textContent = state.ready ? `${online} 在线${offline ? ` · ${offline} 离线` : ""}` : "正在连接";
  updateMarkup($("hosts"), [
    `<button data-render-key="all" data-host="" aria-pressed="${!state.filter}" type="button">全部 <span class="numeric">${state.rows.size}</span></button>`,
    ...hosts.map((h) => `<button type="button" data-render-key="host:${escape(h.id)}" data-host="${escape(h.id)}" aria-pressed="${state.filter === h.id}"
        title="${escape(h.id)} · ${hostLabel(h)}" aria-label="${escape(h.id)}，${hostLabel(h)}">
        ${indicator(h.state)}<span class="host-name mono">${escape(h.id)}</span></button>`),
  ].join(""));
  const selectedHost = state.hosts.get(state.filter);
  updateMarkup($("overviewNotice"), selectedHost ? reconnectCard(selectedHost) :
    (state.ready && !state.connected ? '<p class="callout gap connection-card">面板连接中断，正在恢复。</p>' : ""));

  if (!state.ready) return;
  $("threads").setAttribute("aria-busy", "false");
  const assigned = projectAssignments(state.projects, [...state.rows.values()]);
  const rows = rowsForList(assigned);
  const query = $("search").value.trim().toLocaleLowerCase();
  const recent = threadPage(rows, state.recentLimit);
  const byProject = new Map(state.projects.map((project) => [project, []]));
  const other = [];
  for (const row of rows) (byProject.get(assigned.get(row)) || other).push(row);
  const projects = rankSidebarProjects([...byProject].filter(([project, children]) =>
    (!state.filter || project.host === state.filter) &&
    (children.length || matchesSearch([project.title, project.host, ...project.roots], query))
  ).map(([project, children]) => ({ project, rows: children })));
  const output = `<section class="sidebar-section" aria-label="最近" data-section="recent">
    <div class="section-heading"><h2><button type="button" class="section-toggle" data-nav="recent"
      data-list-action="fold-recent" aria-expanded="${!state.recentCollapsed}">${glyph("chevron")}最近</button></h2></div>
    ${recent.visible.slice(0, recent.running).map((row) => threadRow(row, "recent", assigned.get(row))).join("")}
    ${!rows.length ? '<p class="empty">当前筛选没有线程。</p>' : ""}
    <div class="sidebar-fold" data-render-key="recent-idle" ${state.recentCollapsed ? "inert" : ""}><div class="sidebar-fold-inner">
      ${recent.visible.slice(recent.running).map((row) => threadRow(row, "recent", assigned.get(row))).join("")}
      ${pager("recent", recent.remaining, state.recentLimit > RECENT_LIMIT, "展开更多")}</div></div>
    </section>
    <section class="sidebar-section" aria-label="项目" data-section="projects">
      <div class="section-heading"><h2>项目</h2><button type="button" class="project-action" data-list-action="create-project"
        data-nav="create-project" aria-label="新建项目" title="新建项目">${glyph("plus")}</button></div>
      ${projects.slice(0, state.projectLimit).map(({ project, rows }) => projectRow(project, rows)).join("")}
      ${pager("projects", projects.length - state.projectLimit, state.projectLimit > PROJECT_LIMIT, "展开更多项目")}
      ${other.length ? projectRow(null, other) : ""}
      ${!projects.length && !other.length ? '<p class="empty">当前筛选没有项目。</p>' : ""}
    </section>`;
  const focused = document.activeElement?.dataset.nav;
  if (updateMarkup($("threads"), output) && focused && document.activeElement === document.body)
    $("threads").querySelector(`[data-nav="${CSS.escape(focused)}"]`)?.focus({ preventScroll: true });
}

function threadRow(row, scope, project) {
  const key = keyOf(row.host, row.id);
  const [kind, label] = threadStatus(row);
  const clock = row.startedAt && sidebarRunning(row) && kind !== "offline"
    ? duration((Math.floor(Date.now() / 1000) - row.startedAt) * 1000) : formatClock(threadTime(row));
  const fast = fastMode(row, state.hosts.get(row.host));
  return `<button type="button" data-thread="${escape(key)}" data-nav="${escape(scope + ":" + key)}"
      class="thread-row" aria-current="${key === state.selected}">
    <span class="thread-top">${indicator(kind)}<span class="thread-title${titleIsRunning(kind) ? " title-sweep" : ""}"
      data-thread-id="${escape(row.id)}">${escape(titleOf(row))}</span>
      <span class="thread-time muted numeric">${escape(clock)}</span></span>
    <span class="thread-foot">
      ${scope === "recent" && project ? `<span class="thread-project" title="${escape(project.title)}">
        ${projectIcon(project.marker)}<span class="thread-project-name">${escape(project.title)}</span></span>` : ""}
      <span class="host-tag mono" title="${escape(row.host)}">${escape(row.host)}</span>
      ${row.model ? `<span class="model-tag mono muted" title="${labelModel(row)}">${labelModel(row)}</span>` : ""}
      ${fast !== "off" ? `<span class="chip-fast" title="速度：${fast === "thread" ? "线程默认 Fast" : "仅本回合 Fast"}">${glyph("bolt")}</span>` : ""}
      <span class="thread-state muted ${kind}">${label}</span></span>
  </button>`;
}

function pager(scope, remaining, canShrink, label) {
  if (remaining <= 0 && !canShrink) return "";
  const id = escape(scope);
  return `<div class="sidebar-pagination">${remaining > 0 ? `<button type="button" class="more"
    data-list-action="more" data-scope="${id}" data-nav="more:${id}">${label} · ${remaining}</button>` : ""}
    ${canShrink ? `<button type="button" class="more" data-list-action="less" data-scope="${id}" data-nav="less:${id}">收起</button>` : ""}</div>`;
}

function projectIcon(marker) {
  if (marker?.kind === "emoji") return `<span class="project-marker custom" aria-hidden="true">${escape(marker.emoji)}</span>`;
  const icon = marker?.kind === "icon" && Object.hasOwn(PROJECT_ICONS, marker.icon) ? marker.icon : "folder";
  return `<span class="project-marker">${glyph(icon)}</span>`;
}

function projectRow(project, rows) {
  const key = project ? projectKey(project) : "other";
  const id = escape(key);
  const folded = !state.projectOpen.has(key);
  const limit = state.projectPages.get(key) || RECENT_LIMIT;
  const page = threadPage(rows, limit);
  const title = project?.title || "其他";
  const active = rows.slice(0, page.running).map((row) => threadStatus(row)[0]);
  const dot = active.some(titleIsRunning) ? "running" : active.some((kind) => kind === "guardian" || kind === "approval") ? "approval" : "idle";
  return `<div class="project-entry${project ? "" : " project-other"}" data-render-key="project:${id}" data-project="${id}">
    <div class="project-header">
      <button type="button" class="project-toggle" data-list-action="toggle-project" data-scope="${id}"
         data-nav="project:${id}" aria-expanded="${!folded}" title="${escape(project?.roots.join(" · ") || title)}">
        <span class="chevron">${glyph("chevron")}</span>${projectIcon(project?.marker)}
        <span class="project-title">${escape(title)}</span>
        ${project?.host && project.host !== "local" ? `<span class="project-host mono" title="${escape(project.host)}">${escape(project.host)}</span>` : ""}
        ${page.running ? `<span class="project-running numeric" title="${page.running} 个运行中" aria-label="${page.running} 个运行中">
          ${indicator(dot)}${page.running}</span>` : ""}
      </button>
      ${project ? `<div class="project-actions">
        <button type="button" class="project-action" data-list-action="edit-project" data-scope="${id}" data-nav="edit:${id}"
          title="编辑项目" aria-label="编辑 ${escape(title)}">${glyph("edit")}</button>
        <button type="button" class="project-action remove" data-list-action="delete-project" data-scope="${id}" data-nav="delete:${id}"
          title="移除项目" aria-label="移除 ${escape(title)}">${glyph("trash")}</button>
      </div>` : ""}
    </div>
    <div class="sidebar-fold" ${folded ? "inert" : ""}><div class="sidebar-fold-inner"><div class="project-threads">
      ${page.visible.map((row) => threadRow(row, key)).join("") || '<p class="empty">暂无线程</p>'}
      ${pager(key, page.remaining, limit > RECENT_LIMIT, "展开更多")}
    </div></div></div>
  </div>`;
}

function safeMarkdown(source) {
  if (!source) return "";
  if (markdownCache.has(source)) return markdownCache.get(source);
  const html = markdown.render(source);
  if (markdownCache.size >= 80) markdownCache.delete(markdownCache.keys().next().value);
  markdownCache.set(source, html);
  return html;
}

function noticesHTML(row) {
  const current = Object.entries(state.view.notices || {});
  const status = threadStatus(row)[0];
  const implicit = status === "approval" && !current.some(([, card]) => card.blocking) ?
    [["waiting", { kind: "approval", title: "Codex 正在等待",
      text: "当前连接尚未收到请求详情。" }]] : [];
  return [...implicit, ...current].map(([key, card]) => `<section data-render-key="notice:${escape(key)}" class="callout ${escape(card.kind)}">
    <strong>${escape(card.title)}</strong>${card.risk ? `<span class="risk">风险 ${escape(({ low: "低", medium: "中", high: "高", critical: "极高" })[card.risk] || card.risk)}</span>` : ""}
    ${card.command ? `<pre>${escape(card.command)}</pre>` : ""}
    ${card.text ? `<p>${escape(card.text)}</p>` : ""}
    <p class="hint">${card.kind === "async" ? "如需处理，请在主对话中与 Gemini 确认。" : "请在主对话中与 Gemini 确认处理。"}</p>
  </section>`).join("");
}

function turnValues() {
  return Object.values(state.view.turns).sort((a, b) => {
    if (!a.startedAt || !b.startedAt) return 0;
    return a.startedAt - b.startedAt;
  });
}

function renderMessage(item, live) {
  const user = item.type === "userMessage";
  const plan = item.type === "plan";
  const images = (item.images || []).map(({ path, error }) => mediaMarkup(path, "", true, error)).join("");
  return `<section data-render-key="message:${escape(item.id)}" class="message${user ? " user-message" : plan ? " plan-message" : ""}"
      aria-label="${user ? "你" : plan ? "计划" : "Codex"}">
    ${plan ? "<strong>计划</strong>" : ""}<div class="message-text"${live && item.type === "agentMessage" ? " data-stream-text" : ""}>${safeMarkdown(item.text)}
    ${images ? `<div class="message-attachments">${images}</div>` : ""}</div></section>`;
}

function renderActivity(item, turnId, live) {
  const id = escape(`item/${turnId}/${item.id}`);
  const thinking = item.type === "reasoning";
  const command = item.type === "commandExecution";
  const file = item.type === "fileChange";
  const title = thinking ? "思考摘要" : command ? (item.command || "运行命令") :
    (file ? `文件变更 · ${item.changes?.length || 0}` : (item.tool || item.name || item.type));
  const body = thinking ? reasoningText(item) :
    (item.output || (file ? (item.changes || []).map((change) => change.path).join("\n") : ""));
  const elapsed = duration(item.durationMs ?? (item.completedAtMs && item.startedAtMs ? item.completedAtMs - item.startedAtMs : null));
  const status = item.exitCode == null ? ({ inProgress: "运行中", failed: "失败", declined: "未通过" }[item.status] || "") : `退出 ${item.exitCode}`;
  const metadata = [status, elapsed].filter(Boolean).map(escape).join(" · ");
  const output = body || (item.status === "inProgress" ? "正在等待输出…" : "没有可显示的输出");
  return `<details class="activity-item" data-expand="${id}" ${state.open.has(id) ? "open" : ""}>
    <summary class="disclosure">${glyph("chevron")}
      <span class="disclosure-label${command ? " mono" : ""}" title="${escape(title)}">${escape(title)}</span>
      ${metadata ? `<span class="item-stat numeric">${metadata}</span>` : ""}</summary>
    ${thinking ? `<div class="activity-output thought message-text" tabindex="0"${live ? " data-stream-text" : ""}>${safeMarkdown(output)}</div>` :
      `<pre class="activity-output" tabindex="0"${live && item.output ? " data-stream-text" : ""}${body ? "" : " data-stream-placeholder"}>${escape(output)}</pre>`}</details>`;
}

function activityGroup(items, turn) {
  const turnId = turn.id;
  const render = (item) => renderActivity(item, turnId, isLiveItem(turn, item));
  if (items.length === 1) return render(items[0]);
  const id = escape(`group/${turnId}/${items[0].id}`);
  const thinking = items.filter((item) => item.type === "reasoning").length;
  const commands = items.filter((item) => item.type === "commandExecution").length;
  const changes = items.filter((item) => item.type === "fileChange").length;
  const other = items.length - thinking - commands - changes;
  const labels = [thinking && "思考", commands && `${commands} 条命令`, changes && `${changes} 次文件变更`, other && `${other} 项活动`];
  const open = state.open.has(id) || (!state.open.has("closed:" + id) &&
    items.some((item) => state.open.has(escape(`item/${turnId}/${item.id}`))));
  return `<details class="activity-group" data-expand="${id}" ${open ? "open" : ""}>
    <summary class="disclosure">${glyph("chevron")}<span class="disclosure-label">${labels.filter(Boolean).join(" · ")}</span></summary>
    <div class="activity-items">${items.map(render).join("")}</div></details>`;
}

function isLiveItem(turn, item) {
  /*
   * 只有活跃回合中收到过增量的原条目参与渐显。成稿替换条目后自动回到普通渲染。
   */
  return turn.status === "inProgress" && liveItems.has(item);
}

function turnTime(turn) {
  /*
   * 接收回合数据，按可用字段拼接开始时间和用时，返回显示文本。
   */
  return [formatClock(turn.startedAt), duration(turn.durationMs)].filter(Boolean).join(" · ");
}

function turnHTML(turn) {
  const output = [];
  let activity = [];
  for (const item of Object.values(turn.items || {})) {
    if (MESSAGE_TYPES.has(item.type)) {
      if (activity.length) output.push(activityGroup(activity, turn));
      activity = [];
      output.push(renderMessage(item, isLiveItem(turn, item)));
    } else if (item.type !== "reasoning" || reasoningText(item)) {
      activity.push(item);
    }
  }
  if (activity.length) output.push(activityGroup(activity, turn));
  if (turn.status !== "inProgress") {
    const label = { completed: "已完成", failed: "失败", interrupted: "已停止" }[turn.status] || "回合";
    output.push(`<div class="turn-meta"><span>${label}</span><span class="numeric">${escape(turnTime(turn))}</span></div>`);
  }
  return output.join("");
}

function renderCurrentTurn(turn) {
  /*
   * 接收活跃回合或空值，只更新固定栏的可见性和时间，返回是否需要重算滚动高度。
   */
  const bar = $("currentTurn");
  const hidden = !turn;
  const changed = bar.hidden !== hidden;
  if (changed) bar.hidden = hidden;
  if (turn) {
    const stamp = $("currentTurnTime");
    const time = turnTime(turn);
    if (stamp.textContent !== time) stamp.textContent = time;
  }
  return changed;
}

function renderStream(content) {
  const turns = turnValues();
  const barChanged = renderCurrentTurn(turns.findLast((turn) => turn.status === "inProgress"));
  if (!turns.length) return updateMarkup(content, state.loading ? loadingMarkup("正在读取历史…") : '<p class="empty">暂无会话记录。</p>') || barChanged;
  let timeline = content.firstElementChild;
  let changed = timeline?.dataset.threadKey !== state.selected;
  if (changed) {
    updateHTML(content, `<div class="timeline" data-thread-key="${escape(state.selected)}">
      <button type="button" class="load-older" data-older="true" hidden>加载更早记录</button></div>`);
    timeline = content.firstElementChild;
  }
  const older = timeline.firstElementChild;
  if (older.hidden === Boolean(state.view.older)) {
    older.hidden = !state.view.older;
    changed = true;
  }
  // 用回合 ID 保留历史节点，流式更新只会改动收到增量的回合。
  const previous = new Map([...timeline.children].slice(1).map((node) => [node.dataset.turn, node]));
  turns.forEach((turn, index) => {
    const node = previous.get(turn.id) || document.createElement("article");
    node.className = "turn";
    node.dataset.turn = turn.id;
    previous.delete(turn.id);
    if (timeline.children[index + 1] !== node) {
      const before = timeline.children[index + 1] || null;
      if (node.isConnected && timeline.moveBefore) timeline.moveBefore(node, before);
      else timeline.insertBefore(node, before);
      changed = true;
    }
    if (updateMarkup(node, turnHTML(turn))) changed = true;
  });
  for (const node of previous.values()) {
    node.remove();
    changed = true;
  }
  return changed || barChanged;
}

function loadingMarkup(label) {
  /*
   * 历史加载时保留可读提示，并为首屏提供轻量占位。
   */
  return `<div class="loading-state" role="status"><p class="empty">${label}</p>
    <div class="skeleton" aria-hidden="true"></div><div class="skeleton" aria-hidden="true"></div></div>`;
}

function reviewFiles(turn) {
  if (!turn) return [];
  if (turn.diff) return parseUnifiedDiff(turn.diff);
  const files = new Map();
  for (const item of Object.values(turn.items || {})) {
    for (const change of item.changes || []) files.set(change.path, change);
  }
  return [...files.values()].flatMap(({ path, diff }) => parseUnifiedDiff(diff, path));
}

function diffHTML() {
  const turns = turnValues().filter((turn) => turn.diff || Object.values(turn.items || {}).some((item) => item.changes?.length));
  const turn = turns.find((item) => item.id === state.diffTurn) || turns.at(-1);
  const files = reviewFiles(turn);
  if (!files.length) return state.loading ? loadingMarkup("正在读取历史…") : '<p class="empty">当前历史还没有文件变更。</p>';
  const totals = files.reduce((acc, file) => [acc[0] + file.added, acc[1] + file.removed], [0, 0]);
  const occurrences = new Map();
  return `<div class="review"><div class="review-toolbar">
    <span>${files.length} 个文件</span><span class="numeric"><span class="added">+${totals[0]}</span>
    <span class="negative">−${totals[1]}</span></span>
    ${turns.length > 1 ? `<select id="diffTurn" aria-label="选择变更回合">${turns.map((item, i) =>
      `<option value="${escape(item.id)}" ${item.id === turn.id ? "selected" : ""}>${escape(formatClock(item.startedAt) || `回合 ${i + 1}`)}</option>`).join("")}</select>` : ""}
    </div>${files.map((file) => {
      const index = occurrences.get(file.path) || 0;
      occurrences.set(file.path, index + 1);
      const id = escape(`diff/${JSON.stringify([turn.id, file.path, index])}`);
      return `<details class="review-file" data-expand="${id}" ${state.open.has(id) || (files.length === 1 && !state.open.has("closed:" + id)) ? "open" : ""}>
        <summary class="disclosure">${glyph("chevron")}
          <span class="disclosure-label mono" title="${escape(file.path)}">${escape(file.path)}</span>
          <span class="review-file-stats numeric"><span class="added">+${file.added}</span> <span class="negative">−${file.removed}</span></span></summary>
        ${file.hunks.length ? file.hunks.map((hunk) => `<div class="review-hunk">
          ${hunk.heading ? `<div class="review-hunk-head mono">${escape(hunk.heading)}</div>` : ""}
          ${hunk.lines.map((line) => `<div class="review-line ${line.kind}">
            <span>${line.old}</span><span>${line.next}</span><span>${line.sign}</span><code>${escape(line.text)}</code></div>`).join("")}</div>`).join("") :
          '<p class="empty">没有可显示的行级变更。</p>'}</details>`;
    }).join("")}</div>`;
}

function queueHTML() {
  const items = state.view.queue;
  const latest = turnValues().at(-1);
  const hint = !items ? '<p class="empty">尚未取得此线程的原生队列。</p>' :
    !items.length ? '<p class="empty">队列为空。可从底部将消息排到下一回合。</p>' :
    latest?.status === "interrupted" ? '<p class="callout gap">上一回合已停止，待处理消息仍在队列中。</p>' : "";
  return `<div class="queue-group">${(items || []).map((item, index) => `<div class="queue-entry" data-render-key="queue:${escape(item.id)}">
    <div class="queue-entry-inner"><div class="queue-row"><div class="mono muted">#${index + 1} · 等待执行</div>
    <div>${escape(item.text)}</div></div></div></div>`).join("")}${hint}</div>`;
}

function renderThread() {
  const liveGrowth = streamGrowth;
  streamGrowth = undefined;
  const row = state.rows.get(state.selected);
  $("app").dataset.view = state.inside && row ? "detail" : "overview";
  $("threadView").hidden = !row;
  $("unselected").hidden = Boolean(row);
  if (!row) {
    streamScroll.stop(true);
    displayedThread = null;
    setSpeedMenu(false);
    mediaView.hydrate(null);
    return;
  }
  const host = state.hosts.get(row.host);
  const [kind, label] = threadStatus(row);
  const detail = $("threadTitle");
  const title = titleOf(row);
  if (detail.textContent !== title) detail.textContent = title;
  if (detail.dataset.threadId !== row.id) detail.dataset.threadId = row.id;
  detail.classList.toggle("title-sweep", titleIsRunning(kind));
  const meta = [row.host, row.cwd].filter(Boolean).join(" · ");
  $("threadMeta").textContent = meta;
  $("threadMeta").title = meta;
  $("threadStatus").className = `badge ${kind}`;
  updateHTML($("threadStatus"), indicator(kind) + escape(label));
  $("transport").textContent = state.transport;
  for (const tab of $("tabs").querySelectorAll("[data-tab]")) {
    const selected = tab.dataset.tab === state.tab;
    tab.setAttribute("aria-selected", String(selected));
    tab.tabIndex = selected ? 0 : -1;
    if (tab.dataset.tab === "queue") {
      const title = state.view.queue ? `队列 (${state.view.queue.length})` : "队列";
      if (tab.textContent !== title) tab.textContent = title;
    }
  }
  const content = $("content");
  const threadChanged = displayedThread !== state.selected;
  const tabChanged = displayedTab !== state.tab;
  const diffChanged = state.tab === "diff" && displayedDiff !== state.diffTurn;
  if (threadChanged || tabChanged) {
    if (state.tab !== "stream") renderCurrentTurn();
    streamScroll.stop(true);
    for (const exit of queueExits.values()) exit.finish();
    content.replaceChildren();
    rendered.delete(content);
  }
  if (threadChanged) {
    $("notices").replaceChildren();
    rendered.delete($("notices"));
  }
  const gap = host?.state === "online" && host.recoveredAt && Date.now() / 1000 - host.recoveredAt < 75;
  const banner = host ? reconnectCard(host) : "";
  updateMarkup($("notices"), banner + noticesHTML(row) +
    (gap ? '<p class="callout gap">已重连并回补历史。断线期间未保存的增量可能缺失。</p>' : "") +
    (state.loadError ? `<p class="callout gap">${escape(state.loadError)}</p>` : ""));
  content.setAttribute("aria-labelledby", "tab-" + state.tab);
  content.dataset.tab = state.tab;
  const previousTop = content.scrollTop;
  const previousBottom = streamScroll.bottom;
  const changed = state.tab === "stream" ? renderStream(content) :
    updateMarkup(content, state.tab === "diff" ? diffHTML() : queueHTML());
  if (threadChanged && wide.matches) animateView($("threadView"), 5);
  else if (!threadChanged && (tabChanged || diffChanged)) animateView(content, 4);
  displayedThread = state.selected;
  displayedTab = state.tab;
  displayedDiff = state.diffTurn;
  mediaView.hydrate(row);
  if (changed || state.anchor || state.resetScroll) {
    if (state.anchor) {
      streamScroll.jump(content.scrollHeight - state.anchor.height + state.anchor.top);
      state.anchor = null;
    } else if (state.tab === "stream" && state.follow) {
      // 只由可见的实时增量启动弹簧。初次加载、切换和历史回补直接落位。
      const growing = liveGrowth && streamScroll.bottom > previousBottom &&
        state.view.turns[liveGrowth]?.status === "inProgress";
      if (!reducedMotion.matches && !threadChanged && !tabChanged && !state.resetScroll && content.clientHeight &&
          (growing || streamScroll.frame !== null)) streamScroll.keepFollowing();
      else streamScroll.jump(streamScroll.bottom);
    } else {
      // 手动回看时不重置位置，也让已经产生的视觉回弹自行归零。
      if (state.resetScroll) streamScroll.jump(state.tab === "stream" ? state.streamTop : 0);
      else if (state.tab !== "stream") streamScroll.jump(previousTop);
    }
    state.resetScroll = false;
  }
  $("jump").hidden = state.tab !== "stream" || state.follow || !Object.keys(state.view.turns).length;
  renderComposer(row, host);
  if (state.titleFocus) {
    state.titleFocus = false;
    detail.focus({ preventScroll: true });
  }
}

function renderComposer(row, host) {
  const running = row.status?.type === "active" || Boolean(row.turnId);
  const allowed = state.connected && host?.state === "online" && !row.archived && row.canAcceptDirectInput !== false;
  const blocked = row.waiting || (row.status?.activeFlags || []).some((flag) => ["waitingOnApproval", "waitingOnUserInput"].includes(flag));
  const hasPrompt = Boolean($("prompt").value.trim());
  const busy = Boolean(state.action);
  $("prompt").disabled = !allowed;
  $("queue").disabled = !allowed || !hasPrompt || busy || state.view.queue === null;
  $("send").disabled = !allowed || !hasPrompt || busy || blocked || (running && !row.turnId);
  const sendLabel = running ? "引导" : "发送";
  if ($("sendLabel").textContent !== sendLabel) $("sendLabel").textContent = sendLabel;
  $("composer").dataset.running = String(running);
  $("stop").hidden = !running;
  $("stop").disabled = !allowed || !row.turnId || busy;
  const fast = $("fast");
  const mode = fastMode(row, host);
  const queued = mode === "off" && state.fastQueued.has(state.selected);
  let unavailable = "";
  if (!state.connected) unavailable = "面板连接中断，暂不可切换";
  else if (host?.state !== "online") unavailable = "主机离线，暂不可切换";
  else if (!allowed) unavailable = "当前线程只读，暂不可切换";
  else if (!row.tierConfirmed) unavailable = "速度档位尚未确认，暂不可切换";
  else if (!row.fastAvailable && mode !== "thread") unavailable = "当前模型暂不支持 Fast";
  const switching = state.action === "fast";
  fast.dataset.mode = unavailable ? "unavailable" : queued ? "turn" : mode;
  fast.dataset.switching = String(switching);
  fast.setAttribute("aria-busy", String(switching));
  fast.setAttribute("aria-pressed", String(queued || mode !== "off"));
  fast.disabled = Boolean(unavailable) || busy;
  fast.title = switching ? "正在切换速度档位…" : unavailable ||
    (queued ? "下次发送仅一次 Fast · 点击取消" : FAST_TITLES[mode]);
  fast.setAttribute("aria-label", fast.title);
  // 禁用按钮不接收指针事件，外层仍可显示原因。
  $("fastControl").title = fast.disabled ? fast.title : "";
  $("fastOnce").disabled = running;
  $("fastOnceOption").title = running ? "空闲发送时可用" : "";
  $("fastOnce").setAttribute("aria-description", $("fastOnceOption").title);
  if (fast.disabled || queued || mode !== "off") setSpeedMenu(false);
  const model = [row.model, row.reasoningEffort].filter(Boolean).join(" · ");
  $("composerModel").textContent = model;
  $("composerModel").title = model;
  const notice = $("notice");
  if (state.notice) {
    if (notice.textContent !== state.notice) notice.textContent = state.notice;
    notice.classList.toggle("error", state.noticeError);
  }
  notice.hidden = !state.notice;
}

function report(message, error = false) {
  state.notice = message;
  state.noticeError = error;
  paint();
}

function setSpeedMenu(open) {
  $("fastOptions").hidden = !open;
  $("fastOptions").inert = !open;
  $("fast").setAttribute("aria-expanded", String(open));
}

function setTab(tab) {
  if (tab === state.tab) return;
  hideThreadTooltip();
  streamScroll.stop(true);
  if (state.tab === "stream") state.streamTop = $("content").scrollTop;
  state.tab = tab;
  state.resetScroll = true;
  paint();
}

function selectThread(key, focusTitle = false) {
  const row = state.rows.get(key);
  if (!row) return;
  hideThreadTooltip();
  if (state.selected !== key) {
    streamScroll.stop(true);
    streamGrowth = undefined;
    state.selected = key;
    state.view = blank();
    state.viewCursor = 0;
    state.loading = null;
    state.loadError = "";
    state.open.clear();
    state.diffTurn = null;
    state.notice = "";
    state.follow = true;
    state.anchor = null;
    state.streamTop = 0;
    state.resetScroll = true;
    state.tab = "stream";
    $("prompt").value = state.drafts.get(key) || "";
    setSpeedMenu(false);
    void loadThread();
  }
  state.titleFocus = focusTitle && !state.inside && !wide.matches;
  state.inside = true;
  paint();
}

function indexView(raw) {
  const view = { ...raw, turns: Object.assign(Object.create(null), raw.turns),
    notices: Object.assign(Object.create(null), raw.notices) };
  for (const turn of Object.values(view.turns)) turn.items = Object.assign(Object.create(null), turn.items);
  return view;
}

async function loadThread(load) {
  const key = state.selected;
  if (!key) return;
  if (state.loading?.key === key && load) {
    if (load === "latest") state.loading.reload = true;
    return;
  }
  const [host, id] = JSON.parse(key);
  const query = new URLSearchParams({ host, id });
  if (load) query.set("load", load);
  const inFlight = { key, events: [] };
  state.loading = inFlight;
  try {
    const payload = await json("/api/thread?" + query);
    if (state.loading !== inFlight || key !== state.selected || payload.stream !== state.stream) return;
    if (load === "older" && state.tab === "stream")
      state.anchor = { height: $("content").scrollHeight, top: $("content").scrollTop };
    state.view = indexView(payload.view);
    state.viewCursor = payload.cursor;
    for (const event of inFlight.events) if (event.seq > state.viewCursor) applyDetail(event);
    state.loadError = payload.loadError || "";
  } catch (error) {
    if (state.loading === inFlight && key === state.selected) state.loadError = error.message;
  } finally {
    if (state.loading === inFlight) {
      state.loading = null;
      paint();
      if ((!load || inFlight.reload) && key === state.selected && state.hosts.get(host)?.state === "online") void loadThread("latest");
    }
  }
}

function applyDetail(event) {
  const view = state.view;
  if (event.kind === "turn") {
    view.turns[event.turn.id] = { ...event.turn, items: Object.assign(Object.create(null), structuredClone(event.turn.items || {})) };
  } else if (event.kind === "notice") {
    if (event.notice) view.notices[event.key] = event.notice;
    else delete view.notices[event.key];
  } else if (event.kind === "queue") {
    view.queue = event.queue;
  } else if (["item", "delta", "diff"].includes(event.kind)) {
    let turn = view.turns[event.turnId];
    if (!turn) {
      turn = { id: event.turnId, status: "inProgress", items: Object.create(null) };
      view.turns[event.turnId] = turn;
    }
    if (event.kind === "diff") turn.diff = event.diff;
    else if (event.kind === "item") turn.items[event.item.id] = structuredClone(event.item);
    else {
      const item = turn.items[event.itemId] || (turn.items[event.itemId] = { id: event.itemId, type: event.type });
      liveItems.add(item);
      if (event.index == null) item[event.field] = (item[event.field] || "") + event.suffix;
      else {
        const parts = item[event.field] || (item[event.field] = []);
        parts[event.index] = (parts[event.index] || "") + event.suffix;
      }
    }
  }
  state.viewCursor = event.seq;
}

function receive(event) {
  if (event.seq <= state.cursor) return;
  state.cursor = event.seq;
  if (event.kind === "host") {
    const previous = state.hosts.get(event.host.id);
    state.hosts.set(event.host.id, event.host);
    const row = state.rows.get(state.selected);
    if (row?.host === event.host.id && previous?.gap && !event.host.gap) void loadThread("latest");
  }
  if (event.kind === "hostRemoved") {
    state.hosts.delete(event.host);
    if (state.filter === event.host) state.filter = "";
    for (const [key, row] of state.rows) {
      if (row.host === event.host) {
        state.rows.delete(key);
        state.fastQueued.delete(key);
        state.drafts.delete(key);
      }
    }
  }
  if (event.kind === "quota") {
    state.quota = event.quota;
    quotaRequestFailed = false;
  }
  if (event.kind === "projects") state.projects = event.projects;
  if (event.kind === "thread" && state.hosts.has(event.thread.host))
    state.rows.set(keyOf(event.thread.host, event.thread.id), event.thread);
  const key = keyOf(event.host, event.threadId);
  if (event.kind === "remove") {
    state.rows.delete(key);
    state.fastQueued.delete(key);
  }
  if (state.selected && !state.rows.has(state.selected)) {
    state.selected = null;
    state.loading = null;
    state.view = blank();
  }
  if (state.selected === key && event.seq > state.viewCursor) {
    if (event.kind === "refresh") void loadThread();
    else {
      if (state.loading?.key === key) state.loading.events.push(event);
      applyDetail(event);
      if (event.kind === "delta" && event.suffix && state.tab === "stream") streamGrowth = event.turnId;
    }
  }
  if (wide.matches && !state.selected && state.rows.size) selectFirst();
  paint();
}

async function snapshot() {
  const data = await json("/api/state");
  state.stream = data.stream;
  state.cursor = data.cursor;
  state.rows = new Map(data.threads.map((row) => [keyOf(row.host, row.id), row]));
  state.hosts = new Map(data.hosts.map((host) => [host.id, host]));
  state.quota = data.quota || { status: "unavailable" };
  state.projects = Array.isArray(data.projects) ? data.projects : [];
  if (!state.hosts.has(state.filter)) state.filter = "";
  state.ready = true;
  state.refresh = false;
  if (state.selected && state.rows.has(state.selected)) {
    state.loading = null;
    void loadThread();
  } else {
    state.selected = null;
    if (wide.matches) selectFirst();
  }
  paint();
}

function selectFirst() {
  const row = rowsForList()[0];
  if (row) selectThread(keyOf(row.host, row.id));
}

function resumeURL(path) {
  return path + "?" + new URLSearchParams({ stream: state.stream, after: state.cursor });
}

async function sse() {
  const controller = new AbortController();
  let timer = setTimeout(() => controller.abort(), 10_000);
  try {
    const response = await fetchPanel(resumeURL("/api/events"), { signal: controller.signal });
    if (!response.ok || !response.body || !response.headers.get("Content-Type")?.startsWith("text/event-stream"))
      throw new Error("SSE 未连接");
    const reader = response.body.getReader(), decoder = new TextDecoder();
    let buffer = "", received = false;
    state.transport = "实时";
    state.connected = true;
    paint();
    for (;;) {
      const { value, done } = await reader.read();
      if (done) return received; // 服务端正常关闭后，保留游标并立即续接。
      received ||= value.length > 0;
      clearTimeout(timer);
      timer = setTimeout(() => controller.abort(), 20_000);
      buffer += decoder.decode(value, { stream: true });
      let boundary;
      while ((boundary = buffer.indexOf("\n\n")) >= 0) {
        const block = buffer.slice(0, boundary);
        buffer = buffer.slice(boundary + 2);
        if (block.startsWith("event: reset")) {
          state.refresh = true;
          return;
        }
        const data = block.split("\n").find((line) => line.startsWith("data: "));
        if (data) receive(JSON.parse(data.slice(6)));
      }
    }
  } finally {
    controller.abort();
    clearTimeout(timer);
  }
}

async function connect() {
  if (!token && !window.sidecar?.fetch) {
    $("threads").textContent = "请用终端显示的完整预览地址打开，或从 Antigravity 启动此面板。";
    return;
  }
  for (;;) {
    try {
      if (!state.ready || state.refresh) await snapshot();
      try {
        if (await sse()) continue;
      } catch { /* 宿主外层代理可能不转发 SSE，改用同一事件游标。 */ }
      if (state.refresh) continue;
      state.transport = "长轮询";
      const until = Date.now() + 40_000;
      do {
        const batch = await json(resumeURL("/api/poll"));
        if (batch.reset) {
          state.refresh = true;
          break;
        }
        state.connected = true;
        batch.events.forEach(receive);
        paint();
      } while (Date.now() < until);
    } catch {
      state.connected = false;
      state.transport = "连接中断";
      state.refresh = true;
      paint();
      await new Promise((resolve) => setTimeout(resolve, 1500));
    }
  }
}

async function requestHost(host, path) {
  try { await json(path, { host }); }
  catch (error) { report(error.message, true); }
}

async function control(action, enabled) {
  const row = state.rows.get(state.selected);
  if (!row || state.action) return;
  const key = state.selected;
  const value = $("prompt").value.trim();
  const body = { host: row.host, id: row.id, action, turnId: row.turnId, text: value };
  if (action === "fast") {
    if ($("fast").disabled) return;
    body.enabled = enabled;
  }
  if (action === "send" && state.fastQueued.has(key) && row.tier !== "priority") body.once = "priority";
  state.action = action;
  report("");
  try {
    const result = await json("/api/control", body);
    // 回读已确认的档位，同时让先到的服务端事件优先。
    if (action === "fast" && state.rows.get(key) === row) {
      state.rows.set(key, { ...row, tier: result.tier });
    }
    if (action === "send" || action === "fast") state.fastQueued.delete(key);
    if (["send", "steer", "queue"].includes(action)) {
      if ((state.drafts.get(key) || "").trim() === value) {
        state.drafts.delete(key);
        if (state.selected === key) $("prompt").value = "";
      }
    }
    if (state.selected === key && action !== "fast") {
      report({
        send: "已发送", steer: "已插入当前回合", queue: "已加入原生队列",
        interrupt: "已请求停止",
      }[action]);
    }
  } catch (error) {
    if (state.selected === key) report(error.message, true);
  } finally {
    state.action = null;
    paint();
  }
}

function resetSidebarPages() {
  state.recentLimit = RECENT_LIMIT;
  state.projectLimit = PROJECT_LIMIT;
  state.projectPages.clear();
}

function projectIconOptions() {
  const active = state.projectModal.marker;
  const chosen = active?.kind === "icon" ? active.icon : active ? "" : "folder";
  updateHTML($("projectIcons"), Object.entries(PROJECT_ICONS).map(([key, label]) =>
    `<button type="button" data-icon="${key}" aria-pressed="${key === chosen}"
      title="${label}" aria-label="${label}">${glyph(key)}</button>`).join(""));
}

function projectPathOptions() {
  const host = $("projectHost").value;
  const paths = new Set([
    ...state.projects.filter((p) => p.host === host).flatMap((p) => p.roots),
    ...[...state.rows.values()].filter((r) => r.host === host).map((r) => r.cwd),
  ]);
  updateHTML($("projectPaths"), [...paths].filter((path) => sidebarPath(path)).slice(0, 48)
    .map((path) => `<option value="${escape(path)}"></option>`).join(""));
}

function openProjectDialog(mode, project) {
  const create = mode === "create";
  const remove = mode === "delete";
  state.projectModal = { mode, project, marker: project?.marker || null, busy: false };
  $("projectDialogTitle").textContent = create ? "新建项目" : (remove ? "移除项目" : "编辑项目");
  $("projectFields").hidden = remove;
  $("projectFields").disabled = remove;
  $("projectHostField").hidden = !create;
  $("projectPathField").hidden = !create;
  $("projectPath").disabled = !create;
  $("projectPath").value = "";
  $("projectTitle").value = project?.title || "";
  $("projectCustom").value = project?.marker?.kind === "emoji" ? project.marker.emoji : "";
  $("projectLocation").hidden = create || remove;
  $("projectLocation").textContent = project ? [project.host, ...project.roots].join(" · ") : "";
  $("projectDeleteCopy").hidden = !remove;
  $("projectDeleteCopy").textContent = remove
    ? `将「${project.title}」从项目列表移除。目录与对话会保留。` : "";
  $("projectError").hidden = true;
  $("projectError").textContent = "";
  $("projectSave").textContent = remove ? "移除" : "保存";
  $("projectSave").classList.toggle("remove", remove);
  if (create) {
    updateHTML($("projectHost"), [...state.hosts.keys()].sort((a, b) =>
      Number(b === "local") - Number(a === "local") || a.localeCompare(b)
    ).map((host) => `<option value="${escape(host)}">${escape(host)}</option>`).join(""));
    $("projectHost").value = state.hosts.has(state.filter) ? state.filter : "local";
    projectPathOptions();
  }
  projectIconOptions();
  $("projectDialog").showModal();
  $(remove ? "projectCancel" : create ? "projectPath" : "projectTitle").focus();
}

async function saveProject(event) {
  event.preventDefault();
  const modal = state.projectModal;
  if (!modal || modal.busy) return;
  const create = modal.mode === "create";
  const remove = modal.mode === "delete";
  const action = modal.mode === "edit" ? "update" : modal.mode;
  const body = {
    action, host: create ? $("projectHost").value : modal.project.host,
    ...(create ? { path: $("projectPath").value } : { id: modal.project.id }),
    ...(remove ? {} : { title: $("projectTitle").value, marker: modal.marker }),
  };
  modal.busy = true;
  $("projectFields").disabled = true;
  $("projectSave").disabled = $("projectCancel").disabled = true;
  $("projectError").hidden = true;
  try {
    const result = await json("/api/projects", body);
    state.projects = result.projects;
    if (remove) {
      const key = projectKey(modal.project);
      state.projectOpen.delete(key);
      state.projectPages.delete(key);
    }
    $("projectDialog").close();
    paint();
  } catch (error) {
    $("projectError").textContent = error.message;
    $("projectError").hidden = false;
  } finally {
    modal.busy = false;
    $("projectFields").disabled = remove;
    $("projectSave").disabled = $("projectCancel").disabled = false;
  }
}

$("projectHost").addEventListener("change", projectPathOptions);
$("projectIcons").addEventListener("click", (event) => {
  const icon = event.target.closest("[data-icon]")?.dataset.icon;
  if (!icon) return;
  state.projectModal.marker = { kind: "icon", icon };
  $("projectCustom").value = "";
  projectIconOptions();
  $("projectIcons").querySelector(`[data-icon="${icon}"]`)?.focus();
});
$("projectCustom").addEventListener("input", () => {
  const value = $("projectCustom").value.trim();
  state.projectModal.marker = value ? { kind: "emoji", emoji: value } : null;
  projectIconOptions();
});
$("projectForm").addEventListener("submit", saveProject);
$("projectCancel").addEventListener("click", () => $("projectDialog").close());
$("projectDialog").addEventListener("cancel", (event) => {
  if (state.projectModal?.busy) event.preventDefault();
});

$("hosts").addEventListener("click", (event) => {
  const button = event.target.closest("[data-host]");
  if (!button) return;
  state.filter = button.dataset.host;
  resetSidebarPages();
  $("threads").scrollTop = 0;
  if (state.hosts.get(state.filter)?.state === "unknown") void requestHost(state.filter, "/api/connect");
  paint();
});
$("search").addEventListener("input", () => { resetSidebarPages(); paint(); });
$("threads").addEventListener("click", (event) => {
  const button = event.target.closest("[data-thread],[data-list-action]");
  if (!button) return;
  const { thread, listAction, scope } = button.dataset;
  if (thread) {
    selectThread(thread, event.detail === 0 && button.matches(":focus-visible"));
    return;
  }
  if (listAction === "create-project") { openProjectDialog("create"); return; }
  if (listAction === "edit-project" || listAction === "delete-project") {
    const project = state.projects.find((item) => projectKey(item) === scope);
    if (project) openProjectDialog(listAction.split("-")[0], project);
    return;
  }
  changeSidebarList(state, listAction, scope);
  paint();
});
document.addEventListener("click", (event) => {
  if (!event.target.closest("#fastControl")) setSpeedMenu(false);
  const reconnect = event.target.closest("[data-reconnect]");
  if (reconnect) void requestHost(reconnect.dataset.reconnect, "/api/reconnect");
});
document.addEventListener("keydown", (event) => {
  if (event.key === "Escape" && !$("fastOptions").hidden) {
    setSpeedMenu(false);
    $("fast").focus();
  }
});
$("back").addEventListener("click", () => {
  streamScroll.stop(true);
  state.inside = false;
  $("app").dataset.view = "overview";
  $("threads").querySelector('[aria-current="true"]')?.focus({ preventScroll: true });
  paint();
});
$("tabs").addEventListener("click", (event) => {
  if (event.target.dataset.tab) setTab(event.target.dataset.tab);
});
$("tabs").addEventListener("keydown", (event) => {
  if (!["ArrowLeft", "ArrowRight"].includes(event.key)) return;
  const tabs = [...$("tabs").querySelectorAll("[data-tab]")];
  const offset = event.key === "ArrowRight" ? 1 : -1;
  const next = tabs[(tabs.indexOf(event.target) + offset + tabs.length) % tabs.length];
  if (next) { event.preventDefault(); setTab(next.dataset.tab); next.focus(); }
});
$("content").addEventListener("toggle", (event) => {
  const item = event.target;
  if (!item.isConnected || !item.dataset.expand) return;
  const id = escape(item.dataset.expand);
  if (item.open) { state.open.add(id); state.open.delete("closed:" + id); }
  else { state.open.delete(id); state.open.add("closed:" + id); }
}, true);
$("content").addEventListener("click", (event) => {
  if (event.target.closest("[data-older]")) void loadThread("older");
});
$("content").addEventListener("change", (event) => {
  if (event.target.id === "diffTurn") {
    hideThreadTooltip();
    state.diffTurn = event.target.value;
    paint();
  }
});
function pauseStreamFollow() {
  /*
   * 原生滚动发生前就停止追底，滚动事件再负责判断何时回到底部。
   */
  if (state.tab !== "stream" || $("content").dataset.tab !== "stream" || !streamScroll.bottom) return;
  state.follow = false;
  streamScroll.stop();
  $("jump").hidden = false;
}

$("content").addEventListener("scroll", () => streamScroll.observeScroll(), { passive: true });
$("content").addEventListener("wheel", (event) => {
  if (!event.ctrlKey && event.deltaY < 0) pauseStreamFollow();
}, { passive: true });
let touchY;
$("content").addEventListener("touchstart", (event) => {
  touchY = event.touches.length === 1 ? event.touches[0].clientY : undefined;
}, { passive: true });
$("content").addEventListener("touchmove", (event) => {
  const y = event.touches.length === 1 ? event.touches[0].clientY : undefined;
  if (y > touchY) pauseStreamFollow();
  touchY = y;
}, { passive: true });
$("jump").addEventListener("click", () => {
  state.follow = true;
  streamScroll.jump(streamScroll.bottom);
  $("jump").hidden = true;
});
$("prompt").addEventListener("input", () => {
  if (state.selected) state.drafts.set(state.selected, $("prompt").value);
  const row = state.rows.get(state.selected);
  if (row) renderComposer(row, state.hosts.get(row.host));
});
$("prompt").addEventListener("keydown", (event) => {
  if (!event.isComposing && event.key === "Enter" && (event.metaKey || event.ctrlKey)) {
    event.preventDefault();
    if (!$("send").disabled) $("composer").requestSubmit();
  }
});
$("composer").addEventListener("submit", (event) => {
  event.preventDefault();
  const row = state.rows.get(state.selected);
  if (row) void control(row.turnId || row.status?.type === "active" ? "steer" : "send");
});
$("queue").addEventListener("click", () => void control("queue"));
$("stop").addEventListener("click", () => void control("interrupt"));
$("fast").addEventListener("click", () => {
  const row = state.rows.get(state.selected);
  if (!row || state.action || $("fast").disabled) return;
  const host = state.hosts.get(row.host);
  const mode = fastMode(row, host);
  if (mode === "thread") {
    void control("fast", false);
  } else if (mode === "off" && state.fastQueued.delete(state.selected)) {
    renderComposer(row, host);
  } else if (mode === "off") {
    setSpeedMenu($("fastOptions").hidden);
  }
  // 活动回合已按一次性档位发出，线程默认仍为标准。
});
$("fastAlways").addEventListener("click", () => {
  if ($("fastOptions").hidden) return;
  setSpeedMenu(false);
  void control("fast", true);
});
$("fastOnce").addEventListener("click", () => {
  const row = state.rows.get(state.selected);
  if (!row || state.action || $("fastOptions").hidden || $("fast").disabled) return;
  if (row.turnId || row.status?.type === "active") return;
  state.fastQueued.add(state.selected);
  setSpeedMenu(false);
  renderComposer(row, state.hosts.get(row.host));
  $("fast").focus();
});
wide.addEventListener("change", () => {
  if (wide.matches && !state.selected) selectFirst();
  paint();
});
void connect();
