# ETF 量化交易系统

面向 **A 股 ETF** 的量化研究与交易工具：行情获取与缓存、事件驱动回测、模拟盘信号、区间涨跌报告（自动日报 / 周报 / 月报）、牛市雷达与微信推送。提供 Web 页面与命令行两种使用方式。

> 仅用于量化研究与学习。历史回测不代表未来收益，不构成投资建议。

## 标的池

**系统不设强制白名单。** `quant/core/config.py` 的 `SECTOR_ETFS` 是默认标的池（首页标的池标签与默认行情集合的来源），任意场内 ETF / 场外开放式基金代码均可参与回测与模拟盘，行情按需从数据源抓取；场外基金自动识别（akshare 全市场基金列表，磁盘缓存 7 天，场内 ETF 前缀优先排除），简称由全市场列表官方名称兜底，池外 ETF 简称回退为代码本身显示。

默认标的池（3 只）：

| 代码 | 名称 | 角色 | 数据起点 |
|---|---|---|---|
| 159915 | 创业板ETF（易方达） | 成长风格，高波动进攻端 | 2011-12 |
| 512800 | 银行ETF（华宝） | 金融防御，低波动、与创业板相关性低 | 2017-08 |
| 016128 | 红利低波100基金（景顺长城联接A） | 场外指数基金，高抛低吸标的，按日净值申赎 | 2022-08-02 |

风控约束：单标的权重上限 100%（允许满仓单只，无杠杆）；个股止损 10%（按策略启用）；移动止盈回撤 15%、冷却 40 个交易日、高位门槛 15%（仅牛熊轮动）；目标权重偏离小于 2% 不交易。不设最多持仓数与组合回撤熔断。

## 快速开始

```bash
git clone <仓库地址>
cd quant
python3 -m pip install -r requirements.txt
python3 web.py --port 9000
# 浏览器打开 http://127.0.0.1:9000
```

- macOS 的 AirPlay 接收器会占用 5000 端口，因此默认使用 9000。
- HTTPS（可选）：`python3 web.py --port 9000 --ssl-certfile certs/fullchain.pem --ssl-keyfile certs/privkey.pem`
- `data/cache/` 与 `output/` 由程序生成（已加入 `.gitignore`）。首次运行会联网拉取行情并写入缓存。

## 功能总览

- **数据层**：东方财富前复权日线优先（akshare），限流时切换新浪未复权真实行情；本地 CSV 缓存全历史、按请求区间切片；两个源都失败且未禁用合成数据时生成合成演示数据（页面明确标注）。
- **回测引擎**：事件驱动，t 日收盘生成信号、t+1 日开盘成交；A 股 T+1；佣金万 2.5（最低 5 元）、滑点万 5、ETF 免印花税；场外基金按 T+1 日净值成交，申购费 0.12%，赎回费按持有自然日分段。
- **内置策略**：牛熊风格轮动、月末再平衡、基金高抛低吸；支持自定义策略注册。
- **多基准对照**：Web 回测页按本次回测实际用到的标的动态生成基准（等权买入持有 + 各标的满仓持有）；CLI / 报告沿用固定基准集合（等权买入持有、满仓创业板、满仓银行、满仓红利低波100）。
- **模拟盘**：输出最新持仓、次日目标权重与待执行订单，状态持久化到 JSON，不接真实交易接口。
- **区间报告**：自动生成日报 / 周报 / 月报，覆盖大盘、主线、板块、资金、风格、热力、雷达与轮动研判。
- **牛市雷达**：扫描全市场 ETF 中贴近 260 日年线的标的，且必须满足 MA5/20/60/120 多头排列或均线粘合（≤2%）硬性条件；支持日 / 周 / 月 / 季 K 线并叠加五条日线均线。
- **消息与定时**：支持企业微信群机器人、Server酱、PushPlus（一对一 / 一对多）、自定义 Webhook；Web 服务内置每日三项定时任务与日报自动存档（保留上限可在「每日日报自动存档」中调整），统一在设置页管理，所有配置修改后自动保存并立即生效。
- **全局配置**：场内 ETF 交易费率与参数、日报存档保留上限由服务端持久化（`data/global_config.json`），在设置页修改后自动保存并立即生效；场外基金交易费率自动抓取自天天基金，无需手工配置。主题外观保存在浏览器本地，五页共享 5 套预设与 7 项自定义配色，顶栏快捷切换。
- **日报对比**：并排查看多份自动存档的日报，滚动任意一份时其余按相同比例同步滚动。
- **PWA**：五个页面均可安装为手机全屏应用。

## 项目截图

截图为本地服务实际运行画面（日报示例，数据截至 2026-12-31，默认「深空科技」主题）。

### 回测页 `/`

策略与参数配置、ETF K 线（蜡烛 + 均线 + 成交量 + MACD）与净值 / 回撤对比；顶栏统一提供四页导航、主题切换与设置入口。

![回测页](docs/screenshots/backtest.png)

### 区间报告 `/report`

**大盘概览与研判**：8 大指数、量能 / 均线 / 分化 / 波动扩展指标、主要指数多周期表现表与「研判」。

![区间报告 · 大盘概览](docs/screenshots/report-overview.png)

**市场主线与研判**：KPI 概览、领涨 / 垫底方向明细、结构特征与「研判」。

![区间报告 · 市场主线](docs/screenshots/report-market.png)

**ETF 热力网格与研判**：全池涨跌热力瓦片，附分布、资金与色阶研判。

![区间报告 · 热力网格](docs/screenshots/report-heat.png)

**分享海报与离线存档**：大盘情况 / ETF 情况 / 轮动情况三块独立长图，支持点击放大、保存图片、下载离线 HTML 与打印长图。

