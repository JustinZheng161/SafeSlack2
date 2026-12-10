"""文献风格的对照启发式：最小松弛派工与后悔值插入。

为什么需要这两个
----------------
现有基线只有 nearest（路程优先）与 edf（截止优先），评审会问"你们对比的对手是不是太弱"。
这里补两个在调度/路径文献里有明确出处的规则型算法，且**与 SafeSlack 共用同一套硬约束与
时间计算**（`static_ok` / `start_bounds`），保证差异只来自"怎么选"，不来自"谁能违规"：

- ``greedy_slack``：最小松弛优先（Minimum Slack 派工规则，Pinedo《Scheduling》中的
  MST/最小松弛族）。按"截止 − 行驶 − 装货交接"的可用裕度升序派工，每次给最紧的任务挑
  能留下最多有效缓冲的（接收点, 车辆）。
- ``regret2``：后悔值插入（Regret-2 insertion，Ropke & Pisinger 2006 ALNS 的构造阶段
  常用算子）。反复挑"如果这次不排、下次代价涨得最多"的任务插到当前最好位置，避免
  短视贪心把紧任务的可用车辆提前占掉。

两者都是一次构造、无随机、无求解器，所以结果可复现，也能作为 CP-SAT 的 sanity check。
注意：这是**规则型启发式**，不是对原文算法的完整实现，报告里必须写成"规则变体"。
"""
from __future__ import annotations

from .core import Asg, eff_slack, static_ok, start_bounds

_INFEASIBLE = float("inf")


def _candidates(I, d, free, rem, forbidden):
    """枚举当前可行的 (完成时刻, 路程, r, v, s, off, D)。"""
    out = []
    for r in I.receivers:
        if (d.id, r.id) in forbidden:
            continue
        if d.qty > rem[r.id]:
            continue
        for v in I.vehicles:
            if not static_ok(d, r, v):
                continue
            lo, hi, off, D = start_bounds(I, d, r, v)
            s = max(lo, free[v.id])
            if s > hi:
                continue
            out.append((s + off, I.tt(d.loc, r.loc), r, v, s, off, D))
    return out


def _assign(d, choice, plan, free, rem):
    _, _, r, v, s, off, D = choice
    free[v.id] = s + D
    rem[r.id] -= d.qty
    plan.append(Asg(d.id, r.id, v.id, s, s + off, s + D,
                    d.deadline - (s + off), d.qty,
                    eff_slack(d, r, v, s + off, s + D)))


def greedy_slack(I):
    """最小松弛优先：裕度最小的任务先排，排的时候挑有效缓冲最大的位置。"""
    free = {v.id: v.start for v in I.vehicles}
    rem = {r.id: min(r.cap, r.demand) for r in I.receivers}
    forbidden = I.forbidden or set()

    def slack_of(d):
        # 只用车场到捐赠点的最短可达时间做下界；不可达时按截止排序，保证确定性
        legs = [I.tt(v.base, d.loc) for v in I.vehicles] or [0]
        return d.deadline - d.avail_from - min(legs)

    plan = []
    for d in sorted(I.donations, key=lambda x: (slack_of(x), x.deadline, x.id)):
        opts = _candidates(I, d, free, rem, forbidden)
        if not opts:
            continue
        # 先保有效缓冲最大，再比完成时刻、路程
        best = max(opts, key=lambda o: (
            eff_slack(d, o[2], o[3], o[0], o[0] + o[6] - o[5]),
            -o[0], -o[1]))
        _assign(d, best, plan, free, rem)
    return plan


def regret2(I, k=2):
    """后悔值插入：每轮挑"再等一轮代价涨最多"的任务，放到它当前最好的位置。"""
    free = {v.id: v.start for v in I.vehicles}
    rem = {r.id: min(r.cap, r.demand) for r in I.receivers}
    forbidden = I.forbidden or set()
    pending = sorted(I.donations, key=lambda d: (d.deadline, d.id))
    plan = []

    def regret_of(opts):
        """第 k 好与最好的完成时刻差；可选项不足 k 个时视为无穷后悔（优先安排）。"""
        if len(opts) < k:
            return _INFEASIBLE
        ranked = sorted(o[0] for o in opts)
        return ranked[k - 1] - ranked[0]

    while pending:
        best_pick = None       # (regret, -deadline, id, donation, choice)
        feasible = 0
        for d in pending:
            opts = _candidates(I, d, free, rem, forbidden)
            if not opts:
                continue
            feasible += 1
            choice = min(opts, key=lambda o: (o[0], o[1]))
            regret = regret_of(opts)
            key = (regret, -d.deadline, d.id)
            if best_pick is None or key > best_pick[0]:
                best_pick = (key, d, choice)
        if best_pick is None:
            break              # 剩余任务在当前车队/容量下都排不进，交给指标层记缺口
        _, d, choice = best_pick
        _assign(d, choice, plan, free, rem)
        pending.remove(d)
    return plan
