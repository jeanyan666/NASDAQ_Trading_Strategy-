# 技术设计文档（Technical Design Document · v3.0）

> 项目：纳指 ETF 量化盯盘工作台（`nasdaq_strategy`）  
> 版本：v3.0（两轮独立量化与代码审计全部闭环，参数冻结日期：`2026-12-17`）  
> 适用范围：A 股场内纳指 100 ETF 手工中频交易（纯现金空仓、无 API 交易）

---

## 1. 系统总体架构

工作台采用 **「本地 SQLite 离线优先 + 盘中轻量实时拉取」** 的单体分层架构，零外部数据库服务、零重型 Web 框架、零前端 CDN 依赖。

```mermaid
flowchart LR
    subgraph External["外部公开数据源"]
        FRED["美联储 FRED<br/>NASDAQ100 (40年)"]
        TQ["腾讯财经<br/>QQQ日K / A股ETF日K / 实时盘口"]
        EM["东财天天基金<br/>QDII官方净值 nav / acc_nav"]
    end

    subgraph Storage["本地存储、同步与备份层"]
        SYNC["sync_db.py<br/>美东16:05 + 北京15:05双收盘守卫<br/>断更自动补齐 / --bootstrap冷启动"]
        DB[("SQLite WAL<br/>nasdaq_workbench.db")]
        BAK["backup_restore.py<br/>WAL热备 + user_ledger.json"]
    end

    subgraph Core["计算与服务层"]
        ENG["strategy_engine.py<br/>48成员宽域集成 / 单位净值IOPV<br/>动态9基≥3000万 / 对称双口径回测"]
        SRV["server.py<br/>ThreadingHTTPServer (127.0.0.1:8788)"]
    end

    subgraph UI["前端交互层"]
        WEB["static/index.html<br/>驾驶舱 / 溢价雷达 / 4均线+双RV图 / 记账本"]
    end

    FRED --> SYNC
    TQ --> SYNC
    EM --> SYNC
    SYNC --> DB
    DB <--> BAK
    DB --> ENG
    TQ -. "盘中秒级现价 qt.gtimg.cn" .-> ENG
    ENG --> SRV
    DB <--> SRV
    SRV --> BAK
    SRV <--> WEB
```

---

## 2. v3.0 宽域真集成数学定义（已冻结）

针对第二轮审计指出的两大建模问题（① 窄域挑 `[100,120,150,200]` + `buf=1%` + `RV20` 属于围绕峰值挑邻域；② `{12%,15%,18%}` 对同一分母 `RV20` 做对称常数均值在 68.1% 交易日严格恒等于单点 `15%`），v3.0 重构为 **48 成员正交宽域集成**：

* **趋势层（4 均线 × 3 缓冲带 = 12 组状态机）**：
  $$
  N \in \{50, 100, 150, 200\}, \quad b \in \{0\%, 1\%, 2\%\}
  $$
  $$
  T_t = \frac{1}{12}\sum_{N}\sum_{b} S^{(N,b)}_t \in [0, 1]
  $$
* **波动率层（4 波动率估计窗口 @ 固定 15% 目标波动率）**：
  $$
  k \in \{10, 20, 40, 60\}, \quad \text{RV}_k(t) = \text{std}(r_{t-k+1},\dots,r_t)\sqrt{252}
  $$
  $$
  V_t = \frac{1}{4}\sum_{k \in \{10,20,40,60\}} \text{clip}\!\left(\frac{15\%}{\text{RV}_k(t)},\; 0,\; 1\right)
  $$
* **美股集成仓位**：$w^{\text{ens}}_t = T_t \cdot V_t$。
* **高溢价风控护栏（P2 平滑，仅作风险上限，不作预期 Alpha）**：
  $$
  w^{\text{cap}}_t = \begin{cases}
  1.0, & p_{\min} \le 4\% \\
  \text{clip}\!\left(1 - \dfrac{p_{\min} - 4\%}{12\%},\; 0.25,\; 1.0\right), & p_{\min} > 4\%
  \end{cases}
  $$
* **统一死区与换仓常量（全系统冻结）**：`FROZEN_DEADBAND = 0.10`、`FROZEN_SWAP_THRESH = 0.02`，统一在 A 股执行日历上对比**实际漂移持仓权重 `cur_w`** 触发调仓。

---

## 3. 两轮独立审计缺陷全量修复清单

