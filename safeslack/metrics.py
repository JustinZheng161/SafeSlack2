"""metrics：扰动检验与指标计算。

- replay            ：冻结计划回放（延迟传播：前一单拖住车辆则后一单顺延）
- frozen_retained   ：回放后仍按时交接的份数
- reoptimize        ：滚动时域重调度（τ 之前已出发的任务冻结，其余在扰动环境下重新求解）
- metrics           ：送达量 / 完成率 / 缓冲 / 车辆利用率 / 需求满足率 / 冻结保留量
"""
import copy
import math
import statistics

from .core import (ALLOWED_SRC, chain_slack_values, gini, schedule_slack,
                   segs_of, stability_cost)


def replay(I, plan, tau=0, extra=15):
    """冻结计划回放。

    - 出发时刻 < tau 的任务已在路上，不受影响；其余任务的"捐赠点→接收点"段 +extra；
    - 同车任务若被前一单拖住，则顺延出发（延迟传播），不再把违规任务当作"没发生"；
    - 交接晚于截止 / 接收关闭 / 车辆下班 → status="late"。
    返回任务字典列表（含五段时长 segs，可直接用于动画与甘特图）。
    """
    D_ = {d.id: d for d in I.donations}
    R_ = {r.id: r for r in I.receivers}
    V_ = {v.id: v for v in I.vehicles}
    out, free = [], {}
    for a in sorted(plan, key=lambda a: a.start):
        d, r, v = D_[a.i], R_[a.j], V_[a.k]
        sg = segs_of(I, d, r, v)
        s = max(a.start, free.get(v.id, v.start))
        if a.start >= tau:
            sg[2] += extra
        deliv = s + sum(sg[:4])
        ret = deliv + sg[4]
        ok = deliv <= d.deadline and r.start <= deliv <= r.end and ret <= v.end
        free[v.id] = ret
        out.append(dict(i=a.i, j=a.j, k=a.k, qty=a.qty, start=s, planned=a.start, segs=sg,
                        delivery=deliv, ret=ret, deadline=d.deadline, slack=d.deadline - deliv,
                        status="ok" if ok else "late"))
    return out


def frozen_retained(I, plan, extra=15, tau=0):
    """冻结计划在 +extra 扰动后仍按时交接的份数（tau=0 表示扰动从一开始就生效）。"""
    return sum(t["qty"] for t in replay(I, plan, tau, extra) if t["status"] == "ok")


def reoptimize(I, plan, solver, tau=30, extra=15):
    """滚动时域重调度。

    tau 之前已出发的任务冻结；其余捐赠在 pr_extra+extra 环境下由 solver(I2)->plan 重新求解。
    接收机构剩余容量/需求扣除已冻结送达量，车辆可用时间 = max(v.start, tau, 冻结任务返回时间)。
    返回 (fixed, new, I2)；最终方案 = fixed + new（new 的时间口径为 I2）。
    """
    fixed = [a for a in plan if a.start < tau]
    fid = {a.i for a in fixed}
    I2 = copy.deepcopy(I)
    I2.pr_extra = I.pr_extra + extra
    I2.donations = [d for d in I.donations if d.id not in fid]
    for r in I2.receivers:
        q = sum(a.qty for a in fixed if a.j == r.id)
        r.cap -= q
        r.demand -= q
    for v in I2.vehicles:
        v.start = max([v.start, tau] + [a.ret for a in fixed if a.k == v.id])
    return fixed, solver(I2), I2


