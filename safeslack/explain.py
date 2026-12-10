"""可复算解释：全部由时间 / 容量数字生成，不经过 LLM。"""
from .core import timing
from .metrics import metrics
from .optimizer import safeslack, status_label


def candidate_eval(I, plan, did):
    """候选替代评估：保持其他任务不变、同车、同出发时间，逐个接收机构重算。

    区分两类可行性：
      static_feasible：品类/容量/接收窗/截止/车辆返回 均满足
      plan_feasible  ：在 static 基础上，改派后不推迟同车后续任务
    注意：这不是全局反事实最优；全局版见 counterfactual。
    """
    a = next(x for x in plan if x.i == did)
    d = next(x for x in I.donations if x.id == did)
    v = next(x for x in I.vehicles if x.id == a.k)
    used = {}
    for x in plan:
        if x.i != did:
            used[x.j] = used.get(x.j, 0) + x.qty
    # 同车后续任务的出发时间（按 start 排序，取当前任务之后最近的一个）
    same_veh = sorted((x for x in plan if x.k == a.k), key=lambda x: x.start)
    idx = next(i for i, x in enumerate(same_veh) if x.i == did)
    next_start = same_veh[idx + 1].start if idx + 1 < len(same_veh) else None

    rows = []
    for r in I.receivers:
        _, off, D = timing(I, d, r, v)
        t = a.start
        deliv, slack = t + off, d.deadline - (t + off)
        why = []
        if d.food not in r.accepts:
            why.append("品类不接收")
        if slack < 0:
            why.append("超过交接截止")
        if not (r.start <= deliv <= r.end):
            why.append("不在接收时间窗")
        if used.get(r.id, 0) + d.qty > min(r.cap, r.demand):
            why.append("容量/需求不足")
        if t + D > v.end:
            why.append("车辆无法按时返回")
        static_ok_ = not why
        plan_ok = static_ok_ and (next_start is None or t + D <= next_start)
        reason = "、".join(why)
        if static_ok_ and not plan_ok:
            reason = "会推迟同车后续任务"
        rows.append(dict(receiver=r.id, travel=I.tt(d.loc, r.loc), delivery=deliv, slack=slack,
                         static_feasible=static_ok_, plan_feasible=plan_ok,
                         reason=reason or ("选中" if r.id == a.j else "可行")))
    return sorted(rows, key=lambda x: (not x["plan_feasible"], not x["static_feasible"], -x["slack"]))


def counterfactual(I, plan, did, rid, tl=5, opts=None):
    """反事实最优比较：强制 did→rid 后全局重求解，与当前方案比较整体指标。

    opts 必须与生成当前方案时一致（eps/gap/delta 等），否则两次比较来自不同模型。
    """
    opts = opts or {}
    new, st = safeslack(I, tl=tl, forced={did: rid}, **opts)
    return dict(status=status_label(st), feasible=bool(new),
                before=metrics(I, plan), after=metrics(I, new) if new else None,
                after_stats=st)


def card(I, plan, did):
    rows = candidate_eval(I, plan, did)
    a = next(x for x in plan if x.i == did)
    d = next(x for x in I.donations if x.id == did)
    low = [r for r in rows if r["plan_feasible"] and r["receiver"] != a.j and r["slack"] < 15]
    txt = f"{did} → {a.j}（车辆 {a.k}），预计交接 {a.delivery} 分钟，截止 {d.deadline}，缓冲 {a.slack} 分钟。"
    if low:
        txt += " 其中 " + "、".join(r["receiver"] for r in low) + " 虽 plan 可行，但缓冲不足 15 分钟。"
    return txt, rows
