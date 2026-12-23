/* 书渡 · 入口 */
window.Shudu = window.Shudu || {};
(function (S) {
  "use strict";
  S.loadStatus().then(S.refreshTasks, S.refreshTasks);
  S.loadWatch();
  // 页面启动时拉一次 USB 状态：有启用规则时恢复顶部 USB 状态卡；
  // 后端未提供 /api/usb（404）时 fetchUsb 内部标记 usbUnsupported，不影响普通转换。
  if (typeof S.fetchUsb === "function") {
    S.fetchUsb().then(function (usb) {
      if (usb) S.renderUsbCard();
    }, function (err) {
      if (err && err.network) S.showConnBanner(true);
    });
  }
  try {
    if (!localStorage.getItem("seen_intro")) {
      S.$("x-introdlg").showModal();
      S.$("x-introok").addEventListener("click", function () {
        S.$("x-introdlg").close();
        try { localStorage.setItem("seen_intro", "1"); } catch (e) { /* 隐私模式 */ }
      });
    }
  } catch (e) { /* localStorage 不可用时跳过引导 */ }
})(window.Shudu);