def rolling_horizon(I, plan, solver, taus=(30, 60, 90), extra=15,
                    stability_penalty=0.0, slack_trigger=None):
    """多轮滚动时域：按时间点依次冻结→重调度，模拟真实调度台的连续决策。

    每轮把"当前时刻已出发"的任务冻结，其余在扰动环境下重解。
    返回 (plan, history)，history 记录每轮的送达量变化与计划变更成本。

    读 history 时注意：tau>0 的 delivered 是"扰动已发生、部分时间已消耗"后的预期送达量，
    低于初始方案是正常的（时间窗收窄），不代表算法变差。要看的是"重调度能否挽回损失"。

    stability_penalty: A5 / 创新三。C_change = Σ w·|t_new−t_old|（改派额外计 30 分钟）。
        只有当新增送达量 > penalty × C_change 时才接受重调度；0 = 旧行为。
    slack_trigger: 创新三的自适应触发器。当前任务链最小缓冲 ≥ 该阈值时不重调度
        （"还有余量就不折腾计划"）。None = 每轮都重调度。
    """
    current = list(plan)
    history = []
    base_q = sum(a.qty for a in current)
    history.append(dict(tau=0, delivered=base_q, changed=0, change_cost=0.0,
                        note="初始方案"))

    for tau in sorted(taus):
        if slack_trigger is not None:
            vals = chain_slack_values(current, I)
            s_min = min(vals) if vals else 0
            if s_min >= slack_trigger:
                history.append(dict(tau=tau, delivered=sum(a.qty for a in current),
                                    changed=0, change_cost=0.0,
                                    note=f"任务链缓冲 {s_min}≥{slack_trigger}，不触发重调度"))
                continue
        frozen, rest, _I2 = reoptimize(I, current, solver, tau=tau, extra=extra)
        merged = frozen + rest
        q = sum(a.qty for a in merged)
        # 变更量：与上一轮相比，改派接收方或改出发时刻的任务份数之和
        prev = {(a.i, a.j, a.start): a.qty for a in current}
        changed = sum(a.qty for a in merged
                      if prev.get((a.i, a.j, a.start)) is None)
        cost = stability_cost(current, merged, weights={d.id: d.priority for d in I.donations})
        gain = q - sum(a.qty for a in current)
        if stability_penalty and gain <= stability_penalty * cost:
            history.append(dict(tau=tau, delivered=sum(a.qty for a in current),
                                changed=0, change_cost=cost,
                                note=f"收益 {gain} 不足以抵消 {stability_penalty}×{cost} 变更成本，保持原计划"))
            continue
        history.append(dict(tau=tau, delivered=q, changed=changed,
                            change_cost=cost, note=f"第 {tau} 分钟重调度"))
        current = merged
    return current, history


def deadhead_analysis(I, plan):
    """M1 第 1 步：量化「一单一次往返」模型浪费的回场空驶。

    同车相邻任务 i→j：现模型走路是 R_i→BASE→D_j，
    若允许串行可直接走 R_i→D_j。差值即潜在节省分钟数。
    本函数**不改求解模型**，只出下界数字，供决定要不要做多站升级。
    """
    by_vehicle = {}
    for a in plan:
        by_vehicle.setdefault(a.k, []).append(a)
    dloc = {d.id: d.loc for d in I.donations}
    rloc = {r.id: r.loc for r in I.receivers}
    total_saved, pairs = 0, 0
    details = []
    for vid, tasks in by_vehicle.items():
        tasks = sorted(tasks, key=lambda a: a.start)
        for cur, nxt in zip(tasks, tasks[1:]):
            v = next((x for x in I.vehicles if x.id == vid), None)
            if v is None:
                continue
            via_base = I.tt(rloc.get(cur.j, cur.j), v.base) + I.tt(v.base, dloc.get(nxt.i, nxt.i))
            direct = I.tt(rloc.get(cur.j, cur.j), dloc.get(nxt.i, nxt.i))
            save = max(0, via_base - direct)
            total_saved += save
            pairs += 1
            details.append(dict(vehicle=vid, prev=cur.i, next=nxt.i,
                                via_base=via_base, direct=direct, saved=save))
    return dict(pairs=pairs, total_saved=total_saved,
                mean_saved=round(total_saved / pairs, 1) if pairs else 0.0,
                details=details)


def chain_slack_metrics(I, plan, q=0.1):
    """任务链缓冲的分布与尾部风险（创新一 + 创新二的评估口径）。

    输出 min/med/mean 与 CVaR_q（最差 q 比例的均值）。
    注意：CVaR 用的是"缓冲分钟数"的**小值尾部**，与 loss 的大值尾部方向相反。
    """
    vals = chain_slack_values(plan, I)
    if not vals:
        return dict(chain_min=None, chain_med=None, chain_mean=None,
                    chain_cvar=None, chain_n=0)
    return dict(
        chain_min=min(vals),
        chain_med=statistics.median(vals),
        chain_mean=round(statistics.mean(vals), 1),
        chain_cvar=round(cvar(vals, q), 1),
        chain_n=len(vals),
    )


def adaptive_trigger(I, plan, delay=15, slack_threshold=10, late_ratio=0.0):
    """缓冲触发的自适应重调度决策（创新三）。

    触发条件：回放后任务链最小缓冲低于阈值，或迟到任务占比超过上限。
    返回 (trigger: bool, info: dict)，info 里带触发依据，便于实验记录。
    """
    vals = chain_slack_values(plan, I)
    s_min = min(vals) if vals else 0
    out = replay(I, plan, tau=0, extra=delay)
    late = sum(1 for t in out if t["status"] == "late")
    ratio = late / len(out) if out else 0.0
    reason = []
    if s_min < slack_threshold:
        reason.append(f"任务链缓冲 {s_min}<{slack_threshold}")
    if ratio > late_ratio:
        reason.append(f"迟到占比 {ratio:.2%}>{late_ratio:.2%}")
    return bool(reason), dict(min_chain_slack=s_min, late_ratio=round(ratio, 3),
                              reason="; ".join(reason) or "无需重调度")