![区间报告 · 分享海报](docs/screenshots/share-poster.png)

### 牛市雷达 `/bull`

扫描条件、命中统计、结果表（含「均线形态」列与离散度提示）及近 120 日走势迷你图。

![牛市雷达](docs/screenshots/bull-radar.png)

**详情 K 线与五条日线均线**：叠加 MA5 / MA20 / MA60 / MA120 / MA260，附当日涨跌与主力资金流、成交量与 MACD 副图，与均线形态硬条件同口径。

![牛市雷达 · 详情 K 线与均线](docs/screenshots/bull-kline-ma.png)

### 设置页 `/settings`

左右两栏 + 三个标签页（全局配置 / 微信配置 / 定时任务），默认打开全局配置。

**全局配置**：交易费率（佣金、最低佣金、印花税、滑点、初始资金、最小交易单位）保存在服务端并立即生效；场外基金交易费率自动抓取，无手工配置项。主题外观（5 套预设与 7 项自定义配色、实时预览）保存在浏览器本地，均支持一键恢复默认值。

![设置 · 全局配置](docs/screenshots/settings-theme.png)

| 微信推送配置 | 定时任务配置 |
|---|---|
| <img src="docs/screenshots/settings-wechat.png" alt="设置 · 微信配置" width="600"> | <img src="docs/screenshots/settings-tasks.png" alt="设置 · 定时任务" width="600"> |

**清朗浅色主题示例**：顶栏调色板按钮可一键切换，图表与页面配色同步跟随。

![主题 · 清朗浅色](docs/screenshots/theme-light.png)

### 移动端

区间报告与牛市雷达适配手机窄屏，均可安装为 PWA 全屏应用。

| 移动端 · 区间报告 | 移动端 · 牛市雷达 |
|---|---|
| <img src="docs/screenshots/mobile-report.png" alt="移动端 · 区间报告" width="300"> | <img src="docs/screenshots/mobile-bull.png" alt="移动端 · 牛市雷达" width="300"> |

## Web 页面

### 回测页 `/`

- 策略多选、参数编辑、回测区间、初始资金与风控参数；标的固定为默认标的池，单标的策略可通过参数指定任意场内 ETF / 场外基金。一键生成净值曲线、回撤曲线、策略对比表、每月持仓图与模拟盘信号。
- **K 线图**：运行回测后才显示，标签只列出本次回测实际用到的标的（成交记录或月度持仓权重 > 0）；前复权蜡烛图 + MA5/10/20/60/260 + 成交量 + MACD(12,26,9)，标出除息日、买卖点与调仓点，红涨绿跌；支持滚轮缩放与触摸板双指平移。
- **ETF 走势对比**：仅在回测用到至少两只标的时显示，取前两只按共同交易日归一化到 100 的双线对比与相对强弱副图。
- **每月持仓**：每月最后一个交易日的持仓快照（100% 堆叠柱状图）。
- **操作详情**：逐笔成交明细（日期、方向、成交价、前复权价、数量、金额、费用、卖出原因、持有天数、已实现盈亏），支持按标的筛选。
- **净值曲线基准**：随本次回测实际用到的标的自动生成（等权买入持有 + 各标的满仓持有），与 K 线标签口径一致；「超额(vs 基准)」以主基准（多标的取等权、单标的取满仓）为参照。
- 基准对照开关、调仓点标注开关；微信推送与每日定时任务已统一集中在设置页 `/settings`。

### 区间报告 `/report`

基于牛市雷达观察池（前复权）自动统计，**日报 = 近 1 个交易日、周报 = 近 5 个交易日、月报 = 近 20 个交易日**。期数切换按钮固定在吸顶顶栏，切换时按区块锚点保持当前区块与相对滚动位置。

自上而下的模块顺序：

1. **大盘概览**：8 个指数（上证、深证成指、创业板指、沪深300、科创50、中证500、中证1000、北证50）的区间涨跌、当日涨跌、成交额与 20 日线位置；扩展统计（两市成交额与增减、连续放大 / 萎缩天数、5 / 20 日均量倍数与分位、均线站位与多头排列、近 20 日指数分化、上证波动与回撤）；主要指数多周期表现表（当日 / 5 / 20 / 60 日、距 60 日高点、MA20 / MA60 偏离、多头排列）；附「研判」（多周期趋势、均线站位、量能、指数结构分化、波动与池内广度交叉验证）。指数日线主源为东方财富 K 线，不可达时自动切换腾讯日 K 备源并在标题标注来源；两源均失败时模块保留并提示暂无指数数据，不会静默消失。
2. **市场概览 · 主线**：平均 / 中位涨跌、涨跌家数与广度、创新高 / 新低、距年线偏离、观察池成交额、区间极值；主线概括、领涨前三与垫底方向明细（中位 / 均值、涨跌家数、内部分化、量能倍数、成交占比、创新高、代表 ETF、同周期主力资金）与结构特征；附「研判」。
3. **板块轮动 · 中位收益排行**：按板块内 ETF 中位涨跌幅排序的双向条形，逐行标注同周期板块主力净流入；右栏为近 10 日市场广度趋势。
4. **主力资金 · 板块净流入排行**：板块净流入双向条形 + 全池净流入汇总 + 标的净流入 / 净流出前 8。主源为东方财富 `ulist.np/get` 批量报价（f62 今日 / f164 5 日 / f174 10 日），东财不可达时降级为新浪当日全单净流入快照，并在页面标注口径。
5. **风格轮动 · 强弱象限与相对收益**：国证风格系列 + 沪深300 / 中证1000 四象限卡、价值 / 成长与大盘 / 小盘平衡条、大盘价值 vs 小盘成长净值与 RS 曲线（可切图 / 表）。窗口随周期切换：日报 25 日、周报 60 日、月报 120 日。
6. **ETF 涨跌热力网格**：红涨绿跌色阶（前 8 + 后 8 或全部），逐只标注同周期主力净流入；附「研判」。
7. **牛市雷达 · 年线信号**：年线上下方与各状态计数、命中清单；右栏为成交额 Top 10 及逐只主力资金。
8. **轮动研判 · 板块配置排序**：市场状态判定与结构风险点；超配 / 标配 / 低配三张板块配置卡（含资金、量能、广度、代表标的、驱动 / 风险标签与调整条件）；风格 × 板块交叉验证；轮动节奏与整体失效条件。

