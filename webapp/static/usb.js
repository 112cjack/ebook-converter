/* 书渡 · usb：USB 设备监听规则面板（设置对话框内）与顶部 USB 状态卡
   契约：
     GET  /api/usb → {devices:[{id,label,online}], rules:[{device_id,relative_dir,formats,enabled}], events:[{device_id,status,message}]}
     POST /api/usb {rules:[…]} 全量保存并返回同结构
   后端未提供 /api/usb（404）时：面板显示「当前版本不支持 USB 监听」明确提示，
   不阻塞普通转换与文件夹监听；GET 不触发扫描，后台自行巡检。 */
window.Shudu = window.Shudu || {};
(function (S) {
  "use strict";

  var EV_LABEL = {
    online: "已连接", offline: "已拔出", error: "异常",
    picked: "发现新文件", converted: "已转换", removed: "已移除",
  };

  // ── 请求 ──

  function fetchUsb() {
    return S.api("/api/usb").then(function (body) {
      S.state.usbSupported = true;
      S.state.usbUnsupported = false;
      S.state.usb = normalizeUsb(body);
      return S.state.usb;
    }).catch(function (err) {
      if (err && err.status === 404) {
        S.state.usbSupported = false;
        S.state.usbUnsupported = true;
        S.state.usb = null;
        renderUsbUnsupported();
        return null;
      }
      throw err;
    });
  }

  function normalizeUsb(body) {
    body = body || {};
    return {
      devices: Array.isArray(body.devices) ? body.devices : [],
      rules: Array.isArray(body.rules) ? body.rules : [],
      events: Array.isArray(body.events) ? body.events : [],
    };
  }

  // 顶部卡片：仅有启用规则时显示（默认关闭不占用界面）
  function renderUsbCard() {
    var card = S.$("x-usbcard");
    if (!card) return;
    var usb = S.state.usb;
    if (S.state.usbUnsupported || !usb) { card.hidden = true; return; }
    var active = usb.rules.filter(function (r) { return r.enabled; });
    if (!active.length) { card.hidden = true; return; }
    card.hidden = false;
    var devMap = {};
    usb.devices.forEach(function (d) { devMap[d.id] = d; });
    S.$("x-usbtitle").textContent = "USB 监听中（" + active.length + " 条规则）";
    S.$("x-usbmeta").textContent = active.map(function (r) {
      var d = devMap[r.device_id];
      var label = d ? (d.label || r.device_id) + (d.online ? "" : "（离线）") : r.device_id;
      return label + " · " + (r.relative_dir || ".") + " → " +
        r.formats.map(S.fmtLabel).join("/");
    }).join("　|　");
    var list = S.$("x-usblist");
    list.textContent = "";
    var recent = usb.events.slice(-5).reverse();
    if (!recent.length) {
      list.appendChild(S.el("div", "x-usbrow", "暂无 USB 事件。插入设备或设备内文件变化后在此提示。"));
    }
    recent.forEach(function (ev) {
      var row = S.el("div", "x-usbrow");
      var tag = S.el("span", "x-usbstat", EV_LABEL[ev.status] || ev.status || "事件");
      tag.setAttribute("data-ev", ev.status || "");
      row.appendChild(tag);
      var d = devMap[ev.device_id];
      row.appendChild(S.el("span", "x-name", d ? (d.label || ev.device_id) : (ev.device_id || "USB")));
      row.appendChild(S.el("span", "x-usbreason", ev.message || ""));
      list.appendChild(row);
    });
    var showList = S.state.usbOpen;
    list.hidden = !showList;
    S.$("x-usbmanage").textContent = showList ? "收起事件" : "查看事件";
  }

  // ── 设置面板 ──

  function renderUsbUnsupported() {
    var note = S.$("x-usbnote");
    if (!note) return;
    note.hidden = false;
    note.textContent = "当前后端未提供 USB 监听接口（/api/usb 不可用）。普通转换与文件夹监听不受影响；需要此功能请更新程序。";
    note.className = "x-usbnote is-warn";
    S.$("x-usbdevs").textContent = "";
    S.$("x-usbrules").textContent = "";
    S.$("x-usbevents").textContent = "";
    S.$("x-usbaddrule").disabled = true;
    renderUsbCard();
  }

  function renderUsbPanel() {
    if (S.state.usbUnsupported) { renderUsbUnsupported(); return; }
    if (!S.state.usb) {
      S.$("x-usbnote").hidden = true;
      S.$("x-usbdevs").textContent = "正在读取 USB 状态…";
      fetchUsb().then(structuredUsbRender, function (err) {
        if (!err.network) S.toast(err.message, "warn");
      });
      return;
    }
    structuredUsbRender();
  }

  function structuredUsbRender() {
    var usb = S.state.usb;
    if (!usb) { if (S.state.usbUnsupported) renderUsbUnsupported(); return; }
    var note = S.$("x-usbnote");
    note.hidden = true;
    S.$("x-usbaddrule").disabled = false;
    // 设备列表：在线/离线标注
    var devBox = S.$("x-usbdevs");
    devBox.textContent = "";
    if (!usb.devices.length) {
      devBox.appendChild(S.el("div", "x-usbempty",
        "未发现 USB 设备。插入 U 盘或阅读器后点「刷新」，或在下方输入设备 ID 手动添加规则。"));
    } else {
      usb.devices.forEach(function (d) {
        var chip = S.el("span", "x-usbdev" + (d.online ? " is-online" : ""));
        chip.setAttribute("data-device-id", d.id);
        chip.title = "设备 ID：" + d.id;
        chip.appendChild(S.el("span", "x-dot"));
        chip.appendChild(document.createTextNode((d.label || d.id) + (d.online ? " · 在线" : " · 离线")));
        devBox.appendChild(chip);
      });
    }
    var refresh = S.el("button", "x-btn x-btnsm", "刷新设备");
    refresh.type = "button";
    refresh.addEventListener("click", function () {
      fetchUsb().then(function () { renderUsbPanel(); renderUsbCard(); },
        function (err) { if (!err.network) S.toast(err.message, "warn"); });
    });
    devBox.appendChild(refresh);

    // 规则列表
    var rulesBox = S.$("x-usbrules");
    rulesBox.textContent = "";
    if (!usb.rules.length) {
      rulesBox.appendChild(S.el("div", "x-usbempty", "还没有 USB 规则（默认关闭）。添加规则后选择设备、设备内相对目录、目标格式并启用。"));
    }
    usb.rules.forEach(function (rule) {
      rulesBox.appendChild(usbRuleRow(rule));
    });

    // 最近事件
    var evBox = S.$("x-usbevents");
    evBox.textContent = "";
    var recent = usb.events.slice(-8).reverse();
    if (!recent.length) {
      evBox.appendChild(S.el("div", "x-usbempty", "暂无事件。"));
    }
    recent.forEach(function (ev) {
      var row = S.el("div", "x-usbrow");
      var tag = S.el("span", "x-usbstat", EV_LABEL[ev.status] || ev.status || "事件");
      tag.setAttribute("data-ev", ev.status || "");
      row.appendChild(tag);
      row.appendChild(S.el("span", "x-name", ev.device_id || ""));
      row.appendChild(S.el("span", "x-usbreason", ev.message || ""));
      evBox.appendChild(row);
    });
  }

  function usbRuleRow(rule) {
    var row = S.el("div", "x-usbrule");
    row.setAttribute("data-role", "usbrule");

    // 第一行：启用开关 + 设备 + 相对目录 + 删除按钮
    var line1 = S.el("div", "x-usbruleline");
    var lblOn = S.el("label", "x-check x-usbcheck");
    var on = document.createElement("input");
    on.type = "checkbox";
    on.checked = !!rule.enabled;
    on.setAttribute("data-role", "enabled");
    on.setAttribute("aria-label", "启用该 USB 规则");
    lblOn.appendChild(on);
    lblOn.appendChild(document.createTextNode("启用"));
    line1.appendChild(lblOn);

    // 设备选择：已有设备的 id 下拉；离线/未连接设备也保留可选项
    var devSel = S.el("select", "x-input x-usbdevsel");
    devSel.setAttribute("data-role", "device");
    devSel.setAttribute("aria-label", "USB 设备");
    var seen = {};
    S.state.usb.devices.forEach(function (d) {
      seen[d.id] = true;
      var opt = S.el("option", "", (d.label || d.id) + (d.online ? "" : "（离线）"));
      opt.value = d.id;
      if (d.id === rule.device_id) opt.selected = true;
      devSel.appendChild(opt);
    });
    // 已保存但当前不在线的设备：保留条目，避免编辑时丢设备
    if (rule.device_id && !seen[rule.device_id]) {
      var keep = S.el("option", "", rule.device_id + "（离线）");
      keep.value = rule.device_id;
      keep.selected = true;
      devSel.appendChild(keep);
    }
    // 还没有规则设备：给一个「选择设备」占位
    if (!rule.device_id) {
      var ph = S.el("option", "", "选择设备…");
      ph.value = "";
      ph.selected = true;
      devSel.insertBefore(ph, devSel.firstChild);
    }
    line1.appendChild(devSel);

    // 相对目录
    var rel = S.el("input", "x-input mono x-usbrel");
    rel.type = "text";
    rel.placeholder = "相对目录，如 Books";
    rel.value = rule.relative_dir || "";
    rel.setAttribute("data-role", "relative_dir");
    rel.setAttribute("aria-label", "设备内相对目录");
    line1.appendChild(rel);

    // 删除规则
    var del = S.el("button", "x-icobtn x-usbdel", "");
    del.type = "button";
    del.setAttribute("aria-label", "删除此 USB 规则");
    del.title = "删除此 USB 规则";
    del.appendChild(S.icon("x"));
    del.addEventListener("click", function () { row.parentNode.removeChild(row); });
    line1.appendChild(del);
    row.appendChild(line1);

    // 第二行：目标格式多选（复用 x-segbtn 视觉）
    var fmts = S.el("div", "x-seg x-usbfmts");
    fmts.setAttribute("role", "group");
    fmts.setAttribute("aria-label", "目标格式");
    var picked = rule.formats || [];
    S.state.outputFormats.forEach(function (f) {
      var b = S.el("button", "x-segbtn x-usbfmtbtn", S.fmtLabel(f));
      b.type = "button";
      b.setAttribute("data-fmt", f);
      b.setAttribute("aria-pressed", picked.indexOf(f) >= 0 ? "true" : "false");
      b.addEventListener("click", function () {
        var on = b.getAttribute("aria-pressed") === "true";
        b.setAttribute("aria-pressed", on ? "false" : "true");
      });
      fmts.appendChild(b);
    });
    row.appendChild(fmts);
    return row;
  }

  function collectUsbRules() {
    var rules = [];
    var box = S.$("x-usbrules");
    if (!box) return rules;
    Array.prototype.forEach.call(box.querySelectorAll('[data-role="usbrule"]'), function (row) {
      var enabled = row.querySelector('[data-role="enabled"]').checked;
      var deviceId = row.querySelector('[data-role="device"]').value;
      var rel = row.querySelector('[data-role="relative_dir"]').value.trim();
      var formats = [];
      Array.prototype.forEach.call(row.querySelectorAll(".x-usbfmtbtn"), function (b) {
        if (b.getAttribute("aria-pressed") === "true") formats.push(b.getAttribute("data-fmt"));
      });
      // 完全空白的占位行（刚点添加还没填）不提交；其余行即使未启用也提交并保留（默认关闭但记住规则）
      if (!deviceId && !rel && !formats.length) return;
      if (!deviceId) { throw new Error("USB 规则缺少设备，请先选择设备"); }
      if (!formats.length) { throw new Error("USB 规则至少选 1 个目标格式"); }
      rules.push({ device_id: deviceId, relative_dir: rel, formats: formats, enabled: enabled });
    });
    return rules;
  }

  // 设置面板里「保存设置」时调用：把面板里的 USB 规则整表提交
  function saveUsbFromSettings() {
    if (S.state.usbUnsupported) return null;
    if (!S.state.usb) return null;       // 接口从未取到时不提交
    var rules;
    try { rules = collectUsbRules(); } catch (err) {
      return Promise.reject(err);
    }
    return S.api("/api/usb", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ rules: rules }),
    }).then(function (body) {
      S.state.usb = normalizeUsb(body);
      S.state.usbSupported = true;
      renderUsbCard();
      var enabled = S.state.usb.rules.filter(function (r) { return r.enabled; }).length;
      S.toast(enabled ? "USB 监听已保存（启用 " + enabled + " 条规则）" : "USB 监听已关闭（规则已保留）", "ok");
      return S.state.usb;
    });
  }

  // 打开设置面板时拉取一次；不随普通轮询频繁刷
  function refreshUsbIfDue() {
    // 普通任务轮询后：若状态卡开着/有启用规则，顺带更新 USB 卡（后台串行，不阻塞渲染）
    if (S.state.usbUnsupported || !S.state.usb) return;
    var due = !S.state._usbRefreshedAt || (Date.now() - S.state._usbRefreshedAt > 6000);
    if (!due) return;
    S.state._usbRefreshedAt = Date.now();
    fetchUsb().then(function () { renderUsbCard(); }, function () { /* 静默 */ });
  }

  // ── 事件绑定 ──

  function bindUsbEvents() {
    var add = S.$("x-usbaddrule");
    if (!add) return;
    add.addEventListener("click", function () {
      var usb = S.state.usb || { devices: [] };
      var firstDev = usb.devices.filter(function (d) { return d.online; })[0] || usb.devices[0] || null;
      var rule = { device_id: firstDev ? firstDev.id : "", relative_dir: "", formats: [], enabled: false };
      var row = usbRuleRow(rule);
      S.$("x-usbrules").appendChild(row);
      var input = row.querySelector('[data-role="device"]');
      if (input) input.focus();
    });
    var manage = S.$("x-usbmanage");
    if (manage) manage.addEventListener("click", function () {
      S.state.usbOpen = !S.state.usbOpen;
      renderUsbCard();
    });
  }

  // ── 对外导出 ──
  S.fetchUsb = fetchUsb;
  S.renderUsbPanel = renderUsbPanel;
  S.renderUsbCard = renderUsbCard;
  S.saveUsbFromSettings = saveUsbFromSettings;
  S.collectUsbRules = collectUsbRules;
  S.usbRuleRow = usbRuleRow;
  S.refreshUsbIfDue = refreshUsbIfDue;
  S.usbEventsLabel = EV_LABEL;

  bindUsbEvents();
})(window.Shudu);
