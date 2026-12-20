# W4 第二段所需的现货价格：Polygon 上的 Chainlink 价格

日期：2026-12-20（UTC）。分支：`claude/chain-evidence`。需求见 `claude/awesome-lovelace-wua23k` 分支 `docs/wallet_research/W4_design.md` 第 5 节（提交 82091a7，只读，没有合并）。

全程只读：没有私钥、没有签名、没有下单、没有动资金；节点地址只从环境变量 `POLYGON_RPC_URL` 读取，没有打印、记录或提交。

## 0. 先说结论

1. **四个代理合约地址都对。** 设计文档里凭记忆写的地址逐个核实过：`description()` 分别返回「BTC / USD」「ETH / USD」「SOL / USD」「XRP / USD」，`decimals()` 都是 8。
2. **整个时间段每个币种只有一个聚合合约。** BTC、ETH 在第 3 阶段，SOL、XRP 在第 2 阶段，都从 2024-04 开始；上一阶段的聚合合约最后一次更新在 2024-08-06，早于 2025-07-01。
3. **取到了每一次更新。** 2025-07-01 00:00 到 2026-12-20 00:00（区块 73,425,356 到 99,346,183），四个币种共 5,559,429 次更新，一次不缺。更新间隔中位数 33 秒，远低于 5 分钟的要求。
4. **每天美东 12:00 前后 10 分钟都有更新。** 537 天里，四个币种都没有一天在 11:50 到 12:10 之间没有更新；每个 20 分钟窗口有 27 到 51 次更新，中位数 36 到 37 次。
5. **Binance 不能访问**（HTTP 451），没有取，也没有绕。
6. 交付的两个文件在 `docs/wallet_research/w4_spot/`，见第 3 节。

## 1. 合约（逐个核实过）

| 币种 | 代理合约（核实过） | description() | decimals() | 当前阶段 | 这一阶段的聚合合约 | 该阶段第一轮 | 上一阶段最后一次更新 |
|---|---|---|---|---|---|---|---|
| BTC | `0xc907E116054Ad103354f2D350FD2514433D57F6f` | BTC / USD | 8 | 3 | `0x014497a2aef847c7021b17bff70a68221d22aa63` | 2024-04-17 | 2024-08-06 |
| ETH | `0xF9680D99D6C9589e2a93a78A04A279e509205945` | ETH / USD | 8 | 3 | `0x63db7e86391f5d31bab58808bcf75edb272f4f5c` | 2024-04-17 | 2024-08-06 |
| SOL | `0x10C8264C0935b3B9870013e057f330Ff3e9C56dC` | SOL / USD | 8 | 2 | `0x35b19a67a41282e39c32650b863f714eb95dacf5` | 2024-04-02 | 2024-08-06 |
| XRP | `0x785ba89291f676b5386652eB12b30cF361020694` | XRP / USD | 8 | 2 | `0x8d5e29ff3b3f55d58abb165ea9ce3886c0a43fc7` | 2024-04-17 | 2024-08-06 |

各阶段的全部聚合合约（`phaseAggregators(i)`）：
- BTC：1 `0x8cef6c6ffe05ef3598c76581e878c5bd487a8278`，2 `0x9b489f7fffa89ea450e3121603e79d9093a9396e`，3 `0x014497a2aef847c7021b17bff70a68221d22aa63`
- ETH：1 `0x18ee79dce0cac599cbcc972db76dc562d7727414`，2 `0x4dd6655ad5ed7c06c882f496e3f42ace5766cb89`，3 `0x63db7e86391f5d31bab58808bcf75edb272f4f5c`
- SOL：1 `0x37b557dd3d3552c4daa4da935cf5bf2f3d04c8bf`，2 `0x35b19a67a41282e39c32650b863f714eb95dacf5`
- XRP：1 `0xa3f4500add9484c42461a9d7d52f2c034169f49a`，2 `0x8d5e29ff3b3f55d58abb165ea9ce3886c0a43fc7`

## 2. 怎么取的

- **节点限制：** `eth_getLogs` 每次最多 10 个区块，每个价格合约每天约更新 2,600 到 2,700 次。按设计文档的取法（17 个月逐段读 AnswerUpdated 日志）要约 260 万次调用，免费档做不到。
- **全部更新：** 改为直接读每一轮的数据。对每个代理合约调用 `getRoundData(phaseId << 64 | 轮次)`，用以太坊上通用的 Multicall3 合约（`0xcA11bde05977b3631167028862bE2a173976CA11`，`aggregate3`）把 2,000 轮打成一次 `eth_call`。四个币种共约 556 万轮，用了 2,993 次调用。每一轮的 updatedAt、价格、answeredInRound 都读到了。
- **每天美东 11:50 到 12:10：** 按设计文档用 `eth_getLogs` 读聚合合约的 AnswerUpdated（10 个区块一次，四个聚合合约放在同一次查询里），得到区块号；美东时间按 America/New_York 换算，自动处理夏令时（UTC 15:50–16:10 或 16:50–17:10）。这些日志和第一步读到的轮次逐条核对。
- **用到的调用：** `eth_chainId`、`eth_blockNumber`、`eth_getBlockByNumber`、`eth_getLogs`，以及 `eth_call`（只读，用于 description、decimals、phaseId、phaseAggregators、getRoundData、latestTimestamp 这些查询函数）。`eth_call` 不在仓库 `config.yaml` 的 `chain.allowed_methods` 里；这次只在 `scripts/w4_chainlink_spot.py` 里用，配置没改。
- **Binance：** 这台机器访问 `api.binance.com/api/v3/klines` 返回 HTTP 451（"Service unavailable from a restricted location"）。按要求记下，没有换别的域名或代理去绕。

