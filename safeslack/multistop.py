"""M1 两站串行候选（研究扩展，默认不进主求解器）。

当前主模型的「一单 = 一次往返」浪费回场空驶。这里新增一个**独立可选**求解器：
每个候选可以是一单往返，也可以是「取货A→交接R1→直接去取货B→交接R2→回场」的两站链。
S1/S2/S3 的词典序目标不变，只是可行域更大。

不改 `safeslack.optimizer.safeslack` 的默认行为；历史实验数据保持可比。
验证器 `verify_two_stop` 独立复算链路时间，不复用单站 verify 的往返假设。
"""
from __future__ import annotations

from ortools.sat.python import cp_model

from .core import Asg, eff_slack, static_ok, start_bounds, timing


def _legs(I, d, r, v, depart_from=None, arrive_at=None):
    """返回 (出发→交接 off, 交接完成→回场 back, 取货前行驶 t_bp)。

    depart_from 不为 None 表示车辆从上一接收点直接出发（两站链的第二单）。
    """
    if depart_from is None:
        t_bp = I.tt(v.base, d.loc)
        t_pr = I.tt(d.loc, r.loc) + I.pr_extra
        off = t_bp + I.load + t_pr + I.handoff
    else:
        t_bp = I.tt(depart_from, d.loc)
        off = t_bp + I.load + I.tt(d.loc, r.loc) + I.pr_extra + I.handoff
    back = I.tt(r.loc, v.base) if (arrive_at is None and v is not None) else 0
    return off, back, t_bp


