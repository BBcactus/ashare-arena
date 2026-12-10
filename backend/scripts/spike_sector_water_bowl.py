"""一次性 spike：板块水位「碗模型」数据可得性 + 预测力验证。

只读，不写库。用主 checkout 的 `backend/.env` 里 DATABASE_URL（asyncpg）。
设计文档：docs/design/sector-water-bowl.md。

用法（主 checkout venv，UTF-8 控制台）：
    cd backend
    PYTHONIOENCODING=utf-8 python -m scripts.spike_sector_water_bowl inventory
    PYTHONIOENCODING=utf-8 python -m scripts.spike_sector_water_bowl predict --kind industry
    PYTHONIOENCODING=utf-8 python -m scripts.spike_sector_water_bowl predict --kind concept
"""

from __future__ import annotations

import argparse
import asyncio
import os
from pathlib import Path

import asyncpg
import numpy as np
import pandas as pd


def _dsn() -> str:
    """优先环境变量；否则读主 checkout 的 .env（worktree 无 .env）。"""
    raw = os.environ.get("DATABASE_URL")
    if not raw:
        candidates = [
            Path("D:/projects/ashare-arena/backend/.env"),
            Path(__file__).resolve().parents[1] / ".env",
        ]
        for path in candidates:
            if path.exists():
                for line in path.read_text(encoding="utf-8").splitlines():
                    if line.startswith("DATABASE_URL="):
                        raw = line.split("=", 1)[1].strip()
                        break
            if raw:
                break
    if not raw:
        raise SystemExit("DATABASE_URL 未配置")
    return raw.replace("postgresql+asyncpg://", "postgresql://")


async def inventory(conn: asyncpg.Connection) -> None:
    print("== 数据库 ==")
    print(await conn.fetchval("select current_database()"))

    print("\n== sector_daily 行数与日期范围（按 kind） ==")
    for r in await conn.fetch(
        """
        select kind, count(*) n, count(distinct trade_date) days,
               min(trade_date) d0, max(trade_date) d1,
               count(*) filter (where rank_pct is not null) rank_pct_n,
               count(*) filter (where crowd is not null) crowd_n,
               count(*) filter (where share_delta is not null) share_delta_n,
               count(*) filter (where main_net is not null) main_net_n,
               count(*) filter (where zt_count is not null) zt_n,
               count(*) filter (where up_count is not null) up_n
        from sector_daily group by kind order by kind
        """
    ):
        print(dict(r))

    print("\n== 其他表范围 ==")
    for table, col in [
        ("sector_flow_daily", "trade_date"),
        ("sector_flow_tick", "trade_date"),
        ("sector_daily_local", "trade_date"),
        ("sector_member_snapshot", "snapshot_date"),
        ("stock_flow", "trade_date"),
        ("zt_pool", "trade_date"),
    ]:
        r = await conn.fetchrow(
            f"select count(*) n, count(distinct {col}) days, min({col}) d0, max({col}) d1 from {table}"
        )
        print(table, dict(r))

    print("\n== sector_flow_daily 覆盖（kind 由 sector_meta 映射） ==")
    for r in await conn.fetch(
        """
        select m.kind, count(*) n, count(distinct f.trade_date) days,
               min(f.trade_date) d0, max(f.trade_date) d1,
               count(*) filter (where f.main_net is not null) main_n,
               count(*) filter (where f.change_pct is not null) chg_n
        from sector_flow_daily f join sector_meta m on m.board_code=f.board_code
        group by m.kind order by m.kind
        """
    ):
        print(dict(r))

    print("\n== zt_pool 映射可得性 ==")
    print(
        "zt 行数 / 有 sector 名 / 名字能前缀匹配到 industry 板块:",
        await conn.fetchrow(
            """
            select count(*) total,
                   count(*) filter (where sector is not null) with_sector,
                   count(*) filter (where exists (
                        select 1 from sector_meta m
                        where m.kind='industry' and m.board_name like z.sector||'%'
                   )) prefix_matched
            from zt_pool z
            """
        ),
    )
    print(
        "zt 行按当前成分映射到 industry 板块（生产 sector_limit_up_counts 同口径）:",
        await conn.fetchrow(
            """
            select count(*) total, count(*) filter (where b.board_code is not null) mapped
            from zt_pool z
            left join (
                select sm.code, sm.board_code
                from sector_member sm join sector_meta m using(board_code)
                where m.kind='industry'
            ) b on b.code = z.code
            """
        ),
    )
    print(
        "industry / concept 板块数与成分数:",
        [
            dict(r)
            for r in await conn.fetch(
                """
                select m.kind, count(distinct sm.board_code) boards, count(*) members
                from sector_member sm join sector_meta m using(board_code)
                group by m.kind order by m.kind
                """
            )
        ],
    )


