"""optimizer：CP-SAT 多阶段词典序求解器 + 独立验证器 + 状态翻译。

阶段顺序：S1 送达量 → (S1b 稳健送达量，delta>0 时) → S2 最小缓冲 → S3 总缓冲。
"""
import math

from ortools.sat.python import cp_model

from .core import (PRIORITY_URGENT, Asg, eff_slack, static_ok, start_bounds,
                   timing)


def safeslack(I, B=None, eps=0, tl=10, gap=0, delta=0, forced=None,
              stages=("S1", "S2", "S2b", "S3"), use_eff=True, objective="slack",
              sched_slack=False, weighted=True, s2c_cap=None, symmetry_break=False,
              urgent_first=False, min_fill=None, chain_slack=False,
              cvar_alpha=None, cvar_extras=(5, 15, 30)):
    """SafeSlack 求解。

    参数：
      B     : 缓冲计分上限，None 时按实例推导（= max(deadline)，理论够大不截断）
      gap   : 同车相邻任务之间强制预留的分钟数（吸收扰动）
      delta : 稳健缓冲阈值，slack >= delta 的任务视为"稳健"
      forced: {donation_id: receiver_id} 强制指定接收方（反事实重求解）
      stages: 消融开关。默认三阶段全跑；只跑前 N 阶段时传入子集，
              例如 ("S1",) 只最大化送达量，("S1","S2") 再加最小缓冲。
      use_eff: 消融开关。True=有效缓冲（截止/接收关闭/车辆返回取最紧），
              False=只看交接截止的旧口径。
      sched_slack: 是否启用车辆级衔接缓冲优化。True 时新增 S2b 阶段，
              最大化"同车相邻任务之间的最小空档"，即 schedule_slack 的瓶颈分量。
              这会增加 O(车均任务数²) 个布尔变量，求解变慢（实测 +30%~50%）。
      objective: "slack"（默认，三阶段词典序）或 "distance"
              （对照基线：先保送达量，再最小化总行驶时间。同模型同约束，
               只换第二阶段目标，用于回答"优势是不是只来自模型更强"）。
      weighted: S3 是否按 priority_class 加权（急件 3 倍）。False 时退化为
              等权总缓冲，用于 E10 消融，回答"加权到底有没有用"。
      s2c_cap: A1 饱和项。锁定最小缓冲 Mv 后，最大化 Σ min(cb, Mv+s2c_cap)，
              避免"最小值好看、第二差很差"。None = 关闭。
      symmetry_break: A3。同配置车辆之间按任务数排序，削减对称解；默认关闭。
      urgent_first: A4 硬优先。至少送达一个急件批次（有可行候选时）；默认关闭，
              保持"软加权不改送达量"的历史口径。
      min_fill: A6 公平性下界。每个有候选的机构满足率至少为该比例（0~1）。
      chain_slack: 创新一。S2c 阶段最大化同车相邻任务的最小任务链缓冲。
              与 sched_slack 共用变量，但单独打 S2c_chain 标签。
      cvar_alpha: 创新二。给定置信水平后在 S1 之后插入 S1c_cvar 阶段，
              最小化场景集 cvar_extras 下的 CVaR 时间损失；默认 None 关闭。
    返回：(plan, stats)，stats 为各阶段状态字符串列表。

    所有新增开关默认关闭，历史实验口径与结果保持不变。
    """
    forced = forced or {}
    forbidden = I.forbidden or set()
    if B is None:
        B = max(1, max((d.deadline for d in I.donations), default=1))
    m = cp_model.CpModel()
    C = []
    byv, byd, byr, byr_dock = {}, {}, {}, {}
    byv_count = {}
    for d in I.donations:
        for r in I.receivers:
            if d.id in forced and forced[d.id] != r.id:
                continue
            # 该组合在路网上不可达：跳过，不影响其他组合的可解性
            if (d.id, r.id) in forbidden:
                continue
            for v in I.vehicles:
                if not static_ok(d, r, v):
                    continue
                lo, hi, off, D = start_bounds(I, d, r, v)
                if lo > hi:
                    continue
                n = f"{d.id}_{r.id}_{v.id}"
                x = m.NewBoolVar("x_" + n)
                s = m.NewIntVar(lo, hi, "s_" + n)
                if gap:
                    m.Add(s + D + gap <= v.end).OnlyEnforceIf(x)
                iv = m.NewOptionalFixedSizeIntervalVar(s, D + gap, x, "iv_" + n)
                C.append((d, r, v, x, s, off, D))
                byv.setdefault(v.id, []).append(iv)
                byv_count.setdefault(v.id, []).append(x)
                byd.setdefault(d.id, []).append(x)
                byr.setdefault(r.id, []).append((d.qty, x))
                if getattr(r, "docks", None) is not None and I.handoff > 0:
                    hv = m.NewOptionalFixedSizeIntervalVar(
                        s + off - I.handoff, I.handoff, x, "hv_" + n)
                    byr_dock.setdefault(r.id, []).append(hv)
    for did in forced:
        if did not in byd:
            return [], ["INFEASIBLE:forced"]
        m.Add(sum(byd[did]) == 1)
    if not C:
        return [], ["NO_CANDIDATE"]
    for ivs in byv.values():
        m.AddNoOverlap(ivs)
    for xs in byd.values():
        m.Add(sum(xs) <= 1)
    for r in I.receivers:
        cap_r = min(r.cap, r.demand)
        m.Add(sum(q * x for q, x in byr.get(r.id, [])) <= cap_r)
        if r.id in byr_dock:
            ivs = byr_dock[r.id]
            m.AddCumulative(ivs, [1] * len(ivs), max(1, int(r.docks)))
        if min_fill:
            # A6 公平性下界：有可行候选的机构不能一粒米都不给。
            # 这是可选硬约束，会压低总送达量时不启用。
            need = math.ceil(min_fill * cap_r)
            if need > 0 and byr.get(r.id):
                m.Add(sum(q * x for q, x in byr[r.id]) >= min(need, cap_r))

    if symmetry_break:
        # A3：同配置车辆完全可互换，按承接任务数排序，不丢最优值。
        groups = {}
        for v in I.vehicles:
            groups.setdefault((v.cap, v.base, v.start, v.end), []).append(v.id)
        for ids in groups.values():
            for a, b in zip(ids, ids[1:]):
                m.Add(sum(byv_count.get(a, [])) >= sum(byv_count.get(b, [])))

    if urgent_first:
        # A4：软加权挡不住"两个大宗挤掉一个急件"，硬约束保证至少送一个急件。
        ux = [c[3] for c in C if c[0].priority_class == PRIORITY_URGENT]
        if ux:
            m.Add(sum(ux) >= 1)

    Q = sum(c[0].qty * c[3] for c in C)
    Mv = m.NewIntVar(0, B, "M")
    cbx_terms, cbx_vars, rob = [], [], []
    for n, (d, r, v, x, s, off, D) in enumerate(C):
        # 有效缓冲：交接余量 min(截止, 接收关闭) 与 车辆返回余量 取小，
        # 避免只看 handoff_deadline 而忽略接收机构关闭 / 车辆下班导致的"假缓冲"
        em = m.NewIntVar(0, 10 ** 4, f"em{n}")
        if use_eff:
            e = m.NewIntVar(0, 10 ** 4, f"e{n}")
            m.Add(e == min(d.deadline, r.end) - off - s)
            ev = m.NewIntVar(0, 10 ** 4, f"ev{n}")
            m.Add(ev == v.end - D - s)
            m.AddMinEquality(em, [e, ev])
        else:
            # 消融：只看交接截止，忽略机构关闭与车辆下班
            m.Add(em == d.deadline - off - s)
        cb = m.NewIntVar(0, B, f"cb{n}")
        m.AddMinEquality(cb, [em, B])
        m.Add(Mv <= cb + B * (1 - x))
        cbx = m.NewIntVar(0, B, f"cbx{n}")
        m.Add(cbx <= cb)
        m.Add(cbx <= B * x)
        cbx_terms.append((d.priority if weighted else 1) * cbx)
        cbx_vars.append((cbx, d.priority if weighted else 1))
        if delta:
            z = m.NewBoolVar(f"z{n}")
            m.AddImplication(z, x)
            m.Add(em >= delta).OnlyEnforceIf(z)
            rob.append(d.qty * z)

    stats, best = [], []
    ok = (cp_model.OPTIMAL, cp_model.FEASIBLE)

    # 车辆级衔接缓冲：同车任意两任务在时间上必须留出至少 S 的空档。
    # S 是全局变量，S2b/S2c 阶段单独最大化。默认关闭以保持旧行为与结果可比。
    sched_S = None
    if sched_slack or chain_slack:
        sched_S = m.NewIntVar(0, 480, "S_sched")
        by_vehicle = {}
        for n, (d, r, v, x, s, off, D) in enumerate(C):
            by_vehicle.setdefault(v.id, []).append((n, x, s, D))
        for _vid, tasks in by_vehicle.items():
            for i in range(len(tasks)):
                for j in range(i + 1, len(tasks)):
                    ni, xi, si, Di = tasks[i]
                    nj, xj, sj, Dj = tasks[j]
                    before = m.NewBoolVar(f"ord_{ni}_{nj}")
                    # 只有两单都被选中时才强制排序与间隔
                    m.Add(si + Di + sched_S <= sj).OnlyEnforceIf([before, xi, xj])
                    m.Add(sj + Dj + sched_S <= si).OnlyEnforceIf([before.Not(), xi, xj])

    # 创新二：场景 CVaR 损失。L_w = Σ_i max(0, delivery_i + e_w − min(deadline, r_end))。
    # 标准 CVaR 线性化：min_t t + 1/(α·|Ω|) Σ_w max(L_w − t, 0)。
    # 全部按 1000 倍整数化，避免浮点；口径是"晚到分钟数"，不是送达份数。
    cvar_obj = None
    if cvar_alpha:
        if not 0 < float(cvar_alpha) <= 1:
            raise ValueError("cvar_alpha 必须在 (0, 1]")
        extras = tuple(cvar_extras) or (0,)
        Lmax = max(1, max(max(d.deadline, r.end) for d, r, *_ in C))
        Lws = []
        for w, e in enumerate(extras):
            terms = []
            for n, (d, r, v, x, s, off, D) in enumerate(C):
                dv = m.NewIntVar(-Lmax, Lmax, f"dv{n}_{w}")
                m.Add(dv == s + off + e - min(d.deadline, r.end))
                lv = m.NewIntVar(0, Lmax, f"lv{n}_{w}")
                m.AddMaxEquality(lv, [0, dv])
                lx = m.NewIntVar(0, Lmax, f"lx{n}_{w}")
                m.Add(lx <= lv)
                m.Add(lx <= Lmax * x)
                terms.append(lx)
            Lws.append(sum(terms))
        max_loss = Lmax * len(C) + 1
        var_t = m.NewIntVar(0, max_loss, "cvar_var")
        us = []
        for w, Lw in enumerate(Lws):
            u = m.NewIntVar(0, max_loss, f"cvar_u{w}")
            m.Add(u >= Lw - var_t)
            us.append(u)
        scale = max(1, round(1000 / (float(cvar_alpha) * len(extras))))
        cvar_obj = 1000 * var_t + scale * sum(us)

    def extract(sv):
        out = []
        for d, r, v, x, s, off, D in C:
            if sv.Value(x):
                t = sv.Value(s)
                out.append(Asg(d.id, r.id, v.id, t, t + off, t + D,
                               d.deadline - (t + off), d.qty,
                               eff_slack(d, r, v, t + off, t + D)))
        return out

    def run(obj, tag, sense="max"):
        nonlocal best
        if sense == "min":
            m.Minimize(obj)
        else:
            m.Maximize(obj)
        sv = cp_model.CpSolver()
        sv.parameters.max_time_in_seconds = tl
        sv.parameters.num_workers = 1
        sv.parameters.random_seed = 0
        st = sv.Solve(m)
        stats.append(f"{tag}:{sv.StatusName(st)}")
        if st in ok:
            best = extract(sv)
            m.ClearHints()
            for c in C:
                m.AddHint(c[3], sv.Value(c[3]))
                m.AddHint(c[4], sv.Value(c[4]))
        return sv, st in ok

    sv, good = run(Q, "S1_qty")
    if not good:
        return [], stats
    m.Add(Q >= int(sv.ObjectiveValue()) - eps)

    if objective == "distance":
        # 对照基线：同样先锁送达量，第二阶段改为最小化总行驶时间
        total_travel = sum(
            (I.tt(v.base, d.loc) + I.tt(d.loc, r.loc) + I.tt(r.loc, v.base)) * x
            for (d, r, v, x, s, off, D) in C)
        run(-total_travel, "D2_distance")
        return best, stats

    if delta and "S2" in stages:
        sv, good = run(sum(rob), "S1b_robust_qty")
        if not good:
            return best, stats
        R = int(sv.ObjectiveValue())
        stats.append(f"S1b_R={R}")
        m.Add(sum(rob) >= R)

    default_stages = ("S1", "S2", "S2b", "S3")
    if cvar_obj is not None and ("S1c" in stages or stages == default_stages):
        sv, good = run(cvar_obj, "S1c_cvar", sense="min")
        if not good:
            return best, stats
        cv = int(sv.ObjectiveValue())
        stats.append(f"S1c_obj={cv}")
        # 严格三层词典序：锁定 CVaR 目标本身（整数化目标，无浮点误差）。
        m.Add(cvar_obj == cv)

    if "S2" in stages:
        sv, good = run(Mv, "S2_minslack")
        if not good:
            return best, stats
        m.Add(Mv >= int(sv.ObjectiveValue()))

    if s2c_cap is not None and ("S2c" in stages or stages == default_stages):
        # A1 饱和项：最小值锁住后，奖励靠近最小值的任务，避免第二差塌掉。
        capv = m.NewIntVar(0, B, "s2c_cap")
        m.Add(capv <= Mv + int(s2c_cap))
        sats = []
        for n, (cbx, w) in enumerate(cbx_vars):
            sat = m.NewIntVar(0, B, f"sat{n}")
            m.AddMinEquality(sat, [cbx, capv])
            sats.append(w * sat)
        sv, good = run(sum(sats), "S2c_saturate")
        if not good:
            return best, stats
        m.Add(sum(sats) >= int(sv.ObjectiveValue()))

    if sched_S is not None and ("S2b" in stages or stages == default_stages):
        # 在锁定送达量与最小有效缓冲后，再最大化车队衔接/任务链空档
        tag = "S2c_chain" if chain_slack and not sched_slack else "S2b_sched"
        sv, good = run(sched_S, tag)
        if not good:
            return best, stats
        S_val = int(sv.ObjectiveValue())
        stats.append(f"{tag.split('_')[0]}_S={S_val}")
        m.Add(sched_S >= S_val)
    if "S3" in stages:
        run(sum(cbx_terms), "S3_totslack")
    return best, stats