def safeslack_two_stop(I, B=None, eps=0, tl=10, gap=0, max_link_km=None,
                       weighted=True, cap_pairs=4000):
    """两站串行版 SafeSlack。

    max_link_km: 两站直连距离上限（公里），None 表示按坐标单位不裁剪。
                 真实路网建议设 1.5–2.0km，避免 O(n^4) 候选爆炸。
    cap_pairs:   两站候选数量硬上限，按 (d1,r1,d2,r2,v) 字典序取前 N 个。
    返回 (plan, stats)。plan 中的 Asg 带 chain_next/chain_prev/route_end。
    """
    if B is None:
        B = max(1, max((d.deadline for d in I.donations), default=1))
    forbidden = I.forbidden or set()
    m = cp_model.CpModel()
    C = []                      # (kind, ids, vars..., offs, D, link)
    byd, byr, byv = {}, {}, {}

    def register(d, r, v, x, s, off, D, link=None):
        n = len(C)
        C.append((d, r, v, x, s, off, D, link))
        byd.setdefault(d.id, []).append(x)
        byr.setdefault(r.id, []).append((d.qty, x))
        byv.setdefault(v.id, []).append(x)
        return n

    # ---- 单站候选（与主模型同口径） ----
    for d in I.donations:
        for r in I.receivers:
            if (d.id, r.id) in forbidden:
                continue
            for v in I.vehicles:
                if not static_ok(d, r, v):
                    continue
                lo, hi, off, D = start_bounds(I, d, r, v)
                if lo > hi:
                    continue
                x = m.NewBoolVar(f"x1_{d.id}_{r.id}_{v.id}")
                s = m.NewIntVar(lo, hi, f"s1_{d.id}_{r.id}_{v.id}")
                m.Add(s >= lo)
                m.Add(s <= hi)
                register(d, r, v, x, s, off, D)

    # ---- 两站候选 ----
    pairs = []
    if not I.vehicles:
        return [], ["NO_VEHICLE"]
    for d1 in I.donations:
        for r1 in I.receivers:
            if (d1.id, r1.id) in forbidden:
                continue
            for d2 in I.donations:
                if d2.id == d1.id:
                    continue
                t_link = I.tt(r1.loc, d2.loc)
                if max_link_km is not None and t_link > max_link_km:
                    continue
                for r2 in I.receivers:
                    if r2.id == r1.id or (d2.id, r2.id) in forbidden:
                        continue
                    pairs.append((d1, r1, d2, r2, t_link))
                    if len(pairs) >= cap_pairs:
                        break
                if len(pairs) >= cap_pairs:
                    break
            if len(pairs) >= cap_pairs:
                break
        if len(pairs) >= cap_pairs:
            break

    links = []                  # (x, d1, r1, d2, r2, off1, off2, D, s)
    for pi, (d1, r1, d2, r2, t_link) in enumerate(pairs):
        for v in I.vehicles:
            if not (static_ok(d1, r1, v) and static_ok(d2, r2, v)):
                continue
            if d1.qty + d2.qty > v.cap:
                continue
            off1v, _b1, _p1 = _legs(I, d1, r1, v)
            off2v, back2v, _p2 = _legs(I, d2, r2, v, depart_from=r1.loc)
            Dv = off1v + off2v + back2v
            lo = max(v.start, d1.avail_from - _p1, r1.start - off1v)
            hi = min(d1.deadline, r1.end) - off1v
            hi = min(hi, d2.deadline - off1v - off2v,
                     r2.end - off1v - off2v, v.end - Dv)
            if lo > hi:
                continue
            x = m.NewBoolVar(f"xp_{pi}_{v.id}")
            s = m.NewIntVar(lo, hi, f"sp_{pi}_{v.id}")
            m.Add(s + Dv <= v.end).OnlyEnforceIf(x)
            # 第二单取货不得早于捐赠可取时间
            m.Add(s + off1v + t_link >= d2.avail_from).OnlyEnforceIf(x)
            # 第二单交接时间窗（第一单已在 lo/hi 中约束）
            m.Add(s + off1v + off2v >= r2.start).OnlyEnforceIf(x)
            m.Add(s + off1v + off2v <= r2.end).OnlyEnforceIf(x)
            link = (x, d1, r1, d2, r2, off1v, off2v, Dv, s)
            register(d1, r1, v, x, s, off1v, Dv, link)
            links.append(link)
            # 同一候选里的两单必须同时选中：用 x 同时代表两个 donation 的占用
            byd.setdefault(d2.id, []).append(x)
            byr.setdefault(r2.id, []).append((d2.qty, x))

    if not C:
        return [], ["NO_CANDIDATE"]
    for xs in byd.values():
        m.Add(sum(xs) <= 1)
    for r in I.receivers:
        m.Add(sum(q * x for q, x in byr.get(r.id, [])) <= min(r.cap, r.demand))
    # 同车区间不重叠（两站链作为一个整体区间）
    ivs = []
    for i, (d, r, v, x, s, off, D, link) in enumerate(C):
        if gap:
            m.Add(s + D + gap <= v.end).OnlyEnforceIf(x)
        ivs.append(m.NewOptionalFixedSizeIntervalVar(s, D + gap, x, f"iv2_{i}"))
    for v in I.vehicles:
        own = [iv for i, iv in enumerate(ivs) if C[i][2].id == v.id]
        if own:
            m.AddNoOverlap(own)

    # link = (x, d1, r1, d2, r2, off1, off2, D, s)：链上第二单是 link[3]。
    # 早期写成 link[1]（=d1），等于把第一单份数算两遍、第二单不计入，目标与
    # 实际送达量脱钩，模型会过度偏好两站链。
    Q = sum((c[0].qty + (c[7][3].qty if c[7] else 0)) * c[3] for c in C)
    Mv = m.NewIntVar(0, B, "M2")
    cbx_terms = []
    for i, (d, r, v, x, s, off, D, link) in enumerate(C):
        # 有效缓冲：链路末端回场时刻是共同的硬边界，避免第一单"假缓冲"
        end = m.NewIntVar(0, 10 ** 4, f"end{i}")
        m.Add(end == s + D)
        e1 = m.NewIntVar(0, 10 ** 4, f"e1_{i}")
        m.Add(e1 == min(d.deadline, r.end) - s - off)
        e2 = m.NewIntVar(0, 10 ** 4, f"e2_{i}")
        m.Add(e2 == v.end - end)
        em = m.NewIntVar(0, 10 ** 4, f"em2_{i}")
        m.AddMinEquality(em, [e1, e2])
        cb = m.NewIntVar(0, B, f"cb2_{i}")
        m.AddMinEquality(cb, [em, B])
        m.Add(Mv <= cb + B * (1 - x))
        cbx = m.NewIntVar(0, B, f"cbx2_{i}")
        m.Add(cbx <= cb)
        m.Add(cbx <= B * x)
        w = (d.priority if weighted else 1)
        if link is not None:
            w += (link[3].priority if weighted else 1)
        cbx_terms.append(w * cbx)

    stats, best = [], []

    def run(obj, tag):
        nonlocal best
        m.Maximize(obj)
        sv = cp_model.CpSolver()
        sv.parameters.max_time_in_seconds = tl
        sv.parameters.num_workers = 1
        sv.parameters.random_seed = 0
        st = sv.Solve(m)
        stats.append(f"{tag}:{sv.StatusName(st)}")
        if st in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            best = extract(sv)
            m.ClearHints()
            for c in C:
                m.AddHint(c[3], sv.Value(c[3]))
                m.AddHint(c[4], sv.Value(c[4]))
        return sv, st in (cp_model.OPTIMAL, cp_model.FEASIBLE)

    def extract(sv):
        out = []
        for i, (d, r, v, x, s, off, D, link) in enumerate(C):
            if not sv.Value(x):
                continue
            t = sv.Value(s)
            route_end = t + D
            if link is None:
                out.append(Asg(d.id, r.id, v.id, t, t + off, t + D,
                               d.deadline - (t + off), d.qty,
                               eff_slack(d, r, v, t + off, t + D),
                               route_end=route_end))
            else:
                _lx, d1, r1, d2, r2, off1, off2, _D2, _s = link
                # 第一单：交接完成即离开，ret 记交接时刻；第二单：start 记离开 r1 的时刻
                out.append(Asg(d1.id, r1.id, v.id, t, t + off1, t + off1,
                               d1.deadline - (t + off1), d1.qty,
                               min(min(d1.deadline, r1.end) - (t + off1),
                                   v.end - route_end),
                               chain_next=d2.id, route_end=route_end))
                out.append(Asg(d2.id, r2.id, v.id, t + off1, t + off1 + off2,
                               t + off1 + off2, d2.deadline - (t + off1 + off2),
                               d2.qty,
                               min(min(d2.deadline, r2.end) - (t + off1 + off2),
                                   v.end - route_end),
                               chain_prev=d1.id, route_end=route_end))
        return out

    sv, good = run(Q, "S1_qty")
    if not good:
        return [], stats
    m.Add(Q >= int(sv.ObjectiveValue()) - eps)
    sv, good = run(Mv, "S2_minslack")
    if not good:
        return best, stats
    m.Add(Mv >= int(sv.ObjectiveValue()))
    run(sum(cbx_terms), "S3_totslack")
    return best, stats