# --------------------------------------------------------------------------
# 预测力验证
# --------------------------------------------------------------------------

WINDOWS = (20, 30, 60, 120)


async def _load(
    conn: asyncpg.Connection, kind: str
) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    daily = await conn.fetch(
        """
        select board_code, trade_date, share::float8 share, amount::float8 amount
        from sector_daily where kind=$1
        """,
        kind,
    )
    flow = await conn.fetch(
        """
        select f.board_code, f.trade_date,
               f.main_net::float8 main_net,
               f.change_pct::float8 change_pct,
               f.main_pct::float8 main_pct
        from sector_flow_daily f join sector_meta m using(board_code)
        where m.kind=$1
        """,
        kind,
    )
    members = await conn.fetch(
        """
        select sm.board_code, sm.code
        from sector_member sm join sector_meta m using(board_code)
        where m.kind=$1
        """,
        kind,
    )
    zt = await conn.fetch("select trade_date, code from zt_pool")
    d = pd.DataFrame([dict(r) for r in daily])
    f = pd.DataFrame([dict(r) for r in flow])
    mem = pd.DataFrame([dict(r) for r in members])
    z = pd.DataFrame([dict(r) for r in zt])
    # 涨停池 → 板块（当前成分；industry 基本稳定，concept 有漂移，见文档）
    code2board = mem.drop_duplicates("code").set_index("code")["board_code"]
    z["board_code"] = z["code"].map(code2board)
    zt_cnt = (
        z.dropna(subset=["board_code"])
        .groupby(["trade_date", "board_code"])
        .size()
        .rename("zt_cnt")
        .reset_index()
    )
    member_cnt = mem.groupby("board_code").size().rename("member_cnt").reset_index()
    return d, f, zt_cnt, member_cnt


def _build(d: pd.DataFrame, f: pd.DataFrame, zt: pd.DataFrame, mem: pd.DataFrame) -> pd.DataFrame:
    d["trade_date"] = pd.to_datetime(d["trade_date"])
    f["trade_date"] = pd.to_datetime(f["trade_date"])
    zt["trade_date"] = pd.to_datetime(zt["trade_date"])
    zt_dates = set(zt["trade_date"].unique())
    df = d.merge(f, on=["board_code", "trade_date"], how="inner")
    df = df.merge(zt, on=["board_code", "trade_date"], how="left")
    # 只有涨停池真的有数据的交易日才把「无涨停」记成 0；早于 2026-10-16 的日子保持 NaN
    df["zt_cnt"] = np.where(df["trade_date"].isin(zt_dates), df["zt_cnt"].fillna(0), np.nan)
    df = df.merge(mem, on="board_code", how="left")

    dates = sorted(df["trade_date"].unique())
    boards = sorted(df["board_code"].unique())
    df = df.set_index(["board_code", "trade_date"]).sort_index()
    # 补齐日历：保证 shift(-1) 就是下一个交易日
    full_index = pd.MultiIndex.from_product([boards, dates], names=["board_code", "trade_date"])
    df = df.reindex(full_index).sort_index()

    def prev(col: str, n: int, how: str) -> pd.Series:
        s = df[col].groupby(level="board_code").shift(1)
        return s.groupby(level="board_code").transform(
            lambda x: getattr(x.rolling(n, min_periods=n), how)()
        )

    df["share_prev5_mean"] = prev("share", 5, "mean")
    df["crowd5"] = df["share"] / df["share_prev5_mean"]
    # 当前板块榜/水位接口的 rank_pct：横截面 share 名次（不是自身 60 日分位）
    df["rank_pct_cs"] = df.groupby(level="trade_date")["share"].rank(pct=True)

    for n in WINDOWS:
        amt_mean = prev("amount", n, "mean")
        amt_std = prev("amount", n, "std")
        flow_mean = prev("main_net", n, "mean")
        flow_std = prev("main_net", n, "std")
        abs_main = df["main_net"].abs().groupby(level="board_code").shift(1)
        absflow_mean = abs_main.groupby(level="board_code").transform(
            lambda x, n=n: x.rolling(n, min_periods=n).mean()
        )
        share_mean = prev("share", n, "mean")
        share_std = prev("share", n, "std")
        df[f"amount_ratio_{n}"] = df["amount"] / amt_mean
        df[f"amount_z_{n}"] = (df["amount"] - amt_mean) / amt_std
        df[f"flow_ratio_{n}"] = df["main_net"] / amt_mean  # 净流入 / 平时成交额
        df[f"flow_z_{n}"] = (df["main_net"] - flow_mean) / flow_std
        df[f"flow_absratio_{n}"] = df["main_net"] / absflow_mean
        df[f"share_ratio_{n}"] = df["share"] / share_mean
        df[f"share_z_{n}"] = (df["share"] - share_mean) / share_std
        df[f"bowl_{n}"] = amt_mean  # 碗容量：平时成交额

    # 标签：次日（同一 board 的下一个交易日）
    for col, name in (
        ("zt_cnt", "zt_next"),
        ("change_pct", "ret_next"),
        ("share", "share_next"),
    ):
        df[name] = df[col].groupby(level="board_code").shift(-1)
    df["share_chg_next"] = df["share_next"] / df["share"] - 1
    df["zt_rate_next"] = df["zt_next"] / df["member_cnt"]
    # 自身「超常涨停」：次日涨停数 / 该板块近 10 个有涨停池数据日的日均涨停数（+0.5 平滑）
    df["zt_prev10_mean"] = prev("zt_cnt", 10, "mean")
    df["zt_surprise_next"] = df["zt_next"] / (df["zt_prev10_mean"] + 0.5)
    return df.reset_index()


