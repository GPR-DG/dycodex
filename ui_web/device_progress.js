(function (root, factory) {
  const api = factory();
  if (typeof module === "object" && module.exports) {
    module.exports = api;
  } else {
    root.DeviceProgress = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : this, function () {
  const ACTIVE_TASK_STATES = new Set([
    "running",
    "paused",
    "waiting_manual",
    "stopping",
  ]);

  function sessionProgress(device) {
    const snapshot = device || {};
    const state = String(snapshot.taskState || "").trim().toLowerCase();
    if (!ACTIVE_TASK_STATES.has(state)) return null;

    const sampled = snapshot.sampledParameterSummary || {};
    const runtimeMinutes = Number(sampled["runtime.duration_minutes"]);
    if (!Number.isFinite(runtimeMinutes) || runtimeMinutes <= 0) return null;

    const totalSeconds = Math.round(runtimeMinutes * 60);
    const reportedRemaining = Number(snapshot.sessionRemainingSeconds);
    if (!Number.isFinite(reportedRemaining)) return null;
    const remainingSeconds = Math.max(0, Math.min(totalSeconds, Math.round(reportedRemaining)));
    const elapsedSeconds = totalSeconds - remainingSeconds;

    return {
      totalSeconds,
      elapsedSeconds,
      remainingSeconds,
      percent: Math.round((elapsedSeconds / totalSeconds) * 100),
    };
  }

  function formatDuration(seconds) {
    const value = Math.max(0, Math.round(Number(seconds) || 0));
    if (value < 60) return `${value} 秒`;
    const minutes = Math.round(value / 60);
    if (minutes < 60) return `${minutes} 分钟`;
    const hours = Math.floor(minutes / 60);
    const restMinutes = minutes % 60;
    return restMinutes ? `${hours} 小时 ${restMinutes} 分钟` : `${hours} 小时`;
  }

  return { sessionProgress, formatDuration };
});
