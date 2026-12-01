# -*- coding: utf-8 -*-
"""pet_render.py —— 轻量桌宠渲染内核（Cubism Native + 离屏 GL）

铁律（详见 docs/桌宠轻量插件方案.md §6）：
  1) 只在离屏 FBO 里画，窗口侧永远只拿 QImage，绝不把 GL 表面直接上屏；
  2) FBO clear 必须是 (0,0,0,0)，回读图必须是预乘格式；
  3) setMask 只用于命中区，不参与绘制裁剪。

上下文版本必须是 4.6：实测 3.3 上下文 glInit 直接崩。
"""
from __future__ import annotations

import ctypes
import json
import math
import os
import re
import subprocess
import sys
import time
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parent
VENDOR_DIR = PLUGIN_DIR / "vendor"
if VENDOR_DIR.is_dir() and str(VENDOR_DIR) not in sys.path:
    sys.path.insert(0, str(VENDOR_DIR))

_GL = ctypes.windll.opengl32
_GL.glClearColor.argtypes = [ctypes.c_float] * 4
_GL.glClear.argtypes = [ctypes.c_uint]

try:
    import numpy as _np
except Exception:      # numpy 只用于可见包围盒，缺了不影响渲染
    _np = None

from PyQt5.QtGui import QImage as _QImage

GL_COLOR_BUFFER_BIT = 0x4000
GL_DEPTH_BUFFER_BIT = 0x0100

MASK_BUFFERS = max(2, int(os.environ.get("PET_MASK_BUFFERS") or 8))
VRAM_HEADROOM_MB = int(os.environ.get("PET_VRAM_HEADROOM_MB") or 700)
# 显存余量：默认 700MB 是「再开一个 3D 程序也不至于把本机拖崩」的保守值，
# 但它在 1200MB 空闲的卡上会误判（模型 681MB + 700 余量 > 1209 → 拒绝加载）。
# 因此未显式设置环境变量时，余量按空闲显存的 30% 自适应，区间 300MB~700MB。
_VRAM_HEADROOM_ENV = os.environ.get("PET_VRAM_HEADROOM_MB")


def _headroom_mb(free_mb: float) -> int:
    if _VRAM_HEADROOM_ENV:
        return int(_VRAM_HEADROOM_ENV)
    return int(min(VRAM_HEADROOM_MB, max(256, free_mb * 0.25)))

# ---- 内置预设：只写 Cubism 标准参数，模型没有的参数会被 SDK 安全忽略 ----
BUILTIN_ANIM = {
    "nod": {"label": "点头", "params": ["ParamAngleY"],
            "values": [[0], [14], [2], [-8], [0]], "interval": 140},
    "shake": {"label": "摇头", "params": ["ParamAngleX"],
              "values": [[0], [15], [-15], [11], [-7], [0]], "interval": 120},
    "tilt": {"label": "歪头", "params": ["ParamAngleZ", "ParamAngleX"],
             "values": [[0, 0], [10, -3], [12, -4], [6, -2], [0, 0]], "interval": 180},
    "sway": {"label": "摇摆", "params": ["ParamBodyAngleX", "ParamBodyAngleZ"],
             "values": [[0, 0], [7, 4], [-7, -4], [5, 3], [0, 0]], "interval": 260},
    "look_around": {"label": "张望", "params": ["ParamEyeBallX", "ParamAngleX"],
                    "values": [[0, 0], [0.9, 14], [0.9, 14], [-0.9, -14], [-0.9, -14], [0, 0]],
                    "interval": 380},
    "cheer": {"label": "欢呼", "params": ["ParamAngleY", "ParamMouthOpenY",
                                          "ParamEyeLSmile", "ParamEyeRSmile"],
              "values": [[0, 0, 0, 0], [8, 0.5, 0.8, 0.8], [-4, 0.2, 0.6, 0.6],
                         [8, 0.5, 0.8, 0.8], [0, 0, 0, 0]], "interval": 220},
}

BUILTIN_EXPR = {
    "happy": {"label": "开心", "blink_free": False, "params": {
        "ParamMouthForm": 0.9, "ParamMouthOpenY": 0.35, "ParamBrowLY": 0.7,
        "ParamBrowRY": 0.7, "ParamEyeLSmile": 0.8, "ParamEyeRSmile": 0.8,
        "ParamEyeLOpen": 0.75, "ParamEyeROpen": 0.75, "ParamAngleY": 3}},
    "sad": {"label": "难过", "blink_free": True, "params": {
        "ParamMouthForm": -0.8, "ParamBrowLY": -0.7, "ParamBrowRY": -0.7,
        "ParamEyeLOpen": 0.55, "ParamEyeROpen": 0.55, "ParamEyeBallY": -0.5,
        "ParamAngleY": -8}},
    "angry": {"label": "生气", "blink_free": False, "params": {
        "ParamMouthForm": -0.7, "ParamBrowLY": -0.5, "ParamBrowRY": -0.5,
        "ParamBrowLAngle": 0.9, "ParamBrowRAngle": 0.9, "ParamEyeLOpen": 0.9,
        "ParamEyeROpen": 0.9, "ParamAngleZ": 5}},
    "surprised": {"label": "惊讶", "blink_free": False, "params": {
        "ParamMouthOpenY": 0.85, "ParamBrowLY": 1.0, "ParamBrowRY": 1.0,
        "ParamEyeLOpen": 1.0, "ParamEyeROpen": 1.0, "ParamAngleY": 5,
        "ParamBodyAngleZ": -2}},
    "shy": {"label": "害羞", "blink_free": False, "params": {
        "ParamMouthForm": 0.5, "ParamBrowLY": 0.2, "ParamBrowRY": 0.2,
        "ParamAngleY": -5, "ParamAngleZ": 6, "ParamEyeBallX": 0.35,
        "ParamEyeBallY": -0.6}},
    "think": {"label": "思考", "blink_free": False, "params": {
        "ParamAngleX": -10, "ParamAngleZ": 7, "ParamEyeBallX": 0.85,
        "ParamEyeBallY": 0.55, "ParamBrowLY": 0.35, "ParamMouthForm": -0.15}},
    "cry": {"label": "哭泣", "blink_free": True, "params": {
        "ParamEyeLOpen": 0.0, "ParamEyeROpen": 0.0, "ParamMouthForm": -0.9,
        "ParamMouthOpenY": 0.3, "ParamBrowLY": -0.9, "ParamBrowRY": -0.9,
        "ParamAngleY": -9}},
    "sleepy": {"label": "困倦", "blink_free": True, "params": {
        "ParamEyeLOpen": 0.25, "ParamEyeROpen": 0.25, "ParamBrowLY": -0.35,
        "ParamBrowRY": -0.35, "ParamMouthOpenY": 0.12, "ParamAngleY": -9,
        "ParamBodyAngleZ": 4}},
}


# ---- 鼠标跟随的分层时间常数（ms），照搬原版 renderer.html 的 TRACK_TAU ----
# 眼球最快、头部次之、身体最慢；每帧在 Update 之后按 dt 指数逼近目标，
# 因此平滑度与帧率无关（原版 JS 侧就是这个算法）。
TRACK_TAU = {
    "ParamEyeBallX": 55, "ParamEyeBallY": 55,
    "ParamAngleX": 110, "ParamAngleY": 110, "ParamAngleZ": 140,
    "ParamBodyAngleX": 200, "ParamBodyAngleY": 200, "ParamBodyAngleZ": 220,
}
TRACK_DEFAULT_TAU = 90


def surface_format():
    """默认 GL 格式：4.6 兼容 profile + alpha/depth/stencil。

    必须在 QApplication 创建之前 setDefaultFormat。
    """
    from PyQt5.QtGui import QSurfaceFormat
    fmt = QSurfaceFormat()
    fmt.setRenderableType(QSurfaceFormat.OpenGL)
    fmt.setVersion(4, 6)
    fmt.setProfile(QSurfaceFormat.CompatibilityProfile)
    fmt.setAlphaBufferSize(8)
    fmt.setDepthBufferSize(24)
    fmt.setStencilBufferSize(8)
    return fmt


class GlBase:
    """进程级单例：离屏 surface + 共享 context + SDK 初始化。"""

    _inst: "GlBase | None" = None

    @classmethod
    def get(cls) -> "GlBase":
        if cls._inst is None:
            cls._inst = GlBase()
        return cls._inst

    def __init__(self):
        from PyQt5.QtGui import QOpenGLContext, QOffscreenSurface
        fmt = surface_format()
        self.ctx = QOpenGLContext()
        self.ctx.setFormat(fmt)
        if not self.ctx.create():
            raise RuntimeError("QOpenGLContext.create() 失败（显卡驱动/远程桌面？）")
        self.surface = QOffscreenSurface()
        self.surface.setFormat(self.ctx.format())
        self.surface.create()
        if not self.ctx.makeCurrent(self.surface):
            raise RuntimeError("makeCurrent 失败")
        import live2d
        live2d.init()
        live2d.glInit()
        try:
            live2d.setLogLevel(3)
        except Exception:
            pass
        self.live2d = live2d
        self._ppu_cache: dict[str, dict] = {}

    def make_current(self):
        self.ctx.makeCurrent(self.surface)


def _png_size(path: Path) -> tuple[int, int]:
    """读 PNG 头取尺寸，不解码整图（估显存够用）。"""
    try:
        with open(path, "rb") as f:
            head = f.read(24)
        if head[:8] == b"\x89PNG\r\n\x1a\n":
            w = int.from_bytes(head[16:20], "big")
            h = int.from_bytes(head[20:24], "big")
            return w, h
    except Exception:
        pass
    return 0, 0