def _ic_table(df: pd.DataFrame, indicators: list[str], label: str, min_n: int = 50) -> pd.DataFrame:
    rows = []
    for ind in indicators:
        ics = []
        for _, g in df.groupby("trade_date"):
            pair = g[[ind, label]].dropna()
            if len(pair) < min_n:
                continue
            ic = pair[ind].rank().corr(pair[label].rank())  # 无 scipy：秩相关=秩的 pearson
            if pd.notna(ic):
                ics.append(ic)
        if not ics:
            continue
        arr = np.array(ics)
        rows.append(
            {
                "indicator": ind,
                "label": label,
                "days": len(arr),
                "mean_ic": round(float(arr.mean()), 4),
                "ic_std": round(float(arr.std()), 4),
                "icir": round(float(arr.mean() / arr.std()), 3) if arr.std() else None,
                "t": round(float(arr.mean() / arr.std() * np.sqrt(len(arr))), 2)
                if arr.std()
                else None,
                "pos%": round(float((arr > 0).mean() * 100), 1),
            }
        )
    return pd.DataFrame(rows)


def _decile_lift(df: pd.DataFrame, indicators: list[str], label: str) -> pd.DataFrame:
    """按指标每日分 10 组，看第 10 组与第 1 组的标签差（同日横截面，再跨日平均）。"""
    rows = []
    for ind in indicators:
        lifts = []
        tops = []
        bottoms = []
        for _, g in df.groupby("trade_date"):
            g = g[[ind, label]].dropna()
            if len(g) < 100:
                continue
            try:
                q = pd.qcut(g[ind].rank(method="first"), 10, labels=False)
            except ValueError:
                continue
            top = g.loc[q == 9, label].mean()
            bot = g.loc[q == 0, label].mean()
            lifts.append(top - bot)
            tops.append(top)
            bottoms.append(bot)
        if not lifts:
            continue
        rows.append(
            {
                "indicator": ind,
                "label": label,
                "top10_mean": round(float(np.mean(tops)), 4),
                "bottom10_mean": round(float(np.mean(bottoms)), 4),
                "spread": round(float(np.mean(lifts)), 4),
                "spread_pos%": round(float((np.array(lifts) > 0).mean() * 100), 1),
            }
        )
    return pd.DataFrame(rows)


def _print(title: str, frame: pd.DataFrame) -> None:
    print(f"\n== {title} ==")
    if frame.empty:
        print("(empty)")
        return
    print(frame.to_string(index=False))


