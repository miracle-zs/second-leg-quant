# Product

<!-- impeccable:product-schema 1 -->

## Platform

web

## Users

加密货币主流永续合约主观量化交易员（桌面端大屏盯盘为主，兼顾移动端巡检持仓与风控）。核心任务是在 BTC / ETH / ZEC 等深度充足、趋势流畅的核心标的上执行多空双向顺势交易：利用多周期结构与 ADX/ER 过滤震荡杂波，用 15m 对数趋势线捕捉精准突破/跌破入场，并以 1h 收盘破线止损与 1h ATR 动态移动保本严守纪律。

## Product Purpose

「主流趋势双向风控系统（v4.0）」是一套面向币安 USDⓈ-M 核心永续合约的多周期趋势监控、多空对称实盘风控预警与账户绩效复盘终端。帮助交易员远离高控盘微盘山寨币，在主流流畅趋势标的的双向波动中稳定执行纪律。

## Positioning

放弃 `< $30M` 微盘山寨与 CMC API 强依赖，转为可配置核心白名单（默认 `BTCUSDT,ETHUSDT,ZECUSDT`），串联「4h/1h EMA(5/10) + ADX/ER 流畅度定势」与「TradingView 云端布局（`ig0LuDL8`）15m 对数趋势线多空双向入场 + 1h 收盘破线止损（1h 线优先 / 15m 线兜底）+ 入场 1h ATR(14) 自动计算移动保本」。

## Operating Context

- **日常工作流**：在「策略驾驶舱（`index.html`）」一眼扫视 BTC / ETH / ZEC 四周期方向、1h ATR% 与自动保本预估、ADX/ER 流畅度；在 `TREND_LONG/SHORT` 或 `PULLBACK` 阶段进入 TV `15m` 图顺势画对数线；后台守护进程仅在两类开单信号（`4h/1h/15m/5m/1m` 五周期 `EMA5/EMA10` 共振，以及 `15m` 趋势线实体突破/跌破）出现时推送入场提醒，并同步币安实盘多空持仓在 `1h` 收盘确认防守线止损、每 `10s` 按 `1h ATR` 巡检移动保本；在「账户数据分析（`account.html`）」查看多空全受控持仓进度与分标的/多空绩效归因。
- **使用环境**：长时间盯盘环境，对等宽数字对齐（`tabular-nums`）、多空方向区分度及高对比度可读性要求高。

## Capabilities and Constraints

- **三页核心终端**：`web/index.html`（策略驾驶舱）、`web/account.html`（账户数据分析与多空风控看板）、`web/playbook.html`（双向趋势战法手册）。
- **零前端构建框架架构**：纯静态 HTML 外壳 + 原生 JavaScript + 预编译 `tailwind.css` 与 `styles.css` + 本地固化 `vendor/chart.js`，由 `scripts/account_dashboard_api.py` 统一托管静态资源与同源 `/api/*` 接口。
- **安全边界**：实盘只读同步 + Server 酱推送预警（无自动下单接口）；LONG 与 SHORT 双向持仓均纳入 1h 破线止损与 1h ATR 动态移动保本监控。

## Brand Commitments

- 系统名称：**主流趋势双向风控系统**
- 关联 TradingView 布局 ID：`ig0LuDL8`