def verify_two_stop(I, plan, gap=0):
    """两站方案的独立验证器（不依赖求解器）。返回违规列表，空 = 合法。

    与单站 verify 的差异：链上第一单的 ret 是交接完成而不是回场；
    第二单的 start 是驶离上一接收点的时刻，off 含 r1→d2 的直连段。
    """
    D_ = {d.id: d for d in I.donations}
    R_ = {r.id: r for r in I.receivers}
    V_ = {v.id: v for v in I.vehicles}
    by_id = {a.i: a for a in plan}
    if len(by_id) != len(plan):
        err = ["任务重复"]
    else:
        err = []
    seen, rq, vt = set(), {}, {}
    for a in plan:
        if a.i not in D_ or a.j not in R_ or a.k not in V_:
            err.append(f"{a.i}->{a.j}@{a.k} 引用了不存在的 ID")
            continue
        d, r, v = D_[a.i], R_[a.j], V_[a.k]
        if a.i in seen:
            err.append(f"{a.i} 重复分配")
        seen.add(a.i)
        if not static_ok(d, r, v):
            err.append(f"{a.i} 静态约束")
        if a.chain_next:
            # 链首任务的 off 同样要复算，供下面统一检查 start+off==delivery
            off, _back, t_bp = _legs(I, d, r, v)
            if a.ret != a.delivery:
                err.append(f"{a.i} 链首任务 ret 必须是交接完成时刻")
            nxt = by_id.get(a.chain_next)
            if nxt is None or a.chain_next not in D_:
                err.append(f"{a.i} chain_next 无效")
            elif nxt.chain_prev != a.i or nxt.k != a.k or nxt.start != a.delivery:
                err.append(f"{a.i} 链后任务不匹配")
            if a.start < v.start or a.start + t_bp < d.avail_from:
                err.append(f"{a.i} 车班次/可取时间违反")
            if nxt is not None and nxt.route_end != a.route_end:
                err.append(f"{a.i} 两站链回场时刻不一致")
        elif a.chain_prev:
            prev = by_id.get(a.chain_prev)
            if prev is None or prev.chain_next != a.i:
                err.append(f"{a.i} chain_prev 与上一单不匹配")
                continue
            pr = R_[prev.j]
            off, back, t_bp = _legs(I, d, r, v, depart_from=pr.loc)
            if a.route_end != a.ret + back:
                err.append(f"{a.i} route_end 与回场时刻不一致")
            # start 是"驶离上一接收点"的时刻，r1→d2 的行驶时间已含在 off 里；
            # 这里只校验不能早于上一单交接完成（原来的 start < delivery + tt 把
            # 同一段行驶时间算了两遍，任何合法链都会被判违规）。
            if a.start < prev.delivery:
                err.append(f"{a.i} 链间时序早于上一单交接完成")
            if a.start + t_bp < d.avail_from:
                err.append(f"{a.i} 可取时间违反")
        else:
            _bp, off, D = timing(I, d, r, v)
            if a.start + off != a.delivery or a.start + D != a.ret:
                err.append(f"{a.i} 时间不自洽")
            if a.route_end is not None and a.route_end != a.ret:
                err.append(f"{a.i} route_end 与 ret 不一致")
        if a.start + off != a.delivery:
            err.append(f"{a.i} 交接时刻不自洽")
        if a.delivery > d.deadline or not (r.start <= a.delivery <= r.end):
            err.append(f"{a.i} 时间窗违反")
        if a.chain_next:
            nxt = by_id.get(a.chain_next)
            if nxt is not None and nxt.k != a.k:
                err.append(f"{a.i} 两站链跨车辆")
        rq[r.id] = rq.get(r.id, 0) + a.qty
        # 两站链整体占用车辆：链上两单共用 route_end，只按链首的出发时刻建区间，
        # 否则同一辆车的链内两单会被自己判成"重叠"。
        if not a.chain_prev:
            vt.setdefault(v.id, []).append((a.start, a.route_end or a.ret, a.i))
    for rid, q in rq.items():
        if q > min(R_[rid].cap, R_[rid].demand):
            err.append(f"{rid} 容量/需求超限")
    for vid, L in vt.items():
        L.sort()
        for p, q in zip(L, L[1:]):
            if q[0] < p[1] + gap:
                err.append(f"{vid} 任务重叠或间隔不足 {p[2]}/{q[2]}")
    return err
