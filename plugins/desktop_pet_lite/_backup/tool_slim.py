# -*- coding: utf-8 -*-
"""tool.py —— desktop_pet_lite 的智能体工具入口（宿主进程内，零 GUI）

调用签名由 tool.yaml 决定：run(action="show", model_path="...", ...)

架构：本文件只做「路由 + 进程管理」，真正的窗口/GL 在 pet_worker.py 子进程里。
这样宿主进程永远不碰 Qt/OpenGL，插件卸载后内存能整块还回去。
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

_PLUGIN_DIR = Path(__file__).resolve().parent
_DEFAULT_MODEL = _PLUGIN_DIR / "assets" / "符玄" / "符玄.model3.json"
_OLD_PLUGIN_DIR = Path(r"E:\appdata\AgentCluster\plugins\desktop_pet")

MIN_SCALE, MAX_SCALE = 0.3, 5.0
MAX_MODELS = 6

_lock = threading.RLock()
_worker = {"proc": None, "port": 0, "token": "", "pid": 0, "py": ""}
_py_cache: dict = {"exe": ""}


# ---------------- 子进程 ----------------
def _python_candidates() -> list[str]:
    out = [sys.executable, r"F:\anaconda3\python.exe", "python"]
    return [p for p in out if p]


def _worker_python() -> str:
    if _py_cache["exe"] and Path(_py_cache["exe"]).exists():
        return _py_cache["exe"]
    for exe in _python_candidates():
        try:
            r = subprocess.run([exe, "-c", "import PyQt5, sys; print(sys.version_info[0])"],
                               capture_output=True, text=True, timeout=25,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            if r.returncode == 0:
                _py_cache["exe"] = exe
                return exe
        except Exception:
            continue
    raise RuntimeError("没有找到带 PyQt5 的 Python，请先在「能力管理 → 依赖安装」装 PyQt5")


def _worker_alive() -> bool:
    p = _worker.get("proc")
    return bool(p and p.poll() is None and _worker.get("port"))


def _spawn_worker() -> dict:
    py = _worker_python()
    log = str(_PLUGIN_DIR / "_worker.log")
    proc = subprocess.Popen(
        [py, str(_PLUGIN_DIR / "pet_worker.py"), "--log", log],
        cwd=str(_PLUGIN_DIR), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace",
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    box: dict = {}

    def _reader():
        try:
            while True:
                line = proc.stdout.readline()
                if not line:
                    break
                line = line.strip()
                if line.startswith("{"):
                    try:
                        ev = json.loads(line)
                    except Exception:
                        continue
                    if ev.get("event") == "ready":
                        box.update(ev)
                        break
                # 其余（SDK banner 等）忽略
        finally:
            pass

    t = threading.Thread(target=_reader, daemon=True)
    t.start()
    t.join(30)
    if not box.get("port"):
        try:
            proc.kill()
        except Exception:
            pass
        raise RuntimeError("桌宠渲染进程启动失败，详见 %s" % log)
    _worker.update({"proc": proc, "port": box["port"], "token": box["token"],
                    "pid": box.get("pid", proc.pid), "py": py})
    return _worker


def _call(action: str, args: dict = None, timeout: float = 30.0) -> dict:
    """向渲染进程下发一条命令。"""
    args = args or {}
    if not _worker_alive():
        _spawn_worker()
    payload = {"token": _worker["token"], "id": int(time.time() * 1000) % 10 ** 9,
               "action": action, "args": args}
    try:
        with socket.create_connection(("127.0.0.1", _worker["port"]), timeout=8) as s:
            s.settimeout(timeout)
            s.sendall((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
            data = s.recv(1 << 22)
        if not data:
            raise RuntimeError("渲染进程无响应")
        res = json.loads(data.decode("utf-8").splitlines()[0])
        if res.get("error"):
            return {"ok": False, "error": res["error"]}
        return res.get("result") or {}
    except Exception as e:
        # 进程可能已崩：清掉句柄，下次 show 会重开
        _worker.update({"proc": None, "port": 0, "token": "", "pid": 0})
        return {"ok": False, "error": "与渲染进程通讯失败：%s" % e}


# ---------------- 模型解析 ----------------
def _ui_config_path() -> Path:
    return _PLUGIN_DIR / "_pet_ui.json"


def _load_ui() -> dict:
    cfg = {}
    for p in (_ui_config_path(), _OLD_PLUGIN_DIR / "_pet_ui.json"):
        try:
            if p.is_file():
                cfg = json.loads(p.read_text(encoding="utf-8"))
                break
        except Exception:
            continue
    if not _ui_config_path().is_file():
        try:
            _ui_config_path().write_text(json.dumps(cfg, ensure_ascii=False, indent=2),
                                         encoding="utf-8")
        except Exception:
            pass
    return cfg


def _model_root() -> Path:
    root = str(_load_ui().get("model_root") or "")
    p = Path(root) if root else _PLUGIN_DIR / "assets"
    return p if p.exists() else _PLUGIN_DIR / "assets"


def _scan_models(root: Path | None = None) -> list[dict]:
    root = root or _model_root()
    out = []
    try:
        for d in sorted(root.iterdir()):
            if not d.is_dir():
                continue
            cands = sorted(d.glob("*.model3.json")) + sorted(d.glob("*.model.json"))
            if cands:
                out.append({"name": d.name, "path": str(cands[0].resolve())})
    except Exception:
        pass
    return out


def _resolve_model(name: str) -> str:
    name = (name or "").strip()
    if not name:
        return str(_DEFAULT_MODEL)
    p = Path(name)
    if p.exists():
        if p.is_dir():
            cands = sorted(p.glob("*.model3.json")) + sorted(p.glob("*.model.json"))
            return str(cands[0].resolve()) if cands else str(p)
        return str(p.resolve())
    for m in _scan_models():
        if name in (m["name"], Path(m["path"]).name, Path(m["path"]).parent.name):
            return m["path"]
    return str(_DEFAULT_MODEL)


# ---------------- 出口 --------------
def _prune_empty(o):
    if isinstance(o, dict):
        out = {}
        for k, v in o.items():
            if v is None:
                continue
            if isinstance(v, str) and not v.strip():
                continue
            if isinstance(v, (list, tuple, dict)) and len(v) == 0:
                continue
            out[k] = _prune_empty(v)
        return out
    if isinstance(o, list):
        return [_prune_empty(x) for x in o]
    return o


def _finish(res: dict) -> dict:
    res = dict(res or {})
    res.pop("action", None)
    if "error" in res:
        res.setdefault("ok", False)
    return _prune_empty(res)


# ---------------- 各 action --------------
_WINDOWLESS = {"preflight", "list_models", "close_all", "tts_setup", "tts_config", "tts_status"}


def preflight() -> dict:
    problems, checks = [], {}
    try:
        checks["python"] = _worker_python()
    except Exception as e:
        problems.append(str(e))
    vend = _PLUGIN_DIR / "vendor" / "live2d"
    checks["live2d_vendor"] = vend.is_dir()
    if not vend.is_dir():
        problems.append("vendor/live2d 缺失（Cubism 绑定未随插件分发）")
    checks["default_model"] = _DEFAULT_MODEL.is_file()
    if not checks["default_model"]:
        problems.append("自带模型缺失：%s" % _DEFAULT_MODEL)
    try:
        from PyQt5.QtCore import QT_VERSION_STR  # noqa: F401
        checks["pyqt5"] = True
    except Exception:
        checks["pyqt5"] = False
    return {"ok": not problems, "checks": checks, "problems": problems,
            "hint": "" if not problems else "缺依赖时在「能力管理 → 依赖安装」补齐 PyQt5"}


def run(**kwargs) -> dict:
    action = str(kwargs.get("action") or "show").strip()
    pf = preflight() if action not in {"list_models", "preflight", "tts_status"} else {"ok": True}
    if not pf["ok"]:
        return _finish({"ok": False, "stage": "preflight", "error": pf["problems"][0],
                        "problems": pf["problems"], "hint": pf["hint"]})

    if action == "preflight":
        return _finish(preflight())

    if action == "list_models":
        ms = _scan_models()
        return _finish({"ok": True, "models": [m["name"] for m in ms],
                        "model_root": str(_model_root()), "count": len(ms)})

    with _lock:
        try:
            # 没进程时，这些「关掉/查询」类动作不该为了它们拉起一个 60MB 的渲染进程
            if not _worker_alive() and action in {
                    "hide", "toggle", "list_open_models", "close", "close_all",
                    "stop_animation", "stop_stream", "stop_speak", "tts_status",
                    "tts_unload"}:
                return _finish({"ok": True, "count": 0, "visible": False})

            if action == "show":
                args = {"model_path": _resolve_model(kwargs.get("model_path") or ""),
                        "x": kwargs.get("x"), "y": kwargs.get("y"),
                        "scale": kwargs.get("scale"), "fps": kwargs.get("fps")}
                args = {k: v for k, v in args.items() if v is not None}
                if not (0.3 <= float(args.get("scale") or 1.0) <= 5.0):
                    return _finish({"ok": False, "error": "scale 需在 0.3~5.0"})
                res = _call("show", args, timeout=300)
                res.setdefault("x", 0.5)
                return _finish(res)

            if action == "switch":
                new = _resolve_model(kwargs.get("model_path") or "")
                old = kwargs.get("from_model_path") or kwargs.get("old_model_path")
                args = {"model_path": new}
                if old:
                    args["from_model_path"] = _resolve_model(old)
                return _finish(_call("switch", args, timeout=300))

            if action == "close_all":
                if not _worker_alive():
                    return _finish({"ok": True, "count": 0, "closed": 0})
                return _finish(_call("close_all"))

            if action == "list_open_models":
                if not _worker_alive():
                    return _finish({"ok": True, "count": 0, "models": [], "max": MAX_MODELS})
                return _finish(_call("list_open_models"))

            if action == "close" and not kwargs.get("model_path"):
                if not _worker_alive():
                    return _finish({"ok": True, "count": 0})
                return _finish(_call("close_all"))

            args = {}
            for k in ("x", "y", "dx", "dy", "dscale", "offset", "limit", "query",
                      "expression", "expression_index", "smooth_ms", "motion_name",
                      "animation", "priority", "loop", "mute", "sound", "stream_data",
                      "values_only", "eof", "text", "voice", "backend", "api_key",
                      "style", "dialect", "sing", "detail", "speed", "bgm",
                      "bgm_volume", "bgm_duck", "subtitle", "lip_sync", "mode",
                      "wait", "wait_others", "blocking"):
                if kwargs.get(k) is not None:
                    args[k] = kwargs[k]
            if kwargs.get("scale") is not None:
                args["scale"] = kwargs["scale"]
            if kwargs.get("params") is not None:
                args["params"] = kwargs["params"]
            if kwargs.get("model_path"):
                args["model_path"] = _resolve_model(kwargs["model_path"])
            return _finish(_call(action, args))

        except Exception as e:
            import traceback
            return _finish({"ok": False, "error": str(e), "traceback": traceback.format_exc()})


def _kill_worker():
    p = _worker.get("proc")
    if p and p.poll() is None:
        try:
            p.terminate()
            p.wait(5)
        except Exception:
            try:
                p.kill()
            except Exception:
                pass


import atexit
atexit.register(_kill_worker)