def vram_snapshot() -> dict:
    """nvidia-smi 现查显存；非 N 卡返回空。"""
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=index,name,memory.used,memory.total",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=8, encoding="utf-8")
        rows = []
        for line in (out.stdout or "").strip().splitlines():
            parts = [p.strip() for p in line.split(",")]
            if len(parts) >= 4:
                rows.append({"index": int(parts[0]), "name": parts[1],
                             "used": int(parts[2]), "total": int(parts[3])})
        return {"gpus": rows}
    except Exception:
        return {"gpus": []}


def estimate_model_vram(model_json: Path) -> dict:
    """按 model3.json 的 Textures 估显存（RGBA8 + 约 1.33 倍 mipmap）。"""
    try:
        data = json.loads(Path(model_json).read_text(encoding="utf-8"))
        refs = (data.get("FileReferences") or {})
        tex = refs.get("Textures") or []
    except Exception:
        return {"mb": 0, "count": 0, "textures": []}
    base = Path(model_json).parent
    items, total = [], 0
    for t in tex:
        p = (base / str(t)).resolve()
        w, h = _png_size(p)
        mb = (w * h * 4 * 1.33) / (1024 * 1024) if w and h else 0
        total += mb
        items.append({"file": str(t), "w": w, "h": h, "mb": round(mb, 1)})
    return {"mb": round(total, 1), "count": len(items), "textures": items}


