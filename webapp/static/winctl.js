/* 书渡 · winctl：自绘窗口控制（仅 pywebview 窗口模式可见）
   半无边框模式（系统标题栏隐藏）下提供 最小化 / 最大化还原 / 关闭 三按钮。
   顶栏本身带 pywebview-drag-region 作为拖拽手柄；按钮在独立子元素内，不受拖拽影响。
   非窗口模式（浏览器直接访问源码版）pywebview 不存在，容器保持 hidden。 */
window.Shudu = window.Shudu || {};
(function (S) {
  "use strict";

  var box = document.getElementById("x-winctl");
  if (!box) return;

  var api = (window.pywebview && window.pywebview.api) ? window.pywebview.api : null;
  if (!api) return;  // 浏览器模式：不渲染窗口控制

  var isMax = false;
  var maxBtn = document.getElementById("x-winmax");
  var MAX_SVG = '<use href="#i-win-max"/>';
  var RESTORE_SVG = '<use href="#i-win-restore"/>';

  function call(fn, arg) {
    try {
      var p = fn.call(api, arg);
      if (p && typeof p.then === "function") {
        p.catch(function (err) { console.warn("[winctl] 调用失败:", err); });
      }
    } catch (err) {
      console.warn("[winctl] 调用失败:", err);
    }
  }

  document.getElementById("x-winmin").addEventListener("click", function () {
    call(api.minimize);
  });
  maxBtn.addEventListener("click", function () {
    call(api.toggle_maximize);
  });
  document.getElementById("x-winclose").addEventListener("click", function () {
    call(api.close_window);
  });

  // 最大化/还原图标跟随状态切换（pywebview 无回调事件，用轮询近似；失败则静默保持默认）
  function refreshMaxState() {
    try {
      if (typeof api.is_maximized === "function") {
        var p = api.is_maximized();
        if (p && typeof p.then === "function") {
          p.then(function (v) {
            if (v !== isMax) {
              isMax = !!v;
              maxBtn.querySelector("use").setAttribute("href", isMax ? RESTORE_SVG : MAX_SVG);
              maxBtn.title = isMax ? "还原" : "最大化";
              maxBtn.setAttribute("aria-label", isMax ? "还原窗口" : "最大化窗口");
            }
          }).catch(function () {});
        }
      }
    } catch (e) { /* 后端未提供 is_maximized 时保持默认图标 */ }
  }
  setInterval(refreshMaxState, 800);

  box.hidden = false;
})(window.Shudu);