## 3. 交付的文件

都在 `docs/wallet_research/w4_spot/`：

| 文件 | 列 | 说明 |
|---|---|---|
| `chainlink_5m.csv.gz` | asset、ts_unix、price、n_updates | ts_unix 是这 5 分钟的结束时间（UTC 秒），从 2025-07-01 00:05 到 2026-12-20 00:00；price 是 updatedAt ≤ ts_unix 的最后一次更新；n_updates 是 (ts_unix − 300, ts_unix] 内的更新次数，为 0 时 price 沿用上一次的价格 |
| `chainlink_noon_window.csv.gz` | asset、ts_unix、price、round_id、block_number | 每天美东 11:50:00 到 12:10:00（含两端）内的每一次更新；ts_unix 是 updatedAt；round_id 是聚合合约自己的轮次号（代理合约上的轮次号 = phaseId × 2^64 + round_id） |
| `chainlink_summary.json` | | 第 4 节的统计，脚本生成 |

价格单位是美元（Chainlink 的 USD 报价，不是 USDT），已经除以 10^decimals（四个都是 8 位）。

## 4. 统计

| 币种 | 时间段内的更新次数 | 聚合合约轮次 | 更新间隔中位数 | 90% 分位 | 最长间隔 | 超过 5 分钟的间隔 | 5 分钟文件行数 | 其中没有更新的 5 分钟 | 中午窗口文件行数 | 中午前后 10 分钟内没有更新的天数 |
|---|---|---|---|---|---|---|---|---|---|---|
| BTC | 1,391,990 | 2,716,005 – 4,107,994 | 33 秒 | 35 秒 | 21.6 分钟 | 8 | 154,656 | 11 | 19,447 | 0 / 537 |
| ETH | 1,416,107 | 2,725,680 – 4,141,786 | 33 秒 | 34 秒 | 26.5 分钟 | 7 | 154,656 | 11 | 19,961 | 0 / 537 |
| SOL | 1,374,516 | 3,242,395 – 4,616,910 | 33 秒 | 35 秒 | 26.7 分钟 | 9 | 154,656 | 13 | 19,069 | 0 / 537 |
| XRP | 1,376,816 | 2,710,725 – 4,087,540 | 33 秒 | 35 秒 | 26.3 分钟 | 8 | 154,656 | 11 | 19,126 | 0 / 537 |

- **区块范围：** 整个时间段是区块 73,425,356（2025-07-01 00:00 UTC）到 99,346,183（2026-12-20 00:00 UTC 前最后一个区块）；中午窗口的日志落在区块 73,451,410 到 99,329,783。
- **超过 5 分钟没有更新的时段**（四个币种基本同时，像是喂价网络整体停顿）：2025-07-30 美东 07:34 起约 20 分钟；2025-10-08 16:16 起约 5 分钟；2025-12-11 12:22 起约 15 到 27 分钟（BTC 在 12:38 又停了 11 分钟），17:10 前后约 6 到 9 分钟；2025-12-12 20:57 起 SOL 约 13 分钟；2026-01-12 11:26 起约 11 分钟；2026-01-27 11:06 起约 5 到 8 分钟；2026-09-19 15:15 起约 9 到 22 分钟。其中离中午最近的是 2025-12-11（停顿从 12:22 开始，在窗口之后）和 2026-01-12（11:26 到 11:37，在窗口之前），所以没有一天的窗口是空的。
- **核对：** 中午窗口的每一条日志（共 77,603 条）都和逐轮读到的数据对上了：轮次、updatedAt、价格完全一致。时间段内没有价格为零或负数的轮次，也没有 answeredInRound 和轮次不一致的情况（没有过期的轮次）。
- **调用次数：** 逐轮读取 2,993 次 `eth_call`；中午窗口约 3.9 万次 `eth_getLogs` 和找区块用的 `eth_getBlockByNumber`；核实合约约 50 次。全程按每次至少间隔 0.2 到 0.25 秒发送，遇到 429 就退避，没有一次因为限速最终失败。中午窗口那一步跑到 2 小时的后台时限被停过一次（已完成 496 天，按天保存），续跑后完成。

## 5. 注意

- 这是 Chainlink 链上价格，不是结算用的 Binance USDT 交易对。两者的差（美元对 USDT 的基差、各自的取价方式）这次没法测，因为 Binance 不可访问。
- 按设计文档，日期类价格市场的结算来源是 Binance USDT 交易对的 1 分钟 K 线；这里的链上价格只能作为替代，基差要在 W4 的检验里量。
- 全部 556 万条原始更新没有放进仓库（解压后约 200 MB），保存在本地 `reports/generated/w4_spot/rounds_*.parquet`；需要的话可以按别的粒度重新生成。

## 6. 重跑

```
.venv/bin/python scripts/w4_chainlink_spot.py rounds   # 全部轮次（可中断后续跑）
.venv/bin/python scripts/w4_chainlink_spot.py window   # 每天中午前后 20 分钟的日志（可中断后续跑）
.venv/bin/python scripts/w4_chainlink_spot.py build    # 写出两个文件和统计
```
