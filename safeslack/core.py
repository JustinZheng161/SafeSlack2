"""core：数据模型、时序计算、硬约束判定、固定种子合成数据。

只含纯数据/时间逻辑，不依赖求解器，供 baseline / optimizer / metrics / scenarios 共用。
"""
from __future__ import annotations
import math
import random
from dataclasses import dataclass

ALLOWED_SRC = {"donor_confirmed", "authority_rule_reference", "scenario_assumption"}

# 统一食品词表：Donation.food / Receiver.accepts / AI 提取都只能用这几个值
FOOD_CODES = ("prepared_meal", "bakery", "produce", "dairy")

PRIORITY_URGENT = "urgent"
PRIORITY_NORMAL = "normal"
PRIORITY_BULK = "bulk"
PRIORITY_LABELS = {
    PRIORITY_URGENT: {"zh": "急件", "en": "Urgent"},
    PRIORITY_NORMAL: {"zh": "普通", "en": "Normal"},
    PRIORITY_BULK: {"zh": "大宗", "en": "Bulk"},
}
# 权重直接进 S3 目标（加权总缓冲）：急件的缓冲价值是普通件的 3 倍。
# 注意这是"软优先"——不改变送达量阶段，只在同样送达量下优先保住急件的余量。
# 若需要"急件必须先送"的硬约束，得在 S1 阶段另加约束，当前未做。
PRIORITY_WEIGHTS = {
    PRIORITY_URGENT: 3,
    PRIORITY_NORMAL: 1,
    PRIORITY_BULK: 1,
}


@dataclass
class Donation:
    id: str; qty: int; loc: str; avail_from: int; deadline: int
    source: str = "scenario_assumption"; confirmed: bool = True
    food: str = "prepared_meal"
    # 优先级唯一来源：类别字符串。数值权重由 priority 属性派生，不再单独传。
    priority_class: str = PRIORITY_NORMAL

    def __post_init__(self):
        if self.priority_class not in PRIORITY_LABELS:
            raise ValueError(
                f"priority_class 非法：{self.priority_class!r}，"
                f"可选 {tuple(PRIORITY_LABELS)}")

    @property
    def priority(self) -> int:
        """S3 目标的权重，由 priority_class 派生（急件 3 / 普通 1 / 大宗 1）。"""
        return PRIORITY_WEIGHTS[self.priority_class]


@dataclass
class Receiver:
    id: str; loc: str; demand: int; cap: int; start: int; end: int
    accepts: tuple = FOOD_CODES
    # 卸货口数量。None = 不约束并发交接（历史口径，默认）；
    # 正整数 = 同一机构同时进行的交接不得超过该数（M2）。
    docks: int = None


@dataclass
class Vehicle:
    id: str; cap: int; base: str; start: int; end: int


@dataclass
class Instance:
    donations: list; receivers: list; vehicles: list
    coords: dict; speed: float = 1.0; load: int = 5; handoff: int = 5
    pr_extra: int = 0          # 扰动：捐赠点→接收点统一增加分钟数
    travel_fn: object = None   # 可选：(loc_a, loc_b) -> 分钟；真实路网时用
    # 不可行的 (donor_id, receiver_id) 组合：单行路网下某些点对不可达。
    # 优化器建候选时跳过这些组合，而不是直接判定整个实例无解。
    forbidden: object = None
    # 比例扰动：所有行驶段按 (1 + rho) 放慢。load / handoff 是作业时间，不缩放。
    # 0.0 = 历史口径；rho>0 时 timing/segs_of/optimizer 自动同口径。
    rho: float = 0.0

    def tt(self, a, b):
        if self.travel_fn is not None:
            return int(math.ceil(self.travel_fn(a, b)))
        (x1, y1), (x2, y2) = self.coords[a], self.coords[b]
        return math.ceil((abs(x1 - x2) + abs(y1 - y2)) / self.speed)

    def perturbed(self, m=15, rho=None):
        """叠加扰动：场景固有 pr_extra + 本次测试扰动 m（不覆盖）。

        rho 不为 None 时同时叠加比例扰动（覆盖已有 rho，而非相加）。
        """
        import copy
        c = copy.copy(self)
        c.pr_extra = self.pr_extra + m
        if rho is not None:
            c.rho = float(self.rho) + float(rho)
        return c


@dataclass
class Asg:
    i: str; j: str; k: str; start: int; delivery: int; ret: int; slack: int; qty: int
    # 有效缓冲：min(截止, 接收关闭) 与 车辆返回余量 取小。与优化目标同口径。
    # slack 保留旧口径（只对交接截止），两者并存，避免评委复算对不上。
    slack_eff: int = None
    # 多站串行（M1 两站候选）专用。普通方案全为 None，历史行为不变。
    chain_next: str = None   # 本单交接后立即接上的下一捐赠批次
    chain_prev: str = None   # 本单从上一接收点直接驶入（起点不是车场）
    route_end: int = None    # 整条任务链最终回场时刻，链上所有任务共用