def online_arrivals(I, solver, rate=0.1, horizon=120, tau_step=30,
                    extra=15, seed=0, stability_penalty=0.0):
    """M4 在线到达：泊松过程生成新批次，事件触发重调度。

    每 tau_step 分钟按 Pois(rate*tau_step) 生成新捐赠，位置/窗口沿用已有捐赠的
    确定性抽样；旧任务在 tau 前出发的冻结。返回 (final_plan, history)。
    """
    import copy
    import random

    rng = random.Random(seed)
    cur_I = copy.deepcopy(I)
    cur_plan = list(solver(cur_I))
    history = [dict(tau=0, arrivals=0, delivered=sum(a.qty for a in cur_plan),
                    change_cost=0.0, note="初始方案")]
    for tau in range(tau_step, horizon + 1, tau_step):
        n_new = _poisson(rng, rate * tau_step)
        for i in range(n_new):
            src = rng.choice(cur_I.donations)
            did = f"A{tau}_{i}"
            d = copy.deepcopy(src)
            d.id = did
            d.avail_from = tau
            d.deadline = max(tau + 1, min(src.deadline, tau + 120))
            cur_I.donations.append(d)
            cur_I.coords[did] = src.loc
        trigger, info = adaptive_trigger(cur_I, cur_plan, delay=extra,
                                         slack_threshold=0, late_ratio=0.0)
        if not trigger and not n_new:
            history.append(dict(tau=tau, arrivals=n_new,
                                delivered=sum(a.qty for a in cur_plan),
                                change_cost=0.0, note=info["reason"]))
            continue
        new_plan = list(solver(cur_I))
        cost = stability_cost(cur_plan, new_plan,
                              weights={d.id: d.priority for d in cur_I.donations})
        gain = sum(a.qty for a in new_plan) - sum(a.qty for a in cur_plan)
        if stability_penalty and gain <= stability_penalty * cost:
            history.append(dict(tau=tau, arrivals=n_new,
                                delivered=sum(a.qty for a in cur_plan),
                                change_cost=cost, note="变更成本过高，保持原计划"))
            continue
        cur_plan = new_plan
        history.append(dict(tau=tau, arrivals=n_new,
                            delivered=sum(a.qty for a in cur_plan),
                            change_cost=cost, note="在线到达触发重调度"))
    return cur_plan, history


def _poisson(rng, lam):
    """Knuth 泊松抽样；lam 较小时足够快，避免引入 scipy 依赖。"""
    if lam <= 0:
        return 0
    limit = math.exp(-lam)
    k, p = 0, 1.0
    while p > limit:
        k += 1
        p *= rng.random()
    return k - 1


def replay_random(I, plan, rng, max_extra=30, tau=0):
    """每任务独立随机延误（0..max_extra 分钟）下的冻结回放。

    与 replay 的固定 extra 不同，这里每个任务抽样一个延误量，
    更贴近"有的路段堵、有的通畅"的真实情况。同一个 rng 状态在算法间复用才能配对比较。
    """
    D_ = {d.id: d for d in I.donations}
    R_ = {r.id: r for r in I.receivers}
    V_ = {v.id: v for v in I.vehicles}
    out, free = [], {}
    for a in sorted(plan, key=lambda a: a.start):
        d, r, v = D_[a.i], R_[a.j], V_[a.k]
        sg = segs_of(I, d, r, v)
        s = max(a.start, free.get(v.id, v.start))
        if a.start >= tau:
            sg[2] += rng.randint(0, max_extra)
        deliv = s + sum(sg[:4])
        ret = deliv + sg[4]
        ok = deliv <= d.deadline and r.start <= deliv <= r.end and ret <= v.end
        free[v.id] = ret
        out.append(dict(i=a.i, j=a.j, k=a.k, qty=a.qty, start=s, planned=a.start, segs=sg,
                        delivery=deliv, ret=ret, deadline=d.deadline, slack=d.deadline - deliv,
                        status="ok" if ok else "late"))
    return out


def cvar(values, q=0.1):
    """CVaR：最差 q 比例样本的均值。用于衡量尾部风险。"""
    v = sorted(values)
    if not v:
        return None
    k = max(1, int(len(v) * q))
    return statistics.mean(v[:k])