def _interaction_coefs(df: pd.DataFrame, label: str) -> pd.DataFrame:
    """同日横截面 OLS：label ~ z(flow_ratio_60) + z(log 碗容量) + 交互项，跨日平均系数。"""
    coefs = []
    for _, g in df.groupby("trade_date"):
        g = g[[label, "flow_ratio_60", "bowl_60"]].dropna()
        if len(g) < 100:
            continue
        x1 = (g["flow_ratio_60"] - g["flow_ratio_60"].mean()) / g["flow_ratio_60"].std()
        bowl = np.log(g["bowl_60"].clip(lower=1))
        x2 = (bowl - bowl.mean()) / bowl.std()
        X = np.column_stack([np.ones(len(g)), x1.to_numpy(), x2.to_numpy(), (x1 * x2).to_numpy()])
        y = g[label].to_numpy()
        try:
            beta, *_ = np.linalg.lstsq(X, y, rcond=None)
        except np.linalg.LinAlgError:
            continue
        coefs.append(beta)
    if not coefs:
        return pd.DataFrame()
    arr = np.array(coefs)
    names = ["const", "flow_ratio_60_z", "log_bowl_z", "flow×bowl"]
    rows = []
    for i, name in enumerate(names):
        rows.append(
            {
                "term": name,
                "mean_coef": round(float(arr[:, i].mean()), 6),
                "t": round(float(arr[:, i].mean() / arr[:, i].std() * np.sqrt(len(arr))), 2)
                if arr[:, i].std()
                else None,
                "pos%": round(float((arr[:, i] > 0).mean() * 100), 1),
                "days": len(arr),
            }
        )
    return pd.DataFrame(rows)


def _partial_ic_table(
    df: pd.DataFrame, indicators: list[str], label: str, controls: list[str], min_n: int = 50
) -> pd.DataFrame:
    """标签先对控制变量做同日横截面 OLS 取残差，再算残差与指标的秩相关（去掉控制变量的解释力）。"""
    rows = []
    for ind in indicators:
        ics = []
        for _, g in df.groupby("trade_date"):
            g2 = g[[ind, label] + controls].dropna()
            if len(g2) < min_n:
                continue
            C = np.column_stack([np.ones(len(g2))] + [g2[c].to_numpy() for c in controls])
            y = g2[label].to_numpy()
            try:
                beta, *_ = np.linalg.lstsq(C, y, rcond=None)
            except np.linalg.LinAlgError:
                continue
            resid = y - C @ beta
            ic = pd.Series(g2[ind].to_numpy()).rank().corr(pd.Series(resid).rank())
            if pd.notna(ic):
                ics.append(ic)
        if not ics:
            continue
        arr = np.array(ics)
        rows.append(
            {
                "indicator": ind,
                "label": label,
                "controls": "+".join(controls),
                "days": len(arr),
                "mean_ic": round(float(arr.mean()), 4),
                "ic_std": round(float(arr.std()), 4),
                "icir": round(float(arr.mean() / arr.std()), 3) if arr.std() else None,
                "t": round(float(arr.mean() / arr.std() * np.sqrt(len(arr))), 2)
                if arr.std()
                else None,
                "pos%": round(float((arr > 0).mean() * 100), 1),
            }
        )
    return pd.DataFrame(rows)


