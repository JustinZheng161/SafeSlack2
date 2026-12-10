"""统一算法注册表：一次跑完全部对照方案，连同状态与耗时一起返回。

为什么集中在这里
----------------
`/solve`（自定义数据、真实路网）与 `build_dashboard` 都要"同一批算法、同一口径"。
以前两处各写一份 ALGOS，新增算法时必然漏一处、口径还会漂移。这里只留一份：

- 规则型启发式（无求解器、无随机）：Nearest / EDF / Greedy-Slack / Regret-2
- CP-SAT：SafeSlack（缓冲词典序）/ SafeSlack-R（间隔）/ SafeSlack-CVaR（场景集经验 CVaR）

每个算法还带 `verify_gap`：SafeSlack-R 的 15 分钟间隔必须由验证器独立检查，
否则"0 违例"是假的。
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field

from .baseline import edf, nearest
from .heuristics import greedy_slack, regret2
from .optimizer import safeslack, status_label, verify


@dataclass
class AlgoRun:
    name: str
    plan: list
    stats: list = field(default_factory=list)
    seconds: float = 0.0
    verify_gap: int = 0
    note: str = ""

    @property
    def status(self) -> str:
        return status_label(self.stats) if self.stats else "启发式（无最优性证明）"

    def violations(self, I) -> int:
        return len(verify(I, self.plan, gap=self.verify_gap))


# 顺序即界面展示顺序：先规则型，再优化型
REGISTRY = (
    ("Nearest", lambda I, tl: (nearest(I), []), 0,
     "最近可行匹配：按批次顺序挑路程最短的机构"),
    ("EDF", lambda I, tl: (edf(I), []), 0,
     "最早截止优先：按交接截止排序，选最早完成的位置"),
    ("Greedy-Slack", lambda I, tl: (greedy_slack(I), []), 0,
     "最小松弛优先：裕度最小的任务先排，挑有效缓冲最大的位置"),
    ("Regret-2", lambda I, tl: (regret2(I), []), 0,
     "后悔值插入：优先安排“再等一轮代价涨最多”的任务"),
    ("SafeSlack", lambda I, tl: safeslack(I, tl=tl), 0,
     "CP-SAT 三阶段词典序：送达量 → 最紧缓冲 → 总缓冲"),
    ("SafeSlack-R", lambda I, tl: safeslack(I, tl=tl, gap=15, delta=15), 15,
     "CP-SAT + 15 分钟车辆间隔：用送达量换抗扰动余量"),
    ("SafeSlack-CVaR", lambda I, tl: safeslack(I, tl=tl, cvar_alpha=0.1), 0,
     "CP-SAT + 场景集经验 CVaR(α=0.1)：压最差 10% 扰动场景的晚到分钟"),
)

NAMES = tuple(name for name, *_ in REGISTRY)


def run_all(I, tl=5.0) -> list[AlgoRun]:
    """按注册表顺序跑完全部算法；单算法异常不影响其余算法。"""
    out = []
    for name, solve, gap, note in REGISTRY:
        started = time.perf_counter()
        try:
            plan, stats = solve(I, tl)
        except Exception as exc:                      # noqa: BLE001 - 单个算法失败要留痕
            out.append(AlgoRun(name, [], [f"ERROR:{type(exc).__name__}"],
                               (time.perf_counter() - started) * 1000, gap, note))
            continue
        out.append(AlgoRun(name, plan, list(stats or []),
                           (time.perf_counter() - started) * 1000, gap, note))
    return out
