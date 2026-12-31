const USE_DEMO_DATA = false;

const pages = {
  home: document.getElementById("page-home"),
  device: document.getElementById("page-device"),
  config: document.getElementById("page-config"),
};
const tabs = document.querySelectorAll(".tab");
const navs = document.querySelectorAll("#nav button");

const emptyState = {
  status: {
    mode: "本地模式",
    taskSet: "feed-only",
    total: 0,
    online: 0,
    running: 0,
    abnormal: 0,
  },
  overview: {
    total: 0,
    online: 0,
    running: 0,
    abnormal: 0,
    waitingManual: 0,
    offline: 0,
  },
  devices: [],
  actionStats: [
    { name: "观看视频", value: 0, className: "blue-bg" },
    { name: "下滑", value: 0, className: "green-bg" },
    { name: "评论区浏览", value: 0, className: "orange-bg" },
    { name: "点赞", value: 0, className: "purple-bg" },
    { name: "收藏", value: 0, className: "gray-bg" },
  ],
  logs: [
    "[INFO] UI 已启动，当前为本地模式",
    "[INFO] 尚未连接真实设备",
    "[INFO] 等待后续接入 master_scheduler.py",
  ],
  runtime: {
    todayDuration: "0 小时",
    todayTasks: "0 个",
    todayAbnormal: "0 个",
    completed: "0 个",
    onlineRate: "0%",
    avgResponse: "0 ms",
  },
  projectionDevices: [],
};

const pageLabels = {
  feed_video: "推荐页-普通视频",
  feed_interstitial: "广告/商业卡片",
  recoverable_child: "可恢复子页面",
  risk_blocked: "风险页面",
  unknown_blocked: "识别中",
  feed: "推荐页-普通视频",
  home_feed: "推荐页-普通视频",
  home_feed_video: "推荐页-普通视频",
  home_feed_degraded: "推荐页-不确定页面",
  home_feed_video_degraded: "推荐页-不确定页面",
  home_feed_ad_overlay: "广告/商业卡片",
  home_feed_commercial_card: "广告/商业卡片",
  ad_page: "广告/商业卡片",
  ad_action_sheet: "广告操作面板",
  feed_more_action_sheet: "推荐页更多操作",
  ambiguous_home_feed: "识别中",
  comment: "评论区",
  comment_panel: "评论区",
  comment_panel_degraded: "评论区",
  ambiguous_comment_panel: "识别中",
  profile: "博主页",
  profile_page: "博主页",
  profile_page_degraded: "博主页",
  ambiguous_profile_page: "识别中",
  target_profile_page: "博主页",
  product_page: "商品页",
  goods_detail: "商品页",
  shop_page: "商城页",
  settings_page: "设置页",
  publish_page: "发布页",
  wallet_page: "钱包页",
  system_popup: "系统弹窗",
  search: "搜索页",
  search_page: "搜索页",
  search_page_degraded: "搜索页",
  ambiguous_search_page: "识别中",
  live: "直播间",
  live_room: "直播间",
  true_live_room: "直播间",
  live_room_internal: "直播间",
  live_preview_in_feed: "直播推荐卡片",
  home_feed_live_preview_card: "直播推荐卡片",
  publish_guide: "发布引导",
  publish_prompt: "发布引导",
  publish_editor: "正式发布页",
  loading: "识别中",
  loading_or_blank: "识别中",
  blank_or_loading_page: "识别中",
  foreground_transition: "识别中",
  page_change_pending: "识别中",
  stale: "识别中",
  session_invalidated: "识别中",
  desktop: "手机桌面",
  other_app: "其他应用",
  unknown: "识别中",
  ambiguous: "识别中",
  risk_page: "风险页面",
  captcha_page: "风险页面",
  login_page: "风险页面",
  permission_popup: "风险页面",
  not_douyin_foreground: "抖音未在前台",
  unknown_high_risk: "高风险未知页面",
  not_checked: "识别中",
};
const businessLogPages = {
  home_feed: { label: "普通视频", category: "ordinary", actionable: true },
  home_feed_video: { label: "普通视频", category: "ordinary", actionable: true },
  home_feed_video_degraded: { label: "安全降级", category: "degraded", actionable: true, scrollOnly: true },
  home_feed_degraded: { label: "安全降级", category: "degraded", actionable: true, scrollOnly: true },
  home_feed_ad_overlay: { label: "广告", category: "commercial", actionable: true, scrollOnly: true },
  home_feed_commercial_card: { label: "广告", category: "commercial", actionable: true, scrollOnly: true },
  ad_page: { label: "广告", category: "commercial", actionable: true, scrollOnly: true },
  feed_interstitial: { label: "广告", category: "commercial", actionable: true, scrollOnly: true },
  live_preview_in_feed: { label: "直播间推荐卡片", category: "live", actionable: true, scrollOnly: true },
  home_feed_live_preview_card: { label: "直播间推荐卡片", category: "live", actionable: true, scrollOnly: true },
  search: { label: "搜索页", category: "page" },
  search_page: { label: "搜索页", category: "page" },
  search_page_degraded: { label: "搜索页", category: "page" },
  live: { label: "直播间内部", category: "live" },
  live_room: { label: "直播间内部", category: "live" },
  true_live_room: { label: "直播间内部", category: "live" },
  live_room_internal: { label: "直播间内部", category: "live" },
  profile: { label: "博主页", category: "page" },
  profile_page: { label: "博主页", category: "page" },
  profile_page_degraded: { label: "博主页", category: "page" },
  target_profile_page: { label: "博主页", category: "page" },
  comment: { label: "评论区", category: "page" },
  comment_panel: { label: "评论区", category: "page" },
  comment_panel_degraded: { label: "评论区", category: "page" },
  risk_blocked: { label: "风险页面", category: "error", risk: true },
  risk_page: { label: "风险页面", category: "error", risk: true },
  captcha_page: { label: "风险页面", category: "error", risk: true },
  login_page: { label: "风险页面", category: "error", risk: true },
  permission_popup: { label: "风险页面", category: "error", risk: true },
};
const interactionScopeLabels = { full: "全部放开", scroll_only: "降级", none: "禁止" };
const recognizingInteractionBlockReasons = new Set([
  "foreground_transition",
  "full_confirmation_required",
  "page_change_pending",
  "session_invalidated",
  "stale_observation",
]);
const transientBusinessPageTypes = new Set([
  "loading", "loading_or_blank", "blank_or_loading_page", "foreground_transition",
  "page_change_pending", "stale", "session_invalidated", "not_checked",
]);
const transientBusinessActionStates = new Set([
  "pre_swipe_observe", "swipe_queued", "swiping", "post_swipe_full_observe",
  "post_swipe_reobserve", "confirming",
]);
const observationModeLabels = { BOOTSTRAP: "加速确认", BURST: "加速确认", STABLE: "稳定观察", ERROR_BACKOFF: "错误退避" };
const policyLabels = { would_scroll: "页面允许滑动", would_back: "准备返回（未执行）", would_restart_app: "准备重启抖音（未执行）", stop_waiting_manual: "停止观察，等待人工", wait: "等待页面稳定", waiting_manual: "等待人工", worker_created: "Worker 已创建", waiting_business_action: "等待观察", observation: "正在观察", startup_delay: "等待启动延迟", dwelling: "正在停留", interstitial_dwell_ms: "毫秒停留", resume_pending_action_settlement: "等待旧动作结束", resume_pending_action_timeout: "旧动作仍未结束，请停止任务后重新启动", resume_reobserve: "恢复前重新观察", pre_swipe_observe: "滑动前安全确认", swipe_queued: "滑动排队", swiping: "正在上滑", post_swipe_full_observe: "滑动后完整确认", confirming: "正在确认新视频", confirmed: "新视频确认成功", failed: "动作失败", completed: "任务已完成", paused: "已暂停", stopping: "正在停止", stopped: "已停止" };

