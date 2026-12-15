/* 书渡 · theme：配色主题切换与诗句 */
window.Shudu = window.Shudu || {};
(function (S) {
  "use strict";

  // ── 主题切换（纯视觉：读写 localStorage、切换 :root 的 data-theme）──

  var THEMES = ["paper", "kindledark", "santi"];
  var QUOTES = {
    paper: "腹有诗书气自华 —— 苏轼《和董传留别》",
    kindledark: "明月几时有？把酒问青天 —— 苏轼《水调歌头》",
    santi: "大江东去，浪淘尽，千古风流人物 —— 苏轼《念奴娇·赤壁怀古》"
  };

  // ── 主题过渡（View Transitions API）──
  // 三张背景图是同步替换的，不加过渡就是硬切；用浏览器原生能力做一次柔和交叉淡出。
  // 零依赖、零体积：宿主不支持该 API、或用户开了「减少动态效果」时直接同步切换。

  function motionAllowed() {
    try {
      return !(window.matchMedia &&
        window.matchMedia("(prefers-reduced-motion: reduce)").matches);
    } catch (e) {
      return true;
    }
  }

  // 强制重建合成层：Chromium 在 color-scheme 切换后 backdrop-filter 层可能渲染陈旧。
  // 短暂移除再恢复各面板的 backdrop-filter 与背景层，逼合成器重算。
  function forceRebuild() {
    var blurEls = document.querySelectorAll(
      ".x-top,.x-row,.x-drop,.x-empty,.x-sidecard,.x-dlg,.x-toast,.x-watchcard,.x-guide");
    var layers = document.querySelectorAll(".x-scenebg,.x-texbg,.x-grain");
    Array.prototype.forEach.call(layers, function (el) {
      el.style.display = "none";
    });
    Array.prototype.forEach.call(blurEls, function (el) {
      el.style.backdropFilter = "none";
      el.style.webkitBackdropFilter = "none";
    });
    setTimeout(function () {
      Array.prototype.forEach.call(blurEls, function (el) {
        el.style.backdropFilter = "";
        el.style.webkitBackdropFilter = "";
      });
      Array.prototype.forEach.call(layers, function (el) {
        el.style.display = "";
      });
    }, 80);
  }

  function paintTheme(name) {
    document.documentElement.setAttribute("data-theme", name);
    Array.prototype.forEach.call(document.querySelectorAll(".x-theme"), function (b) {
      b.classList.toggle("is-on", b.getAttribute("data-theme") === name);
    });
    var quote = document.getElementById("x-quote");
    if (quote) quote.textContent = QUOTES[name];
    try { localStorage.setItem("theme", name); } catch (e) {}
  }

  function applyTheme(name) {
    if (THEMES.indexOf(name) < 0) name = "paper";
    if (typeof document.startViewTransition !== "function" || !motionAllowed()) {
      paintTheme(name);
      forceRebuild();
      return;
    }
    var transition;
    try {
      transition = document.startViewTransition(function () { paintTheme(name); });
    } catch (e) {
      // 过渡被浏览器拒绝（同屏多标签等）：退回同步切换，功能不能丢
      paintTheme(name);
      forceRebuild();
      return;
    }
    // 合成层重建放到过渡结束后：放到过渡内会被拍进「新快照」，背景层短暂消失
    if (transition && transition.finished && transition.finished.then) {
      transition.finished.then(forceRebuild, forceRebuild);
    } else {
      forceRebuild();
    }
  }

  Array.prototype.forEach.call(document.querySelectorAll(".x-theme"), function (b) {
    b.addEventListener("click", function () {
      applyTheme(b.getAttribute("data-theme"));
    });
  });

  // 首屏按已存偏好直接上色：此时还没有内容可过渡，同步执行避免加载时闪一下
  var savedTheme = null;
  try { savedTheme = localStorage.getItem("theme"); } catch (e) {}
  if (THEMES.indexOf(savedTheme) < 0) savedTheme = "paper";
  paintTheme(savedTheme);
  forceRebuild();

  // ── 对外导出 ──
  S.applyTheme = applyTheme;
})(window.Shudu);
