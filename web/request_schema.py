"""POST /solve 的输入契约：严格校验 + 归一化。

设计原则（对应 2026-12-03 复核 P1）：

1. **外部字段一律显式**。``confirmed`` 与 ``source`` 不再有默认值，
   缺失直接 400。原先 ``bool(d.get("confirmed", True))`` 会把字符串 ``"false"``
   解释成 True、把缺字段解释成"捐赠方已确认"，等于替用户做了合规决定。
2. **类型严格**。JSON 布尔只认 true/false，不接受 ``"true"`` / ``"false"`` / 0 / 1。
3. **规模与取值范围有上限**。捐赠/机构/车辆条数、份数、分钟数、坐标都设界，
   超限给可读 400，而不是把超大实例丢给 CP-SAT 长时间占线程。
4. **归一化**。校验通过后返回的字典只含可信类型，调用方不再 ``int()`` / ``tuple()``
   硬转，避免非法输入落到 500。

所有错误都是 ``RequestError``（ValueError 子类），由 run.py 统一映射为 400，
并带上出错字段路径（如 ``donations[2].confirmed``）。
"""
from __future__ import annotations

import math

from safeslack.core import ALLOWED_SRC, FOOD_CODES, PRIORITY_LABELS

MAX_DONATIONS = 60
MAX_RECEIVERS = 30
MAX_VEHICLES = 12
MAX_POINTS = 60          # geo 模式：捐赠点 + 机构 + 车辆 的总和
MAX_QTY = 10_000
MAX_MINUTES = 1_440      # 单日内分钟数；超出即视为单位用错
DEFAULT_END = 480        # 历史口径：默认班次 0–480 分钟
MAX_ID = 40
MAX_NAME = 80
MAX_ABS_COORDINATE = 1_000_000
MIN_TL, MAX_TL = 0.1, 60.0

_SOURCE_HINT = " / ".join(sorted(ALLOWED_SRC))


class RequestError(ValueError):
    """请求体不合法：一律 400，不重试、不兜底。"""

    def __init__(self, message: str, field: str | None = None):
        super().__init__(message)
        self.field = field


def _fail(path: str, message: str):
    where = f"{path}：" if path else ""
    raise RequestError(f"{where}{message}", path or None)


def _obj(value, path, *, required=True):
    if value is None and not required:
        return None
    if not isinstance(value, dict):
        _fail(path, "必须是 JSON 对象")
    return value


def _arr(value, path, limit):
    if not isinstance(value, list):
        _fail(path, "必须是 JSON 数组")
    if not value:
        _fail(path, "不能为空")
    if len(value) > limit:
        _fail(path, f"最多 {limit} 条，收到 {len(value)} 条")
    return value


def _int(value, path, lo, hi):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        _fail(path, "必须是整数")
    if isinstance(value, float) and not value.is_integer():
        _fail(path, "必须是整数")
    number = int(value)
    if not lo <= number <= hi:
        _fail(path, f"必须在 {lo}–{hi} 之间，收到 {number}")
    return number


def _num(value, path):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        _fail(path, "必须是数字")
    try:
        number = float(value)
    except OverflowError:
        _fail(path, "必须是有限数字")
    if not math.isfinite(number):
        _fail(path, "必须是有限数字")
    return number


def _xy(value, path):
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        _fail(path, "必须是 [x, y] 两元素数组")
    out = [_num(value[0], f"{path}[0]"), _num(value[1], f"{path}[1]")]
    for i, coordinate in enumerate(out):
        if abs(coordinate) > MAX_ABS_COORDINATE:
            _fail(f"{path}[{i}]", f"坐标绝对值不能大于 {MAX_ABS_COORDINATE}")
    return out


def _latlon(value, path):
    lat, lon = _xy(value, path)
    if not -90 <= lat <= 90:
        _fail(f"{path}[0]", f"纬度必须在 -90–90 之间，收到 {lat}")
    if not -180 <= lon <= 180:
        _fail(f"{path}[1]", f"经度必须在 -180–180 之间，收到 {lon}")
    return [lat, lon]


def _text(value, path, limit, *, required=True):
    if value is None and not required:
        return None
    if not isinstance(value, str):
        _fail(path, "必须是字符串")
    text = value.strip()
    if not text:
        _fail(path, "不能为空")
    if len(text) > limit:
        _fail(path, f"长度不能超过 {limit} 个字符")
    return text