function escapeHtml(value) { return String(value ?? "").replace(/[&<>'"]/g, (char) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", "'": "&#39;", '"': "&quot;" })[char]); }

function workerActionText(device) {
  const page = devicePageText(device);
  const actionKey = device.actionEnabled ? device.currentAction : (device.lastPolicyDecision || device.currentAction);
  const action = policyLabels[actionKey] || actionKey || device.action || "等待任务";
  const reason = device.lastPolicyReason ? `：${device.lastPolicyReason}` : "";
  return page ? `${page} · ${action}${reason}` : `${action}${reason}`;
}

function currentDevicePageText(device) {
  const rawPageType = String(device.rawPageType || "");
  const currentPage = String(device.currentPage || "");
  if (device.pageFamily === "feed_interstitial") return "广告/商业卡片";
  return pageLabels[rawPageType]
    || pageLabels[currentPage]
    || pageLabels[device.pageFamily]
    || device.pageFamily
    || currentPage
    || "识别中";
}

function devicePageText(device) {
  if (!businessPageTransitionPending(device)) return currentDevicePageText(device);
  const currentPage = businessLogPage(device);
  if (currentPage.risk || (currentPage.label !== "未识别页面" && !currentPage.actionable)) {
    return currentDevicePageText(device);
  }
  const cachedSource = confirmedBusinessPageSource(device);
  return cachedSource ? currentDevicePageText(cachedSource) : "识别中";
}

function deviceActionText(device) {
  const key = device.currentAction || device.lastPolicyDecision;
  return policyLabels[key] || key || device.action || "等待任务";
}

function dwellStatusText(device) {
  const useMilliseconds = device.dwellSource === "feed_interstitial_ms";
  const planned = Number(useMilliseconds ? device.dwellPlannedMs : device.dwellPlannedSeconds);
  if (!Number.isFinite(planned) || planned <= 0) return "";
  const remainingValue = Number(useMilliseconds ? device.dwellRemainingMs : device.dwellRemainingSeconds);
  const remaining = Number.isFinite(remainingValue) ? Math.max(0, remainingValue) : 0;
  const suffix = useMilliseconds ? "ms" : "秒";
  const digits = useMilliseconds ? 0 : 1;
  return `停留 ${remaining.toFixed(digits)}${suffix} / ${planned.toFixed(digits)}${suffix}`;
}

const demoState = {
  status: { mode: "本地模式", taskSet: "feed-only", total: 120, online: 86, running: 32, abnormal: 5 },
  overview: { total: 120, online: 86, running: 32, abnormal: 5, waitingManual: 8, offline: 24 },
  devices: [
    { id: "D-0001", serial: "R28N30X2B1A", resolution: "1080x2340", status: "在线", task: "feed-only", action: "观看视频", remain: "23s", duration: "00:12:24", errors: 0, updatedAt: "14:32:16" },
    { id: "D-0002", serial: "R28N30X2B1B", resolution: "1080x2340", status: "在线", task: "feed-only", action: "下滑", remain: "5s", duration: "00:11:58", errors: 0, updatedAt: "14:32:16" },
    { id: "D-0003", serial: "R28N30X2B1C", resolution: "1080x2340", status: "在线", task: "feed-only", action: "评论区浏览", remain: "42s", duration: "00:12:02", errors: 0, updatedAt: "14:32:16" },
    { id: "D-0004", serial: "R28N30X2B1D", resolution: "720x1600", status: "在线", task: "feed-only", action: "观看视频", remain: "18s", duration: "00:11:45", errors: 0, updatedAt: "14:32:16" },
    { id: "D-0005", serial: "R28N30X2B1E", resolution: "1080x2340", status: "运行中", task: "feed-only", action: "点赞", remain: "3s", duration: "00:10:12", errors: 0, updatedAt: "14:32:16" },
    { id: "D-0008", serial: "R28N30X2B1H", resolution: "1080x2340", status: "异常", task: "feed-only", action: "-", remain: "-", duration: "-", errors: 2, updatedAt: "14:31:50" },
  ],
  actionStats: [
    { name: "观看视频", value: 12, className: "blue-bg" },
    { name: "下滑", value: 8, className: "green-bg" },
    { name: "评论区浏览", value: 6, className: "orange-bg" },
    { name: "点赞", value: 3, className: "purple-bg" },
    { name: "收藏", value: 3, className: "gray-bg" },
  ],
  logs: [
    "[14:32:01] [INFO] 系统启动完成，当前模式：本地模式，任务类型：feed-only",
    "[14:32:02] [INFO] 设备信息统计：共 120 台，在线 86 台，离线 24 台，异常 5 台",
    "[14:32:04] [INFO] 任务调度器启动，等待调度任务。",
    "[14:32:06] [INFO] 启动任务调度已就绪，准备下发任务至 32 台设备",
    "[14:32:12] [INFO] 任务开始：进入推荐页",
  ],
  runtime: {
    todayDuration: "126 小时",
    todayTasks: "38 个",
    todayAbnormal: "5 个",
    completed: "83 个",
    onlineRate: "71.67%",
    avgResponse: "212 ms",
  },
  projectionDevices: Array.from({ length: 12 }, (_, i) => {
    const status = i === 7 ? "异常" : i === 6 ? "离线" : [4, 5].includes(i) ? "运行中" : "在线";
    return {
      id: `D-${String(i + 1).padStart(4, "0")}`,
      status,
      current: status === "离线" ? "离线" : "运行中",
      time: `00:01:${String(20 + i).padStart(2, "0")}`,
    };
  }),
};

const dashboardState = USE_DEMO_DATA ? demoState : emptyState;
const visibleTaskLogRecords = dashboardState.logs.map((line) => ({
  type: "plain",
  line: visiblePlainTaskLog(line),
  exportLine: String(line),
}));
dashboardState.logs = visibleTaskLogRecords.map((record) => record.line);
const taskLogFilters = [
  ["all", "全部"], ["ordinary", "普通"], ["commercial", "广告"],
  ["degraded", "降级"], ["live", "直播"], ["page", "其它页面"], ["error", "异常"],
];
let activeTaskLogFilter = "all";
let activeMonitorFilter = "all";
let monitorSearchQuery = "";
let activePage = "home";
const pageDirty = { home: true, device: true, config: false };

function setTextIfChanged(node, value) {
  const next = String(value ?? "");
  if (node && node.textContent !== next) node.textContent = next;
}

function setHtmlIfChanged(node, value) {
  const next = String(value ?? "");
  if (node && node.innerHTML !== next) node.innerHTML = next;
}

function setClassIfChanged(node, value) {
  const next = String(value ?? "");
  if (node && node.className !== next) node.className = next;
}

function setButtonLabel(button, value) {
  if (!button) return;
  setTextIfChanged(button.querySelector?.(".button-label") || button, value);
}

function getButtonLabel(button) {
  return (button?.querySelector?.(".button-label")?.textContent || button?.textContent || "").trim();
}

function printClick(name) {
  console.log(`${name} clicked`);
}

let backend = null;
let mirrorBackend = null;
let deviceManagerBackend = null;
const mirrorUrls = new Map();
const mirrorReady = new Set();
const mirrorPending = new Set();
const deviceTelemetryBySerial = new Map();
const deviceTelemetryRequestedAt = new Map();
const deviceManagerBusyActions = new Set();
let deviceManagerView = "card";
let selectedApkValid = false;
let selectedApkName = "";
let deviceRefreshPending = false;
const selectedDeviceIds = new Set();
const selection = globalThis.DeviceSelection;
const progress = globalThis.DeviceProgress;
const isControllableDevice = (device) => device.connectionState === "device";

function mirrorPreviewUrl(serial) {
  const key = String(serial || "");
  return mirrorReady.has(key) ? (mirrorUrls.get(key) || "") : "";
}

function mirrorWaitingManual(device) {
  return Boolean(device?.waitingManual || device?.workerState === "waiting_manual");
}

function mirrorDisplayStatus(device) {
  return mirrorWaitingManual(device) && device?.connectionState === "device"
    ? "在线"
    : (device?.status || "未知");
}

function syncMirrorAspectRatio(image, screen) {
  const width = Number(image.naturalWidth);
  const height = Number(image.naturalHeight);
  if (width > 0 && height > 0) {
    image.dataset.naturalWidth = String(width);
    image.dataset.naturalHeight = String(height);
  }
}

let mirrorPreviewOverlay = null;

function closeMirrorPreview() {
  if (mirrorPreviewOverlay) mirrorPreviewOverlay.node.hidden = true;
}

function ensureMirrorPreviewOverlay() {
  if (mirrorPreviewOverlay) return mirrorPreviewOverlay;
  const node = document.createElement("div");
  node.className = "mirror-preview-overlay";
  node.hidden = true;
  const dialog = document.createElement("div");
  dialog.className = "mirror-preview-dialog";
  dialog.role = "dialog";
  dialog.ariaModal = "true";
  dialog.ariaLabel = "手机实时画面放大预览";
  const closeButton = document.createElement("button");
  closeButton.type = "button";
  closeButton.className = "mirror-preview-close";
  closeButton.ariaLabel = "关闭放大预览";
  closeButton.textContent = "×";
  const image = document.createElement("img");
  closeButton.addEventListener("click", closeMirrorPreview);
  dialog.append(closeButton, image);
  node.append(dialog);
  document.body.append(node);
  mirrorPreviewOverlay = { node, image, closeButton };
  return mirrorPreviewOverlay;
}

function openMirrorPreview(sourceImage) {
  const url = sourceImage.dataset.previewUrl || "";
  if (!url) return;
  const preview = ensureMirrorPreviewOverlay();
  if (preview.image.getAttribute("src") !== url) preview.image.src = url;
  preview.image.dataset.previewSerial = sourceImage.dataset.previewSerial || "";
  preview.image.alt = `${sourceImage.dataset.previewLabel || "设备"} 实时画面放大预览`;
  preview.node.hidden = false;
  preview.closeButton.focus();
}

function resetMirrorPreviewStream(serial) {
  if (mirrorPreviewOverlay?.image.dataset.previewSerial === String(serial || "")) {
    mirrorPreviewOverlay.image.src = "data:,";
  }
}

function setupMirrorImage(image, screen) {
  image.addEventListener("load", () => syncMirrorAspectRatio(image, screen));
  image.addEventListener("dblclick", (event) => {
    event.preventDefault();
    openMirrorPreview(image);
  });
}

function renderMirrorState(serial) {
  const key = String(serial || "");
  dashboardState.projectionDevices.forEach((device) => {
    if (String(device.serial) === key) device.previewUrl = mirrorPreviewUrl(key);
  });
  deviceManagerState.devices.forEach((device) => {
    if (String(device.serial) === key) device.previewUrl = mirrorPreviewUrl(key);
  });
  if (mirrorPreviewOverlay?.image.dataset.previewSerial === key && !mirrorPreviewOverlay.node.hidden) {
    const url = mirrorPreviewUrl(key);
    if (url && mirrorPreviewOverlay.image.getAttribute("src") !== url) mirrorPreviewOverlay.image.src = url;
  }
  pageDirty.home = true;
  pageDirty.device = true;
  if (activePage === "home") renderHomePage();
  else if (activePage === "device") renderDeviceManagerPage();
}

function handleMirrorState(serial, ready) {
  const key = String(serial || "");
  if (ready) mirrorReady.add(key);
  else mirrorReady.delete(key);
  renderMirrorState(key);
}

function syncMirrorDevices(devices) {
  if (!mirrorBackend) return;
  const onlineSerials = devices.filter(isControllableDevice).map((device) => String(device.serial));
  const online = new Set(onlineSerials);
  mirrorBackend.syncOnlineDevices(onlineSerials);
  [...mirrorUrls.keys()].forEach((serial) => {
    if (online.has(serial)) return;
    resetMirrorPreviewStream(serial);
    mirrorUrls.delete(serial);
    mirrorReady.delete(serial);
    mirrorPending.delete(serial);
  });
  onlineSerials.forEach((serial) => {
    if (mirrorUrls.has(serial) || mirrorPending.has(serial)) return;
    mirrorPending.add(serial);
    mirrorBackend.getStreamUrl(serial, (url) => {
      mirrorPending.delete(serial);
      if (url) mirrorUrls.set(serial, url);
      renderMirrorState(serial);
    });
  });
}

function syncSelectedIds(devices) {
  const valid = new Set(selection.sanitizeSelectedIds(selectedDeviceIds, devices));
  [...selectedDeviceIds].forEach((serial) => { if (!valid.has(serial)) selectedDeviceIds.delete(serial); });
  valid.forEach((serial) => selectedDeviceIds.add(serial));
}

function getSelectedTargetIds() {
  return selection.getSelectedPayload(dashboardState.devices, selectedDeviceIds);
}

function renderTargetHints() {
  const text = selectedDeviceIds.size ? `当前目标：已选 ${selectedDeviceIds.size} 台设备` : "当前目标：全部在线设备";
  ["homeTargetHint", "configTargetHint"].forEach((id) => {
    const node = document.getElementById(id);
    setTextIfChanged(node, text);
  });
  const selected = dashboardState.devices.filter((device) => selectedDeviceIds.has(device.serial) && selection.isControllableDevice(device));
  const targets = selectedDeviceIds.size
    ? selected
    : dashboardState.devices.filter(selection.isControllableDevice);
  const pauseButton = document.getElementById("pauseTaskButton");
  const resumable = targets.length > 0 && targets.every((device) => (
    device.taskState === "paused"
    || device.taskState === "waiting_manual"
    || device.workerState === "waiting_manual"
    || device.waitingManual
  ));
  if (pauseButton) {
    setButtonLabel(pauseButton, resumable ? "继续任务" : "暂停任务");
    pauseButton.disabled = targets.length === 0;
    pauseButton.title = targets.some((device) => device.waitingManual || device.workerState === "waiting_manual")
      ? "继续前会重新检查页面"
      : "";
  }
  const startable = new Set(["idle", "stopped", "partial", "failed_start", "failed_stop", "cancelled"]);
  const startDisabled = targets.length === 0 || !targets.some((device) => startable.has(device.taskState));
  document.getElementById("startTaskButton").disabled = startDisabled;
  document.getElementById("configStartTaskButton").disabled = startDisabled;
}

let logRenderFrameQueued = false;
let lastRenderedLogsText = "";
let taskLogFollowBottom = true;

function taskLogIsAtBottom(output) {
  return output.scrollHeight - output.scrollTop - output.clientHeight <= 4;
}

function scheduleLogRender() {
  if (activePage !== "home") {
    pageDirty.home = true;
    return;
  }
  if (logRenderFrameQueued) return;
  logRenderFrameQueued = true;
  requestAnimationFrame(() => {
    logRenderFrameQueued = false;
    if (activePage === "home") renderLogs();
    else pageDirty.home = true;
  });
}

function replaceVisibleTaskLogRecords(records) {
  const next = records.slice(-80);
  if (next.length === visibleTaskLogRecords.length && next.every((record, index) => record === visibleTaskLogRecords[index])) return false;
  visibleTaskLogRecords.splice(0, visibleTaskLogRecords.length, ...next);
  refreshVisibleTaskLogLines();
  scheduleLogRender();
  return true;
}

function taskLogCategories(record) {
  if (Array.isArray(record?.categories)) return record.categories;
  if (record?.category) return [record.category];
  return /^\[(?:ERROR|WARN)\]/.test(String(record?.exportLine || record?.line || "")) ? ["error"] : ["other"];
}

function visiblePlainTaskLog(line) {
  const raw = String(line || "");
  if (raw.startsWith("[ERROR] ")) return `✗ ${raw.slice(8)}`;
  if (raw.startsWith("[WARN] ")) return `⚠ ${raw.slice(7)}`;
  return raw.startsWith("[INFO] ") ? raw.slice(7) : raw;
}

function refreshVisibleTaskLogLines() {
  dashboardState.logs = visibleTaskLogRecords
    .filter((record) => activeTaskLogFilter === "all" || taskLogCategories(record).includes(activeTaskLogFilter))
    .map((record) => record.line);
}

function appendTaskLogsBatch(lines) {
  const additions = (Array.isArray(lines) ? lines : [lines])
    .filter((line) => line !== null && line !== undefined && line !== "")
    .map((line) => (typeof line === "object" && line.line
      ? { type: "plain", ...line, line: String(line.line) }
      : { type: "plain", line: visiblePlainTaskLog(line), exportLine: String(line) }));
  if (!additions.length) return false;
  return replaceVisibleTaskLogRecords(visibleTaskLogRecords.concat(additions));
}

function appendTaskLog(line) {
  appendTaskLogsBatch([line]);
}

const pageStatusLogStateBySerial = new Map();
const unrecognizedBusinessLogPage = Object.freeze({ label: "未识别页面", category: "page" });

function shortSerial(value) {
  return String(value || "------").slice(0, 6);
}

function businessPageTransitionPending(source) {
  const rawPage = String(source?.rawPageType || source?.raw_page_type || "");
  const currentPage = String(source?.currentPage || source?.page_type || "");
  const blockReason = String(source?.interactionBlockReason || source?.interaction_block_reason || "");
  const actionPhase = String(source?.actionPhase || source?.action_phase || "");
  const currentAction = String(source?.currentAction || source?.current_action || "");
  return source?.pageFresh === false
    || source?.pageChangeConfirmationPending === true
    || source?.observationDiagnostics?.session_invalidated === true
    || blockReason.startsWith("quick_probe_")
    || recognizingInteractionBlockReasons.has(blockReason)
    || transientBusinessPageTypes.has(rawPage)
    || transientBusinessPageTypes.has(currentPage)
    || transientBusinessActionStates.has(actionPhase)
    || transientBusinessActionStates.has(currentAction);
}

function businessLogPage(source) {
  if (source?.riskControlPresent || source?.risk_control_present) return businessLogPages.risk_blocked;
  const rawPage = String(source?.rawPageType || source?.raw_page_type || "");
  const currentPage = String(source?.currentPage || source?.page_type || "");
  const pageFamily = String(source?.pageFamily || source?.page_family || source?.execution?.page_family || "");
  if (pageFamily === "feed_interstitial" && !businessLogPages[rawPage]) return businessLogPages.feed_interstitial;
  for (const key of [rawPage, currentPage, pageFamily]) {
    if (businessLogPages[key]) return businessLogPages[key];
  }
  const existingLabel = pageLabels[rawPage] || pageLabels[currentPage];
  if (existingLabel && existingLabel !== "识别中") return { label: existingLabel, category: "page" };
  return unrecognizedBusinessLogPage;
}

function businessPageSourceSnapshot(source) {
  return {
    rawPageType: source?.rawPageType || source?.raw_page_type || "",
    currentPage: source?.currentPage || source?.page_type || "",
    pageFamily: source?.pageFamily || source?.page_family || source?.execution?.page_family || "",
    riskControlPresent: Boolean(source?.riskControlPresent || source?.risk_control_present),
  };
}

function confirmedBusinessPageSource(source) {
  const serial = String(source?.serial || "");
  const state = pageStatusLogStateBySerial.get(serial);
  if (!state || state.workerInstanceId !== String(source?.workerInstanceId || source?.worker_instance_id || "")) return null;
  if (state.taskGeneration !== String(source?.taskGeneration ?? source?.task_generation ?? "")) return null;
  return state.confirmedBusinessPageSource || null;
}

function displayedBusinessLogPage(source, state) {
  const currentPage = businessLogPage(source);
  if (!businessPageTransitionPending(source)
    || currentPage.risk
    || (currentPage.label !== "未识别页面" && !currentPage.actionable)) return currentPage;
  return state.confirmedBusinessPageSource
    ? businessLogPage(state.confirmedBusinessPageSource)
    : unrecognizedBusinessLogPage;
}

function businessDwellText(source) {
  const plannedMs = runtimeLogNumber(source?.dwell?.planned_ms ?? source?.dwellPlannedMs);
  const plannedSeconds = Number(source?.dwellPlannedSeconds);
  const dwellSource = String(source?.dwell?.source || source?.dwellSource || "");
  if (dwellSource === "feed_interstitial_ms" && plannedMs > 0) return `${(plannedMs / 1000).toFixed(3)}s`;
  const seconds = plannedMs > 0 ? plannedMs / 1000 : plannedSeconds;
  return Number.isFinite(seconds) && seconds > 0 ? `${seconds.toFixed(2)}s` : "";
}

function commentBrowseLogDetail(source, opened = false) {
  const value = (name) => {
    const raw = Number(source?.[name]);
    return Number.isFinite(raw) ? Math.max(0, raw) : 0;
  };
  const planned = value("commentDwellPlannedSeconds");
  const elapsed = value("commentDwellElapsedSeconds");
  const remaining = value("commentDwellRemainingSeconds");
  const target = Math.trunc(value("commentScrollTarget"));
  const executed = Math.trunc(value("commentScrollExecuted"));
  const count = source?.commentTotalCount;
  const countLabel = Number.isInteger(count) && count >= 0 ? `${count}条评论` : "评论数未识别";
  const opening = opened ? `已打开评论区 · ${countLabel} · 本次下滑${target}次 · ` : `${countLabel} · `;
  return `${opening}计划停留${planned.toFixed(2)}s · 已停留${elapsed.toFixed(2)}s · 剩余${remaining.toFixed(2)}s · 下拉${executed}/${target}次`;
}

function businessDwellStartTime(source, renderedAt) {
  const elapsedMs = Number(source?.dwell?.elapsed_ms ?? source?.dwellElapsedMs ?? (Number(source?.dwellElapsedSeconds) * 1000));
  return runtimeLocalTime(new Date(renderedAt.getTime() - Math.max(0, Number.isFinite(elapsedMs) ? elapsedMs : 0)).toISOString());
}

function feedAnomalyLogDetail(incident) {
  const finalOutcome = String(incident?.final_outcome || "");
  if (finalOutcome === "BENIGN_FAIL_FORWARD") return "⚠ Feed切换异常 · 已记录异常 · 跳过当前item继续任务";
  if (finalOutcome === "POST_SWIPE_COMPLETION_RECOVERED") return "✓ 补滑完成 · 已进入下一条";
  if (finalOutcome === "RECOVERED_AFTER_SETTLE" || finalOutcome === "SAFE_FEED_REOBSERVED") return "✓ 页面切换完成";
  if (finalOutcome === "HARD_RISK") return "✗ 页面安全风险 · Feed动作已停止";
  if (Number(incident?.completion_swipe_count || 0) === 1) return "⚠ 页面未吸附 · 安全补滑1次";
  if (String(incident?.transition_outcome || "") === "PARTIAL_TRANSITION") return "⚠ 滑动未完成 · 页面仍在切换 · 正在确认";
  return "";
}

function appendPageStatusLogs(summary) {
  const devices = Array.isArray(summary?.devices) ? summary.devices : [];
  const activeSerials = new Set(devices.map((device) => String(device?.serial || "")).filter(Boolean));
  [...pageStatusLogStateBySerial.keys()].forEach((serial) => {
    if (!activeSerials.has(serial)) pageStatusLogStateBySerial.delete(serial);
  });
  const renderedAt = new Date();
  const timestamp = runtimeLocalTime(renderedAt.toISOString());
  const lines = [];
  devices.forEach((device) => {
    const serial = String(device?.serial || "");
    if (!serial) return;
    const workerInstanceId = String(device.workerInstanceId || "");
    const taskGeneration = String(device.taskGeneration ?? "");
    const connectionState = String(device.connectionState || "");
    const taskState = String(device.taskState || "");
    const workerState = String(device.workerState || "");
    if (!workerInstanceId
      || (connectionState && connectionState !== "device")
      || ["idle", "stopped", "cancelled"].includes(taskState)
      || ["not_created", "stopped"].includes(workerState)) {
      pageStatusLogStateBySerial.delete(serial);
      return;
    }
    const scopeValue = String(device.interactionScope || "none");
    const dwell = businessDwellText(device);
    const previous = pageStatusLogStateBySerial.get(serial);
    let state = previous?.workerInstanceId === workerInstanceId
      && previous?.taskGeneration === taskGeneration
      ? previous
      : { workerInstanceId, taskGeneration };
    const currentPage = businessLogPage(device);
    const transitioning = businessPageTransitionPending(device);
    const strongOverride = currentPage.risk
      || (currentPage.label !== "未识别页面" && !currentPage.actionable);
    if (currentPage.label !== "未识别页面" && (!transitioning || strongOverride)) {
      state = { ...state, confirmedBusinessPageSource: businessPageSourceSnapshot(device) };
    } else if (currentPage.label === "未识别页面" && !transitioning) {
      const { confirmedBusinessPageSource: _cleared, ...withoutConfirmedPage } = state;
      state = withoutConfirmedPage;
    }
    pageStatusLogStateBySerial.set(serial, state);
    const incident = device.feedAnomalyIncident;
    const anomalyDetail = incident && typeof incident === "object"
      ? feedAnomalyLogDetail(incident)
      : "";
    if (anomalyDetail) {
      const anomalyKey = [
        String(incident.episode_id || ""),
        String(incident.final_outcome || incident.transition_outcome || ""),
        Number(incident.completion_swipe_count || 0),
      ].join("\u001f");
      if (state.feedAnomalyKey !== anomalyKey) {
        state = { ...state, feedAnomalyKey: anomalyKey };
        pageStatusLogStateBySerial.set(serial, state);
        lines.push({
          line: `${timestamp} ${shortSerial(serial)} · ${anomalyDetail}`,
          exportLine: `${timestamp} ${serial} · ${anomalyDetail}`,
          categories: ["page", ...(["⚠", "✗"].some((marker) => anomalyDetail.startsWith(marker)) ? ["error"] : [])],
        });
      }
    }
    const startupDelayActive = device.actionEnabled
      && !device.waitingManual
      && [String(device.actionPhase || ""), String(device.currentAction || "")].includes("startup_delay");
    if (startupDelayActive && currentPage.actionable) {
      if (!state.startupDelayLogged) {
        const planned = Math.max(0, Number(device.startupDelayPlannedSeconds) || 0);
        const elapsed = Math.max(0, Number(device.startupDelayElapsedSeconds) || 0);
        const remaining = Math.max(0, Number(device.startupDelayRemainingSeconds) || 0);
        const detail = [
          currentPage.scrollOnly || scopeValue === "scroll_only" ? "仅滑动" : "",
          `启动延迟 · 计划${planned.toFixed(2)}s · 已等待${elapsed.toFixed(2)}s · 剩余${remaining.toFixed(2)}s`,
        ].filter(Boolean).join(" · ");
        state = { ...state, startupDelayLogged: true };
        pageStatusLogStateBySerial.set(serial, state);
        lines.push({
          line: `${timestamp} ${shortSerial(serial)} · ${currentPage.label} · ${detail}`,
          exportLine: `${timestamp} ${serial} · ${currentPage.label} · ${detail}`,
          categories: [currentPage.category],
        });
      }
      return;
    }
    const page = displayedBusinessLogPage(device, state);
    const commentActive = page.label === "评论区" && Boolean(device.commentBrowseActive);
    if (commentActive) {
      const executed = Math.max(0, Math.trunc(Number(device.commentScrollExecuted) || 0));
      const completed = Number(device.commentDwellRemainingSeconds) <= 0
        || ["comment_exit_observe", "comment_back_queued"].includes(String(device.actionPhase || ""));
      const eventKey = completed ? `complete:${executed}` : `scroll:${executed}`;
      const previousEventKey = state.commentEventKey;
      state = { ...state, commentBrowseActive: true, commentEventKey: eventKey };
      pageStatusLogStateBySerial.set(serial, state);
      if (previousEventKey === eventKey) return;
      const detail = `${completed ? "正常停留结束 · " : ""}${commentBrowseLogDetail(device, !previousEventKey && !completed)}`;
      lines.push({
        line: `${timestamp} ${shortSerial(serial)} · 评论区 · ${detail}`,
        exportLine: `${timestamp} ${serial} · 评论区 · ${detail}`,
        categories: ["page"],
      });
      return;
    }
    if (state.commentBrowseActive) {
      const remainingValue = Number(device.dwellRemainingSeconds);
      const remaining = Number.isFinite(remainingValue) ? Math.max(0, remainingValue) : 0;
      const action = String(device.currentAction || "");
      const detail = action === "comment_panel_left_early"
        ? `评论区提前离开 · 已恢复父视频剩余${remaining.toFixed(2)}s`
        : action === "comment_panel_left_early_unbound"
          ? "评论区提前离开 · 未恢复旧父视频"
        : action === "comment_return_same_parent"
            ? `BACK成功返回父视频 · 剩余${remaining.toFixed(2)}s`
            : "评论区已离开";
      state = { ...state, commentBrowseActive: false, commentEventKey: "" };
      pageStatusLogStateBySerial.set(serial, state);
      lines.push({
        line: `${timestamp} ${shortSerial(serial)} · ${page.label} · ${detail}`,
        exportLine: `${timestamp} ${serial} · ${page.label} · ${detail}`,
        categories: [page.category],
      });
      return;
    }
    if (page.actionable && device.actionEnabled && !device.waitingManual) {
      const actionOperationId = String(device.actionOperationId || "");
      const dwellKey = actionOperationId || [
        Number(device.swipeAttemptCount || 0),
        page.label,
        String(device.dwellSource || ""),
        Number(device.dwellPlannedMs || 0),
        Number(device.dwellPlannedSeconds || 0),
      ].join("\u001f");
      if (state.dwellActive && state.dwellKey !== dwellKey) {
        state = { ...state, dwellActive: false };
      }
      if (device.actionPhase !== "dwelling"
        || !dwell
        || state.dwellActive
        || state.completedDwellKey === dwellKey) return;
      pageStatusLogStateBySerial.set(serial, { ...state, dwellActive: true, dwellKey });
      const dwellStartTime = businessDwellStartTime(device, renderedAt);
      const detail = [page.scrollOnly || scopeValue === "scroll_only" ? "仅滑动" : "", `停留${dwell}`]
        .filter(Boolean)
        .join(" · ");
      lines.push({
        line: `${dwellStartTime} ${shortSerial(serial)} · ${page.label} · ${detail}`,
        exportLine: `${dwellStartTime} ${serial} · ${page.label} · ${detail}`,
        categories: [page.category],
      });
      return;
    }
    const waitingManual = Boolean(device.waitingManual || device.workerState === "waiting_manual");
    const status = page.risk
      ? waitingManual ? "等待人工处理" : "Feed动作已停止"
      : page.label === "未识别页面" ? "当前未执行Feed动作"
      : waitingManual ? "等待人工处理" : "Feed动作关闭";
    const detail = [page.scrollOnly || scopeValue === "scroll_only" ? "仅滑动" : "", dwell ? `停留${dwell}` : "", status]
      .filter(Boolean)
      .join(" · ");
    const signature = `${page.label}\u001f${scopeValue}\u001f${status}\u001f${dwell}`;
    if (state.signature === signature) return;
    pageStatusLogStateBySerial.set(serial, { ...state, signature });
    const marker = page.risk ? "⚠ " : "";
    lines.push({
      line: `${timestamp} ${shortSerial(serial)} · ${marker}${page.label} · ${detail}`,
      exportLine: `${timestamp} ${serial} · ${marker}${page.label} · ${detail}`,
      categories: page.risk ? ["page", "error"] : [page.category],
    });
  });
  appendTaskLogsBatch(lines);
}

const runtimeActionLogHistoryBySerial = new Map();
const runtimeActionLogLimitPerSerial = 64;
const runtimeCommonLabels = {
  true: "是",
  false: "否",
  pass: "通过",
  fail: "失败",
  skipped: "已跳过",
  none: "无",
};
const runtimeStyleLabels = { fast: "快速", normal: "普通", slow: "慢速" };
const runtimeDwellSourceLabels = {
  feed_video: "普通视频秒级随机",
  feed_interstitial_ms: "广告/中间页毫秒随机",
};
const runtimeStatusLabels = {
  executed_confirmed: "执行成功",
  post_swipe_reobserving: "滑后重新确认中",
  post_swipe_same_page_recovered: "已恢复安全观察",
  invalidated_before_adb: "ADB执行前计划已作废",
  blocked_no_safe_path: "未找到安全滑动路径",
  blocked_budget_exhausted: "执行预算不足",
  blocked_binding_changed: "页面或任务绑定已变化",
  failed: "执行失败",
  cancelled: "已取消",
};
const runtimeReasonLabels = {
  video_change_confirmed: "视频切换已确认",
  interstitial_transition_confirmed: "推荐流中间页切换已确认",
  remaining_execution_budget_exhausted: "剩余执行预算耗尽",
  plan_hard_age_exceeded: "计划已超过硬时限",
  queue_wait_budget_exceeded: "资源等待预算不足",
  page_revision_changed: "页面版本已变化",
  observation_generation_changed: "观察版本已变化",
  video_identity_changed: "当前视频已变化",
  content_structure_fingerprint_changed: "页面结构绑定已变化",
  action_binding_changed: "动作页面绑定已变化",
  page_family_changed: "页面能力类型已变化",
  all_candidates_blocked: "所有候选轨迹均被禁区阻断",
  no_valid_safe_swipe_plan: "未找到有效安全轨迹",
  no_safe_region: "未找到安全区域",
  worker_instance_changed: "Worker实例已变化",
  task_generation_changed: "任务版本已变化",
  connection_generation_changed: "连接版本已变化",
  session_generation_changed: "会话版本已变化",
  worker_lifecycle_changed: "Worker生命周期已变化",
  plan_lease_untrusted: "计划租约不可信",
  plan_payload_changed: "计划内容已变化",
  swipe_no_change: "滑动后未检测到新视频",
  post_swipe_observe_timeout: "滑后观察暂时超时",
  post_swipe_wrong_page: "滑后页面状态异常",
  post_swipe_foreground_lost: "滑后前台状态异常",
  post_swipe_cancelled: "滑后确认被取消",
};
const runtimeTerminalLabels = {
  success: "成功",
  failure: "失败",
  cancelled: "已取消",
};

function runtimeLogValue(value, fallback = "skipped") {
  return value === null || value === undefined || value === "" ? fallback : String(value);
}

function runtimeLogNumber(value) {
  const number = Number(value);
  return Number.isFinite(number) ? number : 0;
}

function runtimeDisplayValue(value, labels = {}, fallback = "skipped") {
  const raw = runtimeLogValue(value, fallback);
  if (Object.prototype.hasOwnProperty.call(labels, raw)) return labels[raw];
  if (Object.prototype.hasOwnProperty.call(runtimeCommonLabels, raw)) return runtimeCommonLabels[raw];
  return raw;
}

function runtimeLocalTime(value) {
  if (value === null || value === undefined || value === "") return "--:--:--";
  const completedAt = new Date(value);
  if (!Number.isFinite(completedAt.getTime())) return "--:--:--";
  return [completedAt.getHours(), completedAt.getMinutes(), completedAt.getSeconds()]
    .map((part) => String(part).padStart(2, "0"))
    .join(":");
}

function formatRuntimeActionExportSummary(summary, fallbackSerial = "unknown") {
  const serial = runtimeLogValue(summary?.serial, fallbackSerial);
  const operationId = runtimeLogValue(summary?.operation_id, "unknown");
  if (summary?.kind === "feed_interaction") {
    const point = Array.isArray(summary?.point) && summary.point.length === 2
      ? `(${runtimeLogNumber(summary.point[0])},${runtimeLogNumber(summary.point[1])})`
      : "未执行";
    if (summary?.action === "favorite_tap") {
      return [
        `[${runtimeLocalTime(summary?.completed_at)}] [设备 ${serial}] 操作号=${operationId}`,
        `[互动] 动作=收藏 状态=${runtimeLogValue(summary?.state)} 视频绑定=${runtimeLogValue(summary?.video_binding)}`,
        `[时间线] 停留分配=${runtimeLogNumber(summary?.dwell_planned_ms)}ms 实际触发=${runtimeLogNumber(summary?.favorite_actual_elapsed_ms)}ms`,
        `[单击] 坐标=${point} ADB总耗时=${runtimeLogNumber(summary?.adb_elapsed_ms)}ms ADB rc=${runtimeLogValue(summary?.adb_rc, "none")}`,
        "--------------------------------------------------",
      ].join("\n");
    }
    const actualInterval = summary?.double_tap_interval_actual_ms == null
      ? "不可可靠测量"
      : `${runtimeLogNumber(summary.double_tap_interval_actual_ms)}ms`;
    const plannedInterval = summary?.double_tap_interval_planned_ms == null
      ? "固定设备等待"
      : `${runtimeLogNumber(summary.double_tap_interval_planned_ms)}ms`;
    return [
      `[${runtimeLocalTime(summary?.completed_at)}] [设备 ${serial}] 操作号=${operationId}`,
      `[互动] 动作=${runtimeLogValue(summary?.action)} 状态=${runtimeLogValue(summary?.state)} 视频绑定=${runtimeLogValue(summary?.video_binding)}`,
      `[时间线] 停留分配=${runtimeLogNumber(summary?.dwell_planned_ms)}ms 点赞到期=${runtimeLogNumber(summary?.like_due_ms)}ms 实际触发=${runtimeLogNumber(summary?.like_actual_elapsed_ms)}ms`,
      `[双击] 坐标=${point} 执行节奏=${plannedInterval} 实际间隔=${actualInterval} ADB总耗时=${runtimeLogNumber(summary?.adb_elapsed_ms)}ms ADB rc=${runtimeLogValue(summary?.adb_rc, "none")}`,
      "--------------------------------------------------",
    ].join("\n");
  }
  const dwell = summary?.dwell || {};
  const swipe = summary?.swipe || {};
  const plan = summary?.plan || {};
  const performance = summary?.performance || {};
  const identity = summary?.identity || {};
  const execution = summary?.execution || {};
  const safe = summary?.safe || {};
  const hierarchyEach = Array.isArray(performance.hierarchy_rpc_ms_each)
    ? performance.hierarchy_rpc_ms_each.map((value) => runtimeLogNumber(value)).join("/")
    : "";
  const fingerprintEach = Array.isArray(performance.fingerprint_local_compute_ms_each)
    ? performance.fingerprint_local_compute_ms_each.map((value) => runtimeLogNumber(value)).join("/")
    : "";
  const start = Array.isArray(swipe.start) ? swipe.start : [];
  const end = Array.isArray(swipe.end) ? swipe.end : [];
  const executedPath = swipe.executed && start.length === 2 && end.length === 2
    ? `轨迹=(${runtimeLogNumber(start[0])},${runtimeLogNumber(start[1])})→(${runtimeLogNumber(end[0])},${runtimeLogNumber(end[1])})`
    : "轨迹=未执行";
  const confirmation = runtimeLogValue(identity.confirmation);
  const confirmationLatency = execution.confirmation_method === "interstitial_transition"
    ? "中间页独立统计"
    : confirmation === "skipped"
      ? runtimeCommonLabels.skipped
      : `${runtimeLogNumber(performance.post_swipe_confirmation_latency_ms)}ms`;
  const timestamp = runtimeLocalTime(summary?.completed_at);
  const dwellSource = runtimeLogValue(dwell.source, "");
  const dwellLine = dwellSource
    ? `[停留] 本轮分配=${runtimeLogNumber(dwell.planned_ms)}ms 剩余=${runtimeLogNumber(dwell.remaining_ms)}ms 来源=${runtimeDisplayValue(dwellSource, runtimeDwellSourceLabels, "")}`
    : "";
  return [
    `[${timestamp}] [设备 ${serial}] 操作号=${operationId}`,
    dwellLine,
    `[滑动] ${executedPath} 时长=${runtimeLogNumber(swipe.duration_ms)}ms 风格=${runtimeDisplayValue(swipe.style, runtimeStyleLabels)}`,
    `[计划] 年龄=${runtimeLogNumber(plan.plan_current_age_ms)}ms 硬上限=${runtimeLogNumber(plan.plan_hard_max_age_ms)}ms 安全余量=${runtimeLogNumber(plan.queue_safety_margin_ms)}ms 剩余预算=${runtimeLogNumber(plan.remaining_execution_budget_ms)}ms`,
    `[性能] Hierarchy=${runtimeLogNumber(performance.hierarchy_rpc_ms)}ms ADB滑动=${runtimeLogNumber(performance.adb_swipe_elapsed_ms)}ms 滑后确认=${confirmationLatency} 资源等待=${runtimeLogNumber(performance.resource_wait_ms)}ms`,
    `[确认] 确认方法=${runtimeLogValue(execution.confirmation_method, "none")} Full次数=${runtimeLogNumber(performance.post_swipe_full_count)} 首次Full=${runtimeLogNumber(performance.first_post_swipe_full_ms)}ms 稳定等待=${runtimeLogNumber(performance.stable_recheck_delay_ms)}ms 稳定Full=${runtimeLogNumber(performance.stable_recheck_full_ms)}ms 中间页总确认=${runtimeLogNumber(performance.interstitial_confirmation_total_ms)}ms Hierarchy逐次=${hierarchyEach || "0"}ms 指纹计算逐次=${fingerprintEach || "0"}ms`,
    `[视频身份] 切换前=${runtimeDisplayValue(identity.before)} 切换后=${runtimeDisplayValue(identity.after)} 已变化=${runtimeDisplayValue(identity.changed)} 校验=${runtimeDisplayValue(confirmation)} 终态=${runtimeDisplayValue(identity.terminal_classification, runtimeTerminalLabels)}`,
    `[执行] 状态=${runtimeDisplayValue(execution.status, runtimeStatusLabels)} 原因=${runtimeDisplayValue(execution.reason, runtimeReasonLabels)} ADB调用=${runtimeLogNumber(execution.adb_calls)}`,
    `[安全] 连续无安全路径=${runtimeLogNumber(safe.consecutive_no_safe_path_count)} 失败类型=${runtimeDisplayValue(safe.failure_class, runtimeReasonLabels, "none")}`,
    "--------------------------------------------------",
  ].filter(Boolean).join("\n");
}

function formatRuntimeActionSummary(summary, fallbackSerial = "unknown") {
  const serial = runtimeLogValue(summary?.serial, fallbackSerial);
  if (summary?.kind === "feed_interaction") {
    const action = summary?.action === "like_double_tap"
      ? "双击点赞"
      : summary?.action === "favorite_tap"
        ? "点击收藏"
        : "打开评论区";
    const success = ["confirmed", "command_success"].includes(summary?.state);
    if (summary?.action === "favorite_tap") {
      const rawElapsed = Number(summary?.favorite_actual_elapsed_ms);
      const details = [
        summary?.favorite_actual_elapsed_ms != null && Number.isFinite(rawElapsed)
          ? `停留${(rawElapsed / 1000).toFixed(2)}s后`
          : "",
        Array.isArray(summary?.point) && summary.point.length === 2
          ? `点=(${runtimeLogNumber(summary.point[0])},${runtimeLogNumber(summary.point[1])})`
          : "",
      ].filter(Boolean).join(" · ");
      return `${runtimeLocalTime(summary?.completed_at)} ${shortSerial(serial)} · ${success ? "✓" : "✗"} ${action}${details ? ` · ${details}` : ""}`;
    }
    if (summary?.action === "like_double_tap") {
      const rawTapCount = Number(summary?.tap_count);
      const tapCount = Number.isInteger(rawTapCount) && rawTapCount >= 2 ? rawTapCount : 2;
      const rawElapsed = Number(summary?.like_actual_elapsed_ms);
      const details = [
        `点击${tapCount}次`,
        summary?.like_actual_elapsed_ms != null && Number.isFinite(rawElapsed)
          ? `停留${(rawElapsed / 1000).toFixed(2)}s后`
          : "",
        Array.isArray(summary?.point) && summary.point.length === 2
          ? `点=(${runtimeLogNumber(summary.point[0])},${runtimeLogNumber(summary.point[1])})`
          : "",
        summary?.double_tap_interval_actual_ms == null
          ? ""
          : `间隔${runtimeLogNumber(summary.double_tap_interval_actual_ms)}ms`,
      ].filter(Boolean).join(" · ");
      return `${runtimeLocalTime(summary?.completed_at)} ${shortSerial(serial)} · ${success ? "✓" : "✗"} ${action} · ${details}`;
    }
    const point = Array.isArray(summary?.point) && summary.point.length === 2
      ? ` · 点=(${runtimeLogNumber(summary.point[0])},${runtimeLogNumber(summary.point[1])})`
      : "";
    const interval = summary?.action === "like_double_tap"
      ? ` · 执行节奏=${summary?.double_tap_interval_planned_ms == null ? "固定设备等待" : `${runtimeLogNumber(summary.double_tap_interval_planned_ms)}ms`} · 实际间隔=${summary?.double_tap_interval_actual_ms == null ? "不可可靠测量" : `${runtimeLogNumber(summary.double_tap_interval_actual_ms)}ms`}`
      : "";
    return `${runtimeLocalTime(summary?.completed_at)} ${shortSerial(serial)} · ${success ? "✓" : "✗"} ${action} · binding=${runtimeLogValue(summary?.video_binding)} · dwell=${runtimeLogNumber(summary?.dwell_planned_ms)}ms · due=${runtimeLogNumber(summary?.comment_due_ms)}ms · actual=${runtimeLogNumber(summary?.comment_actual_elapsed_ms)}ms${point}${interval} · ADB总耗时=${runtimeLogNumber(summary?.adb_elapsed_ms)}ms · ADB rc=${runtimeLogValue(summary?.adb_rc, "none")}`;
  }
  const page = businessLogPage(summary);
  const swipe = summary?.swipe || {};
  const performance = summary?.performance || {};
  const execution = summary?.execution || {};
  const safe = summary?.safe || {};
  const start = Array.isArray(swipe.start) ? swipe.start : [];
  const end = Array.isArray(swipe.end) ? swipe.end : [];
  const trajectory = start.length === 2 && end.length === 2
    ? `(${runtimeLogNumber(start[0])},${runtimeLogNumber(start[1])})→(${runtimeLogNumber(end[0])},${runtimeLogNumber(end[1])}) ${runtimeLogNumber(swipe.duration_ms)}ms`
    : "";
  const success = execution.status === "executed_confirmed" && summary?.terminal_status === "executed_confirmed";
  const fallbackReobserving = execution.status === "fallback_reobserving"
    || summary?.terminal_status === "fallback_reobserving";
  const strictReobserving = execution.status === "post_swipe_reobserving"
    || summary?.terminal_status === "post_swipe_reobserving";
  const strictSamePageRecovered = execution.status === "post_swipe_same_page_recovered"
    || summary?.terminal_status === "post_swipe_same_page_recovered";
  const confirmationReobserveCount = runtimeLogNumber(performance.confirmation_reobserve_count);
  const delayedConfirmed = success && confirmationReobserveCount > 0;
  const strictUnsafe = confirmationReobserveCount > 0
    && ["post_swipe_wrong_page", "post_swipe_foreground_lost"].includes(execution.reason);
  const fallbackTriggered = safe.fallback_used === true || safe.fallback_triggered === true;
  const safeRetryCount = runtimeLogNumber(safe.retry_count);
  const successText = page.category === "commercial"
    ? "广告已安全滑过"
    : page.category === "degraded"
      ? "安全降级已安全滑过"
      : page.category === "live"
        ? "已滑过直播推荐"
        : "已滑到下一条";
  const statusText = strictReobserving
    ? "⚠ 滑动后暂未确认页面切换 · 正在重新确认"
    : strictSamePageRecovered
      ? "⚠ 上滑未确认切换 · 已恢复安全观察"
      : strictUnsafe
        ? "⚠ 页面状态异常 · 等待人工"
        : fallbackReobserving
    ? execution.adb_calls
      ? "⚠ 兜底上滑未确认换页 · 正在重新确认页面"
      : "⚠ 兜底轨迹暂不可用 · 未发送ADB · 正在重新确认页面"
    : success
    ? fallbackTriggered
      ? "⚠ 已启用兜底上滑"
      : delayedConfirmed
        ? "✓ 已确认滑到下一条"
        : `✓ ${successText}`
    : execution.status === "cancelled" || summary?.terminal_status === "cancelled"
      ? "✗ 滑动已取消"
      : `✗ 滑动失败${execution.reason ? `：${runtimeDisplayValue(execution.reason, runtimeReasonLabels)}` : ""}`;
  const hierarchyMs = runtimeLogNumber(performance.hierarchy_rpc_ms);
  const confirmationMs = runtimeLogNumber(performance.post_swipe_confirmation_latency_ms);
  const performanceParts = [];
  if (hierarchyMs > 0) performanceParts.push(`读取${hierarchyMs}ms${hierarchyMs > 650 ? "（性能波动）" : ""}`);
  if (confirmationMs > 0) performanceParts.push(`${delayedConfirmed ? "延迟确认" : "确认"}${confirmationMs}ms`);
  const recoveryStatus = strictReobserving || strictSamePageRecovered || strictUnsafe;
  const safeDetail = fallbackReobserving || recoveryStatus
    ? ""
    : fallbackTriggered
    ? `安全轨迹连续${safeRetryCount}次不可用`
    : safeRetryCount > 0
      ? `安全轨迹重算${safeRetryCount}次`
      : "";
  if (fallbackTriggered && success) performanceParts.push("✓ 页面切换成功");
  if (fallbackReobserving || recoveryStatus) performanceParts.length = 0;
  const fallbackClosed = !success
    && execution.reason === "safe_gesture_unavailable"
    && safe.fallback_enabled === false
    && runtimeLogNumber(safe.consecutive_no_safe_path_count) >= 3;
  const finalStatusText = fallbackClosed
    ? `⚠ 连续${runtimeLogNumber(safe.consecutive_no_safe_path_count)}次无安全轨迹 · 兜底已关闭 · 等待人工`
    : statusText;
  const secondDetails = [finalStatusText, safeDetail, fallbackReobserving || recoveryStatus ? "" : trajectory, ...performanceParts].filter(Boolean).join(" · ");
  return `${runtimeLocalTime(summary?.completed_at)} ${shortSerial(serial)} · ${secondDetails}`;
}

function appendRuntimeActionSummaries(summary) {
  const devices = Array.isArray(summary?.devices) ? summary.devices : [];
  const activeSerials = new Set(devices.map((device) => runtimeLogValue(device?.serial, "unknown")));
  const pendingEntries = [];
  [...runtimeActionLogHistoryBySerial.keys()].forEach((serial) => {
    if (!activeSerials.has(serial)) runtimeActionLogHistoryBySerial.delete(serial);
  });
  devices.forEach((device) => {
    (device.runtimeActionSummaries || []).forEach((item) => {
      if (item?.terminal_status === "blocked_no_safe_path") return;
      const serial = runtimeLogValue(item?.serial, device.serial || "unknown");
      const key = `${serial}|${runtimeLogValue(item?.operation_id, "unknown")}|${runtimeLogValue(item?.terminal_status, "unknown")}`;
      let history = runtimeActionLogHistoryBySerial.get(serial);
      if (!history) {
        history = { keys: new Set(), order: [] };
        runtimeActionLogHistoryBySerial.set(serial, history);
      }
      if (history.keys.has(key)) return;
      history.keys.add(key);
      history.order.push(key);
      if (history.order.length > runtimeActionLogLimitPerSerial) history.keys.delete(history.order.shift());
      const pageState = pageStatusLogStateBySerial.get(serial);
      if (pageState?.dwellActive) pageStatusLogStateBySerial.set(serial, {
        ...pageState,
        dwellActive: false,
        completedDwellKey: pageState.dwellKey,
      });
      const completedAt = Date.parse(item?.completed_at);
      pendingEntries.push({
        type: "action",
        key,
        item,
        serial,
        completedAt: Number.isFinite(completedAt) ? completedAt : Number.NEGATIVE_INFINITY,
        operationId: runtimeLogValue(item?.operation_id, "unknown"),
      });
    });
  });
  if (!pendingEntries.length) return;
  const visibleActions = visibleTaskLogRecords.filter((record) => record.type === "action");
  const candidatesByKey = new Map(visibleActions.map((record) => [record.key, record]));
  pendingEntries.forEach((record) => { if (!candidatesByKey.has(record.key)) candidatesByKey.set(record.key, record); });
  const selectedActions = [...candidatesByKey.values()].sort((left, right) => {
    const timeDifference = left.completedAt - right.completedAt;
    if (timeDifference) return timeDifference;
    const serialDifference = String(left.serial).localeCompare(String(right.serial));
    if (serialDifference) return serialDifference;
    return left.operationId.localeCompare(right.operationId);
  }).slice(-80).map((record) => {
    if (record.line) return record;
    const page = businessLogPage(record.item);
    const failed = record.item?.kind === "feed_interaction"
      ? !["confirmed", "command_success"].includes(record.item?.state)
      : record.item?.terminal_status !== "executed_confirmed"
        || record.item?.execution?.status !== "executed_confirmed";
    return {
      ...record,
      line: formatRuntimeActionSummary(record.item, record.serial),
      exportLine: formatRuntimeActionExportSummary(record.item, record.serial),
      categories: failed ? [page.category, "error"] : [page.category],
    };
  });
  const plainCapacity = 80 - selectedActions.length;
  const keptPlainRecords = plainCapacity > 0
    ? visibleTaskLogRecords.filter((record) => record.type === "plain").slice(-plainCapacity)
    : [];
  const keptPlainSet = new Set(keptPlainRecords);
  let actionIndex = 0;
  const nextRecords = [];
  visibleTaskLogRecords.forEach((record) => {
    if (record.type === "plain") {
      if (keptPlainSet.has(record)) nextRecords.push(record);
    } else if (actionIndex < selectedActions.length) {
      nextRecords.push(selectedActions[actionIndex]);
      actionIndex += 1;
    }
  });
  while (actionIndex < selectedActions.length) {
    nextRecords.push(selectedActions[actionIndex]);
    actionIndex += 1;
  }
  replaceVisibleTaskLogRecords(nextRecords);
}

function clearTaskLogs() {
  visibleTaskLogRecords.length = 0;
  dashboardState.logs = [];
  taskLogFollowBottom = true;
  const output = document.getElementById("logOutput");
  output.textContent = "";
  lastRenderedLogsText = "";
  output.scrollTop = 0;
}

function exportTaskLogs() {
  settlePendingTaskSummary();
  const blob = new Blob([visibleTaskLogRecords.map((record) => record.exportLine || record.line).join("\n")], { type: "text/plain;charset=utf-8" });
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = `dycodex-runtime-${new Date().toISOString().replace(/[:.]/g, "-")}.log`;
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 0);
}

function taskLogFilterButton() {
  return document.getElementById("taskLogFilterButton");
}

function setTaskLogFilter(filter) {
  if (!taskLogFilters.some(([key]) => key === filter)) return false;
  activeTaskLogFilter = filter;
  refreshVisibleTaskLogLines();
  const button = taskLogFilterButton();
  const label = taskLogFilters.find(([key]) => key === filter)?.[1] || "全部";
  setButtonLabel(button, filter === "all" ? "过滤" : `过滤：${label}`);
  scheduleLogRender();
  return true;
}

function cycleTaskLogFilter() {
  const index = taskLogFilters.findIndex(([key]) => key === activeTaskLogFilter);
  return setTaskLogFilter(taskLogFilters[(index + 1) % taskLogFilters.length][0]);
}

function setupTaskLogTools() {
  document.getElementById("clearTaskLogsButton").addEventListener("click", clearTaskLogs);
  document.getElementById("exportTaskLogsButton").addEventListener("click", exportTaskLogs);
  const output = document.getElementById("logOutput");
  const autoScroll = document.getElementById("autoScrollLogs");
  output.addEventListener("scroll", () => {
    if (autoScroll.checked) taskLogFollowBottom = taskLogIsAtBottom(output);
  });
  autoScroll.addEventListener("change", () => {
    taskLogFollowBottom = autoScroll.checked;
    if (taskLogFollowBottom) output.scrollTop = output.scrollHeight;
  });
  taskLogFilterButton()?.addEventListener("click", cycleTaskLogFilter);
}

let pendingTaskSummary = null;
let taskSummaryFrameQueued = false;
let lastTaskSummarySignature = "";
let latestTaskSummaryGeneration = Number.NEGATIVE_INFINITY;

function settlePendingTaskSummary() {
  const nextSummary = pendingTaskSummary;
  if (!nextSummary) return false;
  pendingTaskSummary = null;
  applyTaskSummaryNow(nextSummary);
  return true;
}

function taskSummarySemanticSignature(summary) {
  const devices = (summary.devices || []).map((device) => {
    const revisions = {
      businessRevision: device.businessRevision,
      actionRevision: device.actionRevision,
      runtimeLogRevision: device.runtimeLogRevision,
    };
    return [
      device.serial,
      device.id,
      device.workerInstanceId,
      device.connectionState,
      device.workerState,
      device.waitingManual,
      device.taskState,
      device.currentTask,
      device.task,
      device.currentPage,
      device.rawPageType,
      device.pageFamily,
      device.interactionScope,
      device.interactionBlockReason,
      device.pageFresh,
      device.pageChangeConfirmationPending,
      device.observationDiagnostics?.session_invalidated,
      device.currentAction,
      device.actionPhase,
      device.actionOperationId,
      device.dwellPlannedSeconds,
      device.dwellPlannedMs,
      Math.round(Number(device.dwellRemainingSeconds || 0) * 10) / 10,
      Number(device.dwellRemainingMs || 0),
      device.dwellSource,
      device.sessionRemainingSeconds,
      device.sampledParameterSummary?.["runtime.duration_minutes"],
      device.swipeAttemptCount,
      device.confirmationSuccessCount,
      revisions.businessRevision,
      revisions.actionRevision,
      revisions.runtimeLogRevision,
      device.status,
      device.errors,
      device.updatedAt,
      device.workerUpdatedAt,
      device.duration,
      device.lastWorkerError,
      device.lastPolicyReason,
    ].map((value) => String(value ?? "")).join("\u001f");
  }).join("\u001e");
  return [
    summary.total,
    summary.online,
    summary.running,
    summary.abnormal,
    summary.waitingManual,
    summary.offline,
    devices,
  ].map((value) => String(value ?? "")).join("\u001d");
}

function applyTaskSummary(summary) {
  if (!summary) return;
  const signature = taskSummarySemanticSignature(summary);
  if (signature === lastTaskSummarySignature) return;
  lastTaskSummarySignature = signature;
  pendingTaskSummary = summary;
  if (taskSummaryFrameQueued) return;
  taskSummaryFrameQueued = true;
  requestAnimationFrame(() => {
    taskSummaryFrameQueued = false;
    const nextSummary = pendingTaskSummary;
    pendingTaskSummary = null;
    applyTaskSummaryNow(nextSummary);
  });
}

function applyTaskSummaryNow(summary) {
  if (!summary) return;
  const generation = Number(summary.generation);
  if (Number.isFinite(generation)) {
    if (generation < latestTaskSummaryGeneration) return;
    latestTaskSummaryGeneration = generation;
  }
  appendRuntimeActionSummaries(summary);
  appendPageStatusLogs(summary);
  dashboardState.status.total = summary.total || 0;
  dashboardState.status.online = summary.online || 0;
  dashboardState.status.running = summary.running || 0;
  dashboardState.status.abnormal = summary.abnormal || 0;
  Object.assign(dashboardState.overview, {
    total: summary.total || 0,
    online: summary.online || 0,
    running: summary.running || 0,
    abnormal: summary.abnormal || 0,
    waitingManual: summary.waitingManual || 0,
    offline: summary.offline ?? Math.max(0, (summary.total || 0) - (summary.online || 0)),
  });
  dashboardState.devices = summary.devices || [];
  syncMirrorDevices(dashboardState.devices);
  const phases = { observation: ["正在观察", "blue"], dwelling: ["正在停留", "green"], swipe_queued: ["等待滑动", "orange"], swiping: ["正在滑动", "purple"], confirming: ["正在确认", "yellow"], waiting_manual: ["等待人工", "red"], completed: ["已完成", "muted"] };
  dashboardState.actionStats = Object.entries(phases).map(([phase, [name, className]]) => ({ name, className, value: dashboardState.devices.filter((device) => device.actionPhase === phase).length })).filter((item) => item.value > 0);
  syncSelectedIds(dashboardState.devices);
  pruneRemovedDeviceNodes(dashboardState.devices);
  dashboardState.projectionDevices = dashboardState.devices.map((device) => ({
    id: device.id || device.serial,
    serial: device.serial,
    connectionState: device.connectionState,
    status: device.status,
    waitingManual: mirrorWaitingManual(device),
    current: devicePageText(device),
    mode: device.currentAction || observationModeLabels[device.currentObservationMode] || "稳定观察",
    detail: `${device.workerUpdatedAt || device.updatedAt || "--"} · 当前 ${devicePageText(device)} · 上次 ${pageLabels[device.lastConfirmedPage] || "未确认"} · ${device.pageFresh ? "fresh" : "非 fresh"} · 完整识别 ${Math.round(Number(device.observationDiagnostics?.full_classification_age_ms || 0) / 1000)}s · Quick ${Math.round(Number(device.observationDiagnostics?.quick_signature_age_ms || 0) / 1000)}s · ${device.pageChangeConfirmationPending ? "页面变化确认中" : "无待确认变化"} · 确认 ${Number(device.pageChangeConfirmationLatencyMs || 0)}ms · deadline ${device.pageChangeConfirmationDeadlineMissed ? "已超时" : "正常"} · 容量${device.pageChangeCapacityInsufficient ? "不足" : "正常"} · ${device.lastFullTriggerReason || "bootstrap"}`,
    diagnostic: device.lastWorkerError || device.lastPolicyReason || device.rawPageType || "",
    time: device.updatedAt || "--",
    battery: deviceTelemetry(device).battery,
    charging: deviceTelemetry(device).charging,
    taskState: device.taskState,
    sampledParameterSummary: device.sampledParameterSummary,
    sessionRemainingSeconds: device.sessionRemainingSeconds,
    previewUrl: mirrorPreviewUrl(device.serial),
  }));
  applyDeviceManagerSnapshot(summary);
  pageDirty.home = true;
  pageDirty.device = true;
  renderStatus();
  renderTargetHints();
  if (activePage === "home") renderHomePage();
  else if (activePage === "device") renderDeviceManagerPage();
}

function pruneRemovedDeviceNodes(devices) {
  const serials = new Set(devices.map((device) => String(device.serial)));
  [...deviceRowCache.entries()].forEach(([serial, cached]) => {
    if (serials.has(serial)) return;
    cached.node.remove();
    deviceRowCache.delete(serial);
  });
  [...deviceCardCache.entries()].forEach(([serial, cached]) => {
    if (serials.has(serial)) return;
    cached.node.remove();
    deviceCardCache.delete(serial);
  });
  const projectionIds = new Set(devices.map((device) => String(device.id || device.serial)));
  [...projectionCardCache.entries()].forEach(([id, cached]) => {
    if (projectionIds.has(id)) return;
    cached.node.remove();
    projectionCardCache.delete(id);
  });
}

function deviceTelemetry(device) {
  const connected = selection.isControllableDevice(device || {});
  const telemetry = connected ? (deviceTelemetryBySerial.get(String(device?.serial || "")) || {}) : {};
  const snapshotBattery = device?.battery;
  const battery = connected && snapshotBattery !== undefined && snapshotBattery !== null && snapshotBattery !== "" && snapshotBattery !== "--"
    ? snapshotBattery
    : (connected ? (telemetry.battery ?? "--") : "--");
  const charging = connected
    ? (typeof device?.charging === "boolean" ? device.charging : (typeof telemetry.charging === "boolean" ? telemetry.charging : null))
    : null;
  return { ...device, battery, charging, batteryStatus: device?.batteryStatus ?? telemetry.batteryStatus, powered: device?.powered ?? telemetry.powered, telemetryObservedAt: telemetry.observedAt || "" };
}

function batteryText(device) {
  const value = deviceTelemetry(device).battery;
  return Number.isFinite(Number(value)) ? `${Number(value)}%` : "--";
}

function remainingTimeText(device) {
  const session = progress?.sessionProgress?.(device);
  if (!session || !Number.isFinite(Number(session.remainingSeconds))) return "--";
  const seconds = Math.max(0, Math.round(Number(session.remainingSeconds)));
  return `${Math.floor(seconds / 60)}分${seconds % 60}秒`;
}

function formatSnapshotTimeBeijing(value) {
  const source = String(value ?? "").trim();
  if (!source) return "--";
  if (/^(?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d$/.test(source)) return source;
  const iso = source.match(/^(\d{4})-(\d{2})-(\d{2})T(?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d(?:\.\d+)?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)$/);
  if (!iso) return "--";
  const [year, month, day] = iso.slice(1, 4).map(Number);
  const monthDays = [31, year % 4 === 0 && (year % 100 !== 0 || year % 400 === 0) ? 29 : 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31];
  if (month < 1 || month > 12 || day < 1 || day > monthDays[month - 1]) return "--";
  const instant = new Date(source);
  if (!Number.isFinite(instant.getTime())) return "--";
  const parts = Object.fromEntries(new Intl.DateTimeFormat("zh-CN", {
    timeZone: "Asia/Shanghai",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
    hourCycle: "h23",
  }).formatToParts(instant).map((part) => [part.type, part.value]));
  return `${parts.hour === "24" ? "00" : parts.hour}:${parts.minute}:${parts.second}`;
}

function onlineDeviceSerials() {
  return dashboardState.devices.filter(selection.isControllableDevice).map((device) => String(device.serial));
}

function requestDeviceTelemetry(force = false) {
  if (!deviceManagerBackend) return;
  const now = Date.now();
  const due = onlineDeviceSerials().filter((serial) => force || now - Number(deviceTelemetryRequestedAt.get(serial) || 0) >= 20000);
  if (!due.length) return;
  due.forEach((serial) => deviceTelemetryRequestedAt.set(serial, now));
  deviceManagerBackend.refreshTelemetry(due, Boolean(force));
}

function applyDeviceManagerSnapshot(summary) {
  const devices = (summary.devices || []).map((device) => deviceTelemetry({ ...device, previewUrl: mirrorPreviewUrl(device.serial) }));
  const connectedSerials = new Set(devices.filter(selection.isControllableDevice).map((device) => String(device.serial)));
  [...deviceTelemetryBySerial.keys()].forEach((serial) => {
    if (!connectedSerials.has(serial)) deviceTelemetryBySerial.delete(serial);
  });
  syncSelectedIds(devices);
  const selectedIds = getSelectedTargetIds();
  Object.assign(deviceManagerState, {
    devices,
    selectedIds,
    metrics: { total: summary.total || 0, online: summary.online || 0, running: summary.running || 0, installing: 0, charging: devices.filter((device) => selection.isControllableDevice(device) && device.charging === true).length, abnormal: summary.abnormal || 0 },
    system: { status: summary.online ? "设备状态已刷新" : "等待设备数据" },
  });
  requestDeviceTelemetry(false);
}

function setRefreshButtonState(pending) {
  [document.getElementById("forceRefreshDevicesButton"), document.getElementById("deviceRefresh")].filter(Boolean).forEach((button) => {
    button.disabled = pending;
    if (button.id === "forceRefreshDevicesButton") setButtonLabel(button, pending ? "正在刷新…" : "强制刷新设备");
  });
}

function requestDeviceRefresh() {
  if (!backend || deviceRefreshPending) return;
  backend.forceRefreshDevices();
}

function setTaskButtons(startDisabled, stopDisabled) {
  document.getElementById("startTaskButton").disabled = startDisabled;
  document.getElementById("configStartTaskButton").disabled = startDisabled;
  document.getElementById("stopTaskButton").disabled = stopDisabled;
}

const operationLabels = { start: "启动", pause: "暂停", resume: "继续", stop: "停止" };
const skippedReasonLabels = {
  missing: "设备不存在或已断开",
  offline: "设备已离线",
  disconnected: "设备已断开",
  unauthorized: "设备未授权",
  running: "任务已在运行",
  starting: "任务正在启动",
  paused: "任务已暂停",
  waiting_manual: "当前处于等待人工",
  stopping: "任务正在停止",
  stopped: "任务已停止",
  invalid_state: "当前任务状态不允许此操作",
  invalid_config: "任务配置无效",
  stale_operation: "操作已被更新请求替代",
};
const recommendedActionLabels = {
  resume_or_stop_then_start: "点击继续任务，或先停止后重新启动",
  resume: "点击继续任务",
  authorize_device: "请在设备上确认ADB授权后刷新",
  reconnect_device: "请重新连接设备后刷新",
  wait_for_start: "请等待启动完成",
  wait_for_stop: "请等待停止完成",
  pause_or_stop: "任务已运行，可暂停或停止",
  refresh_devices: "请刷新设备列表",
};

function handleBackendEvent(rawEvent) {
  let event;
  try { event = JSON.parse(rawEvent); } catch (_) { return; }
  if (event.type === "log") appendTaskLog(event.line);
  if (event.type === "snapshot" || event.type === "result") applyTaskSummary(event.summary);
  if (event.type === "error") appendTaskLog(`[ERROR] ${event.message}`);
  if (event.type === "scheduler_state") {
    const pauseButton = document.getElementById("pauseTaskButton");
    setButtonLabel(pauseButton, event.state === "paused" ? "继续任务" : "暂停任务");
  }
  if (event.type === "config_saved") showConfigNotice(event.message, event.success);
  if (event.type === "config_loaded") {
    applySavedConfig(event.config);
    if (event.message) appendTaskLog(`[ERROR] ${event.message}`);
  }
  if (event.type === "device_refresh_started") {
    deviceRefreshPending = true;
    setRefreshButtonState(true);
    appendTaskLog("[INFO] 正在刷新设备状态");
  }
  if (event.type === "device_refresh_complete") {
    deviceRefreshPending = false;
    setRefreshButtonState(false);
    if (!event.success) appendTaskLog(`[ERROR] ${event.message}`);
  }
  if (event.type === "operation_accepted") {
    setTaskButtons(event.operation === "start" || event.operation === "stop", event.operation === "stop");
    const label = operationLabels[event.operation] || event.operation;
    appendTaskLog(`[INFO] 正在对${event.requestedCount ? `已选${event.requestedCount}` : `符合条件的${event.queuedCount || 0}`}台设备执行${label}`);
  }
  if (event.type === "operation_complete") {
    setTaskButtons(false, false);
    const label = operationLabels[event.operation] || event.operation;
    const lines = [];
    (event.deviceResults || []).filter((result) => result.skipped).forEach((result) => {
      const reason = result.reason || skippedReasonLabels[result.skipped_reason] || result.skipped_reason || "未知原因";
      lines.push(`[WARN] 设备${result.serial}未${label}：${reason}`);
      const recommendation = recommendedActionLabels[result.recommended_action];
      if (recommendation) lines.push(`[INFO] 建议操作：${recommendation}`);
    });
    const failed = Number(event.failedCount || 0) + Number(event.partialCount || 0) + Number(event.cancelledCount || 0);
    lines.push(`[${failed ? "ERROR" : "INFO"}] ${label}结果：成功${Number(event.successCount || 0)}台，跳过${Number(event.skippedCount || 0)}台，失败${failed}台`);
    appendTaskLogsBatch(lines);
  }
}

const deviceManagerActionLabels = {
  install_apk: "批量安装", start_app: "启动应用", stop_app: "停止应用", screenshot: "截图",
  wake: "亮屏", sleep: "熄屏", reboot: "重启设备",
};

function recordDeviceManagerLog(message) {
  deviceManagerState.recentLogs.unshift({ time: new Date().toLocaleTimeString("zh-CN", { hour12: false }), user: "admin", message });
  deviceManagerState.recentLogs = deviceManagerState.recentLogs.slice(0, 20);
}

function refreshTelemetryViews() {
  const rawDevicesBySerial = new Map(dashboardState.devices.map((device) => [String(device.serial), device]));
  deviceManagerState.devices = deviceManagerState.devices.map((device) => {
    const raw = rawDevicesBySerial.get(String(device.serial));
    return raw ? deviceTelemetry({ ...raw, previewUrl: mirrorPreviewUrl(raw.serial) }) : deviceTelemetry(device);
  });
  deviceManagerState.metrics.charging = deviceManagerState.devices.filter((device) => selection.isControllableDevice(device) && device.charging === true).length;
  dashboardState.projectionDevices = dashboardState.projectionDevices.map((device) => {
    const merged = deviceTelemetry(rawDevicesBySerial.get(String(device.serial)) || device);
    return { ...device, battery: merged.battery, charging: merged.charging };
  });
  pageDirty.home = true;
  pageDirty.device = true;
  if (activePage === "home") renderHomePage();
  else if (activePage === "device") renderDeviceManagerPage();
}

function handleDeviceManagerEvent(rawEvent) {
  let event;
  try { event = JSON.parse(rawEvent); } catch (_) { return; }
  if (event.type === "telemetry_result") {
    let failed = 0;
    (event.devices || []).forEach((row) => {
      const serial = String(row.serial || "");
      if (serial) deviceTelemetryBySerial.set(serial, row);
      if (row.error) {
        failed += 1;
        appendTaskLog(`[WARN] 设备${serial} telemetry 获取失败：${row.error}`);
      }
    });
    const total = (event.devices || []).length;
    deviceManagerState.system.status = failed === 0 ? "真实设备信息已更新" : (failed === total ? "真实设备信息更新失败" : `真实设备信息部分更新（${total - failed}/${total}）`);
    refreshTelemetryViews();
    return;
  }
  if (event.type === "apk_selected") {
    selectedApkValid = Boolean(event.valid);
    selectedApkName = event.fileName || "";
    setTextIfChanged(document.getElementById("apkFileName"), selectedApkName || event.message || "未选择文件");
    deviceManagerState.system.status = event.message || "APK 选择状态已更新";
    recordDeviceManagerLog(event.message || "APK 选择状态已更新");
    pageDirty.device = true;
    if (activePage === "device") renderDeviceManagerPage();
    return;
  }
  if (event.type === "batch_started") {
    deviceManagerBusyActions.add(event.action);
    const label = deviceManagerActionLabels[event.action] || event.action;
    deviceManagerState.system.status = `${label}进行中`;
    appendTaskLog(`[INFO] 正在对已选 ${event.requestedCount || 0} 台设备执行${label}`);
    renderDeviceDetails();
    renderDeviceFooter();
    return;
  }
  if (event.type === "batch_complete") {
    deviceManagerBusyActions.delete(event.action);
    const label = deviceManagerActionLabels[event.action] || event.action;
    const results = event.results || [];
    const successes = results.filter((result) => result.success).length;
    const message = `${label}完成：成功 ${successes} 台，失败 ${results.length - successes} 台`;
    deviceManagerState.system.status = message;
    recordDeviceManagerLog(message);
    results.filter((result) => !result.success).forEach((result) => appendTaskLog(`[ERROR] 设备${result.serial}${label}失败：${result.message || "未知错误"}`));
    results.filter((result) => result.success && result.path).forEach((result) => appendTaskLog(`[INFO] 设备${result.serial}截图已保存：电脑 ${result.path}；手机 ${result.phonePath || "--"}`));
    results.filter((result) => result.mediaScanWarning).forEach((result) => appendTaskLog(`[WARN] 设备${result.serial}${result.mediaScanWarning}`));
    appendTaskLog(`[${successes === results.length ? "INFO" : "ERROR"}] ${message}`);
    pageDirty.device = true;
    if (activePage === "device") renderDeviceManagerPage();
    return;
  }
  if (event.type === "device_manager_error") {
    if (event.action && event.terminal !== false) deviceManagerBusyActions.delete(event.action);
    deviceManagerState.system.status = event.message || "设备操作失败";
    recordDeviceManagerLog(deviceManagerState.system.status);
    appendTaskLog(`[ERROR] ${deviceManagerState.system.status}`);
    pageDirty.device = true;
    if (activePage === "device") renderDeviceManagerPage();
  }
}

function setupBackend() {
  if (typeof QWebChannel === "undefined" || !window.qt?.webChannelTransport) {
    appendTaskLog("[INFO] 本地 UI 未连接任务后端");
    return;
  }
  new QWebChannel(window.qt.webChannelTransport, (channel) => {
    backend = channel.objects.backend;
    mirrorBackend = channel.objects.mirrorBackend;
    deviceManagerBackend = channel.objects.deviceManagerBackend;
    mirrorBackend.mirrorStateChanged.connect(handleMirrorState);
    backend.taskEvent.connect(handleBackendEvent);
    deviceManagerBackend?.deviceManagerEvent.connect(handleDeviceManagerEvent);
    appendTaskLog("[INFO] 任务后端已连接");
    backend.loadConfig();
    backend.startDeviceDiscovery();
    requestDeviceTelemetry(false);
  });
}

function buttonText(button) {
  return getButtonLabel(button)
    .replace(/[▶Ⅱ■▣✤]/g, "")
    .trim()
    .split("\n")[0]
    .trim();
}

function setPage(page) {
  if (!pages[page]) return;
  Object.values(pages).forEach((p) => p.classList.remove("page-active"));
  pages[page].classList.add("page-active");
  document.getElementById("statusStrip").classList.toggle("device-status-hidden", page === "device");
  tabs.forEach((t) => {
    const selected = t.dataset.page === page;
    t.classList.toggle("active", selected);
    t.ariaSelected = String(selected);
  });
  navs.forEach((n) =>
    n.classList.toggle(
      "active",
      n.dataset.nav === "养号模块"
    )
  );
  const changed = activePage !== page;
  activePage = page;
  if (!changed && !pageDirty[page]) return;
  if (page === "home") renderHomePage();
  else if (page === "device") {
    renderDeviceManagerPage();
    requestDeviceTelemetry(false);
  }
  else {
    pageDirty.config = false;
    renderTargetHints();
  }
}

function statusClass(status) {
  if (status === "在线") return "green";
  if (status === "运行中") return "blue";
  if (["已暂停", "部分停止", "等待授权"].includes(status)) return "orange";
  if (["异常", "启动失败", "停止失败"].includes(status)) return "red";
  if (["离线", "已停止", "已取消"].includes(status)) return "muted";
  return "";
}

function statusBadgeClass(status) {
  const tone = statusClass(status);
  const variants = {
    green: "text-green-800 bg-green-100 border-green-200",
    blue: "text-blue-800 bg-blue-100 border-blue-200",
    orange: "text-yellow-800 bg-yellow-100 border-yellow-200",
    red: "text-red-800 bg-red-100 border-red-200",
    muted: "text-gray-500 bg-gray-100 border-gray-200",
  };
  return `status-badge inline-flex items-center gap-1.5 px-2.5 py-0.5 text-xs font-medium border rounded-full ${variants[tone] || variants.muted}`;
}

function renderStatus() {
  const s = dashboardState.status;
  setHtmlIfChanged(document.getElementById("statusStrip"), `
    <span>运行模式 <b class="inline-flex items-center px-2.5 py-0.5 text-xs font-medium text-blue-800 bg-blue-100 border border-blue-200 rounded-full">${s.mode}</b></span>
    <span>当前任务集 <b class="inline-flex items-center px-2.5 py-0.5 text-xs font-medium text-blue-800 bg-blue-100 border border-blue-200 rounded-full">${s.taskSet}</b></span>
    <span>总设备 <b class="text-blue-700">${s.total}</b></span>
    <span>在线 <b class="text-green-600">${s.online}</b></span>
    <span>运行中 <b class="text-blue-700">${s.running}</b></span>
    <span>异常 <b class="text-red-700">${s.abnormal}</b></span>`);
}

function renderOverview() {
  const o = dashboardState.overview;
  const ratio = (value) => o.total ? `${((Number(value || 0) / o.total) * 100).toFixed(1)}%` : "0%";
  const cards = [
    ["blue", "总设备数", o.total, "所有已注册设备"],
    ["green", "在线设备", o.online, `在线率 ${ratio(o.online)}`],
    ["blue", "运行中", o.running, `运行占比 ${ratio(o.running)}`],
    ["red", "异常设备", o.abnormal, `异常占比 ${ratio(o.abnormal)}`],
    ["orange", "等待人工", o.waitingManual, "需人工干预"],
    ["muted", "离线设备", o.offline, `离线占比 ${ratio(o.offline)}`],
  ];
  setHtmlIfChanged(document.getElementById("overviewGrid"), cards
    .map(([cls, label, value, note]) => `<div class="stat ${cls}"><span class="stat-icon" aria-hidden="true"></span><dl><dt>${label}</dt><dd>${value}</dd><dd>${note}</dd></dl></div>`)
    .join(""));
}

const deviceRowCache = new Map();
let lastDeviceRowOrder = "";
let emptyDeviceRow = null;

function createDeviceRow(serial) {
  const row = document.createElement("tr");
  row.className = "bg-white border-b border-gray-200 hover:bg-gray-50";
  const selectCell = document.createElement("td");
  selectCell.className = "device-select-col p-3";
  const checkbox = document.createElement("input");
  checkbox.type = "checkbox";
  checkbox.className = "w-4 h-4 text-blue-700 bg-gray-100 border-gray-300 rounded-sm focus:ring-blue-300";
  checkbox.dataset.homeDeviceId = serial;
  checkbox.ariaLabel = `选择设备 ${serial}`;
  selectCell.append(checkbox);
  row.append(selectCell);
  const cells = [selectCell];
  for (let index = 1; index < 8; index += 1) {
    const cell = document.createElement("td");
    cell.className = "px-3 py-2.5";
    row.append(cell);
    cells.push(cell);
  }

  const devicePrimary = document.createElement("b");
  const deviceSecondary = document.createElement("small");
  cells[1].className += " device-cell";
  cells[1].append(devicePrimary, deviceSecondary);

  const pageValue = document.createElement("span");
  pageValue.className = "page-value";
  pageValue.tabIndex = 0;
  const safeSerial = String(serial).replace(/[^a-zA-Z0-9_-]/g, "-");
  const tooltip = document.createElement("div");
  tooltip.id = `device-page-tooltip-${safeSerial}`;
  tooltip.className = "absolute z-10 invisible inline-block px-3 py-2 text-xs font-medium text-white bg-gray-900 rounded-lg shadow-sm opacity-0 tooltip";
  tooltip.role = "tooltip";
  const tooltipText = document.createElement("span");
  const tooltipArrow = document.createElement("span");
  tooltipArrow.className = "tooltip-arrow";
  tooltipArrow.dataset.popperArrow = "";
  tooltip.append(tooltipText, tooltipArrow);
  pageValue.dataset.tooltipTarget = tooltip.id;
  cells[2].append(pageValue, tooltip);

  const statusBadge = document.createElement("span");
  cells[3].append(statusBadge);

  const taskPrimary = document.createElement("b");
  const actionSecondary = document.createElement("small");
  cells[4].className += " task-action-cell";
  cells[4].append(taskPrimary, actionSecondary);

  const progressHead = document.createElement("div");
  progressHead.className = "progress-head";
  const progressLabel = document.createElement("span");
  const progressPercent = document.createElement("span");
  progressHead.append(progressLabel, progressPercent);
  const progressTrack = document.createElement("div");
  progressTrack.className = "progress-track w-full bg-gray-200 rounded-full h-1.5";
  progressTrack.role = "progressbar";
  progressTrack.ariaValueMin = "0";
  progressTrack.ariaValueMax = "100";
  const progressBar = document.createElement("div");
  progressBar.className = "bg-blue-700 h-1.5 rounded-full";
  progressTrack.append(progressBar);
  const progressNote = document.createElement("small");
  cells[5].className += " progress-cell";
  cells[5].append(progressHead, progressTrack, progressNote);

  return {
    node: row, checkbox, cells, signature: "", devicePrimary, deviceSecondary,
    pageValue, tooltipText, statusBadge, taskPrimary, actionSecondary,
    progressLabel, progressPercent, progressTrack, progressBar, progressNote,
    errorCell: cells[6], updateCell: cells[7],
  };
}

function renderDeviceTable() {
  const target = document.getElementById("deviceRows");
  const selectAll = document.getElementById("homeSelectAll");
  const currentSerials = new Set(dashboardState.devices.map((device) => String(device.serial)));
  [...deviceRowCache.entries()].forEach(([serial, cached]) => {
    if (currentSerials.has(serial)) return;
    cached.node.remove();
    deviceRowCache.delete(serial);
  });
  if (!dashboardState.devices.length) {
    if (!emptyDeviceRow) {
      emptyDeviceRow = document.createElement("tr");
      const cell = document.createElement("td");
      cell.className = "empty-row";
      cell.colSpan = 8;
      setTextIfChanged(cell, "暂无设备数据，等待连接调度器");
      emptyDeviceRow.append(cell);
    }
    if (target.firstElementChild !== emptyDeviceRow) target.replaceChildren(emptyDeviceRow);
    lastDeviceRowOrder = "";
    selectAll.checked = selectAll.indeterminate = false;
    selectAll.disabled = true;
    return;
  }
  const selectionState = typeof selection.getSelectionState === "function"
    ? selection.getSelectionState(dashboardState.devices, selectedDeviceIds)
    : { disabled: false, checked: false, indeterminate: false };
  selectAll.disabled = selectionState.disabled;
  selectAll.checked = selectionState.checked;
  selectAll.indeterminate = selectionState.indeterminate;
  dashboardState.devices.forEach((d) => {
    const serial = String(d.serial);
    let cached = deviceRowCache.get(serial);
    if (!cached) {
      cached = createDeviceRow(serial);
      deviceRowCache.set(serial, cached);
    }
    const controllable = selection.isControllableDevice(d);
    const session = progress?.sessionProgress?.(d) || null;
    const page = devicePageText(d);
    const task = d.currentTask || d.task || "--";
    const action = deviceActionText(d);
    const actionDetail = [action, dwellStatusText(d)].filter(Boolean).join(" · ");
    const rawPageDetail = [
      `显示：${page}`,
      d.rawPageType && `原始页面：${d.rawPageType}`,
      d.currentPage && `当前页面：${d.currentPage}`,
      d.pageFamily && `页面族：${d.pageFamily}`,
      d.interactionBlockReason && `阻塞原因：${d.interactionBlockReason}`,
      d.lastPolicyReason && `策略原因：${d.lastPolicyReason}`,
    ].filter(Boolean).join(" · ");
    const values = [
      d.id || d.serial,
      d.serial,
      page,
      rawPageDetail,
      d.status,
      task,
      actionDetail,
      session?.totalSeconds ?? "",
      session?.elapsedSeconds ?? "",
      session?.remainingSeconds ?? "",
      session?.percent ?? "",
      d.errors || 0,
      d.updatedAt || "--",
    ];
    const signature = values.map((value) => String(value ?? "")).join("\u001f");
    if (cached.signature !== signature) {
      const deviceId = d.id || d.serial;
      setTextIfChanged(cached.devicePrimary, deviceId);
      setTextIfChanged(cached.deviceSecondary, d.serial === deviceId ? "" : d.serial);
      setTextIfChanged(cached.pageValue, page);
      setTextIfChanged(cached.tooltipText, rawPageDetail || page);
      cached.pageValue.title = rawPageDetail || page;
      setTextIfChanged(cached.statusBadge, d.status);
      setClassIfChanged(cached.statusBadge, statusBadgeClass(d.status));
      setTextIfChanged(cached.taskPrimary, task);
      setTextIfChanged(cached.actionSecondary, actionDetail);
      cached.actionSecondary.title = actionDetail;
      setTextIfChanged(cached.errorCell, d.errors || 0);
      setClassIfChanged(cached.errorCell, `px-3 py-2.5 ${Number(d.errors) ? "text-red-700 font-medium" : "text-gray-500"}`);
      setTextIfChanged(cached.updateCell, d.updatedAt || "--");
      if (session) {
        setTextIfChanged(cached.progressLabel, `分配 ${progress.formatDuration(session.totalSeconds)}`);
        setTextIfChanged(cached.progressPercent, `${session.percent}%`);
        setTextIfChanged(cached.progressNote, `已 ${progress.formatDuration(session.elapsedSeconds)} · 余 ${progress.formatDuration(session.remainingSeconds)}`);
        cached.progressBar.style.width = `${session.percent}%`;
        cached.progressBar.hidden = false;
        cached.progressTrack.ariaValueNow = String(session.percent);
        cached.progressTrack.ariaValueText = `已完成 ${session.percent}%，剩余 ${progress.formatDuration(session.remainingSeconds)}`;
      } else {
        setTextIfChanged(cached.progressLabel, "未分配");
        setTextIfChanged(cached.progressPercent, "--");
        setTextIfChanged(cached.progressNote, "等待运行参数");
        cached.progressBar.style.width = "0%";
        cached.progressBar.hidden = true;
        cached.progressTrack.ariaValueNow = null;
        cached.progressTrack.ariaValueText = "进度数据不足";
      }
      cached.signature = signature;
    }
    cached.checkbox.disabled = !controllable;
    cached.checkbox.checked = controllable && selectedDeviceIds.has(serial);
  });
  const order = dashboardState.devices.map((device) => String(device.serial));
  const orderSignature = order.join("\u001f");
  if (orderSignature !== lastDeviceRowOrder) {
    const fragment = document.createDocumentFragment();
    order.forEach((serial) => fragment.append(deviceRowCache.get(serial).node));
    target.replaceChildren(fragment);
    lastDeviceRowOrder = orderSignature;
    globalThis.initTooltips?.();
  }
}

// The stable checkbox nodes retain the original selector contract:
// data-home-device-id="${escapeHtml(d.serial)}"

function setupDeviceTable() {
  document.getElementById("deviceRows").addEventListener("change", (event) => {
    const input = event.target.closest?.("[data-home-device-id]");
    if (!input) return;
    const serial = input.dataset.homeDeviceId;
    input.checked ? selectedDeviceIds.add(serial) : selectedDeviceIds.delete(serial);
    deviceManagerState.selectedIds = getSelectedTargetIds();
    renderDeviceTable();
    if (activePage === "device") renderDeviceManagerPage();
    else pageDirty.device = true;
    renderTargetHints();
  });
  document.getElementById("homeSelectAll").addEventListener("change", (event) => {
    dashboardState.devices.filter(selection.isControllableDevice).forEach((device) => {
      event.target.checked ? selectedDeviceIds.add(device.serial) : selectedDeviceIds.delete(device.serial);
    });
    deviceManagerState.selectedIds = getSelectedTargetIds();
    renderDeviceTable();
    if (activePage === "device") renderDeviceManagerPage();
    else pageDirty.device = true;
    renderTargetHints();
  });
}

function renderActionStats() {
  const total = dashboardState.actionStats.reduce((sum, item) => sum + item.value, 0);
  if (total === 0) {
    setHtmlIfChanged(document.getElementById("actionStats"), `
      <div class="donut donut-empty"><span>暂无<br><b>0</b></span></div>
      <div class="empty-card-text">暂无动作数据</div>`);
    return;
  }
  const actionColors = {
    blue: "#3b82f6", "blue-bg": "#3b82f6",
    green: "#10b981", "green-bg": "#10b981",
    orange: "#f59e0b", "orange-bg": "#f59e0b",
    purple: "#8b5cf6", "purple-bg": "#8b5cf6",
    yellow: "#eab308", red: "#ef4444", muted: "#94a3b8", "gray-bg": "#94a3b8",
  };
  let cursor = 0;
  const gradient = dashboardState.actionStats.map((item) => {
    const start = cursor;
    cursor += (item.value / total) * 100;
    return `${actionColors[item.className] || actionColors.muted} ${start.toFixed(2)}% ${cursor.toFixed(2)}%`;
  }).join(", ");
  setHtmlIfChanged(document.getElementById("actionStats"), `
    <div class="donut" style="--donut-gradient: conic-gradient(${gradient})"><span>总计<br><b>${total}</b></span></div>
    <div class="legend">
      ${dashboardState.actionStats
        .map((item) => {
          const percent = ((item.value / total) * 100).toFixed(1);
          return `<p><i class="dot ${item.className}"></i>${item.name} <b>${item.value}（${percent}%）</b></p>`;
        })
        .join("")}
    </div>`);
}

function renderLogs() {
  const output = document.getElementById("logOutput");
  const next = dashboardState.logs.join("\n");
  if (next === lastRenderedLogsText) return;
  output.textContent = next;
  lastRenderedLogsText = next;
  if (document.getElementById("autoScrollLogs").checked && taskLogFollowBottom) {
    output.scrollTop = output.scrollHeight;
  }
}

function renderRuntime() {
  const r = dashboardState.runtime;
  const items = [
    ["今日运行时长", r.todayDuration, "blue"],
    ["今日任务数", r.todayTasks, "orange"],
    ["今日异常数", r.todayAbnormal, "red"],
    ["今日完成任务", r.completed, "green"],
    ["设备平均在线率", r.onlineRate, "blue"],
    ["平均响应时间", r.avgResponse, "purple-text"],
  ];
  setHtmlIfChanged(document.getElementById("runtimeGrid"), items
    .map(([label, value, cls]) => `<div class="runtime-stat border border-gray-200 rounded-lg bg-white"><span>${label}</span><b class="${cls}">${value}</b></div>`)
    .join(""));
}

const projectionCardCache = new Map();
let lastProjectionOrder = "";
let projectionEmptyNode = null;

function createProjectionCard(id) {
  const node = document.createElement("div");
  node.className = "phone bg-white border border-gray-200 rounded-lg shadow-sm";
  node.dataset.deviceId = id;
  const head = document.createElement("div");
  head.className = "phone-head";
  const idNode = document.createElement("span");
  const statusNode = document.createElement("span");
  const waitingManualNode = document.createElement("span");
  waitingManualNode.className = "mirror-waiting-manual";
  waitingManualNode.textContent = "等待人工";
  waitingManualNode.hidden = true;
  const statusWrap = document.createElement("span");
  statusWrap.className = "mirror-status-group";
  statusWrap.append(statusNode, waitingManualNode);
  head.append(idNode, statusWrap);
  const screen = document.createElement("div");
  screen.className = "mock-phone";
  const image = document.createElement("img");
  image.hidden = true;
  image.style.width = "100%";
  image.style.height = "100%";
  image.style.objectFit = "contain";
  image.style.display = "block";
  setupMirrorImage(image, screen);
  const placeholder = document.createElement("span");
  setTextIfChanged(placeholder, "▮");
  screen.append(image, placeholder);
  const foot = document.createElement("div");
  foot.className = "phone-foot";
  const refs = [];
  for (let index = 0; index < 2; index += 1) {
    const row = document.createElement("p");
    const left = document.createElement(index === 0 ? "b" : "span");
    const right = document.createElement("span");
    row.append(left, right);
    foot.append(row);
    refs.push(left, right);
  }
  node.append(head, screen, foot);
  setTextIfChanged(idNode, id);
  return { node, screen, statusNode, waitingManualNode, refs, image, placeholder };
}

function renderProjectionDevices() {
  const target = document.getElementById("phones");
  const overview = dashboardState.overview;
  const tabCounts = {
    monitorAllCount: overview.total,
    monitorOnlineCount: overview.online,
    monitorRunningCount: overview.running,
    monitorAbnormalCount: overview.abnormal,
  };
  Object.entries(tabCounts).forEach(([id, count]) => {
    const node = document.getElementById(id);
    setTextIfChanged(node, count || 0);
  });
  const projectionDevices = dashboardState.projectionDevices.filter((device) => {
    const status = String(device.status || "");
    const matchesFilter = activeMonitorFilter === "all"
      || (activeMonitorFilter === "online" && (device.connectionState === "device" || ["在线", "运行中"].includes(status)))
      || (activeMonitorFilter === "running" && status === "运行中")
      || (activeMonitorFilter === "abnormal" && ["异常", "启动失败", "停止失败"].includes(status));
    if (!matchesFilter) return false;
    if (!monitorSearchQuery) return true;
    return [device.id, device.serial, device.status, device.current, device.detail, device.diagnostic]
      .join(" ").toLowerCase().includes(monitorSearchQuery);
  });
  if (!projectionDevices.length) {
    projectionCardCache.forEach((cached) => cached.node.remove());
    projectionCardCache.clear();
    lastProjectionOrder = "";
    if (!projectionEmptyNode) {
      projectionEmptyNode = document.createElement("div");
      projectionEmptyNode.className = "projection-empty";
      const title = document.createElement("b");
      const note = document.createElement("span");
      setTextIfChanged(title, "暂无匹配设备");
      setTextIfChanged(note, dashboardState.projectionDevices.length ? "请调整筛选条件或搜索词" : "后续接入开源投屏工具后显示实时画面");
      projectionEmptyNode.append(title, note);
    }
    if (target.firstElementChild !== projectionEmptyNode) target.replaceChildren(projectionEmptyNode);
    return;
  }
  const currentIds = new Set();
  projectionDevices.forEach((p) => {
    const id = String(p.id);
    const signature = [p.status, p.waitingManual, p.current, p.time, p.battery, p.taskState, p.sessionRemainingSeconds, p.previewUrl]
      .map((value) => String(value ?? ""))
      .join("\u001f");
    currentIds.add(id);
    let cached = projectionCardCache.get(id);
    if (!cached) {
      cached = createProjectionCard(id);
      projectionCardCache.set(id, cached);
    }
    const old = cached.node;
    if (old?.dataset.signature === signature) return;
    const displayStatus = mirrorDisplayStatus(p);
    setTextIfChanged(cached.statusNode, displayStatus);
    setClassIfChanged(cached.statusNode, statusBadgeClass(displayStatus));
    cached.waitingManualNode.hidden = !mirrorWaitingManual(p);
    cached.image.hidden = !p.previewUrl;
    cached.placeholder.hidden = Boolean(p.previewUrl);
    cached.image.dataset.previewUrl = p.previewUrl || "";
    cached.image.dataset.previewSerial = p.serial || p.id || "";
    cached.image.dataset.previewLabel = p.id || p.serial || "设备";
    if (p.previewUrl) {
      cached.image.src = p.previewUrl;
      cached.image.alt = `${p.id} 实时画面`;
    } else {
      cached.image.src = "data:,";
    }
    [`页面 ${p.current || "--"}`, `剩余 ${remainingTimeText(p)}`, `电量 ${batteryText(p)}`, `更新 ${formatSnapshotTimeBeijing(p.time)}`]
      .forEach((value, index) => setTextIfChanged(cached.refs[index], value));
    old.dataset.signature = signature;
  });
  [...projectionCardCache.entries()].forEach(([id, cached]) => {
    if (currentIds.has(id)) return;
    cached.node.remove();
    projectionCardCache.delete(id);
  });
  const order = projectionDevices.map((device) => String(device.id));
  const orderSignature = order.join("\u001f");
  if (orderSignature !== lastProjectionOrder) {
    const fragment = document.createDocumentFragment();
    order.forEach((id) => fragment.append(projectionCardCache.get(id).node));
    target.replaceChildren(fragment);
    lastProjectionOrder = orderSignature;
  }
}

function setupProjectionMonitor() {
  document.querySelectorAll("[data-monitor-filter]").forEach((button) => {
    button.addEventListener("click", () => {
      activeMonitorFilter = button.dataset.monitorFilter;
      document.querySelectorAll("[data-monitor-filter]").forEach((item) => {
        const selected = item === button;
        item.classList.toggle("active", selected);
        item.ariaSelected = String(selected);
      });
      renderProjectionDevices();
    });
  });
  document.getElementById("monitorSearch").addEventListener("input", (event) => {
    monitorSearchQuery = String(event.target.value || "").trim().toLowerCase();
    renderProjectionDevices();
  });
  document.getElementById("monitorRefreshButton").addEventListener("click", requestDeviceRefresh);
  document.getElementById("monitorVisibilityToggle").addEventListener("change", (event) => {
    const visible = Boolean(event.target.checked);
    const monitor = document.querySelector(".monitor");
    monitor?.classList.toggle("monitor-collapsed", !visible);
    monitor?.querySelectorAll(".monitor-tabs, .search, .phone-grid, .tip")
      .forEach((node) => { node.hidden = !visible; });
  });
}

function renderDashboard() {
  renderStatus();
  renderOverview();
  renderDeviceTable();
  renderActionStats();
  renderLogs();
  renderRuntime();
  renderProjectionDevices();
}

function renderHomePage() {
  renderDashboard();
  pageDirty.home = false;
}

tabs.forEach((tab) =>
  tab.addEventListener("click", () => {
    printClick(buttonText(tab));
    setPage(tab.dataset.page);
  })
);

navs.forEach((nav) =>
  nav.addEventListener("click", () => {
    printClick(nav.dataset.nav);
    if (nav.dataset.nav === "养号模块") setPage("home");
  })
);

document.querySelectorAll("[data-page-link]").forEach((link) =>
  link.addEventListener("click", () => setPage(link.dataset.pageLink))
);

document.querySelectorAll("button").forEach((btn) =>
  btn.addEventListener("click", () => {
    if (!btn.classList.contains("tab") && !btn.closest("#nav")) {
      printClick(buttonText(btn));
    }
  })
);

const USE_DEVICE_DEMO_DATA = false;
const emptyDeviceManagerState = {
  devices: [], groups: [], tags: [], selectedIds: [], tasks: [], recentLogs: [],
  metrics: { total: 0, online: 0, running: 0, installing: 0, charging: 0, abnormal: 0 },
  system: { status: "等待设备数据" },
};
const demoDeviceManagerState = { ...emptyDeviceManagerState };
const deviceManagerState = USE_DEVICE_DEMO_DATA ? demoDeviceManagerState : emptyDeviceManagerState;

function selectedDevices() {
  return deviceManagerState.devices.filter((device) => selectedDeviceIds.has(device.serial) && selection.isControllableDevice(device));
}

function renderDeviceMetrics() {
  const metrics = deviceManagerState.metrics;
  const items = [["blue", "设备总数", metrics.total], ["green", "在线设备", metrics.online], ["blue", "运行中", metrics.running], ["purple", "安装中", metrics.installing], ["orange", "充电中", metrics.charging], ["red", "异常设备", metrics.abnormal]];
  setHtmlIfChanged(document.getElementById("deviceMetrics"), items.map(([color, label, value]) => `<div class="device-metric bg-white border border-gray-200 rounded-lg shadow-sm"><i class="metric-icon ${color}"></i><div><small>${label}</small><strong>${value}</strong><small class="metric-unit">台</small></div></div>`).join(""));
}

function renderDeviceGroups() {
  const groups = deviceManagerState.groups.length ? deviceManagerState.groups : [{ name: "全部设备", count: deviceManagerState.metrics.total }, { name: "默认分组", count: 0 }];
  setHtmlIfChanged(document.getElementById("deviceGroups"), groups.map((group, index) => `<button class="${index === 0 ? "active text-blue-700 bg-blue-100" : "text-gray-600 hover:bg-gray-50"} flex items-center justify-between w-full p-2 text-sm font-medium rounded-lg" data-device-group="${escapeHtml(group.name)}"><span>${escapeHtml(group.name)}</span><b>${group.count || 0}</b></button>`).join(""));
}

function renderDeviceTags() {
  const target = document.getElementById("deviceTags");
  if (!deviceManagerState.tags.length) { setHtmlIfChanged(target, '<span class="empty-inline">暂无设备标签</span>'); return; }
  setHtmlIfChanged(target, deviceManagerState.tags.map((tag) => `<span class="inline-flex items-center px-2.5 py-0.5 text-xs font-medium text-blue-800 bg-blue-100 border border-blue-200 rounded-full">${escapeHtml(tag.name)}（${tag.count || 0}）</span>`).join(""));
}

function renderDeviceFilters() {
  const metrics = deviceManagerState.metrics;
  const filters = [["全部", metrics.total], ["在线", metrics.online], ["运行中", metrics.running], ["离线", deviceManagerState.devices.filter((device) => device.status === "离线").length], ["充电中", metrics.charging], ["已选中", deviceManagerState.selectedIds.length]];
  setHtmlIfChanged(document.getElementById("deviceFilters"), filters.map(([name, count], index) => `<button class="${index === 0 ? "active text-blue-700 bg-blue-100 border-blue-200" : "text-gray-600 bg-white border-gray-200 hover:bg-gray-50"} px-3 py-1.5 text-xs font-medium border rounded-full" data-device-filter="${name}">${name} ${count}</button>`).join(""));
}

const deviceCardCache = new Map();
let lastDeviceCardOrder = "";
let deviceCardsEmptyNode = null;

function createDeviceCard(serial) {
  const node = document.createElement("article");
  const head = document.createElement("label");
  head.className = "device-card-head";
  const checkbox = document.createElement("input");
  checkbox.type = "checkbox";
  checkbox.className = "w-4 h-4 text-blue-700 bg-gray-100 border-gray-300 rounded-sm focus:ring-blue-300";
  checkbox.dataset.deviceId = serial;
  checkbox.ariaLabel = `选择设备 ${serial}`;
  const idNode = document.createElement("span");
  const statusNode = document.createElement("span");
  const waitingManualNode = document.createElement("span");
  waitingManualNode.className = "mirror-waiting-manual";
  waitingManualNode.textContent = "等待人工";
  waitingManualNode.hidden = true;
  const statusWrap = document.createElement("span");
  statusWrap.className = "mirror-status-group";
  statusWrap.append(statusNode, waitingManualNode);
  head.append(checkbox, idNode, statusWrap);
  const screen = document.createElement("div");
  screen.className = "device-screen";
  const image = document.createElement("img");
  image.hidden = true;
  image.style.display = "block";
  image.style.width = "100%";
  image.style.height = "100%";
  image.style.objectFit = "contain";
  setupMirrorImage(image, screen);
  const placeholder = document.createElement("span");
  setTextIfChanged(placeholder, "等待实时画面");
  screen.append(image, placeholder);
  const info = document.createElement("div");
  info.className = "device-info";
  const refs = [];
  for (let index = 0; index < 2; index += 1) {
    const row = document.createElement("p");
    const left = document.createElement(index === 0 ? "b" : "span");
    const right = document.createElement("span");
    row.append(left, right);
    info.append(row);
    refs.push(left, right);
  }
  node.append(head, screen, info);
  return { node, screen, checkbox, idNode, statusNode, waitingManualNode, image, placeholder, refs, signature: "" };
}

function renderDeviceCards(filter = "") {
  const keyword = filter.trim().toLowerCase();
  const currentSerials = new Set(deviceManagerState.devices.map((device) => String(device.serial)));
  [...deviceCardCache.entries()].forEach(([serial, cached]) => {
    if (currentSerials.has(serial)) return;
    cached.node.remove();
    deviceCardCache.delete(serial);
  });
  deviceManagerState.devices.forEach((device) => {
    const serial = String(device.serial);
    let cached = deviceCardCache.get(serial);
    if (!cached) {
      cached = createDeviceCard(serial);
      deviceCardCache.set(serial, cached);
    }
    const controllable = selection.isControllableDevice(device);
    const signature = [
      device.id, device.status, mirrorWaitingManual(device), device.previewUrl, devicePageText(device),
      device.battery, device.taskState, device.sessionRemainingSeconds, device.updatedAt,
    ].map((value) => String(value ?? "")).join("\u001f");
    if (cached.signature !== signature) {
      setTextIfChanged(cached.idNode, device.id);
      const displayStatus = mirrorDisplayStatus(device);
      setTextIfChanged(cached.statusNode, displayStatus);
      setClassIfChanged(cached.statusNode, statusBadgeClass(displayStatus));
      cached.waitingManualNode.hidden = !mirrorWaitingManual(device);
      cached.image.hidden = !device.previewUrl;
      cached.placeholder.hidden = Boolean(device.previewUrl);
      cached.image.dataset.previewUrl = device.previewUrl || "";
      cached.image.dataset.previewSerial = device.serial || device.id || "";
      cached.image.dataset.previewLabel = device.id || device.serial || "设备";
      if (device.previewUrl) {
        cached.image.src = device.previewUrl;
        cached.image.alt = `${device.id} 实时画面`;
      } else {
        cached.image.src = "data:,";
      }
      [`页面 ${devicePageText(device)}`, `剩余 ${remainingTimeText(device)}`, `电量 ${batteryText(device)}`, `更新 ${formatSnapshotTimeBeijing(device.updatedAt)}`]
        .forEach((value, index) => setTextIfChanged(cached.refs[index], value));
      cached.signature = signature;
    }
    cached.checkbox.disabled = !controllable;
    cached.checkbox.checked = controllable && selectedDeviceIds.has(serial);
    setClassIfChanged(cached.node, `device-card bg-white border rounded-lg shadow-sm ${cached.checkbox.checked ? "selected border-blue-300 ring-2 ring-blue-100" : "border-gray-200"}`);
  });
  const devices = deviceManagerState.devices.filter((device) => [device.id, device.serial, device.ip].filter(Boolean).some((value) => String(value).toLowerCase().includes(keyword)));
  const target = document.getElementById("deviceCardGrid");
  if (!devices.length) {
    if (!deviceCardsEmptyNode) {
      deviceCardsEmptyNode = document.createElement("div");
      deviceCardsEmptyNode.className = "device-empty";
      const title = document.createElement("b");
      const note = document.createElement("span");
      setTextIfChanged(title, "暂无已连接设备");
      setTextIfChanged(note, "插入手机并接入设备数据后，将在这里显示实时投屏画面。");
      deviceCardsEmptyNode.append(title, note);
    }
    if (target.firstElementChild !== deviceCardsEmptyNode) target.replaceChildren(deviceCardsEmptyNode);
    return;
  }
  const order = devices.map((device) => String(device.serial));
  const orderSignature = order.join("\u001f");
  if (orderSignature !== lastDeviceCardOrder || target.firstElementChild !== deviceCardCache.get(order[0]).node) {
    const fragment = document.createDocumentFragment();
    order.forEach((serial) => fragment.append(deviceCardCache.get(serial).node));
    target.replaceChildren(fragment);
    lastDeviceCardOrder = orderSignature;
  }
}

function renderDeviceDetails() {
  const selected = selectedDevices();
  const target = document.getElementById("deviceDetail");
  setTextIfChanged(document.getElementById("selectedDeviceCount"), selected.length);
  document.querySelectorAll("[data-bulk-action]").forEach((button) => {
    const action = button.dataset.bulkAction;
    const supported = Object.hasOwn(deviceManagerActionLabels, action);
    button.disabled = !supported || selected.length === 0 || deviceManagerBusyActions.has(action) || (action === "install_apk" && !selectedApkValid);
  });
  if (!selected.length) {
    setHtmlIfChanged(target, '<div class="detail-heading"><b>选中设备详情</b></div><div class="detail-empty">尚未选择设备</div>');
    setTextIfChanged(document.getElementById("detailGroup"), "--");
    setTextIfChanged(document.getElementById("detailTags"), "--");
    setTextIfChanged(document.getElementById("detailNetwork"), "--");
    return;
  }
  if (selected.length === 1) {
    const device = selected[0]; const business = device.compactFeedBusinessSummary || {}; const safe = device.compactSafeGestureDiagnostics || {}; const perf = device.compactStage3PerformanceSummary || {}; const confirm = perf.postSwipeConfirmationLatencyStats || {};
    const gate = (value, count, threshold) => !Number(count) ? "无样本" : Number(value) <= threshold ? "合格" : "超标";
    const hierarchySource = perf.hierarchySource || "";
    const hierarchyGate = hierarchySource === "memory_cache" ? `内存缓存 · age ${Number(perf.cacheAgeMs || 0)}ms` : hierarchySource === "singleflight_join" ? `共享fresh请求 · ${Number(perf.hierarchyRpcMs || 0)}ms` : hierarchySource === "fresh_rpc" ? `${gate(perf.hierarchyRpcMaxMs, perf.hierarchyRpcCount, 650)} · 当前 ${Number(perf.hierarchyRpcMs || 0)}ms · max ${Number(perf.hierarchyRpcMaxMs || 0)}ms` : "无样本";
    const exceptional = Number(device.actionOnUnsafePageCount || 0) || Number(device.completionNoticeStaleCount || 0) || Number(device.completionNoticeDuplicateCount || 0) || Number(device.wakeupLostCount || 0) || Number((device.observationDiagnostics || {}).quick_timeout_count || 0);
    const rows = [
      ["动作", `${device.actionEnabled ? "运行" : "只读"} · ${workerActionText(device)}`], ["操作", String(device.actionOperationId || "--").slice(0, 16)], ["停留", `${Number(device.dwellElapsedSeconds || 0).toFixed(1)} / ${Number(device.dwellPlannedSeconds || 0).toFixed(1)}s`], ["滑动/确认", `${device.swipeAttemptCount || 0} / ${device.confirmationSuccessCount || 0}`],
      ["确认门禁", `${gate(device.postSwipeConfirmationLatencyMs, confirm.count, 900)} · ${device.postSwipeConfirmationLatencyMs || 0}ms`], ["Hierarchy RPC", hierarchyGate], ["观察异常", exceptional ? "异常" : "等待执行"],
      ["作者", business.author || "--"], ["文案", business.caption || "--"], ["音乐", business.music || "--"], ["互动数", JSON.stringify(business.counts || {})], ["身份", business.identity || device.currentVideoIdentitySignature || "--"], ["屏幕/置信度", `${(business.screen || []).join("×") || "--"} · ${business.confidence || 0}`], ["字段", `缺失 ${(business.missing || []).length} · 歧义 ${(business.ambiguous || []).length} · 越界 ${business.outOfScreenBounds || 0}`],
      ["安全计划", `${safe.swipePlanAvailable ? "可用" : "不可用"} · 验证 ${safe.validationResult ? "通过" : "未通过"} · 当前复用 ${safe.currentPlanReusable ? "允许" : "禁止"} · 证据 ${safe.evidenceSupported ? "可用" : "不足"} · 目标 ${safe.interactionTargetReliable ? "可靠" : "未确认"}`], ["安全区域", `${safe.safeAreaRatio || 0} · 禁区 ${safe.forbiddenZoneCount || 0}`], ["页面缓存", `hit ${perf.cacheHitCount || 0} · miss ${perf.cacheMissCount || 0} · invalid ${perf.cacheInvalidationCount || 0} · stale ${perf.staleCacheRejectCount || 0} · join ${perf.singleflightJoinCount || 0}`], ["缓存失效原因", perf.lastCacheInvalidationReason || "--"], ["最近手势", `${safe.style || "--"} ${JSON.stringify(safe.start || [])} → ${JSON.stringify(safe.end || [])} ${safe.durationMs || 0}ms`], ["原因", safe.reason || device.lastWorkerError || device.lastPolicyReason || "--"],
    ];
    setHtmlIfChanged(target, `<div class="detail-heading"><b>选中设备详情</b></div><div class="detail-stats">${rows.map(([label, value]) => `<span>${escapeHtml(label)}<b>${escapeHtml(value)}</b></span>`).join("")}</div>`);
    setTextIfChanged(document.getElementById("detailGroup"), device.group || "--");
    setTextIfChanged(document.getElementById("detailTags"), device.tags?.join("、") || "--");
    setTextIfChanged(document.getElementById("detailNetwork"), device.network || "--");
    return;
  }
  const online = selected.filter((device) => device.status === "在线").length;
  const running = selected.filter((device) => device.status === "运行中").length;
  const offline = selected.filter((device) => device.status === "离线").length;
  const batteryValues = selected.map((device) => Number.parseInt(device.battery, 10)).filter(Number.isFinite);
  const average = batteryValues.length ? `${Math.round(batteryValues.reduce((sum, value) => sum + value, 0) / batteryValues.length)}%` : "--";
  setHtmlIfChanged(target, `<div class="detail-heading"><b>选中设备详情</b><a>查看全部 ›</a></div><div class="detail-count"><strong>${selected.length}</strong> 台设备</div><div class="detail-empty">选择一台设备查看详细状态</div><div class="detail-stats"><span>在线<b>${online}</b></span><span>运行中<b>${running}</b></span><span>离线<b>${offline}</b></span><span>平均电量<b>${average}</b></span></div>`);
  setTextIfChanged(document.getElementById("detailGroup"), selected[0].group || "--");
  setTextIfChanged(document.getElementById("detailTags"), selected[0].tags?.join("、") || "--");
  setTextIfChanged(document.getElementById("detailNetwork"), selected[0].network || "--");
}

function renderDeviceTasks() {
  const target = document.getElementById("deviceTasks");
  setHtmlIfChanged(target, deviceManagerState.tasks.length ? deviceManagerState.tasks.map((task) => `<div class="queue-item"><b>${escapeHtml(task.name)}</b><span>${escapeHtml(task.status || "等待中")}</span><small>${escapeHtml(task.progress || "等待执行")}</small></div>`).join("") : '<div class="detail-empty">暂无设备任务</div>');
}

function renderDeviceRecentLogs() {
  const target = document.getElementById("deviceRecentLogs");
  setHtmlIfChanged(target, deviceManagerState.recentLogs.length ? deviceManagerState.recentLogs.map((log) => `<p>${escapeHtml(log.time || "--")}　${escapeHtml(log.user || "--")}　${escapeHtml(log.message || "")}</p>`).join("") : '<div class="detail-empty">暂无操作记录</div>');
}

function renderDeviceFooter() {
  setHtmlIfChanged(document.getElementById("deviceFooter"), `系统状态：<b class="green">● ${escapeHtml(deviceManagerState.system?.status || "等待设备数据")}</b><i>矩阵任务控制台</i>`);
}

function renderDeviceManager() {
  renderDeviceMetrics(); renderDeviceGroups(); renderDeviceTags(); renderDeviceFilters();
  renderDeviceCards(document.getElementById("deviceSearch").value); renderDeviceDetails(); renderDeviceTasks(); renderDeviceRecentLogs(); renderDeviceFooter();
}

function renderDeviceManagerPage() {
  renderDeviceManager();
  pageDirty.device = false;
}

function updateDeviceManagerState(nextState) {
  Object.assign(deviceManagerState, nextState);
  pageDirty.device = true;
  if (activePage === "device") renderDeviceManagerPage();
}

function setDeviceManagerView(view) {
  if (view !== "card" && view !== "list") return;
  deviceManagerView = view;
  document.getElementById("deviceCardGrid").classList.toggle("device-list-view", view === "list");
  [["deviceCardView", "card"], ["deviceListView", "list"]].forEach(([id, value]) => {
    const button = document.getElementById(id);
    const active = value === view;
    button.classList.toggle("active", active);
    button.ariaPressed = String(active);
  });
}

function requestDeviceManagerRefresh() {
  requestDeviceRefresh();
  requestDeviceTelemetry(true);
}

function executeDeviceManagerAction(action) {
  const targets = selectedDevices().map((device) => String(device.serial));
  if (!targets.length) return;
  if (deviceManagerBusyActions.has(action)) return;
  if (!deviceManagerBackend) {
    appendTaskLog("[ERROR] 设备管理后端未连接");
    return;
  }
  if (action === "install_apk" && !selectedApkValid) {
    appendTaskLog("[ERROR] 请先选择有效 APK");
    return;
  }
  deviceManagerBusyActions.add(action);
  renderDeviceDetails();
  deviceManagerBackend.executeBatch(action, targets);
}

function setupDeviceManager() {
  document.getElementById("deviceSearch").addEventListener("input", (event) => renderDeviceCards(event.target.value));
  document.getElementById("deviceCardGrid").addEventListener("change", (event) => {
    const input = event.target.closest?.("[data-device-id]");
    if (!input) return;
    input.checked ? selectedDeviceIds.add(input.dataset.deviceId) : selectedDeviceIds.delete(input.dataset.deviceId);
    deviceManagerState.selectedIds = getSelectedTargetIds();
    renderDeviceManagerPage();
    pageDirty.home = true;
    renderTargetHints();
  });
  document.getElementById("deviceGroups").addEventListener("click", (event) => {
    const group = event.target.closest?.("[data-device-group]");
    if (!group) return;
    document.querySelectorAll("[data-device-group]").forEach((item) => item.classList.toggle("active", item === group));
    printClick(group.dataset.deviceGroup);
  });
  document.getElementById("deviceFilters").addEventListener("click", (event) => {
    const button = event.target.closest?.("[data-device-filter]");
    if (button) printClick(button.dataset.deviceFilter);
  });
  document.getElementById("clearDeviceSelection").addEventListener("click", () => {
    selectedDeviceIds.clear();
    deviceManagerState.selectedIds = [];
    renderDeviceManagerPage();
    pageDirty.home = true;
    renderTargetHints();
  });
  document.getElementById("deviceCardView").addEventListener("click", () => setDeviceManagerView("card"));
  document.getElementById("deviceListView").addEventListener("click", () => setDeviceManagerView("list"));
  setDeviceManagerView(deviceManagerView);
  document.querySelectorAll("[data-bulk-action]").forEach((button) => button.addEventListener("click", () => {
    if (!button.disabled) executeDeviceManagerAction(button.dataset.bulkAction);
  }));
  document.getElementById("apkChoose").addEventListener("click", () => {
    if (!deviceManagerBackend) return appendTaskLog("[ERROR] 设备管理后端未连接");
    deviceManagerBackend.selectApkFile(() => {});
  });
  const dropZone = document.getElementById("apkDropZone");
  ["dragenter", "dragover"].forEach((eventName) => dropZone.addEventListener(eventName, (event) => { event.preventDefault(); dropZone.classList.add("dragover"); }));
  ["dragleave", "drop"].forEach((eventName) => dropZone.addEventListener(eventName, (event) => { event.preventDefault(); dropZone.classList.remove("dragover"); }));
  dropZone.addEventListener("drop", () => {
    setTextIfChanged(document.getElementById("apkFileName"), "请使用“选择 APK 文件”按钮");
    appendTaskLog("[INFO] 浏览器拖放不读取 APK；请使用系统文件选择器");
  });
  document.getElementById("deviceRefresh").addEventListener("click", requestDeviceManagerRefresh);
}

let activeManualPopover = null;
const textSourceKeyMap = {
  搜索关键词: "searchKeywords",
  评论内容: "commentContent",
  触发点赞关键词: "likeKeywords",
  排除词: "excludeWords",
  私信内容: "privateMessage",
  互动内容: "liveInteraction",
};
const textSourceState = {
  searchKeywords: { mode: null, fileName: "", manualText: "", fileContent: "" },
  commentContent: { mode: null, fileName: "", manualText: "", fileContent: "" },
  likeKeywords: { mode: null, fileName: "", manualText: "", fileContent: "" },
  excludeWords: { mode: null, fileName: "", manualText: "", fileContent: "" },
  privateMessage: { mode: null, fileName: "", manualText: "", fileContent: "" },
  liveInteraction: { mode: null, fileName: "", manualText: "", fileContent: "" },
};

function textSourceKey(control) {
  return textSourceKeyMap[control.dataset.manual || control.dataset.upload] || "";
}

function renderTextSourceStatus(wrap, key) {
  const selected = wrap.querySelector(".selected-file");
  const state = textSourceState[key];
  selected.replaceChildren();
  if (state.mode === "manual") {
    selected.textContent = "手动内容已设置";
    selected.title = "";
    return;
  }
  if (state.mode === "file" && state.fileName) {
    selected.append(`已选择：${state.fileName} `);
    const clear = document.createElement("span");
    clear.className = "clear-file";
    clear.textContent = "×";
    clear.title = "清空 TXT";
    clear.addEventListener("click", (event) => {
      event.stopPropagation();
      const input = wrap.querySelector('input[type="file"]');
      if (input) input.value = "";
      textSourceState[key] = { mode: null, fileName: "", manualText: "", fileContent: "" };
      renderTextSourceStatus(wrap, key);
      console.log("清空TXT selected:", key);
    });
    selected.append(clear);
    selected.title = state.fileName;
    return;
  }
  selected.textContent = "未选择文件";
  selected.title = "";
}

function closeManualPopover() {
  if (activeManualPopover) {
    activeManualPopover.remove();
    activeManualPopover = null;
  }
}

function openManualPopover(button) {
  closeManualPopover();
  const wrap = button.closest(".text-source-wrap");
  if (!wrap) return;
  const popover = document.createElement("div");
  popover.className = "manual-popover";
  popover.innerHTML = `
    <textarea placeholder="请输入内容，一行一条..."></textarea>
    <div class="manual-popover-actions">
      <button class="primary" type="button" data-manual-ok>确定</button>
      <button class="light" type="button" data-manual-cancel>取消</button>
    </div>`;
  wrap.appendChild(popover);
  activeManualPopover = popover;
  popover.querySelector("textarea").focus();
  popover.querySelector("[data-manual-ok]").addEventListener("click", (event) => {
    event.stopPropagation();
    const key = textSourceKey(button);
    const input = wrap.querySelector('input[type="file"]');
    if (input) input.value = "";
    textSourceState[key] = {
      mode: "manual",
      fileName: "",
      manualText: popover.querySelector("textarea").value,
      fileContent: "",
    };
    renderTextSourceStatus(wrap, key);
    console.log("手动设置确认 clicked:", key);
    closeManualPopover();
  });
  popover.querySelector("[data-manual-cancel]").addEventListener("click", (event) => {
    event.stopPropagation();
    closeManualPopover();
  });
}

function setupTextSourceFields() {
  document.querySelectorAll("[data-manual]").forEach((button) => {
    const wrap = button.closest(".text-source-wrap");
    renderTextSourceStatus(wrap, textSourceKey(button));
    button.addEventListener("click", (event) => {
      event.stopPropagation();
      openManualPopover(button);
    });
  });

  document.querySelectorAll("[data-upload]").forEach((button) => {
    button.addEventListener("click", (event) => {
      event.stopPropagation();
      const input = button.parentElement.querySelector('input[type="file"]');
      if (input) {
        input.value = "";
        input.click();
      }
    });
  });

  document.querySelectorAll('.text-source-field input[type="file"]').forEach((input) => {
    input.addEventListener("change", () => {
      const file = input.files && input.files[0];
      if (!file) return;
      if (!file.name.toLowerCase().endsWith(".txt")) {
        alert("仅支持 TXT 文件");
        input.value = "";
        return;
      }
      const wrap = input.closest(".text-source-wrap");
      const key = textSourceKey(wrap.querySelector("[data-upload]"));
      const reader = new FileReader();
      reader.onload = () => {
        textSourceState[key] = { mode: "file", fileName: file.name, manualText: "", fileContent: String(reader.result || "") };
        renderTextSourceStatus(wrap, key);
        console.log("上传TXT selected:", key, file.name);
      };
      reader.onerror = () => alert("TXT 文件读取失败");
      reader.readAsText(file, "UTF-8");
    });
  });

  document.addEventListener("click", (event) => {
    if (activeManualPopover && !activeManualPopover.contains(event.target)) {
      closeManualPopover();
    }
  });
}

const rangeConfigKeys = {
  "单次时长范围（分钟）": "runtime.duration_minutes", "启动延迟范围（秒）": "runtime.start_delay_seconds", "任务结束后冷却时间（分钟）": "runtime.cooldown_minutes", "快进概率（%）": "runtime.fast_forward_probability", "倍速播放概率（%）": "runtime.speed_probability",
  "单次停留时长（秒）": "feed.stay_seconds", "广告/中间页停留（毫秒）": "feed.interstitial_stay_ms", "真人误触（%）": "feed.misclick_probability", "点赞概率（%）": "feed.like_probability", "收藏概率（%）": "feed.favorite_probability", "关注概率（%）": "feed.follow_probability", "分享概率（%）": "feed.share_probability", "快速滑走率（%）": "feed.fast_skip_rate",
  "进入博主主页概率（%）": "profile.enter_probability", "主页下滑次数（次）": "profile.scroll_count", "搜索概率（%）": "search.probability", "搜索结果下滑次数（次）": "search.result_scroll_count",
  "打开评论区概率（%）": "comment.open_probability", "评论停留（秒）": "comment.stay_seconds", "下拉次数（次）": "comment.scroll_count", "下拉间隔（秒）": "comment.scroll_interval_seconds", "点赞评论概率（%）": "comment.like_probability", "发表评论概率（%）": "comment.publish_probability", "私信停留（秒）": "private_message.stay_seconds",
  "进入直播间概率（%）": "live.enter_probability", "进入直播间后停留（秒）": "live.stay_seconds", "聊天互动概率（%）": "live.chat_probability", "连续点击屏幕次数（次）": "live.tap_count", "点击小黄车概率（%）": "live.cart_probability", "小黄车下滑次数（次）": "live.cart_scroll_count",
};
const fieldConfigKeys = {
  "每设备独立启动": "runtime.per_device_start", "主页视频观看时长": "profile.watch_duration", "随机进入关注主页浏览": "profile.random_follow_page", "搜索视频观看时长": "search.watch_duration", "完成后返回首页推荐": "search.return_home", "关键词点赞开关": "comment.keyword_like_enabled", "私信功能启用": "private_message.enabled", "触发策略": "live.trigger_strategy", "随机互动动作": "live.random_action",
  "最大并发设备数": "system.max_concurrent_devices", "最大并发 ADB": "system.max_concurrent_adb", "最大并发任务": "system.max_concurrent_tasks", "最小冷启动 App 数量": "system.min_cold_start_apps", "分辨率": "system.resolution",
};

function ensureConfigKeys() {
  document.querySelectorAll(".field-row").forEach((row) => {
    const label = row.querySelector("span")?.textContent.trim();
    const rangeKey = rangeConfigKeys[label];
    const fieldKey = fieldConfigKeys[label];
    if (rangeKey) {
      row.querySelectorAll(".range-control input").forEach((input, index) => { input.dataset.configRange = rangeKey; input.dataset.configBound = index === 0 ? "min" : "max"; });
    } else if (fieldKey) {
      const control = row.querySelector("input, select");
      if (control) control.dataset.configKey = fieldKey;
    }
  });
  document.querySelectorAll(".panel-block").forEach((block) => {
    const title = block.querySelector("h3")?.textContent.trim();
    const keys = title === "模型配置" ? ["model.config_scheme", "model.selection", "model.version", "model.remark"] : ["system.max_concurrent_devices", "system.max_concurrent_adb", "system.max_concurrent_tasks", "system.min_cold_start_apps", "system.resolution", "system.config_scheme"];
    block.querySelectorAll("input, select").forEach((control, index) => { if (keys[index]) control.dataset.configKey = keys[index]; });
  });
}

function collectConfigPayload() {
  const fields = {}, ranges = {}, text_sources = {};
  document.querySelectorAll("[data-config-key]").forEach((control) => { fields[control.dataset.configKey] = control.type === "checkbox" ? control.checked : control.value; });
  document.querySelectorAll("[data-config-range]").forEach((control) => {
    const key = control.dataset.configRange;
    ranges[key] ||= {};
    ranges[key][control.dataset.configBound] = control.value;
  });
  Object.entries(textSourceState).forEach(([key, state]) => {
    text_sources[key] = state.mode === "file" ? { mode: "txt", filename: state.fileName, content: state.fileContent } : state.mode === "manual" ? { mode: "manual", filename: "", content: state.manualText } : { mode: "empty", filename: "", content: "" };
  });
  return { fields, ranges, text_sources };
}

function randomizeBusinessParameters(randomSource = Math.random) {
  if (typeof randomSource !== "function") randomSource = Math.random;
  const controlsByRange = new Map();
  document.querySelectorAll("[data-config-range]").forEach((control) => {
    const key = control.dataset.configRange;
    if (!key) return;
    if (!controlsByRange.has(key)) controlsByRange.set(key, []);
    controlsByRange.get(key).push(control);
  });
  controlsByRange.forEach((controls) => {
    if (controls.length !== 2) return;
    const values = controls.map((control) => {
      const low = Number(control.min), high = Number(control.max), step = Number(control.step);
      if (!Number.isFinite(low) || !Number.isFinite(high) || !Number.isFinite(step) || step <= 0 || low > high) return null;
      const slots = Math.floor((high - low) / step);
      const value = low + Math.floor(Math.min(Math.max(Number(randomSource()), 0), 1) * (slots + 1)) * step;
      const decimals = (String(control.step).split(".")[1] || "").length;
      return Math.min(high, Number(value.toFixed(decimals)));
    });
    if (values.some((value) => value === null || !Number.isFinite(value))) return;
    values.sort((left, right) => left - right);
    controls.forEach((control, index) => { control.value = String(values[index]); });
  });
  document.querySelectorAll('[data-config-key]').forEach((control) => {
    const key = control.dataset.configKey || "";
    if (control.type === "checkbox" && !key.startsWith("system.") && !key.startsWith("model.") && !key.startsWith("diagnostics.")) {
      control.checked = randomSource() >= .5;
    }
  });
  setPage("config");
}

function updateWaitingManualDiagnosticsDirectoryStatus() {
  const directory = document.getElementById("waitingManualDiagnosticsDirectory")?.value || "";
  const button = document.getElementById("waitingManualDiagnosticsDirectoryButton");
  if (!button) return;
    const updateTooltip = (value) => {
      const status = value || "目录无效";
      button.title = status;
      if (typeof button.setAttribute === "function") button.setAttribute("aria-label", status);
    };
  if (!directory) {
    updateTooltip("选择故障取证保存目录");
    return;
  }
  if (backend?.diagnosticDirectoryStatus) {
    backend.diagnosticDirectoryStatus(directory, updateTooltip);
  } else {
    updateTooltip("故障取证目录已设置");
  }
}

function chooseWaitingManualDiagnosticsDirectory(disableOnCancel = false) {
  const toggle = document.getElementById("waitingManualDiagnosticsToggle");
  const directoryControl = document.getElementById("waitingManualDiagnosticsDirectory");
  if (!backend?.selectDiagnosticDirectory) {
    if (disableOnCancel && toggle) toggle.checked = false;
    return appendTaskLog("[ERROR] 任务后端未连接，无法选择故障取证目录");
  }
  // backend.selectDiagnosticDirectory() uses the QWebChannel callback form below.
  backend.selectDiagnosticDirectory((directory) => {
    const selected = String(directory || "");
    if (!selected) {
      if (disableOnCancel && toggle) toggle.checked = false;
      updateWaitingManualDiagnosticsDirectoryStatus();
      requestSaveConfig();
      return;
    }
    directoryControl.value = selected;
    if (toggle) toggle.checked = true;
    updateWaitingManualDiagnosticsDirectoryStatus();
    requestSaveConfig();
  });
}

function setupWaitingManualDiagnostics() {
  const toggle = document.getElementById("waitingManualDiagnosticsToggle");
  const directory = document.getElementById("waitingManualDiagnosticsDirectory");
  const button = document.getElementById("waitingManualDiagnosticsDirectoryButton");
  if (!toggle || !directory || !button) return;
  toggle.addEventListener("change", () => {
    if (toggle.checked && !directory.value) {
      chooseWaitingManualDiagnosticsDirectory(true);
      return;
    }
    updateWaitingManualDiagnosticsDirectoryStatus();
    requestSaveConfig();
  });
  button.addEventListener("click", () => chooseWaitingManualDiagnosticsDirectory(false));
  updateWaitingManualDiagnosticsDirectoryStatus();
}
function applySavedConfig(config) {
  const params = config?.ui_parameters;
  if (!params) return;
  Object.entries(params.fields || {}).forEach(([key, value]) => document.querySelectorAll(`[data-config-key="${key}"]`).forEach((control) => { if (control.type === "checkbox") control.checked = Boolean(value); else control.value = value; }));
  Object.entries(params.ranges || {}).forEach(([key, value]) => document.querySelectorAll(`[data-config-range="${key}"]`).forEach((control) => { control.value = value[control.dataset.configBound] ?? control.value; }));
  updateWaitingManualDiagnosticsDirectoryStatus();
  Object.entries(params.text_sources || {}).forEach(([key, value]) => {
    if (!textSourceState[key]) return;
    textSourceState[key] = { mode: value.mode === "txt" ? "file" : value.mode === "manual" ? "manual" : null, fileName: value.filename || "", manualText: value.mode === "manual" ? value.content || "" : "", fileContent: value.mode === "txt" ? value.content || "" : "" };
    const button = document.querySelector(`[data-manual="${Object.keys(textSourceKeyMap).find((label) => textSourceKeyMap[label] === key)}"]`);
    if (button) renderTextSourceStatus(button.closest(".text-source-wrap"), key);
  });
}

function showConfigNotice(message, success) {
  const buttons = ["saveConfigButton", "homeSaveConfigButton"]
    .map((id) => document.getElementById(id)).filter(Boolean);
  if (!buttons.length) return;
  const original = "保存配置";
  buttons.forEach((button) => setButtonLabel(button, success ? "配置已保存" : "保存失败"));
  appendTaskLog(`[${success ? "INFO" : "ERROR"}] ${message}`);
  setTimeout(() => { buttons.forEach((button) => setButtonLabel(button, original)); }, 1600);
}

function updateLocalClock() {
  const clock = document.getElementById("localClock");
  if (!clock) return;
  setTextIfChanged(clock, `本地时间：${new Date().toLocaleString("zh-CN", { hour12: false })}`);
}

function applyFlowbiteSecondaryPageClasses() {
  document.querySelectorAll("#page-device button.action, #page-config button.action").forEach((button) => {
    const common = ["inline-flex", "items-center", "justify-center", "font-medium", "rounded-lg", "text-xs", "px-3", "py-2", "focus:ring-4"];
    let variant;
    if (button.classList.contains("primary")) {
      variant = ["text-white", "bg-blue-700", "hover:bg-blue-800", "focus:ring-blue-300"];
    } else if (button.classList.contains("purple")) {
      variant = ["text-white", "bg-purple-700", "hover:bg-purple-800", "focus:ring-purple-300"];
    } else if (button.classList.contains("quiet-btn") || button.classList.contains("mini-primary-btn")) {
      variant = ["text-blue-700", "bg-transparent", "hover:bg-blue-100", "focus:ring-blue-200"];
    } else {
      variant = ["text-gray-900", "bg-white", "border", "border-gray-200", "hover:bg-gray-50", "focus:ring-gray-200"];
    }
    button.classList.add(...common, ...variant);
  });
  document.querySelectorAll("#page-device input:not([type='checkbox']):not([type='file']), #page-config input:not([type='checkbox']):not([type='file']), #page-device select, #page-config select, #page-config textarea")
    .forEach((control) => control.classList.add("block", "w-full", "p-2.5", "text-sm", "text-gray-900", "bg-gray-50", "border", "border-gray-300", "rounded-lg", "focus:ring-blue-500", "focus:border-blue-500"));
}

applyFlowbiteSecondaryPageClasses();
setupTextSourceFields();
ensureConfigKeys();
setupDeviceTable();
setupDeviceManager();
setupTaskLogTools();
setupProjectionMonitor();
setupWaitingManualDiagnostics();
renderHomePage();
renderTargetHints();
updateLocalClock();
setupBackend();

function requestStartTask() {
  if (!backend) return appendTaskLog("[ERROR] 任务后端未连接");
  const targets = getSelectedTargetIds();
  setTaskButtons(true, false);
  backend.saveConfigAndStart(JSON.stringify(collectConfigPayload()), targets);
}

function requestPauseTask() {
  if (!backend) return appendTaskLog("[ERROR] 任务后端未连接");
  const targets = getSelectedTargetIds();
  targets.length ? backend.pauseSelectedDevices(targets) : backend.pauseTask();
}

function requestResumeTask() {
  if (!backend) return appendTaskLog("[ERROR] 任务后端未连接");
  const targets = getSelectedTargetIds();
  targets.length ? backend.resumeSelectedDevices(targets) : backend.resumeTask();
}

function requestStopTask() {
  if (!backend) return appendTaskLog("[ERROR] 任务后端未连接");
  const targets = getSelectedTargetIds();
  setTaskButtons(true, true);
  targets.length ? backend.stopSelectedDevices(targets) : backend.stopTask();
}

function requestSaveConfig() {
  if (!backend) return showConfigNotice("任务后端未连接", false);
  backend.saveConfig(JSON.stringify(collectConfigPayload()));
}

document.getElementById("startTaskButton").addEventListener("click", requestStartTask);
document.getElementById("configStartTaskButton").addEventListener("click", requestStartTask);
document.getElementById("randomizeParametersButton").addEventListener("click", randomizeBusinessParameters);
document.getElementById("configRandomizeParametersButton").addEventListener("click", randomizeBusinessParameters);
document.getElementById("stopTaskButton").addEventListener("click", requestStopTask);

document.getElementById("forceRefreshDevicesButton").addEventListener("click", requestDeviceRefresh);

document.getElementById("pauseTaskButton").addEventListener("click", () => {
  if (getButtonLabel(document.getElementById("pauseTaskButton")) === "继续任务") requestResumeTask();
  else requestPauseTask();
});

document.getElementById("saveConfigButton").addEventListener("click", requestSaveConfig);
document.getElementById("homeSaveConfigButton").addEventListener("click", requestSaveConfig);
