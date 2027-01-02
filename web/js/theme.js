/* 公共主题系统（五页统一）
 * 在 <head> 引入 /theme.css 与 /theme.js；主题以服务端全局配置为准（/api/global-config），
 * /theme.js 首屏内联服务端主题避免闪烁，localStorage 仅作跨标签与离线缓存。
 * 对外 API：window.QuantTheme = {presets, get, set, setServer, setPreset, setCustom, reset, colors, isDark, initSwitcher}
 * 实时取色：window.QT.up / QT.down / QT.accent / QT.muted ...（动态读取当前 CSS 变量）
 */
(function () {
  'use strict';

  var KEY = 'quant_theme_v1';
  var BASE_KEYS = ['bg', 'card', 'ink', 'accent', 'accent2', 'up', 'down'];
  var BASE_LABELS = {
    bg: '背景色', card: '卡片色', ink: '文字色',
    accent: '主强调色', accent2: '辅助强调色', up: '上涨色', down: '下跌色'
  };
  var PRESETS = {
    dark:   {name: '深空科技', bg: '#070b12', card: '#0e1522', ink: '#e7eef9', accent: '#f5b942', accent2: '#38bdf8', up: '#ff4d5e', down: '#14c38e'},
    ocean:  {name: '深海蓝',   bg: '#061422', card: '#0b2034', ink: '#e6f2ff', accent: '#34d399', accent2: '#38bdf8', up: '#fb7185', down: '#2dd4bf'},
    violet: {name: '星云紫',   bg: '#0e0a1c', card: '#17112c', ink: '#f0eaff', accent: '#f59e0b', accent2: '#a78bfa', up: '#fb7185', down: '#34d399'},
    forest: {name: '松林绿',   bg: '#07130f', card: '#0d1f19', ink: '#e6f5ee', accent: '#facc15', accent2: '#4ade80', up: '#f87171', down: '#2dd4bf'},
    light:  {name: '清朗浅色', bg: '#f4f7fb', card: '#ffffff', ink: '#142134', accent: '#b45309', accent2: '#0284c7', up: '#dc2626', down: '#0f9d6e'},
    custom: {name: '自定义',   bg: '#070b12', card: '#0e1522', ink: '#e7eef9', accent: '#f5b942', accent2: '#38bdf8', up: '#ff4d5e', down: '#14c38e'}
  };
  // 默认深空主题保持与原版逐值一致
  var DARK_EXACT = {
    card2: '#131c2c', panel3: '#182338', line: '#1e2b40', line2: '#2a3a54',
    muted: '#93a4bd', dim: '#62748f', upSoft: '#ff8592', downSoft: '#4ee0b2'
  };
  function rgbaOf(hex, alpha) {
    var c = hex2rgb(hex) || [20, 33, 52];
    return 'rgba(' + c.join(',') + ',' + alpha + ')';
  }

  function hex2rgb(h) {
    h = String(h || '').trim().replace('#', '');
    if (h.length === 3) h = h[0] + h[0] + h[1] + h[1] + h[2] + h[2];
    if (!/^[0-9a-fA-F]{6}$/.test(h)) return null;
    return [parseInt(h.slice(0, 2), 16), parseInt(h.slice(2, 4), 16), parseInt(h.slice(4, 6), 16)];
  }
  function rgb2hex(r, g, b) {
    var f = function (v) { return Math.max(0, Math.min(255, Math.round(v))).toString(16).padStart(2, '0'); };
    return ('#' + f(r) + f(g) + f(b)).toUpperCase();
  }
  function mix(a, b, t) {
    var x = hex2rgb(a), y = hex2rgb(b);
    if (!x || !y) return a;
    return rgb2hex(x[0] + (y[0] - x[0]) * t, x[1] + (y[1] - x[1]) * t, x[2] + (y[2] - x[2]) * t);
  }
  function luminance(h) {
    var c = hex2rgb(h);
    if (!c) return 0;
    var s = c.map(function (v) { v /= 255; return v <= 0.03928 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4); });
    return 0.2126 * s[0] + 0.7152 * s[1] + 0.0722 * s[2];
  }
  function isLight(tokens) { return luminance(tokens.bg) > 0.45; }

  function derive(base, preset) {
    var t = {};
    BASE_KEYS.forEach(function (k) { t[k] = (hex2rgb(base[k]) ? base[k] : PRESETS.dark[k]).toUpperCase(); });
    var light = isLight(t);
    t.card2 = mix(t.card, t.ink, 0.045);
    t.panel3 = mix(t.card, t.ink, 0.09);
    t.line = mix(t.card, t.ink, 0.10);
    t.line2 = mix(t.card, t.ink, 0.18);
    t.muted = mix(t.ink, t.bg, light ? 0.38 : 0.42);
    t.dim = mix(t.ink, t.bg, light ? 0.44 : 0.50);
    t.upSoft = mix(t.up, t.ink, light ? 0.18 : 0.30);
    t.downSoft = mix(t.down, t.ink, light ? 0.18 : 0.30);
    if (preset === 'dark') Object.assign(t, DARK_EXACT);
    // 热力格配色：中性/涨/跌底色随主题明暗派生，保证文字始终可读
    t.tileNeutral = mix(t.card, t.ink, light ? 0.06 : 0.10);
    t.tileUp = mix(t.up, t.card, light ? 0.36 : 0.30);
    t.tileDown = mix(t.down, t.card, light ? 0.36 : 0.32);
    t.tileSub = rgbaOf(t.ink, light ? '.72' : '.80');
    t.tileVeil = light ? rgbaOf(t.ink, '.07') : 'rgba(0,0,0,.22)';
    t.tileBorder = light ? rgbaOf(t.ink, '.10') : 'rgba(255,255,255,.12)';
    t.tileFlowUp = light ? mix(t.up, t.ink, 0.55) : mix(t.up, '#FFFFFF', 0.85);
    t.tileFlowDown = light ? mix(t.down, t.ink, 0.55) : mix(t.down, '#FFFFFF', 0.85);
    t.onAccent = light ? '#FFFFFF' : '#0B1220';
    // 兼容 report.html 的另一套变量名
    t.panel = t.card;
    t.panel2 = t.card2;
    t.border = t.line;
    t.border2 = t.line2;
    t.txt = t.ink;
    t.gold = t.accent;
    t.cyan = t.accent2;
    return t;
  }

  var current = {preset: 'dark', custom: Object.assign({}, PRESETS.dark)};
  function normalize(o) {
    var cfg = {preset: PRESETS[o && o.preset] ? o.preset : 'dark', custom: Object.assign({}, PRESETS.dark)};
    BASE_KEYS.forEach(function (k) {
      if (o && o.custom && hex2rgb(o.custom[k])) cfg.custom[k] = String(o.custom[k]).toUpperCase();
    });
    if (o && o.preset === 'custom') cfg.preset = 'custom';
    return cfg;
  }
  function loadLocal() {
    try {
      var raw = localStorage.getItem(KEY);
      return raw ? normalize(JSON.parse(raw)) : {preset: 'dark', custom: Object.assign({}, PRESETS.dark)};
    } catch (e) {
      return {preset: 'dark', custom: Object.assign({}, PRESETS.dark)};
    }
  }
  function load() {
    // 服务端全局配置优先（由 /theme.js 首屏注入）；离线或首次启动回退本地缓存
    if (window.__QUANT_GLOBAL_THEME__) return normalize(window.__QUANT_GLOBAL_THEME__);
    return loadLocal();
  }
  function saveLocal(cfg) {
    try { localStorage.setItem(KEY, JSON.stringify(cfg)); } catch (e) {}
  }
  function save(cfg) {
    saveLocal(cfg);
    // 同步到服务端，所有浏览器/设备共享同一全局主题
    fetch('/api/global-config', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({theme: cfg})
    }).catch(function (e) { console.warn('全局主题保存失败（已本地生效）:', e); });
  }
  function baseOf(cfg) {
    return cfg.preset === 'custom' ? cfg.custom : PRESETS[cfg.preset] || PRESETS.dark;
  }
  function colors() { return derive(baseOf(current), current.preset); }

  function apply(cfg, silent) {
    current = cfg;
    var t = derive(baseOf(cfg), cfg.preset);
    var root = document.documentElement;
    Object.keys(t).forEach(function (k) { root.style.setProperty('--' + k, t[k]); });
    root.setAttribute('data-theme', cfg.preset);
    root.style.colorScheme = isLight(t) ? 'light' : 'dark';
    var meta = document.querySelector('meta[name="theme-color"]');
    if (meta) meta.setAttribute('content', t.bg);
    if (!silent) {
      save(cfg);
      window.dispatchEvent(new CustomEvent('themechange', {detail: {preset: cfg.preset, tokens: t}}));
    }
    syncSwitcher();
    return t;
  }

  // 实时取色代理：每次读取当前 CSS 变量，主题切换后无需重建引用
  var QT = {};
  ['bg','card','card2','panel3','ink','muted','dim','line','line2','up','down','upSoft','downSoft','onAccent',
   'panel','panel2','border','border2','txt','gold','cyan','accent','accent2',
   'tileNeutral','tileUp','tileDown','tileSub','tileVeil','tileBorder','tileFlowUp','tileFlowDown'].forEach(function (k) {
    Object.defineProperty(QT, k, {
      get: function () {
        var v = getComputedStyle(document.documentElement).getPropertyValue('--' + k).trim();
        return v || (DARK_EXACT[k] || PRESETS.dark[k] || '#888888');
      }
    });
  });
  window.QT = QT;

  var QuantTheme = {
    presets: PRESETS,
    baseLabels: BASE_LABELS,
    baseKeys: BASE_KEYS,
    get: function () { return JSON.parse(JSON.stringify(current)); },
    colors: colors,
    isDark: function () { return !isLight(colors()); },
    set: function (cfg) { return apply(normalize(cfg)); },
    // 拉取服务端全局配置后同步显示：不回写服务端，避免形成循环保存
    setServer: function (cfg) {
      if (!cfg || !PRESETS[cfg.preset]) return;
      var next = normalize(cfg);
      saveLocal(next);
      var t = apply(next, true);
      window.dispatchEvent(new CustomEvent('themechange', {detail: {preset: next.preset, tokens: t}}));
      return t;
    },
    setPreset: function (name) {
      if (!PRESETS[name]) return;
      if (name === 'custom') return apply({preset: 'custom', custom: Object.assign({}, current.custom)});
      return apply({preset: name, custom: Object.assign({}, PRESETS[name])});
    },
    setCustom: function (key, value) {
      if (BASE_KEYS.indexOf(key) < 0 || !hex2rgb(value)) return;
      var custom = Object.assign({}, current.custom);
      custom[key] = String(value).toUpperCase();
      return apply({preset: 'custom', custom: custom});
    },
    reset: function () { return apply({preset: 'dark', custom: Object.assign({}, PRESETS.dark)}); },
    initSwitcher: initSwitcher
  };
  window.QuantTheme = QuantTheme;
  // 支持 ?theme=light|dark|ocean|violet|forest 临时预览（不覆盖已保存主题）
  var qm = /[?&]theme=([a-z]+)/.exec(location.search);
  apply(qm && PRESETS[qm[1]] && qm[1] !== 'custom'
    ? {preset: qm[1], custom: Object.assign({}, PRESETS[qm[1]])}
    : load(), true);

  // 跨标签同步（storage 事件只在其他标签触发，读取最新本地缓存并 silent 避免回写循环）
  window.addEventListener('storage', function (e) {
    if (e.key === KEY) apply(loadLocal(), true);
  });

  // ---------------- 顶栏快速切换弹窗 ----------------
  var pop = null;
  function syncSwitcher() {
    if (!pop) return;
    pop.querySelectorAll('[data-preset]').forEach(function (b) {
      b.classList.toggle('on', b.getAttribute('data-preset') === current.preset);
    });
    pop.querySelectorAll('input[type=color]').forEach(function (inp) {
      inp.value = current.custom[inp.getAttribute('data-key')] || PRESETS.dark[inp.getAttribute('data-key')];
      var lab = inp.parentNode.querySelector('.tv-val');
      if (lab) lab.textContent = inp.value.toUpperCase();
    });
    var cur = pop.querySelector('#themeCurName');
    if (cur) cur.textContent = (PRESETS[current.preset] || PRESETS.dark).name;
  }
  function closePop() { if (pop) pop.classList.remove('on'); }
  function initSwitcher() {
    if (pop) return;
    var btn = document.getElementById('themeBtn');
    if (!btn) return;
    var pkeys = Object.keys(PRESETS);
    var presetsHtml = pkeys.map(function (k) {
      var p = PRESETS[k];
      return '<button type="button" class="tp-preset" data-preset="' + k + '" title="' + p.name + '">'
        + '<span class="tp-sw" style="background:linear-gradient(135deg,' + p.bg + ' 48%,' + p.card + ' 48%)">'
        + '<i style="background:' + p.accent + '"></i><i style="background:' + p.accent2 + '"></i></span>'
        + '<span>' + p.name + '</span></button>';
    }).join('');
    var customHtml = BASE_KEYS.map(function (k) {
      return '<label class="tp-color"><span>' + BASE_LABELS[k] + '</span>'
        + '<input type="color" data-key="' + k + '">'
        + '<em class="tv-val"></em></label>';
    }).join('');
    pop = document.createElement('div');
    pop.className = 'theme-pop';
    pop.id = 'themePop';
    pop.innerHTML =
      '<div class="tp-head"><b>主题外观</b><span id="themeCurName"></span></div>'
      + '<div class="tp-grid">' + presetsHtml + '</div>'
      + '<div class="tp-sep">自定义配色（选择后自动启用）</div>'
      + '<div class="tp-colors">' + customHtml + '</div>'
      + '<div class="tp-foot"><a href="/settings#global">全局配置 →</a><button type="button" id="themeResetBtn">恢复默认</button></div>';
    document.body.appendChild(pop);
    btn.addEventListener('click', function (e) {
      e.stopPropagation();
      pop.classList.toggle('on');
    });
    pop.addEventListener('click', function (e) {
      var pb = e.target.closest('[data-preset]');
      if (pb) { QuantTheme.setPreset(pb.getAttribute('data-preset')); closePop(); return; }
      if (e.target.id === 'themeResetBtn') { QuantTheme.reset(); closePop(); return; }
    });
    pop.addEventListener('input', function (e) {
      var inp = e.target;
      if (inp && inp.matches('input[type=color][data-key]')) {
        QuantTheme.setCustom(inp.getAttribute('data-key'), inp.value);
      }
    });
    document.addEventListener('click', function (e) {
      if (pop.classList.contains('on') && !pop.contains(e.target) && !btn.contains(e.target)) closePop();
    });
    document.addEventListener('keydown', function (e) { if (e.key === 'Escape') closePop(); });
    syncSwitcher();
  }
})();
