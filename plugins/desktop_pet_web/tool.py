"""desktop_pet_web — Electron + three.js 的 VRM 桌宠（AgentCluster 插件宿主层）

三件事：
  1) 拉起 / 收起桌宠进程（启动命令见 launch_command()）
  2) 维护到桌宠 TCP 桥（JSON-lines，见 main.js 的 attachSocket）的连接
  3) 把 action 翻译成桌宠协议命令

桌宠本体和本文件同目录（main.js / renderer / node_modules），端口默认读 config.json，
也可用 PET_WS_PORT / PET_TCP_PORT 覆盖；端口被别人占着时自动让到空闲端口，
不会顶掉用户自己开着的桌宠。
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path

_PLUGIN_DIR = Path(__file__).resolve().parent
_APP_DIR = _PLUGIN_DIR
_MAIN_JS = _APP_DIR / "main.js"
_ELECTRON = _APP_DIR / "node_modules" / "electron" / "dist" / "electron.exe"
_CONFIG = _APP_DIR / "config.json"


def _user_root() -> Path:
    """用户数据根目录，与 main.js 同一套规则：环境变量 > config.json.userRoot > 默认。"""
    env = os.environ.get("PET_USER_ROOT")
    cfg = {}
    try:
        cfg = json.loads(_CONFIG.read_text("utf-8"))
    except Exception:
        pass
    return Path(env or cfg.get("userRoot") or r"E:\appdata\desktop_pet_web")


_USER_ROOT = _user_root()
try:
    _USER_ROOT.mkdir(parents=True, exist_ok=True)
except Exception:
    pass
_SETTINGS = _USER_ROOT / "settings.json"
_PET_LOG = _USER_ROOT / "pet.log"
_RUNTIME = _APP_DIR / "_runtime.json"     # 进程状态，跟着插件目录走
_LOG = _APP_DIR / "_plugin.log"

_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
_NEW_GROUP = 0x00000200 if os.name == "nt" else 0

_DEFAULT_WS = 8765
_DEFAULT_TCP = 8766

_lock = threading.RLock()
_client = None          # _Client
_client_port = None


# ------------------------------------------------------------------
# 小工具
# ------------------------------------------------------------------
def _log(msg: str) -> None:
    try:
        with open(_LOG, "a", encoding="utf-8") as f:
            f.write("[%s] %s\n" % (time.strftime("%H:%M:%S"), msg))
    except Exception:
        pass


def _tail(path: Path, limit: int = 800) -> str:
    try:
        data = path.read_text("utf-8", errors="replace")
        return data[-limit:].strip()
    except Exception:
        return ""


def _read_json(path: Path, default=None):
    try:
        return json.loads(path.read_text("utf-8"))
    except Exception:
        return {} if default is None else default


def _write_json(path: Path, data) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _cfg() -> dict:
    cfg = {"wsPort": _DEFAULT_WS, "tcpPort": _DEFAULT_TCP, "model": "", "width": 900, "height": 820}
    cfg.update(_read_json(_CONFIG, {}))
    try:
        if os.environ.get("PET_WS_PORT"):
            cfg["wsPort"] = int(os.environ["PET_WS_PORT"])
        if os.environ.get("PET_TCP_PORT"):
            cfg["tcpPort"] = int(os.environ["PET_TCP_PORT"])
    except ValueError:
        pass
    return cfg


def _as_json(value):
    """LLM 有时把数组/对象写成 JSON 字符串，统一成真对象。"""
    if isinstance(value, (dict, list)) or value is None:
        return value
    if isinstance(value, str):
        s = value.strip()
        if s[:1] in "[{" or s[:1] in "\"0123456789-tfn":
            try:
                return json.loads(s)
            except Exception:
                return value
    return value


def _drop_none(d: dict) -> dict:
    return {k: v for k, v in d.items() if v is not None}


def _compact(res: dict) -> dict:
    if not isinstance(res, dict):
        return {"ok": True, "result": res}
    out = {}
    for k, v in res.items():
        if v is None or v == "" or v == [] or v == {}:
            continue
        out[k] = v
    return out


# ------------------------------------------------------------------
# TCP 桥客户端
# ------------------------------------------------------------------
class _Client:
    def __init__(self, port: int):
        self.port = int(port)
        self._sock: socket.socket | None = None
        self._buf = b""
        self._seq = 0
        self._lk = threading.RLock()

    def close(self) -> None:
        with self._lk:
            try:
                if self._sock is not None:
                    self._sock.close()
            except Exception:
                pass
            self._sock = None
            self._buf = b""

    def _ensure(self, timeout: float) -> None:
        if self._sock is not None:
            return
        s = socket.create_connection(("127.0.0.1", self.port), timeout)
        s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self._sock = s
        self._buf = b""

    def _readline(self, deadline: float) -> bytes:
        assert self._sock is not None
        while b"\n" not in self._buf:
            remain = deadline - time.monotonic()
            if remain <= 0:
                raise TimeoutError("桌宠应答超时")
            self._sock.settimeout(min(remain, 5.0))
            try:
                chunk = self._sock.recv(65536)
            except socket.timeout:
                # 5s 只是「一次 recv 的窗口」，不是总预算：桌宠在跑长命令（MPL 播放、
                # 模型加载）时会静默十几秒，这里继续等到 deadline，别当成连不上。
                continue
            if not chunk:
                raise ConnectionError("桌宠关掉了连接")
            self._buf += chunk
        line, _, self._buf = self._buf.partition(b"\n")
        return line

    def call(self, cmd: str, timeout: float = 25.0, **payload):
        with self._lk:
            self._seq += 1
            msg = {"id": self._seq, "cmd": cmd}
            msg.update(_drop_none(payload))
            raw = (json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8")
            deadline = time.monotonic() + timeout
            try:
                self._ensure(min(timeout, 3.0))
                self._sock.sendall(raw)  # type: ignore[union-attr]
                line = self._readline(deadline)
            except Exception:
                self.close()
                raise
            try:
                return json.loads(line.decode("utf-8", errors="replace"))
            except Exception:
                return {"ok": False, "error": "非 JSON 应答: " + line[:200].decode("utf-8", "replace")}


def _port_open(port: int, timeout: float = 0.4) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout):
            return True
    except Exception:
        return False


def _free_port(taken=()) -> int:
    for _ in range(64):
        s = socket.socket()
        try:
            s.bind(("127.0.0.1", 0))
            p = s.getsockname()[1]
        finally:
            s.close()
        if p not in taken and not _port_open(p):
            return p
    return 0


def _ping(port: int, timeout: float = 1.2) -> dict | None:
    c = _Client(port)
    try:
        r = c.call("ping", timeout=timeout)
        return r if isinstance(r, dict) else None
    except Exception:
        return None
    finally:
        c.close()


def _client_for(port: int) -> _Client:
    global _client, _client_port
    with _lock:
        if _client is None or _client_port != int(port):
            if _client is not None:
                _client.close()
            _client = _Client(port)
            _client_port = int(port)
        return _client


def _call(cmd: str, timeout: float = 25.0, **payload) -> dict:
    rt = _load_runtime()
    port = rt.get("tcp_port") or _cfg().get("tcpPort") or _DEFAULT_TCP
    try:
        return _client_for(int(port)).call(cmd, timeout=timeout, **payload)
    except (TimeoutError, socket.timeout) as e:
        return {"ok": False, "error": "桌宠在跑但应答超时（tcp %s）：%s。命令可能仍在执行，先调 status 看状态，别急着重 launch。" % (port, e)}
    except Exception as e:
        return {"ok": False, "error": "连不上桌宠（tcp %s）：%s。先调 launch。" % (port, e)}


# ------------------------------------------------------------------
# 进程
# ------------------------------------------------------------------
def _load_runtime() -> dict:
    rt = _read_json(_RUNTIME, {})
    return rt if isinstance(rt, dict) else {}


def _save_runtime(rt: dict) -> None:
    try:
        _write_json(_RUNTIME, rt)
    except Exception as e:
        _log("runtime 写入失败: %s" % e)


def _pid_alive(pid) -> bool:
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            r = subprocess.run(
                ["tasklist", "/FI", "PID eq %d" % pid, "/NH"],
                capture_output=True, text=True, timeout=8,
                creationflags=_NO_WINDOW,
            )
            return str(pid) in (r.stdout or "")
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _kill_tree(pid: int) -> None:
    if not pid:
        return
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(int(pid))],
                           capture_output=True, timeout=15, creationflags=_NO_WINDOW)
        else:
            os.kill(int(pid), 9)
    except Exception as e:
        _log("kill %s 失败: %s" % (pid, e))


def launch_command(ws_port=None, tcp_port=None) -> str:
    """给用户看的启动命令（可直接粘到 cmd 里跑）。"""
    cfg = _cfg()
    exe = str(_ELECTRON)
    return 'cd /d "%s" && set "PET_WS_PORT=%s" && set "PET_TCP_PORT=%s" && "%s" . --no-sandbox' % (
        _APP_DIR, ws_port or cfg.get("wsPort"), tcp_port or cfg.get("tcpPort"), exe)


def preflight(force: bool = False) -> dict:
    problems = []
    if not _MAIN_JS.exists():
        problems.append("缺 main.js：%s" % _MAIN_JS)
    if not (_APP_DIR / "renderer" / "index.html").exists():
        problems.append("缺 renderer/index.html")
    if not _ELECTRON.exists():
        problems.append("缺 Electron 运行时：%s（node_modules 没拷全，或在插件目录跑 npm install）" % _ELECTRON)
    return {
        "ok": not problems,
        "app_dir": str(_APP_DIR),
        "electron": str(_ELECTRON),
        "electron_ready": _ELECTRON.exists(),
        "node_modules": (_APP_DIR / "node_modules").exists(),
        "problems": problems,
        "hint": "在「能力管理」里给插件点一次依赖安装，或手动把项目里的 node_modules 拷过来" if problems else "",
    }


def _live_instance() -> dict | None:
    """本地有没有能应答的桌宠：优先本插件拉起的，其次用户自己开着的。"""
    rt = _load_runtime()
    pid = rt.get("pid")
    port = rt.get("tcp_port")
    if pid and port and _pid_alive(pid) and _ping(int(port)):
        return rt
    return _adopted()


def _start(force: bool = False, ws_port=None, tcp_port=None) -> dict:
    pf = preflight()
    if not pf["ok"]:
        return {"ok": False, "stage": "preflight", "error": "；".join(pf["problems"]), "hint": pf["hint"]}

    existing = _live_instance()
    if existing and not force:
        info = _safe_info(existing.get("tcp_port"))
        return _compact({
            "ok": True,
            "running": True,
            "already": True,
            "adopted": existing.get("adopted") or None,
            "pid": existing.get("pid"),
            "ws_port": existing.get("ws_port"),
            "tcp_port": existing.get("tcp_port"),
            "started_at": existing.get("started_at"),
            "model": info.get("model"),
            "ready": info.get("ready"),
            "hint": "已在运行，要用新参数重开请传 force=true",
        })
    if existing and force:
        stop()

    cfg = _cfg()
    ws = int(ws_port or cfg.get("wsPort") or _DEFAULT_WS)
    tcp = int(tcp_port or cfg.get("tcpPort") or _DEFAULT_TCP)
    moved = False
    if _port_open(ws) or _port_open(tcp):
        # 端口被别的实例（可能正是用户自己开的那个）占着 → 让开
        ws = _free_port({tcp}) or ws
        tcp = _free_port({ws}) or tcp
        moved = True

    env = os.environ.copy()
    env["PET_WS_PORT"] = str(ws)
    env["PET_TCP_PORT"] = str(tcp)
    env.setdefault("ELECTRON_ENABLE_LOGGING", "0")

    logf = open(_PET_LOG, "ab")
    try:
        proc = subprocess.Popen(
            [str(_ELECTRON), ".", "--no-sandbox"],
            cwd=str(_APP_DIR), env=env, stdin=subprocess.DEVNULL,
            stdout=logf, stderr=subprocess.STDOUT,
            creationflags=_NO_WINDOW | _NEW_GROUP,
        )
    except Exception as e:
        logf.close()
        return {"ok": False, "stage": "spawn", "error": "启动 Electron 失败：%s" % e}
    finally:
        try:
            logf.close()
        except Exception:
            pass

    rt = {"pid": proc.pid, "ws_port": ws, "tcp_port": tcp,
          "started_at": time.strftime("%Y-%m-%d %H:%M:%S"), "app_dir": str(_APP_DIR)}
    _save_runtime(rt)
    _log("spawn pid=%s ws=%s tcp=%s moved=%s" % (proc.pid, ws, tcp, moved))

    deadline = time.monotonic() + 45.0
    ready = None
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            _save_runtime({})
            return {
                "ok": False, "stage": "boot", "pid": proc.pid,
                "error": "桌宠启动后立即退出（exit=%s）" % proc.returncode,
                "log": _tail(_PET_LOG),
            }
        if _ping(tcp, timeout=0.8):
            ready = True
            break
        time.sleep(0.35)

    if not ready:
        return {
            "ok": False, "stage": "boot", "pid": proc.pid, "tcp_port": tcp,
            "error": "45s 内控制桥没起来（窗口可能卡在模型加载）",
            "log": _tail(_PET_LOG),
            "command": launch_command(ws, tcp),
        }

    info = _safe_info(tcp)
    return _compact({
        "ok": True,
        "running": True,
        "started": True,
        "pid": proc.pid,
        "ws_port": ws,
        "tcp_port": tcp,
        "moved_port": moved or None,
        "model": info.get("model"),
        "bones": info.get("bones"),
        "ready": info.get("ready"),
        "command": launch_command(ws, tcp),
    })


def _safe_info(tcp_port=None) -> dict:
    try:
        port = int(tcp_port or (_load_runtime().get("tcp_port")) or _cfg().get("tcpPort") or _DEFAULT_TCP)
    except Exception:
        return {}
    c = _Client(port)
    try:
        r = c.call("sys.info", timeout=8)
        res = r.get("result") if isinstance(r, dict) else None
        return res if isinstance(res, dict) else {}
    except Exception:
        return {}
    finally:
        c.close()


def _sniff(port: int) -> dict | None:
    """端口上应声的是不是本插件这类桌宠（有 actions / metaVersion 字段）。"""
    if not port or not _port_open(int(port)):
        return None
    info = _safe_info(port)
    if info and ("actions" in info or "metaVersion" in info or "ready" in info):
        return info
    return None


def _adopted() -> dict | None:
    """用户自己开着（不是本插件拉起）的桌宠：端口在、也确实应答，就登记成外部实例。"""
    cfg = _cfg()
    port = cfg.get("tcpPort") or _DEFAULT_TCP
    if _sniff(int(port)) is None:
        return None
    return {"pid": None, "ws_port": cfg.get("wsPort"), "tcp_port": int(port), "adopted": True}


def stop() -> dict:
    global _client
    rt = _load_runtime()
    inst = _live_instance() or rt
    pid = rt.get("pid")
    port = inst.get("tcp_port") or rt.get("tcp_port")
    graceful = False
    if port and _ping(int(port), timeout=1.5):
        c = _Client(int(port))
        try:
            c.call("sys.shutdown", timeout=5)
            graceful = True
        except Exception:
            pass
        finally:
            c.close()
    if _client is not None:
        _client.close()
        _client = None
    if pid:
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline and _pid_alive(pid):
            time.sleep(0.25)
        if _pid_alive(pid):
            _kill_tree(int(pid))
            time.sleep(0.4)
    _save_runtime({})
    return _compact({
        "ok": True,
        "stopped": True,
        "was_running": bool(pid or port),
        "graceful": graceful or None,
        "pid": pid,
    })


def status() -> dict:
    rt = _load_runtime()
    inst = _live_instance()
    if not inst:
        return _compact({
            "ok": True,
            "running": False,
            "command": launch_command(),
        })
    port = inst.get("tcp_port")
    info = _safe_info(port)
    return _compact({
        "ok": True,
        "running": True,
        "adopted": inst.get("adopted") or None,
        "pid": inst.get("pid"),
        "ws_port": inst.get("ws_port"),
        "tcp_port": port,
        "started_at": inst.get("started_at"),
        "model": info.get("model"),
        "ready": info.get("ready"),
        "bones": info.get("bones"),
        "streaming": info.get("streaming"),
        "command": launch_command(inst.get("ws_port"), port),
    })


# ------------------------------------------------------------------
# 模型 / 设置
# ------------------------------------------------------------------
def _settings() -> dict:
    cfg = _cfg()
    base = {
        "scale": cfg.get("scale", 1),
        "idleInterval": 12,
        "transitionMs": 400,
        "fpsLimit": 60,
        "alwaysOnTop": cfg.get("alwaysOnTop", True),
        "followMouse": True,
        "walk": True,
        "model": cfg.get("model", ""),
        "modelDir": cfg.get("modelDir", ""),
        "animDir": cfg.get("animDir", ""),
        "vrmaDir": cfg.get("vrmaDir", ""),
    }
    base.update(_read_json(_SETTINGS, {}))
    return base


def _switch_model(path: str) -> dict:
    p = str(path or "").strip().strip('"\'“”')
    if not p:
        return {"ok": False, "error": "model 路径为空"}
    if not p.lower().endswith(".vrm"):
        return {"ok": False, "error": "只吃 .vrm 文件：%s" % p}
    if not Path(p).exists():
        return {"ok": False, "error": "模型不存在：%s" % p}
    s = _settings()
    s["model"] = p
    s["modelDir"] = str(Path(p).parent)
    try:
        _write_json(_SETTINGS, s)
    except Exception as e:
        return {"ok": False, "error": "写 settings.json 失败：%s" % e}
    was = bool(_live_instance())
    if was:
        stop()
        r = _start()
        return _compact({"ok": r.get("ok", False), "model": p, "restarted": True,
                         "pid": r.get("pid"), "error": r.get("error"), "log": r.get("log")})
    return {"ok": True, "model": p, "restarted": False, "hint": "已记到 settings.json，下次 launch 生效"}


# ------------------------------------------------------------------
# action 派发
# ------------------------------------------------------------------
def _dispatch(action: str, kw: dict) -> dict:
    timeout = float(kw.get("timeout") or 25)

    if action == "preflight":
        return preflight()
    if action == "launch":
        force = bool(kw.get("force") or kw.get("restart"))
        return _start(force=force)
    if action == "restart":
        return _start(force=True)
    if action == "stop":
        return stop()
    if action == "status":
        return status()

    if action == "info":
        return _call("sys.info", timeout=timeout)
    if action == "state":
        return _call("state.get", timeout=timeout)
    if action == "bone_list":
        return _call("bone.list", timeout=timeout)
    if action == "bone_sample":
        return _call("bone.sample", timeout=timeout, name=kw.get("name"))
    if action == "region_list":
        return _call("region.list", timeout=timeout)

    if action == "say":
        text = kw.get("text") or kw.get("name")
        if not text:
            return {"ok": False, "error": "say 需要 text"}
        return _call("say", timeout=timeout, text=text,
                     duration_ms=int(kw.get("duration_ms") or 3200))

    if action == "action_list":
        return _call("action.list", timeout=timeout)
    if action == "action_play":
        name = kw.get("action_name") or kw.get("name")
        if not name:
            return {"ok": False, "error": "action_play 需要 action_name"}
        return _call("action.play", timeout=timeout, name=name)

    if action == "expression_list":
        return _call("expression.list", timeout=timeout)
    if action == "expression_set":
        name = kw.get("expression") or kw.get("name")
        if not name:
            return {"ok": False, "error": "expression_set 需要 expression"}
        return _call("expression.set", timeout=timeout, name=name,
                     weight=float(kw.get("weight") if kw.get("weight") is not None else 1.0))

    if action == "stream_start":
        sd = _as_json(kw.get("stream_data"))
        if not isinstance(sd, dict):
            params = _as_json(kw.get("params"))
            values = _as_json(kw.get("values"))
            if not params or not values:
                return {"ok": False, "error": "stream_start 需要 stream_data 或 params+values"}
            sd = {"params": params, "values": values}
        sd.setdefault("interval", int(kw.get("interval") or 40))
        if kw.get("format") is not None:
            sd.setdefault("format", str(kw.get("format")))
        if kw.get("repeat") is not None:
            sd["repeat"] = bool(kw.get("repeat"))
        if kw.get("fade_ms") is not None:
            sd["fade_ms"] = int(kw.get("fade_ms"))
        # quat 格式：params 是骨名，每骨 4 个分量；euler（默认）每骨 3 个欧拉角
        per_bone = 4 if str(sd.get("format") or "") == "quat" else 3
        n = len(sd.get("params") or []) * per_bone
        for i, row in enumerate(sd.get("values") or []):
            if not isinstance(row, list) or len(row) != n:
                return {"ok": False, "error": "values 第 %d 行长度 %s 与每帧所需的 %d 个数（%s）不一致" %
                        (i, len(row) if isinstance(row, list) else "非数组", n,
                         "骨名×4" if per_bone == 4 else "欧拉通道×1")}
        return _call("start_stream", timeout=timeout, stream_data=sd)

    if action == "stream_append":
        values = _as_json(kw.get("values"))
        if not isinstance(values, list) or not values:
            return {"ok": False, "error": "stream_append 需要 values（二维数组）"}
        return _call("append_frames", timeout=timeout, values=values)

    if action == "stream_stop":
        return _call("stop_stream", timeout=timeout)

    if action == "touch":
        region = kw.get("region") or kw.get("name")
        if not region:
            return {"ok": False, "error": "touch 需要 region"}
        return _call("touch.sim", timeout=timeout, region=region)

    if action == "hit_probe":
        return _call("hit.probe", timeout=timeout,
                     x=float(kw.get("x") if kw.get("x") is not None else 0.5),
                     y=float(kw.get("y") if kw.get("y") is not None else 0.5))

    if action == "walk":
        payload = {"dir": -1 if kw.get("dir") is not None and float(kw.get("dir")) < 0 else 1}
        if kw.get("pixels") is not None:
            payload["pixels"] = float(kw.get("pixels"))
        if kw.get("speed") is not None:
            payload["speed"] = float(kw.get("speed"))
        return _call("walk.now", timeout=timeout, **payload)

    if action == "walk_enable":
        return _call("walk.enable", timeout=timeout,
                     on=bool(kw.get("on") if kw.get("on") is not None else True))

    if action == "life_enable":
        return _call("life.enable", timeout=timeout,
                     on=bool(kw.get("on") if kw.get("on") is not None else True))

    if action == "view_get":
        return _call("view.get", timeout=timeout)
    if action == "view_reset":
        return _call("view.reset", timeout=timeout)
    if action == "view_set":
        payload = {}
        for k in ("yaw", "pitch", "zoom"):
            if kw.get(k) is not None:
                payload[k] = float(kw.get(k))
        if not payload:
            return {"ok": False, "error": "view_set 至少给 yaw / pitch / zoom 之一"}
        return _call("view.set", timeout=timeout, **payload)

    if action == "setting_get":
        return _call("setting.get", timeout=timeout)
    if action == "setting_set":
        patch = _as_json(kw.get("settings"))
        if not isinstance(patch, dict):
            # 允许直接平铺
            patch = {k: kw[k] for k in ("scale", "idleInterval", "transitionMs", "fpsLimit",
                                        "alwaysOnTop", "followMouse", "walk") if kw.get(k) is not None}
        if not patch:
            return {"ok": False, "error": "setting_set 需要一个或几个字段"}
        return _call("setting.set", timeout=timeout, settings=patch)

    if action == "model":
        return _switch_model(kw.get("model") or kw.get("name") or "")

    if action == "anim_list":
        return _call("anim.list", timeout=timeout)
    if action == "anim_play":
        name = kw.get("name") or kw.get("action_name")
        if not name:
            return {"ok": False, "error": "anim_play 需要 name"}
        source = kw.get("source")
        return _call("anim.play", timeout=timeout, name=name,
                     source=source if source in ("bvh", "vrma", "mpl") else None)
    if action == "anim_stop":
        return _call("anim.stop", timeout=timeout)

    if action == "trace_start":
        return _call("trace.start", timeout=timeout)
    if action == "trace_get":
        return _call("trace.get", timeout=timeout, n=int(kw.get("n") or 200))

    if action == "mpl_play":
        src = kw.get("mpl")
        if src is None:
            src = kw.get("text")
        if not src or not str(src).strip():
            return {"ok": False, "error": "mpl_play 需要 mpl 字段（MPL 脚本全文）"}
        payload = {"mpl": str(src)}
        if kw.get("dry") is not None:
            payload["dry"] = bool(kw.get("dry"))
        if kw.get("save"):
            payload["save"] = str(kw.get("save"))
        # 编译在桌宠的 Node 侧做，可能比普通命令慢，给足超时
        # （mpl.play 现在「已开始播放」就回包，不再等整段动画播完，见 main.js）
        return _call("mpl.play", timeout=max(timeout, 30.0), **payload)

    if action == "raw":
        cmd = kw.get("cmd")
        if not cmd:
            return {"ok": False, "error": "raw 需要 cmd"}
        args = _as_json(kw.get("args"))
        return _call(str(cmd), timeout=timeout, **(args if isinstance(args, dict) else {}))

    return {"ok": False, "error": "未知 action: %s" % action}


def run(**kwargs):
    action = str(kwargs.get("action") or "status").strip()
    try:
        with _lock:
            return _compact(_dispatch(action, kwargs))
    except Exception as e:
        _log("run(%s) 异常: %s" % (action, traceback.format_exc()))
        return {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}


plugin_ready = preflight


if __name__ == "__main__":  # 手动调试：python tool.py launch
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    print(json.dumps(run(action=cmd), ensure_ascii=False, indent=2))