| # | 审计发现的问题 | 级别 | v3.0 根治修复方案 |
| :-: | :--- | :---: | :--- |
| 1 | `sim_single_nav` 在 A 股长假期间用节后美股信号回乘整个假期收益 | **高（真实未来函数）** | 重写为 `_sim_nav_strict_causal()`：区间 `(D_{i-1}, D_i]` 的净值收益严格由 `D_{i-1}` 当天锁定的仓位（只看 `us_date < D_{i-1}`）承担，节后再按 `D_i` 信息调仓。 |
| 2 | 仅拦截美股未收盘 bar，未拦截 A 股 15:05 前盘中半根 K 线 | **高（数据污染）** | `sync_db.py` 新增 `is_ashare_bar_closed()`（`Asia/Shanghai` 15:05 守卫）与 `purge_unclosed_bars()`，彻底杜绝盘中残缺日线落库。 |
| 3 | 09:15–09:25 竞价前及周末用昨收 A 股现价 ÷ 今晨美股后 IOPV 算假溢价 | **高（实盘误触发）** | `compute_etf_radar_and_history()` 校验报价日期与时分（要求 `px_date > latest_qqq_date` 且 `HHMM >= 0925`）；未同步时自动将 IOPV 对齐到 `us_date < px_date` 并在页面弹出醒目黄色警示；SOP 调整为 `09:25–09:35`。 |
| 4 | v2.0 围绕峰值选 `[100..200]` + `buf=1%` + `RV20` 存在二次选择偏差 | **中（过拟合）** | 升级为 48 成员宽域集成（`SMA {50,100,150,200} × Buf {0,1,2%} × RV {10,20,40,60}`），2020–2026 收益波动比回落至合理的 0.87（非 99% 峰值），40 年最大回撤进一步降至 -20.72%。 |
| 5 | `{12%,15%,18%}` 常数分子均值在 68.1% 交易日与单点 15% 恒等 | **中（伪多样化）** | 删除常数分子三档平均，改为真正分散波动率估计窗口 `RV {10,20,40,60}` @ 15%。 |
| 6 | 美股 `QQQ` 60 天 `qfq` 增量覆写会在季度除息时制造 `t-60/t-61` 断层 | **中（数据断层）** | `sync_db.py` 比对重叠区间 `close` 漂移（`>0.05%`）或断更缺口，自动触发 `QQQ` 全量重拉（2011→今）。 |
| 7 | `split_mult` 不兼容未来现金分红，且断更 >40 天会漏检拆分 | **中（长期运维）** | `sync_db.py` 比对重叠区间 `qfq` 漂移（`>0.1%`）或断更缺口自动全量重拉并重建 `split_mult`（灵敏度降至 `max(0.4%, 0.0025/min_px)`，同时兼容拆分与现金分红）；并合并最新 `count=40` 确保当日 15:00 官方收盘不漏。 |
| 8 | 6.1Y 场内价加了 P2 但真实净值未加 P2，且三处死区基准不统一 | **中（口径不一）** | 6.1Y 场内价与真实净值施加完全相同的每日 `prem_cap_s` 序列；13.6Y、6.1Y（双口径）与实盘看板全部调用同一个 `should_rebalance_weight(tgt_w, cur_w, 0.10)`。 |
| 9 | 前端可改死区/换仓与回测脱钩、`single_120` 退出文案错误、图表缺均线、CLI 脚本脱节 | **低（一致性）** | 前端与 `server.py` 冻结死区与换仓阈值；修正 `single_120` `EXIT` 文案；主图按模式动态画 4 条集成均线与 `RV20/RV60` 固定 15% 线；`backtest_ashare.py` 和 `backtest_premium_guard.py` 改为直接调用 `strategy_engine.py` 读取 SQLite。 |

---

## 4. 数据库 Schema（SQLite WAL）

文件：`nasdaq_workbench.db`

| 表名 | 主键 | 核心字段 | 说明 |
| :--- | :--- | :--- | :--- |
| `etf_meta` | `code` | `code`, `fund_code`, `name`, `start_year`, `is_core_ndx100`, `note` | 9 只核心纳指 100 ETF + `sz159509` 警示观察 |
| `us_bars` | `(symbol, date)` | `open`, `high`, `low`, `close`, `volume` | 严格已收盘 `QQQ`（防季度除息断层）与 40 年 `FRED_NDX` |
| `etf_bars` | `(code, date)` | `open_qfq`, `close_qfq`, `open_raw`, `close_raw`, `high_raw`, `low_raw`, `volume`, `split_mult` | 严格已收盘 A 股日K + 正向累计精确复权因子 |
| `etf_nav` | `(fund_code, date)` | `nav`, `acc_nav` | 东财官方每日单位净值与累计净值 |
| `portfolio_state` | `id=1` | `cash_rmb`, `held_code`, `held_shares`, `strategy_mode`, `guard_mode`, `target_vol`, `swap_thresh`, `deadband`, `updated_at` | 用户持仓与策略模式（`swap_thresh=0.02`, `deadband=0.10` 冻结） |
| `trade_log` | `id` | `trade_date`, `action`, `code`, `shares`, `price`, `amount`, `prem_pct`, `note`, `created_at` | 真正的样本外手工调仓流水 |

---

## 5. REST API 协议（`server.py`）

默认监听 `http://127.0.0.1:8788`（`Cache-Control: no-store`）。

