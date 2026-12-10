"""S1–S10 场景：基于 gen(seed) 做定向改造，全部为合成数据。"""
import copy

from .core import (PRIORITY_BULK, PRIORITY_NORMAL, PRIORITY_URGENT, gen)

SCENARIOS = [f"S{i}" for i in range(1, 11)]
# 主线评审 M5 新增的紧边界场景：不进 SCENARIOS，避免改变既有主实验口径。
EXTENDED_SCENARIOS = ["S11", "S12"]


def _near(I, d):
    """距捐赠点最近的接收机构"""
    return min(I.receivers, key=lambda r: I.tt(d.loc, r.loc))


def build(sid, seed=0, nd=10, deadline_scale=1.0, nv=None, priority_mix=False,
          rho=0.0):
    """构造指定场景。

    deadline_scale: 时间窗紧度倍率（对 avail_from 之后的可用窗口等比缩放）。
                    1.0 = 原场景；<1 收紧（更难）；>1 放宽（更容易）。
                    用在所有场景专属改动之后，避免被 S2/S5 覆盖。
    nv:             车队规模。None = 用 gen 默认（3 辆）。
    priority_mix:   是否给捐赠批次指派优先级类别。默认 False（全部 normal），
                    这样 main30 / E1 / E2 / E3 / E8 的历史结果仍可复现。
                    True 时按批次序号确定性指派：每 5 批 1 批急件、每 3 批 1 批大宗，
                    其余普通——用于 E10 检验 S3 的优先级加权是否真的有效。
    rho:            行驶时间比例扰动（A2），0 为历史口径。
    """
    I = copy.deepcopy(gen(seed, nd=nd, nv=nv if nv is not None else 3))
    D, R, V = I.donations, I.receivers, I.vehicles
    if priority_mix:
        for i, d in enumerate(D):
            if i % 5 == 0:
                d.priority_class = PRIORITY_URGENT
            elif i % 3 == 0:
                d.priority_class = PRIORITY_BULK
            else:
                d.priority_class = PRIORITY_NORMAL
    if sid == "S1":   # 近处机构容量不足
        for d in D:
            _near(I, d).cap = 25
    elif sid == "S2":  # 最近机构来不及：收紧截止时间
        for d in D:
            d.deadline = d.avail_from + 45
    elif sid == "S3":  # 多批争用一辆车
        I.vehicles = V[:1]
    elif sid == "S4":  # 部分机构暂不开放
        for r in R[:2]:
            r.start = 300
    elif sid == "S5":  # 部分批次窗口极短
        for d in D[:4]:
            d.deadline = d.avail_from + 28
    elif sid == "S6":  # 多机构同时有容量
        for r in R:
            r.cap = r.demand = 500
    elif sid == "S7":  # 车辆运载能力不足
        for v in V:
            v.cap = 22
    elif sid == "S8":  # 无任何可行机构
        for r in R:
            r.accepts = ("other",)
    elif sid == "S9":  # 部分任务无可信来源
        for d in D[::2]:
            d.source, d.confirmed = "", False
    elif sid == "S10":  # 全部运输时间本身 +15
        I = I.perturbed(15)
    elif sid == "S11":  # 紧边界：S6 多机构容量 + 机构 100 / 车辆 110 分钟关门
        for r in R:
            r.cap = r.demand = 500
            r.end = min(r.end, 100)
        for v in V:
            v.end = min(v.end, 110)
    elif sid == "S12":  # 比例扰动：所有行驶段放慢 15%（A2）
        I.rho = 0.15
    elif sid not in SCENARIOS:
        raise ValueError(f"未知场景 {sid}")

    # 时间窗紧度：统一缩放开窗到截止之间的可用时长（放在场景改动之后）
    if deadline_scale != 1.0:
        for d in I.donations:
            window = max(1, d.deadline - d.avail_from)
            d.deadline = int(round(d.avail_from + window * deadline_scale))
    if rho:
        I.rho = float(I.rho) + float(rho)
    return I
