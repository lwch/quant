/* 公共顶部标题栏与彩色图标（五页统一，日报对比为报告页子入口）
 * 用法：在 <head> 引入 /header.css，在 <body> 开头引入本文件；
 * 可选在之前设置 window.HEADER = {title, sub, icon, pill} 定制标题与状态胶囊。
 */
(function () {
  'use strict';

  var ICONS = {
    'ic-kline': `<path fill="#546E7A" d="M38 4h2v20h-2zM15 7h2v17h-2zM8 27h2v17H8zm20-8h2v22h-2z"/>
  <path fill="#4CAF50" d="M36 7h6c1.1 0 2 .9 2 2v10c0 1.1-.9 2-2 2h-6c-1.1 0-2-.9-2-2V9c0-1.1.9-2 2-2m-23 3h6c1.1 0 2 .9 2 2v7c0 1.1-.9 2-2 2h-6c-1.1 0-2-.9-2-2v-7c0-1.1.9-2 2-2"/>
  <path fill="#F44336" d="M6 30h6c1.1 0 2 .9 2 2v7c0 1.1-.9 2-2 2H6c-1.1 0-2-.9-2-2v-7c0-1.1.9-2 2-2m20-8h6c1.1 0 2 .9 2 2v12c0-1.1-.9-2-2-2h-6c-1.1 0-2-.9-2-2V24c0-1.1.9-2 2-2"/>`,
    'ic-radar': `<path fill="#CFD8DC" d="M38.4 13L24.1 6.4L4.6 12.1l8.8 13.2l-2.2 15.1h22.7l6.6-13.3zm-6.3 24.5H14.7l1.8-12.9l-7.1-10.7l14.5-4.3L35.6 15l1.8 11.7z"/>
  <g fill="#00BCD4"><circle cx="24" cy="8" r="4"/><circle cx="37" cy="14" r="4"/><circle cx="39" cy="27" r="4"/><circle cx="7" cy="13" r="4"/><circle cx="13" cy="39" r="4"/><circle cx="15" cy="25" r="4"/><circle cx="33" cy="39" r="4"/></g>`,
    'ic-report': `<path fill="#00BCD4" d="M37 18h6v24h-6zm-8 8h6v16h-6zm-8-4h6v20h-6zm-8 10h6v10h-6zm-8-4h6v14H5z"/>
  <g fill="#3F51B5"><circle cx="8" cy="16" r="3"/><circle cx="16" cy="18" r="3"/><circle cx="24" cy="11" r="3"/><circle cx="32" cy="13" r="3"/><circle cx="40" cy="9" r="3"/><path d="m39.1 7.2l-7.3 3.7l-8.3-2.1l-8 7l-7-1.7l-1 3.8l9 2.3l8-7l7.7 1.9l8.7-4.3z"/></g>`,
    'ic-wechat': `<circle fill="#07C160" cx="24" cy="24" r="20"/>
  <path fill="#FFFFFF" d="M20.6 13.5c-6.4 0-11.6 4.2-11.6 9.4 0 3 1.6 5.7 4.2 7.4l-1 3.8 4.2-2.1c1.3.4 2.8.6 4.2.6.5 0 1 0 1.5-.1-.3-.9-.5-1.9-.5-2.9 0-5 4.7-9.1 10.5-9.1.4 0 .8 0 1.2.1-1.2-4.2-6-7.1-12.7-7.1z"/>
  <path fill="#E8FFF1" d="M31.2 21.5c-5.2 0-9.4 3.4-9.4 7.6s4.2 7.6 9.4 7.6c1.2 0 2.4-.2 3.5-.5l3.3 1.7-.8-3c2.1-1.4 3.4-3.5 3.4-5.8 0-4.2-4.2-7.6-10-7.6z"/>
  <g fill="#07C160"><circle cx="16.8" cy="21" r="1.3"/><circle cx="23" cy="21" r="1.3"/><circle cx="27.8" cy="28" r="1.1"/><circle cx="34.2" cy="28" r="1.1"/></g>`,
    'ic-settings': `<g fill="#607D8B">
    <rect x="20.5" y="2" width="7" height="11" rx="1.2"/>
    <rect x="20.5" y="35" width="7" height="11" rx="1.2"/>
    <rect x="2" y="20.5" width="11" height="7" rx="1.2"/>
    <rect x="35" y="20.5" width="11" height="7" rx="1.2"/>
    <rect x="20.5" y="2" width="7" height="11" rx="1.2" transform="rotate(45 24 24)"/>
    <rect x="20.5" y="35" width="7" height="11" rx="1.2" transform="rotate(45 24 24)"/>
    <rect x="2" y="20.5" width="11" height="7" rx="1.2" transform="rotate(45 24 24)"/>
    <rect x="35" y="20.5" width="11" height="7" rx="1.2" transform="rotate(45 24 24)"/>
  </g>
  <circle fill="#607D8B" cx="24" cy="24" r="14"/>
  <circle fill="#CFD8DC" cx="24" cy="24" r="10.5"/>
  <circle fill="#00BCD4" cx="24" cy="24" r="7.5"/>
  <circle fill="#FFFFFF" cx="24" cy="24" r="3"/>`,
    'ic-clock': `<circle fill="#FFC107" cx="24" cy="24" r="20"/>
  <circle fill="#FFF8E1" cx="24" cy="24" r="15"/>
  <path fill="#546E7A" d="M22.5 11h3v14h-3z"/>
  <path fill="#00BCD4" d="M23 22.5h11v3H23z"/>
  <circle fill="#F44336" cx="24" cy="24" r="2.6"/>`,
    'ic-palette': `<path fill="#FFC107" d="M24 4C12.95 4 4 12.95 4 24s8.95 20 20 20c2.2 0 4-1.8 4-4 0-1.1-.45-2.1-1.17-2.83-.73-.73-1.18-1.73-1.18-2.84 0-2.2 1.8-4 4-4h3.7C36.8 30.3 44 23.1 44 14.3 44 8.35 34.8 4 24 4z"/>
  <circle fill="#F44336" cx="13" cy="21" r="3.2"/>
  <circle fill="#00BCD4" cx="18" cy="12.5" r="3.2"/>
  <circle fill="#4CAF50" cx="29" cy="12.5" r="3.2"/>
  <circle fill="#9C27B0" cx="37" cy="19.5" r="3.2"/>
  <circle fill="#FFFFFF" cx="17.5" cy="32" r="2.8"/>`,
    'ic-compare': `<rect fill="#00BCD4" x="3" y="8" width="16" height="32" rx="2.5"/>
  <g fill="#E1F5FE"><rect x="6" y="13" width="10" height="2.2" rx="1"/><rect x="6" y="18" width="10" height="2.2" rx="1"/><rect x="6" y="23" width="7" height="2.2" rx="1"/><rect x="6" y="31" width="10" height="2.2" rx="1"/><rect x="6" y="35" width="8" height="2.2" rx="1"/></g>
  <rect fill="#FFC107" x="29" y="8" width="16" height="32" rx="2.5"/>
  <g fill="#FFF8E1"><rect x="32" y="13" width="10" height="2.2" rx="1"/><rect x="32" y="18" width="10" height="2.2" rx="1"/><rect x="32" y="23" width="7" height="2.2" rx="1"/><rect x="32" y="31" width="10" height="2.2" rx="1"/><rect x="32" y="35" width="8" height="2.2" rx="1"/></g>
  <circle fill="#7E57C2" cx="24" cy="24" r="5.2"/>
  <path fill="#FFFFFF" d="M24 20.4l2.7 3.1h-1.6v3.6h-2.2v-3.6h-1.6z"/>`
  };

  var NAVS = [
    {href: '/',        icon: 'ic-kline',    label: '回测系统'},
    {href: '/bull',    icon: 'ic-radar',    label: '牛市雷达'},
    {href: '/report',  icon: 'ic-report',   label: '区间报告'},
    {href: '/settings',icon: 'ic-settings', label: '设置'}
  ];

  var DEFAULTS = {
    '/':         {title: 'ETF 量化交易系统', sub: 'ETF QUANT BACKTEST · 本地引擎', icon: 'ic-kline'},
    '/bull':     {title: '牛市雷达', sub: 'BULL RADAR · 260 日线靠近扫描', icon: 'ic-radar'},
    '/report':   {title: 'ETF 区间涨跌报告', sub: 'ETF QUANT INTERVAL REPORT · 自动生成', icon: 'ic-report'},
    '/compare':  {title: '日报对比', sub: 'DAILY REPORT COMPARE · 多份同步滚动', icon: 'ic-compare'},
    '/settings': {title: '设置', sub: 'SETTINGS · 微信推送、定时任务与全局配置', icon: 'ic-settings'}
  };

  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"]/g, function (c) {
      return {'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;'}[c];
    });
  }
  function use(id, cls) {
    return '<svg class="' + cls + '" viewBox="0 0 24 24"><use href="#' + id + '"/></svg>';
  }

  var path = location.pathname.replace(/\/+$/, '') || '/';
  var cfg = Object.assign({}, DEFAULTS[path] || {
    title: document.title || 'ETF 量化交易系统',
    sub: 'ETF QUANT · ' + (path.split('/').pop() || 'HOME').toUpperCase(),
    icon: 'ic-settings'
  }, window.HEADER || {});

  var symbols = Object.keys(ICONS).map(function (id) {
    return '<symbol id="' + id + '" viewBox="0 0 48 48">\n' + ICONS[id] + '\n</symbol>';
  }).join('\n');

  var navHtml = NAVS.map(function (n) {
    return '<a class="nav' + (n.href === path ? ' on' : '') + '" href="' + n.href + '">'
      + use(n.icon, 'ico') + esc(n.label) + '</a>';
  }).join('')
    + '<button class="theme-btn" id="themeBtn" type="button" title="切换主题" aria-label="切换主题">'
    + use('ic-palette', 'ico') + '</button>';

  var html =
    '<svg xmlns="http://www.w3.org/2000/svg" style="position:absolute;width:0;height:0;overflow:hidden" aria-hidden="true">\n'
    + '<!-- Icons8 Flat Color Icons (MIT License, https://icons8.com/icons/set/flat-color) -->\n'
    + symbols + '\n</svg>\n'
    + '<header>\n  <div class="hd">\n    <div class="brand">\n'
    + '      <div class="logo">' + use(cfg.icon || 'ic-settings', '') + '</div>\n'
    + '      <div><h1>' + esc(cfg.title) + '</h1><div class="sub">' + esc(cfg.sub) + '</div></div>\n'
    + '    </div>\n    <div class="hd-right">\n'
    + (cfg.pill || '') + '\n'
    + '      <div class="nav-group">' + navHtml + '</div>\n'
    + '    </div>\n  </div>\n</header>';

  document.body.insertAdjacentHTML('afterbegin', html);
  // 实时发布标题栏高度，供各页吸顶元素对齐（响应式换行时自动跟随）
  var hdr = document.querySelector('header');
  function syncHeaderHeight() {
    if (!hdr) return;
    document.documentElement.style.setProperty('--hd-h', Math.round(hdr.getBoundingClientRect().height) + 'px');
  }
  syncHeaderHeight();
  if (window.ResizeObserver) new ResizeObserver(syncHeaderHeight).observe(hdr);
  window.addEventListener('resize', syncHeaderHeight);
  if (window.QuantTheme && window.QuantTheme.initSwitcher) window.QuantTheme.initSwitcher();
})();