**分享与保存**：顶栏「分享」将报告拆为**大盘情况 / ETF 情况 / 轮动情况**三块独立海报（点击缩略图可放大、可切换黑白打印版），支持保存海报图片、复制文字摘要、微信 / 抖音 / 系统分享；「保存」导出自包含离线 HTML（无外链，可离线打开）。海报与离线存档固定使用深空配色，不受当前主题影响。

**主力资金周期口径**（按报告周期切换主指标）：

| 周期 | 主指标 | 副指标 |
|---|---|---|
| 日报 | 今日（f62） | 5 日（f164） |
| 周报 | 近 5 日（f164） | 今日（f62） |
| 月报 | 近 10 日（f174） | 5 日（f164） |

> 东财多日资金档位仅到 10 日，无 20 日档位；降级到新浪时只有当日快照，页面会标明「区间资金流暂不可用，当前为当日快照」。

**数据更新与刷新**

- 行情底层数据（观察池、200 只 ETF 日线、指数 K 线、分红 / 折算）由每日 **18:10** 的定时任务刷新；**18:00** 为每日模拟信号推送；**18:20** 自动保存当天日报为离线 HTML 存档。三项任务可在设置页「定时任务」中调整时间与开关，随 `web.py` 后台线程运行，每分钟检查一次；错过时重启后当天补跑一次，不重复执行。
- 报告结果在服务端内存缓存 **5 分钟**（`_REPORT_TTL=300`），指数 K 线与资金流另有 5 分钟缓存；页面「数据截至」为最新交易日，「生成」为本次计算时间。
- 浏览器页面不会自动轮询：同一页面会话内，三个周期各自只在首次切换时请求一次。**刷新页面**即可拿到新结果；需要立即强制重抓行情时调用 `/api/report?period=daily&refresh=1`。

### 牛市雷达 `/bull`

- **观察池**：全市场场内 ETF（约 1700 只，新浪目录）剔除货币 / 债券、跨境 / 海外 / QDII 与商品后，按近 20 日日均成交额取前 200 名；缓存 `data/cache/radar/_pool.json`，接口异常时回退 `config.BULL_RADAR_ETFS` 兜底池。
- **命中条件（硬性）**：`|close / MA260 − 1| ≤ 阈值`（默认 ±3%，可选 ±1% / ±2% / ±3% / ±5% / ±8%）**且**满足均线形态条件之一：`MA5/MA20/MA60/MA120 多头排列`（`close > MA5 > MA20 > MA60 > MA120`）或 `均线粘合`（`(max−min)/min ≤ 2%`）。按状态排序：即将上穿、刚站上年线、年线上方贴近、贴近年线（下方）；未通过均线形态的标的在「全部观察池」中标记为「均线未达标」。微信日报沿用同一命中口径。
- **列表与详情**：展示均线形态、20 日偏离变化、20 日动能、20 日均额与近 120 日迷你走势；点击行查看日 / 周 / 月 / 季 K 线（叠加 MA5 / MA20 / MA60 / MA120 / MA260，均为日线口径，与硬条件一致），附成交量与 MACD 副图、折算记录。
- **数据与复权**：行情独立缓存于 `data/cache/radar/`；对现金分红除息前复权（新浪 hfq.js 累计分红为主，东财分红送配页合并校验），自动识别份额折算（单日跌幅 > 20%）与份额合并（单日涨幅 > 25%）并按比例前复权；异常跳空写入忽略记录并在页面标注。分红记录与观察池按 TTL 自动刷新。
- **每日自动更新**：在设置页「定时任务」中配置执行时间（默认 18:10）、启用开关与错过补发，并「立即更新并推送」。

### 设置页 `/settings`：微信推送与每日定时任务

左右两栏 + 三个标签页（全局配置 / 微信配置 / 定时任务），全局运行参数、推送与调度集中管理；**页面无保存按钮，所有表单修改后经防抖自动保存并立即生效**（恢复默认、发送测试、立即执行等操作仍保留独立按钮）。

支持五种推送通道：企业微信群机器人 Webhook、Server酱 Turbo、PushPlus（一对一 / 好友）、PushPlus（一对多 / 群组）、自定义 Webhook。凭据保存在 `data/wechat_config.json`（权限 0600，不入库、不进镜像），页面只显示脱敏值。PushPlus 使用 `template=html` 卡片消息，其余通道使用 Markdown / 文本。

| 定时任务 | 默认时间 | 内容 |
|---|---|---|
| 每日模拟信号推送（`signal`） | 18:00 | 按最新交易日补抓标的行情后推送各策略持仓、目标权重与待执行订单 |
| 牛市雷达每日更新与日报（`bull`） | 18:10 | 重建观察池、刷新 200 只 ETF 日线 / 分红 / 折算，推送雷达日报（命中清单、新进 / 退出对比） |
| 每日日报自动存档（`report`） | 18:20 | 生成自包含离线日报 HTML 保存至 `output/reports/ETF区间报告-日报-YYYY-MM-DD.html`；文件名中的日期为**报告数据所在交易日**（`as_of`），而非保存当天，无需配置推送通道；每次存档后自动滚动清理，仅保留最近 100 份（可在该任务卡片中调整，环境变量 `REPORT_ARCHIVE_KEEP` 提供初始值） |

