/* 书渡 · render：引擎胶囊、格式多选按钮、按源文件分组的任务列表、输出目录提示
   多格式约定：一个源文件可同时转换多个目标格式；列表按「源文件」分组，组内按 format_out
   展示该格式的最新一次尝试。所有操作绑定 task.id，不再用 latestTaskOf(uploadId) 单条覆盖。
   独立任务（OCR / 文件夹监听 / USB 设备）没有 upload_id：OCR 任务按源路径挂回对应上传组，
   其余按任务单独成组展示。 */
window.Shudu = window.Shudu || {};
(function (S) {
  "use strict";

  // ── 渲染：引擎胶囊 / 引导条 ──

  function renderEngineBadge() {
    var badge = S.$("x-cal");
    var text = S.$("x-caltext");
    var guide = S.$("x-guide");
    badge.classList.remove("is-bad", "is-busy");
    if (!S.state.engine) {
      text.textContent = "正在检测 Calibre…";
      badge.classList.add("is-busy");
      guide.hidden = true;
      return;
    }
    if (S.state.engine.installed) {
      text.textContent = "Calibre 已就绪";
      badge.title = S.state.engine.path || "";
      guide.hidden = true;
    } else {
      text.textContent = "Calibre 未检测到";
      badge.classList.add("is-bad");
      badge.title = "未检测到转换引擎，点击下方按钮查看安装引导";
      guide.hidden = false;
    }
  }

  // ── 选中的输出格式（多选，去重保序）──

  function selectedFormats() {
    var out = S.uniq(S.state.to || []).filter(function (f) {
      return S.state.outputFormats.indexOf(f) >= 0;
    });
    S.state.to = out;
    return out;
  }

  // ── 渲染：格式多选按钮与支持说明 ──

  function renderFormatButtons() {
    var seg = S.$("x-seg");
    seg.textContent = "";
    var ordered = S.COMMON_OUTPUTS.filter(function (f) {
      return S.state.outputFormats.indexOf(f) >= 0;
    }).concat(S.state.outputFormats.filter(function (f) {
      return S.COMMON_OUTPUTS.indexOf(f) < 0;
    }));
    var picked = selectedFormats();
    ordered.forEach(function (fmt) {
      var b = S.el("button", "x-segbtn", S.fmtLabel(fmt));
      b.type = "button";
      b.setAttribute("data-to", fmt);
      b.setAttribute("aria-pressed", picked.indexOf(fmt) >= 0 ? "true" : "false");
      b.addEventListener("click", function () { toggleFormat(fmt); });
      seg.appendChild(b);
    });
    updateAction();
  }

  function toggleFormat(fmt) {
    if (S.state.uploading) return;
    var cur = selectedFormats().slice();
    var at = cur.indexOf(fmt);
    if (at >= 0) cur.splice(at, 1); else cur.push(fmt);
    S.state.to = cur;
    Array.prototype.forEach.call(document.querySelectorAll(".x-segbtn"), function (x) {
      x.setAttribute("aria-pressed", cur.indexOf(x.getAttribute("data-to")) >= 0 ? "true" : "false");
    });
    updateAction();
  }

  function renderAcceptHint() {
    var names = S.COMMON_INPUTS.map(function (f) { return "." + f; });
    S.$("x-file").setAttribute("accept", S.state.inputExtensions.join(",") || names.join(","));
    S.$("x-fmts").textContent = "支持 " + S.COMMON_INPUTS.map(S.fmtLabel).join(" · ") +
      " 等（以 Calibre 支持情况为准）";
  }

  // ── 任务数据模型 ──

  // 同一源文件、同一目标格式只保留最后一次尝试（按 tasks 顺序，后来的覆盖先前的）
  function latestPerFormat(uploadId, tasks) {
    var map = {}, order = [];
    (tasks || S.state.tasks).forEach(function (t) {
      if (t.upload_id !== uploadId) return;
      var fmt = t.format_out || "";
      if (!Object.prototype.hasOwnProperty.call(map, fmt)) order.push(fmt);
      map[fmt] = t;
    });
    return order.map(function (f) { return map[f]; });
  }

  // 保留旧接口名：返回该上传最近一条任务（仅兼容外部调用，列表不再用它）
  function latestTaskOf(uploadId) {
    var found = null;
    S.state.tasks.forEach(function (t) {
      if (t.upload_id === uploadId) found = t;
    });
    return found;
  }

  function taskById(taskId) {
    for (var i = 0; i < S.state.tasks.length; i++) {
      if (S.state.tasks[i].id === taskId) return S.state.tasks[i];
    }
    return null;
  }

  // 状态 → 过滤分类：queued/converting→run，done→done，failed→fail，其余→none
  function taskStatusClass(task) {
    if (!task) return "none";
    if (S.isBusyStatus(task.status)) return "run";
    if (task.status === "done") return "done";
    if (task.status === "failed") return "fail";
    return "none";
  }

  // 一组任务（一个源文件的所有格式 + 经源路径挂回的 OCR 任务）聚合后的组状态
  function groupStatusClass(items) {
    if (!items.length) return "none";
    var anyRun = false, anyFail = false, anyDone = false;
    items.forEach(function (t) {
      var c = taskStatusClass(t);
      if (c === "run") anyRun = true;
      else if (c === "fail") anyFail = true;
      else if (c === "done") anyDone = true;
    });
    if (anyRun) return "run";
    if (anyFail) return "fail";
    if (anyDone) return "done";
    return "none";
  }

  function isSoloTask(task) {
    return !task.upload_id;
  }

  // OCR 任务（upload_id 为空、kind=ocr）按源路径挂回对应上传
  function ocrTasksFor(upload) {
    return S.state.tasks.filter(function (t) {
      return t.kind === "ocr" && !t.upload_id && upload.stored_path &&
        String(t.src_path || "").toLowerCase() === String(upload.stored_path).toLowerCase();
    }).slice(-2);  // 同一 PDF 最多保留最近两次 OCR 结果展示
  }

  // 独立任务（监听 / USB 转换）：没有 upload_id 且不是 OCR
  function soloTasks() {
    return S.state.tasks.filter(function (t) {
      return !t.upload_id && t.kind !== "ocr";
    });
  }

  // 全部展示分组：上传组（含挂回的 OCR 行）+ 独立任务
  function allGroups() {
    var groups = S.state.uploads.filter(function (u) { return !u.removed; }).map(function (u) {
      var items = latestPerFormat(u.id).concat(ocrTasksFor(u));
      return { kind: "upload", upload: u, items: items, st: groupStatusClass(items) };
    });
    soloTasks().forEach(function (t) {
      groups.push({ kind: "solo", task: t, items: [t], st: taskStatusClass(t) });
    });
    return groups;
  }

  // ── 统计过滤 chips（按组计数）──

  var curFilter = "all";

  function updateStats() {
    var counts = { run: 0, done: 0, fail: 0 };
    allGroups().forEach(function (g) {
      if (g.st !== "none" && counts[g.st] != null) counts[g.st]++;
    });
    Array.prototype.forEach.call(document.querySelectorAll(".x-stat"), function (b) {
      var f = b.getAttribute("data-f");
      var num = counts[f];
      var label = b.getAttribute("data-label") || b.firstChild.textContent;
      b.setAttribute("data-label", label);
      var bold = b.querySelector("b");
      if (bold) bold.textContent = num ? String(num) : "";
    });
    applyFilter(curFilter);
  }

  function applyFilter(f) {
    curFilter = f;
    var cards = document.querySelectorAll("#x-list > .x-group");
    var shown = 0, total = cards.length;
    Array.prototype.forEach.call(cards, function (c) {
      var hit = f === "all" || (c.getAttribute("data-st") || "none") === f;
      c.hidden = !hit;
      if (hit) shown++;
    });
    // 过滤后无可显示组 → 给出明确说明；列表本身为空 → 显示空态引导
    var realEmpty = !S.state.uploads.some(function (u) { return !u.removed; }) && !soloTasks().length;
    var empty = S.$("x-empty");
    if (empty) {
      if (realEmpty) {
        empty.hidden = false;
        empty.removeAttribute("data-filtered");
        empty.textContent = "还没有文件。从左侧拖拽导入，或点「选择文件」开始。";
      } else if (!shown) {
        empty.hidden = false;
        empty.setAttribute("data-filtered", "1");
        empty.textContent = "没有符合筛选条件的任务。";
      } else {
        empty.hidden = true;
        empty.removeAttribute("data-filtered");
      }
    }
  }

  function initStatButtons() {
    Array.prototype.forEach.call(document.querySelectorAll(".x-stat"), function (b) {
      b.addEventListener("click", function () {
        Array.prototype.forEach.call(document.querySelectorAll(".x-stat"), function (x) {
          x.setAttribute("aria-pressed", x === b ? "true" : "false");
        });
        applyFilter(b.getAttribute("data-f") || "all");
      });
    });
  }

  // ── 列表渲染：按源文件分组 ──

  function renderList() {
    var list = S.$("x-list");
    list.textContent = "";
    allGroups().forEach(function (g) {
      list.appendChild(g.kind === "upload" ? renderGroup(g) : renderSoloGroup(g.task));
    });

    var n = S.state.uploads.filter(function (u) { return !u.removed; }).length;
    var solo = soloTasks().length;
    S.$("x-count").textContent = n ? "（" + n + (solo ? " 本 + " + solo + " 独立任务" : "") + "）" : (solo ? "（" + solo + " 独立任务）" : "");
    S.$("x-clear").disabled = !n || S.state.uploading;
    updateStats();
    updateAction();
    updateOverall();
  }

  function renderGroup(g) {
    var upload = g.upload, items = g.items;
    var group = S.el("section", "x-group");
    group.dataset.st = g.st;
    group.dataset.uploadId = upload.id;
    group.setAttribute("aria-label", upload.name);
    if (items.some(function (t) { return t.status === "converting"; })) group.classList.add("is-running");
    if (g.st === "fail") group.classList.add("is-fail");

    // 组头：书脊 + 文件信息 + 目标格式 + 汇总 + 移除
    var head = S.el("div", "x-row x-grouphead");
    var spine = S.el("span", "x-spine");
    spine.style.background = S.SPINE[S.fmtLabel(upload.format)] || S.SPINE.TXT;
    spine.setAttribute("aria-hidden", "true");
    head.appendChild(spine);

    var file = S.el("div", "x-file");
    var nameRow = S.el("div", "x-name");
    nameRow.textContent = upload.name;
    if (upload.scanned_pdf) {
      var flag = S.el("span", "x-flagwarn", "扫描版");
      flag.title = "疑似扫描版 PDF（无文字层），转成文本格式可能内容缺失";
      nameRow.appendChild(flag);
    }
    if (upload.truncated) {
      var trunc = S.el("span", "x-flagwarn", "文件名过长已截断");
      trunc.title = "原文件名超出系统路径长度限制，已自动截断";
      nameRow.appendChild(trunc);
    }
    file.appendChild(nameRow);
    file.appendChild(S.el("div", "x-meta", S.sizeFmt(upload.size) + " · " + S.fmtLabel(upload.format)));
    head.appendChild(file);

    var convertItems = items.filter(function (t) { return t.kind !== "ocr"; });
    var ocrItems = items.filter(function (t) { return t.kind === "ocr"; });
    var pair = S.el("div", "x-pair");
    pair.appendChild(S.el("span", "x-chip", S.fmtLabel(upload.format)));
    pair.appendChild(S.icon("arrow-right"));
    var targets = convertItems.length ? convertItems.map(function (t) { return S.fmtLabel(t.format_out); })
      : selectedFormats().map(S.fmtLabel);
    var targetText = targets.length ? targets.join(" · ")
      : (ocrItems.length ? "OCR · " + S.fmtLabel(ocrItems[ocrItems.length - 1].format_out) : "未选格式");
    pair.appendChild(S.el("span", "x-chip" + (targets.length || ocrItems.length ? " x-chip-to" : ""), targetText));
    head.appendChild(pair);

    // 组级汇总状态（占第 4 列，保持 5 列显式 grid）
    var summary = S.el("div", "x-status x-gsum");
    var running = items.filter(function (t) { return S.isBusyStatus(t.status); }).length;
    var done = items.filter(function (t) { return t.status === "done"; }).length;
    var failed = items.filter(function (t) { return t.status === "failed"; }).length;
    var parts = [];
    if (running) parts.push("进行中 " + running);
    if (done) parts.push("完成 " + done);
    if (failed) parts.push("失败 " + failed);
    summary.appendChild(S.el("span", "x-badge" + (running ? " is-run" : ""),
      parts.length ? parts.join(" · ") : "等待"));
    head.appendChild(summary);

    var headActs = S.el("div", "x-acts");
    var busy = items.some(function (t) { return S.isBusyStatus(t.status); });
    if (!busy) {
      var rm = S.el("button", "x-icobtn");
      rm.type = "button";
      rm.setAttribute("aria-label", "移除 " + upload.name);
      rm.appendChild(S.icon("x"));
      rm.addEventListener("click", function () { S.removeUploads([upload.id]); });
      headActs.appendChild(rm);
    }
    head.appendChild(headActs);
    group.appendChild(head);

    // 组内：每个目标格式一行（最新一次尝试；含挂回的 OCR 任务）
    if (items.length) {
      var body = S.el("div", "x-gbody");
      items.forEach(function (task) {
        body.appendChild(task.kind === "ocr" ? renderOcrRow(task) : renderFormatRow(upload, task));
      });
      group.appendChild(body);
    }
    return group;
  }

  // 组内单格式行：目标格式徽章 + 状态 + 操作（全部绑定 task.id）
  function renderFormatRow(upload, task) {
    var row = S.el("div", "x-frow");
    row.dataset.taskId = task.id;
    row.dataset.format = task.format_out || "";
    row.dataset.st = taskStatusClass(task);
    if (task.status === "converting") row.classList.add("is-running");
    if (task.status === "failed") row.classList.add("is-fail");

    var left = S.el("div", "x-fleft");
    left.appendChild(S.el("span", "x-chip x-chip-to", task.format_out ? S.fmtLabel(task.format_out) : "…"));
    if (task.source === "usb") {
      var usbTag = S.el("span", "x-usbtag", "USB");
      usbTag.title = "USB 设备自动转换" + (task.device_id ? "：" + task.device_id : "");
      left.appendChild(usbTag);
    }
    row.appendChild(left);
    row.appendChild(renderStatus(upload, task));
    row.appendChild(renderActs(upload, task));
    return row;
  }

  function renderOcrRow(task) {
    var row = S.el("div", "x-frow x-frow-ocr");
    row.dataset.taskId = task.id;
    row.dataset.format = task.format_out || "epub";
    row.dataset.st = taskStatusClass(task);
    if (task.status === "converting") row.classList.add("is-running");
    if (task.status === "failed") row.classList.add("is-fail");
    var left = S.el("div", "x-fleft");
    var tag = S.el("span", "x-ocrtag", "OCR");
    tag.title = "OCR 识别扫描版 PDF 生成 EPUB";
    left.appendChild(tag);
    left.appendChild(S.el("span", "x-chip", "EPUB"));
    row.appendChild(left);
    row.appendChild(renderStatus(null, task));
    row.appendChild(renderActs(null, task));
    return row;
  }

  // 独立任务（USB / 监听）自己成组
  function renderSoloGroup(task) {
    var st = taskStatusClass(task);
    var group = S.el("section", "x-group x-group-solo");
    group.dataset.st = st;
    group.dataset.taskId = task.id;
    group.setAttribute("aria-label", task.name);
    if (task.status === "converting") group.classList.add("is-running");
    if (st === "fail") group.classList.add("is-fail");

    var head = S.el("div", "x-row x-grouphead");
    var spine = S.el("span", "x-spine");
    spine.style.background = S.SPINE[S.fmtLabel(task.format_in)] || S.SPINE.TXT;
    spine.setAttribute("aria-hidden", "true");
    head.appendChild(spine);

    var file = S.el("div", "x-file");
    file.appendChild(S.el("div", "x-name", task.name));
    var srcTag = task.source === "usb" ? "USB 自动转换" : "监听 / 独立任务";
    file.appendChild(S.el("div", "x-meta", srcTag + (task.device_id ? " · 设备 " + task.device_id : "")));
    head.appendChild(file);

    var pair = S.el("div", "x-pair");
    pair.appendChild(S.el("span", "x-chip", S.fmtLabel(task.format_in)));
    pair.appendChild(S.icon("arrow-right"));
    pair.appendChild(S.el("span", "x-chip x-chip-to", S.fmtLabel(task.format_out)));
    head.appendChild(pair);

    head.appendChild(renderStatus(null, task));
    head.appendChild(renderActs(null, task));
    group.appendChild(head);
    return group;
  }

  function renderStatus(upload, task) {
    var st = S.el("div", "x-status");
    if (!task || task.status === "queued") {
      st.appendChild(S.el("span", "x-badge", task ? task.status_label : "等待"));
    } else if (task.status === "converting") {
      var pblock = S.el("div", "x-pblock");
      var ptop = S.el("div", "x-ptop");
      var stage = S.el("span", "x-pstage",
        task.progress > 0 ? "正在转换 " + task.progress + "%" : "正在转换…");
      var pct = S.el("span", "x-peta", "");
      ptop.appendChild(stage);
      ptop.appendChild(pct);
      pblock.appendChild(ptop);
      var bar = S.el("div", "x-pbar");
      var fill = S.el("div", "x-pfill" + (task.progress > 0 ? "" : " is-indet"));
      fill.style.width = task.progress > 0 ? task.progress + "%" : "";
      bar.appendChild(fill);
      pblock.appendChild(bar);
      st.appendChild(pblock);
    } else if (task.status === "done") {
      var stamp = S.el("span", "x-stamp");
      stamp.appendChild(S.icon("check"));
      st.appendChild(stamp);
      var wrap = S.el("div");
      wrap.style.minWidth = "0";
      wrap.appendChild(S.el("div", "x-done", "已完成"));
      var outName = task.output_path ? task.output_path.split(/[\\/]/).pop() : "";
      wrap.appendChild(S.el("div", "x-out", outName));
      st.appendChild(wrap);
    } else if (task.status === "skipped") {
      var skipWrap = S.el("div", "x-failwrap");
      skipWrap.appendChild(S.el("span", "x-badge", task.status_label));
      skipWrap.appendChild(S.el("span", "x-reason", task.message || ""));
      st.appendChild(skipWrap);
    } else if (task.status === "cancelled") {
      var cw = S.el("div", "x-failwrap");
      cw.appendChild(S.el("span", "x-badge", "已取消"));
      cw.appendChild(S.el("span", "x-reason", task.message || "已取消"));
      st.appendChild(cw);
    } else {  // failed
      var fw = S.el("div", "x-failwrap");
      var f1 = S.el("span", "x-fail");
      f1.appendChild(S.icon("alert-circle"));
      f1.appendChild(document.createTextNode("转换失败"));
      fw.appendChild(f1);
      fw.appendChild(S.el("span", "x-reason", task.error || "转换失败"));
      if (task.error_detail) {
        var detail = S.el("details", "x-detail");
        var summary = S.el("summary", "", "查看详情");
        var code = S.el("code", "", task.error_detail);
        detail.appendChild(summary);
        detail.appendChild(code);
        fw.appendChild(detail);
      }
      st.appendChild(fw);
    }
    return st;
  }

  // 操作：按 task.id 绑定；重试/重新转换只重交该格式，不重跑整个批次
  function renderActs(upload, task) {
    var acts = S.el("div", "x-acts");
    if (task.status === "done") {
      var open = S.el("button", "x-mini x-openfolder", "打开文件夹");
      open.type = "button";
      open.title = "打开输出文件夹（结果位于 " + (task.output_dir || "") + "）";
      open.addEventListener("click", function () { S.openFolder(task.output_dir); });
      acts.appendChild(open);
      var openf = S.el("button", "x-mini x-solidbtn x-openfile", "打开文件");
      openf.type = "button";
      openf.title = "用系统默认程序打开 " + (task.output_path || "").split(/[\\/]/).pop();
      openf.addEventListener("click", function () {
        S.api("/api/open-file", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ path: task.output_path }),
        }).catch(function (err) { if (!err.network) S.toast(err.message, "warn"); });
      });
      acts.appendChild(openf);
    }
    if (task.status === "failed") {
      var retry = S.el("button", "x-mini x-retrybtn", "重试");
      retry.type = "button";
      retry.title = "只重试 " + S.fmtLabel(task.format_out) + " 这一项（不重跑其他已完成格式）";
      retry.insertBefore(S.icon("rotate-ccw"), retry.firstChild);
      retry.addEventListener("click", function () {
        S.retryTask(upload ? upload.id : null, task.format_out, false, task);
      });
      acts.appendChild(retry);
    }
    if (task.status === "done" || task.status === "skipped" || task.status === "cancelled") {
      var re = S.el("button", "x-mini x-reconvert", "重新转换");
      re.type = "button";
      re.title = "覆盖旧输出并重新转换 " + S.fmtLabel(task.format_out);
      re.addEventListener("click", function () {
        var ownerId = upload ? upload.id : uploadIdOfTask(task);
        if (!ownerId) { S.toast("独立任务无法从此处重新转换", "warn"); return; }
        S.retryTask(ownerId, task.format_out, true, task);
      });
      acts.appendChild(re);
    }
    if (task.status === "queued" || task.status === "converting") {
      var cancel = S.el("button", "x-mini danger x-canceltask", task.status === "queued" ? "取消排队" : "取消");
      cancel.type = "button";
      cancel.title = "只取消 " + S.fmtLabel(task.format_out) + " 这一项";
      cancel.addEventListener("click", function () { S.cancelTask(task.id); });
      acts.appendChild(cancel);
    }
    return acts;
  }

  function uploadIdOfTask(task) {
    if (task.upload_id) return task.upload_id;
    // OCR 任务可由源路径反查上传记录
    for (var i = 0; i < S.state.uploads.length; i++) {
      var u = S.state.uploads[i];
      if (!u.removed && u.stored_path &&
          String(u.stored_path).toLowerCase() === String(task.src_path || "").toLowerCase()) {
        return u.id;
      }
    }
    return null;
  }

  function renderOutdirHint() {
    var path = S.state.outputDir || S.state.lastOutputDir ||
      (S.state.settings && S.state.settings.output_dir) || "";
    S.$("x-outdir-text").textContent = path || "默认目录（程序目录下 converted）";
  }

  // ── 计划任务数 & 开始按钮状态 ──

  // 开始转换只提交「已选但该格式从未尝试过」的组合；失败重试用行内按钮
  function planTasks() {
    var picked = selectedFormats();
    var plan = { total: 0, perUpload: [] };
    if (!picked.length) return plan;
    S.state.uploads.filter(function (u) { return !u.removed; }).forEach(function (u) {
      var existing = {};
      latestPerFormat(u.id).forEach(function (t) { existing[t.format_out] = true; });
      var pending = picked.filter(function (f) { return !existing[f]; });
      if (pending.length) {
        plan.total += pending.length;
        plan.perUpload.push({ upload: u, formats: pending });
      }
    });
    return plan;
  }

  function updateAction() {
    var picked = selectedFormats();
    var plan = planTasks();
    var go = S.$("x-go");
    go.disabled = !picked.length || !plan.total || !S.engineReady() || S.state.uploading;
    Array.prototype.forEach.call(document.querySelectorAll(".x-segbtn"), function (b) {
      b.disabled = S.state.uploading;
    });
    var planEl = S.$("x-plan");
    if (planEl) {
      planEl.textContent = "";
      var hasUploads = S.state.uploads.some(function (u) { return !u.removed; });
      if (!picked.length) {
        planEl.textContent = "尚未选择输出格式 · 至少选 1 种";
        planEl.className = "x-plan is-warn";
      } else if (!hasUploads) {
        planEl.textContent = "已选 " + picked.map(S.fmtLabel).join(" / ") + " · 导入文件后开始";
        planEl.className = "x-plan";
      } else if (plan.total) {
        planEl.textContent = "预计 " + plan.total + " 个转换任务（" +
          plan.perUpload.length + " 本书 · 目标 " + picked.map(S.fmtLabel).join(" / ") + "）";
        planEl.className = "x-plan";
      } else {
        planEl.textContent = "已选格式均已处理过；可更换格式，或对单行「重新转换」";
        planEl.className = "x-plan";
      }
    }
    var helper = S.$("x-helper");
    if (!S.state.engine) helper.textContent = "正在检测引擎…";
    else if (!S.engineReady()) helper.textContent = "未检测到转换引擎，暂时无法转换";
    else if (!picked.length) helper.textContent = "请至少选择 1 种输出格式";
    else if (plan.total) helper.textContent = "输出为 " + picked.map(S.fmtLabel).join(" / ") +
      " · 预计 " + plan.total + " 个任务";
    else helper.textContent = "输出为 " + picked.map(S.fmtLabel).join(" / ") + " · 没有待转换任务";
  }

  // 总进度：分母是当前展示的全部任务（已选格式的最新尝试 × 书 + OCR + 独立任务）
  function updateOverall() {
    var total = 0, settled = 0;
    allGroups().forEach(function (g) {
      g.items.forEach(function (t) {
        total++;
        if (!S.isBusyStatus(t.status)) settled++;
      });
    });
    S.$("x-ofill").style.width = total ? Math.round(settled / total * 100) + "%" : "0%";
    S.$("x-otext").textContent = settled + "/" + total;

    var allDone = total > 0 && settled === total &&
      S.state.tasks.some(function (t) { return t.status === "done"; });
    var openBtn = S.$("x-openout");
    openBtn.hidden = !allDone;
    if (allDone) {
      for (var i = S.state.tasks.length - 1; i >= 0; i--) {
        if (S.state.tasks[i].status === "done" && S.state.tasks[i].output_dir) {
          S.state.lastOutputDir = S.state.tasks[i].output_dir;
          break;
        }
      }
      renderOutdirHint();
    }
  }

  // ── 对外导出 ──
  S.renderEngineBadge = renderEngineBadge;
  S.renderFormatButtons = renderFormatButtons;
  S.toggleFormat = toggleFormat;
  S.selectedFormats = selectedFormats;
  S.renderAcceptHint = renderAcceptHint;
  S.renderList = renderList;
  S.renderOutdirHint = renderOutdirHint;
  S.updateAction = updateAction;
  S.updateOverall = updateOverall;
  S.latestTaskOf = latestTaskOf;
  S.latestPerFormat = latestPerFormat;
  S.taskById = taskById;
  S.taskStatusClass = taskStatusClass;
  S.groupStatusClass = groupStatusClass;
  S.allGroups = allGroups;
  S.soloTasks = soloTasks;
  S.uploadIdOfTask = uploadIdOfTask;
  S.planTasks = planTasks;
  S.updateStats = updateStats;
  S.applyFilter = applyFilter;
  S.initStatButtons = initStatButtons;

  // 过滤按钮事件：脚本在 body 末尾加载，DOM 已就绪，直接绑定
  initStatButtons();
})(window.Shudu);