class ModelRenderer:
    """一个模型 + 一块 FBO。多个实例共享 GlBase 的 context。"""

    def __init__(self, model_path: str | Path, width: int, height: int):
        self.base = GlBase.get()
        self.model_path = str(Path(model_path).resolve())
        self.model_name = Path(self.model_path).parent.name or Path(self.model_path).stem
        self.width = max(64, int(width))
        self.height = max(64, int(height))
        self.image = None
        self.vram = estimate_model_vram(Path(self.model_path))
        self._check_vram()
        self.model = self.base.live2d.Model()
        t0 = time.perf_counter()
        self.model.LoadModelJson(self.model_path, create_renderer=False)
        self.model.CreateRenderer(maskBufferCount=MASK_BUFFERS)
        self.model.Resize(self.width, self.height)
        self.model.SetAutoBreath(True)
        self.model.SetAutoBlink(True)
        self.load_ms = (time.perf_counter() - t0) * 1000.0
        self._build_fbo()
        self._params: dict[str, dict] = {}
        self._alias: dict[str, str] = {}
        self._cn_names: dict[str, str] = {}
        self._part_cn: dict[str, str] = {}
        self._load_display_info()
        self._idle_groups = [g for g in self.model.GetMotionGroups() if "idle" in g.lower()]
        self._anim = None            # 内置动画关键帧状态
        self._smooth = None          # 参数平滑状态
        self.freeze = False          # True = 姿态冻结（部件点选时，原版 partMode 同效）
        self.expr_current = None     # 当前表情（模型名或内置 id）
        # ---- 逐帧覆盖层：Update 之后、Draw 之前写入 ----
        # motion / 物理 / 自动呼吸在 Update 里改参数，所以跟随、拖拽惯性、口型、
        # 换装锁定都必须落在 Update 之后，否则下一帧就被权威动画抹掉（旧版原坑）。
        self.post_params: dict[str, float] = {}
        self._outfit_lock: dict[str, float] = {}
        self._part_override: dict[int, float] = {}
        # ---- 跟随目标（分层指数逼近）/ 几何与覆盖层缓存 ----
        self.track_target: dict[str, float] = {}
        self._track_cur: dict[str, float] = {}
        self._overlay_tris: list = []          # 屏幕像素坐标三角形 (fill)
        self._overlay_edges: list = []         # 屏幕像素坐标线段 (outline)
        self._overlay_style = (0x4d, 0xa3, 0xff, 0.16, 0.95, 2.0)
        self._tri_cache: dict[int, list] = {}
        self._tri_cache_frame = -1
        self._prog = None
        # ---- 隐藏部件：引擎没有 drawable 级显隐，只能在最终图上按三角形抠掉 ----
        self._hidden_drawables: set[int] = set()
        self._part_map: dict[int, int] = {}      # drawable → 用来"压掉它"的 part
        self._part_cache: dict[int, tuple] = {}
        # ---- 关闭背景：把布景所在的 part 整层压掉（布景在最底层，整层去掉最干净）----
        self._bg_off = False
        self._bg_parts: list[int] = []
        self._bg_job = None
        self.fbo2 = None
        self._st_cache: dict[int, list] = {}       # 本帧 drawable 三角形缓存
        self._st_cache_frame = -1
        self._path_cache = None
        self._path_cache_frame = -1
        self._fps = 0.0
        self._frames = 0
        self._t0 = time.perf_counter()

    # ---- 显存预算（画质不变，只做准入） ----
    def _check_vram(self):
        snap = vram_snapshot()
        need = self.vram.get("mb", 0)
        if not snap.get("gpus") or need <= 0:
            return
        gpu = max(snap["gpus"], key=lambda g: g["total"] - g["used"])
        free = gpu["total"] - gpu["used"]
        headroom = _headroom_mb(free)
        if need + headroom > free and os.environ.get("PET_ALLOW_VRAM_OVER") != "1":
            raise RuntimeError(
                "显存不足：本模型贴图约 %.0fMB，当前可用 %.0fMB，安全余量 %dMB。"
                "请先关闭其他桌宠/3D 程序（不改画质；确需强行加载设 PET_ALLOW_VRAM_OVER=1）"
                % (need, free, headroom))

    def _build_fbo(self):
        from PyQt5.QtCore import QSize
        from PyQt5.QtGui import QOpenGLFramebufferObject, QOpenGLFramebufferObjectFormat
        fmt = QOpenGLFramebufferObjectFormat()
        fmt.setAttachment(QOpenGLFramebufferObject.CombinedDepthStencil)
        fmt.setInternalTextureFormat(0x8058)  # GL_RGBA8
        self.fbo = QOpenGLFramebufferObject(QSize(self.width, self.height), fmt)
        if not self.fbo.isValid():
            raise RuntimeError("FBO 创建失败 %dx%d" % (self.width, self.height))
        # 第二块 FBO（隐藏部件时画"压掉某层"的 B 帧）在这里一起建好：
        # 放到点击/探测时才建的话，首次点确认会卡 200ms 以上（分配 + 首帧着色器编译）
        try:
            self.fbo2 = None
            self._ensure_fbo2()
        except Exception:
            self.fbo2 = None

    def resize(self, width: int, height: int):
        width, height = max(64, int(width)), max(64, int(height))
        if (width, height) == (self.width, self.height):
            return
        self.width, self.height = width, height
        self.model.Resize(width, height)
        self._build_fbo()
        self.image = None

    def _load_display_info(self):
        """cdi3：参数中文名 + 部件名，用于 set_params 别名与菜单。"""
        try:
            model_json = json.loads(Path(self.model_path).read_text(encoding="utf-8"))
            cdi = (model_json.get("FileReferences") or {}).get("DisplayInfo")
            if not cdi:
                return
            p = (Path(self.model_path).parent / cdi).resolve()
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return
        for item in data.get("Parameters") or []:
            pid = str(item.get("Id") or "")
            name = str(item.get("Name") or "").strip()
            if pid and name:
                self._cn_names[pid] = name
        for item in data.get("Parts") or []:
            pid = str(item.get("Id") or "")
            name = str(item.get("Name") or "").strip()
            if pid and name:
                self._part_cn[pid] = name

    # ---- 每帧 ----
    def step(self, dt: float):
        self.base.make_current()
        self.fbo.bind()
        _GL.glViewport(0, 0, self.width, self.height)
        _GL.glClearColor(0.0, 0.0, 0.0, 0.0)
        _GL.glClear(GL_COLOR_BUFFER_BIT | GL_DEPTH_BUFFER_BIT)
        d = max(1.0 / 240.0, min(0.05, dt))
        if not self.freeze:
            self.model.Update(d)
            # 顺序照搬原版 JS ticker：模型 update 之后才写参数/动作，
            # motion、物理、自动呼吸都已经算完，这里写进去的才是最终值。
            self._advance_anim(dt)
            self._advance_smooth(dt)
            self._apply_overrides(dt)
            self._apply_anim_last()   # 动画帧最后落笔，压过跟随/补间（原版流式优先级最高）
        _bg_saved = {}
        if self._bg_off and self._bg_parts:
            for pi in self._bg_parts:
                try:
                    c = list(self.model.GetPartMultiplyColor(int(pi)))
                except Exception:
                    continue
                _bg_saved[int(pi)] = c
                try:
                    self.model.SetPartMultiplyColor(int(pi), c[0], c[1], c[2], 0.0)
                except Exception:
                    pass
        self.model.Draw()
        for pi, c in _bg_saved.items():
            try:
                self.model.SetPartMultiplyColor(pi, c[0], c[1], c[2], c[3])
            except Exception:
                pass
        if self._overlay_tris:
            self._draw_overlay()
        self.fbo.release()
        # toImage() 给的是 ARGB32_Premultiplied（format 6），与 §6 R2 一致
        self.image = self.fbo.toImage()
        if self._hidden_drawables and self.image is not None:
            try:
                self._hidden_compose()
            except Exception as exc:
                # 合成失败不反复重试：记一次、清空隐藏集合，避免每帧都炸
                if not getattr(self, "_hide_failed_logged", False):
                    self._hide_failed_logged = True
                    try:
                        sys.stderr.write("[renderer] hide compose failed: %r\n" % (exc,))
                        sys.stderr.flush()
                    except Exception:
                        pass
                self._hidden_drawables.clear()
        self._frames += 1
        now = time.perf_counter()
        if now - self._t0 >= 1.0:
            self._fps = self._frames / (now - self._t0)
            self._frames = 0
            self._t0 = now
        return self.image

    @property
    def fps(self) -> float:
        return self._fps

    # ---- 内置动画 / 参数平滑 ----
    @staticmethod
    def _ease_in_out_quad(t: float) -> float:
        t = max(0.0, min(1.0, t))
        return 2 * t * t if t < 0.5 else 1.0 - pow(-2 * t + 2, 2) / 2.0

    def _advance_anim(self, dt: float):
        """内置动画：关键帧之间**逐帧插值**，不是一格一格跳。

        照搬原版 renderer.html `_streamTick`（L1512-1542）：按经过时间算精确帧号
        `exact = elapsed / interval`，取前后两帧 + `easeInOutQuad(t)` 插值，每帧都要落笔。
        早先实现成"每到 interval 才写一次整帧值"，观感就是一段段硬跳，正是"没有平滑取值"。
        """
        a = self._anim
        if not a:
            return
        vals = a["values"]
        n = len(vals)
        if not n:
            self._anim = None
            return
        spf = float(max(1, a["interval"]))
        total = n * spf
        a["t"] = a.get("t", 0.0) + dt * 1000.0
        elapsed = a["t"]
        rep = a.get("repeat", 0)
        if rep < 0:
            elapsed %= total
        else:
            playable = total * max(1, rep)
            if elapsed >= playable:
                self._anim = None
                return
            elapsed %= total
        exact = elapsed / spf
        i0 = int(exact)
        i1 = (i0 + 1) % n
        eased = self._ease_in_out_quad(exact - i0)
        f0, f1 = vals[i0], vals[i1]
        latch = {}
        for j, pid in enumerate(a["params"]):
            v0 = float(f0[j]) if j < len(f0) else 0.0
            v1 = float(f1[j]) if j < len(f1) else 0.0
            v = v0 + (v1 - v0) * eased
            self.set_param(pid, v, 1.0)
            latch[pid] = v
        a["latch"] = latch

    def _apply_anim_last(self):
        """把内置动画当前帧再写一遍。

        原版 renderer.html 的优先级是 tween(低) → 跟随(中) → 流式/内置动画(高)，
        所以动画帧必须在跟随之后落笔，否则 ParamAngleY 这类参数会被每帧的跟随零目标
        盖掉，表现就是"点了内置动画完全没动"。
        """
        a = self._anim
        if not a:
            return
        for pid, v in (a.get("latch") or {}).items():
            self._write_param(pid, float(v))

    def _advance_smooth(self, dt: float):
        s = self._smooth
        if not s:
            return
        s["left"] -= dt * 1000.0
        k = max(0.0, min(1.0, 1.0 - s["left"] / s["total"]))
        for pid, v in s["targets"].items():
            self.set_param(pid, v, k)
        if s["left"] <= 0:
            self._smooth = None

    def smooth_set(self, params: dict, ms: int):
        targets = {}
        for k, v in params.items():
            pid = self.resolve_param(k) or k
            targets[pid] = float(v)
        if ms <= 0:
            for pid, v in targets.items():
                self.set_param(pid, v, 1.0)
            self._smooth = None
            return
        self._smooth = {"targets": targets, "left": float(ms), "total": float(ms)}

    # ---- 参数 ----
    def _ensure_params(self):
        if self._params:
            return
        m = self.model
        ids = m.GetParamIds()
        for i, pid in enumerate(ids):
            self._params[pid] = {
                "id": pid,
                "min": m.GetParamMinByIndex(i),
                "max": m.GetParamMaxByIndex(i),
                "def": m.GetParamDefaultByIndex(i),
                "value": m.GetParamValueByIndex(i),
                "cn": self._cn_names.get(pid) or "",
            }
        for pid in ids:
            self._alias[self._norm(pid)] = pid
            if pid.lower().startswith("param"):
                self._alias.setdefault(self._norm(pid[5:]), pid)
        for pid, cn in self._cn_names.items():
            if pid in self._params:
                self._alias.setdefault(self._norm(cn), pid)

    @staticmethod
    def _norm(name: str) -> str:
        return re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", str(name).lower())

    def resolve_param(self, name: str) -> str | None:
        self._ensure_params()
        raw = str(name).strip()
        key = self._norm(raw)
        if key in self._alias:
            return self._alias[key]
        # 中文名可能带全角空格/下划线与菜单标注不一致，再按中文原名兜底
        for pid, cn in self._cn_names.items():
            if cn == raw:
                return pid
        # 最后按「包含」模糊匹配，取最短的中文名（'嘴' → '嘴　张开和闭合'）
        cands = []
        for pid, cn in self._cn_names.items():
            ncn = self._norm(cn)
            if ncn and key and (ncn.startswith(key) or key in ncn):
                cands.append((len(ncn), pid))
        if cands:
            return sorted(cands)[0][1]
        return None

    def set_param(self, name: str, value: float, weight: float = 1.0) -> bool:
        pid = self.resolve_param(name)
        if not pid:
            return False
        info = self._params.get(pid) or {}
        lo, hi = info.get("min"), info.get("max")
        v = float(value)
        if lo is not None and hi is not None:
            v = max(lo, min(hi, v))
        # 双写：current 供本帧渲染，saved 供 Update 的 LoadParameters 复原，
        # 否则自动呼吸/眨眼会在下一帧把值抹回去（实测 ParamAngleY 会被清零）。
        try:
            self.model.SetSaveParamById(pid, v, float(weight))
        except Exception:
            pass
        self.model.SetParamById(pid, v, float(weight))
        return True

    def get_param(self, name: str) -> float | None:
        pid = self.resolve_param(name)
        if not pid:
            return None
        return float(self.model.GetParamValueById(pid))

    def param_table(self, offset: int = 0, limit: int = 0) -> dict:
        self._ensure_params()
        items = list(self._params.values())
        page = items[offset: offset + limit] if limit else items[offset:]
        return {
            "total": len(items),
            "offset": offset,
            "items": [{"id": v["id"], "cn": v["cn"], "min": round(v["min"], 4),
                       "max": round(v["max"], 4), "def": round(v["def"], 4),
                       "value": round(v["value"], 4)} for v in page],
            "next_offset": offset + len(page) if offset + len(page) < len(items) else None,
        }

    def search_params(self, query: str, limit: int = 5) -> list[dict]:
        self._ensure_params()
        terms = [t.strip() for t in re.split(r"[,;|、\n]+", query or "") if t.strip()]
        hits: dict[str, dict] = {}
        for term in terms:
            k = self._norm(term)
            if not k:
                continue
            n = 0
            for v in self._params.values():
                hay = self._norm(v["id"]) + "|" + self._norm(v["cn"])
                if k in hay:
                    hits.setdefault(v["id"], {"id": v["id"], "cn": v["cn"],
                                              "value": round(v["value"], 4)})
                    n += 1
                    if n >= limit:
                        break
        return list(hits.values())

    def reset_params(self):
        self._smooth = None
        self._anim = None
        self.expr_current = None
        self.post_params = {}
        try:
            self.model.ResetAllParameters()
        except Exception:
            pass

    # ---- 逐帧覆盖层（Update → 覆盖 → Draw） ----
    def _apply_overrides(self, dt: float = 0.016):
        m = self.model
        for pid, v in self._outfit_lock.items():
            try:
                m.SetParamById(pid, float(v))
            except Exception:
                pass
        for pid, v in self.post_params.items():
            try:
                m.SetParamById(pid, float(v))
            except Exception:
                pass
        self._apply_track(dt)
        for idx, op in self._part_override.items():
            try:
                m.SetPartOpacity(int(idx), float(op))
            except Exception:
                pass

    # ---- 鼠标跟随：分层指数逼近（原版 renderer.html 的 _trackTick） ----
    def set_track_target(self, params: dict | None):
        """目标值（每次鼠标动/姿势变化时由窗口层推送，30Hz 节流）。"""
        tgt = {}
        for k, v in (params or {}).items():
            pid = self.resolve_param(k) or str(k)
            try:
                tgt[pid] = float(v)
            except (TypeError, ValueError):
                continue
        self.track_target = tgt

    def track_values(self) -> dict:
        return dict(self.track_target)

    def _apply_track(self, dt: float):
        """每帧指数逼近目标。

        插值状态由**我们自己**保存（_track_cur），不回读模型参数：这套绑定的
        Update() 会在物理/呼吸之后改写 ParamAngleX 一类参数，回读拿到的是被
        改写过的值，拿它当起点会让跟随数值越滑越大（实测目标 16 会爬到 28、
        清零后也停在 25 回不来，正是"鼠标跟随不自然"的根因）。原版 JS 里
        getParamValue 拿到的是自己上一帧写进去的值，所以也用同一份自持状态。
        """
        t = self.track_target
        if not t:
            self._track_cur.clear()
            return
        ms = max(1.0, min(120.0, dt * 1000.0))
        for pid in list(t.keys()):
            tgt = float(t[pid])
            tau = TRACK_TAU.get(pid, TRACK_DEFAULT_TAU)
            a = 1.0 - math.exp(-ms / tau)
            cur = self._track_cur.get(pid, 0.0)
            nxt = cur + (tgt - cur) * a
            # 复位中且接近 0 → 精确落 0 并继续按住（原版 JS 每帧都写目标值，
            # 停写的话模型自身呼吸/物理会把这几个参数又带走 → 眼睛/头歪在一边）
            if tgt == 0.0 and abs(nxt) < 0.01:
                nxt = 0.0
            self._track_cur[pid] = nxt
            self._write_param(pid, nxt)

    def _write_param(self, pid: str, v: float):
        m = self.model
        try:
            m.SetSaveParamById(pid, float(v))
        except Exception:
            pass
        try:
            m.SetParamById(pid, float(v))
        except Exception:
            pass

    def set_post(self, name: str, value: float) -> bool:
        """逐帧覆盖参数（Update 之后写入，motion/物理改不掉它）。"""
        pid = self.resolve_param(name)
        if not pid:
            return False
        self.post_params[pid] = float(value)
        return True

    def drop_post(self, name_or_pid: str):
        pid = name_or_pid if name_or_pid in self.post_params else self.resolve_param(name_or_pid)
        self.post_params.pop(pid or "", None)

    def clear_post(self):
        self.post_params.clear()

    # ---- 换装：写一次 + 每帧压住（否则播个动作就穿回去了） ----
    def set_outfit(self, name: str, value: float) -> bool:
        pid = self.resolve_param(name)
        if not pid:
            return False
        self._outfit_lock[pid] = float(value)
        return True

    def clear_outfits(self):
        self._outfit_lock.clear()

    def outfit_lock(self) -> dict:
        return dict(self._outfit_lock)

    # ---- 部件：透明度覆盖（同样要每帧压住） ----
    # 实测结论（详见 docs/桌宠轻量插件方案.md §1.4）：live2d-py 1.1.1 上
    # per-part opacity 只有根节点（index 6）会真的清屏，其余部件的 drawable 全挂在
    # 根节点下，单独把某个部件透明度设 0 对画面没有任何影响；改 drawable 的
    # Multiply/Screen alpha 也被忽略。因此「隐藏部件」功能在原生绑定上不可实现，
    # 这三个方法仅保留为将来绑定升级后的接回点，UI 与 worker action 已移除。
    def hide_part(self, index: int) -> bool:
        ids = self.part_list()
        if not (0 <= int(index) < len(ids)):
            return False
        self._part_override[int(index)] = 0.0
        return True

    def show_part(self, index: int) -> bool:
        self._part_override.pop(int(index), None)
        try:
            self.model.SetPartOpacity(int(index), 1.0)
        except Exception:
            pass
        return True

    def clear_parts(self):
        self._part_override.clear()

    def hidden_parts(self) -> list:
        return sorted(self._part_override.keys())

    def part_label(self, index: int) -> str:
        try:
            ids = self.part_list()
            pid = ids[int(index)]
        except Exception:
            return str(index)
        return self._part_cn.get(pid) or pid

    def part_index(self, pid: str) -> int:
        try:
            return self.part_list().index(str(pid))
        except Exception:
            return -1

    def part_name(self, pid: str) -> str:
        return self._part_cn.get(str(pid)) or str(pid)

    # ---- 命中区 / 可见包围盒（避让与点选用） ----
    def canvas_size(self) -> tuple[float, float]:
        try:
            return tuple(float(v) for v in self.model.GetCanvasSizePixel())
        except Exception:
            pass
        try:
            return tuple(float(v) for v in self.model.GetCanvasSize())
        except Exception:
            return (float(self.width), float(self.height))

    def hit_part(self, px: float, py: float, top_only: bool = True) -> list:
        """窗口像素坐标 → 命中的部件 Id 列表（层级从上到下）。"""
        cw, ch = self.canvas_size()
        x = float(px) * cw / max(1.0, float(self.width))
        y = float(py) * ch / max(1.0, float(self.height))
        try:
            return list(self.model.HitPart(x, y, bool(top_only)) or [])
        except Exception:
            return []

    # ---- 几何：drawable 顶点/索引 → 屏幕像素 ----
    # 映射用 SDK 自己的 GetMvp()（列主序 4x4）：ndc = mvp * (x, y, 0, 1)，
    # 再换算成窗口像素。实测这样算出来的三角形覆盖率与回读 alpha 完全吻合
    # （alpha 像素 100% 被覆盖），所以点选/高亮都用它，不碰 SDK 那套对不上的命中测试。
    def _mvp_pts(self, x: float, y: float):
        m = self.model.GetMvp()
        nx = m[0] * x + m[4] * y + m[12]
        ny = m[1] * x + m[5] * y + m[13]
        return ((nx + 1.0) * 0.5 * self.width, (1.0 - (ny + 1.0) * 0.5) * self.height)

    def build_geom(self):
        """{drawableIndex: (屏幕顶点[(x,y)], 三角形[(a,b,c)], drawableId)}，按帧缓存。"""
        if self._tri_cache and self._tri_cache_frame == self._frames:
            return self._tri_cache
        out = {}
        try:
            ids = self.model.GetDrawableIds()
        except Exception:
            ids = []
        for i, did in enumerate(ids):
            try:
                vs = self.model.GetDrawableVertices(i)
                n = len(vs) // 2
                pts = [self._mvp_pts(vs[2 * k], vs[2 * k + 1]) for k in range(n)]
                idxs = self.model.GetDrawableIndices(i)
            except Exception:
                continue
            tris = []
            for k in range(0, len(idxs) - 2, 3):
                a, b, c = int(idxs[k]), int(idxs[k + 1]), int(idxs[k + 2])
                if max(a, b, c) < n:
                    tris.append((a, b, c))
            if pts and tris:
                out[i] = (pts, tris, did)
        self._tri_cache = out
        self._tri_cache_frame = self._frames
        return out

    def _alpha_arr(self):
        img = self.image
        if img is None or _np is None:
            return None
        try:
            a = img.convertToFormat(_QImage.Format_Alpha8)
            w, h, bpl = a.width(), a.height(), a.bytesPerLine()
            bits = a.constBits()
            bits.setsize(h * bpl)
            return _np.frombuffer(bits, dtype=_np.uint8, count=h * bpl).reshape(h, bpl)[:, :w]
        except Exception:
            return None

    def drawable_visible(self, i: int) -> bool:
        """顶点全在画面外 / 完全透明（换装变体、隐藏部件）的网格判为不可见。"""
        g = self.build_geom().get(int(i))
        if not g:
            return False
        pts, tris, _ = g
        arr = self._alpha_arr()
        if arr is None:
            return True
        W, H = self.width, self.height
        samples = []
        for tri in tris[:6]:
            ax, ay = pts[tri[0]]; bx, by = pts[tri[1]]; cx, cy = pts[tri[2]]
            samples.append(((ax + bx + cx) / 3.0, (ay + by + cy) / 3.0))
        for sx, sy in samples:
            x = int(round(sx)); y = int(round(sy))
            if 0 <= x < W and 0 <= y < H and arr[y, x] > 8:
                return True
        return False

    def pick(self, px: float, py: float, limit: int = 16,
             need_visible: bool = True) -> list[int]:
        """窗口像素 → 命中的 drawable 索引列表，**从上到下**（后画的在上层）。"""
        geom = self.build_geom()
        hits = []
        for i, (pts, tris, _did) in geom.items():
            xs = [p[0] for p in pts]; ys = [p[1] for p in pts]
            if max(xs) < px or min(xs) > px or max(ys) < py or min(ys) > py:
                continue
            for a, b, c in tris:
                ax, ay = pts[a]; bx, by = pts[b]; cx, cy = pts[c]
                d = (by - cy) * (ax - cx) + (cx - bx) * (ay - cy)
                if abs(d) < 1e-9:
                    continue
                u = ((by - cy) * (px - cx) + (cx - bx) * (py - cy)) / d
                v = ((cy - ay) * (px - cx) + (ax - cx) * (py - cy)) / d
                if u >= -0.02 and v >= -0.02 and u + v <= 1.02:
                    hits.append(i)
                    break
        hits.sort(reverse=True)
        if need_visible:
            hits = [i for i in hits if self.drawable_visible(i)]
        return hits[:limit]

    def drawable_id(self, i: int) -> str:
        g = self.build_geom().get(int(i))
        return g[2] if g else str(i)

    def drawable_bbox(self, i: int):
        g = self.build_geom().get(int(i))
        if not g:
            return None
        pts = g[0]
        xs = [p[0] for p in pts]; ys = [p[1] for p in pts]
        return (min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys))

    # ---- 隐藏部件（分层渲染 + 范围内覆盖）----
    # 引擎事实：drawable 级颜色接口是空实现（红/alpha=0 与基线逐像素一致），
    # 没有"这块网格别画"的开关；part 级 SetPartOpacity 才是唯一能改像素的接口。
    # 做法（实测可用、且不会把别的部件一起弄掉）：
    #   ① A = 正常画面；② B = 把该网格所属 part 压成 0 再画一遍（同一姿态）；
    #   ③ 只在被隐藏网格的三角形范围内，用 B 的像素覆盖 A（CompositionMode_Source）。
    # 于是这件"部件"消失、它下面的层照常透出来（原版折叠顶点的观感），
    # 而该三角形之外的一切（包括同一 part 里的其他网格）原样不动。
    def _ensure_fbo2(self):
        if getattr(self, "fbo2", None) is not None and self.fbo2.isValid():
            return self.fbo2
        from PyQt5.QtCore import QSize
        from PyQt5.QtGui import QOpenGLFramebufferObject, QOpenGLFramebufferObjectFormat
        fmt = QOpenGLFramebufferObjectFormat()
        fmt.setAttachment(QOpenGLFramebufferObject.CombinedDepthStencil)
        fmt.setInternalTextureFormat(0x8058)
        self.fbo2 = QOpenGLFramebufferObject(QSize(self.width, self.height), fmt)
        if not self.fbo2.isValid():
            self.fbo2 = None
            raise RuntimeError("第二块 FBO 创建失败")
        return self.fbo2

    def _draw_frame(self, fbo, parts_hidden=(), region=None):
        """在指定 FBO 上画一帧；`parts_hidden` 里的 part 临时把**乘算色 alpha** 压成 0。

        用乘算色而不是 part opacity：`GetPartMultiplyColor` 有读接口，能逐分量原样写回，
        不会像 opacity 那样把"模型自己藏着的部件"永久放出来（实测污染 5 像素 vs 13747）。
        alpha=0 由 `FrameworkShaders/FragShaderSrc*.frag` 里的 `discard` 补丁整片抠掉。
        `region=(x, y, w, h)` 时只留这一小块（探测时用，省内存也快）。
        """
        self.base.make_current()
        fbo.bind()
        _GL.glViewport(0, 0, self.width, self.height)
        _GL.glClearColor(0.0, 0.0, 0.0, 0.0)
        _GL.glClear(GL_COLOR_BUFFER_BIT | GL_DEPTH_BUFFER_BIT)
        saved = {}
        for pi in [int(x) for x in parts_hidden]:
            try:
                c = list(self.model.GetPartMultiplyColor(pi))
            except Exception:
                c = [1.0, 1.0, 1.0, 1.0]
            saved[pi] = c
            try:
                self.model.SetPartMultiplyColor(pi, c[0], c[1], c[2], 0.0)
            except Exception:
                pass
        self.model.Draw()
        img = fbo.toImage()
        if region is not None:
            x, y, w, h = region
            img = img.copy(int(x), int(y), max(1, int(w)), max(1, int(h)))
        else:
            img = img.copy()
        for pi, c in saved.items():
            try:
                self.model.SetPartMultiplyColor(pi, c[0], c[1], c[2], c[3])
            except Exception:
                pass
        fbo.release()
        return img

    @staticmethod
    def _np_alpha(img):
        if img is None or _np is None:
            return None
        try:
            a = img.convertToFormat(_QImage.Format_ARGB32)
            w, h, bpl = a.width(), a.height(), a.bytesPerLine()
            bits = a.constBits()
            bits.setsize(h * bpl)
            buf = _np.frombuffer(bits, dtype=_np.uint8, count=h * bpl).reshape(h, bpl)
            # 必须 copy：QImage 的像素缓冲在 `a` 回收后就失效，numpy 直接引用会随机读飞
            return buf[:, :w * 4].reshape(h, w, 4)[:, :, 3].copy()
        except Exception:
            return None

    @staticmethod
    def _alpha_diff_count(a, b) -> int:
        if a is None or b is None or a.shape != b.shape:
            return 1 << 30
        return int((_np.abs(a.astype(_np.int16) - b.astype(_np.int16)) > 8).sum())

    def _screen_tris(self, i: int) -> list:
        if self._st_cache_frame != self._frames:
            self._st_cache = {}
            self._st_cache_frame = self._frames
        key = int(i)
        if key in self._st_cache:
            return self._st_cache[key]
        tris = []
        try:
            vs = self.model.GetDrawableVertices(key)
            idxs = self.model.GetDrawableIndices(key)
        except Exception:
            vs, idxs = [], []
        n = len(vs) // 2
        pts = [self._mvp_pts(vs[2 * k], vs[2 * k + 1]) for k in range(n)]
        for k in range(0, len(idxs) - 2, 3):
            a, b, c = int(idxs[k]), int(idxs[k + 1]), int(idxs[k + 2])
            if max(a, b, c) < n:
                tris.append((pts[a], pts[b], pts[c]))
        self._st_cache[key] = tris
        return tris

    def _hidden_path(self):
        if self._path_cache_frame == self._frames and self._path_cache is not None:
            return self._path_cache
        from PyQt5.QtCore import QPointF, Qt
        from PyQt5.QtGui import QPainterPath, QPolygonF
        path = QPainterPath()
        path.setFillRule(Qt.WindingFill)
        for i in sorted(self._hidden_drawables):
            for pa, pb, pc in self._screen_tris(i):
                path.addPolygon(QPolygonF([QPointF(pa[0], pa[1]), QPointF(pb[0], pb[1]),
                                           QPointF(pc[0], pc[1])]))
        self._path_cache = path
        self._path_cache_frame = self._frames
        return path

    def _drawable_box(self, i: int):
        tris = self._screen_tris(i)
        if not tris:
            return None
        xs = [p[0] for t in tris for p in t]
        ys = [p[1] for t in tris for p in t]
        return (max(0, int(min(xs)) - 2), max(0, int(min(ys)) - 2),
                min(self.width, int(max(xs)) + 2), min(self.height, int(max(ys)) + 2))

    def _box_alpha(self, img, box):
        """只取包围盒那小块 alpha（避免每次都在整幅 1920×1032 上算，省内存也快）。"""
        if img is None:
            return None
        x0, y0, x1, y1 = box
        try:
            return self._np_alpha(img.copy(x0, y0, max(1, x1 - x0), max(1, y1 - y0))).copy()
        except Exception:
            return None

    # ---- 关闭背景：认布景所在的 part（分片探测，不占主线程整块时间）----
    # 优先走模型自带的「背景参数」开关（背景TMD / 背景切换 / 背景透明度 …），
    # 这类参数一压到最小，布景就整片消失，角色一动不动 —— 比压 part 干净得多。
    BG_PARAM_HINTS = ("背景", "布景", "场景", "background", "bg", "scene", "stage",
                      "haikei")
    BG_SWITCH_HINTS = ("tmd", "透明度", "不透明", "alpha", "开关", "切换", "显示",
                       "on", "off", "变场景", "出现")
    BG_SKIP_HINTS = ("hair", "发", "绳", "框", "头像", "透视", "模糊", "角度", "角度",
                     "左右", "上下", "移动", "缩放跟随")

    def bg_param_candidates(self) -> list:
        """列出可能关掉背景的参数（按"像不像开关"排序，只做候选，真假靠试渲染判）。"""
        try:
            self._ensure_params()
        except Exception:
            return []
        out = []
        for pid, p in self._params.items():
            s = ("%s %s" % (pid, p.get("cn") or "")).lower()
            if not any(k in s for k in self.BG_PARAM_HINTS):
                continue
            if any(k in s for k in self.BG_SKIP_HINTS):
                continue
            if not any(k in s for k in self.BG_SWITCH_HINTS):
                continue
            lo, hi = float(p["min"]), float(p["max"])
            if abs(hi - lo) < 1e-6:
                continue
            # 只试"开关型"参数（0/1、0/2 这种）；0..10、0..30 那种多半是状态机，
            # 强推另一头会把模型的脚本状态带歪（实测 tianlangxing_5 试完画面都不一样了）。
            if abs(hi - lo) > 2.01:
                continue
            # 两端各试一次：有的模型「背景透明度」越大越透（1 才关），有的越小越关，
            # 不能假设一端就是"关"。落在当前值上的那一端是空操作，直接跳过。
            cur = float(p["value"])
            for v in (lo, hi):
                if abs(v - cur) < 1e-6:
                    continue
                out.append({"id": pid, "cn": p.get("cn") or "", "value": v,
                            "min": lo, "max": hi, "def": float(p["def"])})
            if not any(abs(v - cur) >= 1e-6 for v in (lo, hi)):
                out.append({"id": pid, "cn": p.get("cn") or "", "value": lo,
                            "min": lo, "max": hi, "def": float(p["def"])})
        return out

    def bgp_job(self):
        """准备「哪个背景参数能关掉布景」的探测任务（分片跑，每片几帧）。"""
        if _np is None or self.image is None:
            return None
        cands = self.bg_param_candidates()
        if not cands:
            return {"done": True, "best": None, "cands": [], "pos": 0}
        base = self._np_alpha(self.image)
        if base is None:
            return None
        rows = _np.where(base > 8)
        if not len(rows[0]):
            return None
        y0, y1 = int(rows[0].min()), int(rows[0].max())
        x0, x1 = int(rows[1].min()), int(rows[1].max())
        h, w = y1 - y0 + 1, x1 - x0 + 1
        vis = int((base > 8).sum())
        my, mx = int(h * 0.28), int(w * 0.28)
        inside = _np.zeros((h, w), bool)
        inside[my:h - my, mx:w - mx] = True
        return {"done": False, "pos": 0, "cands": cands, "vis": vis,
                "base": base[y0:y1 + 1, x0:x1 + 1], "inside": inside,
                "region": (x0, y0, w, h), "best": None, "best_lost": 0}

    def bgp_step(self, job, budget: int = 2):
        """推进背景参数探测；返回 True = 结束（job["best"] 为 None 表示没有合适的参数）。"""
        if not job or job.get("done"):
            return True
        vis, region = job["vis"], job["region"]
        inside, base = job["inside"], job["base"]
        cands = job["cands"]
        while job["pos"] < len(cands) and budget > 0:
            cand = cands[job["pos"]]
            job["pos"] += 1
            budget -= 1
            pid, val = cand["id"], float(cand["value"])
            old = None
            try:
                old = float(self.model.GetParamValue(pid))
            except Exception:
                old = None
            img = None
            try:
                self._write_param(pid, val)
                img = self._np_alpha(self._draw_frame(self._ensure_fbo2(), (),
                                                     region=region))
            except Exception:
                img = None
            finally:
                if old is not None:
                    try:
                        self._write_param(pid, old)
                    except Exception:
                        pass
            if img is None:
                continue
            gone = (base > 8) & (img <= 8)
            lost = int(gone.sum())
            frac = float(lost) / max(1, vis)
            if frac < 0.12:
                continue
            inner_lost = int((gone & inside).sum())
            outer = 1.0 - float(inner_lost) / max(1, lost)
            if outer < 0.45:
                continue
            if lost > int(job["best_lost"]):
                job["best"] = {"id": pid, "cn": cand["cn"], "value": val,
                               "frac": round(frac, 3), "outer": round(outer, 3)}
                job["best_lost"] = lost
            if frac > 0.95:
                break
        if job["pos"] >= len(cands):
            job["done"] = True
            try:
                self._draw_frame(self._ensure_fbo2(), ())
            except Exception:
                pass
            return True
        return False

    def _write_param(self, pid: str, value: float):
        try:
            self.model.SetParamById(pid, float(value))
        except Exception:
            try:
                self.model.SetSaveParamById(pid, float(value))
            except Exception:
                pass

    def restore_param_default(self, pid: str):
        """把参数写回模型自带默认值并撤掉逐帧覆盖（关背景的反向操作）。"""
        self.post_params.pop(pid, None)
        try:
            self._ensure_params()
            dv = float(self._params[pid]["def"])
        except Exception:
            dv = None
        if dv is not None:
            self._write_param(pid, dv)
        return dv is not None

    # ---- 回退方案：参数方案没命中时，按 part 整层压掉布景 ----
    BG_MIN_FRAC = 0.15      # 一层至少带走 15% 的可见像素
    BG_MAX_FRAC = 0.85      # 超过 85% 说明这层是整个模型，不能当背景
    BG_MIN_OUTER = 0.72     # 消失像素至少 7 成落在画面外圈（角色在中间）
    BG_NAME_MIN_FRAC = 0.08 # 部件名本身就是背景（bj / bg / 背景 / 幕…）时放宽
    BG_NAME_MIN_OUTER = 0.55
    BG_MAX_PARTS = 3        # 一只模型最多叠几层布景
    BG_MAX_TOTAL = 0.88     # 叠起来不能超过这个比例，否则角色也没了
    BG_PART_NAME_HINTS = ("bj", "bg", "back", "beijing", "scene", "stage",
                          "floor", "diban", "背景", "布景", "幕", "场景", "底图")

    def bg_job(self):
        """准备「布景是哪个 part」的探测任务（参数方案没命中时的回退路）。"""
        return self._bg_part_job()

    def _bg_part_job(self):
        """准备「布景是哪个 part」的探测任务。

        判据同时看三条，缺一不可（实测三只模型才调出来的）：
          1. 压掉这层之后**角色还在**（25%~85% 的像素消失）；
          2. 消失的像素大部分落在画面外圈（内缩 28% 的中腹矩形之外）——
             布景铺在四周，角色占中间；
          3. 上面两条都满足就取消失最多的那层。
        只满足 1 的是"整个人没了"（符玄 89.7%）或"少了条袖子"（12%），
        只满足 2 的是 Haru 的身体层（59% 消失但外圈只占 32%）——都要拒掉。
        """
        if _np is None or self.image is None:
            return None
        base = self._np_alpha(self.image)
        if base is None:
            return None
        rows = _np.where(base > 8)
        if not len(rows[0]):
            return None
        y0, y1 = int(rows[0].min()), int(rows[0].max())
        x0, x1 = int(rows[1].min()), int(rows[1].max())
        h, w = y1 - y0 + 1, x1 - x0 + 1
        vis = int((base > 8).sum())
        if vis < 64 or h < 8 or w < 8:
            return None
        # 中腹矩形：外圈 = 布景带
        my, mx = int(h * 0.28), int(w * 0.28)
        inside = _np.zeros((h, w), bool)
        inside[my:h - my, mx:w - mx] = True
        try:
            n = int(self.model.GetPartCount())
        except Exception:
            n = 0
        if n <= 0:
            return None
        return {"done": False, "pos": 0, "n": n, "vis": vis,
                "base": base[y0:y1 + 1, x0:x1 + 1],
                "inside": inside,
                "region": (x0, y0, w, h),
                "cands": [], "best": None, "best_lost": 0}

    def _bg_part_name(self, pi: int) -> str:
        try:
            return str(self.model.GetPartId(int(pi)) or "")
        except Exception:
            return ""

    def _pick_bg_parts(self, job):
        """从探测结果里挑「布景层」：可以叠多层，但不许把角色带走。"""
        cands = job.get("cands") or []
        if not cands:
            return None
        # 排序：背景味重的优先；同名分按"消失得多 + 偏外圈"排
        cands.sort(key=lambda c: (c["score"], c["frac"]), reverse=True)
        picked, union, total = [], None, 0.0
        for c in cands:
            if len(picked) >= self.BG_MAX_PARTS:
                break
            if total + c["frac"] > self.BG_MAX_TOTAL:
                continue
            if union is not None:
                ov = float((c["gone"] & union).sum()) / max(1, c["lost"])
                if ov > 0.55:        # 和已选的几乎是同一片区域，重复了
                    continue
                union = union | c["gone"]
            else:
                union = c["gone"].copy()
            picked.append(c["pi"])
            total += c["frac"]
            if total >= 0.62:        # 已经带走大半，够干净了，不再往里加
                break
        if not picked:
            return None
        # 合并验证一次：叠起来别把角色也带走
        try:
            img = self._np_alpha(self._draw_frame(self._ensure_fbo2(), picked,
                                                 region=job["region"]))
        except Exception:
            img = None
        if img is not None:
            gone = (job["base"] > 8) & (img <= 8)
            lost = int(gone.sum())
            frac = float(lost) / max(1, job["vis"])
            inner = int((gone & job["inside"]).sum())
            outer = 1.0 - float(inner) / max(1, lost)
            if frac > 0.92 or outer < 0.55:
                # 叠过头了（角色被带走）：只留排第一的那层
                picked = picked[:1]
        return picked

    def bg_step(self, job, budget: int = 3):
        """推进背景探测。返回 True = 结束（job["best"] 是 part 列表或 None）。"""
        if not job or job.get("done"):
            return True
        vis, region, inside = job["vis"], job["region"], job["inside"]
        while job["pos"] < job["n"] and budget > 0:
            pi = int(job["pos"])
            job["pos"] += 1
            budget -= 1
            img = None
            try:
                img = self._np_alpha(self._draw_frame(self._ensure_fbo2(), [pi],
                                                     region=region))
            except Exception:
                img = None
            if img is None:
                continue
            gone = (job["base"] > 8) & (img <= 8)
            lost = int(gone.sum())
            if lost < 8:
                continue
            frac = float(lost) / max(1, vis)
            if frac > self.BG_MAX_FRAC:
                continue
            inner_lost = int((gone & inside).sum())
            outer = 1.0 - float(inner_lost) / max(1, lost)
            name = self._bg_part_name(pi).lower()
            named = any(h in name for h in self.BG_PART_NAME_HINTS)
            min_frac = self.BG_NAME_MIN_FRAC if named else self.BG_MIN_FRAC
            min_outer = self.BG_NAME_MIN_OUTER if named else self.BG_MIN_OUTER
            if frac < min_frac or outer < min_outer:
                continue
            score = frac * outer + (0.12 if named else 0.0)
            job["cands"].append({"pi": pi, "lost": lost, "frac": frac,
                                 "outer": outer, "name": name,
                                 "score": score, "gone": gone})
            if lost > int(job["best_lost"]):
                job["best_lost"] = lost
        if job["pos"] >= job["n"]:
            job["done"] = True
            job["best"] = self._pick_bg_parts(job)
            try:
                self._draw_frame(self._ensure_fbo2(), ())   # 刷回 uniform
            except Exception:
                pass
            return True
        return False

    def set_background_off(self, on: bool, parts=None):
        """开关背景；`parts` 为空时只认已经探测好的结果（不再现场扫描）。"""
        if parts is not None:
            self._bg_parts = [int(p) for p in parts]
        self._bg_off = bool(on) and bool(self._bg_parts)
        return self._bg_off

    @property
    def background_off(self) -> bool:
        return bool(self._bg_off)

    @property
    def bg_parts_list(self) -> list:
        return list(self._bg_parts)

    def probe_job(self, i: int, hint_parts=None, scan_all: bool = True,
                  min_cover: float = 0.55):
        """准备一次"这块网格归哪层 part"的探测任务（不阻塞：由窗口按定时器分片跑）。"""
        key = int(i)
        cache = getattr(self, "_part_cache", None)
        if cache is None:
            cache = self._part_cache = {}
        if key in cache:
            return {"done": True, "best": cache[key], "i": key}
        if _np is None or self.image is None:
            return None
        box = self._drawable_box(key)
        if not box:
            return None
        base = self._box_alpha(self.image, box)
        if base is None:
            return None
        vis = int((base > 8).sum())
        if vis < 8:
            return None
        try:
            n = int(self.model.GetPartCount())
        except Exception:
            n = 0
        order = []
        for pi in (hint_parts or []):
            pi = int(pi)
            if 0 <= pi < n and pi not in order:
                order.append(pi)
        if scan_all:
            order += [p for p in range(n) if p not in order]
        order = order[:40]          # 最多探 40 层：再多也不会更快找到，只是白花时间
        return {"done": False, "i": key, "box": box, "base": base, "vis": vis,
                "order": order, "pos": 0, "best": None, "min_cover": min_cover}

    def probe_step(self, job, budget: int = 5):
        """把任务往前推最多 budget 块 part。返回 True 表示已结束（job["best"] 可能为 None）。"""
        if not job or job.get("done"):
            return True
        box, base, vis = job["box"], job["base"], job["vis"]
        min_cover = job["min_cover"]
        order = job["order"]
        while job["pos"] < len(order) and budget > 0:
            pi = int(order[job["pos"]])
            job["pos"] += 1
            budget -= 1
            img = None
            try:
                x0, y0, x1, y1 = box
                img = self._np_alpha(self._draw_frame(
                    self._ensure_fbo2(), [pi], region=(x0, y0, x1 - x0, y1 - y0)))
            except Exception:
                img = None
            if img is None or img.shape != base.shape:
                continue
            lost = int(((base > 8) & (img <= 8)).sum())
            if lost < 8:
                continue
            cover = float(lost) / max(1, vis)
            if cover < min_cover:
                continue
            best = job["best"]
            if best is None or cover > best[1]:
                job["best"] = (pi, cover, int(lost))
            if cover >= 0.98:
                break
        if job["pos"] >= len(order) or (job["best"] and job["best"][1] >= 0.98):
            job["done"] = True
            try:
                self._draw_frame(self._ensure_fbo2(), ())    # 刷回 uniform
            except Exception:
                pass
            cache = getattr(self, "_part_cache", None)
            if cache is not None:
                cache[int(job["i"])] = job["best"]
            return True
        return False

    def hit_parts_at(self, px: float, py: float) -> list:
        """点击点下命中的 part Id（接口收窗口像素坐标，画布坐标会返回空）。"""
        try:
            return [int(p) for p in (self.model.HitPart(float(px), float(py), False) or [])]
        except Exception:
            return []

    def ensure_hidden_parts(self, scan_all: bool = False):
        """只补"缓存里已经有 part 映射"的隐藏网格；没有映射的这次先不合成（绝不现场扫）。"""
        pm = getattr(self, "_part_map", None)
        if pm is None:
            pm = self._part_map = {}
        cache = getattr(self, "_part_cache", None) or {}
        for i in list(self._hidden_drawables):
            if i in pm:
                continue
            res = cache.get(int(i))
            if res:
                pm[i] = int(res[0])
        return pm

    def _path_for(self, drawables) -> "QPainterPath":
        from PyQt5.QtCore import QPointF, Qt
        from PyQt5.QtGui import QPainterPath, QPolygonF
        path = QPainterPath()
        path.setFillRule(Qt.WindingFill)
        for i in sorted(drawables):
            for pa, pb, pc in self._screen_tris(int(i)):
                path.addPolygon(QPolygonF([QPointF(pa[0], pa[1]), QPointF(pb[0], pb[1]),
                                           QPointF(pc[0], pc[1])]))
        return path

    def _hidden_compose(self):
        """被隐藏网格的观感合成。

        · 已经解析出 part 的：A + B（B 里该 part 的乘算色压 0）只在网格三角形内覆盖，
          于是这块消失、它下面的层照常可见；
        · 还没解析出 part（探测没跑完 / 找不到）：直接把这几个三角形抠成透明，
          保证"点了就真的藏掉"，不会静默失败。
        """
        if self.image is None or not self._hidden_drawables:
            return
        from PyQt5.QtGui import QPainter
        from PyQt5.QtCore import Qt
        pm = self.ensure_hidden_parts(scan_all=False)
        erase_all = (os.environ.get("PET_HIDE_MODE", "").strip().lower() == "erase")
        mapped = [] if erase_all else [i for i in self._hidden_drawables if int(i) in pm]
        unmapped = self._hidden_drawables if erase_all else [
            i for i in self._hidden_drawables if int(i) not in pm]
        a_img = self.image.copy()
        pnt = QPainter(a_img)
        try:
            pnt.setRenderHint(QPainter.Antialiasing, False)
            if mapped:
                parts = sorted({int(pm[int(i)]) for i in mapped})
                b_img = self._draw_frame(self._ensure_fbo2(), parts)
                path = self._path_for(mapped)
                if not path.isEmpty():
                    pnt.save()
                    pnt.setClipPath(path)
                    pnt.setCompositionMode(QPainter.CompositionMode_Source)
                    pnt.drawImage(0, 0, b_img)
                    pnt.restore()
            if unmapped:
                path = self._path_for(unmapped)
                if not path.isEmpty():
                    pnt.save()
                    pnt.setClipPath(path)
                    pnt.setCompositionMode(QPainter.CompositionMode_Clear)
                    pnt.fillRect(a_img.rect(), Qt.transparent)
                    pnt.restore()
        finally:
            pnt.end()
        self.image = a_img

    def set_drawable_hidden(self, i: int, hidden: bool = True):
        idx = int(i)
        if hidden:
            self._hidden_drawables.add(idx)
        else:
            self._hidden_drawables.discard(idx)
            getattr(self, "_part_map", {}).pop(idx, None)
        self._path_cache_frame = -1

    def hidden_drawables(self) -> list[int]:
        return sorted(self._hidden_drawables)

    def hidden_part_of(self, i: int):
        return getattr(self, "_part_map", {}).get(int(i))

    def clear_hidden(self):
        self._part_map = {}
        self._hidden_drawables.clear()
        self._part_cache = {}
        self._path_cache_frame = -1

    # ---- 高亮覆盖层（原版样式：0x4da3ff 填充 0.16 + 描边 0.95 ≈ 2px） ----
    def set_overlay_drawables(self, indexes):
        tris, edges = [], []
        for i in list(indexes or []):
            g = self.build_geom().get(int(i))
            if not g:
                continue
            pts, idxlist, _ = g
            for a, b, c in idxlist:
                pa, pb, pc = pts[a], pts[b], pts[c]
                tris.append((pa, pb, pc))
                edges.append((pa, pb)); edges.append((pb, pc)); edges.append((pc, pa))
        self._overlay_tris = tris
        self._overlay_edges = edges

    def clear_overlay(self):
        self._overlay_tris = []
        self._overlay_edges = []

    def overlay_count(self) -> int:
        return len(self._overlay_tris)

    def _draw_overlay(self):
        """在 Draw 之后把高亮三角形画进同一个 FBO（像素坐标 → NDC）。"""
        if not self._overlay_tris:
            return
        try:
            from OpenGL import GL
        except Exception:
            return
        col = self._overlay_style
        r, g, b = col[0] / 255.0, col[1] / 255.0, col[2] / 255.0
        try:
            # GL 状态要按原样存回去：SDK 每帧不一定重设状态，
            # 一次 disable(gDepthTest) 就会让后续帧的绘制顺序/混合变样（实测整幅画都变）。
            st = {
                "depth": bool(GL.glIsEnabled(GL.GL_DEPTH_TEST)),
                "blend": bool(GL.glIsEnabled(GL.GL_BLEND)),
                "scissor": bool(GL.glIsEnabled(GL.GL_SCISSOR_TEST)),
                "cull": bool(GL.glIsEnabled(GL.GL_CULL_FACE)),
                "lw": float(GL.glGetFloatv(GL.GL_LINE_WIDTH) or 1.0),
            }
            GL.glDisable(GL.GL_DEPTH_TEST)
            GL.glDisable(GL.GL_SCISSOR_TEST)
            GL.glDisable(GL.GL_CULL_FACE)
            GL.glEnable(GL.GL_BLEND)
            GL.glBlendFunc(GL.GL_SRC_ALPHA, GL.GL_ONE_MINUS_SRC_ALPHA)
            # SDK 画完不会解绑 program：不 glUseProgram(0) 的话固定管线调用会被
            # 它的片元着色器接管，整屏糊成白色（实测踩过）。
            GL.glUseProgram(0)
            GL.glMatrixMode(GL.GL_PROJECTION)
            GL.glPushMatrix()
            GL.glLoadIdentity()
            GL.glOrtho(0, self.width, self.height, 0, -1, 1)
            GL.glMatrixMode(GL.GL_MODELVIEW)
            GL.glPushMatrix()
            GL.glLoadIdentity()
            # 填充
            GL.glColor4f(r, g, b, float(col[3]))
            GL.glBegin(GL.GL_TRIANGLES)
            for pa, pb, pc in self._overlay_tris:
                for p in (pa, pb, pc):
                    GL.glVertex3f(float(p[0]), float(p[1]), 0.0)
            GL.glEnd()
            # 描边（线宽按原版 2.0 / |scale| 换算后≈2px）
            GL.glColor4f(r, g, b, float(col[4]))
            GL.glLineWidth(max(1.0, float(col[5])))
            GL.glBegin(GL.GL_LINES)
            for pa, pb in self._overlay_edges:
                GL.glVertex3f(float(pa[0]), float(pa[1]), 0.0)
                GL.glVertex3f(float(pb[0]), float(pb[1]), 0.0)
            GL.glEnd()
            GL.glMatrixMode(GL.GL_MODELVIEW)
            GL.glPopMatrix()
            GL.glMatrixMode(GL.GL_PROJECTION)
            GL.glPopMatrix()
            GL.glMatrixMode(GL.GL_MODELVIEW)
            # ---- 还原状态 ----
            GL.glLineWidth(st["lw"] or 1.0)
            if st["depth"]:
                GL.glEnable(GL.GL_DEPTH_TEST)
            else:
                GL.glDisable(GL.GL_DEPTH_TEST)
            if st["blend"]:
                GL.glEnable(GL.GL_BLEND)
            else:
                GL.glDisable(GL.GL_BLEND)
            if st["scissor"]:
                GL.glEnable(GL.GL_SCISSOR_TEST)
            else:
                GL.glDisable(GL.GL_SCISSOR_TEST)
            if st["cull"]:
                GL.glEnable(GL.GL_CULL_FACE)
            else:
                GL.glDisable(GL.GL_CULL_FACE)
        except Exception:
            pass

    def silhouette_points(self, n: int = 6, seed: int = 0):
        """在可见剪影里取 n 个互不重合的点（画布归一化坐标，用于双击热区）。"""
        arr = self._alpha_arr()
        if arr is None:
            return []
        W, H = self.width, self.height
        ys, xs = _np.nonzero(arr > 60)
        if not len(xs):
            return []
        out = []
        min_d = max(14.0, min(W, H) / 9.0)
        step = max(1, len(xs) // 400)
        start = (seed * 37) % max(1, step)
        for k in range(start, len(xs), step):
            x, y = float(xs[k]), float(ys[k])
            if all((x - ox) ** 2 + (y - oy) ** 2 >= min_d ** 2 for ox, oy in out):
                out.append((x, y))
                if len(out) >= n:
                    break
        return [(x / W, y / H) for x, y in out]

    def alpha_bbox(self, thresh: int = 20) -> tuple[int, int, int, int] | None:
        """当前帧 alpha>thresh 的包围盒 (x, y, w, h)，单位=渲染像素。"""
        img = self.image
        if img is None or _np is None:
            return None
        try:
            a = img.convertToFormat(_QImage.Format_Alpha8)
            w, h, bpl = a.width(), a.height(), a.bytesPerLine()
            bits = a.constBits()
            bits.setsize(h * bpl)
            arr = _np.frombuffer(bits, dtype=_np.uint8, count=h * bpl).reshape(h, bpl)[:, :w]
            mask = arr > int(thresh)
            cols = mask.any(axis=0)
            rows = mask.any(axis=1)
            if not bool(rows.any()):
                return None
            x0 = int(_np.argmax(cols))
            x1 = int(w - 1 - _np.argmax(cols[::-1]))
            y0 = int(_np.argmax(rows))
            y1 = int(h - 1 - _np.argmax(rows[::-1]))
            return (x0, y0, x1 - x0 + 1, y1 - y0 + 1)
        except Exception:
            return None


    # ---- 动作 ----
    def motion_list(self) -> list[dict]:
        out = []
        try:
            motions = self.model.GetMotions()
        except Exception:
            motions = {}
        for group, arr in (motions or {}).items():
            for idx, item in enumerate(arr or []):
                f = str((item or {}).get("File") or "")
                name = os.path.basename(f)
                for suffix in (".motion3.json", ".motion.json", ".mtn"):
                    if name.endswith(suffix):
                        name = name[: -len(suffix)]
                        break
                if not name:
                    name = "%s#%d" % (group or "motion", idx)
                out.append({
                    "group": group, "index": idx, "name": name,
                    "sound": (item or {}).get("Sound") or "",
                    "label": ("%s/%s" % (group, name)) if group else name,
                })
        for key, a in BUILTIN_ANIM.items():
            out.append({"group": "builtin", "index": -1, "name": key,
                        "sound": "", "label": key, "cn": a["label"], "builtin": True})
        return out

    def find_motion(self, key: str) -> tuple[str, int] | None:
        key = (key or "").strip()
        for m in self.motion_list():
            for cand in (m["label"], m["name"], m.get("cn"), "%s#%d" % (m["group"], m["index"])):
                if cand and key == str(cand):
                    return m["group"], m["index"]
        return None

    def play_motion(self, key: str, priority: int = 2, loop: bool = False,
                    on_finish=None) -> dict:
        key = (key or "").strip()
        builtin = None
        for k, a in BUILTIN_ANIM.items():
            if key in (k, a["label"]):
                builtin = k
                break
        if builtin:
            a = BUILTIN_ANIM[builtin]
            self._anim = {"params": a["params"], "values": a["values"],
                          "interval": a["interval"], "t": 0.0, "latch": {},
                          "repeat": -1 if loop else 0}
            return {"ok": True, "builtin": True, "name": builtin,
                    "cn": a["label"], "loop": bool(loop), "sound": ""}
        found = self.find_motion(key)
        if not found:
            return {"ok": False, "error": "未知动作：%s" % key,
                    "animations": [m["label"] for m in self.motion_list()]}
        group, idx = found
        self._anim = None          # 自带动画优先，停掉内置关键帧
        self._loop = bool(loop)
        self._loop_key = key

        def _cb(g, n):
            if self._loop:
                try:
                    self.model.StartMotion(g, n, priority)
                except Exception:
                    pass
                return
            self._play_idle()
            if on_finish:
                on_finish(g, n)

        self.model.StartMotion(group, idx, int(priority), None, _cb)
        return {"ok": True, "group": group, "index": idx, "name": key,
                "sound": self.motion_sound(group, idx)}

    def _play_idle(self):
        groups = self.model.GetMotionGroups() or {}
        cand = [g for g in groups if "idle" in str(g).lower()]
        if not cand:
            return
        try:
            self.model.StartMotion(cand[0], 0, 1)
        except Exception:
            pass

    def stop_motions(self):
        self._anim = None
        try:
            self.model.StopAllMotions()
        except Exception:
            pass

    def motion_sound(self, group: str, index: int) -> str:
        try:
            rel = self.model.GetMotionSound(group, index)
        except Exception:
            return ""
        if not rel:
            return ""
        return str((Path(self.model_path).parent / rel).resolve())

    # ---- 表情 ----
    def model_expressions(self) -> list[str]:
        try:
            return list(self.model.GetExpressions() or [])
        except Exception:
            return []

    def expression_list(self) -> list[str]:
        """模型自带表情；一个都没有时退回 8 个内置预设（与旧版行为一致）。"""
        names = self.model_expressions()
        return names if names else list(BUILTIN_EXPR.keys())

    def set_expression(self, name: str, fade_ms: float = -1.0) -> dict:
        name = (name or "").strip()
        if name in ("none", ""):
            prev = self.expr_current
            self.expr_current = None
            try:
                self.model.ResetExpression()
            except Exception:
                pass
            # 原版清空表情时是把表情参数「平滑回 getParamDefault」，不是硬归零，
            # 所以这里只回退内置表情写过的那几个参数，别顺手抹掉用户/跟随压的值。
            if prev in BUILTIN_EXPR:
                self._ensure_params()
                targets = {}
                for k in BUILTIN_EXPR[prev]["params"]:
                    pid = self.resolve_param(k) or k
                    if pid in self._params:
                        targets[pid] = self._params[pid]["def"]
                if targets:
                    self.smooth_set(targets, 320)
            self.set_auto_blink(True)
            return {"ok": True, "expression": None}

        model_names = self.model_expressions()
        if name in model_names:
            self.expr_current = name
            self.model.SetExpression(name, fade_ms)
            return {"ok": True, "expression": name}

        builtin = None
        for k, p in BUILTIN_EXPR.items():
            if name in (k, p["label"]):
                builtin = k
                break
        if builtin is None:
            return {"ok": False, "error": "没有该表情",
                    "expressions": self.expression_list()}
        preset = BUILTIN_EXPR[builtin]
        try:
            self.model.ResetExpression()
        except Exception:
            pass
        self.smooth_set(preset["params"], 320 if fade_ms < 0 else int(fade_ms))
        self.set_auto_blink(not preset["blink_free"])
        self.expr_current = builtin
        return {"ok": True, "expression": builtin, "cn": preset["label"], "builtin": True}

    def set_auto_blink(self, on: bool):
        try:
            self.model.SetAutoBlink(bool(on))
        except Exception:
            pass

    # ---- 部件 ----
    def part_list(self) -> list[str]:
        try:
            return list(self.model.GetPartIds() or [])
        except Exception:
            return []

    def set_part_opacity(self, index: int, opacity: float) -> bool:
        try:
            self.model.SetPartOpacity(int(index), max(0.0, min(1.0, float(opacity))))
            return True
        except Exception:
            return False

    # ---- 命中（由画面 alpha 直接判） ----
    def alpha_at(self, x: int, y: int) -> int:
        if self.image is None:
            return 0
        x = min(self.width - 1, max(0, int(x)))
        y = min(self.height - 1, max(0, int(y)))
        return self.image.pixelColor(x, y).alpha()

    def close(self):
        try:
            self.model.DestroyRenderer()
        except Exception:
            pass
        self.image = None