def metrics(I, plan, frozen_extra=None):
    """核心指标。

    frozen_extra: 传入整数时额外算 frozen_<n>（触发一次完整回放）。默认 None
    表示不做回放——指标函数不该偷偷跑一遍扰动检验，调用方要就自己传。
    """
    sl = [a.slack for a in plan]           # 旧口径：只对交接截止
    se = [a.slack_eff for a in plan if a.slack_eff is not None]   # 有效口径：截止/接收关闭/车辆返回取小
    q = sum(a.qty for a in plan)
    # 合格分母：confirmed 且来源合法的任务才"本应被调度"
    qualified = sum(d.qty for d in I.donations if d.confirmed and d.source in ALLOWED_SRC)
    total = sum(d.qty for d in I.donations)
    # 车辆时间利用率：占用时长 / 可用时长
    occ = {}
    for a in plan:
        occ[a.k] = occ.get(a.k, 0) + (a.ret - a.start)
    avail = sum(max(0, v.end - v.start) for v in I.vehicles)
    util = round(sum(occ.values()) / avail, 3) if avail else 0
    # 需求满足率：送达 / 机构可接收上限之和
    cap_sum = sum(min(r.cap, r.demand) for r in I.receivers)
    fill = round(q / cap_sum, 3) if cap_sum else 0
    # 调度衔接缓冲：把"延误挤掉同车下一单"的风险也算进去（同车最后一单不计）
    sched = [v for v in schedule_slack(plan).values() if v is not None]
    # 机构间公平性：各机构满足率（送达/需求）的基尼系数，越小越均衡
    delivered_by_r = {}
    for a in plan:
        delivered_by_r[a.j] = delivered_by_r.get(a.j, 0) + a.qty
    fill_rates = []
    for r in I.receivers:
        need = min(r.cap, r.demand)
        if need > 0:
            fill_rates.append(delivered_by_r.get(r.id, 0) / need)
    out = dict(
        delivered=q,
        rate=round(q / qualified, 3) if qualified else 0,       # 合格分母
        rate_all=round(q / total, 3) if total else 0,           # 全量分母（兼容旧口径）
        # 旧口径（只对 deadline）：保留，兼容既有表格与历史结论
        min_slack=min(sl, default=None),
        med_slack=statistics.median(sl) if sl else None,
        mean_slack=round(statistics.mean(sl), 1) if sl else None,
        # 有效口径（与优化目标一致）：答辩/复算以这列为准
        min_slack_eff=min(se, default=None),
        med_slack_eff=statistics.median(se) if se else None,
        mean_slack_eff=round(statistics.mean(se), 1) if se else None,
        # 有多少任务被非截止边界先卡住（slack_eff < slack），供解释用
        binding_other=sum(1 for a in plan if a.slack_eff is not None and a.slack_eff < a.slack),
        # 调度衔接口径：min(有效缓冲, 同车下一单开始 − 本单返回)。同车最后一单不计入
        min_slack_schedule=min(sched, default=None),
        med_slack_schedule=statistics.median(sched) if sched else None,
        mean_slack_schedule=round(statistics.mean(sched), 1) if sched else None,
        # 机构满足率基尼系数（0=完全均衡，1=完全集中）
        fill_gini=gini(fill_rates),
        util=util,
        fill=fill,
    )
    if frozen_extra is not None:
        out[f"frozen_{frozen_extra}"] = frozen_retained(I, plan, extra=frozen_extra)
    return out


def priority_breakdown(I, plan, extra=15):
    """按优先级类别拆分的送达量、最小有效缓冲与扰动后保留量。

    用于检验"S3 的优先级加权是否真的保护了急件"——只有按类别拆开看，
    才能区分"总量没变但急件更稳"和"什么都没发生"。
    """
    cls_of = {d.id: d.priority_class for d in I.donations}
    qty_of = {d.id: d.qty for d in I.donations}
    kept = replay(I, plan, tau=0, extra=extra)   # 只回放一次，各类别共用
    out = {}
    for cls in sorted(set(cls_of.values())):
        tasks = [a for a in plan if cls_of.get(a.i) == cls]
        slacks = [a.slack_eff if a.slack_eff is not None else a.slack
                  for a in tasks]
        cls_kept = [t for t in kept if cls_of.get(t["i"]) == cls]
        out[cls] = dict(
            delivered=sum(a.qty for a in tasks),
            qty_total=sum(q for i, q in qty_of.items() if cls_of[i] == cls),
            min_slack_eff=min(slacks) if slacks else None,
            mean_slack_eff=round(statistics.mean(slacks), 1) if slacks else None,
            frozen=sum(t["qty"] for t in cls_kept if t["status"] == "ok"),
        )
    return out
