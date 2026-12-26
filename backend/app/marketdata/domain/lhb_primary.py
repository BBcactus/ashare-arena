"""龙虎榜 primary 记录的共享确定性选择器（纯领域，零框架依赖）。

放在 domain 而不是 application，是因为消费方横跨两层：派生/评分/展示经
`lhb_stats` 转口（application 调用方专用，第 3 轮评审 P2-3 起 infrastructure
读侧一律直接 import 本模块——跨域 import 对端 application 是反向依赖），
适配器与本地快照读侧（infrastructure）也必须用同一判据——否则「等绝对净额」的
异常 primary 日会按各自代码的遍历序选出不同一条（C 片第 2 轮补单#4、第 3 轮
TRADE_ID 兜底）。依赖方向 infra/domain → domain 合法。
"""

from __future__ import annotations

from collections.abc import Iterable
from decimal import Decimal, InvalidOperation


def abs_net(value: object) -> Decimal:
    """任意形态的金额（Decimal / int / float / 数字串 / None）→ |Decimal|；不可解析/非有限按 0。

    各消费方的 `net_buy` 形状不同（domain 对象是 Decimal、SQL 投影行是 Numeric、
    profile payload 是 `str(Decimal)`），判据必须先归一到同一数域再比大小。

    第 6 轮评审 P1：NaN / ±Infinity 必须一并挡掉，不能进到比较步。
    `abs(Decimal("NaN"))` 不报错、返回 NaN，异常要等 `select_primary_trade_id`
    里 `key < best_key` 比较时才炸 `decimal.InvalidOperation`——候选是上游行/
    库内值（外部输入），一条脏值就让整个读侧折叠抛穿。仓库对非有限金额的既有
    口径就是「不可用」（`analysis.scoring`、`strategy.rule_condition`、
    `agent.watch` 都 `is_finite()` 判空），这里同款：非有限值按不可解析返回 0，
    不引入第三种哨兵值。
    """
    if value is None:
        return Decimal(0)
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return Decimal(0)
    if not amount.is_finite():
        return Decimal(0)
    return abs(amount)


def select_primary_trade_id(candidates: Iterable[tuple[str, object]]) -> str:
    """同票同日多条 primary 记录时确定性选主记录的 `trade_id`（C 路线评审 F4）。

    判据：|net_buy| 最大者优先；并列按 `trade_id` 升序取最小（空串最小）。派生
    （`lhb_stats._primary_details`）、评分（`analysis.SqlCandidateSource.load`）、
    展示（`GetStockProfile._find`）、筛选聚合（`screen_repository._load_lhb`）、
    本地快照读侧（`db_snapshot.get_dragon_tiger` / `get_lhb_detail`）与适配器
    primary 标记（`eastmoney`）共用本函数——旧实现分别是「批内第一条」「折叠取
    最大 trade_id」「取最小 trade_id」「严格 `abs >` 后到者赢」，同一份异常数据
    在不同链路给出不同净买额与原因，属确定性缺口。异常本身仍由
    `primary_count_anomalies` / profile notes / warning 点名，这里不静默。
    空输入返回空串。
    """
    best_key: tuple[Decimal, str] | None = None
    best_id = ""
    for trade_id, net_buy in candidates:
        key = (-abs_net(net_buy), str(trade_id))
        if best_key is None or key < best_key:
            best_key = key
            best_id = str(trade_id)
    return best_id