def eff_slack(d, r, v, delivery, ret):
    """有效缓冲：交接余量 min(截止, 接收关闭) 与车辆返回余量取小。

    与 optimizer 中 S2/S3/delta 使用的 em 完全同一口径。
    """
    return min(min(d.deadline, r.end) - delivery, v.end - ret)


def schedule_slack(plan):
    """调度衔接缓冲：任务延误多少分钟才会挤到同一辆车的下一单。

    返回值 {(vehicle_id, start): minutes}；同车最后一单没有衔接压力，值为 None。

    定义：buffer_next = start_next − ret_current
          slack_schedule = min(slack_eff, buffer_next)

    意义：eff_slack 只看截止/关门/下班，看不到"这单拖 10 分钟就会顶掉下一单"。
    这个指标把车队级连锁延误也纳入，用于评估方案的整体鲁棒性。
    """
    by_vehicle = {}
    for a in plan:
        by_vehicle.setdefault(a.k, []).append(a)
    out = {}
    for _vid, tasks in by_vehicle.items():
        tasks = sorted(tasks, key=lambda x: x.start)
        for cur, nxt in zip(tasks, tasks[1:]):
            buffer_next = nxt.start - cur.ret
            eff = cur.slack_eff
            key = (cur.k, cur.start)
            out[key] = buffer_next if eff is None else min(eff, buffer_next)
        last = tasks[-1]
        out[(last.k, last.start)] = None
    return out


def chain_slack(plan, I=None, travel_fn=None):
    """车辆任务链缓冲（研究创新一的指标口径）。

    对同车相邻任务 i→j：

        S_v,i,j = t_j.start − t_i.ret − T_ij

    T_ij 是两任务之间必须行驶的时间。当前求解器是「一单一次往返」，
    车在完成 i 后已回到场站，因此 T_ij=0；显式传入 ``travel_fn`` 时，
    T_ij = travel_fn(i 的接收点, j 的捐赠点)，为未来多站模型预留同一口径。

    返回 ``{(vehicle, start): {...}}``：
      - ``link``  ：到下一单的衔接缓冲（最后一单为 None）
      - ``eff``   ：本单有效缓冲（slack_eff，缺失时退回 slack）
      - ``value`` ：min(eff, link)，即本单延误多少分钟才会挤到下一单或违约
    整条任务链的缓冲 = 所有 value 的最小值（最后一单只有 eff）。
    """
    by_vehicle = {}
    for a in plan:
        by_vehicle.setdefault(a.k, []).append(a)
    out = {}
    for _vid, tasks in by_vehicle.items():
        tasks = sorted(tasks, key=lambda a: a.start)
        for idx, cur in enumerate(tasks):
            eff = cur.slack_eff if cur.slack_eff is not None else cur.slack
            link = None
            if idx + 1 < len(tasks):
                nxt = tasks[idx + 1]
                t_ij = 0
                if travel_fn is not None:
                    dloc = {d.id: d.loc for d in I.donations} if I is not None else {}
                    rloc = {r.id: r.loc for r in I.receivers} if I is not None else {}
                    a_loc = rloc.get(cur.j, cur.j)
                    b_loc = dloc.get(nxt.i, nxt.i)
                    t_ij = int(math.ceil(travel_fn(a_loc, b_loc)))
                link = nxt.start - cur.ret - t_ij
            out[(cur.k, cur.start)] = dict(
                link=link, eff=eff,
                value=eff if link is None else min(eff, link))
    return out


def chain_slack_values(plan, I=None, travel_fn=None):
    """chain_slack 的数值列表（去掉 None），供 CVaR / 统计检验使用。"""
    return [v["value"] for v in chain_slack(plan, I, travel_fn).values()
            if v["value"] is not None]


def p85_travel_fn(travel_fn, alpha=0.85, samples=20, jitter=0.5, seed=0):
    """M3：把确定行程时间包装成 P85 保守行程时间（SafeSlack-Q 用）。

    ``travel_fn(a,b)`` 给出基准分钟数；这里按固定种子对每段抽样 ``samples``
    个扰动样本（均匀 −10%~+jitter），取 α 分位数并向上取整。
    同一 (a,b,seed) 永远得到同一结果，缓存后不改变试验可复现性。
    注意扰动分布是**场景假设**，不是实测数据；真实路网需替换成实测分位数。
    """
    cache = {}

    def wrapped(a, b):
        key = (a, b)
        if key not in cache:
            base = float(travel_fn(a, b))
            rng = random.Random(f"{seed}|{a}|{b}")
            vals = sorted(base * (1 + rng.uniform(-0.1, jitter))
                          for _ in range(max(1, samples)))
            idx = min(len(vals) - 1, int(round(alpha * (len(vals) - 1))))
            cache[key] = math.ceil(vals[idx])
        return cache[key]

    return wrapped


