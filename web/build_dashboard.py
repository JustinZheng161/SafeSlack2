"""把 SafeSlack 真实求解结果导出成单文件看板 HTML（数据内联，离线可用，无 CORS 问题）。

用法（在项目根目录）:
    python web/build_dashboard.py
产出:
    web/dashboard.html
"""
import argparse
import json
import os
import sys
import tempfile
from dataclasses import asdict
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from safeslack import SCENARIOS, build, metrics                        # noqa: E402
from safeslack.bench import run_all                                    # noqa: E402
from safeslack.core import segs_of                                     # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
TEMPLATE = os.path.join(HERE, "dashboard_template.html")
OUTPUT = os.path.join(HERE, "dashboard.html")


def build_entry(I, sc_id, tl=5):
    """把任意一个 Instance 跑完整对照算法，产出页面需要的一条场景数据。

    算法清单与 /solve 共用 `safeslack.bench`，新增算法只改一处。
    自定义数据求解（run.py 的 /solve）也复用这里，保证展示口径一致。
    """
    D_ = {d.id: d for d in I.donations}
    R_ = {r.id: r for r in I.receivers}
    V_ = {v.id: v for v in I.vehicles}
    entry = {
        "id": sc_id,
        "real_city": "合成街区（非实际地理位置）",
        "base": list(I.coords["BASE"]),
        "donations": [dict(id=d.id, qty=d.qty, food=d.food,
                           deadline=d.deadline, avail_from=d.avail_from,
                           confirmed=d.confirmed, source=d.source,
                           xy=list(I.coords[d.loc])) for d in I.donations],
        "receivers": [dict(id=r.id, cap=min(r.cap, r.demand),
                           start=r.start, end=r.end,
                           xy=list(I.coords[r.loc])) for r in I.receivers],
        "vehicles": [dict(id=v.id, cap=v.cap, start=v.start, end=v.end) for v in I.vehicles],
        "algos": {},
    }
    for run in run_all(I, tl=tl):
        plan = run.plan
        M = metrics(I, plan, frozen_extra=15)
        tasks = []
        for a in plan:
            d, r, v = D_[a.i], R_[a.j], V_[a.k]
            t = asdict(a)
            t["segs"] = segs_of(I, d, r, v)          # [基地→取货, 装货, 取货→接收, 交接, 返回]
            t["xy_donor"] = list(I.coords[d.loc])
            t["xy_receiver"] = list(I.coords[r.loc])
            tasks.append(t)
        entry["algos"][run.name] = {
            "plan": tasks,
            "metrics": M,
            "status": run.status,
            "violations": run.violations(I),
            "seconds": round(run.seconds),
            "note": run.note,
        }
    entry["meta"] = {
        "algorithms": [
            dict(name=name, seconds=entry["algos"][name]["seconds"],
                 status=entry["algos"][name]["status"],
                 violations=entry["algos"][name]["violations"],
                 note=entry["algos"][name]["note"])
            for name in entry["algos"]
        ],
        "n_donors": len(I.donations),
        "n_receivers": len(I.receivers),
        "n_vehicles": len(I.vehicles),
        "n_unconfirmed": sum(1 for d in I.donations if not d.confirmed),
        "tl": tl,
    }
    return entry


def export(seed=0, tl=0.6, scenes=("S1", "S2", "S5", "S9")):
    data = {"seed": seed, "tl": tl, "scenarios": []}
    for sc in scenes:
        I = build(sc, seed)
        data["scenarios"].append(build_entry(I, sc, tl))
    return data


def publish_dashboard(data, *, template=TEMPLATE, output=OUTPUT):
    """Keep the last complete dashboard if a rebuild is interrupted or fails."""
    template, output = Path(template), Path(output)
    html = template.read_text(encoding="utf-8")
    marker = "__SAFESLACK_DATA__"
    if html.count(marker) != 1:
        raise ValueError("Dashboard template must contain exactly one data marker")
    payload = json.dumps(data, ensure_ascii=False, allow_nan=False).replace("</", "<\\/")
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=output.parent,
            prefix=f".{output.name}-", suffix=".tmp", delete=False,
        ) as pending:
            tmp = Path(pending.name)
            pending.write(html.replace(marker, payload))
            pending.flush()
            os.fsync(pending.fileno())
        os.replace(tmp, output)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--all", action="store_true", help="Run all ten upstream synthetic scenarios")
    parser.add_argument("--time-limit", type=float, default=0.6, help="Per CP-SAT stage, in seconds")
    parser.add_argument("--seed", type=int, default=0)
    args = parser.parse_args()
    if not 0.1 <= args.time_limit <= 60:
        parser.error("--time-limit must be 0.1–60 seconds")
    scenes = SCENARIOS if args.all else ("S1", "S2", "S5", "S9")
    data = export(seed=args.seed, tl=args.time_limit, scenes=scenes)
    publish_dashboard(data)
    n_rows = sum(len(s["algos"][a]["plan"]) for s in data["scenarios"] for a in s["algos"])
    print(f"已生成 {OUTPUT}")
    print(f"场景 {len(data['scenarios'])} 个 × 算法 {len(data['scenarios'][0]['algos'])} 个，共 {n_rows} 条调度记录")


if __name__ == "__main__":
    main()
