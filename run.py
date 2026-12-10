"""Launch the synthetic SafeSlack contest demo on the loopback interface."""
import argparse
import http.server
import json
import logging
import pathlib
import socket

import subprocess
import sys
import threading
import webbrowser

HERE = pathlib.Path(__file__).resolve().parent
WEB = HERE / "web"

# 单次请求体上限（点位 JSON 只有几 KB，1MB 足够且能挡住误发的大包）
MAX_BODY = 1_000_000
# 求解串行化：CP-SAT 与路网图不是线程安全的，并发 /solve 只会互相拖慢
SOLVE_LOCK = threading.Lock()

# 页面注册表：命令 -> (目录, 文件, 说明)
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(WEB))

from request_schema import RequestError, parse_custom  # noqa: E402

# 允许的求解模式；未知 mode 直接 400，不静默落回 custom
MODES = {"custom"}


def free_port(start=8000, end=8120):
    for p in range(start, end):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            if s.connect_ex(("127.0.0.1", p)) != 0:
                return p
    return None


def has_ortools():
    try:
        import ortools  # noqa: F401
        return True
    except ImportError:
        return False


def solve_custom(p):
    """把用户提交的真实数据转成 Instance，跑注册表内的全部算法，返回统一结果。

    输入先过 request_schema.parse_custom：缺 confirmed / source、类型不对、
    规模超限都在这里变成 400，不进求解器。
    """
    if not has_ortools():
        raise RuntimeError(
            "当前 Python 没有 ortools，无法求解自定义数据。"
            "请用 Python 3.10–3.12 的虚拟环境（ortools 不支持 3.13）："
            "pip install ortools")
    from safeslack.core import Donation, Instance, Receiver, Vehicle
    from build_dashboard import build_entry

    data = parse_custom(p)
    base = tuple(data["base"])
    coords = {"BASE": base}

    donations = []
    for i, d in enumerate(data["donations"]):
        loc = f"P{i}"
        coords[loc] = tuple(d["xy"])
        donations.append(Donation(
            id=d["id"], qty=d["qty"], loc=loc,
            avail_from=d["avail_from"], deadline=d["deadline"],
            source=d["source"], confirmed=d["confirmed"],
            priority_class=d["priority"],
            food=d["food"],
        ))

    receivers = []
    for i, r in enumerate(data["receivers"]):
        loc = f"Q{i}"
        coords[loc] = tuple(r["xy"])
        receivers.append(Receiver(
            id=r["id"], loc=loc,
            demand=r["demand"], cap=r["cap"], accepts=tuple(r["accepts"]),
            start=r["start"], end=r["end"],
        ))

    vehicles = []
    for v in data["vehicles"]:
        vehicles.append(Vehicle(
            id=v["id"], cap=v["cap"], base="BASE", start=v["start"], end=v["end"],
        ))

    I = Instance(donations=donations, receivers=receivers, vehicles=vehicles, coords=coords)
    return build_entry(I, data["name"], tl=data["tl"])


class Handler(http.server.SimpleHTTPRequestHandler):
    directory = str(WEB)

    def __init__(self, *a, **kw):
        super().__init__(*a, directory=self.directory, **kw)

    def _json(self, code, obj):
        data = json.dumps(obj, ensure_ascii=False).encode("utf8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _get_dashboard(self, head=False):
        if self.path.split("?", 1)[0] not in ("/", "/dashboard.html"):
            self.send_error(404)
            return
        self.path = "/dashboard.html"
        super().do_HEAD() if head else super().do_GET()

    def do_GET(self):
        self._get_dashboard()

    def do_HEAD(self):
        self._get_dashboard(head=True)

    def do_POST(self):
        if self.path.rstrip("/") != "/solve":
            self.send_error(404)
            return
        try:
            n = int(self.headers.get("Content-Length", 0))
        except (TypeError, ValueError):
            self._json(400, {"ok": False, "error": "Content-Length 非法"})
            return
        if n <= 0:
            self._json(400, {"ok": False, "error": "请求体不能为空"})
            return
        if n > MAX_BODY:
            self._json(413, {"ok": False,
                             "error": f"请求体过大（{n} 字节，上限 {MAX_BODY}）"})
            return
        try:
            payload = json.loads(self.rfile.read(n).decode("utf8"))
        except Exception as e:
            self._json(400, {"ok": False, "error": f"请求体不是合法 JSON：{e}"})
            return
        if not isinstance(payload, dict):
            # 数组/字符串/数字在 .get() 处会变成 500，这里先拦掉
            self._json(400, {"ok": False, "field": None,
                             "error": "请求体必须是 JSON 对象（{...}），不能是数组或标量"})
            return

        # 输入问题 -> 400；环境问题 -> 503；并发占用 -> 429；其余 -> 500
        # SOLVE_LOCK 不等待：排队会让前端 90 秒超时后仍占着求解线程，明确拒绝更好
        if not SOLVE_LOCK.acquire(blocking=False):
            self._json(429, {"ok": False,
                             "error": "已有求解在进行，请等待其完成后再提交（同一时刻只跑一个实例）"})
            return
        try:
            mode = payload.get("mode", "custom")
            if mode not in MODES:
                raise RequestError(f"mode 只能是 {' / '.join(sorted(MODES))}，收到 {mode!r}", "mode")
            result = {"ok": True, "mode": mode, "scenario": solve_custom(payload)}
            self._json(200, result)
        except RequestError as e:
            self._json(400, {"ok": False, "error": str(e), "field": e.field})
        except (ValueError, KeyError, TypeError) as e:
            self._json(400, {"ok": False, "error": f"{type(e).__name__}: {e}"})
        except RuntimeError as e:
            self._json(503, {"ok": False, "error": str(e)})
        except Exception:
            logging.exception("求解失败")
            self._json(500, {"ok": False, "error": "服务端求解失败，详见终端日志"})
        finally:
            SOLVE_LOCK.release()

    def log_message(self, *a):
        pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("page", nargs="?", choices=["dashboard"], default="dashboard")
    parser.add_argument("--port", type=int, help="Override the local HTTP port")
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--rebuild", action="store_true", help="Re-run the seeded benchmarks before launch")
    opts = parser.parse_args()
    if not has_ortools():
        parser.error("Install the runtime dependency: python -m pip install -r requirements.txt")
    if opts.rebuild or not (WEB / "dashboard.html").exists():
        subprocess.run([sys.executable, str(WEB / "build_dashboard.py")], cwd=HERE, check=True)

    port = opts.port if opts.port is not None else free_port()
    if port is None or not 0 < port < 65536:
        parser.error("Choose a valid --port")
    url = f"http://127.0.0.1:{port}/dashboard.html"
    with http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler) as httpd:
        print("SafeSlack2 · synthetic dispatch demo", flush=True)
        print(url, flush=True)
        if not opts.no_browser:
            threading.Timer(0.6, lambda: webbrowser.open(url)).start()
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            print("Stopped.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
