/* 书渡 · core：常量、状态壳、DOM 小工具 */
window.Shudu = window.Shudu || {};
(function (S) {
  "use strict";
  S.$ = function (id) { return document.getElementById(id); };
  S.FMT_LABEL = {
    epub: "EPUB", mobi: "MOBI", azw3: "AZW3", pdf: "PDF", txt: "TXT", docx: "DOCX",
    rtf: "RTF", fb2: "FB2", odt: "ODT", htmlz: "HTMLZ",
  };
  S.SPINE = {
    EPUB: "var(--x-spine-epub)", MOBI: "var(--x-spine-mobi)",
    PDF: "var(--x-spine-pdf)", TXT: "var(--x-spine-txt)",
    AZW3: "var(--x-spine-azw3)", DOCX: "var(--x-spine-docx)",
  };
  S.COMMON_INPUTS = ["epub", "mobi", "azw3", "pdf", "txt", "docx"];
  S.COMMON_OUTPUTS = ["epub", "pdf", "txt", "mobi"];
  S.state = {
    engine: null, outputFormats: [], inputExtensions: [], uploads: [], tasks: [],
    to: [], timer: null, wasBusy: false, lastOutputDir: null, outputDir: null,
    guideShown: false, uploading: false, frozen: false, settings: {},
    preset: "default", watch: null, watchTimer: null, watchOpen: false,
    watchBrowseRow: null, browseTarget: "output",
    ocrAvailable: false, ocrHintShown: false,
    usb: null,          // 最近一次 GET/POST /api/usb 的响应
    usbUnsupported: false,   // /api/usb 返回 404 时明确提示，不阻塞普通转换
    usbSupported: null,      // null=未知，true/false 已探测
    usbTimer: null, usbOpen: false,
  };
  S.el = function (tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text != null) e.textContent = text;
    return e;
  };
  S.icon = function (name) {
    var svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("class", "ic");
    svg.setAttribute("aria-hidden", "true");
    var use = document.createElementNS("http://www.w3.org/2000/svg", "use");
    use.setAttribute("href", "#i-" + name);
    svg.appendChild(use);
    return svg;
  };
  S.sizeFmt = function (n) {
    if (n >= 1048576) return (n / 1048576).toFixed(1) + " MB";
    if (n >= 1024) return Math.round(n / 1024) + " KB";
    return n + " B";
  };
  S.fmtLabel = function (fmt) { return S.FMT_LABEL[fmt] || String(fmt || "").toUpperCase(); };
  S.BUSY_STATUSES = { queued: true, converting: true };
  S.isBusyStatus = function (status) { return !!S.BUSY_STATUSES[status]; };
  S.uniq = function (list) {
    var seen = {}, out = [];
    (list || []).forEach(function (x) {
      if (!Object.prototype.hasOwnProperty.call(seen, x)) { seen[x] = true; out.push(x); }
    });
    return out;
  };
  S.announce = function (msg) { var live = S.$("x-live"); if (live) live.textContent = msg; };
  S.toast = function (msg, kind) {
    var box = S.$("x-toasts");
    var d = S.el("div", "x-toast" + (kind === "warn" ? " is-warn" : kind === "ok" ? " is-ok" : ""));
    d.setAttribute("role", "status");
    d.textContent = msg;
    box.appendChild(d);
    setTimeout(function () { if (d.parentNode) d.parentNode.removeChild(d); }, 4500);
  };
  S.showConnBanner = function (visible) {
    var bar = S.$("x-connbar");
    if (bar) bar.hidden = !visible;
  };
})(window.Shudu);