def status_label(stats):
    if not stats or any(("NO_CAND" in s or s.startswith("INFEASIBLE")) for s in stats):
        return "无可行解"
    first_stage = next((s for s in stats if s.startswith("S1_qty:")), None)
    if first_stage is None or first_stage.rsplit(":", 1)[-1] not in ("OPTIMAL", "FEASIBLE"):
        return "无可行解"
    if any(s.startswith("S1b_robust_qty:")
           and s.rsplit(":", 1)[-1] not in ("OPTIMAL", "FEASIBLE")
           for s in stats):
        return "稳健阶段未完成：返回此前可行方案，未保证稳健目标"
    if any(s.startswith(("S1c_cvar:", "S2_minslack:", "S2c_saturate:",
                         "S2c_chain:", "S3_totslack:", "D2_distance:"))
           and s.endswith("INFEASIBLE")
           for s in stats):
        return "后续阶段无可行解：返回此前可行方案"
    # delta 不可达：S1b 目标 R=0，方案退化为普通 SafeSlack
    if any(s == "S1b_R=0" for s in stats):
        return "delta 不可达：无任务满足 Δ，已退化为普通 SafeSlack"
    phase = [s for s in stats if not s.startswith(("S1b_R=", "S1c_obj=",
                                                   "S2b_S=", "S2c_S="))]
    return "已证明最优" if all(s.endswith("OPTIMAL") for s in phase) else "可行但未证明最优"