def _flag(value, path):
    """严格布尔：缺字段、字符串、0/1 全部拒绝。"""
    if value is None:
        _fail(path, "必填：必须是 JSON 布尔值 true/false（不能省略）")
    if not isinstance(value, bool):
        _fail(path, "必须是 JSON 布尔值 true/false（不接受字符串或 0/1）")
    return value


def _source(value, path):
    if value is None:
        _fail(path, f"必填：截止时间来源，可选 {_SOURCE_HINT}")
    if not isinstance(value, str) or value not in ALLOWED_SRC:
        _fail(path, f"必须是 {_SOURCE_HINT} 之一")
    return value


def _priority(value, path):
    if value is None:
        return "normal"
    if not isinstance(value, str) or value not in PRIORITY_LABELS:
        _fail(path, f"必须是 {', '.join(PRIORITY_LABELS)} 之一")
    return value


def _identifier(value, path, fallback):
    if value is None:
        return fallback
    return _text(value, path, MAX_ID)


def _check_unique(entries, label):
    seen, dup = set(), []
    for entry in entries:
        if entry["id"] in seen and entry["id"] not in dup:
            dup.append(entry["id"])
        seen.add(entry["id"])
    if dup:
        raise RequestError(f"{label} ID 重复：{', '.join(dup)}（请显式指定不同的 id）", label)


def _check_window(entries, label):
    bad = [e["id"] for e in entries if e["end"] <= e["start"]]
    if bad:
        raise RequestError(f"{label}的结束时间必须晚于开始时间：{', '.join(bad)}", label)


def _panel_x(entry, path, geo):
    """捐赠点/机构必须有坐标；geo 模式接受 xy 或 lat/lon。"""
    if entry.get("xy") is not None:
        return _latlon(entry["xy"], f"{path}.xy") if geo else _xy(entry["xy"], f"{path}.xy")
    if geo and "lat" in entry and "lon" in entry:
        return _latlon([entry["lat"], entry["lon"]], f"{path}.latlon")
    _fail(f"{path}.xy", "缺少坐标：需要 [x, y]（geo 模式也接受 lat/lon）")


def _donation(entry, index, prefix, *, geo):
    path = f"{prefix}[{index}]"
    obj = _obj(entry, path)
    qty = _int(obj.get("qty"), f"{path}.qty", 1, MAX_QTY)
    avail = _int(obj.get("avail_from", 0), f"{path}.avail_from", 0, MAX_MINUTES - 1)
    deadline = _int(obj.get("deadline"), f"{path}.deadline", 1, MAX_MINUTES)
    if deadline <= avail:
        _fail(f"{path}.deadline", f"交接截止（{deadline}）必须晚于可取时间（{avail}）")
    return {
        "id": _identifier(obj.get("id"), f"{path}.id", f"D{index:02d}"),
        "qty": qty,
        "avail_from": avail,
        "deadline": deadline,
        "priority": _priority(obj.get("priority"), f"{path}.priority"),
        "food": _food(obj.get("food", FOOD_CODES[0]), f"{path}.food"),
        "xy": _panel_x(obj, path, geo),
        # 关键：确认状态与来源必须显式给出，不做任何默认
        "confirmed": _flag(obj.get("confirmed"), f"{path}.confirmed"),
        "source": _source(obj.get("source"), f"{path}.source"),
    }


def _receiver(entry, index, prefix, *, geo):
    path = f"{prefix}[{index}]"
    obj = _obj(entry, path)
    cap = _int(obj.get("cap"), f"{path}.cap", 1, MAX_QTY)
    return {
        "id": _identifier(obj.get("id"), f"{path}.id", f"R{index}"),
        "cap": cap,
        "demand": _int(obj.get("demand", cap), f"{path}.demand", 1, MAX_QTY),
        "accepts": _foods(obj.get("accepts", list(FOOD_CODES)), f"{path}.accepts"),
        "start": _int(obj.get("start", 0), f"{path}.start", 0, MAX_MINUTES),
        "end": _int(obj.get("end", DEFAULT_END), f"{path}.end", 1, MAX_MINUTES),
        "xy": _panel_x(obj, path, geo),
    }