- **日报存档保留上限**：在「每日日报自动存档」任务卡片中设置 1 ~ 1000 份，修改后自动保存并即时提交，默认值来自环境变量 `REPORT_ARCHIVE_KEEP`（默认 100）；通过 `POST /api/global-config` 提交 `{"archive": {"keep": N}}` 并持久化到 `data/global_config.json`，`quant/reports/archive.py` 的 `prune_archives()` 每次存档时通过 `config.archive_config()` 读取当前上限，**修改后立即生效，无需重启服务**。
- 后台线程随 Web 服务启动，不依赖外部 cron 或 WorkBuddy 自动化；三项任务独立开关、时间与执行历史，支持手动执行、归档下载与清理。
- 配置保存在 `data/scheduler_config.json`（Docker 下位于 `/app/config/scheduler_config.json`，可用 `SCHEDULER_CONFIG_PATH` 覆盖）；默认值在 `quant/service/scheduler.py` 的 `DEFAULT_CONFIG`，页面时间输入框默认值与之一致。
- 页面或接口可改时间、运行状态查询与手动执行：`GET/POST /api/scheduler`、`POST /api/scheduler/run`（`{"task":"signal"|"bull"|"report"}`）。
- 已存档日报在设置页「定时任务」中列出，支持下载、并排对比、逐份删除与清空全部；列表按数据日期倒序、每页 12 份分页展示。`/api/report/archive` 支持 `?page=1&size=20` 服务端分页（不传参数返回全量并附带 `total/page/size/pages`）；清理接口：`DELETE /api/report/archive/<filename>`（单删）、`DELETE /api/report/archive`（清空）。

### 日报对比页 `/compare`

并排查看每天自动保存的离线日报：`/api/report/archive` 读取存档清单，按日期芯片勾选（默认最近 2 份，芯片每页 16 份分页、跨页保留选中，单次最多同时对比 6 份；桌面最多两行、窄屏单行横向滚动，顶部高度不随存档总量增长），以同源 iframe 内联渲染完整日报（`/api/report/archive/<filename>?inline=1`）。滚动任意一份时，其余各列按滚动进度比例同步到相同位置，支持开关同步、自动 / 2 / 3 / 4 列布局（每行排 N 列、超出换行，窄屏按最小列宽自动收敛，不产生横向滚动或半截列）、单份新窗口打开与下载。入口位于区间报告页工具栏的「日报对比」按钮与设置页存档列表的「并排对比」链接，后者可通过 `?files=` 预选指定日报。对比页工具栏「清理存档」面板同样分页（每页 12 份），支持逐份删除或清空全部存档，删除后当前对比列自动同步。

### 全局配置（交易费率 + 主题外观）

设置页「全局配置」tab 分为两块：交易费率由服务端持久化保存，主题外观保存在浏览器本地；两块均无保存按钮。

- **主题外观**：五页共享 `web/js/theme.js` 主题系统；顶栏调色板按钮可快速切换 5 套预设主题（深空科技 / 深海蓝 / 星云紫 / 松林绿 / 清朗浅色）并自定义 7 项基础配色，设置页提供预设卡片、取色器与实时预览。配置保存在当前浏览器 `localStorage`，不上传服务器；五页与跨标签页实时同步，不同浏览器/设备各自独立。ECharts 图表随主题重绘，分享海报与离线日报存档仍固定使用深空配色。
- **交易费率与参数（场内 ETF）**：以 `quant/core/config.py` 的 `TRADE_CONFIG` 为默认值，可在页面修改佣金费率、单笔最低佣金、印花税、单边滑点、初始资金与最小交易单位并持久化保存在 `data/global_config.json`（Docker 下位于 `/app/config/global_config.json`，可用 `GLOBAL_CONFIG_PATH` 覆盖；权限 0600，不入库），通过 `GET/POST /api/global-config` 读取或更新（`{"trade": {...}}`）。回测、基准、模拟盘与定时推送统一通过 `config.trade_config()` 读取，**修改后自动保存并立即生效，无需重启服务**。成交价（t+1 日开盘）与信号价（t 日收盘）为防未来函数的固定口径，不可修改；场内佣金/滑点不适用于场外基金。

- **费率自动抓取（免手工配置）**：任意场外基金无需注册，回测/模拟盘时自动从天天基金 F10 费率页（`fundf10.eastmoney.com/jjfl_{code}.html`）拉取真实费率——申购费取最小金额档、有平台优惠费率时优先采用优惠费率（与实际成交一致），赎回费按持有自然日分档转换为引擎的 FIFO 分段语义，销售服务费率一并抓取仅作对照展示。实现见 `quant/core/fund_fee_fetch.py`：抓取结果缓存在 `data/cache/fund_fees/{code}.json`（30 天刷新，抓取失败回退过期缓存，再失败则回退份额类别默认费率，**任何网络异常都不会阻塞回测**）。引擎通过 `config.fund_fee_config()` 读取生效费率，按 FIFO 卖出份额的实际持有自然日匹配赎回费分段；场外基金按 T+1 日净值成交，不计佣金、印花税与滑点，销售服务费已逐日计入净值，不重复扣减。
- **回测参数持久化**：每次回测成功后自动将策略参数（如牛熊标的、高抛低吸操作标的）、风控参数与初始资金保存到 `global_config.json` 的 `backtest` 分组；刷新回测页自动恢复上次参数，每日定时模拟盘通过 `config.effective_strategy_params()` / `effective_risk_config()` / `effective_initial_capital()` 沿用最新参数，无需重新配置。点击「恢复默认」会清除这份已保存参数，回测页与每日模拟盘同步回到内置默认。

