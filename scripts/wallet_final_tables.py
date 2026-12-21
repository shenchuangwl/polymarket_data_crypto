"""Wallet research, final report: the per-wallet table (docs/wallet_research/FINAL_wallets.md).

Every number is read from files produced earlier; nothing is computed from new data:
  --sample    W1 sample table (reports/generated/wallet_research/sample.csv): tier, status, official economic PnL
              (/v2/user-stats snapshot 2026-12-20 06:11 UTC), Crypto PnL ratio, Crypto volume share, last 90 days;
  --labels    W2 labels (docs/wallet_research/w2_labels.csv): strategy code, confidence, note (judgement);
  --chain     chain check labels (w2_labels_chain.csv from branch claude/chain-evidence, commit 3e33866, read with
              `git show`): maker share by USDC on chain, confidence after the check, note (judgement);
  --features  W2 features (reports/generated/wallet_research/w2_wallet_features.csv): local-ledger PnL per USDC bought
              and the taker share by fill count (W2 estimate).

    git show 3e33866:docs/wallet_research/w2_labels_chain.csv > /tmp/w2_labels_chain.csv
    .venv/bin/python scripts/wallet_final_tables.py --chain /tmp/w2_labels_chain.csv
"""

from __future__ import annotations

import argparse
from pathlib import Path

import pandas as pd

ORDER = ["P1", "P3", "T1", "P2", "E1", "M1", "X", "D1", "L1", "T2", "L2"]
TITLES = {"P1": "日期类价格市场：两边分别买入、凑成一套后合并", "P3": "15 分钟和 1 小时涨跌盘：整轮在两边分批买入，凑成一套",
          "T1": "押币价大跌：低价买「某日前跌到某价」", "P2": "多档位日期市场：买深度价内档位，加方向性",
          "E1": "事件信息或一次性异常", "M1": "日期类市场做市：买卖都做，不持有到结算", "X": "混合，分不清",
          "D1": "涨跌盘一轮之内的方向性挂单", "L1": "涨跌盘收盘后，以约 0.99 买已确定的赢家",
          "T2": "系统性买极便宜的冷门", "L2": "涨跌盘收盘后，在结果还没确定的轮次里下注"}


def money(x) -> str:
    if pd.isna(x):
        return ""
    return f"{x / 1e4:,.1f} 万" if abs(x) >= 1e4 else f"{x:,.0f}"


def pct(x) -> str:
    return "" if pd.isna(x) else f"{100 * x:.0f}%"


def clean(s) -> str:
    return "" if pd.isna(s) else str(s).replace("|", "/").replace("\n", " ")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--sample", default="reports/generated/wallet_research/sample.csv")
    ap.add_argument("--labels", default="docs/wallet_research/w2_labels.csv")
    ap.add_argument("--chain", required=True)
    ap.add_argument("--features", default="reports/generated/wallet_research/w2_wallet_features.csv")
    ap.add_argument("--out", default="docs/wallet_research/FINAL_wallets.md")
    a = ap.parse_args()
    s = pd.read_csv(a.sample)
    lab = pd.read_csv(a.labels)
    ch = pd.read_csv(a.chain)
    f = pd.read_csv(a.features, usecols=["wallet", "pnl_per_usdc", "taker_share_fills"])
    d = lab.merge(s[["wallet", "name", "tier", "status", "economic_pnl", "crypto_ratio", "crypto_share_ext",
                     "pnl_last_90d"]], on="wallet", how="left")
    d = d.merge(ch[["wallet", "chain_check", "maker_share_usdc", "basis", "w2_conclusion", "confidence_after",
                    "note"]].rename(columns={"note": "chain_note"}), on="wallet", how="left")
    d = d.merge(f, on="wallet", how="left")
    d["layer"] = d.apply(lambda r: "观察" if "watch" in str(r["status"]) else r["tier"], axis=1)
    d["conf"] = d.apply(lambda r: r["confidence"] if pd.isna(r["confidence_after"]) or r["confidence_after"] == r["confidence"]
                        else f"{r['confidence']} → {r['confidence_after']}", axis=1)
    d["code"] = pd.Categorical(d["code"], ORDER, ordered=True)
    d = d.sort_values(["code", "economic_pnl"], ascending=[True, False])
    out = ["# 逐个地址（由 scripts/wallet_final_tables.py 生成）", "",
           "- **官方盈利：** /v2/user-stats 的经济盈利（2026-12-20 06:11 UTC 快照）。",
           "- **Crypto 盈利占比：** 排行榜 Crypto 盈利除以官方经济盈利；**Crypto 成交占比：** 成交额里 Crypto 市场的占比（W1 补充关键词口径）。",
           "- **近 90 天：** 官方累计盈利序列最近 90 天的变化。",
           "- **每 1 美元：** 本地账按市场汇总的盈亏除以买入额。B 层只算 W2 的 3 天窗口；观察名单的本地账和官方差 7% 左右。",
           "- **吃单（按条）：** W2 用公开接口估计的吃单比例。**挂单（按金额，链上）：** 链上核对测得的挂单成交额占比，是抽样，A 层误差可到 ±30 个百分点。",
           "- **可信度：** W2 的判断；有箭头的是链上核对后改的。",
           "- **说明：** 前半是 W2 的归类说明，「链上：」之后是链上核对的说明（分支 claude/chain-evidence 提交 3e33866）。都是判断，不是测量。",
           "- **每种做法的交易模式、盈利来源、适用条件和风险：** 见 FINAL_report.md 第 2 节，同一代码的地址共用。", ""]
    for code, g in d.groupby("code", observed=True, sort=False):
        out += [f"## {code} {TITLES.get(code, '')}（{len(g)} 个）", "",
                "| 名字 | 地址 | 层 | 官方盈利（美元） | Crypto 盈利占比 | Crypto 成交占比 | 近 90 天 | 每 1 美元 | 吃单（按条） "
                "| 挂单（按金额，链上） | 可信度 | 说明 |",
                "|---|---|---|---|---|---|---|---|---|---|---|---|"]
        for r in g.itertuples():
            hexlike = isinstance(r.name, str) and len(r.name) > 20 and all(c in "0123456789abcdefABCDEFx-" for c in r.name)
            name = r.name if isinstance(r.name, str) and not hexlike else r.wallet[:10]
            note = clean(r.note)
            if isinstance(r.chain_note, str):
                note += ("；" if note else "") + "链上：" + (f"{clean(r.w2_conclusion)}。" if isinstance(r.w2_conclusion, str) else "") + clean(r.chain_note)
            pps = "" if pd.isna(r.pnl_per_usdc) else f"{100 * r.pnl_per_usdc:+.1f} 美分"
            out.append(f"| {name} | `{r.wallet}` | {r.layer} | {money(r.economic_pnl)} | {pct(r.crypto_ratio)} | "
                       f"{pct(r.crypto_share_ext)} | {money(r.pnl_last_90d)} | {pps} | {pct(r.taker_share_fills)} | "
                       f"{pct(r.maker_share_usdc)} | {r.conf} | {note} |")
        out.append("")
    Path(a.out).write_text("\n".join(out) + "\n", encoding="utf-8")
    print(f"written {a.out}: {len(d)} wallets")


if __name__ == "__main__":
    main()
