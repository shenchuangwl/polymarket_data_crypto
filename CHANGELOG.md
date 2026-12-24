# 更新日志

格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，版本号遵循 [语义化版本](https://semver.org/lang/zh-CN/)。
每个版本按「新增 / 变更 / 修正 / 说明」分组；开发中的改动先写在「未发布」下，发布时用 `python scripts/release.py prepare <版本号>` 移到新版本。

## [未发布]

### 新增
- 高盈利钱包研究总报告的逐地址表：`scripts/wallet_final_tables.py` 只读已有文件（W1 样本表、W2 归类、链上核对的归类、W2 特征），生成 `docs/wallet_research/FINAL_wallets.md`（48 个地址：官方盈利、Crypto 占比、近 90 天、代码、可信度和链上核对后的变化、按金额的挂单占比）。
- 高盈利钱包研究（链上核对和 W4 现货价格，只读 Polygon 节点）：`scripts/wallet_chain_evidence.py` 按钱包读链上日志（每次 10 个区块，地址放在索引位，不限定合约），和公开接口逐笔对照，测挂单和吃单、钱包自己的拆分、合并、转换和手续费退款；`scripts/w4_chainlink_spot.py` 读 Polygon 上 Chainlink 的 BTC、ETH、SOL、XRP 价格（经 Multicall3 批量调用代理合约的查询函数，中午窗口读 AnswerUpdated 日志），输出每 5 分钟价格和每天美东 11:50 到 12:10 的全部更新。两个脚本只发只读调用，节点地址只从环境变量读取，不打印、不写入。
- 高盈利钱包研究（阶段 W4 第一段，只做模拟）：`pmresearch/ladder_model.py` 给日线「某日是否高于某价」多档位市场建现货价格模型（不带漂移的对数正态，波动率用 5 分钟收益的指数加权估计，另有波动率倍数和厚尾成分），参数逐季度只用过去的校准点按对数损失选；附规则回放（每个档位一次、按结算日聚类的 t 值）、用各档结算结果检验现货来源偏差的基差检验，以及模拟数据生成。`scripts/wallet_w4_p2.py` 提供模拟数据自检（`selfcheck`）和拿到现货文件后的正式运行（`run --spot`）；`tests/test_ladder_model.py` 7 个测试。
- 高盈利钱包研究（阶段 W3，只读公开接口）：`scripts/wallet_w3_fetch.py` 抓全市场的公开吃单成交：日线「某日是否高于某价」多档位市场（从 Gamma 按事件取全部档位）、涨跌盘收盘前后几分钟、完整的 15 分钟和 1 小时轮次（与 `market_trades` 同格式，可直接给 `strategy-backtest` 回放）；并发请求，存档写入加锁，已缓存的市场跳过。`scripts/wallet_w3_tests.py` 把每笔成交看成「拿到热门的一方」，按热门价格、离结算时间、挂单/吃单统计胜率和每份收益（按结算日或轮次聚类的标准误），并做三组检验：深度价内档位（含与 P2 地址的同格对比、条件检验和代理规则）、收盘后买已定赢家（按月的金额、价格和卖出钱包数）、两边挂单（价格碰到即成交的上限模型，以及 R1 回放按月汇总）；另按策略代码汇总官方累计盈利序列的持续性。
- 高盈利钱包研究（链上核对第三轮，只读）：`scripts/wallet_chain_carry.py` 对给定的“发送方 → 接收方”钱包对，读普通 ERC-1155 转账（回执里没有成交、也没有拆分合并赎回转换事件），按 Gamma 的 closedTime 分成市场关闭前和关闭后：关闭前按发送方 `/v2/positions` 的 avg_price 计转移成本，关闭后按兑付价计；再和 `cash_pnl.csv` 同一次运行的官方数对账（现金流 − 官方 = 转入成本 − 转出成本 + 关闭后转入兑付 − 关闭后转出兑付），可按组合计。`scripts/wallet_chain_settlement.py` 新增 `--refresh`（先把缓存的转账历史补到最新区块，使转账、持仓和官方数在几分钟内读完）和 `--pnl-deep`（这些钱包 ≥50 美元的回执全部读完、不设上限）；`wallet_chain_funding.refresh_transfers` 从缓存的最新区块往后增量读取。结果写进 `docs/wallet_research/W2_chain.md` 第 11.6 到 11.8 节和表 21。
- 高盈利钱包研究（链上核对第三轮补充，只读）：`scripts/wallet_chain_carry.py --scan` 不用事先知道钱包对，直接扫一个钱包的全部 ERC-1155 转账（只看 CTF 和 V3 持仓合约），去掉 Polymarket 合约和零地址，再去掉带有该钱包 Data API 活动记录的交易，剩下的读回执找普通转账；发送方成本按 `/v2/positions?user=&condition=&status=` 逐个市场查。`scripts/wallet_chain_markets.py` 逐个市场比较活动记录的现金流加持有现值和官方 `/v2/positions` 的已实现加未实现盈亏，先按交易把活动记录和链上抵押品流水对上（链上有成交、活动接口没有的记为漏记，同一笔金额不同的记为金额差，按所在市场加回），再把钱包级差距拆成：官方没有持仓行、有持仓行但买入份额为 0、官方买入份额对不上（且该市场两边差 50 美元以上）、其他、官方持仓 vs user-stats；有转换的事件不归入前三类。user-stats 和持仓一起读、一起缓存（`--fresh` 重读）。结果写进 `W2_chain.md` 第 11.9 节和表 22、23。`--scan` 对多个钱包一起扫时去掉重复的转账；市场关闭后转来、不需要成本的转账记为 not_needed；扫描结果有缓存，`--rescan` 重读。
- 高盈利钱包研究（链上核对第二轮，只读）：`scripts/wallet_chain_settlement.py` 把 Data API 的拆分、合并、赎回、转换记录按交易和链上结算资金流（CTF、NegRiskAdapter 及其包装抵押品、V2 适配器、V3 模块、批量赎回、pUSD 铸造）逐笔对上，对不上的按回执分类（先看结算合约自己的事件，再看钱包的持仓和抵押品流向）；`--pnl` 用全部抵押品转账算链上现金流盈亏（余额 + 持仓现值 + 提现 − 充值，V2 以后由别人付款铸给钱包的 pUSD 算充值）并与官方 `economic_pnl` 比较；`--tokens` 列出和非 Polymarket 地址之间的持仓转移。`scripts/wallet_chain_links.py` 对读不完全部历史的钱包（B 层、样本外地址）逐对查询它和所有已知地址之间的转账、读所有者地址和首末交易日附近的转账，并给样本外地址做交易画像。结果写进 `docs/wallet_research/W2_chain.md` 第 11 节和表 16 到 20。
- 高盈利钱包研究（链上核对，只读）：`pmresearch/chain_receipts.py` 读交易回执（缓存在 `data/chain_receipts/`），按交易所源码的事件语义判断钱包每个订单是挂单还是吃单（订单的 OrderFilled 里 `taker` 等于发出事件的合约就是吃单），给出对手方及其各自的成交额、订单被收的手续费和 V1 费用模块（exchange-fee-module）在同一笔交易里的退款（净手续费）；另读抵押品转账历史（`alchemy_getAssetTransfers`）和钱包所有者（Safe `getOwners()`、`owner()`）。四个脚本：`scripts/wallet_chain_roles.py` 抽样核对推断的挂单/吃单（A 层按天、B 层按小时抽样，按笔数加权，按天或小时聚类的区间），`scripts/wallet_chain_orders.py` 按订单哈希还原订单（限价、成交次数、离开盘和结束的秒数、对手方），`scripts/wallet_chain_funding.py` 查资金来源、去向和钱包间转账（用回执区分成交结算与普通转账，按对手方自身的活跃度排除交易所、路由和奖励发放地址），`scripts/wallet_chain_tables.py` 生成证据表 `docs/wallet_research/W2_chain_tables.md`。输入名单 `docs/wallet_research/chain_wallets.csv`，报告 `docs/wallet_research/W2_chain.md`。
- 高盈利钱包研究（阶段 W2，只读公开接口）：`scripts/wallet_fill_timing.py` 统计每笔买入离市场结束的秒数及各时段的胜率和每份盈亏；`scripts/wallet_markout.py` 抽样看成交后 10 秒、60 秒、300 秒和结算时同一结果的价格（按市场取公开成交记录，并发请求，存档写入加锁）；`scripts/wallet_w2_evidence.py` 用画像结果生成每个地址的证据卡和带人工归类的汇总表。
- 高盈利钱包研究（阶段 W1，只读公开接口）：`scripts/wallet_candidates.py` 从全部历史 Crypto 排行榜和官方统计生成候选名单、官方日序列和高频钱包的 3 天窗口；`scripts/fetch_wallet_window.py` 只抓窗口内的成交；`scripts/wallet_sample.py` 对账、算 Crypto 占比（另加一组补充关键词，不改已存的市场分类）、可观测指标和估计的吃单比例，并生成报告表格。
- **策略引擎**（`pmresearch/strategy/`，只模拟，不签名、不下单、不需要密钥）：阶段 D、E 的规则写成代码。
  R1 双边挂单配对（先买 ≤0.35 的便宜边，第二条腿锁定每套成本 ≤0.95，超时不补就持有未对冲的一腿到结算）、
  R2 买领先方（默认 5 分钟涨跌盘、0.85–0.95、固定份数、持有到结算，挂单或吃单）、R6 中等热门（候选，默认关闭）；
  风控 R3（不买 0.30 以下）、R4（每个市场和总持仓上限、单日亏损停止、不在亏损后加仓）、R5（数据过期、临近结束不下单）。
  执行顺序为风控 > 出场 > 入场，每个下单、撤单、拒单、成交和结算都写入决策日志并附原因。参数在配置文件 `strategy:` 一节，
  默认值即阶段 E 报告的参数表，可用 `--set 节.键=值` 覆盖。
- `pmresearch strategy-backtest`：用 `market-calibration` 缓存的全市场吃单成交回放已结算的涨跌盘。挂单成交按「之后有人以
  更低价卖出则全部成交、以同价卖出只成交 `queue_share`」模拟（二元盘的镜像成交也计入），吃单按之后成交显示的卖一价成交并扣
  分时段手续费（费率未经官方核实），延迟和平台吃单延迟都计入；结算才用到结果。报告按样本内外分开给出每份美分、每投入
  1 美元的盈亏、每轮均值及按结束时刻聚类的标准误、成交率、最大回撤，R1 另拆分已补齐的套和未对冲的一腿。内置 11 个变体。
- 长时间模拟盘：`scripts/paper_loop.sh 变体 [每段分钟数] [截止日期]` 把运行切成若干段，每段一个 `pmresearch paper` 进程、各自的输出目录，进程中断最多丢掉一段的最后几分钟；`scripts/systemd/pmresearch-paper@.service` 用于在自己的机器上常驻（实例名就是变体）。`pmresearch paper-report [--settle]` 把各段合并成每个变体的总结果和按日结果，`--settle` 向 Gamma（公开只读接口）查询被中断的段里还没结算的持仓并结算。
- `pmresearch paper`：模拟盘。用 Gamma 找当前的涨跌盘，用公开的 CLOB 行情 WebSocket 接收盘口和成交，按同一套规则和成交模型
  记账，回合结束后向 Gamma 查询结果结算；输出决策日志、订单、成交、结算和汇总。不下单。

- **阶段 D 策略画像** `pmresearch profile [--wallet ...] [--out 目录]`（`pmresearch/profile.py`）：按钱包已抓到的全部历史，
  把每个交易过的市场归入一类（拆分后卖出 / 双边配对 / 临近结算买热门 / 买热门 / 买冷门 / 方向性 / 只卖不买），并记录两边
  均价、配对成本、先买哪一边和两腿间隔、开盘后多久入场、距结束多久买入、结算前卖出比例、买的一边是否赢、推断的挂单/吃单。
  每个市场的盈亏与账本口径一致（FIFO 已实现 − 手续费 + 未平仓的现值 − 成本），一个钱包各市场之和等于对过账的账本总额减收入；
  另列纯现金流口径 `pnl_cash`，用来标出取得记录缺失的市场。钱包画像含各类的盈亏与胜率、仓位大小、亏损后的仓位变化、
  时段分布、按月盈亏和价格—结果校准表；输出 `profiles.json`、`profiles.md` 和每个钱包的逐市场 Parquet。
- **阶段 E 全市场检验** `pmresearch market-calibration --start --end [--cadence] [--asset] [--per-group] [--split]`
  （`pmresearch/market_calibration.py`）：抽取已结算的 Crypto 涨跌盘，抓每个市场全部吃单成交（所有钱包，按市场缓存在
  `data/market_trades`），以买方视角统计「在价格 p、距结束 t 秒买入」的结算胜率和每份边际（吃单扣分时段费率估算的手续费，
  费率未经官方核实）。标准误按结束时刻聚类（同时结束的各币种走势相关），并给出每轮等额下注的边际及其 Wilson 95% 下限。
  只在开始时读一次 DuckDB 的市场表，之后关闭，可与其他命令同时运行。
- `scripts/stage_e_evidence.py`：由以上两个命令的输出生成证据表（Markdown，路径由 `--out` 指定）。

- **终端进度**：长命令在 stderr 显示原地刷新的进度条（阶段第几步 › 第几个钱包 › 当前接口已抓页数与行数 · 已用时 · 速度 ·
  预计剩余）；输出重定向时改为每 15 秒一行 `[progress] ...`。进度同时写入 `logs/progress.json`，新命令
  `pmresearch progress [--watch]` 可在另一个终端查看后台任务（RUNNING / FINISHED / STOPPED）。日志行和命令输出会先清掉进度行
  再写，不会混在一起。`--no-progress` 或 `PMRESEARCH_NO_PROGRESS=1` 关闭。
- **PnL 对账可比性判断**：`pnl_reconciliation` 新增 `comparable`、`scope_note` 两列（旧数据库打开时自动加列）。API 的
  user-stats 是全部历史，只有该钱包的抓取未被页数上限截断、且已覆盖到其加入日期（`join_date`）时才可比；positions 接口只含
  当前持仓，不与全部历史比较。不可比的行照样列出并写明原因，但不计入 `dq` 的对账通过率，改为每个钱包一条
  `pnl_reconciliation_scope` 警告；报告分「可比」与「不可比」两张表。
- `markets --from-wallets [钱包 ...]`：抓取这些钱包（不给则为全部已存钱包）交易过、但尚未入库的市场，不限类别，
  让 PnL 知道它们的结算结果（按结束日期抓取的 Crypto 目录只有近期市场）。实测 Gamma 只认重复的 `condition_ids` 参数、
  且默认只返回未结束市场，所以每个市场单独请求，先 `closed=true`，找不到再查未结束的；请求按条记入 `fetch_log`，可续跑。
  非 Crypto 市场以 `is_crypto = false` 入库，不影响 Crypto 水位线和 `--from-markets` 选择。
  每次请求最多查 `markets.condition_batch`（默认 50）个市场，以重复的 `condition_ids` 参数发送（实测 100 个一次全部返回），
  请求次数约为逐个查询的 1/50。HTTP 客户端新增 `Repeated` 类型表示这种重复参数，其余列表参数仍以逗号拼接。
- 评分硬过滤 `screening.require_verifiable_pnl`（默认开启）：只有盈亏能与 API 对账的钱包（抓取未被页数上限截断、历史已
  覆盖到加入日期）才能通过；否则 `filter_reasons` 写明原因。截断的历史会把找不到买入的卖出整笔算成利润。
- 对账新增一行 `total_pnl_*+open_position_fees` 对 `economic_pnl`：API 对未平仓持仓的入场手续费要等平仓才计入，账本则在
  支付时计入；这一行按 API 的口径比较。未平仓手续费按仍持有的份额比例计算（已部分卖出的只计剩余部分，舍入留下的零头几乎不计）。
- `backtest --any-market`：默认只回测 Crypto 市场。`markets --from-wallets` 会存入钱包交易过的非 Crypto 市场，此前会混入
  回测的市场范围和幸存者偏差统计。
- 评分硬过滤 `screening.min_crypto_share`（默认 0.5）：只保留以 Crypto 为主的钱包。新指标 `crypto_share` 是钱包成交额
  （来自账本的全部成交，按成交额加权）中 Crypto 市场的占比，`crypto_share_known` 是其中市场已入库、能分类的成交额占比；
  能分类的低于 `min_crypto_share_known`（默认 0.9）时记为「未知」，也不通过。占比按钱包已抓取的全部历史计算一次，所有时间窗口共用同一结论（某个窗口里碰巧多做了 Crypto 的非 Crypto 钱包不会因此通过）。`wallet_metrics` 新增这两列（旧数据库自动加列），
  报告的关键指标表也加了 `crypto_share`。

- **成交指标改用全部成交**：`trade_count`、`volume_usdc`、买卖笔数、活跃天数及行为指标（含策略特征）改用账本数据源
  `/v2/activity` 的全部 TRADE 行。`/v2/trades` 默认只返回吃单成交（抽样钱包 1,669 对 20,506 笔），以挂单为主的钱包原先显示
  几乎没有成交；它只用于没有 activity 的钱包，以及带过来已推断的 maker/taker 角色。
- **占用资本改为持仓成本峰值**：`capital_deployed`（ROI 与回撤比例的分母）原为窗口起点后的净现金流出峰值，带着旧持仓进入
  窗口、在窗口内获得赔付的钱包几乎为 0（一个钱包 180 天窗口 2,609 对 580 万成交额，回撤比例 276）。现在是窗口内未平仓持仓
  成本的峰值，包括带入窗口的持仓。
- **「可核实」加上对账差距**：`screening.max_pnl_gap_pct`（默认 5%）与 `max_pnl_gap_usd`（默认 1,000）。总盈亏（按 API 口径：
  本地合计 + 未平仓手续费）与 `economic_pnl` 相差超过两者中较大者即不通过。5% 的依据：全量历史下已解释的差距都在约 4% 以内
  （API 两个接口对未平仓持仓估值相差可达约 1 万；未平仓手续费 API 平仓才计），而指向缺失或错记历史的差距是 7.6%、20.5%、883%。
- `fetch-wallet` 某个钱包抓取失败（例如很大的钱包翻到深处时 API 返回 HTTP 503）时，不再中断整批：记下失败、保留断点，
  继续下一个钱包，最后列出失败的钱包（重跑同一命令即可续抓）；全部失败时退出码仍为 3。`pmresearch progress` 会显示
  `FAILED (exit N)`，不再把失败的运行显示为 FINISHED。
- `pnl`、`metrics`、`features` 改为逐个钱包处理：30 个钱包共 500 万行 activity 一次性载入时进程因内存不足被系统终止。现在
  内存取决于最大的单个钱包（实测峰值约 6.5 GB）。`metrics` 对所有钱包使用同一个 as_of 时间。
### 变更
- JSON-RPC 方法白名单加入只读的 `eth_getTransactionReceipt`、`eth_getCode`、`eth_call`（只用于 `getOwners()`、`owner()`）和 `alchemy_getAssetTransfers`。
- `chain.contracts` 加入 py-sdk `environments.py` 列出的 `exchange_v3`（0xe3333700…）、`position_manager`、`protocol_v2_router`、各 module、存款钱包工厂/beacon/实现、`proxy_implementation` 和 `relay_hub`；`exchange_v3` 发出与 V2 相同的 OrderFilled / OrdersMatched / FeeCharged，已加入这三个事件的合约列表，`position_manager` 加入 TransferSingle / TransferBatch。此前 2026-12 经 `exchange_v3` 成交的记录会被漏掉。
- `chain.contracts` 加入链上观察到的 V1 费用模块 `fee_module_v1`、`negrisk_fee_module_v1`（`verified: false`，地址未见于官方列表），`chain.events` 加入 `fee_refunded_v1`（exchange-fee-module @1a3c31c 的 `FeeRefunded`）；`decode_log` 解码该事件。
- `chain` 配置新增 `third_party.disperse`（Disperse 批量转账合约，按字节码里的三个函数选择器确认）和 `ops_payers_observed`（链上观察到的 Polymarket 运营付款地址：奖励、挂单和吃单返佣、yield 发放地址，给它们打钱的上游地址，以及经 Disperse 发款的运营 EOA；均 `verified: false`）。`ChainReader.asset_transfers` 增加 `from_block`。
- `chain.contracts` 加入 neg-risk-ctf-adapter @f78b35b `addresses.json` 列出的包装抵押品、operator、vault、UMA 适配器和费用模块，NegRiskAdapter 源码里的 NO 代币销毁地址 `negrisk_no_token_burn`（0xa5ef39c3…，转换时 NO 代币转到这里，此前会被当成普通对手方），以及链上观察到的 pUSD 储备、两个批量赎回合约（均 `verified: false`）；`chain.events` 加入 NegRiskAdapter 的 PositionSplit / PositionsMerge / PositionsConverted / PayoutRedemption，`decode_log` 解码这四个事件。
- 钱包抓取放宽：`phases.wallet_fetch_max_pages` 由 20 改为 1000（抽样中最重的钱包全部历史约 500 页 activity）；
  `incremental.trades_slice_seconds` 由 7 天改为 30 天（空分片也要花 1 页，180 天由 26 片减为 6 片）。
- `run-phase 3` 按 `phases.wallet_since`（默认 `all`）抓取全部历史，因为评分要求盈亏能与 API 的全部历史对账；并在之后执行
  `markets --from-wallets`，补齐这些钱包交易过的市场（结算结果与 Crypto 分类）。手动 `fetch-wallet --since` 默认仍是 180d。
- 对账选用与该钱包持仓快照时间最接近的一次 user-stats（按 API 自己的计算时间 `all_time_pnl.timestamp`，它每小时更新），
  不再总用最新的一次；所用快照时间写在 `scope_note` 里。

### 修正
- 日线档位的价格解析漏了「K」：「$112K」被读成 112（2025-08 到 09 月 3 个 BTC 事件、25 个档位）。解析改为集中在 `ladder_model.parse_strike`（支持 K、M），W3 抓取、W3 检验和 W4 回放都用它，并在载入时按题目重新解析；W3 的结果不受影响（那几天整组档位都用 K 写法，比例不变）。`scripts/wallet_w4_p2.py run --spot` 可以接受多个现货文件。
- `scripts/wallet_chain_settlement.py` 的链上现金流盈亏：
  - 持仓现值算了两次：`/v2/positions` 的 OPEN 查询已包含 REDEEMABLE 和 MERGEABLE 的行，三次查询的 current_value 直接相加。现按 token 去重（rwo 多算 230,500，0x6916cc 约 9 万）。
  - 经批量转账合约 Disperse（0xd152f549…，谁都能调用）付来的钱，转账日志的付款方是合约本身，被“一笔付给 10 个以上地址”的规则一律算成收入。现按回执的交易发起人认定付款方：Polymarket 运营方付款算收入，其余算充值。收入再按是否有 Data API 的 REWARD / REBATE / YIELD / REFERRAL 记录分开，没有记录的（例如 HaileyWelch 的 88,534 美元退款）官方不计，另给 `cash_pnl_official_basis`。
  - 回执分类此前没有写回 `funding/tx_class.csv`，重跑不能复现；现在追加写回。付款方候选不再只看已分类为转账的对手方，yield 发放地址这类小额付款方也会被识别。
  - `cash_pnl.csv` 增加官方数的区块（`official_source_block`）和转账快照的最后区块，只和同一次运行读到的官方数比较。
  - 经 Polygon PoS 跨链桥由零地址铸给钱包的 USDC.e 算作充值（`deposits_via_bridge`）；经 Disperse 付款但回执没读到、不知道发起人的，记为未分类，不算充值。
  - 结算核对的输出（`settlement_summary.csv`、`settlement_txs.parquet`、`settlement_unmatched.csv`、`cash_pnl.csv`）按钱包合并：部分重跑只替换本次的钱包。
- `/v2/activity` 不带 `start` 参数时只返回查询时刻往前约 3 年的记录（2026-12-21 实测，界线每天往后移）。`incremental.WindowedFetcher` 抓全历史（`since: all`）时原来不发 `start`，现在总发（全历史发 `start=1`）；链上脚本的 `wallet_chain_common.data_rows` 查 `/v2/activity` 时也默认带 `start=1`。第二轮"接口漏掉 46 笔结算"就是这个原因；W1 里 completion、elPolloLoco 缺 2023-08 到 12 的记录，2026-12-24 决定不重抓，作为已知限制。
- `wallet_chain_funding.py` 写 `tx_class.csv` 改为合并，不再覆盖链上现金流脚本追加的分类；`refresh_transfers` 在增量读取被翻页上限截断时也标为截断。`wallet_chain_carry.py`：回执读不到的转账不计入转移成本；组的合计按成员名单取现金和官方数，有成员缺数时残差留空。
- `dq` 在真实数据上崩溃：DuckDB 的可空整数列返回 `pd.NA`，原先用 `x == x` 判断缺失值会抛 `TypeError: boolean value of NA is ambiguous`。`dq`、`pnl` 与 CLI 中同类判断统一改用 `pd.notna`。
- `dq` 结果写 Parquet 失败：截断检查把运行状态字符串（如 `run_capped`）写进 `value`/`threshold` 列，与数值混在一起。现在这两列只要含非数值就整列按文本写出。
- **PnL 手续费**：实测 `/v2/activity` 的 TRADE 行没有手续费字段，但 `usdc_size` 已含手续费（买入 = 数量×价格 + 手续费，
  卖出 = 数量×价格 − 手续费；一个历史完整抓取的钱包上，差额合计与 user-stats `fees_paid` 分毫不差）。原先账本把它当作不含手续费，
  所以本地手续费显示为 0；之后若接上链上手续费（`chain`），同一笔手续费会被重复扣除。现在成交按 数量×价格 入账，差额记为
  `FEE:activity_implied`，优先级低于链上与 API 字段（同一笔交易只记一次），净现金流不变。
- PnL 对账：API 的 `realized_pnl` 已扣手续费，改为与本地 `realized − fees`（`realized_net_*`）比较；API 的 `fees_paid`
  为负数，改为取反后比较。
- PnL 对账：API 的 `realized_pnl` 包含已结算但未赎回的持仓（其 `unrealized_pnl` 不含这部分；在一个有 166 个已结算未赎回
  亏损 token 的钱包上，本地不含这部分的未实现盈亏与 API 相差 0.45%）。现改为与本地 `realized − fees + settlement_unredeemed`
  （`realized_net+unredeemed_*`）比较。
- **推断 activity 未列出的拆分（SPLIT）**：做市钱包在短周期 Crypto 市场里把 1 美元拆成两边各一份，卖出一边、赎回其余，
  但 `/v2/activity` 不列出大部分拆分（一个钱包 16,141 个市场只有 363 条 SPLIT）。账本因此把卖出和赎回所得记为零成本利润
  （例如本地 +86.5 万，API −690）。现在按市场追踪每个结果的持有量：两边卖出/赎回都超过取得时，推断一笔
  min(两边缺口) 份、每份 1 美元的拆分（`SPLIT:inferred`），汇总里报告 `inferred_split_markets` / `inferred_split_usdc`。
  只有一边有缺口时不推断；neg-risk 市场不推断（其中的转换也会造成两边缺口，一个钱包据此推断的拆分 99% 落在 neg-risk 市场、结果反而偏差 −253%）。用 30 个钱包与 API `economic_pnl` 对比选定此规则：已对得上的钱包全部不变，8 个做市钱包的差距
  由数千到十万以上百分比降到 3%–158%；取较大缺口或一边缺口也推断的规则会破坏原本对得上的钱包。`pnl.infer_unlisted_splits` 可关闭。
- **activity 丢行**（影响 PnL）：
  - 没有 token 的行（MERGE、REDEEM 等）的主键不含市场：同一笔批量合并交易里，两个市场合并了相同份数时，第二行被当成重复丢掉
    （存档中实测 114 行 MERGE、约 5.2 万美元）。现在这类行的主键加入 `condition_id`；有 token 的行主键不变。
  - 同一次响应里完全相同的成交（同交易、同价、同量）是多笔真实成交（后续合并的份数要靠它们才够），原先只保留一行。现在第一行
    保留原主键，其余加序号；`trades` 同样处理。
  - 已有数据库在打开时执行一次迁移，把已存的无 token 行改为新主键（另记于 `schema_migrations`），避免重抓时重复入库；
    丢掉的行需用 `fetch-wallet --since all --force` 重抓找回。钱包 0xa163 修复后，总盈亏与 API 相差由 −2.76% 变为 +0.71%。
- 对账可比性：从头抓取（`since=all`）且未截断的历史本身就是完整的，即使 user-stats 没有 `join_date` 也算可比（此前一律判为不可比）。
- 清洗规则 `duplicate_fill` 改按行主键判重：原先按成交字段判重，会把抓取时特意保留的「同一响应里完全相同的多笔真实成交」再删一次，使成交笔数和成交量略少（抽样钱包 a163 少 34 笔、93fb 少 4 笔）；盈亏不受影响（账本不经过此清洗）。没有行主键时仍按字段判重。
- 对账可比性判断误把已抓全的钱包当成截断：只要该钱包有任何一次运行被截断就算截断，哪怕之后 `since=all` 的完整运行已覆盖全部历史。
  现在取所有运行已覆盖区间的并集，从最新处往回连续延伸；只有这段连续区间起点晚于任一运行要求的起点时才算截断。
- 覆盖率误报：`/v2/trades` 没有排序参数，按 7 天分片从新到旧抓取；分片在中途被页数上限截断时，原先完全不记录已覆盖区间，
  `dq` 便把已存了 10,000 笔成交（6 天）的钱包算成 0% 覆盖。现在只要该分片返回的条目实测按时间从新到旧排列（逐条检查，
  不假定），就记录 [最早一条, 分片结束] 为已覆盖；顺序不符时仍不记录。2026-12-17 抽查的 41 个 `/v2/trades` 分片全部是从新到旧。
- 回测在完整 Crypto 目录（约 14.5 万个市场）上几乎卡死：每个回放事件都遍历全部市场。策略现在只遍历有回放数据的市场，
  幸存者偏差统计仍按全部市场计算。

## [0.2.0] - 2026-12-17

### 变更
- **`markets` 按结束时间窗口抓取**：Gamma 的 keyset 列表按 id 升序返回，原先带翻页上限时只能拿到最早的事件。现在按
  `end_date_min` / `end_date_max` 窗口抓取，每个 UTC 日一段，每段读完所有页；已结束市场默认最近 30 天
  （`markets.closed_backfill_days`），未结束市场取现在前 24 小时到后 48 小时内结束的。已过去两天以上的分段抓完即跳过，
  较新的分段每小时最多重抓一次。`run-phase 1` 不再加翻页上限（`phases.markets_max_pages: null`）。
- `events_keyset` 每页改为 100 个事件。
- `price-history` / `holders` 的 `--from-markets N` 只取最近 48 小时内结束、已开始的 up/down 市场，按结束时间从新到旧；
  加 `--any-market` 可包含其他 Crypto 市场。

### 新增
- `markets` 的 `--end-date-min`、`--end-date-max`（日期、`now`，或 `now-7d`、`now+48h` 这类偏移）、`--slice-hours`，
  以及保留旧行为的 `--unbounded`。
- 周期优先取事件 series 的 `recurrence`（映射表 `crypto_filter.series_recurrence`，取值尚未对照真实数据核实），
  取不到时再按标题和 slug 判断。`markets` 表新增 `series_slug`、`series_recurrence`、`cadence_source` 三列，
  旧数据库打开时自动加列。

### 修正
- `--refresh` 的已结束市场水位线只看结束时间不晚于现在的市场。原先结束日期在 2028 年、但已提前关闭的市场会把水位线
  推到 2027-12-30，之后每天都抓不到新结束的市场。
- 「Bitcoin above … on December 16, 8PM ET」这类按小时的价格目标市场原先被标成 daily，现在标为 1h。
- 每页抓到的市场立即入库，中途中断后续跑不会漏掉已记为完成的页。

## [0.1.0] - 2026-12-17

首个版本：Polymarket Crypto 板块只读研究工具包 `pmresearch`。不下单、不签名、不需要私钥。

### 新增
- **数据采集**：Gamma 市场、Data API v2（成交、活动、持仓、PnL、排行榜等，按游标翻页）、CLOB 盘口与价格历史、WebSocket 盘口录制、Binance K 线、Blockscout 与 Polygon RPC 链上日志。统一限速、重试、原始响应存档和断点续传。
- **存储**：DuckDB + Parquet，单写入者；盘口先写分段 Parquet，再用 `merge-books` 合并。
- **分析**：数据清洗、FIFO 与平均成本两种 PnL（手续费单列）、窗口指标、可解释评分（含 `legacy_v1` 预设）、16 类策略特征标签。
- **回测**：事件驱动引擎，按生效日期取手续费和吃单延迟；内置结构套利（pair cost）和临近结算热门方（late favorite）两个策略。
- **质量检查与报告**：`dq` 检查覆盖率、截断和数据新鲜度；`report` 生成报告。
- **命令行**：`status`、`markets`、`leaderboard`、`wallets`、`fetch-wallet`、`pnl`、`metrics`、`score`、`features`、`record-books`、`merge-books`、`chain`、`klines`、`price-history`、`transfers`、`holders`、`user-pnl`、`biggest-winners`、`backtest`、`dq`、`report`、`run-phase`。
- **部署**：`scripts/run_local.sh`、crontab 示例、systemd 定时器、Dockerfile 与 docker-compose。
- **文档与许可证**：中文 `README.md`（用途、安装、命令、配置、发布流程、限制说明）和 MIT 许可证 `LICENSE`。
- **版本发布**：语义化版本标签、本更新日志、`scripts/release.py` 发布辅助脚本、GitHub Actions 的 CI 和 Release 工作流（推送 `v*` 标签后自动测试、构建 wheel 与 sdist 并发布）。

### 说明
- 单元测试全部用合成数据，还没有连真实接口跑过；第一次在本机运行前，请对照官方文档核对配置里 `verified: false` 的接口。
- 日志和错误信息里会隐去 `.env` 中设置的 RPC 地址和各类 Key。
- `.env`、`data/`、`logs/`、`reports/` 和 DuckDB 文件不进仓库。