### 手机安装（PWA）

页面提供 `/manifest.webmanifest`、`/sw.js` 与应用图标；Service Worker 只缓存静态资源，页面与 `/api/*` 始终直连网络。安装需要 HTTPS 或 localhost。

- **局域网 HTTP（Chrome 标志）**：打开 `chrome://flags/#unsafely-treat-insecure-origin-as-secure`，填入访问地址（如 `http://192.168.1.10:9000`）并启用，重启 Chrome 后菜单选择「安装应用」。
- **Tailscale HTTPS（推荐）**：生成可复用 Auth Key 写入项目根目录 `.env` 的 `TS_AUTHKEY`，执行 `docker compose --profile tailscale up -d --build`，手机安装 Tailscale 并登录同一账号后访问 `https://quant-etf.<tailnet名>.ts.net` 安装。

## 数据来源、复权与口径

- **回测行情**：东方财富（akshare `fund_etf_hist_em`，前复权）优先；限流或失败时切换新浪（`fund_etf_hist_sina`，未复权）。本地缓存 `data/cache/*.csv`，`_sources.json` 记录每只标的来源；需要刷新时删除对应 CSV 与 `_sources.json`。
- **现金分红与拆分**：未复权行情下，除息日按 `config.ETF_DIVIDENDS` 将现金分红计入现金并下调成本价与峰值；份额拆分 / 合并按 `config.ETF_SPLITS` 调整持仓份额、成本与峰值（真实份额口径）；FIFO 盈亏配对支持跨拆分日换算。
- **前复权展示**：`data.to_qfq()` 处理现金分红，`data.apply_splits()` 处理份额拆分，均保持最新价不变；K 线与均线 / MACD 在此价格上计算。回测按未复权实际成交，操作详情另给同日前复权价，与 K 线坐标一致。
- **场外基金 016128**：按日净值申赎；20 次分红由「累计净值 − 单位净值」日增量反推，以分红再投复权净值体现，不重复计入现金；管理费 0.50% + 托管费 0.10%/年已含在净值中。
- **合成数据**：仅在真实源全部失败且未禁用时生成，页面顶部醒目提示，不可用于投资决策。
- **缓存清理**：删除 `data/cache/` 下对应文件即可强制重抓；`data/cache/radar/` 为牛市雷达独立缓存。

## 内置策略

### 牛熊风格轮动（`cycle_rotation`）

创业板 ETF 收盘价站上 N 日移动均线（默认 260 日，约一年交易日）视为牛市、满仓创业板；跌破均线（可按 `buffer` 设缓冲带）转为熊市，切换至银行 ETF 防御；防御标的上市前转熊则空仓。每 `rebalance_days`（默认 5）个交易日检查一次。

**入场质量过滤（默认开启）**：新建仓创业板时要求近 20 日年线斜率 ≥ `slope_min`（默认 0，即走平或向上）且价格高于年线不超过 `gap_max`（默认 10%）；已持仓不受影响。可在页面取消勾选「启用入场质量过滤」关闭。

**移动止盈（默认开启，仅轮动）**：逐日追踪持仓期最高收盘价，处于盈利且从峰值回撤 ≥ 15%、现价高于年线 15% 以上时，次日开盘卖出并切换到防御端，40 个交易日内禁止买回；防御标的未上市时空仓。

| 页面中文名 | 参数 key | 默认 | 说明 |
|---|---|---|---|
| 牛熊分界均线（日） | `ma_window` | 260 | 判断牛熊的均线周期 |
| 转熊缓冲带 | `buffer` | 0.0 | 跌破年线 ×(1 − buffer) 才确认转熊 |
| 牛市标的 | `bull_code` | 159915 | 牛市满仓持有的 ETF |
| 熊市标的 | `bear_code` | 512800 | 熊市切换持有的 ETF |
| 状态检查频率（交易日） | `rebalance_days` | 5 | 每隔几个交易日检查一次状态 |
| 年线斜率下限（入场过滤） | `slope_min` | 0.0 | 0 = 须走平 / 向上；-1 = 关闭 |
| 追高上限（高于年线比例） | `gap_max` | 0.10 | 10 = 关闭 |

### 月末再平衡（`monthly_rebalance`）

每个交易日历的**最后一个交易日**收盘后，将两只 ETF 调回固定目标权重（默认创业板 50% / 银行 50%），次月首个交易日开盘执行；月内其余交易日不调仓。策略通过 `is_rebalance_day(date, dates)` 钩子用完整交易日历判断月末，不使用行情未来函数。

该策略不做止损（机械再平衡遵循高抛低吸），买入与卖出共用对称的 2% 最小调仓偏离阈值。

| 页面中文名 | 参数 key | 默认 | 说明 |
|---|---|---|---|
| 成长端标的 | `bull_code` | 159915 | 成长风格 ETF |
| 防御端标的 | `bear_code` | 512800 | 防御风格 ETF |
| 成长端目标权重 | `weight_bull` | 0.5 | 每次再平衡的成长端目标比例 |
| 防御端目标权重 | `weight_bear` | 0.5 | 每次再平衡的防御端目标比例 |

### 红利低波100高抛低吸（`dividend_swing`）

只操作 `016128 红利低波100基金`，按净值相对 240 日均线的偏离度分档加减仓：