def verify(I, plan, gap=0, check_reported_metrics=True):
    """独立验证器：不依赖任何求解器，返回违规列表（空 = 合法）。

    参数：
      gap: 同车相邻任务之间的强制最小间隔（SafeSlack-R 用 15）。
      check_reported_metrics: 是否复算并核对方案里上报的 qty / slack / slack_eff。
          打开后可以抓出"计划被篡改但约束仍满足"的情况。
    """
    D_ = {d.id: d for d in I.donations}
    R_ = {r.id: r for r in I.receivers}
    V_ = {v.id: v for v in I.vehicles}
    err, seen, rq, vt = [], set(), {}, {}
    for a in plan:
        # 未知 ID 显式报错，避免 KeyError 直接崩
        if a.i not in D_ or a.j not in R_ or a.k not in V_:
            err.append(f"{a.i}->{a.j}@{a.k} 引用了不存在的捐赠/机构/车辆")
            continue
        d, r, v = D_[a.i], R_[a.j], V_[a.k]
        if (a.i, a.j) in (I.forbidden or set()):
            err.append(f"{a.i}->{a.j} 在路网上不可达（forbidden）")
        if a.i in seen:
            err.append(f"{a.i} 重复分配")
        seen.add(a.i)
        if not static_ok(d, r, v):
            err.append(f"{a.i} 静态约束(容量/类型/来源/确认)")
        _, off, D = timing(I, d, r, v)
        if a.start + off != a.delivery or a.start + D != a.ret:
            err.append(f"{a.i} 时间不自洽")
        if a.start < v.start or a.ret > v.end:
            err.append(f"{a.i} 车辆时段")
        if gap and a.start + (a.ret - a.start) + gap > v.end:
            err.append(f"{a.i} 末端间隔超出车辆时段")
        if a.start + timing(I, d, r, v)[0] < d.avail_from:
            err.append(f"{a.i} 早于可取货")
        if a.delivery > d.deadline:
            err.append(f"{a.i} 超交接截止")
        if not (r.start <= a.delivery <= r.end):
            err.append(f"{a.i} 接收时间窗")

        if check_reported_metrics:
            # 任务数量必须与捐赠批次一致
            if a.qty != d.qty:
                err.append(f"{a.i} 数量不一致：plan={a.qty} 实际={d.qty}")
            # 上报的 slack / slack_eff 必须能复算出来
            expect_slack = d.deadline - a.delivery
            if a.slack != expect_slack:
                err.append(f"{a.i} slack 上报值不一致：plan={a.slack} 复算={expect_slack}")
            if a.slack_eff is not None:
                expect_eff = eff_slack(d, r, v, a.delivery, a.ret)
                if a.slack_eff != expect_eff:
                    err.append(
                        f"{a.i} slack_eff 上报值不一致：plan={a.slack_eff} 复算={expect_eff}")

        rq[r.id] = rq.get(r.id, 0) + a.qty
        vt.setdefault(v.id, []).append((a.start, a.ret, a.i))
    for rid, q in rq.items():
        if q > min(R_[rid].cap, R_[rid].demand):
            err.append(f"{rid} 容量/需求超限")
    # M2：独立复算机构卸货口并发数（结束与开始同一时刻不算重叠）
    if any(getattr(r, "docks", None) is not None for r in I.receivers):
        events = {}
        for a in plan:
            if a.i not in D_ or a.j not in R_ or a.k not in V_:
                continue
            d, r, v = D_[a.i], R_[a.j], V_[a.k]
            _, off, _D = timing(I, d, r, v)
            s = a.start + off - I.handoff
            events.setdefault(a.j, []).extend(((s, 1), (a.start + off, -1)))
        for rid, ev in events.items():
            cur = 0
            for _t, delta in sorted(ev):
                cur += delta
                docks = R_[rid].docks
                if docks is not None and cur > int(docks):
                    err.append(f"{rid} 同时交接 {cur} 单，超过卸货口 {docks}")
                    break
    for vid, L in vt.items():
        L.sort()
        for p, q in zip(L, L[1:]):
            # gap>0 时相邻任务不仅要无重叠，还要留出缓冲间隔
            need = p[1] + gap
            if q[0] < need:
                tag = f"缺少 {gap} 分钟间隔" if gap else "任务重叠"
                err.append(f"{vid} {tag} {p[2]}/{q[2]}")
    return err
