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

# ---- 自动 idle 现场轨迹（排查"某模型 idle 不回来"，默认开，只在状态变化时写一行）----
_IDLE_TRACE_ON = os.environ.get("PET_IDLE_TRACE", "1") != "0"
_idle_trace_fh = None


def idle_trace(*parts):
    """把自动 idle 的关键状态写进 `_idle_trace.log`（>512KB 自动轮换）。"""
    global _idle_trace_fh
    if not _IDLE_TRACE_ON:
        return
    try:
        if _idle_trace_fh is None:
            p = PLUGIN_DIR / "_idle_trace.log"
            if p.exists() and p.stat().st_size > 512 * 1024:
                p.replace(p.with_suffix(".log.old"))
            _idle_trace_fh = open(p, "a", encoding="utf-8", buffering=1)
        _idle_trace_fh.write("[%s] %s\n" % (time.strftime("%H:%M:%S"),
                                           " ".join(str(x) for x in parts)))
    except Exception:
        pass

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

# 动作接管姿态时的入场时长（ms）：内置动画从"动作开始那一刻的实际姿态"淡入到
# 关键帧值，而不是第一帧直接瞬跳。跟随在动作期间让路（见 _apply_track），
# 所以这一段的连续性全靠这个权重；交叉区间内动作与旧姿态按 easeInOutQuad 混合。
ANIM_FADE_MS = 240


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
        # 自动 idle：原版 pixi 的 MotionManager 第一帧就 startRandomMotion(groups.idle)，
        # 每播完一段再随机续播（见 _idle_tick / kick_idle）。没有 idle 组的模型
        # 还要看默认组（"" / Default）里有没有 idle.motion3.json（碧蓝系基本都在那儿），
        # 真的一段 idle 都没有（deyizhi_3 这类）才保持 _idle_on=False，只留呼吸/物理。
        self._idle_group, self._idle_index = self._pick_idle_target()
        # 默认组的组名是空串，不能用 bool(组名) 判在不在，以索引/组名任一有效为准
        self._idle_on = bool(self._idle_group) or self._idle_index is not None
        self._idle_want_t = None     # 自家 motion 结束回调（onFinish）的时刻，用于兜底补 idle
        self._freeze_last = False
        idle_trace("load", Path(self.model_path).name, "on=%s" % self._idle_on,
                   "group=%r" % (self._idle_group,), "index=%r" % (self._idle_index,))
        self._idle_last = 0.0        # 上一次起 idle 的时刻（防同帧反复试起）
        self._anim = None            # 内置动画关键帧状态
        self._smooth = None          # 参数平滑状态
        # 动作让路：模型自带动画在播时置 True（内置动画看 _anim 非空）。
        # 动作与跟随写的是同一批参数（ParamAngleX/Y/Z、ParamEyeBallX/Y、ParamBodyAngleX/Z），
        # 两路每帧互相覆盖就是"模型抖动"的根因，所以动作期间跟随整层让路（见 _apply_track）。
        self._manual_motion = False
        self._track_yielded = False  # 让路中；恢复那一帧要重锚定基座，避免突跳
        self._track_soft = 0.0       # 恢复后的软起剩余时长（ms），步长从 0 加速到全速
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
        self._track_base: dict[str, float] = {}   # 跟随基座（写 saved，下一帧不会被清掉）
        self._overlay_tris: list = []          # 屏幕像素坐标三角形 (fill)
        self._overlay_edges: list = []         # 屏幕像素坐标线段 (outline)
        self._overlay_style = (0x4d, 0xa3, 0xff, 0.06, 1.0, 1.4)   # (r,g,b, 填充a, 线a, 线宽)
        self._overlay_quantile = 0.85     # 只保留面积 ≥ 本层该分位的三角形（越大越稀疏）
        self._last_peel = (0, 0, 0)       # 上次 peel 的 (候选数, 探测次数, 层数)，只给日志看
        self._tri_cache: dict[int, list] = {}
        self._tri_cache_frame = -1
        # alpha 数组缓存（帧序号+尺寸）：返回给调用方的必须是自持内存的副本
        self._alpha_cache = None
        self._alpha_key = None
        self._img_seq = 0            # 帧序号，每帧自增、不清零
        self._prog = None
        # ---- 隐藏部件：官方 SetPartOpacity(部件索引, 0.0) ----
        # 实测（live2d-py 1.1.1 / Cubism 5-r.5）：部件透明度**必须在 Update 之前写**，
        # SDK 会在 Update 里把部件透明度沿层级乘进 drawable；写在 Update 之后只有
        # 43/103 个"网格直接挂在部件下"的叶部件见效，其余对画面零影响 —— 旧实现
        # 点选隐藏"没反应 / 只抠掉一小块"的根因就在这里。
        self._hidden_parts: set[int] = set()
        # 冻结态下不用每帧 Update：只有"部件显隐/透明度变了"才 Update 一次把新值传播
        # 下去（实测传播一次之后纯 Draw 能一直保持，而每帧 Update(0.001) 会让姿态
        # 以 6% 速度缓慢漂走，点选点久了模型会自己动）。
        self._part_sig = None
        # 点选时"这一层会消失的那片像素"（bool 掩码，窗口像素尺寸）。只当**归属判定**
        # 用：把掩码和每个 drawable 的三角形质心一比，就知道哪些网格属于这个部件。
        # 预览不再涂掩码（整片半透明蓝看不出结构），改成画这些网格的三角线框。
        self._overlay_mask = None
        self._pick_masks: dict[int, object] = {}
        self._pick_drawables: dict[int, list] = {}
        self._pick_scores = None          # 同一点各层的归属分数（一次遍历算好缓存）
        self._overlay_ids: list = []      # 当前高亮的是哪几个 drawable
        self._overlay_wh = (0, 0)         # 线框是按哪个尺寸算的（缩放后要重算）
        self._attr_geom_cache = None      # 归属判定用的全模型几何快照
        self._attr_geom_key = None
        try:
            self._attr_uv = _np.random.default_rng(11).random((512, 2)).astype(_np.float32)
        except Exception:
            self._attr_uv = None
        # ---- 关闭背景：把布景所在的 part 整层压掉（布景在最底层，整层去掉最干净）----
        self._bg_off = False
        self._bg_parts: list[int] = []
        self._bg_job = None
        self.fbo2 = None
        self._fps = 0.0
        self._frames = 0
        self._t0 = time.perf_counter()
        # 不在这里起 idle：原版是"第一帧 update 里 shouldRequestIdleMotion 成立"才起，
        # 交给 step() 的第一帧 `_idle_tick` 做，避免 Update 之前起两段被 SDK 拒。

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

    def _build_fbo(self, with_probe: bool = True):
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
        # `with_probe=False` 用于滚轮缩放的中间帧：那块 1~2ms 的分配留给动画停下后再补，
        # 动画期间只要一条 FBO 就够（它会按需懒建，见 _ensure_fbo2）。
        self.fbo2 = None
        if with_probe:
            try:
                self._ensure_fbo2()
            except Exception:
                self.fbo2 = None

    def resize(self, width: int, height: int, with_probe: bool = True):
        width, height = max(64, int(width)), max(64, int(height))
        if (width, height) == (self.width, self.height):
            return
        self.width, self.height = width, height
        self.model.Resize(width, height)
        self._build_fbo(with_probe=with_probe)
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
        if self.freeze != self._freeze_last:          # 冻结态进出也记一笔（idle 会因此停）
            self._freeze_last = self.freeze
            idle_trace("freeze=", self.freeze)
        self.base.make_current()
        self.fbo.bind()
        _GL.glViewport(0, 0, self.width, self.height)
        _GL.glClearColor(0.0, 0.0, 0.0, 0.0)
        _GL.glClear(GL_COLOR_BUFFER_BIT | GL_DEPTH_BUFFER_BIT)
        d = max(1.0 / 240.0, min(0.05, dt))
        # 部件透明度要在 Update 之前落笔：SDK 只有在这一步才会把部件透明度沿层级
        # 乘进 drawable 的不透明度。这就是官方 SetPartOpacity(部件id, 0.0) 的正确用法。
        self._apply_part_opacity()
        if not self.freeze:
            self._idle_tick()
            self.model.Update(d)
            # 顺序照搬原版 JS ticker：模型 update 之后才写参数/动作，
            # motion、物理、自动呼吸都已经算完，这里写进去的才是最终值。
            self._advance_anim(dt)
            self._advance_smooth(dt)
            self._apply_overrides(dt)
            self._apply_anim_last()   # 动画帧最后落笔，压过跟随/补间（原版流式优先级最高）
        else:
            # 冻结姿态（部件点选）：不 Update 时部件透明度传不到 drawable，会"点了没反应"；
            # 但每帧都 Update(0.001) 会让姿态每秒漂 6%（点选点久了模型自己动起来）。
            # 折中：只在"显隐集合/透明度覆盖"变化的那一帧 Update 一次，之后纯 Draw ——
            # 实测传播一次即可长时间保持，纯 Draw 连画帧间差为 0。
            sig = (tuple(sorted(self._hidden_parts)),
                   tuple(sorted((int(k), round(float(v), 4))
                                for k, v in self._part_override.items())))
            if sig != self._part_sig:
                self._part_sig = sig
                self.model.Update(self.PART_PROP_DT)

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
        if self._overlay_ids and self._overlay_wh != (self.width, self.height):
            # 窗口尺寸变了（滚轮缩放 / 显示范围切换）：线框的像素顶点是按旧尺寸算的
            self._rescale_overlay_mask()
            self._rebuild_overlay_geom()
        if self._overlay_tris:
            self._draw_overlay()
        self.fbo.release()
        # toImage() 给的是 ARGB32_Premultiplied（format 6），与 §6 R2 一致
        self.image = self.fbo.toImage()
        self._img_seq += 1        # 每帧自增且不清零：alpha 缓存拿它当帧标识（_frames 会按秒归零）
        # 旧版的"像素掩码涂蓝"预览已退役：现在点选高亮是画三角线框（见 _draw_overlay）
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

    def _anim_snapshot(self, params) -> dict:
        """动作开始那一刻这些参数的实际值（含呼吸/跟随的最终姿态），淡入起点。"""
        out: dict[str, float] = {}
        for name in params or ():
            try:
                pid = self.resolve_param(name) or str(name)
                out[pid] = float(self.model.GetParamValueById(pid))
            except Exception:
                continue
        return out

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
        # 入场权重：从动作开始那一刻的真实姿态淡入关键帧，避免第一帧硬切（卡顿）
        fade = float(a.get("fade") or 0.0)
        if fade > 0:
            a["ft"] = a.get("ft", 0.0) + dt * 1000.0
            gain = self._ease_in_out_quad(min(1.0, a["ft"] / fade))
        else:
            gain = 1.0
        frm = a.get("from") or {}
        latch = {}
        for j, pid in enumerate(a["params"]):
            v0 = float(f0[j]) if j < len(f0) else 0.0
            v1 = float(f1[j]) if j < len(f1) else 0.0
            v = v0 + (v1 - v0) * eased
            if gain < 1.0:
                start = frm.get(self.resolve_param(pid) or pid)
                if start is not None:
                    v = start + (v - start) * gain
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
        self._manual_motion = False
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

    def _apply_part_opacity(self):
        """Update 之前把部件透明度写死（隐藏的压 0，透明度覆盖按表写）。

        官方做法就是 `SetPartOpacity(部件id, 0.0)`：写完再 Update，SDK 会把该部件
        的透明度沿层级乘到它下面的 drawable 上，整层一起消失（隐藏的父部件连子部件
        一起藏，和模型自带的分层语义一致）。
        """
        for idx in self._hidden_parts:
            self._write_part_opacity(idx, 0.0)
        for idx, op in self._part_override.items():
            if int(idx) in self._hidden_parts:
                continue
            self._write_part_opacity(idx, op)

    def _write_part_opacity(self, index, opacity):
        try:
            self.model.SetPartOpacity(int(index), max(0.0, min(1.0, float(opacity))))
        except Exception:
            pass


    # ---- 鼠标跟随：分层指数逼近（原版 renderer.html 的 _trackTick） ----
    @property
    def motion_hold(self) -> bool:
        """有动作在写姿态参数（内置动画 / 模型自带动画）。跟随即让路，惯性也让路。"""
        return bool(self._manual_motion or self._anim)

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
        """每帧指数逼近目标 —— 照原版 `_trackTick` 的推进方式，但**把基座写进 saved**。

        只写 current（`SetParamById`）在原生 SDK 里等于没写：下一帧 `Update` 会
        `LoadParameters` 把 current 重新盖回 saved，于是跟随每帧都从 0/呼吸重新起步，
        稳态只剩 `呼吸 + alpha*(tgt-呼吸)` 那一点点（实测目标 8° 的头部平均只有 1.1°，
        这就是"跟随幅度太小"的原因）。所以这里分两层：
          · 基座 `_track_base` 按 tau 指数逼近目标，写 **saved + current**（真值留存）；
          · 这一帧读回来的值里，比基座多出来的那部分（呼吸/物理/动作的逐帧偏移）原样
            加回 current 上。于是**跟随是实的，呼吸摆动也还在**。
        实测（符玄，60fps，目标 8°）：头部 0.5~15.5°、均值 8.0°（保留呼吸 ±7.5°），
        对比只写 current 的 1.1° 均值。
        """
        t = self.track_target
        if not t:
            self._track_cur.clear()
            self._track_base.clear()
            return
        # 动作在播：跟随整层让路，一帧都不写（saved 也交给动作去写）。
        # 否则动作用的绝对姿态会被下面 extra=cur-base 当成"偏移"反复加回 current，
        # 下一帧又被基座覆盖，动作参数逐帧来回跳 —— 就是用户看到的抖动。
        if self.motion_hold:
            self._track_yielded = True
            return
        # 动作结束的第一帧：清掉旧基座，让 base 从"当前实际值"重新起步（extra=0），
        # 再平滑逼近鼠标目标，避免把动作末帧当成偏移一次性叠进去造成跳变。
        if self._track_yielded:
            self._track_yielded = False
            self._track_cur.clear()
            self._track_base.clear()
            self._track_soft = ANIM_FADE_MS   # 软起：别一恢复就猛地追鼠标
        ms = max(1.0, min(120.0, dt * 1000.0))
        if self._track_soft > 0:
            self._track_soft = max(0.0, self._track_soft - dt * 1000.0)
            w = self._ease_in_out_quad(1.0 - self._track_soft / ANIM_FADE_MS)
        else:
            w = 1.0
        for pid in list(t.keys()):
            tgt = float(t[pid])
            tau = TRACK_TAU.get(pid, TRACK_DEFAULT_TAU)
            a = (1.0 - math.exp(-ms / tau)) * w
            try:
                cur = float(self.model.GetParamValueById(pid))
            except Exception:
                cur = self._track_base.get(pid, 0.0)
            if not math.isfinite(cur):
                cur = 0.0
            base = self._track_base.get(pid)
            if base is None or not math.isfinite(base):
                base = cur                       # 第一帧：当前值就是基座，偏移记 0
            extra = cur - base                   # 呼吸/物理/动作在这一帧的偏移量
            nxt = base + (tgt - base) * a
            # 复位完成（目标 0 且基座已贴近 0）→ 基座归零、交还给呼吸，通道弹出。
            # 原版 `_trackTick` 就是 `delete _trackTargets[name]`：一直按住 0 会把
            # 呼吸的 ParamAngleX/Y/Z、ParamBodyAngleX 抹成 0，头就完全不摆了。
            if tgt == 0.0 and abs(nxt) < 0.01:
                self._write_base(pid, 0.0, extra)
                self._track_base.pop(pid, None)
                self._track_cur.pop(pid, None)
                t.pop(pid, None)
                continue
            self._track_base[pid] = nxt
            self._track_cur[pid] = nxt + extra
            self._write_base(pid, nxt, nxt + extra)
        if not t:
            self._track_cur.clear()
            self._track_base.clear()

    def _write_cur(self, pid: str, v: float):
        """只写「当前值」，不碰 saved 缓冲。"""
        try:
            self.model.SetParamById(pid, float(v))
        except Exception:
            pass

    def _write_base(self, pid: str, base: float, cur: float):
        """跟随层专用：saved 写基座（下一帧 LoadParameters 后保留），current 写基座+偏移。

        current 里带着这一帧呼吸/物理/动作的偏移，所以跟随期间这些摆动照样看得见；
        基座写 saved 才能让"要注视的方向"不被下一帧的 LoadParameters 清掉。
        """
        try:
            self.model.SetSaveParamById(pid, float(base))
        except Exception:
            pass
        try:
            self.model.SetParamById(pid, float(cur))
        except Exception:
            pass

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

    # ---- 部件显隐：官方 SetPartOpacity(部件索引, 0.0)，每帧在 Update 之前写 ----
    # 旧实现是"再画一帧 + 按网格三角形合成"，那是在以为绑定不支持 per-part 显隐时的
    # 兜底；现在实测 SetPartOpacity 只要写在 Update 之前就 103/103 全部生效，
    # 于是改回官方做法：点中哪个部件就把它的透明度压到 0，整层（含子部件）一起隐掉。
    def part_id(self, index: int) -> str:
        try:
            return self.part_list()[int(index)]
        except Exception:
            return ""

    def set_part_hidden(self, index: int, hidden: bool = True) -> bool:
        ids = self.part_list()
        idx = int(index)
        if not (0 <= idx < len(ids)):
            return False
        if hidden:
            self._hidden_parts.add(idx)
            self._write_part_opacity(idx, 0.0)
        else:
            self._hidden_parts.discard(idx)
            self._part_override.pop(idx, None)
            # 官方语义里"恢复"就是 1.0（模型自身的初始透明度也按默认值放回）
            self._write_part_opacity(idx, 1.0)
        self.clear_overlay_mask()
        return True

    def is_part_hidden(self, index: int) -> bool:
        return int(index) in self._hidden_parts

    def hidden_parts(self) -> list:
        return sorted(self._hidden_parts)

    def hidden_part_ids(self) -> list:
        return [self.part_id(i) for i in sorted(self._hidden_parts) if self.part_id(i)]

    def clear_hidden_parts(self) -> int:
        n = len(self._hidden_parts)
        for idx in list(self._hidden_parts):
            self._write_part_opacity(idx, 1.0)
        self._hidden_parts.clear()
        self.clear_overlay_mask()
        return n

    # ---- 点选：这个点上到底有哪几层部件（按叠放顺序） ----
    def parts_at(self, px: float, py: float, limit: int = 8) -> list:
        """兼容旧入口：返回该点的部件层，**上层在前**（见 `parts_stack_at`）。"""
        return self.parts_stack_at(px, py, limit=limit)

    def parts_stack_at(self, px: float, py: float, limit: int = 8) -> list:
        """窗口像素 → 该点从**上层到下层**的全部部件层（peel 法）。

        为什么不能一次算出来：HitPart 只说"谁在这点有命中区"，不区分上下，被挡住的
        层也会列进来；而"把某层压 0 再看这个像素变不变"只能捞到**最上面那层**——下面
        的层被它挡着，压掉了画面根本不变。于是以前 parts_at 基本只返回 1 层，也就
        没有"同一位置再点选下层"可言。

        这里改成逐层剥：先把已经找到的上层压掉，再找"让这个像素变"的候选 → 那就是
        下一层。顺序天然是叠放顺序，同一位置反复点能一层层往下，到底再回到顶层。

        每层的掩码（这层剥开后真正露出来的那片）顺手算好存进 `_pick_masks`，选中时
        直接拿来当线框的裁剪范围。
        """
        if _np is None or self.image is None:
            return []
        px, py = int(round(float(px))), int(round(float(py)))
        if not (0 <= px < self.width and 0 <= py < self.height):
            return []
        ids = self.part_list()
        if not ids:
            return []
        if self._overlay_ids or self._overlay_tris:
            # 上一层选中留下的线框画在显示帧里，直接拿它当基线，会把"旧线框消失"也
            # 算成这次隐藏造成的变化。先清线框、重画一帧干净的自底图再探。
            self.clear_overlay_mask()
            self.step(0.0)
        base_img = self._np_raw(self.image)
        if base_img is None:
            return []
        visible = int((base_img[:, :, 3] > 8).sum())
        idx_of = {pid: i for i, pid in enumerate(ids)}
        cands = []
        try:
            for pid in (self.model.HitPart(float(px), float(py), False) or []):
                i = idx_of.get(str(pid))
                if i is not None and i not in cands and i not in self._hidden_parts:
                    cands.append(i)
        except Exception:
            cands = []
        if not cands:
            # 兜底：命中接口给不出东西时按索引顺序试一遍（仍只认"这个点会变"的层）
            cands = [i for i in range(len(ids)) if i not in self._hidden_parts]
        cands = cands[:12]               # 同一点的候选上限：命中区里的层一般就几层
        box = self._probe_box(px, py)
        peeled, stack, masks = [], [], {}
        base = None
        probes = 0
        try:
            for _ in range(max(1, int(limit))):
                if base is None:
                    base = self._probe_parts_rgba(peeled)
                    probes += 1
                if base is None:
                    break
                bb = base[box[1]:box[1] + box[3], box[0]:box[0] + box[2]]
                found = None
                for c in cands:
                    if c in peeled or c in self._hidden_parts:
                        continue
                    crop = self._probe_parts_rgba(peeled + [c], region=box)
                    probes += 1
                    if crop is None or crop.shape != bb.shape:
                        continue
                    if bool(self._changed(crop, bb).any()):
                        found = c
                        break
                if found is None:
                    break
                full = self._probe_parts_rgba(peeled + [found])
                probes += 1
                if full is None or full.shape != base.shape:
                    break
                m = self._changed(base, full)
                if m is None:
                    break
                n = int(m.sum())
                if stack and visible and n >= visible * 0.65:
                    break            # 整屏级的根部件（背景/整体），不当可选层
                stack.append(int(found))
                masks[int(found)] = m
                peeled.append(int(found))
                base = full          # 下一层剥开之后的画面 = 这一层的"去掉之后"基线
        finally:
            # 试探时反复把候选压 0 再 Update，最后一块虽然写回 1.0 但还没传播；
            # 这里补一次 Update 把它们真正还原，否则"只点了一下没确认"会停留在隐藏态。
            for c in cands:
                self._write_part_opacity(c, 1.0)
            try:
                self.model.Update(self.PART_PROP_DT)
            except Exception:
                pass
            self._part_sig = None
        self._last_peel = (len(cands), probes, len(stack))
        self._pick_masks = masks
        self._pick_drawables = {}            # 归属判定按需算（只在真选中那一层时算一次）
        self._pick_scores = None
        self._overlay_mask = None
        return stack

    def set_overlay_mask(self, index) -> bool:
        """把"隐藏这一层会整层消失的网格"设成三角线框预览。

        预览走 GL 画三角形（`_draw_overlay`），顶点每帧按 `GetMvp()` 换算成窗口像素，
        所以窗口缩放时线框会跟着部件一起缩放（像素掩码预览那套在缩放后会与画面错位）。
        掩码留下来只做一件事：**只画真正露在外面的三角形**，藏别层后面那些不画。
        """
        idx = int(index)
        m = self._pick_masks.get(idx)
        if idx in self._pick_drawables:
            ds = list(self._pick_drawables[idx])
        else:
            if self._pick_scores is None:
                # peel 已经把同一点的所有层掩码算好了：一次遍历全模型，把每层的归属
                # 都算出来缓存着。同一点继续往下点时，后面几层就不用再等了（原来
                # 每切一层都要重算一遍，碧蓝 7 层要 0.5s）。
                self._pick_scores = self._attr_scores_many(self._pick_masks)
            scores = list(self._pick_scores.get(idx) or self._attr_scores(m))
            ds = [i for f, i, _n in scores if f >= 0.45]
            if not ds and scores and scores[0][0] >= 0.08:
                ds = [scores[0][1]]          # 一个都没过线：至少有最像的那个可看
            self._pick_drawables[idx] = ds
        if not ds:
            self._overlay_mask = None
            self.clear_overlay()
            return False
        self._overlay_mask = m
        self._overlay_wh = (self.width, self.height)
        self.set_overlay_drawables(ds)
        return True

    def clear_overlay_mask(self):
        self._overlay_mask = None
        self._pick_masks = {}
        self._pick_drawables = {}
        self._pick_scores = None
        self._overlay_ids = []
        self.clear_overlay()

    def _rescale_overlay_mask(self):
        """窗口缩放后把掩码跟着放大/缩小（最近邻；内容是等比缩放的，够用）。"""
        m = self._overlay_mask
        if _np is None or m is None or not hasattr(m, "shape"):
            return
        ow, oh = self._overlay_wh
        if (ow, oh) == (self.width, self.height) or ow <= 0 or oh <= 0:
            return
        ys = (_np.arange(self.height) * oh // self.height).clip(0, oh - 1)
        xs = (_np.arange(self.width) * ow // self.width).clip(0, ow - 1)
        self._overlay_mask = m[ys][:, xs]

    def _attr_geom(self):
        """归属判定用的几何：冻结态（部件点选）下姿态不动，不必每帧重建全模型顶点。

        全模型 `build_geom()` 一次约 80~90ms，点选时每次重建就是白等一截。
        """
        key = (self.width, self.height, bool(self.freeze))
        if self._attr_geom_cache is not None and self._attr_geom_key == key:
            return self._attr_geom_cache
        g = self.build_geom()
        self._attr_geom_cache = g
        self._attr_geom_key = key
        return g

    def _drawables_for_mask(self, mask, min_frac: float = 0.45) -> list:
        return [i for f, i, _n in self._attr_scores(mask) if f >= float(min_frac)]

    def _attr_scores(self, mask) -> list:
        """单张掩码的归属（兼容入口，内部转 `_attr_scores_many`）。"""
        return self._attr_scores_many({"one": mask}).get("one", [])

    def _attr_scores_many(self, masks: dict) -> dict:
        """一次遍历，给多张掩码各算一份归属：{键: [(覆盖率, drawable 索引, 三角形数)]}。

        peel 一次能拿到同一点的 2~7 层，如果逐层各算一遍，等于把"遍历全模型 1000+ 个
        drawable、逐个转 numpy 采样"重复好几遍（碧蓝实测 7 层合计 0.5s，单次点击里最
        贵的就是这段）。这里把 drawable 循环提到最外层，采样点只算一次，再对每张掩码
        各求一次覆盖率。
        """
        masks = {k: m for k, m in dict(masks or {}).items() if m is not None}
        if _np is None or not masks or self._attr_uv is None:
            return {}
        uv = self._attr_uv
        any_mask = next(iter(masks.values()))
        H, W = any_mask.shape
        bx0, by0, bx1, by1 = W - 1, H - 1, 0, 0
        for m in masks.values():
            ys, xs = _np.nonzero(m)
            if not len(xs):
                continue
            bx0 = min(bx0, int(xs.min())); bx1 = max(bx1, int(xs.max()))
            by0 = min(by0, int(ys.min())); by1 = max(by1, int(ys.max()))
        if bx1 < bx0:
            return {}
        out = {k: [] for k in masks}
        for i, (pts, tris, _did) in (self._attr_geom() or {}).items():
            if not tris:
                continue
            try:
                px = [p[0] for p in pts]
                py = [p[1] for p in pts]
                if (max(px) < bx0 or min(px) > bx1 or
                        max(py) < by0 or min(py) > by1):     # 包围盒都不挨着，直接跳过
                    continue
                p = _np.asarray(pts, dtype=_np.float32)
                t = _np.asarray(tris, dtype=_np.int32)
                a, b, c = p[t[:, 0]], p[t[:, 1]], p[t[:, 2]]
                cent = (a + b + c) / 3.0
                cx = _np.clip(_np.rint(cent[:, 0]).astype(_np.int32), 0, W - 1)
                cy = _np.clip(_np.rint(cent[:, 1]).astype(_np.int32), 0, H - 1)
                area = _np.abs((b[:, 0] - a[:, 0]) * (c[:, 1] - a[:, 1]) -
                               (c[:, 0] - a[:, 0]) * (b[:, 1] - a[:, 1])) * 0.5
                total = float(area.sum())
                if total <= 0.0:
                    continue
                n_tot = int(min(150, max(10, total / 36.0)))
                cnt = _np.maximum(1, _np.rint(area / total * n_tot).astype(_np.int32))
                idx = _np.repeat(_np.arange(len(t)), cnt)
                k = _np.arange(len(idx)) % len(uv)
                r1, r2 = uv[k, 0], uv[k, 1]
                s = _np.sqrt(r1)
                sx = _np.clip(_np.rint(a[idx, 0] * (1.0 - s) + b[idx, 0] * (s * (1.0 - r2)) +
                                        c[idx, 0] * (s * r2)).astype(_np.int32), 0, W - 1)
                sy = _np.clip(_np.rint(a[idx, 1] * (1.0 - s) + b[idx, 1] * (s * (1.0 - r2)) +
                                        c[idx, 1] * (s * r2)).astype(_np.int32), 0, H - 1)
            except Exception:
                continue
            for key, m in masks.items():
                try:
                    if float(m[cy, cx].mean()) < 0.02:      # 粗筛：质心都不沾边就不算
                        continue
                    frac = float(m[sy, sx].mean())
                except Exception:
                    continue
                out[key].append((frac, int(i), len(tris)))
        for key in out:
            out[key].sort(reverse=True)
        return out

    def _probe_box(self, px: int, py: int) -> tuple:
        """点选初筛的取样窗口：点周围 2r+1 的正方形，随窗口尺寸自适应（16~64px）。"""
        r = max(16, min(64, int(min(self.width, self.height) / 20.0)))
        x0 = max(0, px - r); x1 = min(self.width, px + r + 1)
        y0 = max(0, py - r); y1 = min(self.height, py + r + 1)
        return (x0, y0, x1 - x0, y1 - y0)

    @staticmethod
    def _changed(a, b):
        """两张 RGBA 图上"哪个像素真的变了"的布尔掩码。

        先用 uint32 位异或找出所有字节不同的位置（全帧 20ms，纯 int16 相减要 85ms），
        再只对这批像素做"每通道差 >8"的判定 —— 冻结态下同姿态两次 Draw 是字节级一致的，
        异或出来的才是真差异。
        """
        if a is None or b is None or a.shape != b.shape:
            return None
        h, w = a.shape[:2]
        ua = _np.ascontiguousarray(a).view(_np.uint32).reshape(h, w)
        ub = _np.ascontiguousarray(b).view(_np.uint32).reshape(h, w)
        raw = ua != ub
        if not raw.any():
            return raw
        ya, xa = _np.nonzero(raw)
        if len(ya) > 500000:            # 大面积变化：本来就是"整层没了"，不做精修
            return raw
        pa = a[ya, xa]
        pb = b[ya, xa]
        keep = (_np.abs(pa.astype(_np.int16) - pb.astype(_np.int16)) > 8).any(axis=1)
        out = _np.zeros((h, w), bool)
        out[ya[keep], xa[keep]] = True
        return out

    def _part_probe_rgba(self, extra: int, region=None):
        return self._probe_parts_rgba([int(extra)], region=region)

    def _probe_parts_rgba(self, zeros, region=None):
        """把 hidden ∪ zeros 压成 0、微步 Update 后画进 fbo2，回读 RGBA。

        用第二块 FBO，不动正在显示的 self.image；探完把 zeros 还原成 1.0
        （隐藏集合本来就是 0，不用回写）。`region=(x, y, w, h)` 时只回读这一小块，
        点选初筛用它把每次试探的代价压到几毫秒。
        """
        fbo = None
        zeros = [int(z) for z in list(zeros or [])]
        try:
            self.base.make_current()
            fbo = self._ensure_fbo2()
            fbo.bind()
            _GL.glViewport(0, 0, self.width, self.height)
            _GL.glClearColor(0.0, 0.0, 0.0, 0.0)
            _GL.glClear(GL_COLOR_BUFFER_BIT | GL_DEPTH_BUFFER_BIT)
            for p in self._hidden_parts:
                self._write_part_opacity(p, 0.0)
            for z in zeros:
                self._write_part_opacity(z, 0.0)
            self.model.Update(self.PART_PROP_DT)   # 必须 Update：透明度在这一步才传到 drawable
            self.model.Draw()
            img = fbo.toImage()
            if region is not None:
                img = img.copy(int(region[0]), int(region[1]),
                               max(1, int(region[2])), max(1, int(region[3])))
            else:
                img = img.copy()
            fbo.release()
            fbo = None
            self._restore_probe_parts(zeros)
            return self._np_raw(img)
        except Exception:
            if fbo is not None:
                try:
                    fbo.release()
                except Exception:
                    pass
            self._restore_probe_parts(zeros)
            return None

    def _restore_probe_parts(self, zeros):
        """试探完把临时压 0 的层还原（原本就隐藏的层保持 0，别被顶回 1.0）。"""
        for z in list(zeros or []):
            if int(z) in self._hidden_parts:
                continue
            self._write_part_opacity(int(z), 1.0)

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
        """当前帧 alpha（uint8，h×w）。**必须是自持内存的副本**：`a` 是临时 QImage，
        函数一返回缓冲就失效，numpy 只拿到的是一条悬空指针，之后读它会随机读飞
        （0xC0000005，详见 _np_alpha 的同一个坑）。同帧多次调用走缓存，
        避免每帧重复整幅拷贝（全屏 2560×1440 一次约 3.6MB）。"""
        img = self.image
        if img is None or _np is None:
            return None
        key = (self._img_seq, self.width, self.height)
        if self._alpha_key == key and self._alpha_cache is not None:
            return self._alpha_cache
        try:
            a = img.convertToFormat(_QImage.Format_Alpha8)
            w, h, bpl = a.width(), a.height(), a.bytesPerLine()
            bits = a.constBits()
            bits.setsize(h * bpl)
            arr = _np.frombuffer(bits, dtype=_np.uint8,
                                 count=h * bpl).reshape(h, bpl)[:, :w].copy()
        except Exception:
            return None
        self._alpha_cache = arr
        self._alpha_key = key
        return arr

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

    # ---- 第二块 FBO（试探渲染 / 布景探测用）----
    # 部件点选的"这块 hide 掉会消失哪些像素"、以及"关闭背景认哪一层"都靠它：
    # 在离屏 FBO 上换不同的 part 组合画一帧再回读像素对比，不动正在显示的画面。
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
    def _np_rgba(img):
        """整帧 RGBA（ARGB32 非预乘）—— 判断"某层隐藏后这点像素有没有变"要连颜色一起比，
        只比 alpha 会把"被别的层挡住、颜色变了但依旧不透明"的部件漏掉。"""
        if img is None or _np is None:
            return None
        try:
            a = img.convertToFormat(_QImage.Format_ARGB32)
            w, h, bpl = a.width(), a.height(), a.bytesPerLine()
            bits = a.constBits()
            bits.setsize(h * bpl)
            buf = _np.frombuffer(bits, dtype=_np.uint8, count=h * bpl).reshape(h, bpl)
            return buf[:, :w * 4].reshape(h, w, 4).copy()
        except Exception:
            return None

    OVERLAY_MASK_ALPHA = 0.55
    # 传播部件透明度用的微步：实测 dt=1e-4 时 103/103 全部生效，姿态漂移只有 ~50px
    # （dt=0/1e-5 只能传播 83~87 个，dt=0.001 漂移翻倍）
    PART_PROP_DT = 1e-4

    @staticmethod
    def _np_raw(img):
        """按图像**自身格式**直接读像素，不做格式转换（全幅 convert 一次要 ~5ms，
        点选要读十来帧，这里省下来的都是点下去的等待时间）。差异判定只需要"同一
        编码下逐字节比较"，预乘与否都成立。"""
        if img is None or _np is None:
            return None
        try:
            w, h, bpl = img.width(), img.height(), img.bytesPerLine()
            bits = img.constBits()
            bits.setsize(h * bpl)
            buf = _np.frombuffer(bits, dtype=_np.uint8, count=h * bpl).reshape(h, bpl)
            return buf[:, :w * 4].reshape(h, w, 4).copy()
        except Exception:
            return None

    def _paint_overlay_mask(self, base, mask):
        """把"这层隐藏后会消失的那片像素"涂成半透明蓝 —— 点选时预览要藏掉的范围。

        直接按像素混合（不走 QPainter*贴图）：Format_ARGB32 在内存里是 B,G,R,A，
        用 QPainter 叠一张 RGBA8888 的临时图会因通道顺序/预乘而整片无效，实测
        涂了等于没涂。这里读回原图、按 BGRA 顺序混色，再打包回 QImage。
        """
        if _np is None:
            return base
        try:
            h, w = mask.shape
            a = base.convertToFormat(_QImage.Format_ARGB32)
            bpl = a.bytesPerLine()
            bits = a.constBits()
            bits.setsize(h * bpl)
            buf = _np.frombuffer(bits, dtype=_np.uint8, count=h * bpl).reshape(h, bpl)
            px = buf[:, :w * 4].reshape(h, w, 4).astype(_np.float32)
            k = self.OVERLAY_MASK_ALPHA
            sel = mask & (px[:, :, 3] > 8)          # 只给角色身上那层上色，空背景不涂
            if sel.any():
                # BGRA：B=0xff, G=0xa3, R=0x4d（#4da3ff）
                px[sel, 0] = px[sel, 0] * (1.0 - k) + 0xff * k
                px[sel, 1] = px[sel, 1] * (1.0 - k) + 0xa3 * k
                px[sel, 2] = px[sel, 2] * (1.0 - k) + 0x4d * k
            out = px.clip(0, 255).astype(_np.uint8).copy()
            img = _QImage(out.data, w, h, w * 4, _QImage.Format_ARGB32).copy()
            return img.convertToFormat(_QImage.Format_ARGB32_Premultiplied)
        except Exception:
            return base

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

    # ---- 高亮覆盖层（原版样式：0x4da3ff 填充 0.16 + 描边 0.95 ≈ 2px） ----
    def set_overlay_drawables(self, indexes):
        self._overlay_ids = [int(i) for i in list(indexes or [])]
        self._rebuild_overlay_geom()

    def _geom_one(self, i: int):
        """单个 drawable 的屏幕几何（只算这一个，不建全模型缓存 —— 缩放重建线框时用）。"""
        try:
            m = self.model.GetMvp()
            m0, m1, m4, m5, m12, m13 = m[0], m[1], m[4], m[5], m[12], m[13]
            W, H = self.width, self.height
            vs = self.model.GetDrawableVertices(int(i))
            n = len(vs) // 2
            pts = []
            for k in range(n):
                x, y = vs[2 * k], vs[2 * k + 1]
                nx = m0 * x + m4 * y + m12
                ny = m1 * x + m5 * y + m13
                pts.append(((nx + 1.0) * 0.5 * W, (1.0 - (ny + 1.0) * 0.5) * H))
            idxs = self.model.GetDrawableIndices(int(i))
            tris = []
            for k in range(0, len(idxs) - 2, 3):
                a, b, c = int(idxs[k]), int(idxs[k + 1]), int(idxs[k + 2])
                if max(a, b, c) < n:
                    tris.append((a, b, c))
            if pts and tris:
                return (pts, tris, self.drawable_id(int(i)))
        except Exception:
            pass
        return None

    def _rebuild_overlay_geom(self):
        """按当前宽度/高度重算线框三角形与边（窗口缩放后必须走这一步，否则差一个比例尺）。

        两道过滤：
        1. `_overlay_mask` 在的时候只收质心落在掩码里的三角形 —— 掩码就是这层真正露在
           外面的像素，藏在上层后面的三角形不画，线框才会贴着要消失的那片走。
        2. 按面积砍掉最小的一批（保留到面积中位数以上）：部件动辄一两千个三角形，
            全画出来在 700px 宽的角色上就是一片实心蓝，看不出网格结构。这个门槛按
            「本层三角形面积的分位」取，所以缩放时密度不变（面积同比例放大）。
        """
        tris, edges = [], []
        mask = self._overlay_mask
        use_mask = (mask is not None and _np is not None
                    and getattr(mask, "shape", None) == (self.height, self.width))
        cand = []                          # [(面积, (pa,pb,pc))]
        for i in list(self._overlay_ids):
            g = self._geom_one(int(i))     # 只算高亮这几个，比全模型建几何快一个量级
            if not g:
                continue
            pts, idxlist, _ = g
            keep = None
            if use_mask and idxlist:
                keep = self._tri_coverage(pts, idxlist, mask)
            for k, (a, b, c) in enumerate(idxlist):
                if keep is not None and not bool(keep[k]):
                    continue
                pa, pb, pc = pts[a], pts[b], pts[c]
                ar = abs((pb[0] - pa[0]) * (pc[1] - pa[1]) -
                         (pc[0] - pa[0]) * (pb[1] - pa[1])) * 0.5
                cand.append((ar, (pa, pb, pc)))
        if cand:
            # 抽稀只对"三角形很多的大部件"生效：小部件（<=300 个三角）全画出来，
            # 以前一律按 85 分位砍掉 85%，一个几十个三角的小贴图只剩十来条线，
            # 看起来就是"网格没盖住部件"。
            if len(cand) > 300:
                arr = _np.asarray([c[0] for c in cand], dtype=_np.float32)
                q = max(0.0, min(0.95, float(self._overlay_quantile)))
                thr = float(_np.quantile(arr, q))
                min_keep = min(10, len(arr))
                if int((arr >= thr).sum()) < min_keep:
                    thr = float(_np.sort(arr)[len(arr) - min_keep])
            else:
                thr = 0.0
            for ar, (pa, pb, pc) in cand:
                if ar < thr:
                    continue
                tris.append((pa, pb, pc))
            # 描边裁到掩码里：整条都在里面的原样留，跨边界的按 ~1.5px 采样切成小段。
            # 以前是"三角形质心在掩码里就整条画"，大三角形的三个边会伸出部件外，
            # 线框看着就压到别的部件上了。
            seen = set()
            for pa, pb, pc in tris:
                for p0, p1 in ((pa, pb), (pb, pc), (pc, pa)):
                    key = (round(p0[0], 1), round(p0[1], 1), round(p1[0], 1), round(p1[1], 1))
                    rkey = (key[2], key[3], key[0], key[1])
                    if key in seen or rkey in seen:
                        continue
                    seen.add(key)
                    edges.extend(self._clip_edge(p0, p1, mask if use_mask else None))
        self._overlay_tris = tris
        self._overlay_edges = edges
        self._overlay_wh = (self.width, self.height)

    def _tri_coverage(self, pts, idxlist, mask):
        """每个三角形有**多大比例**落在掩码里（7 点采样：3 顶点 + 3 边中点 + 质心）。

        以前只看质心：质心在掩码内就算整块 → 边界上的三角形把线框拖到部件外面。
        现在要求至少一半的采样点在掩码里，边界块基本被剔掉，内部块不受影响。
        """
        p = _np.asarray(pts, dtype=_np.float32)
        t = _np.asarray(idxlist, dtype=_np.int32)
        a, b, c = p[t[:, 0]], p[t[:, 1]], p[t[:, 2]]
        m_ab = (a + b) * 0.5
        m_bc = (b + c) * 0.5
        m_ca = (c + a) * 0.5
        cent = (a + b + c) / 3.0
        samples = [a, b, c, m_ab, m_bc, m_ca, cent]
        W, H = self.width, self.height
        hit = None
        for s in samples:
            xi = _np.clip(_np.rint(s[:, 0]).astype(_np.int32), 0, W - 1)
            yi = _np.clip(_np.rint(s[:, 1]).astype(_np.int32), 0, H - 1)
            f = mask[yi, xi]
            hit = f.astype(_np.int16) if hit is None else hit + f.astype(_np.int16)
        return (hit / float(len(samples))) >= 0.5

    def _clip_edge(self, p0, p1, mask):
        """一条线段裁到掩码里，返回若干子段（掩码为 None 时原样返回）。"""
        if mask is None:
            return [(p0, p1)]
        W, H = self.width, self.height
        x0, y0 = int(round(p0[0])), int(round(p0[1]))
        x1, y1 = int(round(p1[0])), int(round(p1[1]))
        in0 = 0 <= x0 < W and 0 <= y0 < H and bool(mask[y0, x0])
        in1 = 0 <= x1 < W and 0 <= y1 < H and bool(mask[y1, x1])
        if in0 and in1:
            return [(p0, p1)]
        L = math.hypot(p1[0] - p0[0], p1[1] - p0[1])
        if L < 1.0:
            return [(p0, p1)] if (in0 or in1) else []
        n = int(min(400, max(4, L / 1.5)))
        ts = _np.linspace(0.0, 1.0, n)
        xs = _np.clip(_np.rint(p0[0] + (p1[0] - p0[0]) * ts).astype(_np.int32), 0, W - 1)
        ys = _np.clip(_np.rint(p0[1] + (p1[1] - p0[1]) * ts).astype(_np.int32), 0, H - 1)
        flags = mask[ys, xs]
        out, start = [], None
        for k in range(n):
            f = bool(flags[k])
            if f and start is None:
                start = k
            elif (not f) and start is not None:
                if k - 1 - start >= 1:
                    out.append((self._lerp_pt(p0, p1, ts[start]),
                                self._lerp_pt(p0, p1, ts[k - 1])))
                start = None
        if start is not None and n - 1 - start >= 1:
            out.append((self._lerp_pt(p0, p1, ts[start]), self._lerp_pt(p0, p1, ts[n - 1])))
        return out

    @staticmethod
    def _lerp_pt(p0, p1, t):
        return (p0[0] + (p1[0] - p0[0]) * float(t),
                p0[1] + (p1[1] - p0[1]) * float(t))

    def clear_overlay(self):
        self._overlay_tris = []
        self._overlay_edges = []
        self._overlay_ids = []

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
                          "repeat": -1 if loop else 0,
                          # 入场快照：每个参数此刻的实际值，作为淡入起点
                          "from": self._anim_snapshot(a["params"]),
                          "fade": ANIM_FADE_MS, "ft": 0.0}
            return {"ok": True, "builtin": True, "name": builtin,
                    "cn": a["label"], "loop": bool(loop), "sound": ""}
        found = self.find_motion(key)
        if not found:
            return {"ok": False, "error": "未知动作：%s" % key,
                    "animations": [m["label"] for m in self.motion_list()]}
        group, idx = found
        self._anim = None          # 自带动画优先，停掉内置关键帧
        self._manual_motion = True  # 动作期间跟随让路（见 motion_hold）
        self._loop = bool(loop)
        self._loop_key = key

        def _cb(g, n):
            if self._loop:
                try:
                    self.model.StartMotion(g, n, priority)
                except Exception:
                    pass
                return
            self._manual_motion = False
            self._play_idle()
            if on_finish:
                on_finish(g, n)

        self.model.StartMotion(group, idx, int(priority), None, _cb)
        idle_trace("play", key, "group=%r" % group, "idx=%s" % idx, "pri=%s" % priority,
                   "loop=%s" % self._loop)
        return {"ok": True, "group": group, "index": idx, "name": key,
                "sound": self.motion_sound(group, idx)}

    # ---- 自动 idle（对齐原版 pixi Live2D 的 MotionManager）----
    # 原版行为：加载完第一帧就 startRandomMotion(groups.idle, IDLE)；idle 播完
    # 立即再随机续播；用户动作（priority≥2）抢占后，动作结束自动回落到 idle。
    # 原生 SDK 没有这套自动机制（实测只 Update 10 秒，姿态仍只有呼吸幅度），
    # 所以由这里领头补上。
    @staticmethod
    def _motion_basename(item) -> str:
        """动作条目 → 去后缀、小写化的文件名（`motions/idle.motion3.json` → `idle`）。"""
        f = str((item or {}).get("File") or "")
        n = os.path.basename(f)
        for suffix in (".motion3.json", ".motion.json", ".mtn"):
            if n.endswith(suffix):
                n = n[: -len(suffix)]
                break
        return n.strip().lower()

    def _pick_idle_target(self) -> tuple[str, int | None]:
        """挑自动 idle 的落点，返回 (组名, 索引)。

        索引 None = 组内随机（StartRandomMotion）；给定索引 = 只播这一段（StartMotion）。

        1) 名字就是 `idle` 的组（原版 `groups.idle`，大小写不敏感）→ 组内随机，
           和原版一致，也为 idle1/idle2… 这种同组多段的模型保留随机性；
        2) 没有 idle 组时看默认组：碧蓝系的 model3.json 把全部动作塞在 `""`
           （少数是 `Default`），idle 只是其中一段 `idle.motion3.json`，位置还不固定
           （adaerbote_2 在 index 12、aierdeliqi_5 在 index 0），所以按**文件名精确等于
           idle** 定索引，绝不在这种组里随机——那会随机播到 mail/home/touch_body；
        3) 都没有（deyizhi_3 默认组里根本没有 idle 段）→ 返回 ("", None)，
           由 `_idle_on` 判 False，只留呼吸/物理。
        """
        try:
            motions = self.model.GetMotions() or {}
        except Exception:
            motions = {}
        if isinstance(motions, list):        # 兼容把默认组直接序列化成数组的情况
            motions = {"": motions}
        for g in (self.model.GetMotionGroups() or {}):
            if str(g).strip().lower() == "idle":
                return str(g), None
        keys = [str(k) for k in motions]
        # 候选顺序：默认组 "" → Default → 其余分组（保持 json 顺序）
        ordered: list[str] = []
        for want in ("", "default"):
            for k in keys:
                if k.strip().lower() == want and k not in ordered:
                    ordered.append(k)
        ordered += [k for k in keys if k not in ordered]
        for g in ordered:
            for idx, item in enumerate(motions.get(g) or []):
                if self._motion_basename(item) == "idle":
                    return g, idx
        return "", None

    def kick_idle(self, priority: int = 1) -> bool:
        if not self._idle_on or self.freeze or self._anim:
            return False
        try:
            if self._idle_index is None:
                if int(self.model.GetMotionCount(self._idle_group) or 0) <= 0:
                    return False
                # 原版 startRandomMotion(groups.idle, IDLE)：组内随机挑一段没在播的
                self.model.StartRandomMotion(self._idle_group, int(priority))
            else:
                # 默认组里的 idle 段：只播这一条（不能随机，见 _pick_idle_target）
                self.model.StartMotion(self._idle_group, int(self._idle_index), int(priority))
        except Exception as e:
            idle_trace("kick失败", repr(e))
            return False
        self._idle_last = time.perf_counter()
        self._idle_want_t = None
        idle_trace("kick ok", "group=%r" % (self._idle_group,), "index=%r" % (self._idle_index,))
        return True

    # SDK 说"没播完"但自家 onFinish 已经回调过的宽限（秒）：过了就认为 SDK 队列没清干净
    IDLE_STALL_S = 3.0

    def _idle_stall(self):
        """兜底：onFinish 已回调（动作真的结束了），但 IsMotionFinished 一直是 False。

        原生 SDK 在这种状态下不会再自己"结束"，idle 就永远补不上（现象：只在刚加载时
        播过一次 idle）。这里 StopAllMotions 清队列再补，且只在自家回调之后 3 秒仍卡住时做，
        也不会去干扰真正在播的长动作（那时 `_manual_motion` 仍为 True）。
        """
        t = self._idle_want_t
        if t is None or self._manual_motion or self._anim:
            return
        if time.perf_counter() - t < self.IDLE_STALL_S:
            return
        self._idle_want_t = None
        try:
            self.model.StopAllMotions()
        except Exception:
            pass
        ok = self.kick_idle()
        idle_trace("stall→StopAllMotions 后重起 idle:", ok)

    def _idle_tick(self):
        """原版 MotionManager.update 的等价物：只要没有动作在播，就随机补一段 idle。

        判据用 SDK 的 IsMotionFinished()（对应 JS 的 motionManager.isFinished()）：
        idle 播完 → True → 下一帧续播；手动动作/内置动画在播 → False → 让位；
        手动动作结束、StopAllMotions 之后也会自然回到 True，于是自动回落 idle。
        不能在 onFinish 回调里直接起下一段：实测那一刻旧动作还占着 IDLE 优先级，
        StartRandomMotion 会被 SDK 拒绝（"motion priority is too low"），
        所以留一点间隔，下一帧 Update 之前再起。
        """
        if not self._idle_on or self.freeze or self._anim:
            return
        try:
            finished = bool(self.model.IsMotionFinished())
        except Exception:
            return
        if not finished:
            self._idle_stall()
            return
        if time.perf_counter() - self._idle_last < 0.15:
            return
        self.kick_idle()

    def _play_idle(self):
        """动作播完回落 idle（原版 shouldRequestIdleMotion 的落点）。

        这里只解除间隔、让下一帧 `_idle_tick` 补：回调发生的这一刻，刚结束的动作
        还占着 IDLE 优先级，直接 StartRandomMotion 会被 SDK 拒（priority is too low）。
        同时记下"自家认定动作已结束"的时刻，给 `_idle_stall` 兜底用。
        """
        self._idle_last = 0.0
        self._idle_want_t = time.perf_counter()
        idle_trace("onFinish → 等下一帧补 idle")

    def stop_motions(self):
        self._anim = None
        self._manual_motion = False
        try:
            self.model.StopAllMotions()
        except Exception:
            pass
        # 原版 stopAllMotions 之后 MotionManager 下一帧又会 request idle（待机是底噪）
        self._idle_last = 0.0
        self._idle_want_t = time.perf_counter()
        idle_trace("stop_motions")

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
        """设定某部件的透明度（存进覆盖表，每帧 Update 之前写，才会真的生效）。

        注意别直接调 SetPartOpacity：写在 Update 之后 SDK 不会把它乘进 drawable，
        多半看不到变化 —— 官方语义是"写透明度 → Update → Draw"。
        """
        try:
            idx = int(index)
        except Exception:
            return False
        if not (0 <= idx < len(self.part_list())):
            return False
        self._part_override[idx] = max(0.0, min(1.0, float(opacity)))
        return True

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



