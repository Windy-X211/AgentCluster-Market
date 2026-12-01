# -*- coding: utf-8 -*-
"""pet_worker.py —— 桌宠渲染进程（GUI 线程唯一持有 Qt/GL）

父进程（tool.py，位于 AgentCluster 宿主）通过 127.0.0.1 TCP + JSON 行协议下发命令。
一个 worker 默认承载多个模型窗口（用户已确认的「单 worker 多模型」），
设 PET_ISOLATE=1 时 tool.py 会改为一个模型一个 worker。
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import queue
import socket
import socketserver
import sys
import threading
import time
import traceback
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(PLUGIN_DIR))
os.environ.setdefault("QT_ENABLE_HIGHDPI_SCALING", "0")
os.environ.setdefault("QT_AUTO_SCREEN_SCALE_FACTOR", "0")

from PyQt5.QtCore import QByteArray, QBuffer, QIODevice, QPoint, QTimer, Qt
from PyQt5.QtGui import QImage, QCursor, qAlpha
from PyQt5.QtWidgets import QApplication

import pet_render

BASE_W, BASE_H = 700, 800


class Worker:
    def __init__(self, log):
        self.log = log
        self.pets: dict[str, "object"] = {}   # model_key → PetWindow
        self.streams: dict[str, dict] = {}    # model_key → stream state
        self.tts: dict[str, "object"] = {}    # model_key → TTSService（懒建）
        self.sound_on = True
        self._sounds = []
        self.inbox: "queue.Queue" = queue.Queue()
        self.port = 0
        self.token = os.urandom(8).hex()
        self.last_active = time.time()
        self.idle_exit_s = int(os.environ.get("PET_WORKER_IDLE_EXIT") or 600)
        self.hotkeys: "object" = None
        self.hk_queue: "queue.Queue" = queue.Queue()
        self._cycle_cursor = 0
        # 钩子线程只能读这份快照（Qt 对象跨线程读会随机崩，原版也是这个做法）
        self._hk_snap = {"ts": 0.0, "items": [], "visible": False}
        self._model_cycle_at = 0.0
        self.ui_cfg: dict = self.load_ui_cfg()

    # ---------- 按模型记忆的界面开关（track / avoid / dblclick）----------
    @property
    def ui_cfg_path(self) -> Path:
        return PLUGIN_DIR / "_pet_ui.json"

    def load_ui_cfg(self) -> dict:
        try:
            data = json.loads(self.ui_cfg_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def save_ui_cfg(self, **kw):
        cfg = self.load_ui_cfg()
        cfg.update({k: v for k, v in kw.items() if v is not None})
        try:
            self.ui_cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=1),
                                        encoding="utf-8")
        except Exception as e:
            self.log("save ui cfg error: %r" % (e,))
        self.ui_cfg = cfg

    # ---------- 命令循环 ----------
    def start(self):
        self._serve()
        self._timer = QTimer()
        self._timer.timeout.connect(self._drain)
        self._timer.start(10)
        self._start_hotkeys()

    def _start_hotkeys(self):
        """Ctrl+←/→ 轮流把模型抬到最前；Ctrl+↑/↓ 切当前模型的动作。"""
        try:
            from pet_hotkeys import GlobalHotkeys
            self.hotkeys = GlobalHotkeys(self._hotkey_hit,
                                         lambda name: self.hk_queue.put(name),
                                         log=lambda lv, m: self.log("[hk] %s" % m))
            self.hotkeys.start()
        except Exception as e:
            self.log("hotkeys start error: %r" % (e,))
            self.hotkeys = None

    def _hk_refresh(self):
        """GUI 线程里把窗口可见性/几何抄成快照，给钩子线程用（150ms 一次）。

        照原版 `_cursor_on_me` 的思路：钩子线程**绝对不碰 Qt 对象**，
        isVisible/QCursor/alpha_at 全在主线程这边做完，快照里只留纯数字。
        """
        now = time.monotonic()
        if now - float(self._hk_snap.get("ts") or 0.0) < 0.15:
            return
        items = []
        try:
            for k, pet in self.pets.items():
                if not pet.isVisible():
                    continue
                g = pet.geometry()
                items.append((k, int(g.x()), int(g.y()), int(g.width()), int(g.height())))
        except Exception:
            items = []
        self._hk_snap = {"ts": now, "items": items, "visible": bool(items)}

    def _hotkey_hit(self):
        """钩子线程调用：这次按键归不归桌宠（只读快照 + Win32 光标位置）。

        原版语义：光标在窗口矩形（外扩 40px）内就算；**只有一个桌宠时一律算**，
        不要求用户先把鼠标挪到模型上。
        """
        snap = self._hk_snap or {}
        items = snap.get("items") or []
        if not items:
            return False, "no-pet"
        try:
            import ctypes
            from ctypes import wintypes as wt
            pt = wt.POINT()
            ctypes.windll.user32.GetCursorPos(ctypes.byref(pt))
            cx, cy = int(pt.x), int(pt.y)
        except Exception as exc:
            return False, "cursor-error:%r" % (exc,)
        pad = 40
        for k, x, y, w, h in items:
            if x - pad <= cx <= x + w + pad and y - pad <= cy <= y + h + pad:
                return True, "cursor-in-stage:%s" % os.path.basename(str(k))
        if len(items) <= 1:
            return True, "only-instance"
        return False, "cursor-outside(n=%d)" % len(items)

    def _handle_hotkey(self, name: str):
        """GUI 线程落地：↑/↓ 切动作，←/→ 在模型目录里换上一个/下一个模型（同原版）。"""
        pet = self._hotkey_target()
        if name in ("up", "down"):
            if pet is not None:
                pet.cycle_animation(1 if name == "up" else -1)
            return
        if self._cycle_model(1 if name == "right" else -1, pet) == "no-root":
            if pet is not None:
                pet._show_toast("先右键「选择模型目录…」再换模型", 1200)

    def _hotkey_target(self):
        """光标落在哪个桌宠上；只有一个就直接给它。"""
        items = (self._hk_snap or {}).get("items") or []
        try:
            gp = QCursor.pos()
        except Exception:
            gp = None
        if gp is not None:
            for k, x, y, w, h in items:
                if x <= gp.x() <= x + w and y <= gp.y() <= y + h:
                    return self.pets.get(k)
        if len(self.pets) == 1:
            return next(iter(self.pets.values()))
        for pet in self.pets.values():
            if pet.isVisible():
                return pet
        return None

    def _cycle_model(self, step: int, pet=None):
        """Ctrl+←/→：在 model_root 里按顺序换上一个/下一个模型，槽位（位置/缩放）不动。

        照原版 `_cycle_model`：2s 节流（换模型要重建渲染器）、目录里少于两个模型时只提示。
        """
        if pet is None:
            pet = self._hotkey_target()
        if pet is None or not pet.isVisible():
            return False
        now = time.monotonic()
        if now - float(self._model_cycle_at or 0.0) < 2.0:
            self.log("[hk] 切模型节流中（2s 内只切一次）")
            return False
        if not self.model_root():
            return "no-root"
        try:
            # 用窗口那份带缓存的清单：顺序跟右键「切换模型」里看到的完全一致
            lib = pet._list_models()
        except Exception:
            lib = self._model_lib()
        if len(lib) < 2:
            pet._show_toast("模型目录里只有一个模型", 1200)
            return False
        cur = os.path.normcase(os.path.abspath(pet.renderer.model_path))
        idx = -1
        for i, (_nm, path) in enumerate(lib):
            try:
                if os.path.normcase(os.path.abspath(path)) == cur:
                    idx = i
                    break
            except Exception:
                continue
        nxt = lib[0] if idx < 0 else lib[(idx + (1 if step > 0 else -1)) % len(lib)]
        self._model_cycle_at = now
        pet._show_toast("切换模型：%s" % nxt[0], 900)
        self.log("[hk] 切模型 → %s" % nxt[0])
        return bool(self._switch_to(pet, nxt[1], nxt[0]))

    def _cycle_window(self, step: int):
        """把下一个模型抬到最前（多模型同屏时等价于"切换当前桌宠"）。"""
        keys = [k for k, p in self.pets.items() if p.isVisible()]
        if not keys:
            return None
        self._cycle_cursor = (self._cycle_cursor + (1 if step > 0 else -1)) % len(keys)
        key = keys[self._cycle_cursor]
        pet = self.pets[key]
        pet.raise_()
        pet._show_toast("当前：%s" % pet.renderer.model_name, 800)
        return pet.renderer.model_name

    # ---------- 右键菜单里的模型目录 / 切换 / 全部关闭 ----------
    def model_root(self) -> str:
        """右键菜单设置过的模型目录（与宿主的 list_models 共用同一个 cfg 键）。"""
        root = str(self.load_ui_cfg().get("model_root") or "").strip()
        return root if root and os.path.isdir(root) else ""

    def _pick_model_root(self):
        """右键「选择模型目录…」：弹目录选择框，写回 ui cfg。"""
        from PyQt5.QtWidgets import QFileDialog
        start = self.model_root() or str(PLUGIN_DIR / "assets")
        try:
            d = QFileDialog.getExistingDirectory(None, "选择模型目录", start)
        except Exception as e:
            self.log("[menu] 选目录失败：%r" % (e,))
            return
        if not d:
            return
        self.save_ui_cfg(model_root=d)
        self.log("[menu] model_root = %s" % d)
        for pet in self.pets.values():
            pet.model_root = d
            pet._show_toast("模型目录：%s" % os.path.basename(d.rstrip("\\/")), 1000)

    def _switch_to(self, pet, path: str, name: str = ""):
        """右键「切换模型」：同一个窗口里换模型（关旧开新，位置/缩放延续）。"""
        try:
            x, y, sc = pet.x_norm, pet.y_norm, pet.scale
            old = pet.renderer.model_path
            self._close_one(old)
            res = self._exec("show", {"model_path": path, "x": x, "y": y, "scale": sc})
            self.log("[menu] 切换模型 → %s ok=%s" % (name or path, res.get("ok")))
            return bool(res.get("ok"))
        except Exception as e:
            self.log("[menu] 切换模型失败：%r" % (e,))
            return False

    def _close_all_from_window(self):
        """右键「全部关闭」：把本进程里所有模型的窗口和信息都收掉。"""
        for k in list(self.pets):
            self._close_one(k)
        self._quit_if_empty()
        return True

    def _model_lib(self) -> list:
        """右键「切换模型」用的清单：模型目录里的 *.model3.json。"""
        root = self.model_root()
        if not root:
            return []
        out = []
        try:
            for dirpath, _dirs, files in os.walk(root):
                for f in files:
                    if f.lower().endswith(".model3.json"):
                        p = os.path.join(dirpath, f)
                        out.append((os.path.basename(dirpath) or f, p))
                if len(out) > 200:
                    break
        except Exception:
            return []
        return sorted(out, key=lambda t: t[0].lower())


    def _drain(self):
        while True:
            try:
                name = self.hk_queue.get_nowait()
            except queue.Empty:
                break
            try:
                self._handle_hotkey(name)
            except Exception as e:
                self.log("hotkey handle error: %r" % (e,))
        while True:
            try:
                req, box, ev = self.inbox.get_nowait()
            except queue.Empty:
                break
            rid = req.get("id")
            self.last_active = time.time()
            try:
                res = self._exec(req.get("action") or "", req.get("args") or {})
                payload = {"id": rid, "result": res}
            except Exception as e:
                payload = {"id": rid, "error": "%s: %s" % (type(e).__name__, e),
                           "traceback": traceback.format_exc()}
            box["payload"] = json.dumps(payload, ensure_ascii=False) + "\n"
            ev.set()
        self._tick_streams()
        self._hk_refresh()
        # 空窗且长时间没人用：自行退出，把内存还回去（下次 show 会重新拉起）
        if not self.pets and time.time() - self.last_active > self.idle_exit_s:
            self.log("idle exit")
            QApplication.instance().quit()

    def _serve(self):
        outer = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                try:
                    line = self.rfile.readline(1 << 22)
                    req = json.loads(line.decode("utf-8"))
                except Exception:
                    return
                if req.get("token") != outer.token:
                    self.wfile.write(b'{"error":"bad token"}\n')
                    return
                if req.get("action") == "hello":
                    body = json.dumps({"result": {"ok": True, "pid": os.getpid()}},
                                      ensure_ascii=False) + "\n"
                    self.wfile.write(body.encode("utf-8"))
                    return
                box, ev = {}, threading.Event()
                outer.inbox.put((req, box, ev))
                # 等 GUI 线程算完再回包（handler 返回后 socket 就会被关掉）
                if not ev.wait(300):
                    body = '{"error":"worker timeout"}\n'
                else:
                    body = box.get("payload") or '{"error":"empty"}\n'
                self.wfile.write(body.encode("utf-8"))

        class Server(socketserver.ThreadingTCPServer):
            daemon_threads = True
            allow_reuse_address = True

        self._server = Server(("127.0.0.1", 0), Handler)
        self.port = self._server.server_address[1]
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    # ---------- 工具 ----------
    def _key(self, model_path: str) -> str:
        if not model_path:
            return ""
        p = Path(model_path)
        if p.is_dir():
            cands = sorted(p.glob("*.model3.json")) or sorted(p.glob("*.model.json"))
            if not cands:
                return str(p.resolve())
            p = cands[0]
        return str(p.resolve())

    def _pick(self, args: dict):
        key = self._key(str(args.get("model_path") or ""))
        if key:
            pet = self.pets.get(key)
            if pet is None:
                return None, {"ok": False, "error": "该模型没有在渲染", "count": len(self.pets)}
            return pet, None
        if len(self.pets) == 1:
            return list(self.pets.values())[0], None
        if not self.pets:
            return None, {"ok": False, "count": 0, "visible": False,
                          "error": "当前没有任何模型在渲染（桌宠未启动）",
                          "hint": "先调用 action=show"}
        return None, {"ok": False, "count": len(self.pets),
                      "error": "屏幕上有多个模型，请指定 model_path",
                      "models": [p.renderer.model_name for p in self.pets.values()]}

    def _info(self, pet) -> dict:
        geo = pet.geometry()
        return {
            "ok": True, "model_name": pet.renderer.model_name,
            "model_path": pet.renderer.model_path,
            "x": round(pet.x_norm, 4), "y": round(pet.y_norm, 4),
            "scale": round(pet.scale, 4), "visible": pet.isVisible(),
            "fps": round(pet.renderer.fps, 1),
            "width": geo.width(), "height": geo.height(),
            "px": geo.x(), "py": geo.y(),
        }

    # ---------- 执行 ----------
    def _exec(self, action: str, a: dict) -> dict:
        from pet_window import PetWindow

        KNOWN = {"show", "hide", "toggle", "close", "close_all", "switch",
                 "list_open_models", "move", "resize", "update", "get_params",
                 "search_params", "set_params", "express", "start_stream",
                 "append_frames", "stop_stream", "list_motions", "list_expressions",
                 "play_animation", "stop_animation", "set_sound", "speak",
                 "stop_speak", "tts_status", "tts_unload", "tts_config", "tts_setup",
                 # 旧 tool.py 的窗口命令（state / getAssets / dumpFrame 等）落点
                 "state", "assets", "dump_frame", "frame_stats", "debug_info",
                 # P3 窗口交互（菜单/避让/部件/换装）的诊断入口
                 "interact", "menu_dump", "parts",
                 "outfit_set", "avoid", "track", "pose",
                 # P4 复刻补全：部件点选 / 热区 / 显示范围 / 模型目录 / 重载
                 "part_mode", "part_pick", "part_hide", "parts_restore",
                 "hotspots", "click_map", "display_mode", "pick_rect",
                 "reload_renderer", "model_root", "switch_model", "pick_model_root"}
        if action not in KNOWN and action != "shutdown":
            return {"ok": False, "error": "未知 action：%s" % action}

        if action == "shutdown":
            QTimer.singleShot(0, QApplication.instance().quit)
            return {"ok": True}

        if action == "show":
            mp = str(a.get("model_path") or "") or str(PLUGIN_DIR / "assets" / "符玄" / "符玄.model3.json")
            key = self._key(mp)
            if key in self.pets:
                pet = self.pets[key]
                if a.get("x") is not None or a.get("y") is not None:
                    pet.x_norm = float(a.get("x") if a.get("x") is not None else pet.x_norm)
                    pet.y_norm = float(a.get("y") if a.get("y") is not None else pet.y_norm)
                    pet._apply_geometry()
                if a.get("scale") is not None:
                    pet.apply_scale(float(a["scale"]))
                if os.environ.get("PET_DRY_RUN") != "1":
                    pet.show()
                    pet.raise_()
                res = self._info(pet)
                res.update({"count": len(self.pets), "model_ready": True, "loading": False})
                return res
            if len(self.pets) >= int(os.environ.get("PET_MAX_MODELS") or 6):
                return {"ok": False, "error": "已达同屏上限", "count": len(self.pets)}
            box = {}
            pet = PetWindow(key, x=float(a.get("x") or 0.5), y=float(a.get("y") or 0.5),
                            scale=float(a.get("scale") or 1.0),
                            fps=int(a.get("fps") or 60), log=self.log,
                            sound_getter=lambda: self.sound_on,
                            on_motion_sound=self._play_sound,
                            ui_cfg=self.load_ui_cfg(),
                            save_cfg=lambda **kw: self.save_ui_cfg(**kw),
                            on_closed=self._on_window_closed,
                            on_cycle_window=self._cycle_window,
                            model_root=self.model_root(),
                            on_close_all=self._close_all_from_window,
                            on_pick_model=self._pick_model_root,
                            on_switch_model=lambda p, n="": QTimer.singleShot(
                                0, lambda: self._switch_to(pet, p, n)),
                            on_reload_renderer=lambda: box["p"].reload_renderer())
            box["p"] = pet
            self.pets[key] = pet
            if os.environ.get("PET_DRY_RUN") == "1":
                # 自检模式：建窗口、跑渲染，但不显示到屏幕
                pet.hide()
            else:
                pet.show()
                pet.raise_()
            res = self._info(pet)
            res.update({"count": len(self.pets), "model_ready": True, "loading": False,
                        "load_ms": round(pet.renderer.load_ms), "vram_est_mb": pet.renderer.vram.get("mb", 0)})
            return res

        if action == "list_open_models":
            return {"ok": True, "count": len(self.pets),
                    "models": [self._info(p) for p in self.pets.values()],
                    "max": int(os.environ.get("PET_MAX_MODELS") or 6)}

        if action == "close":
            key = self._key(str(a.get("model_path") or ""))
            if key and key in self.pets:
                self._close_one(key)
                self._quit_if_empty()
                return {"ok": True, "count": len(self.pets)}
            if not key and not a.get("model_path"):
                n = len(self.pets)
                for k in list(self.pets):
                    self._close_one(k)
                self._quit_if_empty()
                return {"ok": True, "closed": n, "count": 0}
            return {"ok": False, "error": "没有该模型", "count": len(self.pets)}

        if action == "close_all":
            n = len(self.pets)
            for k in list(self.pets):
                self._close_one(k)
            self._quit_if_empty()
            return {"ok": True, "closed": n, "count": 0}

        if action == "switch":
            new = self._key(str(a.get("model_path") or ""))
            old_arg = str(a.get("from_model_path") or "")
            if old_arg:
                pet, err = self._pick({"model_path": self._key(old_arg)})
            elif len(self.pets) == 1:
                pet, err = list(self.pets.values())[0], None
            else:
                return {"ok": False, "count": len(self.pets),
                        "error": "屏幕上有 %d 个模型，switch 必须给 from_model_path" % len(self.pets)}
            if err:
                return err
            x, y, sc = pet.x_norm, pet.y_norm, pet.scale
            self._close_one(pet.renderer.model_path)
            return self._exec("show", {"model_path": new, "x": x, "y": y, "scale": sc})

        pet, err = self._pick(a)
        if err:
            return err
        r = pet.renderer

        if action == "hide":
            pet.hide()
            return {"ok": True, "visible": False, "count": len(self.pets)}
        if action == "toggle":
            if os.environ.get("PET_DRY_RUN") == "1":
                return {"ok": True, "visible": False, "count": len(self.pets)}
            pet.setVisible(not pet.isVisible())
            return {"ok": True, "visible": pet.isVisible(), "count": len(self.pets)}
        if action == "move":
            if a.get("x") is not None:
                pet.x_norm = max(0.0, min(1.0, float(a["x"])))
            if a.get("y") is not None:
                pet.y_norm = max(0.0, min(1.0, float(a["y"])))
            pet._apply_geometry()
            return self._info(pet)
        if action == "resize":
            if a.get("scale") is not None:
                pet.apply_scale(float(a["scale"]))
            return self._info(pet)
        if action == "update":
            pet.x_norm = max(0.0, min(1.0, pet.x_norm + float(a.get("dx") or 0)))
            pet.y_norm = max(0.0, min(1.0, pet.y_norm + float(a.get("dy") or 0)))
            if a.get("dscale") is not None:
                pet.apply_scale(pet.scale + float(a["dscale"]))
            else:
                pet._apply_geometry()
            return self._info(pet)

        # ---- 旧 tool.py 的窗口命令（/state / getAssets / dumpFrame / getFrameStats）----
        if action == "state":
            # 旧版每个模型一个进程，父进程靠 /state 判断「还活着 / 就绪 / 当前真实模型」。
            # 现在多模型共用一个进程，所以状态必须是「按模型」返回的。
            info = self._info(pet)
            info.update({"model": r.model_path, "ready": True, "alive": True,
                         "error": "", "count": len(self.pets),
                         "model_ready": True, "vram_est_mb": r.vram.get("mb", 0)})
            return info

        if action == "assets":
            # 旧 getAssets 的返回形状：motions[{group,files}] / builtin_animations / expressions
            # 旧 tool.py 的 list_motions / list_expressions 就是按这个结构解析的，照旧给全。
            ms = [m for m in r.motion_list() if not m.get("builtin")]
            groups: dict = {}
            for m in ms:
                groups.setdefault(m["group"] or "", []).append(m["name"])
            return {"ok": True, "model_loaded": True,
                    "model_name": r.model_name, "model": r.model_path,
                    "motions": [{"group": g, "files": files} for g, files in groups.items()],
                    "motion_groups": len(groups), "motion_total": len(ms),
                    "builtin_animations": sorted(pet_render.BUILTIN_ANIM.keys()),
                    "builtin_expressions": sorted(pet_render.BUILTIN_EXPR.keys()),
                    "expressions": r.model_expressions(),
                    "current_motion": getattr(r, "_loop_key", None),
                    "active_expression": r.expr_current}

        if action == "dump_frame":
            # 原生渲染没有页面 canvas，直接抓窗口（含 alpha），PNG dataURL 给诊断用
            img = pet.grab().toImage()
            ba = QByteArray()
            buf = QBuffer(ba)
            buf.open(QIODevice.WriteOnly)
            img.save(buf, "PNG")
            buf.close()
            return {"ok": True, "dataUrl": "data:image/png;base64," +
                    base64.b64encode(bytes(ba)).decode("ascii"),
                    "width": img.width(), "height": img.height()}

        if action == "frame_stats":
            img = pet.grab().toImage().convertToFormat(QImage.Format_ARGB32)
            w, h, step = img.width(), img.height(), 8
            zero = opaque = partial = 0
            for y in range(0, h, step):
                for x in range(0, w, step):
                    alpha = qAlpha(img.pixel(x, y))
                    if alpha == 0:
                        zero += 1
                    elif alpha >= 250:
                        opaque += 1
                    else:
                        partial += 1
            total = zero + opaque + partial
            return {"ok": True, "frame": [w, h], "samples": total,
                    "alpha_zero": zero, "alpha_opaque": opaque, "alpha_partial": partial,
                    "alpha_zero_ratio": round(zero / total, 4) if total else 0.0,
                    "fps": round(r.fps, 1)}

        if action == "debug_info":
            import live2d
            return {"ok": True, "engine": "live2d-py",
                    "core": getattr(live2d, "__csm_version__", ""),
                    "model": r.model_path, "model_name": r.model_name,
                    "params": len(getattr(r, "_params", {}) or {}),
                    "fps": round(r.fps, 1), "vram_est_mb": r.vram.get("mb", 0)}

        # ---- P3 窗口交互的诊断入口 ----
        if action == "interact":
            info = self._info(pet)
            info.update(pet.interact_info())
            return info
        if action == "menu_dump":
            return {"ok": True, "menu": pet.menu_dump()}
        if action == "parts":
            return {"ok": True, "count": len(r.part_list()),
                    "parts": [{"index": i, "id": pid, "name": r.part_name(pid)}
                              for i, pid in enumerate(r.part_list())],
                    "hidden": pet.hidden_parts_info(),
                    "enable": "drawable 级隐藏走 shader 的 discard（FrameworkShaders/FragShaderSrc.frag）"}
        if action == "part_mode":
            if a.get("on") is False:
                pet.exit_part_mode()
            else:
                pet.enter_part_mode()
            return {"ok": True, "part_mode": bool(pet._part_mode["active"])}
        if action == "part_pick":
            pet._part_pick(QPoint(int(a.get("x") or 0), int(a.get("y") or 0)))
            pm = pet._part_mode
            idx = pm.get("drawable")
            return {"ok": idx is not None, "drawable": idx,
                    "name": r.drawable_id(int(idx)) if idx is not None else "",
                    "layers": len(pm.get("hits") or []),
                    "cycle": pm.get("cycle"),
                    "error": "" if idx is not None else "点击位置没有可选的可见部件"}
        if action == "part_hide":
            idx = a.get("drawable")
            if idx is None:
                pet._part_confirm()
            else:
                r.set_drawable_hidden(int(idx), bool(a.get("hidden", True)))
                if a.get("hidden", True):
                    pet._hidden_ui[int(idx)] = r.drawable_id(int(idx))
                else:
                    pet._hidden_ui.pop(int(idx), None)
                pet._save_hidden()
            return {"ok": True, "hidden": pet.hidden_parts_info()}
        if action == "parts_restore":
            pet.restore_parts()
            return {"ok": True, "hidden": pet.hidden_parts_info()}
        if action == "hotspots":
            if a.get("build"):
                return dict(pet.build_click_map(force=bool(a.get("force"))))
            return dict(pet.show_hotspots(None, float(a.get("secs") or 3.0)))
        if action == "click_map":
            return dict(pet.build_click_map(force=bool(a.get("force"))))
        if action == "display_mode":
            mode = str(a.get("mode") or "")
            if mode:
                pet.set_display_mode(mode)
            return {"ok": True, "display_mode": pet._display_mode}
        if action == "pick_rect":
            # 像素 → 命中的 drawable 列表（诊断/自检用，不点鼠标）
            hits = r.pick(float(a.get("x") or 0), float(a.get("y") or 0))
            return {"ok": bool(hits), "drawables": [{"i": i, "id": r.drawable_id(i)}
                                                    for i in hits[:8]]}
        if action == "reload_renderer":
            return pet.reload_renderer()
        if action == "model_root":
            root = str(a.get("path") or "").strip()
            if root:
                self.save_ui_cfg(model_root=root)
                for p in self.pets.values():
                    p.model_root = root
            return {"ok": True, "model_root": self.model_root(),
                    "models": self._model_lib()}
        if action == "pick_model_root":
            self._pick_model_root()
            return {"ok": True, "model_root": self.model_root(),
                    "models": self._model_lib()}
        if action == "switch_model":
            # model_path 用来路由到「哪个窗口」，要换成的模型走 target
            path = str(a.get("target") or "")
            if not path:
                return {"ok": False, "error": "缺少 target（要切换到的模型路径）"}
            return {"ok": bool(self._switch_to(pet, path, str(a.get("name") or ""))),
                    "target": path}
        if action == "outfit_set":
            param = str(a.get("param") or "")
            ch = next((c for c in pet._outfits if c["param"] == param), None)
            if ch is None:
                return {"ok": False, "error": "没有这个换装通道",
                        "channels": [c["param"] for c in pet._outfits]}
            ok = pet._set_outfit_state(ch, int(a.get("index") or 0))
            return {"ok": ok, "param": param, "index": int(pet._outfit_sel.get(param, 0)),
                    "label": ch["label"], "state": pet._outfit_name(ch)}
        if action == "avoid":
            pet._set_avoid(bool(a.get("on")))
            return {"ok": True, "avoid": pet._avoid_on, "pos": [pet.x(), pet.y()],
                    "orig": list(pet._orig_pos())}
        if action == "track":
            pet._set_track(bool(a.get("on")))
            return {"ok": True, "track": pet._track_on}
        if action == "pose":
            return {"ok": True, "pose": {k: round(v, 3) for k, v in r.post_params.items()},
                    "track": round(pet._track_smooth["x"], 3),
                    "sway": [round(pet._sway["x"], 2), round(pet._sway["y"], 2)]}


        if action == "get_params":
            lim = int(a.get("limit") or 0)
            return dict(r.param_table(int(a.get("offset") or 0), lim), **self._info(pet))
        if action == "search_params":
            hits = r.search_params(str(a.get("query") or ""), min(30, int(a.get("limit") or 5)))
            return {"ok": True, "matches": hits, "count": len(hits)}
        if action == "set_params":
            raw = a.get("params") or "{}"
            if isinstance(raw, str):
                try:
                    kv = json.loads(raw)
                except Exception as e:
                    return {"ok": False, "error": "params 不是合法 JSON：%s" % e}
            else:
                kv = dict(raw)
            applied, unknown = [], []
            smooth = int(a.get("smooth_ms") or 0)
            if smooth > 0:
                r.smooth_set(kv, smooth)
                applied = [r.resolve_param(k) or k for k in kv if r.resolve_param(k)]
            else:
                for k, v in kv.items():
                    if r.set_param(k, float(v), 1.0):
                        applied.append(r.resolve_param(k))
                    else:
                        unknown.append(k)
            return {"ok": bool(applied), "applied": applied, "unknown": unknown,
                    "smooth_ms": smooth, **self._info(pet)}
        if action == "express":
            name = str(a.get("expression") or "")
            if not name and a.get("expression_index") is not None:
                names = r.expression_list()
                i = int(a["expression_index"])
                name = names[i] if 0 <= i < len(names) else ""
            res = r.set_expression(name, float(a.get("smooth_ms") or -1))
            res["visible"] = pet.isVisible()
            return res
        if action == "set_sound":
            self.sound_on = True if a.get("sound") is None else bool(a.get("sound"))
            return {"ok": True, "sound": self.sound_on}

        if action == "list_motions":
            ms = r.motion_list()
            return {"ok": True, "animations": [m["label"] for m in ms],
                    "groups": sorted({m["group"] for m in ms}), "count": len(ms)}
        if action == "list_expressions":
            return {"ok": True, "expressions": r.expression_list()}
        if action == "play_animation":
            if not pet.isVisible() and os.environ.get("PET_DRY_RUN") != "1":
                return {"ok": False, "visible": False,
                        "error": "桌宠当前隐藏，动作看不到；先 show"}
            key = str(a.get("motion_name") or a.get("animation") or "")
            pri = {"idle": 1, "normal": 2, "force": 3}.get(str(a.get("priority") or "normal"), 2)
            res = r.play_motion(key, pri, bool(a.get("loop")),
                                on_finish=lambda *_: self._play_sound(""))
            if res.get("ok") and res.get("sound") and self.sound_on and not a.get("mute"):
                self._play_sound(res["sound"])
            res.update({"visible": True, "mode": "queue" if a.get("mode") != "replace" else "replace"})
            return res
        if action == "stop_animation":
            r.stop_motions()
            return {"ok": True}

        if action == "start_stream":
            data = a.get("stream_data") or "{}"
            data = json.loads(data) if isinstance(data, str) else dict(data)
            st = {"interval": _interval_ms(data.get("interval", "500ms")),
                  "params": list(data.get("params") or []),
                  "frames": [list(x) for x in (data.get("values") or [])],
                  "idx": 0, "acc": 0.0,
                  "repeat": int(data.get("repeat") if data.get("repeat") is not None else 0),
                  "left": int(data.get("repeat") if data.get("repeat") is not None else 0)}
            self.streams[pet.renderer.model_path] = st
            return {"ok": True, "frame_count": len(st["frames"]),
                    "params": st["params"], "repeat": st["repeat"], "streaming": True}
        if action == "append_frames":
            st = self.streams.get(pet.renderer.model_path)
            if not st:
                return {"ok": False, "error": "没有进行中的流，先 start_stream"}
            raw = a.get("values_only") or ""
            vals = json.loads(raw) if isinstance(raw, str) and raw else [list(x) for x in (a.get("values") or [])]
            st["frames"].extend([list(x) for x in vals or []])
            if a.get("eof"):
                st["left"] = 0 if st["repeat"] < 0 else st["left"]
            return {"ok": True, "frame_count": len(st["frames"]), "streaming": True}
        if action == "stop_stream":
            self.streams.pop(pet.renderer.model_path, None)
            r.reset_params()
            return {"ok": True, "streaming": False}

        if action in ("speak", "stop_speak", "tts_status", "tts_unload", "tts_config", "tts_setup"):
            if action == "tts_config":
                from tts.config import deep_merge, load_config, save_config
                patch_keys = ("model_dir", "dtype", "voice", "bgm", "bgm_volume",
                              "backend", "idle_unload_s", "min_free_vram_mb",
                              "prebuffer_ms", "max_new_tokens", "provider", "mimo", "online")
                patch = {k: a[k] for k in patch_keys if k in a}
                if not patch:
                    return {"ok": True, "config": load_config()}
                online = {}
                for k in ("provider", "mimo"):
                    if k in patch:
                        online[k] = patch.pop(k)
                if online:
                    cur = patch.get("online")
                    patch["online"] = deep_merge(cur if isinstance(cur, dict) else {}, online)
                save_config(patch)
                return {"ok": True, "saved": True, "config": load_config()}

            if action == "tts_setup":
                from tts.config import model_dir_from_config, venv_python
                py = venv_python()
                model_dir = model_dir_from_config()
                return {"ok": bool(py), "venv": py, "venv_exists": bool(py),
                        "model_dir": model_dir,
                        "model_exists": os.path.isdir(model_dir),
                        "hint": "" if py else ("配音环境未就绪：设置 PET_TTS_VENV 指向已装好的 "
                                               "_tts_env\\Scripts\\python.exe，或在本插件跑 "
                                               "tools\\tts_setup.py --install")}

            if action == "tts_status":
                pet2 = self.pets.get(self._key(str(a.get("model_path") or ""))) if a.get("model_path") else (
                    list(self.pets.values())[0] if len(self.pets) == 1 else None)
                svc = self.tts.get(pet2.renderer.model_path) if pet2 else None
                if svc is None:
                    return {"ok": True, "speaking": False, "queued": 0,
                            "tts_ready": bool(self.tts),
                            "hint": "还没有调用过 speak"}
                return svc.status(bool(a.get("detail")))

            if action == "tts_unload":
                for svc in list(self.tts.values()):
                    try:
                        svc.stop()
                        svc.unload()
                    except Exception as e:
                        self.log("tts unload error: %r" % (e,))
                return {"ok": True, "unloaded": True}

            if action == "stop_speak":
                stopped = 0
                for svc in list(self.tts.values()):
                    try:
                        svc.stop()
                        stopped += 1
                    except Exception as e:
                        self.log("tts stop error: %r" % (e,))
                return {"ok": True, "stopped": stopped, "speaking": False}

            # speak
            if not pet.isVisible() and os.environ.get("PET_DRY_RUN") != "1":
                return {"ok": False, "visible": False,
                        "error": "桌宠当前隐藏，配音看不出效果；先 show"}
            text = str(a.get("text") or "").strip()
            if not text:
                return {"ok": False, "error": "text 为空"}
            svc = self._tts_for(pet)
            call = {"text": text, "mode": str(a.get("mode") or "queue")}
            for k in ("voice", "backend", "speed", "bgm", "bgm_volume", "bgm_duck",
                      "subtitle", "lip_sync", "mode", "wait", "blocking", "api_key",
                      "sing", "style", "dialect"):
                if a.get(k) is not None:
                    call[k] = a[k]
            anim = str(a.get("motion_name") or a.get("animation") or "").strip()
            if anim:
                call["animation"] = anim
            res = svc.speak(**call)
            res.setdefault("visible", pet.isVisible())
            if res.get("ok") and a.get("wait_others"):
                res.setdefault("wait_others", "多模型串行排队在轻量版未实现（当前只排本模型自己的队列）")
            return res
        return {"ok": False, "error": "未知 action：%s" % action}

    # ---------- 内部 ----------
    def _on_window_closed(self, pet):
        """窗口右键「关闭」：真正释放这个模型（不是只隐藏）。"""
        key = getattr(pet.renderer, "model_path", "")
        if key:
            self._close_one(key)
        self._quit_if_empty()

    def _quit_if_empty(self):
        """关掉最后一个模型就整体退出：把 GL 上下文与 SDK 的那几十 MB 也还回去。

        下次 show 重新拉起只要 0.3s（模型解码才是大头）。switch 走的是 _close_one，
        不经过这里，所以不会把刚建好的新窗口带走。
        """
        if not self.pets and os.environ.get("PET_KEEP_WORKER") != "1":
            self.log("no model left, worker exits")
            QTimer.singleShot(0, QApplication.instance().quit)

    def _tts_for(self, pet):
        """懒建：第一次 speak 才实例化配音服务（不加载模型、不占显存的都是这一步之外的）。"""
        key = pet.renderer.model_path
        svc = self.tts.get(key)
        if svc is None:
            from tts.service import TTSService
            svc = TTSService(pet=pet)
            self.tts[key] = svc
            self.log("tts service created for %s" % pet.renderer.model_name)
        return svc

    def _close_one(self, key: str):
        svc = self.tts.pop(key, None)
        if svc is not None:
            try:
                svc.stop()
                svc.unload()
                svc.close()
            except Exception as e:
                self.log("tts close error: %r" % (e,))
        pet = self.pets.pop(key, None)
        self.streams.pop(key, None)
        if pet is not None:
            try:
                pet._timer.stop()
                pet.renderer.close()
                pet.hide()
                pet.deleteLater()
            except Exception:
                pass

    def _play_sound(self, path: str):
        if not path or not self.sound_on:
            return
        try:
            from PyQt5.QtCore import QUrl
            from PyQt5.QtMultimedia import QSoundEffect
            eff = QSoundEffect()
            eff.setSource(QUrl.fromLocalFile(path))
            eff.setVolume(0.9)
            eff.play()
            self._sounds.append(eff)
            self._sounds = self._sounds[-3:]
        except Exception as e:
            self.log("sound error: %r" % (e,))

    def _start_smooth(self, pet, targets: dict, ms: int):
        pet.renderer.smooth_set(targets, ms)

    def _tick_streams(self):
        now = time.perf_counter()
        last = getattr(self, "_stream_t", now)
        dt = min(0.2, now - last)
        self._stream_t = now
        for key, st in list(self.streams.items()):
            pet = self.pets.get(key)
            if not pet or not st["frames"]:
                continue
            st["acc"] += dt * 1000.0
            while st["acc"] >= st["interval"]:
                st["acc"] -= st["interval"]
                frame = st["frames"][st["idx"] % len(st["frames"])]
                for i, pid in enumerate(st["params"]):
                    if i < len(frame):
                        pet.renderer.set_param(pid, frame[i])
                st["idx"] += 1
                if st["idx"] % len(st["frames"]) == 0:
                    if st["repeat"] >= 0:
                        st["left"] -= 1
                        if st["left"] <= 0:
                            self.streams.pop(key, None)
                            break


def _interval_ms(v) -> int:
    s = str(v or "500ms").strip().lower()
    if s.endswith("ms"):
        return max(16, int(float(s[:-2])))
    if s.endswith("s"):
        return max(16, int(float(s[:-1]) * 1000))
    try:
        return max(16, int(s))
    except Exception:
        return 500


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--log", default="")
    args = ap.parse_args(argv)
    log_path = Path(args.log) if args.log else PLUGIN_DIR / "_worker.log"
    f = open(log_path, "a", encoding="utf-8", buffering=1)

    def log(*a):
        f.write("[%s] %s\n" % (time.strftime("%H:%M:%S"), " ".join(str(x) for x in a)))

    from PyQt5.QtGui import QSurfaceFormat
    QSurfaceFormat.setDefaultFormat(pet_render.surface_format())
    QApplication.setAttribute(Qt.AA_DisableHighDpiScaling, True)
    app = QApplication([sys.argv[0]])
    app.setQuitOnLastWindowClosed(False)

    w = Worker(log)
    w.start()
    # 端口与 token 通过 stdout 交回父进程
    print(json.dumps({"event": "ready", "port": w.port, "token": w.token, "pid": os.getpid()}), flush=True)
    log("worker ready port=%d" % w.port)
    return app.exec_()


if __name__ == "__main__":
    sys.exit(main())