async def predict(kind: str) -> None:
    conn = await asyncpg.connect(_dsn())
    try:
        d, f, zt, mem = await _load(conn, kind)
    finally:
        await conn.close()
    df = _build(d, f, zt, mem)
    print(
        f"kind={kind} rows={len(df)} boards={df['board_code'].nunique()} "
        f"days={df['trade_date'].nunique()} "
        f"range={df['trade_date'].min().date()}..{df['trade_date'].max().date()}"
    )
    valid_zt = df["zt_next"].notna().sum()
    print(
        f"次日标签覆盖：zt_next 非空 {valid_zt}，ret_next 非空 {df['ret_next'].notna().sum()}；"
        f"含 zt 的日期 {df.loc[df['zt_next'].notna(), 'trade_date'].nunique()}"
    )

    indicators = [
        "share",
        "crowd5",
        "rank_pct_cs",
        "amount_ratio_20",
        "amount_ratio_60",
        "amount_z_60",
        "share_ratio_30",
        "share_ratio_60",
        "share_z_30",
        "share_z_60",
        "flow_ratio_20",
        "flow_ratio_30",
        "flow_ratio_60",
        "flow_ratio_120",
        "flow_z_30",
        "flow_z_60",
        "flow_absratio_30",
        "flow_absratio_60",
        # 规模/持续性对照：涨停数标签本身与板块大小强相关，必须把 size 放进来做基准
        "bowl_60",
        "member_cnt",
        "zt_cnt",
    ]
    for label in ("zt_next", "zt_rate_next", "zt_surprise_next", "ret_next"):
        sub = df if label == "ret_next" else df[df[label].notna()]
        _print(f"IC（{label}）", _ic_table(sub, indicators, label))
        _print(f"十分位 lift（{label}）", _decile_lift(sub, indicators, label))

    # 缩量分母污染：按市场成交额日变化切分
    market = df.groupby("trade_date")["amount"].sum()
    market_chg = market.pct_change()
    df_m = df.merge(market_chg.rename("market_chg").reset_index(), on="trade_date", how="left")
    shrink = df_m[df_m["market_chg"] < 0]
    expand = df_m[df_m["market_chg"] >= 0]
    for label in ("ret_next",):
        _print(
            "缩量日 IC（share/crowd5/flow_ratio_60）",
            _ic_table(shrink, ["share", "crowd5", "share_ratio_60", "flow_ratio_60"], label),
        )
        _print(
            "放量日 IC（同组指标）",
            _ic_table(expand, ["share", "crowd5", "share_ratio_60", "flow_ratio_60"], label),
        )
        _print(
            "缩量日 IC（zt_next）",
            _ic_table(
                shrink[shrink["zt_next"].notna()], ["share", "crowd5", "flow_ratio_60"], "zt_next"
            ),
        )
        _print(
            "放量日 IC（zt_next）",
            _ic_table(
                expand[expand["zt_next"].notna()], ["share", "crowd5", "flow_ratio_60"], "zt_next"
            ),
        )

    # share 与绝对资金流的一致性：share 上升是否等于自己流入变多
    print("\n== share 类指标 vs 绝对资金流（横截面 spearman，按日） ==")
    for shrink_flag, subset in (("缩量日", shrink), ("放量日", expand)):
        pairs = []
        for _, g in subset.groupby("trade_date"):
            g = g[["share", "crowd5", "share_ratio_60", "flow_ratio_60"]].dropna()
            if len(g) < 100:
                continue
            pairs.append(
                (
                    g["share"].rank().corr(g["flow_ratio_60"].rank()),
                    g["crowd5"].rank().corr(g["flow_ratio_60"].rank()),
                    g["share_ratio_60"].rank().corr(g["flow_ratio_60"].rank()),
                )
            )
        if pairs:
            arr = np.array(pairs)
            print(
                shrink_flag,
                f"share~flow_ratio_60 均值 {arr[:, 0].mean():.3f}  "
                f"crowd5~flow_ratio_60 均值 {arr[:, 1].mean():.3f}  "
                f"share_ratio_60~flow_ratio_60 均值 {arr[:, 2].mean():.3f}（{len(arr)} 天）",
            )

    # 增量信息：先扣掉「今日涨停数 + 板块大小」/「今日涨幅」，再看指标还能解释多少
    df["log_member"] = np.log(df["member_cnt"].clip(lower=1))
    core = [
        "share",
        "crowd5",
        "share_ratio_30",
        "share_ratio_60",
        "flow_ratio_20",
        "flow_ratio_60",
        "flow_z_60",
    ]
    # 涨停数标签零膨胀 + 规模非线性，线性残差控制会翻转符号（实测 share 控制 log 成分数后 IC=-0.57），
    # 不可解释，故只对连续型 ret_next 做控制；zt 标签只报原始 IC 与规模基准对照。
    _print(
        "增量 IC（ret_next，控制当日涨幅）",
        _partial_ic_table(df, core, "ret_next", ["change_pct"]),
    )

    # 与现有指标的横截面相关 + 「现有 crowd5 + 自身基线」等权组合是否更强
    print("\n== share_ratio_30 与现有指标的横截面秩相关（按日平均） ==")
    for other in ("share", "rank_pct_cs", "crowd5", "flow_ratio_60"):
        vals = []
        for _, g in df.groupby("trade_date"):
            g2 = g[["share_ratio_30", other]].dropna()
            if len(g2) < 100:
                continue
            ic = g2["share_ratio_30"].rank().corr(g2[other].rank())
            if pd.notna(ic):
                vals.append(ic)
        if vals:
            print(f"  share_ratio_30 ~ {other}: {round(float(np.mean(vals)), 3)}（{len(vals)} 天）")

    combo_rows = []
    for label in ("zt_rate_next", "ret_next"):
        ics, lifts, tops, bots = [], [], [], []
        for _, g in df.groupby("trade_date"):
            g2 = g[[label, "crowd5", "share_ratio_30"]].dropna()
            if len(g2) < 100:
                continue
            score = g2["crowd5"].rank() + g2["share_ratio_30"].rank()
            ic = score.rank().corr(g2[label].rank())
            if pd.notna(ic):
                ics.append(ic)
            n = len(g2)
            order = score.sort_values(ascending=False).index
            top = g2.loc[order[: max(1, n // 10)], label].mean()
            bot = g2.loc[order[-max(1, n // 10) :], label].mean()
            tops.append(top)
            bots.append(bot)
            lifts.append(top - bot)
        if ics:
            arr = np.array(ics)
            combo_rows.append(
                {
                    "combo": "crowd5+share_ratio_30（等权秩和）",
                    "label": label,
                    "days": len(arr),
                    "mean_ic": round(float(arr.mean()), 4),
                    "t": round(float(arr.mean() / arr.std() * np.sqrt(len(arr))), 2),
                    "top10_mean": round(float(np.mean(tops)), 4),
                    "bottom10_mean": round(float(np.mean(bots)), 4),
                    "spread": round(float(np.mean(lifts)), 4),
                    "spread_pos%": round(float((np.array(lifts) > 0).mean() * 100), 1),
                }
            )
    _print("组合指标（crowd5 + share_ratio_30）", pd.DataFrame(combo_rows))

    # 小碗假设：按碗容量（前 60 日均成交额）分三档，看 flow_ratio_60 的 IC
    if "bowl_60" in df:
        print("\n== 小碗假设：按 t-1 的 60 日平均成交额分三档 ==")
        terr = df.dropna(subset=["bowl_60"]).copy()
        terr["tier"] = pd.NA
        for idx in terr.groupby("trade_date").groups.values():
            part = terr.loc[idx]
            if len(part) < 30:  # 采集残缺日（个别日期只有个位数板块）跳过，不做分档
                continue
            q = pd.qcut(part["bowl_60"].rank(method="first"), 3, labels=["小碗", "中碗", "大碗"])
            terr.loc[idx, "tier"] = q.astype(str).to_numpy()
        terr = terr.dropna(subset=["tier"])
        for tier in ("小碗", "中碗", "大碗"):
            part = terr[terr["tier"] == tier]
            icr = _ic_table(
                part,
                ["flow_ratio_20", "flow_ratio_60", "share_ratio_30", "share_ratio_60"],
                "ret_next",
            )
            icr.insert(0, "tier", tier)
            _print(f"{tier}（ret_next）", icr)
            partz = part[part["zt_rate_next"].notna()]
            if len(partz):
                inds = ["flow_ratio_20", "flow_ratio_60", "share_ratio_30", "share_ratio_60"]
                icz = _ic_table(partz, inds, "zt_rate_next")
                icz.insert(0, "tier", tier)
                _print(f"{tier}（zt_rate_next）", icz)

    # 小碗假设的交互项：同日横截面回归 ret_next ~ z(flow_ratio_60) + z(log 碗容量) + 交互
    reg = _interaction_coefs(df, "ret_next")
    _print("小碗交互（ret_next ~ z(flow_ratio_60) × z(log 碗容量)）", reg)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["inventory", "predict"])
    parser.add_argument("--kind", default="industry")
    args = parser.parse_args()
    if args.command == "inventory":

        async def run() -> None:
            conn = await asyncpg.connect(_dsn())
            try:
                await inventory(conn)
            finally:
                await conn.close()

        asyncio.run(run())
    else:
        asyncio.run(predict(args.kind))


if __name__ == "__main__":
    main()
