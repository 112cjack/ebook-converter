/* 书渡 · state：引擎状态、任务列表加载与轮询 */
window.Shudu = window.Shudu || {};
(function (S) {
  "use strict";

  // ── 状态加载与轮询 ──

  function engineReady() {
    return !!(S.state.engine && S.state.engine.installed);
  }

  // 引导弹窗一次性记忆：用户点过「完成/关闭」即写入 localStorage，之后不再自动弹
  // （设置里的「重新检测引擎」会清除记忆，保证换引擎场景仍能看到引导）
  function guideDismissed() {
    try { return localStorage.getItem("guide_done") === "1"; } catch (e) { return false; }
  }
  function markGuideDismissed() {
    try { localStorage.setItem("guide_done", "1"); } catch (e) { /* 隐私模式等 */ }
  }
  function clearGuideDismissed() {
    try { localStorage.removeItem("guide_done"); } catch (e) { /* 忽略 */ }
  }

  function loadStatus() {
    return S.api("/api/status").then(function (body) {
      S.state.engine = body.engine;
      S.state.outputFormats = body.output_formats || [];
      S.state.inputExtensions = body.input_extensions || [];
      S.state.settings = body.settings || {};
      S.state.frozen = !!body.frozen;
      S.state.ocrAvailable = !!(body.ocr && body.ocr.available);
      if (typeof S.renderOcrButtons === "function") S.renderOcrButtons();
      S.renderEngineBadge();
      S.renderFormatButtons();
      S.renderAcceptHint();
      S.renderOutdirHint();
      if (S.state.engine && !S.state.engine.installing) {
        if (S.state.engine.installed) {
          if (S.state.engine.version && !S.state._announcedEngine) {
            S.toast("Calibre 已就绪 · " + S.state.engine.version, "ok");
            S.state._announcedEngine = true;
          }
        } else if (!S.state.guideShown && !S.guideDismissed()) {
          S.state.guideShown = true;
          S.$("x-guidedlg").showModal();
        }
      }
    }).catch(function (err) {
      // 状态获取失败时置回"检测中"，不留过期画面（避免与轮询侧显示矛盾）
      S.state.engine = null;
      S.state._announcedEngine = false;
      S.renderEngineBadge();
      throw err;
    });
  }

  function refreshTasks() {
    return S.api("/api/tasks").then(function (body) {
      S.state.uploads = body.uploads || [];
      S.state.tasks = body.tasks || [];
      // 引擎状态随轮询持续同步：保证胶囊/引导条/提示行三者永远一致
      if (body.engine) {
        S.state.engine = body.engine;
        S.renderEngineBadge();
      }
      var busy = S.state.tasks.some(function (t) {
        return t.status === "queued" || t.status === "converting";
      });
      if (S.state.wasBusy && !busy) onAllSettled();
      S.state.wasBusy = busy;
      // 数据未变化时跳过整表重绘：避免每 3 秒轮询弄丢键盘焦点（多格式行内按钮较多）
      var sig = JSON.stringify([S.state.uploads, S.state.tasks]);
      if (sig !== S.state._listSig) {
        S.state._listSig = sig;
        S.renderList();
      }
      if (typeof S.renderOcrButtons === "function") S.renderOcrButtons();
      if (typeof S.refreshUsbIfDue === "function") S.refreshUsbIfDue();
      schedulePoll(busy ? 1000 : 3000);
    }).catch(function () {
      schedulePoll(3000);  // 服务未就绪或瞬时错误，稍后重试
    });
  }

  function schedulePoll(delay) {
    if (S.state.timer) clearTimeout(S.state.timer);
    S.state.timer = setTimeout(refreshTasks, delay);
  }

  function onAllSettled() {
    // 多格式：按「每本书每个目标格式的最新一次尝试」统计，外加独立任务（USB / 监听 / OCR）
    var latest = [];
    S.state.uploads.forEach(function (u) {
      if (u.removed) return;
      var seen = {};
      S.state.tasks.forEach(function (t) {
        if (t.upload_id === u.id && t.format_out) { seen[t.format_out] = t; }
      });
      Object.keys(seen).forEach(function (f) { latest.push(seen[f]); });
    });
    S.state.tasks.forEach(function (t) {
      if (!t.upload_id) latest.push(t);
    });
    var done = latest.filter(function (t) { return t.status === "done"; }).length;
    var failed = latest.filter(function (t) { return t.status === "failed"; }).length;
    var msg;
    if (done && failed) msg = "转换完成：成功 " + done + " 个，失败 " + failed + " 个（可只重试失败格式）";
    else if (failed) msg = "转换结束：" + failed + " 个格式失败，可在行内重试";
    else msg = "全部转换完成，共 " + done + " 个任务";
    S.toast(msg, failed ? "warn" : "ok");
    S.announce(msg);
    notifyDesktop(msg);
  }

  function notifyDesktop(msg) {
    // 页面在前台时 toast 足够；仅在后台标签页用系统通知提醒
    if (!("Notification" in window) || document.hasFocus()) return;
    if (Notification.permission === "granted") {
      try { new Notification("书渡", { body: msg }); } catch (e) { /* 部分环境不支持 */ }
    }
  }

  // ── 对外导出 ──
  S.engineReady = engineReady;
  S.guideDismissed = guideDismissed;
  S.markGuideDismissed = markGuideDismissed;
  S.clearGuideDismissed = clearGuideDismissed;
  S.loadStatus = loadStatus;
  S.refreshTasks = refreshTasks;
  S.schedulePoll = schedulePoll;
})(window.Shudu);
