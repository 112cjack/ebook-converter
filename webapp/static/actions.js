/* 书渡 · actions：上传/转换（多格式）/移除/重试/取消等动作、对话框与事件绑定
   多格式约定：开始转换按 S.planTasks() 逐书提交，未转换格式用 formats 数组；
   「开始转换」只提交尚未尝试过的格式；失败/取消/重做由行内按钮按 task.id 单独重交。 */
window.Shudu = window.Shudu || {};
(function (S) {
  "use strict";

  // ── 动作 ──

  function uploadWithProgress(form, onProgress) {
    return new Promise(function (resolve, reject) {
      var xhr = new XMLHttpRequest();
      xhr.open("POST", "/api/upload");
      xhr.upload.onprogress = function (e) {
        if (e.lengthComputable && onProgress) onProgress(Math.round(e.loaded * 100 / e.total));
      };
      xhr.onload = function () {
        S.showConnBanner(false);
        var body = {};
        try { body = JSON.parse(xhr.responseText); } catch (e) { /* 非 JSON 响应 */ }
        if (xhr.status >= 200 && xhr.status < 300) {
          resolve(body);
        } else {
          var err = new Error(body.error || ("请求失败（" + xhr.status + "）"));
          err.status = xhr.status;
          err.body = body;
          reject(err);
        }
      };
      xhr.onerror = function () {
        S.showConnBanner(true);
        var err = new Error(S.CONN_MSG);
        err.network = true;
        reject(err);
      };
      xhr.send(form);
    });
  }

  function addFiles(fileList) {
    if (!fileList || !fileList.length) return;
    if (S.state.uploading) return;
    var form = new FormData();
    var count = 0;
    Array.prototype.forEach.call(fileList, function (f) {
      form.append("files", f, f.name);
      count++;
    });
    S.state.uploading = true;
    var progressEl = S.$("x-uploading");
    progressEl.hidden = false;
    progressEl.textContent = "正在上传… 0%";
    S.renderList();
    uploadWithProgress(form, function (pct) {
      progressEl.textContent = "正在上传… " + pct + "%";
    }).then(function (body) {
      if (body.uploads.length) {
        S.announce("已添加 " + body.uploads.length + " 个文件");
        S.toast("已添加 " + body.uploads.length + " 个文件", "ok");
      }
      (body.rejected || []).forEach(function (r) {
        S.toast("已跳过 " + r.name + "：" + r.reason, "warn");
      });
      return S.refreshTasks();
    }).catch(function (err) {
      if (!err.network) S.toast(err.message, "warn");
    }).finally(function () {
      S.state.uploading = false;
      progressEl.hidden = true;
      progressEl.textContent = "正在上传…";
      S.$("x-file").value = "";
      S.renderList();
      // renderList 重建了 DOM：立即重挂 PDF 组的 OCR 按钮，避免等下一轮轮询
      if (typeof renderOcrButtons === "function") renderOcrButtons();
    });
  }

  // 开始转换：对每本书提交「已选但尚未尝试过」的目标格式数组。
  // 单选时传 format（兼容旧后端），多选传 formats 数组。
  function startConvert() {
    var picked = S.selectedFormats();
    if (!picked.length) { S.toast("请至少选择 1 种输出格式", "warn"); return; }
    if (!S.engineReady()) { S.toast("未检测到转换引擎，请先安装或指定 Calibre", "warn"); return; }
    var plan = S.planTasks();
    if (!plan.total) {
      S.toast("已选格式均已转换过；可换格式，或对单个结果点「重新转换」", "warn");
      return;
    }
    var base = { preset: S.state.preset || "default" };
    var outDir = S.state.outputDir || S.state.lastOutputDir;
    if (outDir) base.output_dir = outDir;
    // 逐书并行提交（每本书一个请求，其 formats 为该书待转换格式）
    var jobs = plan.perUpload.map(function (item) {
      var body = JSON.parse(JSON.stringify(base));
      body.upload_ids = [item.upload.id];
      if (item.formats.length === 1) body.format = item.formats[0];
      else body.formats = item.formats;
      return S.api("/api/convert", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
    });
    Promise.allSettled ? Promise.allSettled(jobs) : Promise.all(jobs.map(function (p) {
      return p.then(function (v) { return { status: "fulfilled", value: v }; },
        function (e) { return { status: "rejected", reason: e }; });
    })).then(function (results) {
      var okCount = 0, errs = [];
      results.forEach(function (r) {
        if (r.status === "fulfilled") okCount += (r.value.tasks || []).length;
        else if (r.reason) errs.push(r.reason);
      });
      if (okCount) {
        S.announce("开始转换，已创建 " + okCount + " 个任务");
        S.state.wasBusy = true;
        if ("Notification" in window && Notification.permission === "default") {
          try { Notification.requestPermission(); } catch (e) { /* 忽略 */ }
        }
      }
      errs.forEach(function (err) {
        if (!err.network) S.toast(err.message, "warn");
        if (err.body && err.body.engine && err.body.engine.installed === false) {
          S.renderEngineBadge();
          S.$("x-guidedlg").showModal();
        }
      });
      return S.refreshTasks();
    }).catch(function (err) {
      if (!err.network) S.toast(err.message, "warn");
      S.refreshTasks();
    });
  }

  // 重试 / 重新转换：只重交该任务对应的「上传 + 目标格式」，其他格式不受影响。
  // 从任务本身读取 preset / overwrite / output_dir 原参数保留（多格式方案约定）。
  function retryTask(uploadId, format, overwrite, task) {
    if (!uploadId) { S.toast("该任务没有可重试的上传来源", "warn"); return; }
    var body = { format: format, upload_ids: [uploadId] };
    if (overwrite) body.overwrite = true;
    if (task) {
      if (task.preset) body.preset = task.preset;
      if (task.overwrite) body.overwrite = true;
      if (task.output_dir) body.output_dir = task.output_dir;
    }
    S.api("/api/convert", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    }).then(function () {
      S.toast(overwrite ? "已重新开始转换 " + S.fmtLabel(format) + "（将覆盖旧输出）"
        : "已重新提交 " + S.fmtLabel(format), "ok");
      S.state.wasBusy = true;
      return S.refreshTasks();
    }).catch(function (err) { if (!err.network) S.toast(err.message, "warn"); });
  }

  // ── OCR 转 EPUB（V1.6）──

  function submitOcr(upload) {
    // 首次点击提示模型下载（方案 §6：首次使用引导，每次会话一次）
    if (!S.state.ocrHintShown) {
      S.state.ocrHintShown = true;
      S.toast("首次使用需下载约 100MB 识别模型，耗时视网络而定", "warn");
    }
    var body = { paths: [upload.stored_path] };
    var outDir = S.state.outputDir || S.state.lastOutputDir;
    if (outDir) body.output_dir = outDir;
    S.api("/api/ocr", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    }).then(function () {
      S.announce("开始 OCR 识别：" + upload.name);
      S.toast("已开始 OCR 识别（逐页进行，耗时较长，可随时取消）", "ok");
      S.state.wasBusy = true;
      return S.refreshTasks();
    }).catch(function (err) {
      if (!err.network) S.toast(err.message, "warn");
      S.refreshTasks();
    });
  }

  // 保留旧挂载点（renderOcrButtons 由 state.js 的刷新流程调用）
  function mountOcrButtons(root) {
    var scope = root || document;
    Array.prototype.forEach.call(scope.querySelectorAll("[data-ocr-upload]"), function (btn) {
      if (btn.dataset.ocrBound) return;
      btn.dataset.ocrBound = "1";
      btn.addEventListener("click", function () {
        var uploadId = btn.getAttribute("data-ocr-upload");
        var upload = S.state.uploads.find(function (u) { return u.id === uploadId; });
        if (!upload) return;
        if (!S.state.ocrAvailable) {
          S.toast("OCR 组件不可用：需要源码版并安装 PaddleOCR", "warn");
          return;
        }
        submitOcr(upload);
      });
    });
  }

  function cancelTask(taskId) {
    S.api("/api/cancel", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ task_id: taskId }),
    }).then(function () {
      S.toast("已请求取消该任务", "ok");
      return S.refreshTasks();
    }).catch(function (err) { if (!err.network) S.toast(err.message, "warn"); });
  }

  function removeUploads(ids) {
    S.api("/api/remove", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ upload_ids: ids }),
    }).then(function (body) {
      if (body.busy && body.busy.length) S.toast("转换中的文件暂不能移除", "warn");
      return S.refreshTasks();
    }).catch(function (err) { if (!err.network) S.toast(err.message, "warn"); });
  }

  function clearList() {
    S.api("/api/remove", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: "{}",
    }).then(function () {
      S.announce("列表已清空");
      return S.refreshTasks();
    }).catch(function (err) { if (!err.network) S.toast(err.message, "warn"); });
  }

  function openFolder(path) {
    if (!path) { S.toast("暂无可打开的输出目录", "warn"); return; }
    S.api("/api/open-folder", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ path: path }),
    }).catch(function (err) { if (!err.network) S.toast(err.message, "warn"); });
  }

  // ── 对话框 ──

  function openSettings() {
    var watchReady = S.api("/api/watch").then(function (w) {
      S.state.watch = w;
      S.renderWatchRules(w.rules || []);
      S.scheduleWatchPoll();
      return w;
    }).catch(function (err) {
      if (!err.network) S.toast(err.message, "warn");
    });
    S.api("/api/settings").then(function (body) {
      S.$("x-outdir").value = body.output_dir || "";
      S.$("x-calpath").value = body.engine_path || "";
      S.$("x-limit").value = body.upload_limit_mb || 200;
      // 仅打包版（exe）显示桌面快捷方式入口；脚本版用 start.bat
      S.$("x-mkshortcut").hidden = !S.state.frozen;
      return watchReady;
    }).then(function () {
      if (typeof S.renderUsbPanel === "function") S.renderUsbPanel();
      S.$("x-setdlg").showModal();
    }).catch(function (err) { if (!err.network) S.toast(err.message, "warn"); });
  }

  function saveSettings() {
    var usbSave = (typeof S.saveUsbFromSettings === "function") ? S.saveUsbFromSettings() : null;
    S.api("/api/settings", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        output_dir: S.$("x-outdir").value.trim(),
        engine_path: S.$("x-calpath").value.trim(),
        upload_limit_mb: parseInt(S.$("x-limit").value, 10),
      }),
    }).then(function () {
      return S.saveWatchFromSettings().catch(function (err) {
        if (!err.network) S.toast(err.message, "warn");
      });
    }).then(function () {
      return usbSave ? usbSave.catch(function (err) {
        if (!err.network) S.toast(err.message, "warn");
        return null;
      }) : null;
    }).then(function () {
      S.toast("设置已保存", "ok");
      S.state.engine = null;  // 引擎路径可能变化，重新检测
      S.$("x-setdlg").close();
    }).catch(function (err) {
      if (!err.network) S.toast(err.message, "warn");
    });
  }

  function openHistory() {
    var bodyEl = S.$("x-histbody");
    bodyEl.textContent = "";
    var rows = S.state.tasks.slice().reverse();
    if (!rows.length) {
      bodyEl.appendChild(S.el("div", "x-hempty", "本次运行还没有转换记录。"));
    }
    rows.forEach(function (t) {
      var row = S.el("div", "x-hrow");
      row.appendChild(S.el("span", "x-htime", fmtTime(t.finished_at || t.created_at)));
      row.appendChild(S.el("span", "x-hname", t.name));
      row.appendChild(S.el("span", "x-meta", S.fmtLabel(t.format_in) + " → " + S.fmtLabel(t.format_out)));
      var note = t.status === "done" ? "完成"
        : t.status === "failed" ? (t.error || "失败")
        : (t.message || t.status_label);
      row.appendChild(S.el("span",
        t.status === "done" ? "x-hst-ok" : t.status === "failed" ? "x-hst-bad" : "x-hst-skip",
        note));
      bodyEl.appendChild(row);
    });
    S.$("x-histdlg").showModal();
  }

  function fmtTime(ts) {
    if (!ts) return "—";
    var d = new Date(ts * 1000);
    var pad = function (x) { return (x < 10 ? "0" : "") + x; };
    return pad(d.getHours()) + ":" + pad(d.getMinutes());
  }

  // 兼容入口：PDF 上传组头处挂一个「OCR 转 EPUB」按钮（多格式分组后，组头不再有单行操作区，
  // 这里把按钮挂到组头的 x-gsum 里，按 upload 维度而不是行维度）
  function renderOcrButtons() {
    if (!S.state.ocrAvailable) return;
    var groups = document.querySelectorAll("#x-list > .x-group");
    Array.prototype.forEach.call(groups, function (group) {
      var uploadId = group.getAttribute("data-upload-id");
      if (!uploadId) return;
      var upload = S.state.uploads.find(function (u) { return u.id === uploadId; });
      if (!upload || upload.format !== "pdf" || upload.removed) return;
      var existing = group.querySelector("[data-ocr-upload]");
      var busy = S.state.tasks.some(function (t) {
        return t.upload_id === uploadId && S.isBusyStatus(t.status);
      });
      if (busy) { if (existing) existing.remove(); return; }
      if (existing) { existing.hidden = false; return; }
      var acts = group.querySelector(".x-grouphead .x-acts");
      if (!acts) return;
      var btn = S.el("button", "x-mini", "OCR 转 EPUB");
      btn.type = "button";
      btn.setAttribute("data-ocr-upload", upload.id);
      btn.title = "识别扫描页文字并生成 EPUB（逐页进行，耗时较长）";
      btn.addEventListener("click", function () {
        var current = S.state.uploads.find(function (u) { return u.id === uploadId; });
        if (!current) return;
        if (!S.state.ocrAvailable) {
          S.toast("OCR 组件不可用：需要源码版并安装 PaddleOCR", "warn");
          return;
        }
        submitOcr(current);
      });
      var rm = acts.querySelector(".x-icobtn");
      if (rm) acts.insertBefore(btn, rm); else acts.appendChild(btn);
    });
  }

  // ── 事件绑定 ──

  S.$("x-file").addEventListener("change", function (e) {
    addFiles(e.target.files);
  });
  var drop = S.$("x-drop");
  ["dragenter", "dragover"].forEach(function (ev) {
    drop.addEventListener(ev, function (e) {
      e.preventDefault();
      drop.classList.add("is-over");
    });
  });
  drop.addEventListener("dragleave", function (e) {
    if (!drop.contains(e.relatedTarget)) drop.classList.remove("is-over");
  });
  drop.addEventListener("drop", function (e) {
    e.preventDefault();
    drop.classList.remove("is-over");
    var hasDir = false;
    if (e.dataTransfer && e.dataTransfer.items) {
      for (var i = 0; i < e.dataTransfer.items.length; i++) {
        var entry = e.dataTransfer.items[i].webkitGetAsEntry &&
                    e.dataTransfer.items[i].webkitGetAsEntry();
        if (entry && entry.isDirectory) { hasDir = true; break; }
      }
    }
    if (hasDir) {
      S.toast("暂不支持拖入整个文件夹，请打开文件夹后选择里面的文件，或使用监听功能", "warn");
      return;
    }
    if (e.dataTransfer && e.dataTransfer.files.length) addFiles(e.dataTransfer.files);
  });

  S.$("x-go").addEventListener("click", startConvert);
  S.$("x-clear").addEventListener("click", clearList);
  S.$("x-openout").addEventListener("click", function () { openFolder(S.state.outputDir || S.state.lastOutputDir); });
  S.$("x-browsebtn").addEventListener("click", function () { S.openBrowse("output"); });
  S.$("x-watchaddrule").addEventListener("click", function () {
    S.$("x-watchrules").appendChild(S.watchRuleRow("", S.state.outputFormats[0] || "epub", false));
  });
  S.$("x-watchtoggle").addEventListener("click", function () {
    S.state.watchOpen = !S.state.watchOpen;
    if (S.state.watch) S.renderWatch(S.state.watch);
  });
  S.$("x-browseup").addEventListener("click", S.browseUp);
  S.$("x-browseclose").addEventListener("click", function () { S.$("x-browsedlg").close(); });
  S.$("x-browsecancel").addEventListener("click", function () { S.$("x-browsedlg").close(); });
  S.$("x-browseok").addEventListener("click", S.chooseBrowse);

  S.$("x-setbtn").addEventListener("click", openSettings);
  S.$("x-setclose").addEventListener("click", function () { S.$("x-setdlg").close(); });
  S.$("x-setcancel").addEventListener("click", function () { S.$("x-setdlg").close(); });
  S.$("x-setsave").addEventListener("click", saveSettings);
  S.$("x-mkshortcut").addEventListener("click", function () {
    S.api("/api/create-shortcut", { method: "POST" }).then(function () {
      S.toast("已在桌面创建快捷方式", "ok");
    }).catch(function (err) { if (!err.network) S.toast(err.message, "warn"); });
  });

  S.$("x-histbtn").addEventListener("click", openHistory);
  S.$("x-histclose").addEventListener("click", function () { S.$("x-histdlg").close(); });
  S.$("x-histok").addEventListener("click", function () { S.$("x-histdlg").close(); });
  S.$("x-histcsv").addEventListener("click", function () {
    var link = document.createElement("a");
    link.href = "/api/history.csv";
    link.download = "";
    document.body.appendChild(link);
    link.click();
    document.body.removeChild(link);
  });
  S.$("x-preset").addEventListener("change", function (e) {
    S.state.preset = e.target.value || "default";
  });

  // ── 对外导出 ──
  S.openSettings = openSettings;
  S.openFolder = openFolder;
  S.retryTask = retryTask;
  S.cancelTask = cancelTask;
  S.removeUploads = removeUploads;
  S.submitOcr = submitOcr;
  S.renderOcrButtons = renderOcrButtons;
  S.mountOcrButtons = mountOcrButtons;
})(window.Shudu);
