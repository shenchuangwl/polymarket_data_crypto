# Polymarket_Data_Crypto · pmresearch

[![CI](https://github.com/shenchuangwl/polymarket_data_crypto/actions/workflows/ci.yml/badge.svg)](https://github.com/shenchuangwl/polymarket_data_crypto/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/shenchuangwl/polymarket_data_crypto?sort=semver)](https://github.com/shenchuangwl/polymarket_data_crypto/releases)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
![Python](https://img.shields.io/badge/Python-%E2%89%A53.11-3776AB?logo=python&logoColor=white)

> Polymarket 预测市场 **Crypto 板块**（BTC / ETH / SOL / XRP 的 up/down 与价格目标市场）的**只读研究工具包**。
> 抓取市场、成交与链上数据 → 清洗 → 钱包 PnL 账本 → 指标与可解释评分 → 16 类策略标签 → 订单簿回放回测 → 带来源说明的报告。
> 不下单、不签名、不连接钱包、不需要私钥。

仓库：`Polymarket_Data_Crypto` · Python 包与命令行：`pmresearch` · 作者：[@shenchuangwl](https://github.com/shenchuangwl) · 许可证：[MIT](LICENSE) · 版本记录：[Releases](https://github.com/shenchuangwl/polymarket_data_crypto/releases) / [CHANGELOG.md](CHANGELOG.md)

---

## ⚠️ 风险提示

- 本项目是**研究工具**，输出的盈利钱包排名、评分、策略标签和回测结果**不构成任何投资建议**。
- 策略标签全部是**推断或假设**，不是事实；评分是配置规则的计算结果，不是业绩承诺；回测是模拟，命令输出会写明 “SIMULATION ONLY”。
- 当前单元测试全部使用合成数据，**尚未在真实接口上完整跑过**；第一次联网前请按[首次运行](#首次运行)核对接口。
- 预测市场与加密资产波动大，历史表现不代表未来。若你自行接入真实交易，由此产生的一切后果由你自行承担。
- 请遵守 Polymarket、Binance 等数据源的服务条款与所在地法律法规；本工具只读取公开数据。
- 依 MIT 许可证，本项目按“**原样**”（AS IS）提供，不附带任何担保。

---

## 目录

- [项目简介](#项目简介)
- [功能特性](#功能特性)
- [技术栈](#技术栈)
- [目录结构](#目录结构)
- [环境要求](#环境要求)
- [快速开始](#快速开始)
- [首次运行](#首次运行)
- [使用方法](#使用方法)
- [配置与环境变量](#配置与环境变量)
- [数据布局](#数据布局)
- [定时运行](#定时运行)
- [版本发布](#版本发布)
- [常见问题与故障排查](#常见问题与故障排查)
- [限制与未验证事项](#限制与未验证事项)
- [贡献](#贡献)
- [许可证](#许可证)

## 项目简介

Polymarket 的 Crypto 板块以短周期（5 分钟、15 分钟、小时、日）up/down 市场为主，参与者里有做市、结构套利、
外部价格领先和临近结算定价等不同打法。本项目把“找出真正盈利的钱包、看懂他们在做什么、判断能否复现”这件事拆成可重复的流水线：

1. 拉取 Crypto 市场目录与排行榜，得到候选钱包；
2. 拉取候选钱包的成交、活动、持仓，以及 Polygon 链上成交日志；
3. 清洗后按 FIFO 与平均成本两种口径重建 PnL 账本，手续费单列；
4. 按时间窗口计算指标、硬过滤和可解释评分；
5. 给钱包打 16 类策略特征标签（推断）；
6. 用录制的订单簿或价格历史回放基准策略，得出可行性；
7. 输出带数据来源、抓取时间（UTC 与 UTC+7）和完整率的报告，并做数据质量检查。

## 功能特性

- **只读立场**：HTTP 客户端只允许 `GET`（REST）和 `POST`（只读 JSON-RPC，方法白名单 `eth_chainId` / `eth_blockNumber` / `eth_getLogs` / `eth_getBlockByNumber` / `eth_getTransactionReceipt` / `eth_getCode` / `eth_call` / `alchemy_getAssetTransfers`；`eth_call` 只发送 `getOwners()`、`owner()` 两个查询函数）；代码中没有下单或签名函数。
- **数据采集**：Gamma 市场、Data API v2（成交、活动、持仓、user-pnl、holders、排行榜、biggest-winners，按游标翻页）、CLOB 盘口与价格历史、WebSocket 订单簿录制、Binance K 线、Blockscout 钱包转账、Polygon RPC 事件日志。
- **稳健抓取**：限速、退避重试（遵守 `Retry-After`）、每个原始响应 gzip 存档、`fetch_log` 断点续跑、增量刷新与重叠窗口去重。
- **存储**：DuckDB + 按日期分区的 Parquet，单写入者；订单簿先写暂存 Parquet，再由 `merge-books` 装入。
- **分析**：FIFO / 平均成本 PnL、窗口指标、可解释评分（含 `legacy_v1` 口径）、16 类策略标签。
- **回测**：事件驱动引擎，按生效日期取手续费与吃单延迟；内置 `pair_cost`（结构套利）和 `late_favorite`（临近结算热门方）两个基准策略，支持压力情景和滚动样本外检验。
- **质量与报告**：`dq` 检查覆盖率、截断、新鲜度；`report` 生成 Markdown + CSV / Parquet，并写入来源元数据。
- **安全**：凭据只从环境变量读取，日志和错误信息会隐去 RPC 地址与各类 Key；`.env` 与本地数据不进仓库。
- **版本发布**：语义化版本标签 + CHANGELOG，推送标签后 GitHub Actions 自动测试、构建并发布 Release。

## 技术栈

| 类别 | 选型 |
|---|---|
| 语言 | Python ≥ 3.11（CI 覆盖 3.11 / 3.12 / 3.13） |
| 网络 | httpx、websockets |
| 数据 | pandas、numpy、pyarrow、DuckDB |
| 配置 | PyYAML、python-dotenv |
| 测试 | pytest（离线、合成数据） |
| 部署 | 本机 venv、cron / systemd、Docker / docker compose |
| 发布 | GitHub Actions（CI + 标签触发 Release） |

## 目录结构

```
.
├── config/config.yaml        端点（每项带 verified 与 source）、速率、窗口、清洗、评分、手续费、回测、定时任务
├── sql/schema.sql            DuckDB 表结构
├── src/pmresearch/
│   ├── cli.py                命令行入口（python -m pmresearch / pmresearch）
│   ├── http.py               限速、重试、分页、原始响应存档、断点续跑
│   ├── collectors/           gamma, data_api, clob, ws_recorder, chain, blockscout, binance, price_history
│   ├── clean.py pnl.py metrics.py scoring.py features.py
│   ├── backtest/             engine, models, strategies, runner
│   ├── dq.py report.py scheduler.py storage.py incremental.py books.py
├── scripts/                  run_local.sh, crontab.example, systemd/, Dockerfile, docker-compose.yml, release.py
├── tests/                    pytest（合成数据，标注 "SYNTHETIC TEST FIXTURE — not real Polymarket data"）
├── .github/workflows/        ci.yml, release.yml
├── CHANGELOG.md  LICENSE  .env.example
```

## 环境要求

- Linux / macOS（Ubuntu 22.04+ 推荐），Python 3.11 或更高；
- 能访问 Polymarket 公共接口（`gamma-api`、`data-api`、`clob` 等）的网络环境，必要时通过 `HTTPS_PROXY` 走代理；
- 可选：Polygon JSON-RPC 地址（`chain` 命令用，免费额度一般够用）、Docker Compose v2.24+。

## 快速开始

### 1. 克隆仓库

```bash
git clone https://github.com/shenchuangwl/polymarket_data_crypto.git
cd polymarket_data_crypto
```

### 2. 安装依赖并跑测试

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/pip install -e .          # 安装命令行入口 pmresearch（可选；也可用 python -m pmresearch）
.venv/bin/python -m pytest          # 全部离线单元测试，不访问网络
```

### 3. 配置环境变量（可选）

```bash
cp .env.example .env                # 全部留空也能跑默认流程；.env 不要提交
```

### 4. Docker（可选）

镜像内不含任何密钥，容器以只读根文件系统运行：

```bash
docker compose -f scripts/docker-compose.yml build
docker compose -f scripts/docker-compose.yml run --rm pmresearch status
docker compose -f scripts/docker-compose.yml up -d scheduler   # 按 config.yaml 的 jobs 定时运行
```

## 首次运行

> 第一次联网抓取前，请对照 [Polymarket 官方文档](https://docs.polymarket.com) 核对 `config/config.yaml` 中所有
> `verified: false` 的端点与参数（如排行榜 `category=crypto`、Gamma `tag_slug=crypto`、各速率限制数值）。
> 核对后把对应的 `verified:` 改为 `true`，并在 `source` 写上文档链接与日期。

```bash
PM=".venv/bin/python -m pmresearch"
$PM status                 # 0 = Gamma / Data / CLOB 可达；3 = 不可达（不会抓取任何数据）
$PM run-phase 1            # 市场目录：近 30 天已结束 + 未来 48 小时内结束的 Crypto 市场（按天分段）
$PM run-phase 2            # 排行榜 → 候选钱包
bash scripts/run_local.sh 3   # 小样本端到端：3 个钱包跑 phase 3–6（1–2 的表为空时会先补跑）
```

## 使用方法

### 分阶段命令

| Phase | 内容 | 命令 |
|---|---|---|
| 1 | 可达性检查 + Crypto 市场目录 | `status`、`markets` |
| 2 | 排行榜 → 候选钱包 | `leaderboard`、`wallets` |
| 3 | 候选钱包的成交 / 活动 / 持仓 / 已平仓 / 用户统计 | `fetch-wallet` |
| 4 | 清洗 + PnL 账本与对账 + 指标 + 数据质量 | `pnl`、`metrics`、`dq` |
| 5 | 硬过滤 + 评分 + 策略特征与标签 | `score`、`features` |
| 6 | 基准回测（压力情景、样本内外）+ 报告 | `backtest`、`report` |

`python -m pmresearch run-phase N [--refresh|--force]` 依次执行该阶段命令；任何一步失败就停下并提示，已完成的抓取不会重复。

`markets` 按结束时间窗口抓取，每个 UTC 日一段：已结束市场默认取最近 `markets.closed_backfill_days`（30）天，
`--refresh` 时从已存最新的结束时间减 48 小时接着抓；未结束市场取「现在前 24 小时到后 48 小时」内结束的。
窗口可用 `--end-date-min` / `--end-date-max` 指定（日期、`now`，或 `now-7d`、`now+48h` 这类偏移）。
已过去两天以上的分段抓完后不再重抓，较新的分段每小时最多重抓一次。周期（5m / 15m / 1h / 4h / daily）优先取事件
series 的 `recurrence`，取不到时按标题和 slug 判断，来源记在 `cadence_source`。

### 其他命令

每个命令都有 `--help`。

| 命令 | 作用 | 写入表 |
|---|---|---|
| `chain` | Polygon `eth_getLogs`：V2 交易所 OrderFilled / OrdersMatched / FeeCharged、CTF TransferSingle / TransferBatch、PositionSplit / PositionsMerge / PayoutRedemption、pUSD Transfer。需要 `POLYGON_RPC_URL`，必须给 `--wallet` / `--sample N`，或显式 `--unfiltered` | `chain_logs` |
| `klines` | Binance K 线，从已存最新一根继续 | `binance_klines` |
| `price-history` | token 价格历史（`--source data` 或 `--source clob`），≤15 天分片 | `price_history` |
| `transfers` | Blockscout 钱包代币转账（区分充值、提现和钱包间转账） | `wallet_transfers` |
| `holders` | `/v2/holders` 每个 condition 的持有人（每日快照） | `holders_snapshots` |
| `user-pnl` | `/v2/user-pnl` 序列（每日快照，手续费、返佣字段单列） | `user_pnl_points` |
| `biggest-winners` | `/v2/biggest-winners`（每日快照） | `biggest_winners` |
| `record-books` | WebSocket 录制订单簿（或 `--rest` 轮询），只写 Parquet 暂存文件，不打开 DuckDB | `data/staging/orderbook_snapshots/` |
| `merge-books` | 把暂存的订单簿装入 DuckDB（每个文件一个短事务，不重复装入） | `orderbook_snapshots` |
| `profile` | 阶段 D：逐个钱包、逐个市场的策略画像（配对成本、两腿间隔、入场时点、各类盈亏、校准表） | `reports/generated/profiles/` |
| `market-calibration` | 阶段 E：抽取已结算的 Crypto 涨跌盘，用全部吃单成交统计「在价格 p、距结束 t 秒买入」的胜率和边际（挂单买入 / 吃单买入，聚类标准误） | `data/market_trades/`、`reports/generated/market_calibration/` |
| `strategy-backtest` | 用缓存的全市场成交回放阶段 D、E 的规则（R1、R2、R6 和风控），按样本内外给出每份美分、每轮均值和标准误；只模拟 | `reports/generated/strategy_backtest/` |
| `paper` | 模拟盘：实时公开行情 + 同一套规则和成交模型，只记账、不下单、不需要密钥 | `reports/generated/paper/` |

### 抓取模式

- **默认（resume）**：继续未完成的抓取，已完成的窗口或当天快照跳过。
- **`--refresh`**（定时任务使用）：快照类数据每个 UTC 日重抓一次并按日期留存；追加类数据从已存最新时间点减去重叠窗口抓到现在，按主键去重。
- **`--force`**：忽略进度，整个窗口重抓。

`--since 180d` 只在第一次运行时换算成绝对起点并记入 `fetch_log`，之后续跑沿用。activity 按时间倒序、trades 按 7 天分片从新到旧抓取，
所以 `--max-pages` 上限只会丢掉最旧的数据，被截断的运行会标 `TRUNCATED`，`dq` 按实际覆盖区间计算覆盖率。

### 查看进度

长时间运行的命令（`run-phase`、`fetch-wallet`、`markets`、`pnl`、`metrics` 等）会显示进度：

- **在终端里直接运行**：stderr 最后一行是原地刷新的进度条，按层级显示当前位置，例如
  `phase 3 0/2 fetch-wallet › fetch-wallet 3/13 wallet 0x751a2b86 /v2/activity 880 pages 440,000 rows · 9m12s · 1.6 pages/s · ETA 25m`
  （阶段第几步 › 第几个钱包 › 当前接口已抓页数和行数 · 已用时 · 速度 · 预计剩余）。
- **输出被重定向到文件时**（例如 `nohup` 或后台运行）：每 15 秒在 stderr 打印一行 `[progress] ...`。
- **在另一个终端查看后台任务**：进度同时写入 `logs/progress.json`，用下面的命令查看：

```bash
PM=".venv/bin/python -m pmresearch"
$PM progress            # 当前状态：RUNNING / FINISHED / STOPPED（进程已不在）
$PM progress --watch    # 每 2 秒刷新，直到任务结束（--interval 调整间隔）
```

不需要进度时加 `--no-progress`（或设环境变量 `PMRESEARCH_NO_PROGRESS=1`）。

### 常用示例

```bash
PM=".venv/bin/python -m pmresearch"
$PM markets --closed closed --end-date-min 2026-12-01 --end-date-max 2026-12-08   # 回补指定日期
$PM leaderboard --window 30d --max-pages 2          # category=crypto 无结果时试 --category none
$PM fetch-wallet 0x候选钱包地址 --since 180d --roles
$PM pnl && $PM metrics && $PM score --window 30d && $PM features
$PM fetch-wallet --sample 5 --refresh               # 增量：只抓新数据
$PM chain --sample 5 --since 7d                     # 需要 POLYGON_RPC_URL
$PM klines --interval 1m --since 30d && $PM price-history --from-markets 20   # 最近 48 小时内结束的 up/down 市场
$PM record-books --from-markets 4 --duration 900    # 录制最近到期的 4 个 Crypto 市场 15 分钟
$PM merge-books
$PM backtest --strategy pair_cost late_favorite --scenarios all --splits walk_forward
$PM dq --strict && $PM report --window 30d
```

## 配置与环境变量

主配置在 `config/config.yaml`：端点（每项带 `verified` 与 `source`）、速率限制、窗口、清洗规则、评分权重、按生效日期的手续费表、回测参数和定时任务。

环境变量全部可选，只从环境读取，不会写进日志：

| 变量 | 用途 |
|---|---|
| `POLYGON_RPC_URL` | `chain` 命令、`status` 的链 ID 检查和 `scripts/wallet_chain_*.py`；未设置时 `chain` 提示后退出。密钥可以写在地址里，也可以由代理以 `Authorization: Bearer` 请求头注入（Alchemy 两种都支持，地址写成 `https://polygon-mainnet.g.alchemy.com/v2`）。Alchemy 免费版的 `eth_getLogs` 每次最多 10 个区块，按区块扫描很慢；钱包研究脚本改用交易回执和 `alchemy_getAssetTransfers` |
| `DUNE_API_KEY` / `POLYGONSCAN_API_KEY` / `BITQUERY_API_KEY` | 预留，内置命令不用 |
| `HTTP_PROXY` / `HTTPS_PROXY` / `NO_PROXY` | 出站代理，httpx 自动读取 |
| `PMRESEARCH_CONFIG` / `PMRESEARCH_ROOT` | 指定配置文件 / 数据根目录，默认 `config/config.yaml` / 项目根 |

速率限制：官方 SDK 代码里没有公开数值，`config.yaml` 的默认值偏保守且标为 `verified: false`。请只在需要时抓取，不要并行多个进程打同一个接口。

## 数据布局

运行后生成，均已在 `.gitignore` 中排除：

```
data/raw/<source>/<endpoint>/<YYYY-MM-DD>/part-<HH>.jsonl.gz   原始响应（含 URL、参数、状态、sha256）
data/parquet/<table>/source=<src>/date=<YYYY-MM-DD>/*.parquet   规范化表
data/staging/orderbook_snapshots/*.parquet                      record-books 暂存文件
data/pmresearch.duckdb                                          主库，表结构见 sql/schema.sql
reports/generated/<UTC时间戳>/report.md + *.csv + *.parquet     报告（附来源头）
reports/generated/backtests/…                                   回测的权益曲线、成交、拒单和指标
reports/generated/dq/dq_<UTC>.csv                                数据质量表
logs/pmresearch.jsonl                                           JSON 行日志
```

## 定时运行

- `config.yaml` 的 `jobs` 时间是 **UTC**（例如 `00:10` UTC = UTC+7 的 07:10）；抓取类任务带 `--refresh`，`after:` 表示依赖关系。
- cron：见 `scripts/crontab.example`（推荐每 5 分钟执行一次 `python -m pmresearch.scheduler --once`，带 `flock` 防重入）。
- systemd：`scripts/systemd/pmresearch-scheduler.{service,timer}`。
- 查看任务：`python -m pmresearch.scheduler --list`。

## 版本发布

采用[语义化版本](https://semver.org/lang/zh-CN/)，标签形如 `v1.0.0`、`v1.0.1`、`v1.1.0`，预发布为 `v1.1.0-rc.1`。
更新日志见 [CHANGELOG.md](CHANGELOG.md)，按「新增 / 变更 / 修正 / 说明」分组。

```bash
# 1. 开发时把改动写在 CHANGELOG.md 的「未发布」下
# 2. 生成新版本：移动更新日志并同步 pyproject.toml 与 __init__.py 的版本号
python scripts/release.py prepare 0.2.0
git commit -am "chore(release): v0.2.0"
# 3. 打标签并推送，GitHub Actions 自动发布
git tag -a v0.2.0 -m "v0.2.0"
git push origin main && git push origin v0.2.0
```

推送标签后 `.github/workflows/release.yml` 会：核对标签、版本号与更新日志一致 → 跑全部测试 → 构建 wheel 与 sdist 并生成 `SHA256SUMS.txt` →
用该版本的更新日志创建 GitHub Release 并附上这些文件。历史版本都保留在 [Releases](https://github.com/shenchuangwl/polymarket_data_crypto/releases) 页面。

## 常见问题与故障排查

| 现象 | 处理 |
|---|---|
| `status` 退出码 3 | 网络或代理问题；检查 `HTTPS_PROXY`，用 `curl -I https://clob.polymarket.com/ok` 自测 |
| `network error … re-run the same command` | 进度已保存，稍后重跑同一命令即从游标继续 |
| `PaginationError: has_more=true but no next cursor` | 接口契约变化，检查 `data/raw` 中最新原始响应并更新 `config.yaml` |
| 排行榜为空 | `category=crypto` 取值未核实，试 `--category none` 或查文档 |
| `pnl` 中 `unmarked_positions > 0` | 先 `fetch-wallet` 取最新持仓快照（提供标记价） |
| `pnl` 中 `fee_basis = unknown` | 官方 trades / activity 没有手续费字段；运行 `chain --sample N` 抓 OrderFilled 后重算 |
| `fetch-wallet` 显示 `TRUNCATED` | `--max-pages` 截断了最旧部分；重跑继续或调大上限 |
| 回测提示无数据 | 先 `record-books` 录制订单簿，或抓 `price-history`（价格回放无深度，使用 bps 滑点假设） |
| DuckDB 被占用 | 同一时间只运行一个写入进程；`record-books` 不占用 DuckDB，录完用 `merge-books` 装入 |
| Release 工作流失败在 “Check tag” | 标签、`pyproject.toml`、`__init__.py` 版本号或 CHANGELOG 段落不一致；先运行 `python scripts/release.py check vX.Y.Z` |

## 限制与未验证事项

- 所有测试使用合成数据，尚未在真实 Polymarket 接口上端到端跑过。
- `config.yaml` 中标 `verified: false` 的端点、参数和速率限制未在官方文档核实。
- 手续费表（按生效日期与市场族）和吃单延迟来自公开报道，未经官方核实，回测结论需据此打折。
- 官方 trades / activity 接口不带手续费字段，精确手续费依赖链上 OrderFilled 日志。
- 策略标签是基于行为特征的推断，需要人工复核证据链。

## 贡献

欢迎提 Issue 和 Pull Request。提交前请：

- 运行 `python -m pytest`，确保全部通过；
- 不提交 `.env`、密钥、`data/`、`logs/`、`reports/` 等本地文件；
- 在 `CHANGELOG.md` 的「未发布」下写明改动；
- 保持只读立场：不加入下单、签名或私钥相关代码。

## 许可证

[MIT](LICENSE) © 2026 shenchuangwl