1. 偏离度 `bias = close / MA(ma_window) − 1`（仅用决策日及之前数据）。
2. `bias` 在 `[low_bias, high_bias]`（默认 −3% ~ +10%）线性映射到 `[max_weight, min_weight]`（默认 100% ~ 40%）。
3. 目标仓位按 `step`（默认 20%）离散为五档，并叠加 `hysteresis`（默认 0.02）档位滞回带与 2% 最小调仓偏离阈值，降低均线附近换手。
4. 保留 40% 底仓不清仓，持续参与分红再投；场外基金按 T+1 净值成交，申购费 0.12%，赎回费按 FIFO 持有自然日分段（< 7 日 1.5%、7~30 日 0.3%、≥ 30 日 0）。

| 参数 | key | 默认值 | 说明 |
|---|---|---|---|
| 操作标的 | `code` | 016128 | 内置场外基金 |
| 锚定均线 | `ma_window` | 240 | 偏离度参考均线（交易日） |
| 低位满仓偏离度 | `low_bias` | -0.03 | 低于均线 3% 加至最高仓位 |
| 高位减仓偏离度 | `high_bias` | 0.10 | 高于均线 10% 减至最低仓位 |
| 高位底仓比例 | `min_weight` | 0.4 | 最多减到 40% 仓位 |
| 低位最高仓位 | `max_weight` | 1.0 | 满仓 |
| 仓位档位步长 | `step` | 0.2 | 每次加减 20% 仓位 |
| 档位切换滞回 | `hysteresis` | 0.02 | 偏离度越过边界 ±2% 才换档，0 = 关闭 |
| 评估频率 | `rebalance_days` | 1 | 每日收盘评估 |

### 回测基准与当前表现

基准由 `benchmarks.py` 独立运行，不注册到策略列表：`equal_weight`（等权创业板 / 银行，季度再平衡，默认主基准）、`all_growth`（满仓创业板）、`all_defensive`（满仓银行）、`all_dividend_swing`（满仓红利低波100）。轮动与再平衡对照前三条，红利低波高抛低吸只对照满仓红利低波100；基准关闭所有主动风控，与策略共用引擎、成本、初始资金与 point-in-time 标的池。

**当前回测表现**（2012-01-04 ~ 2026-12-31，3645 个交易日，初始 100 万，含交易费用；以页面实测为准）：

| 对象 | 累计收益 | 年化 | 最大回撤 | 夏普 | 交易笔数 |
|---|---:|---:|---:|---:|---:|
| 牛熊风格轮动（策略） | +1909.35% | 23.05% | -30.21% | 0.89 | 27 |
| 月末再平衡（策略） | +219.66% | 8.37% | -45.46% | 0.41 | 121 |
| 等权买入持有（主基准） | +336.46% | 10.72% | -63.77% | 0.43 | — |
| 满仓创业板 | +217.91% | 8.32% | -69.58% | 0.35 | — |
| 满仓银行 | +82.48% | 4.25% | -27.89% | 0.22 | — |

**红利低波100高抛低吸 vs 满仓持有**（2022-08-02 ~ 2026-12-31，016128 成立以来，分红再投复权净值）：

| 指标 | 240 日高抛低吸 | 满仓红利低波100 |
|---|---:|---:|
| 累计收益 | +52.98% | +43.20% |
| 年化收益 | 10.48% | 8.78% |
| 最大回撤 | -10.85% | -13.27% |
| 夏普 | 0.84 | 0.56 |
| 索提诺 | 1.28 | — |
| 卡玛 | 0.97 | — |
| 交易笔数 / 费用 | 26 笔 / ¥5,347 | — |

> 以上为历史统计，实盘通常有折扣；均线策略在震荡市会反复穿越，防御标的存在事后选择偏差，参数在同一段历史上选出，需警惕失效风险。

## 配置与调优

所有参数集中在 `quant/core/config.py`：

| 配置项 | 作用 |
|---|---|
| `SECTOR_ETFS` | 默认标的池（换标的第一处）；`etf_name()` / `etf_short()` 动态生成标签与文案 |
| `DATA_CONFIG` | 起止日期（默认 2012-01-01 至当年末）、复权方式、缓存与合成降级开关 |
| `TRADE_CONFIG` | 交易费率与参数的**代码默认值**（初始资金、佣金、最低佣金、印花税、滑点、最小交易单位、成交价口径）；前 6 项可在设置页「全局配置」覆盖并持久化 |
| `DEFAULT_ARCHIVE_KEEP` / `ARCHIVE_CONFIG_META` | 日报存档保留上限的初始值（来自 `REPORT_ARCHIVE_KEEP`，默认 100）与校验范围；可在「每日日报自动存档」任务卡片中覆盖并持久化 |
| `BUILTIN_FUND_META` / `FUND_SHARE_CLASSES` | 内置场外基金基础信息（仅名称/成立日/份额类别，不含费率）与 A/B/C 份额类别默认费率（仅作自动抓取失败时的兜底，不可手工修改） |
| `fund_fee_fetch.py` | 场外基金费率自动抓取（天天基金 F10 费率页）：申购费（优先优惠费率）、按持有天数分档的赎回费、销售服务费；缓存 `data/cache/fund_fees/{code}.json`（30 天），失败静默回退 |
| `RISK_CONFIG` | 单标的上限、总仓位、止损、移动止盈、最小调仓偏离 |
| `STRATEGY_PARAMS` | 策略默认参数（换标的第二处：`bear_code` / `code`） |
| `STRATEGY_PARAM_META` | 参数中文名、提示与解释（仅用于展示） |
| `BENCHMARKS` / `PRIMARY_BENCHMARK` / `DEFAULT_BENCHMARK_KEYS` / `STRATEGY_BENCHMARKS` | 基准权重、默认主基准与按策略的对照集合 |
| `ETF_DIVIDENDS` / `ETF_SPLITS` | 现金分红与份额拆分事件表 |
| `BULL_RADAR_ETFS` | 牛市雷达观察池接口异常时的兜底池 |