| Endpoint | 参数 / 请求体 | 返回说明 |
| :--- | :--- | :--- |
| `GET /` | — | 返回 `static/index.html` |
| `GET /api/health` | — | `{"ok": true, "db": "..."}` |
| `GET /api/dashboard` | `strategy_mode` (`ensemble`/`single_120`), `guard` (`P2`/`P1`/`none`), `target_vol`, `range`, `live` | 决策横幅、12组趋势投票、4窗口波动率、精确买卖股数、10只ETF溢价雷达（含 `prem_stale` 时间戳校验）、历史溢价与 QQQ 图表数据 |
| `GET /api/backtest` | `strategy_mode`, `guard`, `target_vol` | 13.6Y & 6.1Y 对称双口径（场内价 + 无假期前视真实净值）KPI、曲线与逐年表 |
| `POST /api/portfolio` | `{cash_rmb, held_code, held_shares, strategy_mode, guard_mode, target_vol}` | 更新持仓与模式（强制锁定冻结的死区与换仓阈值，自动刷新 `backups/user_ledger.json`） |
| `POST /api/sync` | — | 执行双收盘守卫、防除息/拆分断层与断更自动翻页净值补齐，自动清空回测缓存 |
| `POST /api/backup` | — | 执行 WAL 安全在线热备 `backups/nasdaq_workbench_*.db`（保留最近 30 份）并刷新 `backups/user_ledger.json` |
| `GET/POST/DELETE /api/trades` | 流水 CRUD | 样本外实盘跟踪记账（每次变更自动刷新 `backups/user_ledger.json`） |

---

## 6. 断更补抓、WAL 备份与跨机迁移设计

1. **零硬编码路径与便携启动**：所有 Python 模块通过 `os.path.dirname(os.path.abspath(__file__))` 动态定位项目根目录；`start_workbench.sh` 自动探测当前环境已安装 `pandas/numpy/requests` 的 Python 解释器；配套 `requirements.txt` 与 `.gitignore`，打包目录即可跨 Mac / Linux / Windows 直接运行。
2. **断更任意时长无缺口补抓（`sync_db.py`）**：
   * `us_bars`（QQQ）与 `etf_bars`：增量同步检测到断更缺口（新窗口首日晚于库内最大日期）或除息/拆分复权漂移时，自动升级为全量重拉并重建 `split_mult`；
   * `etf_nav`（东财官方净值）：`_fetch_nav_until()` 按库内 `MAX(date)` 动态翻页直至日期无缝衔接，彻底消除停机超 2 个月时的净值缺口；
   * `--bootstrap` 一键冷启动：新机无需搬运 `.db` 行情文件，约 30 秒即可从零重建 40 年 `FRED_NDX` + 15 年 `QQQ` + 10 只 ETF 全量日K与净值。
3. **数据分层与 WAL 安全热备份（`backup_restore.py`）**：
   * **全库热备**：严禁直接 `cp` WAL 模式下的 `.db` 文件，统一通过 `sqlite3.Connection.backup()` 原子生成单文件快照至 `backups/nasdaq_workbench_YYYYMMDD_HHMMSS.db`（自动滚动保留最近 30 份），支持 CLI（`--backup`）或工作台右上角「💾 备份」按钮一键触发；
   * **轻量个人账本自动快照**：每次修改 `portfolio_state` 或增删 `trade_log`，后端自动原子写入 `backups/user_ledger.json`（~2 KB），迁移新机后执行 `python3 backup_restore.py --restore backups/user_ledger.json` 即可无损还原持仓与样本外实盘流水。

---

## 7. 已知边界与封版说明

* **盘中汇率微小误差**：实时 `est_iopv` 直接锚定最新已公布单位净值 `nav`（天然兼容未来现金分红），未叠加最近 1–2 个交易日的美元/人民币日内汇率波动（通常 $<0.3\%$，对同族纳指 ETF 间相对溢价差完全抵消）。
* **净值回测的保守 T+2 时滞说明**：`_sim_nav_strict_causal` 严格按节前最后交易日锁定仓位，日间仅用昨日已知净值 `acc[i-1]` 判定 10% 死区，按当晚未知净值 `acc[i]` 确认成交（等效场外 QDII 未知价申赎，比场内次日 09:30 开盘买入偏保守 1 个美股交易日），彻底杜绝任何假期或盘中前视。
* **盘前 09:00–09:24 回退守卫**：交易日盘前竞价未出价前（`px_date > latest_qqq_date` 且 `HHMM < 0925`），`us_cutoff` 自动回退至严格早于 `latest_qqq_date` 的前一晚美股收盘价，确保溢价数字与黄色警示条完全一致。
* **实盘与回测标的池及流动性门槛完全统一**：6.1 年回测池与实盘雷达均动态读取 `etf_meta WHERE is_core_ndx100=1` 全部 9 只核心纳指 100 ETF，并统一施加严格因果的**近 20 日日均成交额 $\ge 3000$ 万元**门槛（回测用 `.shift(1)`），未达标小基仅展示不参与自动选基与换仓推荐。
* **收益波动比口径声明**：`_summarize_curve` 与 `backtest_40y.py` 中 `sharpe` 字段按无风险利率 $r_f = 0$ 计算（学名“收益波动比”），界面与文档均已显式标注 `收益波动比 (rf=0)`；扣除无风险利率后的经典夏普比率约低 `0.10–0.18`。
