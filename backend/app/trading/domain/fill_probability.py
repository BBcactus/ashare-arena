"""贴板排队的「成交概率」层（owner 2026-11-25 追加，口径见 docs/trading-engine.md §5.1）。

`matching.plan_seal_queue` 是**确定性队列**：用封单量差分与累计成交量差分推断排在
前面的还有多少股、什么时候轮到自己。但真实打板还有一层不确定性——同样的队列位置，
有的板封得死、有的板尾盘松动；封单额占流通市值越大、封得越久、开板越少，队尾小单
被吃到的概率越低。

这里把这组特征映射成 0~1 的「本轮轮到我」概率，撮合侧用 `bernoulli_uniform`
按 `(order_id, 快照时间)` 做稳定哈希抽样决定是否放行；关掉
`match_fill_probability_enabled` 就退回纯确定性队列。

口径与局限（必须与文档一致，别在这里偷偷改公式）：

- 分档是**先验/经验档，不是拟合公式**。校准脚本
  `backend/scripts/calibrate_fill_probability.py` 用库里历史贴板片段统计每个
  封单强度档的确定性成交率与样本量；样本来自我们自己的采集范围（几百只票、
  30 秒粒度），量小且偏，所以只保证**单调方向**（封单越强、封得越久 → 概率越低），
  不承诺点估计精度。换档必须带样本量。
- 特征缺失（当日还没采到 `seal_snapshot` / `zt_pool`）→ 概率返回 `None`，
  撮合按确定性队列走，不给假概率。
- 概率只决定**队首这一轮放不放行**，不改变队列位置，也不改变成交价（仍是板价）。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime

#: 封单额 / 流通市值（小数，0.0174 = 1.74%）→ 先验成交概率。封得越厚越难轮到。
#:
#: 档位数字来自 `scripts/calibrate_fill_probability.py` 的实测（只读，2026-11-25，
#: 最近 5 天 77 只贴板票，模拟 100 股、let_ratio=0 的**结构可成交率**）：
#: ≤1% 档 19 票 → 42%，1%~3% 档 30 票 → 7%，3%~8% 档 18 票 → 0%，>8% 档 10 票 → 0%。
#: 先验取比结构上限更低的数（结构上限只是「有没有机会」，不含「机会来了能不能抢到」）；
#: 3%~8% 与 >8% 实测无法区分，只能靠夹逼下限保留极小概率。样本量不足以下点估计结论，
#: 调档必须重跑校准脚本并在文档里带上新样本量。
SEAL_RATIO_BUCKETS: tuple[tuple[float, float], ...] = (
    (0.01, 0.35),   # ≤ 1%
    (0.03, 0.08),   # 1%~3%
    (0.08, 0.03),   # 3%~8%
)
#: 超过最后一档（> 8%）的超厚封单。
SEAL_RATIO_DEEP = 0.02
#: 已封板时长（分钟）≥ 阈值 → 乘数。时间越久，愿意卖的越少，越难轮到。
DURATION_FACTORS: tuple[tuple[int, float], ...] = ((120, 0.5), (60, 0.6), (30, 0.8))
#: 当日开板次数 ≥ 阈值 → 乘数。开过板说明抛压松，更容易挤进去。
BREAK_FACTORS: tuple[tuple[int, float], ...] = ((3, 1.6), (1, 1.3))
#: 距收盘 ≤ 阈值（分钟）→ 乘数。尾盘放量，稍容易成交。
CLOSE_FACTOR = (30, 1.2)
#: 当日封单量分位（0=最小，1=当日峰值）≥ 阈值 → 乘数。接近当日峰值说明还在加单。
SEAL_RANK_FACTOR = (0.8, 0.8)
#: 概率夹逼区间：下限保留「有可能成交」，上限留出「几乎一定成交但不保证」。
PROBABILITY_FLOOR = 0.02
PROBABILITY_CEIL = 0.9


@dataclass(frozen=True, slots=True)
class FillFeatures:
    """概率模型输入。每个字段都允许 `None`——拿不到就不当 0。"""

    seal_ratio: float | None = None      # 封单额 / 流通市值（小数）
    seal_qty: int | None = None          # 当前封单量（股）
    seal_qty_rank: float | None = None   # 当日封单量分位（0~1，1 = 当日最大）
    sealed_minutes: int | None = None    # 已封板时长（分钟）
    break_count: int | None = None       # 当日开板次数
    minutes_to_close: int | None = None  # 距收盘分钟数


def estimate_fill_probability(features: FillFeatures) -> float | None:
    """特征 → 0~1 成交概率；`seal_ratio` 缺失则返回 `None`（退化确定性队列）。

    映射顺序固定：封单强度档 → 封板时长乘数 → 开板次数乘数 → 封单分位乘数 →
    尾盘乘数 → 夹逼。改这里等于改口径，必须同步文档与校准脚本里的档位。
    """
    if features.seal_ratio is None:
        return None
    probability = SEAL_RATIO_DEEP
    for upper, value in SEAL_RATIO_BUCKETS:
        if features.seal_ratio <= upper:
            probability = value
            break

    if features.sealed_minutes is not None:
        for threshold, factor in DURATION_FACTORS:
            if features.sealed_minutes >= threshold:
                probability *= factor
                break

    if features.break_count:
        for threshold, factor in BREAK_FACTORS:
            if features.break_count >= threshold:
                probability *= factor
                break

    if features.seal_qty_rank is not None and features.seal_qty_rank >= SEAL_RANK_FACTOR[0]:
        probability *= SEAL_RANK_FACTOR[1]

    if (
        features.minutes_to_close is not None
        and 0 <= features.minutes_to_close <= CLOSE_FACTOR[0]
    ):
        probability *= CLOSE_FACTOR[1]

    return round(min(PROBABILITY_CEIL, max(PROBABILITY_FLOOR, probability)), 4)


def bernoulli_uniform(order_key: str, snapshot_ts: datetime | None) -> float:
    """稳定哈希 → [0, 1) 的均匀数，作为本轮抽样的骰子。

    种子 = `order_id | 快照时间`：同一订单同一快照重放结果一致（服务重启不翻案、
    回测可复现），不同快照之间相互独立。用 sha256 而不是内置 `hash()`——后者带
    进程级随机盐，重启就会变。
    """
    material = f"{order_key}|{snapshot_ts.isoformat() if snapshot_ts else '-'}"
    digest = hashlib.sha256(material.encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big") / float(1 << 64)