## 新增策略

1. 在 `quant/core/strategies/` 下新建文件（如 `my_strategy.py`），继承 `Strategy`，设置唯一 `name`，实现 `generate(date, data, current_weights)`：

```python
class MyStrategy(Strategy):
    name = "my_strategy"

    def generate(self, date, data, current_weights=None):
        # data: {code: DataFrame}，索引已截断到 date（含），无未来数据
        # 返回 {code: target_weight}，权重和 <= 1
        return {"159915": 1.0}
```

2. 可选：在 `quant/core/config.py` 的 `STRATEGY_PARAMS` 中加同名默认参数，在 `STRATEGY_PARAM_META` 补充中文展示信息。
3. 在 `quant/core/strategies/__init__.py` 的 `STRATEGY_REGISTRY` 中注册：`STRATEGY_REGISTRY = {"my_strategy": MyStrategy}`。

注册后刷新页面或重跑命令行即可使用；策略可输出任意场内 ETF / 场外基金代码。

## 命令行

```bash
python3 cli.py data                                 # 检查数据源与标的池
python3 cli.py compare --with-sim                   # 多策略对比 + 模拟盘信号 + 报告
python3 cli.py backtest --strategy cycle_rotation   # 单策略回测
python3 cli.py sim --strategy cycle_rotation        # 生成模拟盘信号
```

| 命令 | 关键参数 | 说明 |
|---|---|---|
| `data` | `--codes --start --end` | 检查数据源与标的池，写入 `output/data_meta.json` |
| `backtest` | `--strategy --codes --start --end --output --no-synthetic` | 单策略回测并生成 `output/backtest_report.html` |
| `compare` | `--strategies --with-sim --output` | 多策略对比，默认跑全部已注册策略 |
| `sim` | `--strategy --state` | 生成模拟盘信号并写入状态文件 |

`--no-synthetic` 禁止合成数据降级：数据源失败时直接报错。