def _foods(value, path):
    if not isinstance(value, list) or not value:
        _fail(path, "必须是非空食品类型数组")
    if any(not isinstance(food, str) or food not in FOOD_CODES for food in value):
        _fail(path, f"食品类型只能取 {', '.join(FOOD_CODES)}")
    return list(dict.fromkeys(value))


def _food(value, path):
    if not isinstance(value, str) or value not in FOOD_CODES:
        _fail(path, f"食品类型只能取 {', '.join(FOOD_CODES)}")
    return value


def _vehicle(entry, index, prefix, *, geo):
    """车辆从车场出发，不需要坐标；geo 模式即使传了也不校验。"""
    path = f"{prefix}[{index}]"
    obj = _obj(entry, path)
    return {
        "id": _identifier(obj.get("id"), f"{path}.id", f"V{index + 1}"),
        "cap": _int(obj.get("cap"), f"{path}.cap", 1, MAX_QTY),
        "start": _int(obj.get("start", 0), f"{path}.start", 0, MAX_MINUTES),
        "end": _int(obj.get("end", DEFAULT_END), f"{path}.end", 1, MAX_MINUTES),
    }


def _tl(value):
    if value is None:
        return 5.0
    number = _num(value, "tl")
    if not MIN_TL <= number <= MAX_TL:
        _fail("tl", f"必须在 {MIN_TL}–{MAX_TL} 秒之间，收到 {number}")
    return number


def parse_custom(payload):
    """自定义坐标场景（dashboard 的"按你的真实情况求解"）。"""
    root = _obj(payload, "请求体")
    donations = [_donation(e, i, "donations", geo=False)
                 for i, e in enumerate(_arr(root.get("donations"), "donations", MAX_DONATIONS))]
    receivers = [_receiver(e, i, "receivers", geo=False)
                 for i, e in enumerate(_arr(root.get("receivers"), "receivers", MAX_RECEIVERS))]
    vehicles = [_vehicle(e, i, "vehicles", geo=False)
                for i, e in enumerate(_arr(root.get("vehicles"), "vehicles", MAX_VEHICLES))]
    _check_unique(donations, "捐赠点")
    _check_unique(receivers, "接收机构")
    _check_unique(vehicles, "车辆")
    _check_window(receivers, "接收机构")
    _check_window(vehicles, "车辆")
    return {
        "name": _text(root.get("name"), "name", MAX_NAME, required=False) or "自定义",
        "tl": _tl(root.get("tl")),
        "base": _xy(root["base"], "base") if root.get("base") is not None else [10.0, 10.0],
        "donations": donations,
        "receivers": receivers,
        "vehicles": vehicles,
    }


def parse_geo(payload):
    """香港真实路网场景（经纬度点位）。"""
    root = _obj(payload, "请求体")
    tl = _tl(root.get("tl"))
    speed_kmh = _int(root.get("speed_kmh", 25), "speed_kmh", 1, 120)
    load = _int(root.get("load", 5), "load", 0, 240)
    handoff = _int(root.get("handoff", 5), "handoff", 0, 240)
    points = _obj(root.get("points"), "points")
    if points is None:
        _fail("points", "必填")
    donors = [_donation(e, i, "points.donors", geo=True)
              for i, e in enumerate(_arr(points.get("donors"), "points.donors", MAX_DONATIONS))]
    receivers = [_receiver(e, i, "points.receivers", geo=True)
                 for i, e in enumerate(_arr(points.get("receivers"), "points.receivers", MAX_RECEIVERS))]
    vehicles = [_vehicle(e, i, "points.vehicles", geo=True)
                for i, e in enumerate(_arr(points.get("vehicles"), "points.vehicles", MAX_VEHICLES))]
    total = len(donors) + len(receivers) + len(vehicles)
    if total > MAX_POINTS:
        _fail("points", f"点位总数不能超过 {MAX_POINTS}，收到 {total}")
    _check_unique(donors, "捐赠点")
    _check_unique(receivers, "接收机构")
    _check_unique(vehicles, "车辆")
    _check_window(receivers, "接收机构")
    _check_window(vehicles, "车辆")
    return {
        "tl": tl,
        "speed_kmh": speed_kmh,
        "load": load,
        "handoff": handoff,
        "points": {
            "base": _latlon(points.get("base"), "points.base"),
            "donors": donors,
            "receivers": receivers,
            "vehicles": vehicles,
        },
    }
