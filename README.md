# 主流趋势双向风控系统（v4.0）

专注于 **BTC / ETH / ZEC**（通过 `WATCHLIST_SYMBOLS` 自由增减的币安 USDⓈ-M 核心永续合约白名单，**零 CMC 外部付费 API 依赖**），通过 **15m / 1h / 4h / 1d 多周期 EMA(5/10) + ADX(14) + 效率比 ER(20)** 区分流畅单边趋势与震荡观望期，以 **TradingView 15m 对数趋势线实体收盘突破/跌破** 作为多空双向入场信号，以 **1h 收盘破线无条件止损 + 1h ATR(14) 动态移动保本锁利** 作为执行纪律。

---

## 核心交付终端

通过本地或反向代理运行 [`scripts/account_dashboard_api.py`](scripts/account_dashboard_api.py) 后访问对应页面（静态 HTML 壳直接存放在 `web/` 目录）：

1. **策略驾驶舱（[`web/index.html`](web/index.html) / `/`）**
   - 5 块趋势状态过滤 KPI 卡（全部核心标的、流畅多头区、流畅空头区、回踩蓄势区、震荡观望区；快捷键 `1-5`）。
   - 核心标的战术卡片矩阵（BTC / ETH / ZEC 同屏并排，直出四周期方向灯、`1h ATR%` 及自动保本预估、ADX/ER 流畅度、4h 资金费率、OI 持仓量及 `15m / 1h` 一键看图与 TV 画线直达）。
   - 前端 [`web/candidates.js`](web/candidates.js) 从 `api/candidates` 拉取快照（支持 `ETag` 与 30 秒 `api/candidate-version` 无刷新更新），每 60 秒经同源 `api/binance/*` 代理刷新实时行情与资费。
2. **账户数据分析与量化风控看板（[`web/account.html`](web/account.html) / `/account.html`）**
   - 展示双层 KPI 矩阵、4 组 Chart.js 图表、**LONG & SHORT 全覆盖在途持仓风控监控**（动态显示各仓位按入场 1h ATR 算得的保本进度条与 `1h` 破线止损状态）以及历史流水**按多空方向与标的归因**。
3. **双向趋势战法手册（[`web/playbook.html`](web/playbook.html) / `/playbook.html`）**
   - 系统化呈现主流币双向趋势四步法（4h/1h 定势、15m 双向画线、15m 实体突破/跌破入场、1h 破线止损与 1h ATR 动态保本）。

---

## 四重双向风控闭环与节拍

- **Feature 1（五周期趋势共振开单信号 · 每 1m 收盘+6s · 不含 1d）**：对白名单标的校验 `4h / 1h / 15m / 5m / 1m` 已收盘 K 线的纯 `EMA(5/10)` 方向，5 周期全多 → 推送做多信号，5 周期全空 → 推送做空信号（边缘触发，无时间冷却，不再推送趋势状态切换告警）。
- **Feature 2（15m 多空双向突破入场 + 15m 持仓警戒 · 每 15m 收盘+10s）**：自动按趋势线斜率区分方向——**下降线向上突破 → 做多开仓信号**；**上升线向下跌破 → 做空开仓信号**。同时对活跃持仓校验：① `15m` `EMA(5/10)` 破坏同向提醒；② `15m` 收盘严格穿越重回趋势线内发「假破位警戒」。
- **Feature 3（1h 强离场风控 · 每 1h 整点收盘+10s）**：同步币安实盘 **LONG & SHORT** 全部持仓（按 `(symbol, side)` 复合键隔离）；① 优先匹配 `1h` 防守线（未补画前自动回退 `15m` 线兜底），`1h` 收盘破线无条件硬止损；② `1h` `EMA(5/10)` 破坏持仓同向时发强烈离场警报。
- **Feature 4（1h ATR 动态移动保本 · 每 10s 实时巡检）**：开仓/均价变动时锁定入场 `1h ATR(14)%`：
  - 激活浮盈门槛：`clamp(ATR_1h% × 3.0, 1.5%, 8.0%)`
  - 保本锁利安全线：`min(clamp(ATR_1h% × 0.6, 0.3%, 2.0%), 0.5 × activation_pct)`
  - 多空对称追踪 `highest_price` / `lowest_price`，可选开启二级 `ATR_TRAIL_STEP_MULT` 移动追踪。

---

## 统一配置说明

```bash
cp .env.example .env
# 编辑 .env 填入 WATCHLIST_SYMBOLS / SERVERCHAN_SENDKEY / BINANCE_API_KEY / BINANCE_API_SECRET 等
```

支持参数列表详见 [`.env.example`](.env.example)。

---

## 常用命令

```bash
# 一键全量同步（核心观察池多周期+ATR扫描 + 账户分析 + 单次风控评测）
python3 scripts/sync_all.py

# 手动扫描观察池（支持 --symbols 临时覆盖）
python3 scripts/scan_second_leg_pool.py --database runs/account.sqlite3

# 启动看板 Web 与 JSON API 服务（默认监听 127.0.0.1:18083）
python3 scripts/account_dashboard_api.py --database runs/account.sqlite3 --port 18083

# 启动多空双向风控守护后台进程 (10s ATR保本 + 1m 五周期共振 + 15m 多空突破 + 1h 破线止损)
python3 scripts/trade_alert_daemon.py --daemon

# 手动录入 / 查看 / 平仓（支持 --side LONG|SHORT）
python3 scripts/trade_alert_daemon.py --add-pos BTCUSDT 95000 --side SHORT --amount 0.1
python3 scripts/trade_alert_daemon.py --list-pos
python3 scripts/trade_alert_daemon.py --close-pos BTCUSDT --side SHORT

# 重新编译前端静态 Tailwind CSS
npx -y tailwindcss@3 --content "./web/*.html,./web/*.js" -o web/tailwind.css --minify

# 运行完整测试套件
python3 -m unittest discover -s tests -p "test_*.py"
```