## REST API

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/health` | 健康检查 |
| GET | `/api/config` | 默认标的池、策略、参数与基准配置 |
| GET / POST | `/api/global-config` | 全局配置（POST 可组合提交 `{"trade": {...}}`、`{"archive": {"keep": N}}`） |
| GET | `/api/report?period=daily\|weekly\|monthly&refresh=1` | 区间报告数据（`refresh=1` 强制重抓行情） |
| GET | `/api/report/archive?page=1&size=20` | 日报存档清单（支持分页，不传参数返回全量） |
| POST | `/api/report/archive/run` | 手动生成并保存当天日报离线 HTML 存档 |
| GET | `/api/report/archive/<filename>?inline=1` | 下载或内联查看指定存档（`inline=1` 供对比页 iframe 使用） |
| DELETE | `/api/report/archive/<filename>`、`/api/report/archive` | 删除指定存档 / 清空全部存档 |
| GET | `/api/bull-radar?threshold=0.03&refresh=0` | 牛市雷达扫描结果 |
| GET | `/api/bull-radar/kline?code=515220&period=day\|week\|month\|quarter&bars=120` | 雷达标的 K 线（OHLCV、MA5/20/60/120/260、MACD、折算记录） |
| GET | `/api/bull-radar/detail?code=515220` | 雷达标的当日涨跌与主力资金流详情 |
| GET | `/api/bull-radar/table-stats` | 雷达观察池表格批量统计（当日涨跌与主力净流入） |
| GET | `/api/kline?code=159915&start=2019-01-01&end=2025-12-31` | 前复权 K 线、均线、MACD、分红事件 |
| POST | `/api/backtest` | 运行回测（结果含逐笔 `trades` 与 `monthly_holdings`，成功后保存参数） |
| POST | `/api/backtest/reset` | 清除已保存的回测参数并恢复内置默认 |
| POST | `/api/sim` | 生成模拟盘信号 |
| GET/POST | `/api/wechat` | 微信推送配置读取（脱敏）/ 保存 |
| POST | `/api/wechat/test` | 发送测试消息 |
| GET/POST | `/api/scheduler` | 定时任务状态与设置（`{"task":"bull"}` 指定雷达任务，默认 `signal`） |
| POST | `/api/scheduler/run` | 立即执行一次定时任务（`{"task":"bull"}` 会强制刷新雷达行情并推送日报） |

## 项目结构

```
quant/                        # 仓库根目录即工作目录，web.py / cli.py 为启动入口
├── web.py                    # 启动入口：python web.py --port 9000（实现见 quant/service/webapp.py）
├── cli.py                    # 启动入口：python cli.py <data|backtest|compare|sim>（实现见 quant/cli.py）
├── quant/                    # Python 包（按职责分层）
│   ├── core/                 # 核心层：数据、配置、策略与回测引擎
│   │   ├── config.py         # 默认标的池、交易 / 风控参数、策略参数、基准与分红拆分表
│   │   ├── data.py           # 行情获取、缓存、复权与降级
│   │   ├── dividends.py      # 现金分红与份额拆分事件处理
│   │   ├── strategies/       # 策略包：基类与内置策略，每个策略一个文件
│   │   │   ├── base.py              # Strategy 基类与通用工具
│   │   │   ├── cycle_rotation.py    # 牛熊风格轮动（创业板 ↔ 银行ETF）
│   │   │   ├── monthly_rebalance.py # 月末再平衡（创业板 + 银行ETF）
│   │   │   ├── dividend_swing.py    # 红利低波100高抛低吸
│   │   │   └── __init__.py          # 策略注册表 STRATEGY_REGISTRY 与 build_strategy
│   │   ├── benchmarks.py     # 多基准（固定权重买入持有）
│   │   ├── engine.py         # 回测引擎与模拟盘
│   │   └── analysis.py       # 绩效指标与交易统计
│   ├── reports/              # 报告层
│   │   ├── report.py         # 回测 HTML 研报
│   │   ├── market_report.py  # 区间报告数据层（日报 / 周报 / 月报）
│   │   ├── bull_radar.py     # 牛市雷达：观察池、年线偏离、复权还原、多周期 K 线、日报
│   │   └── archive.py        # 每日日报自动存档（自包含离线 HTML）
│   └── service/              # 服务层
│       ├── webapp.py         # Flask 后端与 REST API
│       ├── notify.py         # 微信推送通道与消息发送
│       └── scheduler.py      # 内置每日定时任务调度器
├── web/                      # 前端静态资源（对外 URL 保持不变）
│   ├── pages/                # HTML 页面
│   │   ├── index.html        # 回测页
│   │   ├── report.html       # 区间报告页（终端风格，适配手机）
│   │   ├── bull.html         # 牛市雷达页
│   │   ├── settings.html     # 设置页（全局配置、微信推送与定时任务）
│   │   └── compare.html      # 日报对比页（多份同步滚动）
│   ├── css/
│   │   ├── header.css        # 公共顶部标题栏样式
│   │   └── theme.css         # 公共主题外观样式
│   ├── js/
│   │   ├── header.js         # 公共顶部标题栏与彩色图标
│   │   ├── theme.js          # 主题切换与自定义配色（浏览器 localStorage 持久化）
│   │   └── echarts.min.js    # 本地 ECharts（离线可用）
│   ├── pwa/
│   │   ├── manifest.webmanifest  # PWA 清单
│   │   └── sw.js             # Service Worker
│   └── icons/                # PWA 图标
├── docs/screenshots/         # README 项目截图
├── data/cache/               # 行情缓存（radar/ 为雷达独立缓存，不入库）
├── output/                   # 回测报告与模拟盘状态（不入库）
├── Dockerfile
├── docker-compose.yml
└── serve-config.json         # Tailscale serve 反向代理配置
```

## Docker 部署

镜像基于 `python:3.13-slim`，pip 默认使用清华 TUNA 源，内置本地 ECharts，无需外网 CDN。`data/cache/` 被 `.gitignore` 忽略、不入库，因此从 Git 克隆构建的镜像不含行情缓存，首次回测与牛市雷达需联网抓取；若在本机直接构建，则会将本地 `data/cache` 一并打包进镜像。

```bash
docker compose up -d --build        # 启动后访问 http://localhost:9000
docker compose --profile tailscale up -d --build   # 同时启用 Tailscale HTTPS（需设置 TS_AUTHKEY）
docker compose logs -f
docker compose restart
docker compose down                 # 保留命名卷（配置、缓存与日报存档不丢）
docker compose down -v              # 同时删除命名卷（清除配置、缓存与存档，慎用）
```

**升级已有部署**：务必使用仓库最新的 `docker-compose.yml`（新增 `quant_reports` 卷与 `REPORT_ARCHIVE_DIR`），执行 `git pull && docker compose up -d --build` 即可，不要执行 `down -v`。旧版 `wechat_config.json` 与 `scheduler_config.json` 自动沿用，新增的日报存档任务默认 18:20 开启；雷达缓存版本升级后会自动重抓 200 只 ETF 日线 / 分红 / 折算，首次进入牛市雷达会偏慢。

- 命名卷（4 个）：
  - `wechat_config:/app/config` — 微信推送配置、`scheduler_config.json`（三项定时任务）与 `global_config.json`（交易费率与参数）
  - `quant_cache:/app/data/cache` — 行情与雷达独立缓存
  - `quant_output:/app/output` — 回测报告与模拟盘状态
  - `quant_reports:/app/reports` — 按数据日期命名的每日离线日报 HTML，可在设置页「定时任务」的已存档日报列表下载、并排对比或删除/清空
- 首次挂载空的 `quant_cache` 卷时，Docker 会把镜像内置缓存复制进卷；后续升级不会覆盖已有卷，缓存按版本号自动失效重抓。
- 环境变量：`PORT`（容器内固定 9000，宿主机端口可由 `.env` 的 `PORT` 调整）、`TZ`（默认 `Asia/Shanghai`）、`WECHAT_CONFIG_PATH`、`GLOBAL_CONFIG_PATH`（默认与微信配置同目录）、`SCHEDULER_CONFIG_PATH`（默认与微信配置同目录）、`REPORT_ARCHIVE_DIR`（默认 `/app/reports`）、`REPORT_ARCHIVE_KEEP`（日报存档保留份数的初始值，默认 100；设置页「每日日报自动存档」任务卡片可覆盖并持久化）。
- 手动构建：`docker build -t quant-etf .`；不通过 Compose 运行时请同时挂载 `/app/config`、`/app/data/cache`、`/app/output`、`/app/reports`，并设置 `REPORT_ARCHIVE_DIR=/app/reports`。
- 升级后自检：`docker compose ps` 查看健康状态，`docker compose exec quant-etf python -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:9000/api/health').read().decode())"`；在设置页确认三项任务与微信配置，手动执行一次 `report` 任务验证 `/app/reports` 中生成当天日报。

## 许可

本项目采用 **MIT License**，详见 [LICENSE](LICENSE)。

> **免责声明**：以上内容基于公开数据和量化分析，仅供参考，不构成投资建议。市场有风险，投资需谨慎。任何投资决策应结合个人风险承受能力、资金状况和投资目标独立判断，必要时咨询持牌专业机构。过往表现不预示未来收益。