def stability_cost(old_plan, new_plan, weights=None):
    """调度稳定性 C_change = Σ w_i |t_i^new − t_i^old|（研究创新三 / A5）。

    改派接收方额外计一笔，按 30 分钟等价处理——改目的地比单纯挪时刻代价更大。
    ``weights`` 为 {donation_id: weight}，未给出的批次按 1 计。
    急件的 3 倍权重由调用方从 ``Donation.priority`` 取好后传入（见 metrics.py），
    不在本函数里猜——Asg 上没有 priority 字段，早先的默认分支取不到值，形同虚设。
    两版里只出现在一侧的批次按整段变更计：用其已知时刻与新/旧时刻之差。
    """
    w = weights or {}
    old = {a.i: a for a in old_plan}
    new = {a.i: a for a in new_plan}
    total = 0.0
    for did in set(old) | set(new):
        a, b = old.get(did), new.get(did)
        weight = w.get(did, 1)
        if a is None or b is None:
            t = (b if b is not None else a).start
            # 新增/取消的批次没有可比时刻，按 0 与 t 的差计算
            total += weight * abs(t)
            continue
        delta = abs(b.start - a.start)
        if a.j != b.j:
            delta += 30
        total += weight * delta
    return round(total, 1)


def gini(values):
    """基尼系数：0 = 完全平均，1 = 完全集中。用于衡量机构间满足率差异。

    输入为各机构的满足率列表（delivered_i / demand_i）。负值与非数值会被忽略。
    """
    v = sorted(float(x) for x in values if x is not None)
    n = len(v)
    if n < 2:
        return None
    s = sum(v)
    if s <= 0:
        return 0.0
    cum = sum((i + 1) * x for i, x in enumerate(v))
    return round((2 * cum) / (n * s) - (n + 1) / n, 4)


def timing(I, d, r, v):
    """返回 (t_bp, off=出发→交接完成, D=整个往返)。

    五段口径统一由 segs_of 给出，避免 rho 比例扰动只改一处造成计时不自洽。
    """
    sg = segs_of(I, d, r, v)
    off = sum(sg[:4])
    return sg[0], off, off + sg[4]


def segs_of(I, d, r, v):
    """五段时长：基地→取货 / 装货 / 取货→接收(含场景扰动) / 交接 / 接收→基地。

    rho>0 时三段行驶时间按 (1+rho) 放慢，装货/交接不变。
    """
    rho = getattr(I, "rho", 0.0) or 0.0
    k = 1.0 + rho
    return [math.ceil(I.tt(v.base, d.loc) * k), I.load,
            math.ceil(I.tt(d.loc, r.loc) * k) + I.pr_extra,
            I.handoff, math.ceil(I.tt(r.loc, v.base) * k)]


def static_ok(d, r, v):
    return (d.confirmed and d.source in ALLOWED_SRC and d.qty <= v.cap
            and d.food in r.accepts and d.qty <= min(r.cap, r.demand))


def start_bounds(I, d, r, v):
    t_bp, off, D = timing(I, d, r, v)
    lo = max(v.start, d.avail_from - t_bp, r.start - off)
    hi = min(d.deadline, r.end) - off
    hi = min(hi, v.end - D)
    return lo, hi, off, D


# ---------------- 固定种子合成数据 ----------------
def gen(seed, nd=12, nr=4, nv=3):
    rng = random.Random(seed)
    pts = lambda: (rng.randint(0, 20), rng.randint(0, 20))
    co = {"BASE": (10, 10)}
    ds, rs, vs = [], [], []
    for i in range(nd):
        co[f"P{i}"] = pts()
        af = rng.randint(0, 60)
        ds.append(Donation(f"D{i:02d}", rng.randint(10, 40), f"P{i}", af,
                           af + rng.randint(50, 150), food=rng.choice(FOOD_CODES)))
    for j in range(nr):
        co[f"R{j}"] = pts()
        rs.append(Receiver(f"R{j}", f"R{j}", rng.randint(50, 120), rng.randint(60, 120), 0, 400))
    for k in range(nv):
        vs.append(Vehicle(f"V{k}", rng.randint(40, 80), "BASE", 0, 400))
    return Instance(ds, rs, vs, co)
