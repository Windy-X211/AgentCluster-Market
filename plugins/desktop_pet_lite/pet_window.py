# -*- coding: utf-8 -*-
"""pet_window.py —— 透明桌宠窗口（原生 Cubism 渲染 + Qt 交互层）

P3：把原版 pet_window.py 里"与引擎无关"的那批交互整段接回来 ——
右键菜单（鼠标跟随 / 鼠标避让 / 双击互动 / 换装 / 动作 / 表情）、
中键"点哪换哪"换装、双击部位动效、鼠标避让、拖拽弹簧惯性、slot 异常守护。

窗口层只做三件事：把 ModelRenderer 出的预乘 QImage 画上屏、接鼠标、弹菜单。
引擎相关的旧代码（stage 变换 / 抓帧热区 / Electron 显示壳）一律不搬。
"""
from __future__ import annotations

import ctypes
import functools
import io
import json
import math
import os
import re
import threading
import time
import traceback
from pathlib import Path

from PyQt5.QtCore import QEvent, QObject, QPoint, QPointF, QRect, QRectF, Qt, QTimer
from PyQt5.QtGui import (QBrush, QColor, QCursor, QFont, QFontMetrics, QImage,
                         QLinearGradient, QPainter, QPainterPath, QPen)
from PyQt5.QtWidgets import (QAction, QApplication, QLabel, QMenu, QMessageBox,
                             QPushButton, QWidget)

from pet_render import BUILTIN_ANIM, BUILTIN_EXPR, ModelRenderer

BASE_W, BASE_H = 700, 800
MIN_SCALE, MAX_SCALE = 0.3, 5.0
ZOOM_STEP = 0.12           # 滚轮灵敏度：标准一格（angleDelta=120）改多少 scale
AVOID_PUSH_MARGIN = 24      # 推开后鼠标与模型边缘的安全间距

# ---- 拖拽惯性：原版 renderer.html `_SWAY_*` 的逐值照搬 ----
SWAY_VREF = 1500.0      # 打满幅度的拖动速度（px/s）
SWAY_VDEAD = 45.0       # 死区：比这更慢完全不摆
SWAY_EXP = 1.25         # >1 让轻拖更轻、快拖更狠
SWAY_TAU_V = 0.028      # 速度 EMA 时间常数
SWAY_SLEW = 500.0       # 目标角限速（°/s）
SWAY_WRITE_EPS = 0.02   # 偏移小于这个角度（°）就不写，静止时不产生任何写入
SWAY_SUBSTEPS = 2       # 每帧固定 2 个物理子步
SWAY_DT_MAX = 0.033     # 单帧最多按 33ms 推进（挂起/切模型多余时间丢弃）
# 每通道：tag / 参数名匹配 / 驱动轴 / K / C / 幅度上限° / 软饱和
# 原版 _SWAY_DEFS：身体最"硬"，头发、裙摆最"软"（K、C 小 → 摆得更久）
SWAY_DEFS = (
    ("bodyRoll",  r"^ParamBodyAngleZ$", "x", 40.0, 7.6, 13.0, False),
    ("bodyPitch", r"^ParamBodyAngleX$", "y", 40.0, 7.6, 10.0, False),
    ("headRoll",  r"^ParamAngleZ$",     "x", 55.0, 9.4, 7.0, False),
    ("headTilt",  r"^ParamAngleY$",     "y", 55.0, 9.4, 5.0, False),
    ("hair",      r"hair|ahoge|pigtail", "x", 16.0, 3.4, 1.6, True),
    ("cloth",     r"skirt|cloth|dress|ribbon|scarf|cape|sleeve|tail",
     "x", 17.0, 3.6, 1.2, True),
)


def _sway_ratio(v: float) -> float:
    """速度 → 目标幅度比例（-1..1）。死区以下 0；指数 >1 让轻拖更轻。

    方向取反：往右拖 → 身体向后（左）倾，和惯性方向相反（原版 `_swayVelRatio`）。
    """
    a = abs(v)
    if a <= SWAY_VDEAD:
        return 0.0
    r = (a - SWAY_VDEAD) / (SWAY_VREF - SWAY_VDEAD)
    if r > 1.0:
        r = 1.0
    if SWAY_EXP != 1.0:
        r = r ** SWAY_EXP
    return -r if v > 0 else r


def _sway_soft(u: float) -> float:
    """软饱和：|u| ≤ 0.75 完全线性，往外用 tanh 收进 ±1（不在边界上清速度）。"""
    a = abs(u)
    if a <= 0.75:
        return u
    s = 0.75 + 0.25 * math.tanh((a - 0.75) / 0.25)
    return s if u > 0 else -s

_SLOT_STATE: dict[str, list] = {}


def _set_hwnd_topmost(hwnd):
    """把窗口放进 topmost 组（菜单弹出后压住桌宠窗）。只在 Windows 上有意义。"""
    if os.name != "nt":
        return False
    try:
        user32 = ctypes.windll.user32
        user32.SetWindowPos(ctypes.c_void_p(int(hwnd)), ctypes.c_void_p(-1),
                            0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010)  # NOSIZE|NOMOVE|NOACTIVATE
        return True
    except Exception:
        return False


def _taskbar_hwnd():
    """主任务栏的 HWND（找不到返回 0）。副屏任务栏是 Shell_SecondaryTrayWnd。"""
    if os.name != "nt":
        return 0
    try:
        u = ctypes.windll.user32
        h = int(u.FindWindowW("Shell_TrayWnd", None) or 0)
        if not h:
            h = int(u.FindWindowW("Shell_SecondaryTrayWnd", None) or 0)
        return h
    except Exception:
        return 0


def _pin_under_taskbar(hwnd):
    """把窗口钉在任务栏**下面一层**（同一个 topmost 带内，比任务栏更低）。

    置顶窗（WS_EX_TOPMOST）默认会盖住任务栏。这里把 `hWndInsertAfter` 直接给任务栏的
    HWND：目标本身是 topmost 窗口，按 Win32 规则本窗仍在 topmost 带里（照旧压住普通
    窗口），但排在任务栏之后，也就是被任务栏盖住。任务栏自己再怎么置顶（点它、切窗口）
    只会往上走，本窗始终在它下面 —— 不会再出现"点一下任务栏才被盖住"的跳变。
    """
    if os.name != "nt":
        return False
    try:
        tb = _taskbar_hwnd()
        if not tb:
            return False
        ctypes.windll.user32.SetWindowPos(
            ctypes.c_void_p(int(hwnd)), ctypes.c_void_p(tb),
            0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010)   # NOSIZE|NOMOVE|NOACTIVATE
        return True
    except Exception:
        return False


class _MenuTopmostFilter(QObject):
    """QMenu 每次 Show（含子菜单展开）后补一次 topmost —— 原版同款做法。"""

    def __init__(self, pet):
        super().__init__(pet)
        self._pet = pet

    def eventFilter(self, obj, ev):
        try:
            if isinstance(obj, QMenu) and ev.type() == QEvent.Show:
                QTimer.singleShot(0, self._pet._pin_menu_topmost)
        except Exception:
            pass
        return False


def clear_menu(menu) -> None:
    """清空菜单，并把上一次 addMenu() 建出来的子菜单控件一起释放。

    QMenu.clear() 只摘条目，子菜单控件仍是父菜单的子对象，复用同一个菜单实例
    会越攒越多（原版注释里踩过这个坑）。这里按同类型找子菜单，立刻脱离再删除。
    """
    try:
        menu.clear()
    except Exception:
        pass
    try:
        for child in menu.findChildren(type(menu)):
            child.setParent(None)
            child.deleteLater()
    except Exception:
        pass


def lazy_submenu(parent_menu, title, filler, log=None):
    """建一个"用户展开时才填内容"的子菜单（原版同款）。

    「播放动画 / 切换模型」展开要扫目录/读 model.json，压在右键那一瞬间会让
    桌宠明显卡一下，所以先挂空壳，aboutToShow 再填。返回 (sub, fill_now)。
    """
    sub = parent_menu.addMenu(title)
    state = {"filled": False}

    def fill_now():
        if state["filled"]:
            return
        state["filled"] = True
        try:
            filler(sub)
        except Exception as exc:
            if log:
                log("WARN", "填充子菜单失败(%s): %r" % (title, exc))
            try:
                sub.clear()
                sub.addAction("（填充失败：%s）" % exc).setEnabled(False)
            except Exception:
                pass

    sub.aboutToShow.connect(fill_now)
    return sub, fill_now


def guard_slot(fn):
    """兜住 PyQt 槽函数里逃出的异常。

    PyQt5 不负责处理槽里的 Python 异常：一旦逃出槽，Qt 会走 qFatal/abort（Windows
    上是 0xC0000409），整个 worker 直接消失且没有 Python 栈。这里在最外层拦截，
    并按 5s 限频写日志 —— 一次几何/参数异常不该把一屏模型全带走。
    """
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except Exception:
            try:
                now = time.monotonic()
                st = _SLOT_STATE.setdefault(fn.__name__, [0.0, 0])
                st[1] += 1
                if now - st[0] >= 5.0:
                    st[0] = now
                    text = traceback.format_exc()
                    print("[slot] %s 异常（最近 5s 内 %d 次），已拦截：\n%s"
                          % (fn.__name__, st[1], text), flush=True)
                    # 再落一份到窗口日志（worker 的 stdout 是宿主接管的，看不回来；
                    # _worker.log 是唯一能事后查的地方）
                    owner = args[0] if args else None
                    lg = getattr(owner, "log", None)
                    if callable(lg):
                        try:
                            lg("[slot] %s 异常已拦截：%s"
                                % (fn.__name__, text.strip().replace("\n", " | ")))
                        except Exception:
                            pass
                    st[1] = 0
            except Exception:
                pass
            return None
    return wrapper


# ============================ 换装通道扫描 ============================
# 换装模型有两类写法：
#   ① exp3 换装（作者把"裙子切换 / 脱鞋 / 体型2"做成表情文件，值写在 Clothes* 参数上）
#   ② 参数型开关（碧蓝航线这类：裙脱 / 鞋脱 / 内衣切换各是一个独立布尔参数）
# 一个服装参数 = 一个换装通道；通道里每个状态 = 一个可选值。
_OUTFIT_PARAM_RE = re.compile(r"^(?:clothes|costume|outfit|dress|skin)\d*$", re.I)
_OUTFIT_CACHE: dict[str, tuple] = {}

_OUTFIT_WEAR_WORDS = ("裙", "裤袜", "丝袜", "袜", "鞋", "靴", "内衣", "内裤",
                      "手套", "毛衣", "外套", "兜帽", "帽", "披风", "围巾",
                      "泳装", "羽织", "胸罩", "肩带", "戒指", "耳环")
_OUTFIT_SWITCH_WORDS = ("穿脱", "脱", "穿", "切换", "消失", "有无", "选1",
                        "开关", "取下", "放下", "戴上")
# 这些词一出现就不是"换装开关"，而是同名的形变/物理/姿势参数
_OUTFIT_SKIP_WORDS = ("物理", "姿势", "动作", "表情", "动画", "层级", "变化",
                      "尺寸", "SIZE", "位置", "角度", "背景", "颜色",
                      "透明度", "旋转", "摇", "缩放", "Offset", "手部")


def _load_json_safe(path):
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            return json.load(f)
    except Exception:
        return None


def _clean_outfit_label(label: str, fallback: str) -> str:
    """「1. 长短裙切换」→「长短裙切换」：去掉 cdi3 里作者加的序号前缀。"""
    txt = re.sub(r"^\s*\d+\s*[.、:：．]\s*", "", str(label or "")).strip()
    return txt or fallback


def _param_outfit_channels(cdi_data, labels: dict, order: dict, used: set) -> list:
    """从 cdi3 参数名里捡出"服装开关"通道。一个参数 = 一个通道。"""
    out = []
    if not isinstance(cdi_data, dict):
        return out
    for i, p in enumerate(cdi_data.get("Parameters") or []):
        pid = str((p or {}).get("Id") or "").strip()
        nm = str((p or {}).get("Name") or "").strip()
        if not pid or not nm or pid in used:
            continue
        if not any(w in nm for w in _OUTFIT_WEAR_WORDS):
            continue
        if not any(w in nm for w in _OUTFIT_SWITCH_WORDS):
            continue
        if any(w in nm for w in _OUTFIT_SKIP_WORDS):
            continue
        n = 2
        m = re.search(r"(\d+)\s*选\s*(\d+)", nm)
        if m:
            try:
                n = max(2, min(8, int(m.group(1))))
            except (TypeError, ValueError):
                n = 2
        states = [{"name": "默认" if k == 0 else "%g" % round(k / float(n - 1), 4),
                   "value": round(k / float(n - 1), 4), "file": ""} for k in range(n)]
        out.append({"param": pid, "label": _clean_outfit_label(labels.get(pid) or "", pid),
                    "default": 0.0, "states": states, "source": "param",
                    "_order": order.get(pid, 999)})
    return out


def scan_outfits(model_file: str) -> list:
    """扫描模型的换装通道。返回 [{param, label, default, states:[{name, value}]}]。"""
    if not model_file or not os.path.isfile(model_file):
        return []
    try:
        mt = os.path.getmtime(model_file)
    except OSError:
        return []
    hit = _OUTFIT_CACHE.get(model_file)
    if hit and hit[0] == mt:
        return [dict(ch, states=[dict(s) for s in ch["states"]]) for ch in hit[1]]

    mdef = _load_json_safe(model_file) or {}
    refs = mdef.get("FileReferences") or {}
    model_dir = os.path.dirname(os.path.abspath(model_file))

    labels, order = {}, {}
    cdi_rel = str(refs.get("DisplayInfo") or "")
    cdi_path = os.path.join(model_dir, cdi_rel) if cdi_rel else ""
    cdi_data = _load_json_safe(cdi_path) if (cdi_path and os.path.isfile(cdi_path)) else None
    if isinstance(cdi_data, dict):
        for i, p in enumerate(cdi_data.get("Parameters") or []):
            pid = str((p or {}).get("Id") or "").strip()
            if not pid:
                continue
            labels[pid] = str((p or {}).get("Name") or pid)
            order[pid] = i

    states, seq = {}, 0
    try:
        base_depth = os.path.abspath(model_dir).count(os.sep)
        for cur, dirs, files in os.walk(model_dir):
            depth = os.path.abspath(cur).count(os.sep) - base_depth
            dirs[:] = [d for d in dirs
                       if not d.startswith("_") and depth < 2
                       and d.lower() not in ("textures", "texture", "motions", "motion")]
            for fn in files:
                if not fn.lower().endswith(".exp3.json"):
                    continue
                data = _load_json_safe(os.path.join(cur, fn)) or {}
                name = fn[:-len(".exp3.json")] or os.path.splitext(fn)[0]
                for pr in (data.get("Parameters") or []):
                    pid = str((pr or {}).get("Id") or "").strip()
                    if not _OUTFIT_PARAM_RE.match(pid):
                        continue
                    try:
                        val = float((pr or {}).get("Value"))
                    except (TypeError, ValueError):
                        continue
                    seq += 1
                    states.setdefault(pid, []).append({
                        "name": name, "value": round(val, 4),
                        "file": os.path.join(cur, fn), "_seq": seq})
    except Exception:
        pass

    channels = []
    for pid, items in states.items():
        # exp3 的 Value 是 Add 语义：-1 = 切到 0，+1 = 切到 1，0.4 = 中间态。
        # 写进 Cubism 会裁到 0..1，所以把值归一到 [0,1] 当目标态，再补另一端。
        vals, names, neg, neg_name = {}, {}, False, ""
        vals[0.0] = 0.0
        for it in items:
            raw = float(it["value"])
            if raw < 0:
                neg = True
                neg_name = neg_name or str(it["name"])
            v = round(max(0.0, min(1.0, raw)), 4)
            if v in vals:
                continue
            vals[v] = v
            names[v] = str(it["name"])
        if len(vals) < 2 and neg and neg_name:
            vals[1.0] = 1.0
            names[1.0] = "开启（%s）" % neg_name
        if len(vals) < 2:
            continue
        ch_states = []
        for v in sorted(vals):
            nm = names.get(v) or ("默认" if v == 0.0 else ("%.4g" % v))
            ch_states.append({"name": nm, "value": float(v), "file": ""})
        channels.append({"param": pid, "label": _clean_outfit_label(labels.get(pid) or "", pid),
                         "default": 0.0, "states": ch_states, "_order": order.get(pid, 999)})
    try:
        channels.extend(_param_outfit_channels(
            cdi_data, labels, order, {c["param"] for c in channels}))
    except Exception:
        pass
    channels.sort(key=lambda c: (c["_order"], c["param"]))
    for c in channels:
        c.pop("_order", None)
    _OUTFIT_CACHE[model_file] = (mt, channels)
    return [dict(ch, states=[dict(s) for s in ch["states"]]) for ch in channels]


def apply_outfit_ranges(channels: list, params) -> bool:
    """用真实值域把参数型通道的档位改成整数枚举（1..5 / 0..6）。"""
    if not channels or not params:
        return False
    rng = {}
    for p in params:
        try:
            nm = str((p or {}).get("id") or (p or {}).get("name") or "").strip()
            lo, hi = float((p or {}).get("min")), float((p or {}).get("max"))
        except (TypeError, ValueError):
            continue
        if nm and hi > lo:
            rng[nm] = (lo, hi)
    if not rng:
        return False
    changed = False
    for ch in channels:
        if ch.get("source") != "param":
            continue
        r = rng.get(ch.get("param"))
        if not r:
            continue
        lo, hi = r
        span = hi - lo
        int_like = (span <= 12 and abs(lo - round(lo)) < 1e-6
                    and abs(hi - round(hi)) < 1e-6)
        vals = ([float(v) for v in range(int(round(lo)), int(round(hi)) + 1)]
                if int_like else [round(lo + span * i / 4.0, 4) for i in range(5)])
        if len(vals) < 2:
            continue
        new_states = [{"name": "默认" if k == 0 else "%g" % v, "value": float(v), "file": ""}
                      for k, v in enumerate(vals)]
        if new_states != ch.get("states"):
            ch["states"] = new_states
            changed = True
    return changed


# ============================ 部位判定 ============================
ZONE_LABEL = {"head": "头部", "face": "脸", "chest": "上身", "waist": "腰臀",
              "body": "身体", "leg": "腿", "lower": "下半身", "foot": "脚", "hand": "手"}
_ZONE_YBANDS = (("head", 0.00, 0.24), ("chest", 0.24, 0.46),
                ("waist", 0.46, 0.66), ("leg", 0.66, 0.88),
                ("foot", 0.88, 1.01))
# 通道名/参数名 → 部位。顺序有意义："手套"排在"衣"前，"裤袜"排在"袜"前
_ZONE_WORDS = (
    ("hand", ("手套", "手", "袖", "腕", "指")),
    ("foot", ("鞋", "靴", "脚", "趾")),
    ("leg", ("裤袜", "丝袜", "袜", "裤", "腿")),
    ("waist", ("裙", "腰", "尾", "披风", "围巾", "腰带")),
    ("head", ("帽", "头", "发", "耳", "眼镜", "面具", "发饰")),
    ("chest", ("毛衣", "外套", "内衣", "泳装", "衣", "胸", "领", "羽织")),
)
# 双击：部件名 → (zone, 内置动画, 动作名关键词)。逐条照搬原版 pet_window.py L7243
DBLCLICK_NAME_RULES = (
    ("face", ("眼", "瞳", "眉", "嘴", "牙", "鼻", "脸", "腮"), "look_around", "eyes"),
    ("hand", ("手", "指", "臂", "掌", "肩", "袖"), "cheer", "hand"),
    ("head", ("头", "发", "角", "鬓", "辫", "耳"), "tilt", "head"),
    ("body", ("胸", "身体", "腰", "裙", "衣", "脖", "带", "绳", "腿", "脚", "鞋"),
     "sway", "body"),
)
# 部件名"合理高度上限"：长发/披风会垂到下半身，只按名字会把摸腿判成摸头
DBLCLICK_ZONE_MAX_Y = {"face": 0.50, "head": 0.45, "hand": 1.01, "body": 1.01}
# 名字对不上就按可见区相对高度分段（任何模型都能用）—— 数值同原版
DBLCLICK_HEIGHT_RULES = ((0.34, "head", "tilt", "head"),
                         (0.68, "body", "sway", "body"))
DBLCLICK_LOWER = ("lower", "sway", "body")
DBLCLICK_ZONE_LABEL = {"face": "摸脸", "hand": "握手", "head": "摸头",
                       "body": "摸身体", "lower": "摸腿"}


def zone_of_channel(ch) -> str:
    nm = "%s %s" % (ch.get("label") or "", ch.get("param") or "")
    for zone, words in _ZONE_WORDS:
        for w in words:
            if w in nm:
                return zone
    return ""


def zone_at_norm(nx, ny) -> str:
    """窗口归一化坐标 → 部位键（手在身体两侧靠外沿，其余按高度分段）。"""
    try:
        nx, ny = float(nx), float(ny)
    except (TypeError, ValueError):
        return ""
    if not (0.0 <= nx <= 1.0 and 0.0 <= ny <= 1.0):
        return ""
    if 0.20 <= ny <= 0.80 and (nx < 0.20 or nx > 0.80):
        return "hand"
    for zone, lo, hi in _ZONE_YBANDS:
        if lo <= ny < hi:
            return zone
    return ""


def zone_for_point(part_names, rel_y):
    """部件名（层级从上到下）+ 相对高度 → (zone, 内置动画, 动作名关键词)。"""
    for nm in part_names or []:
        if not nm:
            continue
        for zone, kws, builtin, hint in DBLCLICK_NAME_RULES:
            if any(k in nm for k in kws):
                if rel_y <= DBLCLICK_ZONE_MAX_Y.get(zone, 1.01):
                    return zone, builtin, hint
                break          # 这条名字在这个高度上说不通，看下一个名字
    for limit, zone, builtin, hint in DBLCLICK_HEIGHT_RULES:
        if rel_y < limit:
            return zone, builtin, hint
    return DBLCLICK_LOWER


# ============================ 避让几何（纯算术，不依赖 Qt）============================
AVOID_PLAN_PAD = 2


def avoid_dist_sq(px, py, vr, cursor_xy):
    """窗口放在 (px, py) 时，鼠标到模型可见 rect 的最近距离的平方（在内部则 0）。"""
    lx, ly, vw, vh = vr
    left, top = px + lx, py + ly
    right, bottom = left + vw, top + vh
    cx, cy = cursor_xy
    dx = max(left - cx, 0, cx - right)
    dy = max(top - cy, 0, cy - bottom)
    return dx * dx + dy * dy


def avoid_clamp(px, py, vr, screen_w, screen_h):
    """保证「模型可见区」完整留在屏幕内（窗口可以部分出屏）。"""
    lx, ly, vw, vh = vr
    px = max(-lx, min(px, screen_w - lx - vw))
    py = max(-ly, min(py, screen_h - ly - vh))
    return px, py


def avoid_plan(vr, cursor_xy, orig_xy, screen_w, screen_h, margin):
    """挑一个让鼠标脱离模型可见区的窗口位置。

    候选 = 左/右/上/下 + 四对角线（每个先算"刚好脱离 margin"所需位移），逐个 clamp
    进屏幕后按「是否达标 → 脱离多远 → 位移更小」打分取最优 —— 贴屏幕边、被 clamp
    压住的方向会自动让位给真正挪得开的另一条方向。
    返回 (tx, ty, dir_x, dir_y)。
    """
    lx, ly, vw, vh = vr
    ox, oy = orig_xy
    cx, cy = cursor_xy
    need = margin + AVOID_PLAN_PAD
    vl, vt = ox + lx, oy + ly
    v_right, v_bottom = vl + vw, vt + vh

    need_x = {1: (cx + need) - vl, -1: (cx - need) - v_right}
    need_y = {1: (cy + need) - vt, -1: (cy - need) - v_bottom}

    cands = []
    for sx in (1, -1):
        if need_x[sx] * sx > 0:
            cands.append((need_x[sx], 0))
    for sy in (1, -1):
        if need_y[sy] * sy > 0:
            cands.append((0, need_y[sy]))
    for sx in (1, -1):
        for sy in (1, -1):
            if need_x[sx] * sx > 0 and need_y[sy] * sy > 0:
                cands.append((need_x[sx], need_y[sy]))
    if not cands:
        cands = [(0, -(vh + need))]

    best = None
    for ddx, ddy in cands:
        tx, ty = avoid_clamp(ox + ddx, oy + ddy, vr, screen_w, screen_h)
        d2 = avoid_dist_sq(tx, ty, vr, cursor_xy)
        moved = abs(tx - ox) + abs(ty - oy)
        key = (1 if d2 >= margin * margin else 0, min(d2, margin * margin), -moved)
        if best is None or key > best[0]:
            best = (key, int(round(tx)), int(round(ty)), ddx, ddy)
    _, tx, ty, ddx, ddy = best
    dir_x = 1 if ddx > 0 else (-1 if ddx < 0 else 0)
    dir_y = 1 if ddy > 0 else (-1 if ddy < 0 else 0)
    return tx, ty, dir_x, dir_y


class MSG(ctypes.Structure):
    _fields_ = [("hwnd", ctypes.c_void_p),
                ("message", ctypes.c_uint),
                ("wParam", ctypes.c_size_t),
                ("lParam", ctypes.c_ssize_t),
                ("time", ctypes.c_uint),
                ("pt_x", ctypes.c_long),
                ("pt_y", ctypes.c_long)]


# ---- 首帧泵：让"加载中/切换模型"提示窗立刻上屏，而不是跟模型一起出现 ----
UI_PUMPING = False


def is_ui_pumping() -> bool:
    return bool(UI_PUMPING)


def pump_ui(ms: int = 140):
    """跑一小段事件循环，把刚 show() 出去的提示窗首帧真正刷到屏幕上。

    模型加载/切换是同步阻塞的（2~10s）。只 show()+repaint() 不够：Qt 顶级窗口的
    首帧要等消息循环转起来才贴到屏幕，主线程一被加载占住，那段"加载中…"就只停在
    backing store 里，等加载结束才和模型一起出现 —— 提示信息等于滞后了整整一次加载。

    这里只转 ms 毫秒（默认 140），并用 UI_PUMPING 挡住 worker 的 _drain（10ms 定时器）
    重入：否则加载期间又跑一遍命令循环，可能重复建窗。
    """
    global UI_PUMPING
    if UI_PUMPING:
        return
    try:
        from PyQt5.QtCore import QEventLoop, QTimer
        loop = QEventLoop()
        timer = QTimer()
        timer.setSingleShot(True)
        timer.timeout.connect(loop.quit)
        UI_PUMPING = True
        timer.start(max(0, int(ms)))
        loop.exec_()
    except Exception:
        pass
    finally:
        UI_PUMPING = False


class LoadingBubble(QWidget):
    """模型加载期的提示泡泡（样式照原版 LoadingBubble：圆角气泡 + 小尾巴、呼吸 + 省略号）。

    轻量版的模型是在 `PetWindow.__init__` 里**同步**加载的（符玄实测 10s 量级），
    这期间桌宠窗口本身还没 show，屏幕上没有任何反馈。所以这里做成一个独立的置顶
    小窗：加载一开始就弹出来，加载完（或失败）再淡出。
    说明：加载期间主线程被占住，动画会停住（表现为静态「加载中…」），提示作用照旧。
    窗口本身鼠标穿透，不挡桌宠拖拽，也不进任务栏。
    """

    SIZE = (128, 54)

    def __init__(self, text="加载中", anchor: QRect | None = None,
                 log=print, timeout_ms: int = 20000):
        super().__init__(None, Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint |
                         Qt.Tool | Qt.WindowTransparentForInput)
        self.log = log or (lambda *a: None)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_NoSystemBackground, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setAutoFillBackground(False)
        self._text = str(text or "加载中")
        self._font = QFont()
        self._font.setPointSize(9)
        self._font.setBold(True)
        # 走快捷键切模型时提示里带「3/51」这种序号，固定 128 宽会被截掉：
        # 按文字实测宽度撑开（上限 400），字号/样式不变。
        try:
            tw = int(QFontMetrics(self._font).horizontalAdvance(self._text))
        except Exception:
            tw = 0
        w = int(max(self.SIZE[0], min(400, tw + 34)))
        self.setFixedSize(w, self.SIZE[1])
        self._dot_count = 0
        # 直接从不透明开始：加载期间主线程被占住、定时器不会跑，淡入那一档在这里
        # 根本走不动（_opacity 会一直是 0，等于屏幕上什么都没有）。做完加载回到
        # 事件循环后，_tick 的呼吸/省略号立刻接上，不会闪。
        self._opacity = 1.0
        self._fade = "steady"             # steady | out | done
        self._start = self._fade_start = time.monotonic()
        self._bob = 0.0
        self._anchor = QRect(anchor) if anchor is not None else None
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)
        self._timer.start(50)             # 20fps 动画步进（同原版）
        self._finish_timer = QTimer(self)
        self._finish_timer.setSingleShot(True)
        self._finish_timer.timeout.connect(lambda: self.finish(0))
        self._timeout = QTimer(self)      # 兜底：加载卡死也别留一个孤儿小窗
        self._timeout.setSingleShot(True)
        self._timeout.timeout.connect(lambda: self.finish(0))
        self.reposition()
        try:
            self.show()
            self.raise_()
            # 先同步画一次（show 之后 backing store 里就有内容了），紧接着转一小段
            # 事件循环把首帧真正贴到屏幕上：只 repaint 不转循环，首帧会等加载结束才出现，
            # 提示就变成"和模型一起出现"了。重入由 UI_PUMPING 挡住（worker._drain 见它就让路）。
            self.repaint()
            pump_ui(int(os.environ.get("PET_LOADING_PUMP_MS") or 140))
        except Exception as e:
            self.log("[loading] 提示泡泡显示失败：%r" % (e,))
        if int(timeout_ms or 0) > 0:
            self._timeout.start(int(timeout_ms))

    def set_text(self, text: str):
        self._text = str(text or self._text)
        try:
            tw = int(QFontMetrics(self._font).horizontalAdvance(self._text))
            w = int(max(self.SIZE[0], min(400, tw + 34)))
            if w != self.width():
                self.setFixedSize(w, self.SIZE[1])
                self.reposition()
        except Exception:
            pass
        self.update()

    def finish(self, delay_ms: int | None = None):
        """加载完成/失败：淡出后自毁。默认至少显示 0.9s，免得小模型一闪而过。"""
        if self._fade in ("out", "done"):
            return
        if delay_ms is None:
            rest = int(max(0.0, 0.9 - (time.monotonic() - self._start)) * 1000)
        else:
            rest = int(delay_ms)
        if rest > 0:
            self._finish_timer.start(rest)
            return
        self._finish_timer.stop()
        self._timeout.stop()
        self._fade = "out"
        self._fade_start = time.monotonic()
        if not self._timer.isActive():
            self._timer.start(50)

    def reposition(self):
        """贴住"窗口将要出现的位置"顶部居中（等价原版贴在 Stage 顶部）。"""
        if self._anchor is None:
            scr = QApplication.primaryScreen()
            avail = scr.availableGeometry() if scr is not None else QRect(0, 0, 1280, 800)
            self.move(int(avail.center().x() - self.width() / 2), int(avail.y() + 40 + self._bob))
            return
        scr = None
        try:
            scr = QApplication.screenAt(self._anchor.center())
        except Exception:
            scr = None
        scr = scr or QApplication.primaryScreen()
        avail = scr.availableGeometry() if scr is not None else QRect(0, 0, 1280, 800)
        x = self._anchor.x() + (self._anchor.width() - self.width()) // 2
        y = self._anchor.y() + 6 + int(self._bob)
        x = max(avail.x() + 4, min(avail.right() - self.width() - 4, x))
        y = max(avail.y() + 4, min(avail.bottom() - self.height() - 4, y))
        self.move(int(x), int(y))

    def _tick(self):
        now = time.monotonic()
        if self._fade == "out":
            self._opacity = max(0.0, 1.0 - (now - self._fade_start) / 0.22)
            if self._opacity <= 0.0:
                self._fade = "done"
                self._timer.stop()
                self.hide()
                self.deleteLater()
                return
        if self._fade == "steady":
            t = now - self._start
            self._opacity = 0.72 + 0.28 * (0.5 + 0.5 * math.sin(t * 3.0))   # 呼吸
            self._dot_count = int(t * 3.0) % 4                              # 省略号
            self._bob = 2.0 * math.sin(t * 2.2)                             # 上下浮动 ±2px
            self.reposition()
        self.update()

    def paintEvent(self, _ev):
        if self._opacity <= 0.01:
            return
        qp = QPainter(self)
        qp.setRenderHint(QPainter.Antialiasing, True)
        w, h = self.width(), self.height()
        body_h = h - 9                    # 尾巴高度 9px
        body = QRectF(1.5, 1.5, w - 3, body_h - 3)

        path = QPainterPath()
        path.addRoundedRect(body, 12, 12)
        cx = w / 2.0
        tw = 13.0
        path.moveTo(cx - tw / 2, body_h - 3)
        path.lineTo(cx, h - 1.5)
        path.lineTo(cx + tw / 2, body_h - 3)
        path.closeSubpath()

        qp.fillPath(path, QColor(38, 38, 54, int(225 * self._opacity)))
        qp.setPen(QColor(255, 255, 255, int(55 * self._opacity)))
        qp.setBrush(Qt.NoBrush)
        qp.drawPath(path)

        qp.setPen(QColor(255, 255, 255, int(238 * self._opacity)))
        font = self._font
        qp.setFont(font)
        qp.drawText(body, Qt.AlignCenter, self._text + "." * self._dot_count)
        qp.end()


class PartHint(QWidget):
    """部件点选提示条：圆角深底 + 白字，自己画。

    以前是带样式表的 QLabel，可顶层透明窗上 `background: rgba(...)` 在这台机器上
    实测画不出来（grab 出来只有字、没有底），白字压在浅色模型上就糊了。
    底色/圆角/内边距改成一笔一画画出来，尺寸按文字实测算（长了折行，上限 460）。
    """

    BG = QColor(20, 24, 34, 215)
    PAD_X, PAD_Y, RADIUS, MAX_W = 10, 4, 8, 460

    def __init__(self, text: str = ""):
        super().__init__(None, Qt.Tool | Qt.FramelessWindowHint |
                         Qt.WindowStaysOnTopHint |
                         Qt.WindowTransparentForInput |
                         Qt.NoDropShadowWindowHint)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_NoSystemBackground, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self.setFocusPolicy(Qt.NoFocus)
        self._font = QFont()
        self._font.setPixelSize(12)
        self.setFont(self._font)
        self._text = ""
        self.set_text(text)

    def text(self) -> str:
        return self._text

    def set_text(self, text):
        self._text = str(text or "")
        self._resize_to_text()
        self.update()

    def _resize_to_text(self):
        fm = QFontMetrics(self._font)
        avail = self.MAX_W - 2 * self.PAD_X - 2
        br = fm.boundingRect(QRect(0, 0, avail, 10000), Qt.TextWordWrap, self._text)
        w = min(avail, max(1, int(br.width()))) + 2 * self.PAD_X + 2
        h = max(fm.height(), int(br.height())) + 2 * self.PAD_Y + 2
        self.setFixedSize(int(w), int(h))

    def paintEvent(self, ev):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setPen(Qt.NoPen)
        p.setBrush(self.BG)
        p.drawRoundedRect(QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5),
                          self.RADIUS, self.RADIUS)
        p.setPen(QColor(255, 255, 255))
        p.setBrush(Qt.NoBrush)
        r = QRectF(self.PAD_X, self.PAD_Y,
                   self.width() - 2 * self.PAD_X - 2, self.height() - 2 * self.PAD_Y - 2)
        p.drawText(r, Qt.AlignLeft | Qt.AlignVCenter | Qt.TextWordWrap, self._text)
        p.end()


class PetWindow(QWidget):
    """一个模型窗口。窗口矩形 = 渲染矩形（不再有"全屏舞台 + Stage 变换"那层）。"""

    def __init__(self, model_path: str, x: float = 0.5, y: float = 0.5,
                 scale: float = 1.0, fps: int = 60, log=print,
                 sound_getter=None, on_motion_sound=None,
                 ui_cfg=None, save_cfg=None, on_closed=None, on_cycle_window=None,
                 on_close_all=None, on_pick_model=None, on_switch_model=None,
                 on_reload_renderer=None, model_root="", loading_text="加载中"):
        super().__init__()
        self.log = log
        self.sound_getter = sound_getter or (lambda: True)
        self.on_motion_sound = on_motion_sound
        self.on_closed = on_closed
        self.on_cycle_window = on_cycle_window
        self.on_close_all = on_close_all
        self.on_pick_model = on_pick_model
        self.on_switch_model = on_switch_model
        self.on_reload_renderer = on_reload_renderer
        self.model_root = str(model_root or "")
        self._ui_cfg = dict(ui_cfg or {})
        self._save_cfg = save_cfg or (lambda **kw: None)

        self.scale = max(MIN_SCALE, min(MAX_SCALE, float(scale)))
        self.x_norm, self.y_norm = float(x), float(y)
        self._w = int(BASE_W * self.scale)
        self._h = int(BASE_H * self.scale)

        # 滚轮缩放做"连续动画"用的三个状态：目标 scale / 缩放锚点（光标全局坐标）/ 上一帧画面
        self._zoom_target = None
        self._zoom_anchor = None
        self._last_frame = None          # renderer.image 被清空时用它兜底，避免刷出空白帧

        # 「窗口不压任务栏」有两条路，默认走层级（任务栏下面一层），不走几何钳位：
        #   below_taskbar=true  → 窗口钉在任务栏下一层（永远被任务栏盖住，能贴到屏幕最底边）
        #   taskbar_avoid=true  → 旧做法：把窗口矩形钳出任务栏（模型浮在任务栏上沿，够不到底边）
        # 必须在 _apply_geometry 之前定好，否则首帧位置会按错的那套算。
        self._below_taskbar = bool(self._ui_cfg.get("below_taskbar", True))
        self._taskbar_avoid = bool(self._ui_cfg.get("taskbar_avoid", False))

        self.setWindowFlags(Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint |
                            Qt.NoDropShadowWindowHint | Qt.Tool)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_NoSystemBackground, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setAutoFillBackground(False)

        # ---- 加载提示 ----
        # 模型是在这里**同步**加载的（符玄 10s 量级），窗口本身要到加载完才 show；
        # 这段时间先弹一个「加载中…」的独立小窗，加载完（含失败）再淡出收掉。
        self._loading = None
        self._spawn_loading(loading_text or "加载中")
        try:
            self.renderer = ModelRenderer(model_path, self._w, self._h)
        except Exception:
            self._done_loading()
            raise
        self.log("model loaded in %.0f ms  vram_est=%.0fMB  params=%d parts=%d" % (
            self.renderer.load_ms, self.renderer.vram.get("mb", 0),
            len(self.renderer.model.GetParamIds()), len(self.renderer.part_list())))
        self._done_loading()
        self._bbox_cache = {"t": 0.0, "rect": None}
        self._apply_geometry()

        # ---- 渲染节拍 ----
        self._last = time.perf_counter()
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)
        self._timer.start(max(8, int(1000 / max(20, fps))))

        # ---- TTS 配音层（字幕 / 合成气泡 / 口型）----
        self._sub = {"text": "", "spoken": 0, "until": 0.0}
        self._sub_rel = None          # 字幕条相对默认位置的偏移（拖出来的，只在本次打开内有效）
        self._sub_drag = None
        self._bubble = {"text": "", "ratio": None, "until": 0.0}
        self._toast_box = {"text": "", "until": 0.0, "anchor": None}
        self._lip_on = False

        # ---- 交互状态 ----
        self._drag_from = None
        self._win_from = None
        self._dragging = False
        self._press_moved = False
        self._press_gpos = None
        self._frozen = False                     # 冻结渲染管线（诊断/未来接回部件点选用）
        self._menu = None
        self._menu_open = False
        self._avoid_grace = 0.0
        _app = QApplication.instance()
        if _app is not None:
            self._menu_topmost_filter = _MenuTopmostFilter(self)
            _app.installEventFilter(self._menu_topmost_filter)

        # 跟随 / 避让 / 双击互动 的开关（按模型记忆，写在 _pet_ui.json）
        self._track_on = bool(self._ui_cfg.get("track", True))
        self._avoid_on = bool(self._ui_cfg.get("avoid", False))
        self._dblclick_on = bool(self._ui_cfg.get("dblclick", True))
        # 显示范围：local=局部包围盒（窗口只留可见区）/ full=全屏可见
        # 原版按模型各记一份（display_modes[模型]），所以同一个模型下次打开还是上次的范围
        self._display_modes = dict(self._ui_cfg.get("display_modes") or {})
        _dm_key = os.path.abspath(model_path) if model_path else ""
        self._display_mode = str(self._display_modes.get(_dm_key)
                                 or self._ui_cfg.get("display_mode") or "local")
        # 菜单里的两个勾选项（原版同样持久化在 _pet_ui.json）
        self._anim_loop = bool(self._ui_cfg.get("anim_loop", False))
        self._subs_on = bool(self._ui_cfg.get("subtitles", True))
        self._meta_cache = None      # (model_path, model3.json 解析结果)
        self._sound_cache = {}       # 模型路径 → (有声动作数, 动作总数, 音频文件数)
        self._models_cache = None    # (root, 时间戳, [(名字, 路径)])
        self._warm_started = False

        # ---- 部件点选（原版「隐藏部件…」）----
        # 走官方做法：SetPartOpacity(部件索引, 0.0)，每帧在 Update 之前写。
        # 点中哪个部件就把整层透明度压到 0，模型自带的层级/子部件一起消失。
        self._part_mode = {"active": False, "part": None, "parts": [], "anchor": None,
                           "cycle": 0, "pick_pos": None}
        # 缩放会改变提示条/按钮的落点：记最后那一下在窗口内的位置（按缩放比跟过去）
        self._pm_last_local = None
        self._pm_layout_pending = False
        self._part_ui_anchor = None
        # 按模型记已隐藏的部件 id（部件索引随模型变，id 才稳，换模型互不影响）
        self._hidden_parts_ui: dict[int, str] = {}       # part 索引 → part id
        self._hidden_parts_by_model: dict[str, list] = dict(
            self._ui_cfg.get("hidden_parts_by_model") or {})
        self._apply_hidden_cfg()


        # ---- 关闭背景（布景层）----
        # 布景在最底层：把布景所在的 part 整层压掉，角色原样保留。
        # 认哪一层要逐 part 试渲染，同样拆成定时器分片（别把右键点完卡住）。
        self._bg_job = None
        self._bg_timer = QTimer(self)
        self._bg_timer.setInterval(30)
        self._bg_timer.timeout.connect(self._bg_probe_tick)
        self._bg_off = False
        self._bg_parts_by_model: dict[str, list] = dict(
            self._ui_cfg.get("bg_parts_by_model") or {})
        self._bg_param_by_model: dict[str, dict] = dict(
            self._ui_cfg.get("bg_param_by_model") or {})
        self._bg_job_kind = "param"
        self._bg_off_by_model: list = list(self._ui_cfg.get("bg_off_by_model") or [])
        self._apply_bg_cfg()

        # ---- 双击热区（原版 show_hotspots 的黄色圆点 + 序号）----
        self._hotspot = {"pts": [], "until": 0.0, "map": None, "model": "",
                         "geom": None, "build_t": 0.0}
        self._zone_hint = {"text": "", "until": 0.0, "pos": (0, 0)}

        # 姿态覆盖层：跟随走 renderer 的分层平滑；gesture 是说话微动作；
        # 拖拽惯性（sway）自己直接写 post_params，不经过这里。
        self._pose = {"track": {}, "gesture": {},
                      "track_dx": 0.0, "track_dy": 0.0}
        self._pose_keys: set[str] = set()
        self._track_smooth = {"x": 0.0, "y": 0.0, "sent": (None, None),
                              "t": 0.0, "sent_t": 0.0, "near": False}

        # 拖拽惯性（原版 _sway：位置→速度 EMA，每通道一套二阶弹簧，头发/衣物更软）
        self._sway = {"t": 0.0, "tx": 0.0, "ty": 0.0, "vx": 0.0, "vy": 0.0,
                      "fed": False, "ch": [], "defs": {}, "applied": {}, "init": False}
        self._sway_init()      # 模型已加载，先把通道解析出来

        # 避让状态
        self._avoid = {"orig": None, "vis": None, "pushing": False, "target": None,
                       "burst": 0, "hold_until": 0.0, "cursor": (None, 0.0),
                       "cursor_t": 0.0, "notify_n": 0}

        # 移动动画（避让回位 / 快捷键挪窗）
        self._move = {"active": False, "from": (0, 0), "to": (0, 0),
                      "start": 0.0, "on_done": None}

        # 换装通道（只在真有服装参数时存在）
        self._outfits = scan_outfits(self.renderer.model_path)
        self._outfit_sel = {ch["param"]: 0 for ch in self._outfits}
        self._outfit_cursor = 0
        self._outfit_zone_cursor: dict[str, int] = {}
        self._outfit_apply_ranges()
        if self._outfits:
            self.log("换装通道 %d 个：%s" % (
                len(self._outfits), " / ".join(c["label"] for c in self._outfits)))

        # 动画循环游标（全局快捷键 Ctrl+↑/↓ 用）
        self._anim_cursor = 0

        # ---- 部件点选 UI（照原版：深底提示条 + 「确认隐藏 X / 取消」按钮）----
        # 原版是三个真控件（样式：hint rgba(20,24,34,200) / 按钮 rgba(30,36,50,225)
        # + 蓝色描边、hover 提亮）。以前这里是 QPainter 画的假按钮，鼠标根本没
        # 落到透明区的像素上（WM_NCHITTEST 按模型 alpha 判穿透），点不动，也就
        # "隐藏部件失效"；换成真控件 + 部件模式下整窗可点，交互才和原版一致。
        # 提示条做成**独立的置顶小窗**，不是本窗口的子控件：可选显示范围是「局部包围盒」
        # 时，窗口就是紧贴模型的一块，子控件摆在窗口里任何位置都会压住脑袋/头发。
        # 只有把它放到窗口外面（模型头顶上方），才真的"不遮挡模型"。
        # 底色/圆角自己画（PartHint）：顶层透明窗上样式表的 background 实测画不出来。
        # 鼠标穿透 + 不抢焦点：点到它上面照样落到桌宠上，拖拽也不受影响。
        self._pm_hint = PartHint("")
        self._pm_hint_local = (0, 0)      # 提示条相对窗口的偏移（可为负 = 在窗口上方）

        self._pm_ok = QPushButton("确认隐藏", self)
        self._pm_cancel = QPushButton("取消", self)
        for _b in (self._pm_ok, self._pm_cancel):
            _b.setStyleSheet(
                "QPushButton{color:#fff;background:rgba(30,36,50,225);"
                "border:1px solid rgba(120,160,255,150);border-radius:8px;"
                "padding:4px 10px;font-size:12px;}"
                "QPushButton:hover{background:rgba(60,80,120,240);}")
            _b.setFocusPolicy(Qt.NoFocus)
            _b.adjustSize()
            _b.hide()
        self._pm_ok.clicked.connect(lambda _c=False: self._part_confirm())
        self._pm_cancel.clicked.connect(lambda _c=False: self.exit_part_mode())

        # 20ms 交互节拍：跟随 + 避让 + 惯性 + 移动动画
        self._slow = QTimer(self)
        self._slow.timeout.connect(self._slow_tick)
        self._slow.start(20)

        # 任务栏层级：置顶窗会盖住任务栏，这里每 2 秒把窗口钉回"任务栏下一层"，
        # 任务栏重建（explorer 重启 / 换主屏）也能跟上，不用等下一次点击。
        self._z_timer = QTimer(self)
        self._z_timer.timeout.connect(self._pin_z_below_taskbar)
        self._z_timer.start(2000)

        # 上一次给这个模型存过「全屏可见」就直接铺满屏（原版打开即恢复）
        self._display_applied = False
        if self._display_mode == "full":
            try:
                self.set_display_mode("full", save=False)
            except Exception as exc:
                self.log("[display] 恢复全屏失败：%r" % (exc,))

        # 模型目录预热（原版同样有个后台 scanner），首帧之后再跑，别抢启动时间
        if self.model_root and not self._warm_started:
            self._warm_started = True
            threading.Thread(target=self._warm_model_cache, name="model-warm",
                             daemon=True).start()

    # ======================= 几何 =======================
    def _screen(self) -> QRect:
        scr = QApplication.primaryScreen()
        geo = scr.geometry()
        at = QPoint(int(geo.x() + self.x_norm * geo.width()),
                    int(geo.y() + self.y_norm * geo.height()))
        target = None
        try:
            target = QApplication.screenAt(at)
        except Exception:
            target = None
        s = target or scr
        # 默认允许贴到屏幕最底边（模型脚踩屏幕/被任务栏盖住一截），所以取整块屏幕；
        # 只有显式开了几何钳位（taskbar_avoid）才退回可用工作区。
        return s.availableGeometry() if getattr(self, "_taskbar_avoid", False) else s.geometry()

    def _apply_geometry(self):
        g = self._screen()
        px = int(g.x() + self.x_norm * max(0, g.width() - self._w))
        py = int(g.y() + self.y_norm * max(0, g.height() - self._h))
        px, py = self._clamp_work(px, py)
        self.setGeometry(px, py, self._w, self._h)
        self._bbox_cache["rect"] = None
        self._avoid_rebase()

    # ======================= 任务栏避让 =======================
    def _screen_rects(self, at: QPoint | None = None):
        """(物理全屏矩形, 可用工作区矩形)。两者之差就是任务栏/被外壳占掉的那条边。"""
        scr = None
        if at is not None:
            try:
                scr = QApplication.screenAt(at)
            except Exception:
                scr = None
        scr = scr or QApplication.primaryScreen()
        if scr is None:
            return QRect(0, 0, 0, 0), QRect(0, 0, 0, 0)
        return scr.geometry(), scr.availableGeometry()

    def _clamp_work(self, x, y, w=None, h=None):
        """把窗口左上角钳到"不压任务栏"的位置。

        只在任务栏所在的那条边钳（Windows 任务栏可能在上下左右任一边）：
        窗口底边最多停在可用工作区的底边，其余方向保持原样——贴边、略微出屏
        （把模型拖到屏幕边缘）这些操作照旧，不是把模型锁死在屏幕里。

        默认**关**：改成靠窗口层级（`_pin_z_below_taskbar`）让任务栏压住模型，
        这样模型还能贴到屏幕最底边。开 `taskbar_avoid=true` 才回到几何钳位这套。
        """
        if not getattr(self, "_taskbar_avoid", False):
            return int(x), int(y)
        try:
            w = int(self._w if w is None else w)
            h = int(self._h if h is None else h)
            geo, work = self._screen_rects(QPoint(int(x) + w // 2, int(y) + h // 2))
            if geo.isNull() or work.isNull():
                return int(x), int(y)
        except Exception:
            return int(x), int(y)
        nx, ny = int(x), int(y)
        if work.top() > geo.top() and h <= work.height():
            ny = max(ny, work.top())
        if work.bottom() < geo.bottom() and h <= work.height():
            ny = min(ny, work.bottom() - h + 1)
        if work.left() > geo.left() and w <= work.width():
            nx = max(nx, work.left())
        if work.right() < geo.right() and w <= work.width():
            nx = min(nx, work.right() - w + 1)
        return nx, ny

    def move(self, *args):
        """所有 `move()` 都过一遍任务栏避让（拖动 / 鼠标避让 / 回位共用）。"""
        try:
            if len(args) == 2:
                x, y = int(args[0]), int(args[1])
            else:
                p = args[0]
                x, y = int(p.x()), int(p.y())
        except Exception:
            return super().move(*args)
        x, y = self._clamp_work(x, y)
        super().move(x, y)

    def _pin_z_below_taskbar(self) -> bool:
        """把桌宠窗钉在任务栏**下一层**（默认开）。

        置顶窗（WindowStaysOnTopHint）会盖住任务栏；这一步用 Win32 把本窗插到任务栏
        之后（仍留在 topmost 带里，照旧压住普通窗口），于是"一直处在任务栏底下"，
        而不是等用户点一下任务栏才被盖住。任务栏重建（explorer 重启）由定时器每 2s 补一次。
        """
        if not getattr(self, "_below_taskbar", True):
            return False
        # attach 到场景窗时要的是普通 owned 窗（可被别的窗覆盖），这时不能塞回 topmost 带
        if getattr(self, "_youling_attached", False):
            return False
        try:
            if not self.isVisible():
                return False
            ok = _pin_under_taskbar(self.winId())
        except Exception:
            ok = False
        if not ok and not getattr(self, "_below_taskbar_logged", False):
            self._below_taskbar_logged = True
            self.log("[z] 找不到任务栏窗口，暂按普通置顶处理")
        return ok

    def showEvent(self, ev):
        super().showEvent(ev)
        QTimer.singleShot(0, self._pin_z_below_taskbar)

    def move_to_px(self, x, y):
        """按屏幕像素直接定位窗口左上角（宿主让位用）。

        归一化坐标表达不了"透明边出屏"——贴着窗口边缘让开时，窗口往往有好几十像素
        在屏幕外，而本体仍然完整可见。这里直接给像素，省掉一次比例换算。
        """
        try:
            x, y = self._clamp_work(float(x), float(y))
        except Exception:
            pass
        try:
            self.setGeometry(int(round(float(x))), int(round(float(y))), self._w, self._h)
        except Exception as e:
            self.log("[move_px] 定位失败：%r" % (e,))
            return False
        self._bbox_cache["rect"] = None
        self._sync_norm()
        self._avoid_rebase()
        return True

    def _avoid_rebase(self):
        """宿主把窗口挪走之后，鼠标避让的回位点要跟着改。

        否则鼠标一离开，避让逻辑会把桌宠动画回**挪动之前**的位置——
        正好又压回被让开的窗口上。
        """
        a = getattr(self, "_avoid", None)
        if not isinstance(a, dict):
            return
        try:
            a["orig"] = (self.x(), self.y())
        except Exception:
            return
        a["vis"] = None
        a["target"] = None
        a["pushing"] = False

    # ======================= 加载提示 =======================
    def _target_rect(self) -> QRect:
        """窗口将要出现的位置（还没 show 也能算：屏幕可用区 + 归一化坐标 + 尺寸）。"""
        g = self._screen()
        px = int(g.x() + self.x_norm * max(0, g.width() - self._w))
        py = int(g.y() + self.y_norm * max(0, g.height() - self._h))
        px, py = self._clamp_work(px, py)
        return QRect(px, py, self._w, self._h)

    def _spawn_loading(self, text: str = "加载中", rect: QRect | None = None):
        """弹一个「加载中…」泡泡；自检模式（PET_DRY_RUN）下不弹，别污染自检截图。"""
        if os.environ.get("PET_DRY_RUN") == "1" or os.environ.get("PET_NO_LOADING_BUBBLE") == "1":
            return None
        try:
            bubble = LoadingBubble(text, rect or self._target_rect(), log=self.log)
        except Exception as e:
            self.log("[loading] 提示泡泡创建失败：%r" % (e,))
            return None
        self._loading = bubble
        return bubble

    def _done_loading(self):
        bubble, self._loading = getattr(self, "_loading", None), None
        if bubble is None:
            return
        try:
            bubble.finish()
        except Exception as e:
            self.log("[loading] 收提示泡泡失败：%r" % (e,))

    def _sync_norm(self):
        """把当前窗口位置换算回归一化坐标（拖动/避让/挪窗后必须刷新，
        否则宿主 /state 里还是旧坐标）。"""
        g = self._screen()
        geo = self.geometry()
        self.x_norm = max(-1.0, min(2.0, (geo.x() - g.x()) / max(1, g.width() - geo.width())))
        self.y_norm = max(-1.0, min(2.0, (geo.y() - g.y()) / max(1, g.height() - geo.height())))

    def apply_scale(self, scale: float, anchor_center: bool = True, anchor_gpos=None):
        """改缩放。`anchor_gpos` 给了就**以鼠标为锚点**：光标底下那个模型点缩放后
        还停在同一屏幕位置（滚轮缩放就是这么用的）。

        窗口内容和窗口是线性关系（ppu ∝ 窗口高、规范化 offset 不随尺寸变，Resize 后
        仍是同一条比例），所以窗口内坐标 × 新宽高比就是新的落点，不需要再碰 mvp。

        对外入口（宿主 setScale / 右键菜单 / 换装）走这里：一步到位，直接提交新尺寸。
        滚轮缩放走 `_zoom_step` 的连续动画。
        """
        self._zoom_target = None          # 外部强制改尺寸时，丢掉滚轮动画的未完成目标
        self._scale_to(scale, anchor_center=anchor_center, anchor_gpos=anchor_gpos)

    def _scale_to(self, scale: float, anchor_center: bool = True, anchor_gpos=None,
                  rebuild: bool = True, probe: bool = True,
                  force_frame: bool = True, min_px: int = 0):
        """把 scale 落到窗口上。

        窗口几何和渲染目标尺寸是同一步一起变的：每帧都按**当前窗口尺寸**重画，
        不做"把旧尺寸帧拉伸铺满"那种事——拉伸会让每帧的重采样相位都在动，
        整张图看着就在抖（缩放时画面晃动就是这么来的）。

        `rebuild`：要不要重建渲染目标；`min_px` 给了就只在像素尺寸变化 ≥ min_px 时才重建
        （滚轮动画尾部每帧只差 1px，重建纯浪费 1~2ms，肉眼也看不出来）。
        `probe`：是否顺带把第二块 FBO 建好（动画中间帧传 False，省一块分配）。
        `force_frame`：重建后是否立刻补画一帧；动画帧交给同一轮的 _tick 去画即可。
        """
        scale = max(MIN_SCALE, min(MAX_SCALE, float(scale)))
        new_w, new_h = int(BASE_W * scale), int(BASE_H * scale)
        if (new_w, new_h) == (self._w, self._h):
            # 窗口尺寸没变：只要渲染目标和窗口还差着尺寸就补一次
            if rebuild and ((self.renderer.width, self.renderer.height) != (new_w, new_h)):
                self._commit_renderer_size(probe=probe, force_frame=force_frame)
                self.update()
            return
        old = self.geometry()
        old_w, old_h = max(1, self._w), max(1, self._h)
        rx, ry = new_w / float(old_w), new_h / float(old_h)
        self.scale = scale
        self._w, self._h = new_w, new_h
        if rebuild:
            far = (abs(new_w - self.renderer.width) >= max(1, min_px) or
                   abs(new_h - self.renderer.height) >= max(1, min_px))
            if min_px <= 0 or far:
                self._commit_renderer_size(probe=probe, force_frame=force_frame)
        if anchor_gpos is not None:
            gx, gy = int(anchor_gpos.x()), int(anchor_gpos.y())
            lx, ly = gx - old.x(), gy - old.y()
            nx = int(round(gx - lx * rx))
            ny = int(round(gy - ly * ry))
            scr = self._screen()
            keep = 60                      # 允许略微出屏，但至少留 60px 能抓回来
            nx = max(scr.left() - new_w + keep, min(nx, scr.right() - keep))
            ny = max(scr.top() - new_h + keep, min(ny, scr.bottom() - keep))
            nx, ny = self._clamp_work(nx, ny, new_w, new_h)
            self.setGeometry(nx, ny, new_w, new_h)
        elif anchor_center:
            cx, cy = old.center().x(), old.center().y()
            self.setGeometry(QRect(cx - new_w // 2, cy - new_h // 2, new_w, new_h))
        else:
            self._apply_geometry()
        # 尺寸变了，可见包围盒要按新几何重算一次（_visible_rect 有 0.3s 缓存 + 比例换算，
        # 一次重算能撑住整段滚动，不用每帧都扫全图）
        self._bbox_cache["rect"] = None
        self._sync_norm()
        # 部件模式里：提示条要重新贴到（新尺寸的）模型上方，按钮跟着鼠标走
        if self._part_mode.get("active"):
            lx = ly = None
            if anchor_gpos is not None:
                lx = (anchor_gpos.x() - old.x()) * rx
                ly = (anchor_gpos.y() - old.y()) * ry
                self._pm_last_local = (lx, ly)
            elif self._pm_last_local is not None:
                self._pm_last_local = (self._pm_last_local[0] * rx,
                                       self._pm_last_local[1] * ry)
            self._part_ui_anchor = None if self._pm_last_local is None else (
                int(self._pm_last_local[0]), int(self._pm_last_local[1]))
            self._pm_layout_pending = True
        self.update()

    def _commit_renderer_size(self, probe: bool = True, force_frame: bool = True):
        """按当前窗口尺寸重建渲染目标。

        `renderer.resize()` 会把旧帧扔掉（image=None）：不在这一步补一帧，
        窗口在那之后就是空的（滚轮缩放时看到的空白帧就是这么来的）。
        所以默认重建完同步补画一帧，paintEvent 拿到的永远是有效画面；
        从 _tick 里调用时（force_frame=False）同一轮紧接着就会 step，不用重复画。
        """
        if (self.renderer.width, self.renderer.height) == (self._w, self._h):
            if probe:      # 尺寸已对齐：把动画期间省掉的第二块 FBO 补回来，免得下次点部件卡一下
                try:
                    self.renderer._ensure_fbo2()
                except Exception:
                    pass
            return
        self.renderer.resize(self._w, self._h, with_probe=probe)
        if not force_frame:
            return
        try:
            self.renderer.step(0.0)      # dt 会被 step 内部钳到 1/240，只推进一丁点
        except Exception as e:
            self.log("[zoom] 补帧失败：%r" % (e,))

    ZOOM_TAU = 0.04           # 平滑时间常数（秒）：约 4 帧（65ms）走到目标（越小越跟手）
    ZOOM_REBUILD_PX = 3       # 渲染目标尺寸差 ≥3px 才重建（尾部 1px 的抖动不值得 1~2ms）

    def _zoom_step(self, dt: float):
        """滚轮缩放的每帧推进：scale 指数逼近 `_zoom_target`。

        每帧都按新尺寸重建渲染目标并重画（画面始终是真尺寸渲染，不靠拉伸），
        但第二块 FBO 先不建、尺寸变化不足 3px 的帧跳过重建，把每帧成本压到 1~2ms。
        """
        target = self._zoom_target
        if target is None:
            return
        gap = target - self.scale
        if abs(gap) < 0.005:
            self._zoom_target = None
            self._scale_to(target, anchor_gpos=self._zoom_anchor,
                           probe=True, force_frame=self._frozen)
            return
        k = 1.0 - math.exp(-min(0.05, max(0.0, dt)) / self.ZOOM_TAU)
        k = min(1.0, max(0.12, k))
        self._scale_to(self.scale + gap * k, anchor_gpos=self._zoom_anchor,
                       probe=False, force_frame=self._frozen,
                       min_px=self.ZOOM_REBUILD_PX)

    # ======================= 渲染 =======================
    @guard_slot
    def _tick(self):
        now = time.perf_counter()
        dt = max(1.0 / 240.0, min(0.05, now - self._last))
        self._last = now
        if self._zoom_target is not None:    # 滚轮缩放的连续推进（改尺寸，不重建 FBO）
            self._zoom_step(dt)
        if not self._frozen:                 # 冻结时姿态停更，管线照跑
            self.renderer.step(dt)
        mono = time.monotonic()
        for box in (self._sub, self._bubble, self._toast_box):
            if box["text"] and box["until"] and mono > box["until"]:
                box["text"] = ""
        # 缩放后一帧才重排部件模式的提示条/按钮：这时 alpha_bbox 才是新尺寸下的
        if self._pm_layout_pending:
            self._pm_layout_pending = False
            if self._part_mode.get("active"):
                self._reposition_part_ui(self._part_ui_anchor)
        self.update()

    def paintEvent(self, ev):
        img = self.renderer.image
        if img is None:
            # 刚改过窗口尺寸时 renderer.image 会被清空（FBO 正在重建）：
            # 这时候直接 return 就是一张全透明的空白帧。拿上一帧顶上——
            # drawImage(self.rect(), img) 本来就按窗口矩形拉伸，尺寸不对也照样铺满。
            img = self._last_frame
        if img is None:          # 从头到尾还没有过帧（首帧之前）才真的不画
            return
        self._last_frame = img
        p = QPainter(self)
        p.setRenderHint(QPainter.SmoothPixmapTransform, True)
        p.drawImage(self.rect(), img)
        self._paint_hotspots(p)
        self._paint_zone_hint(p)
        self._paint_subtitle(p)
        self._paint_bubble(p)
        self._paint_toast(p)

    # ---- 部件点选：真实控件（QLabel 提示 + 确认/取消按钮），样式照原版 ----
    def _show_pm_hint(self, text: str, anchor=None):
        """摆好位置再显示提示条。

        提示条是顶层浮窗，先 show 再 move 会先在旧位置闪一帧（初次显示还可能是屏幕左上角）。
        """
        hint = self._pm_hint
        hint.set_text(text)
        self._reposition_part_ui(anchor)
        hint.show()
        hint.raise_()

    def _reposition_part_ui(self, anchor=None):
        """提示条**钉在模型头顶上方**（水平居中），只有「确认隐藏 / 取消」跟着鼠标走。

        以前两者一起贴在点击点旁边，鼠标一动提示条就满地跑、还容易压住刚选中的部件。
        现在提示条位置只跟模型包围盒有关，窗口不动它就不动；**不做屏幕边缘避让**
        （原来"顶到屏幕就翻到脚下"会让它跟着窗口跳，看着像乱跑）。
        anchor = 窗口内坐标，按钮从点击点右下 14px 起摆，出界就往反方向翻。
        """
        w, h = self.width(), self.height()
        hint, ok, cancel = self._pm_hint, self._pm_ok, self._pm_cancel
        # 尺寸由 PartHint 自己按文字算好（set_text 里已 setFixedSize），这里只管摆位
        ok.adjustSize()
        cancel.adjustSize()

        # 1) 提示条：贴模型头顶，但**落在窗口外面**（窗口里除了模型什么都没有，
        #    摆在窗口内就一定是压脸）。上面没空间（模型贴近屏幕顶）就翻到模型脚下。
        origin = self.mapToGlobal(QPoint(0, 0))
        bx, by, bw_, bh_ = 0, 0, w, h
        try:
            box = self.renderer.alpha_bbox(40)
        except Exception:
            box = None
        if box:
            bx, by, bw_, bh_ = box[0], box[1], box[2], box[3]
        hw, hh = hint.width(), hint.height()
        # 就钉在模型头顶上方（水平居中），**不做任何屏幕边缘避让**：
        # 原来"贴屏幕顶就翻到脚下"会让提示条跟着窗口位置跳来跳去，看着像乱跑。
        gx = origin.x() + int(bx + bw_ / 2 - hw / 2)
        gy = origin.y() + int(by - hh - 8)
        hint.move(int(gx), int(gy))
        self._pm_hint_local = (int(gx) - origin.x(), int(gy) - origin.y())

        # 2) 按钮：跟鼠标（仍在窗口内，鼠标点到哪儿就在哪儿旁边）
        btn_w = ok.width() + 8 + cancel.width()
        btn_h = max(ok.height(), cancel.height())
        if anchor is None:
            ax, ay = w // 2, self._pm_hint_local[1] + hh + 10
        else:
            ax, ay = int(anchor[0]), int(anchor[1])
        x, y = ax + 14, ay + 14
        if x + btn_w > w - 4:
            x = ax - 14 - btn_w
        if y + btn_h > h - 4:
            y = ay - 14 - btn_h
        x = max(4, min(x, w - 4 - btn_w))
        y = max(4, min(y, h - 4 - btn_h))
        ok.move(x, y)
        cancel.move(x + ok.width() + 8, y)

    # ---- 字幕：整句白字 + 已念字变金（逐字，不是整段跳）----
    # 字号/边距全部固定像素，不跟随桌宠缩放；文本框宽度跟着文字走、整体水平居中。
    SUB_FONT_PX = 20
    SUB_PAD_X = 16
    SUB_PAD_Y = 8
    SUB_MARGIN = 10

    def _bubble_font(self, text: str, avail: int) -> QFont:
        """合成进度气泡（"清嗓酝酿中 xx%"）的字号：同样固定像素，不随桌宠缩放。"""
        size = int(self.BUBBLE_FONT_PX)
        font = QFont("Microsoft YaHei")
        font.setPixelSize(size)
        fm = QFontMetrics(font)
        while size > 9 and fm.horizontalAdvance(text) > avail:
            size -= 1
            font.setPixelSize(size)
            fm = QFontMetrics(font)
        return font

    def _caption_font(self, text: str, avail: int) -> QFont:
        """字幕条字号：固定像素，不随桌宠变大变小。"""
        size = int(self.SUB_FONT_PX)
        font = QFont("Microsoft YaHei")
        font.setPixelSize(size)
        fm = QFontMetrics(font)
        while size > 9 and fm.horizontalAdvance(text) > avail:
            size -= 1
            font.setPixelSize(size)
            fm = QFontMetrics(font)
        return font

    def _sub_rect(self) -> QRect:
        """字幕框宽度按文字实际宽度算（不再铺满窗口），整体在窗口内水平居中。"""
        text = self._sub["text"] or " "
        margin = self.SUB_MARGIN
        avail = max(24, self.width() - margin * 2)
        font = self._caption_font(text, avail - self.SUB_PAD_X * 2)
        fm = QFontMetrics(font)
        tw = sum(fm.horizontalAdvance(ch) for ch in text)
        w = min(avail, max(24, tw + self.SUB_PAD_X * 2))
        h = fm.height() + self.SUB_PAD_Y * 2
        rect = QRect((self.width() - w) // 2, self.height() - h - margin, w, h)
        rel = self._sub_rel
        if rel is not None:
            dx = int(rel.x())
            dy = int(rel.y())
            # 拖出窗口就没法看了，夹回可视范围内
            dx = max(-rect.left(), min(dx, self.width() - rect.right() - 1))
            dy = max(-rect.top(), min(dy, self.height() - rect.bottom() - 1))
            rect.translate(dx, dy)
        return rect

    def _paint_subtitle(self, p: QPainter):
        text = self._sub["text"]
        if not text:
            return
        rect = self._sub_rect()
        font = self._caption_font(text, rect.width() - self.SUB_PAD_X * 2)
        fm = QFontMetrics(font)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setRenderHint(QPainter.TextAntialiasing, True)

        # 1) 柔和投影（两层，越远越淡），让字幕从桌宠上"浮"起来
        radius = rect.height() / 2.0
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(0, 0, 0, 70))
        p.drawRoundedRect(rect.adjusted(1, 4, -1, 3), radius, radius)
        p.setBrush(QColor(0, 0, 0, 40))
        p.drawRoundedRect(rect.adjusted(-2, 7, 2, 5), radius, radius)

        # 2) 深色玻璃感渐变药丸底 + 一圈极淡高光边
        grad = QLinearGradient(float(rect.x()), float(rect.y()),
                               float(rect.x()), float(rect.bottom()))
        grad.setColorAt(0.0, QColor(78, 86, 110, 222))
        grad.setColorAt(0.45, QColor(38, 44, 62, 234))
        grad.setColorAt(1.0, QColor(17, 21, 31, 242))
        p.setBrush(QBrush(grad))
        p.setPen(QPen(QColor(255, 255, 255, 46), 1.0))
        p.drawRoundedRect(QRectF(rect).adjusted(0.5, 0.5, -0.5, -0.5), radius, radius)

        # 3) 文字：整句在框内居中，已念字金色、未念白字，带 1px 暗影保证在亮背景上也清楚
        p.setFont(font)
        advances = [fm.horizontalAdvance(ch) for ch in text]
        total = sum(advances)
        x = rect.x() + (rect.width() - total) / 2.0
        base_y = rect.y() + (rect.height() - fm.height()) / 2.0 + fm.ascent()
        spoken = max(0, min(len(text), int(self._sub["spoken"] or 0)))
        gold = QColor(255, 206, 112)
        white = QColor(255, 255, 255)
        shadow = QColor(0, 0, 0, 120)
        for i, ch in enumerate(text):
            p.setPen(shadow)
            p.drawText(QPointF(x, base_y + 1.0), ch)
            p.setPen(gold if i < spoken else white)
            p.drawText(QPointF(x, base_y), ch)
            x += advances[i]

    # ---- 合成进度气泡（唱歌这类整段推理要等十几秒）----
    # 和字幕一样：固定像素字号与固定边距，不跟随桌宠缩放。
    BUBBLE_FONT_PX = 18
    BUBBLE_PAD_X = 14
    BUBBLE_PAD_Y = 6
    BUBBLE_MARGIN = 10

    def _bubble_rect(self, text: str) -> QRect:
        margin = self.BUBBLE_MARGIN
        avail = max(24, self.width() - margin * 2)
        font = self._bubble_font(text, avail - self.BUBBLE_PAD_X * 2)
        fm = QFontMetrics(font)
        w = min(avail, fm.horizontalAdvance(text) + self.BUBBLE_PAD_X * 2)
        h = fm.height() + self.BUBBLE_PAD_Y * 2 + (6 if self._bubble["ratio"] is not None else 0)
        return QRect((self.width() - w) // 2, margin, w, h)

    def _paint_bubble(self, p: QPainter):
        text = self._bubble["text"]
        if not text:
            return
        rect = self._bubble_rect(text)
        font = self._bubble_font(text, rect.width() - self.BUBBLE_PAD_X * 2)
        fm = QFontMetrics(font)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setRenderHint(QPainter.TextAntialiasing, True)
        # 轻投影 + 白卡 + 极淡描边（和字幕同一套观感：从桌宠上浮出来）
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(0, 0, 0, 60))
        p.drawRoundedRect(rect.adjusted(1, 3, -1, 2), 9, 9)
        p.setBrush(QColor(252, 252, 252, 238))
        p.setPen(QPen(QColor(0, 0, 0, 28), 1.0))
        p.drawRoundedRect(QRectF(rect).adjusted(0.5, 0.5, -0.5, -0.5), 9, 9)
        p.setFont(font)
        p.setPen(QColor(40, 40, 40))
        text_rect = QRect(rect.x() + self.BUBBLE_PAD_X, rect.y(),
                          rect.width() - self.BUBBLE_PAD_X * 2,
                          rect.height() - (6 if self._bubble["ratio"] is not None else 0))
        p.drawText(text_rect, Qt.AlignCenter, text)
        ratio = self._bubble["ratio"]
        if ratio is not None:
            bar = QRect(rect.x() + self.BUBBLE_PAD_X, rect.y() + rect.height() - 8,
                        rect.width() - self.BUBBLE_PAD_X * 2, 4)
            p.setBrush(QColor(225, 225, 228, 255))
            p.drawRoundedRect(bar, 2, 2)
            done = QRect(bar.x(), bar.y(), int(bar.width() * max(0.0, min(1.0, float(ratio)))),
                         bar.height())
            p.setBrush(QColor(255, 178, 71, 255))
            p.drawRoundedRect(done, 2, 2)

    def _show_toast(self, text: str, ms: int = 900):
        if not text:
            return
        self._toast_box["text"] = str(text)
        self._toast_box["until"] = time.monotonic() + max(0.3, float(ms) / 1000.0)
        try:
            cur = self.mapFromGlobal(QCursor.pos())
            self._toast_box["anchor"] = (cur.x(), cur.y())
        except Exception:
            self._toast_box["anchor"] = (self.width() // 2, 10)
        self.update()

    def _paint_toast(self, p: QPainter):
        """照搬原版 `zone_hint`（desktop_pet L6565-6600）：白字 + rgba(20,24,34,215)、
        radius 8、padding 3px 9px、12px 字号，贴在鼠标上方 18px，0.9s 自动消失。"""
        text = self._toast_box["text"]
        if not text:
            return
        font = QFont(self.font())
        font.setPixelSize(12)
        fm = QFontMetrics(font)
        pad_x, pad_y = 9, 3
        w = min(self.width() - 8, fm.horizontalAdvance(text) + pad_x * 2)
        h = fm.height() + pad_y * 2
        ax, ay = self._toast_box.get("anchor") or (self.width() // 2, 10)
        x = max(4, min(self.width() - w - 4, int(ax) - w // 2))
        y = max(4, int(ay) - h - 18)
        rect = QRect(x, y, w, h)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(20, 24, 34, 215))
        p.setFont(font)
        p.drawRoundedRect(rect, 8, 8)
        p.setPen(QColor(255, 255, 255))
        p.drawText(rect, Qt.AlignCenter, text)

    def _paint_hotspots(self, p: QPainter):
        """双击热区小圆点 + 序号（样式逐值照搬原版 _paint_hotspots）。"""
        hs = self._hotspot
        if not hs["pts"] or time.monotonic() >= hs["until"]:
            return
        p.setRenderHint(QPainter.Antialiasing, True)
        f = QFont()
        f.setPointSize(9)
        f.setBold(True)
        p.setFont(f)
        fm = p.fontMetrics()
        for pt in hs["pts"]:
            try:
                nx, ny, n = float(pt[0]), float(pt[1]), pt[2]
            except Exception:
                continue
            cx, cy = self.width() * nx, self.height() * ny
            p.setBrush(QBrush(QColor(255, 208, 64, 235)))
            p.setPen(QPen(QColor(38, 28, 8, 250), 1.8))
            p.drawEllipse(QPointF(cx, cy), 9.5, 9.5)
            txt = str(n)
            tw = fm.horizontalAdvance(txt)
            p.setPen(QPen(QColor(28, 20, 4, 255)))
            p.drawText(QPointF(cx - tw / 2.0, cy + fm.ascent() / 2.0 - 1.5), txt)

    def _paint_zone_hint(self, p: QPainter):
        """双击部位提示：鼠标上方一条小胶囊（原版 QLabel 样式：rgba(20,24,34,215)/radius 8/12px）。"""
        zh = self._zone_hint
        if not zh["text"] or time.monotonic() >= zh["until"]:
            return
        font = QFont("Microsoft YaHei", 9)
        font.setPointSize(9)
        fm = QFontMetrics(font)
        text = zh["text"]
        pad_x, pad_y = 9, 3
        w = fm.horizontalAdvance(text) + pad_x * 2
        h = fm.height() + pad_y * 2
        cur = self.mapFromGlobal(QCursor.pos())
        if zh["pos"]:
            cur = QPoint(int(zh["pos"][0]), int(zh["pos"][1]))
        x = max(4, min(self.width() - w - 4, cur.x() - w // 2))
        y = max(4, cur.y() - h - 18)
        rect = QRect(int(x), int(y), int(w), int(h))
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(20, 24, 34, 215))
        p.drawRoundedRect(rect, 8, 8)
        p.setFont(font)
        p.setPen(QColor(255, 255, 255))
        p.drawText(rect, Qt.AlignCenter, text)

    # ======================= TTS 服务调用的 8 个钩子 =======================
    def sub_karaoke(self, text, spoken=0, secs=None):
        txt = " ".join(str(text or "").split())
        if not txt:
            self._sub["text"] = ""
            self.update()
            return
        self._sub["text"] = txt
        self._sub["spoken"] = max(0, min(len(txt), int(spoken or 0)))
        if secs is not None:
            self._sub["until"] = time.monotonic() + max(0.5, float(secs))
        elif self._sub["until"] < time.monotonic():
            self._sub["until"] = time.monotonic() + 1.0
        self.update()

    def subtitle_hold(self, ms):
        if not self._sub["text"]:
            return
        self._sub["until"] = time.monotonic() + max(0.3, float(ms or 0) / 1000.0 - 0.1)
        self.update()

    def tts_progress(self, text, ratio=None):
        txt = " ".join(str(text or "").split())
        if not txt:
            self._bubble["text"] = ""
        else:
            if ratio is not None:
                try:
                    txt = "%s %d%%" % (txt, int(round(max(0.0, min(1.0, float(ratio))) * 100)))
                except Exception:
                    pass
            self._bubble.update({"text": txt, "ratio": ratio, "until": 0.0})
        self.update()

    def tts_gesture(self, offsets):
        """说话微动作：叠加到跟随姿态上（不覆盖，跟随仍是主体）。"""
        extra = {}
        for k, v in dict(offsets or {}).items():
            try:
                extra[k] = float(v)
            except (TypeError, ValueError):
                continue
        self._pose["gesture"] = extra
        self._flush_pose()
        return True

    def tts_lip_start(self, pcm=None, sr=None):
        self._lip_on = True
        self.renderer.set_post("ParamMouthOpenY", 0.0)
        return True

    def tts_lip_level(self, level):
        if not self._lip_on:
            return False
        try:
            v = max(0.0, min(1.0, float(level)))
        except Exception:
            return False
        # 口型也必须落在 Update 之后：motion 的嘴部曲线会把它冲掉
        self.renderer.set_post("ParamMouthOpenY", round(v, 2))
        return True

    def tts_lip_stop(self):
        self._lip_on = False
        self.renderer.drop_post("ParamMouthOpenY")
        return True

    def tts_play_motion(self, name):
        res = self.renderer.play_motion(str(name or ""), 3)
        return bool(res.get("ok"))

    # ======================= 命中：alpha 决定是否穿透 =======================
    def alpha_at(self, pos: QPoint) -> int:
        img = self.renderer.image
        if img is None or self.width() <= 0 or self.height() <= 0:
            return 0
        rx = int(pos.x() / self.width() * img.width())
        ry = int(pos.y() / self.height() * img.height())
        return self.renderer.alpha_at(rx, ry)

    def nativeEvent(self, eventType, message):
        try:
            msg = MSG.from_address(int(message))
            if msg.message == 0x0084:  # WM_NCHITTEST
                lp = msg.lParam
                sx = ctypes.c_short(lp & 0xFFFF).value
                sy = ctypes.c_short((lp >> 16) & 0xFFFF).value
                local = self.mapFromGlobal(QPoint(sx, sy))
                if self.rect().contains(local):
                    # 部件点选：提示条/按钮是真控件，且进行中整窗都要能点
                    # （原版此时模型冻结，鼠标点哪儿都交给 pickPart 处理）
                    if self._part_mode["active"]:
                        return True, 1
                    # 自己画的文字条 / 部件按钮不是模型像素，不能按 alpha 判穿透
                    if self._sub["text"] and self._sub_rect().contains(local):
                        return True, 1
                    if self._bubble["text"] and self._bubble_rect(self._bubble["text"]).contains(local):
                        return True, 1
                    return True, (1 if self.alpha_at(local) >= 8 else -1)
                return True, 1
        except Exception:
            pass
        return super().nativeEvent(eventType, message)

    # ======================= 鼠标 =======================
    @guard_slot
    def mousePressEvent(self, ev):
        self.raise_()          # 用户点谁，谁就在最上面（不靠定时器互相抢）
        self._drag_from = None
        self._press_gpos = ev.globalPos()
        self._press_moved = False

        if self._part_mode["active"]:
            self._part_pick(ev.pos())
            ev.accept()
            return

        if ev.button() == Qt.MiddleButton:
            # 中键 = 换装：点哪个部位就切那个部位相关的服装通道
            self._cycle_outfit(ev.pos())
            ev.accept()
            return

        if ev.button() == Qt.LeftButton:
            # 字幕条自己可拖（原版也是拖字幕、不拖整只桌宠）
            if self._sub["text"] and self._sub_rect().contains(ev.pos()):
                self._sub_drag = (ev.globalPos(),
                                  QPointF(self._sub_rel or QPointF(0.0, 0.0)))
                self._dragging = False
                ev.accept()
                return
            self._dragging = True
            self._drag_from = ev.globalPos()
            self._win_from = self.pos()
            self._sway_reset_feed()
            self._avoid["target"] = None
            ev.accept()
            return
        ev.accept()

    @guard_slot
    def mouseMoveEvent(self, ev):
        if self._sub_drag is not None:
            g0, rel0 = self._sub_drag
            d = ev.globalPos() - g0
            self._sub_rel = QPointF(rel0.x() + d.x(), rel0.y() + d.y())
            self.update()
            ev.accept()
            return
        if not self._dragging or self._drag_from is None:
            return
        if self._press_gpos is not None and \
                (ev.globalPos() - self._press_gpos).manhattanLength() > 4:
            self._press_moved = True      # 有拖动 → 不认作双击
        delta = ev.globalPos() - self._drag_from
        self.move(self._win_from + delta)
        self._sway_feed(self.x(), self.y())
        self.repaint()
        ev.accept()

    @guard_slot
    def mouseReleaseEvent(self, ev):
        if self._sub_drag is not None:
            self._sub_drag = None
            ev.accept()
            return
        if ev.button() == Qt.LeftButton and self._dragging:
            self._dragging = False
            self._drag_from = None
            self._sync_norm()          # 松手同步一次给宿主，拖动中不刷
            self._bbox_cache["rect"] = None
        ev.accept()

    @guard_slot
    def mouseDoubleClickEvent(self, ev):
        if ev.button() != Qt.LeftButton:
            return
        if self._press_moved:
            return
        if self._part_mode["active"]:
            # 部件点选期间双击的第二下也按"再点一次"处理：继续切下一层。
            # 不能走 _on_double_click — 那会播热区动画，正在挑部件时模型突然动起来，
            # 而且隐藏层的掩码是按冻结姿态算的，一动线框就和画面错位了。
            self._dragging = False
            self._part_pick(ev.pos())
            ev.accept()
            return
        if not self._dblclick_on:
            return
        self._dragging = False
        self._on_double_click(ev.pos())

    @guard_slot
    def wheelEvent(self, ev):
        """滚轮缩放：上滚放大，下滚缩小。只有落在模型可见包围盒里才吃事件，
        空白处让给下面窗口（旧版"滚一下背景窗口也跟着动"就是这么来的）。"""
        delta = ev.angleDelta().y()
        if delta == 0:
            ev.accept()
            return
        local = ev.pos()
        bbox = self._visible_rect()
        inside = self.alpha_at(local) > 0 or QRect(*bbox).contains(local)
        if not inside:
            ev.ignore()
            return
        step = ZOOM_STEP * (delta / 120.0)      # 按标准刻度换算：滚一格 = ±ZOOM_STEP
        # 连续缩放：滚轮只累加"目标 scale"，真正的尺寸由 _tick → _zoom_step 每帧逼近，
        # 一次滚动 = 一段 80ms 左右的平滑过渡，而不是一格一格的跳。
        # 以鼠标为锚点（记下全局坐标，动画每一帧都用它重新钉住光标下的模型点）。
        base = self._zoom_target if self._zoom_target is not None else self.scale
        self._zoom_target = max(MIN_SCALE, min(MAX_SCALE, base + step))
        self._zoom_anchor = QPoint(ev.globalPos())
        if abs(self._zoom_target - self.scale) < 1e-6:      # 已经顶到上下限
            self._zoom_target = None
        ev.accept()

    # ======================= 右键菜单（逐项照搬原版）=======================
    def _build_menu(self, menu: QMenu, expand_all: bool = False):
        clear_menu(menu)
        a = menu.addAction("鼠标跟随")
        a.setCheckable(True)
        a.setChecked(self._track_on)
        a.triggered.connect(self._set_track)
        a = menu.addAction("鼠标避让")
        a.setCheckable(True)
        a.setChecked(self._avoid_on)
        a.triggered.connect(self._set_avoid)
        a = menu.addAction("双击互动")
        a.setCheckable(True)
        a.setChecked(self._dblclick_on)
        a.triggered.connect(self._set_dblclick)

        # 关闭背景：勾上就把布景整层压掉（只留角色），再点一下还原
        a = menu.addAction("关闭背景")
        a.setCheckable(True)
        a.setChecked(bool(self._bg_off))
        a.triggered.connect(self._toggle_bg)
        self._bg_action = a

        # 显示范围：原版是两项真勾选（Qt 自己画勾选框），不再是 "✓ " 文本前缀
        rng = menu.addMenu("显示范围")
        for key, label in (("local", "局部包围盒"), ("full", "全屏可见")):
            act = QAction(label, rng)
            act.setCheckable(True)
            act.setChecked(self._display_mode == key)
            act.triggered.connect(lambda _c=False, k=key: self.set_display_mode(k))
            rng.addAction(act)

        menu.addSeparator()
        menu.addAction("隐藏部件…", self.enter_part_mode)
        menu.addAction("恢复部件", self.restore_parts)
        menu.addSeparator()

        # == 播放动画（懒构建，与原版一致）==
        fillers = [lazy_submenu(menu, "播放动画", self._build_anim_menu)]

        # 换装：只有模型真带服装参数通道时才出现，普通模型不会多出一条空菜单
        if self._outfits:
            fillers.append(lazy_submenu(menu, "换装", self._build_outfit_menu))

        menu.addSeparator()
        menu.addAction("隐藏", self.hide)
        menu.addAction("关闭", self.close_pet)
        menu.addAction("全部关闭", self._close_all)
        menu.addSeparator()
        cur_root = os.path.basename(self.model_root.rstrip("\\/")) if self.model_root else ""
        menu.addAction(("选择模型目录…（当前：%s）" % cur_root) if cur_root else "选择模型目录…",
                       self._pick_model)
        fillers.append(lazy_submenu(menu, "切换模型", self._build_switch_menu))
        menu.addAction("重新加载渲染器", self._reload_renderer)
        if expand_all:
            for _sub, fill in fillers:
                fill()
        return menu

    # ---------------- 动画 / 模型子菜单（结构照搬原版） ----------------
    def _build_outfit_menu(self, outfit: QMenu):
        """换装子菜单（懒填充，与原版一致）。"""
        outfit.clear()
        for ch in self._outfits:
            cur = int(self._outfit_sel.get(ch["param"], 0) or 0)
            head = outfit.addMenu("%s（%s）" % (ch["label"], self._outfit_name(ch)))
            for i, st in enumerate(ch["states"]):
                act = QAction(("✓ " if i == cur else "   ") + str(st["name"]), head)
                act.triggered.connect(lambda _c=False, c=ch, n=i: self._set_outfit_state(c, n))
                head.addAction(act)
        outfit.addSeparator()
        outfit.addAction("下一个换装（也可中键点模型部位）",
                         lambda _c=False: self._cycle_outfit(None))
        outfit.addAction("全部恢复默认", self._reset_outfits)

    def _parse_model_groups(self, path: str) -> dict:
        """model3.json → {组名: [{file, sound, text}]}。

        Cubism 3 把动作写在 FileReferences.Motions（大小写随导出工具变），
        只认根级 motions 的话，带配音的模型会被整片误判成"没接线"。
        """
        j = json.load(io.open(path, "r", encoding="utf-8"))
        fr = j.get("FileReferences") or {}
        mv = (fr.get("Motions") or fr.get("motions") or j.get("Motions")
              or j.get("motions") or {})
        out = {}
        for gname, arr in mv.items():
            rows = []
            for it in arr or []:
                snd = str(it.get("Sound") or it.get("sound") or "")
                txt = " ".join(str(it.get("Text") or it.get("text") or "").split())
                rows.append({"file": str(it.get("File") or it.get("file") or ""),
                             "sound": snd, "text": txt, "voiced": bool(snd)})
            out[str(gname)] = rows
        return out

    def _motion_meta(self) -> dict:
        """读 model3.json：动作分组、Sound/Text、作者声明 HitAreas、目录音频数。

        这些只用于**菜单展示**（♪ 标记、台词、分组计数），不碰 SDK；
        解析失败就当空表，菜单退回最简形态。
        """
        path = os.path.abspath(self.renderer.model_path or "")
        if self._meta_cache and self._meta_cache[0] == path:
            return self._meta_cache[1]
        data = {"groups": {}, "hitareas": [], "audio_files": 0}
        try:
            mdir = os.path.dirname(path)
            for gname, rows in self._parse_model_groups(path).items():
                for row in rows:
                    row["sound_ok"] = bool(row["sound"]) and os.path.exists(
                        os.path.join(mdir, row["sound"].replace("\\", "/")))
                data["groups"][gname] = rows
            j = json.load(io.open(path, "r", encoding="utf-8"))
            fr = j.get("FileReferences") or {}
            ha = fr.get("HitAreas") or fr.get("hitAreas") or j.get("hitareas") or []
            data["hitareas"] = [str(x.get("Name") or x.get("Id") or x.get("name")
                                    or x.get("id") or "")
                                for x in ha]
            n = 0
            base_depth = mdir.rstrip("\\/").count(os.sep)
            for cur, dirs, fs in os.walk(mdir):
                if cur.count(os.sep) - base_depth > 2:
                    dirs[:] = []
                    continue
                for f in fs:
                    if f.lower().endswith((".wav", ".mp3", ".ogg", ".m4a", ".flac")):
                        n += 1
            data["audio_files"] = n
        except Exception:
            pass
        self._meta_cache = (path, data)
        return data

    def _model_sound_info(self, path: str) -> tuple:
        """(带配音动作数, 动作总数, 目录音频文件数) —— 模型列表的 ♪ 标记用。"""
        key = os.path.abspath(path)
        hit = self._sound_cache.get(key)
        if hit:
            return hit
        n_snd = n_all = 0
        n_aud = 0
        try:
            mdir = os.path.dirname(key)
            for _g, rows in self._parse_model_groups(key).items():
                for row in rows:
                    n_all += 1
                    snd = row.get("sound") or ""
                    if snd and os.path.exists(os.path.join(mdir, snd.replace("\\", "/"))):
                        n_snd += 1
            base_depth = mdir.rstrip("\\/").count(os.sep)
            for cur, dirs, fs in os.walk(mdir):
                if cur.count(os.sep) - base_depth > 2:
                    dirs[:] = []
                    continue
                for f in fs:
                    if f.lower().endswith((".wav", ".mp3", ".ogg", ".m4a", ".flac")):
                        n_aud += 1
        except Exception:
            pass
        out = (n_snd, n_all, n_aud)
        self._sound_cache[key] = out
        return out

    def _seed_numbers(self) -> dict:
        """热区编号表：菜单里条目前的 #n 就是模型上那个点的号码（没建过热区就不标）。"""
        out = {}
        for it in (self._hotspot.get("map") or []):
            if it.get("kind") == "builtin":
                out[("builtin", it.get("key"))] = it.get("n")
            else:
                out[("motion", str(it.get("group") or ""), it.get("index"))] = it.get("n")
        return out

    def _build_anim_menu(self, anim: QMenu):
        anim.clear()
        meta = self._motion_meta()
        # 热区编号（#n）就是模型上那些点的号码：原版在首帧后就把热区铺好了，
        # 这里没铺过就现铺一次（很快），否则菜单里全是没编号的裸名字。
        if not self._hotspot.get("map"):
            try:
                self._ensure_click_map()
            except Exception:
                pass
        seeds = self._seed_numbers()

        def _tag(kind, text_label, n=None):
            return ("#%d %s" % (n, text_label)) if n else text_label

        if not self.renderer.image:
            anim.addAction("（模型还在加载…）").setEnabled(False)
            anim.addAction("刷新列表", lambda _c=False: self._refresh_motion_list())
            anim.addSeparator()

        if BUILTIN_ANIM:
            builtin_menu = anim.addMenu("内置动画")
            for key, item in BUILTIN_ANIM.items():
                n = seeds.get(("builtin", key))
                act = QAction(_tag("builtin", item["label"], n), builtin_menu)
                act.triggered.connect(lambda _c=False, k=key: self._menu_play(k))
                builtin_menu.addAction(act)

        motions = [m for m in self.renderer.motion_list() if not m.get("builtin")]
        if motions:
            total = len(motions)
            snd_total = sum(1 for m in motions if m.get("sound"))
            title = "模型动作（%d 组 / %d 个%s）" % (
                len({m.get("group") or "" for m in motions}), total,
                " / %d 个带配音" % snd_total if snd_total else "")
            sub_m = anim.addMenu(title)
            if meta.get("hitareas"):
                sub_m.addAction("作者声明的交互区：%s（双击热区按这些区铺）"
                                % " / ".join(x for x in meta["hitareas"][:6] if x)
                                ).setEnabled(False)
                sub_m.addSeparator()
            if snd_total:
                sub_m.addAction("♪ = 该动画带配音，播放时会出声").setEnabled(False)
                sub_m.addAction("配音诊断（哪些配音真的能出声）",
                                lambda _c=False: self._sound_diag())
                sub_m.addSeparator()
            elif meta.get("audio_files"):
                sub_m.addAction("该模型有 %d 个音频文件，但 model3.json 没声明 Sound，播不出声"
                                % meta["audio_files"]).setEnabled(False)
                sub_m.addSeparator()
            groups = {}
            for m in motions:
                groups.setdefault(m.get("group") or "", []).append(m)
            for gname, items in groups.items():
                gsnd = sum(1 for m in items if m.get("sound"))
                gtitle = "%s（%d%s）" % ("默认分组" if not gname else gname, len(items),
                                         "，%d 带配音" % gsnd if gsnd else "")
                gmenu = sub_m.addMenu(gtitle)
                for i, m in enumerate(items[:40]):
                    voiced = bool(m.get("sound"))
                    text = "%d. %s%s" % (i + 1, "♪ " if voiced else "", m.get("name") or m["label"])
                    n = seeds.get(("motion", str(gname), m.get("index")))
                    act = QAction(_tag("motion", text, n), gmenu)
                    act.triggered.connect(lambda _c=False, mm=m: self._menu_play(
                        mm["label"], group=mm.get("group") or "", index=mm.get("index")))
                    if voiced:
                        tip = ["配音：%s" % os.path.basename(str(m.get("sound") or ""))]
                        txt = self._motion_text(gname, m.get("index"))
                        if txt:
                            tip.append("台词：%s" % txt)
                        act.setToolTip("\n".join(tip))
                    gmenu.addAction(act)
                if len(items) > 40:
                    gmenu.addAction("…其余 %d 个（该模型动作太多，未全部列出）"
                                    % (len(items) - 40)).setEnabled(False)
        if not BUILTIN_ANIM and not motions:
            anim.addAction("（该模型没有可用动作）").setEnabled(False)

        anim.addSeparator()
        loop_act = QAction("循环播放", anim)
        loop_act.setCheckable(True)
        loop_act.setChecked(bool(self._anim_loop))
        loop_act.toggled.connect(self._set_anim_loop)
        anim.addAction(loop_act)

        sub_act = QAction("显示配音字幕", anim)
        sub_act.setCheckable(True)
        sub_act.setChecked(bool(self._subs_on))
        sub_act.setToolTip("带配音的动作播放时，在模型底部显示台词（默认开启）")
        sub_act.toggled.connect(self._set_subtitles)
        anim.addAction(sub_act)
        anim.addAction("重置字幕位置", lambda _c=False: self._reset_sub_pos())
        anim.addAction("停止动画", lambda _c=False: self._stop_anim())
        anim.addAction("刷新列表", lambda _c=False: self._refresh_motion_list())

        anim.addSeparator()
        hs = QAction("显示双击热区（3 秒）", anim)
        hs.setEnabled(bool(self._hotspot.get("map")))
        hs.triggered.connect(lambda _c=False: self.show_hotspots(None, 3.0))
        anim.addAction(hs)
        anim.addAction("重建双击热区", lambda _c=False: self.build_click_map(force=True))

    def _sound_diag(self):
        """配音诊断（原版同款）：声明几条、文件在不在、路径能不能解析。"""
        try:
            txt = self._sound_diag_text()
        except Exception as exc:
            txt = "诊断失败：%r" % (exc,)
            self.log("[menu] 配音诊断失败: %r" % (exc,))
        try:
            QMessageBox.information(self, "配音诊断", txt)
        except Exception:
            self._show_toast("配音诊断：%s" % txt.splitlines()[0], 1600)

    def _sound_diag_text(self) -> str:
        meta = self._motion_meta()
        model_json = str(self.renderer.model_path or "")
        mdir = os.path.dirname(model_json)
        idx = {}
        base_depth = os.path.abspath(mdir).count(os.sep) if mdir else 0
        for root, dirs, files in os.walk(mdir):
            depth = os.path.abspath(root).count(os.sep) - base_depth
            if depth >= 2:
                dirs[:] = []
            for f in files:
                if os.path.splitext(f)[1].lower() in (".wav", ".mp3", ".ogg", ".m4a",
                                                      ".flac"):
                    idx[f.lower()] = os.path.join(root, f)
        n_all = n_decl = 0
        miss = []
        for gname, items in sorted((meta.get("groups") or {}).items()):
            for i, it in enumerate(items):
                n_all += 1
                snd = str(it.get("sound") or "")
                if not snd:
                    continue
                n_decl += 1
                nm = os.path.basename(snd.replace("\\", "/")).lower()
                if nm and nm not in idx:
                    miss.append("%s#%d %s" % (gname or "(空)", i, nm))
        lines = ["模型：%s" % (os.path.basename(model_json) or "(未知)"),
                 "声明配音：%d / %d 个动作" % (n_decl, n_all),
                 "模型目录里找到音频文件：%d 个" % len(idx)]
        if n_decl:
            lines.append("配音文件已找到：%d 条；找不到：%d 条"
                         % (n_decl - len(miss), len(miss)))
        if miss:
            lines.append("找不到的动作：" + "；".join(miss[:8])
                         + (" 等" if len(miss) > 8 else ""))
        lines.append("")
        if n_decl:
            lines.append("播放时仍然没听到声音？看插件目录下的 _worker.log，"
                         "搜 [snd]：会写明是文件缺失还是解码失败。")
        else:
            lines.append("该模型的 model3.json 没有声明 Sound —— 播不出配音，也不会显示字幕。"
                         + ("（目录里有 %d 个音频文件，但没接到任何动作上）" % len(idx)
                            if idx else ""))
        return "\n".join(lines)

    def _motion_text(self, group, index) -> str:
        rows = (self._motion_meta().get("groups") or {}).get(str(group or "")) or []
        try:
            i = int(index if index is not None else 0)
        except (TypeError, ValueError):
            return ""
        if 0 <= i < len(rows):
            return rows[i].get("text") or ""
        return ""

    def _set_anim_loop(self, on):
        self._anim_loop = bool(on)
        self._save_cfg(anim_loop=self._anim_loop)

    def _set_subtitles(self, on):
        self._subs_on = bool(on)
        self._save_cfg(subtitles=self._subs_on)
        if not on:
            self._sub["text"] = ""
            self.update()

    def _reset_sub_pos(self):
        """字幕回到默认位置（贴模型底部居中）；不再写盘。"""
        self._sub_rel = None
        self.update()

    def _stop_anim(self):
        self.renderer.stop_motions()
        self._sub["text"] = ""
        self.update()

    def _refresh_motion_list(self):
        """刷新动作列表：motion 表是每次现读 SDK 的，重建菜单即可。"""
        self._meta_cache = None
        self._sound_cache = {}
        self._show_toast("动作列表已刷新", 900)

    def _build_switch_menu(self, sw: QMenu):
        sw.clear()
        root = self.model_root
        if not root or not os.path.isdir(root):
            sw.addAction("先到「选择模型目录…」挑一个文件夹").setEnabled(False)
            return
        items = self._list_models()
        if not items:
            sw.addAction("目录里没找到 .model3.json").setEnabled(False)
            return
        sw.addAction("模型目录：%s" % os.path.basename(root.rstrip("\\/"))).setEnabled(False)
        sw.addSeparator()
        cur = os.path.abspath(self.renderer.model_path or "")

        def _add(parent, name, path, star=False):
            text, tip = self._model_mark(name, path)
            act = QAction(("★ " if star else "") + text, parent)
            if star:
                act.setCheckable(True)
                act.setChecked(True)
            act.triggered.connect(lambda _c=False, p=path, n=name: self._switch_model(p, n))
            if tip:
                act.setToolTip(tip)
            parent.addAction(act)
            return act

        for name, path in items:
            if os.path.abspath(path) == cur:
                _add(sw, name, path, star=True)
                sw.addSeparator()
                break
        rest = [(n, p) for n, p in items if os.path.abspath(p) != cur]
        if len(rest) > 40:
            # 条目太多：先按首字母分组，某组仍超过 60 条再按前 3/4 个字符细分
            groups = {}
            for name, path in rest:
                groups.setdefault((name[0].upper() if name else "#"), []).append((name, path))
            split = {}
            for key in sorted(groups):
                arr = groups[key]
                if len(arr) <= 60:
                    split[key] = arr
                    continue
                for klen in (3, 4):
                    trial = {}
                    for name, path in arr:
                        trial.setdefault(name[:klen], []).append((name, path))
                    if klen == 4 or max(len(v) for v in trial.values()) <= 60:
                        for k2 in sorted(trial):
                            split["%s·%s" % (key, k2)] = trial[k2]
                        break
            for key in sorted(split):
                sub = sw.addMenu("%s（%d）" % (key, len(split[key])))
                for name, path in split[key]:
                    _add(sub, name, path)
        else:
            for name, path in rest:
                _add(sw, name, path)
        sw.addSeparator()
        sw.addAction("重新扫描模型", lambda _c=False: self._rescan_models())

    def _model_mark(self, name: str, path: str) -> tuple:
        """模型条目的 ♪ 标记（配了音 / 只有素材没接线），以及解释用 tooltip。"""
        try:
            n_snd, n_all, n_aud = self._model_sound_info(path)
        except Exception:
            return name, ""
        if n_snd:
            return ("♪ %s · 配音 %d/%d" % (name, n_snd, n_all),
                    "播放该模型的动作会出声：%d/%d 个动作带配音（model3.json 已声明 Sound）"
                    % (n_snd, n_all))
        if n_aud:
            return ("♪ %s · 语音素材 %d（未接入）" % (name, n_aud),
                    "目录里有 %d 个音频文件，但 model3.json 没声明 Sound，插件播不出声"
                    % n_aud)
        return name, ""

    def _rescan_models(self):
        self._meta_cache = None
        self._sound_cache = {}
        self._models_cache = None
        self._show_toast("已重新扫描模型目录", 900)

    def _warm_model_cache(self):
        """后台把模型目录扫一遍、把每个模型的配音计数算热（原版同款预热）。

        冷缓存时「切换模型」要读 250 个 model3.json 再逐个数音频（实测 0.4s），
        压在展开子菜单那一刻会卡一下。这里等首帧之后再在后台线程里慢慢算，
        每条之间让出 5ms，别把磁盘队列打满。
        """
        try:
            root = self.model_root
            if not root or not os.path.isdir(root):
                return
            t_end = time.monotonic() + 60.0
            while time.monotonic() < t_end and not self.renderer.image:
                time.sleep(0.2)
            for _nm, path in self._list_models():
                try:
                    self._model_sound_info(path)
                except Exception:
                    pass
                time.sleep(0.005)
            self.log("[menu] 模型缓存预热完成：%d 个" % len(self._list_models()))
        except Exception as exc:
            try:
                self.log("[menu] 模型缓存预热失败: %r" % (exc,))
            except Exception:
                pass

    def _list_models(self) -> list:
        """扫模型目录（同名补父目录名区分），返回 [(显示名, 绝对路径)]；结果缓存 60s。"""
        root = self.model_root
        if not root or not os.path.isdir(root):
            return []
        now = time.monotonic()
        c = self._models_cache
        if c and c[0] == root and now - c[1] < 60.0:
            return list(c[2])
        root_depth = os.path.abspath(root).rstrip("\\/").count(os.sep)
        out = []
        try:
            for dirpath, dirnames, filenames in os.walk(root):
                depth = os.path.abspath(dirpath).count(os.sep) - root_depth
                dirnames[:] = [d for d in dirnames if not d.startswith("_") and depth < 2]
                for f in filenames:
                    if f.lower().endswith(".model3.json"):
                        out.append(os.path.join(dirpath, f))
        except Exception:
            return []
        names = {}
        for path in out:
            base = os.path.basename(os.path.dirname(path)) or os.path.splitext(
                os.path.basename(path))[0]
            names[path] = base
        mark = {}
        for path, base in names.items():
            mark.setdefault(base, []).append(path)
        items = []
        for path, base in sorted(names.items()):
            parent = os.path.basename(os.path.dirname(os.path.dirname(path))) or ""
            nm = base if len(mark[base]) == 1 or not parent else "%s·%s" % (parent, base)
            items.append((nm, path))
        items = sorted(items, key=lambda x: x[0].lower())
        self._models_cache = (root, now, items)
        return list(items)

    def _close_all(self):
        if self.on_close_all:
            self.on_close_all()
        else:
            self.close_pet()

    def _pick_model(self):
        if self.on_pick_model:
            self.on_pick_model()
        else:
            self._show_toast("宿主未提供模型目录选择", 900)

    def _switch_model(self, path: str, name: str = ""):
        if self.on_switch_model:
            res = self.on_switch_model(path, name)
            if res is False:
                self._show_toast("切换模型失败：%s" % (name or path), 1200)
        else:
            self._show_toast("宿主未提供切换模型", 900)

    def _reload_renderer(self):
        if self.on_reload_renderer:
            self.on_reload_renderer()
        else:
            self._show_toast("宿主未提供重新加载", 900)

    @guard_slot
    def contextMenuEvent(self, ev):
        """用 popup() 而不是 exec_()：exec_ 进嵌套模态循环，菜单一旦没显示出来
        （置顶桌宠把菜单盖住 / Windows 抢激活），窗口就被那条循环锁死。"""
        m = self._menu
        if m is None:
            m = QMenu(self)
            m.setWindowFlag(Qt.WindowStaysOnTopHint, True)
            m.aboutToHide.connect(self._on_menu_hidden)
            self._menu = m
        if m.isVisible():
            m.close()
            self._on_menu_hidden()
            ev.accept()
            return
        self._build_menu(m)
        self._menu_open = True
        self._avoid_grace = 0.0
        m.popup(ev.globalPos())
        QTimer.singleShot(0, self._pin_menu_topmost)
        ev.accept()

    def _on_menu_hidden(self):
        self._menu_open = False
        self._avoid_grace = time.monotonic() + 0.5   # 刚点完菜单项，别立刻弹开

    def _pin_menu_topmost(self):
        """右键菜单/子菜单弹出来后补一次置顶（照搬原版）。

        桌宠窗口自己就是 topmost，谁最后 SetWindowPos 谁在上面；菜单弹出后
        不补这一下，菜单会被模型窗盖住 —— 表现是"右键没反应"。
        """
        try:
            if not self._menu_open:
                return
            m = self._menu
            if m is None or not m.isVisible():
                return
            _set_hwnd_topmost(m.winId())
            for sub in m.findChildren(QMenu):
                if sub.isVisible():
                    _set_hwnd_topmost(sub.winId())
        except Exception:
            pass

    def menu_dump(self) -> list:
        """把右键菜单展开成文本树 —— 自检用，看到的和用户看到的一致。"""
        m = QMenu(self)
        self._build_menu(m, expand_all=True)
        return [self._walk_menu(m, 0)]

    def _walk_menu(self, menu, depth) -> dict:
        items = []
        for act in menu.actions():
            if act.isSeparator():
                items.append("----")
            elif act.menu() is not None:
                items.append({act.text(): self._walk_menu(act.menu(), depth + 1)})
            else:
                items.append(("✓ " if act.isChecked() else "") + act.text())
        return items

    # ======================= 开关 =======================
    def _set_track(self, checked):
        self._track_on = bool(checked)
        self._save_cfg(track=self._track_on)
        # 关掉跟随也要把目标清零（原版是 _send_track_params(0,0)，让 JS 平滑回正），
        # 直接丢弃目标会让角色永远歪着上一次的方向。
        self._pose["track_dx"] = 0.0
        self._pose["track_dy"] = 0.0
        self._track_smooth.update({"sent": (0.0, 0.0), "near": False, "t": 0.0})
        self._push_track()
        self._show_toast("鼠标跟随：%s" % ("开" if self._track_on else "关"), 600)

    def _set_avoid(self, checked):
        self._avoid_on = bool(checked)
        self._save_cfg(avoid=self._avoid_on)
        if checked:
            self._avoid["orig"] = (self.x(), self.y())
            self._avoid["vis"] = self._visible_rect()
            self._avoid.update({"pushing": False, "target": None, "burst": 0,
                                "hold_until": 0.0})
            self._show_toast("鼠标避让：开（鼠标碰到模型会让开）", 700)
        else:
            self._animate_move_to(*self._orig_pos(), on_done=self._sync_norm)
            self._avoid.update({"orig": None, "vis": None, "pushing": False,
                                "target": None, "burst": 0, "hold_until": 0.0})
            self._show_toast("鼠标避让：关", 700)

    def _set_dblclick(self, checked):
        self._dblclick_on = bool(checked)
        self._save_cfg(dblclick=self._dblclick_on)
        self._show_toast("双击互动：%s" % ("开" if self._dblclick_on else "关"), 600)

    def _orig_pos(self):
        return self._avoid.get("orig") or (self.x(), self.y())

    # ======================= 隐藏部件（官方 SetPartOpacity）=======================
    # 结论修正（2026-11-27 实测）：live2d-py 1.1.1 的 SetPartOpacity(部件索引, 0.0)
    # 完全能用，前提是**写在 Update 之前** —— SDK 在 Update 里才会把部件透明度沿
    # 层级乘进 drawable。旧实现写在 Update 之后，只有 43/103 个叶部件见效，于是被
    # 误判成"绑定不支持 per-part 显隐"，绕去做了分帧合成 + 按三角形抠像素。
    # 现在：点选 → 探清这一点的部件层 → 整层透明度压 0；恢复时写回 1.0。
# ======================= 换装 =======================
    def _outfit_apply_ranges(self):
        if not any(c.get("source") == "param" for c in self._outfits):
            return
        r = self.renderer
        params = [{"id": v["id"], "min": v["min"], "max": v["max"]}
                  for v in (r.param_table().get("items") or [])]
        if apply_outfit_ranges(self._outfits, params):
            for ch in self._outfits:
                if ch.get("source") == "param" and not (0 <= self._outfit_sel.get(ch["param"], 0) < len(ch["states"])):
                    self._outfit_sel[ch["param"]] = 0

    def _outfit_name(self, ch) -> str:
        try:
            return str(ch["states"][int(self._outfit_sel.get(ch["param"], 0) or 0)]["name"])
        except Exception:
            return "默认"

    def _set_outfit_state(self, ch, idx, quiet=False) -> bool:
        try:
            idx = int(idx) % len(ch["states"])
        except Exception:
            return False
        st = ch["states"][idx]
        if not self.renderer.set_outfit(ch["param"], float(st["value"])):
            self._show_toast("该模型没有参数 %s" % ch["param"], 900)
            return False
        self._outfit_sel[ch["param"]] = idx
        self._bbox_cache["rect"] = None      # 剪影变了，避让包围盒要重算
        if not quiet:
            self._show_toast("换装：%s → %s" % (ch["label"], st["name"]), 900)
        self.repaint()
        return True

    def _reset_outfits(self):
        for ch in self._outfits:
            self._set_outfit_state(ch, 0, quiet=True)
        self.renderer.clear_outfits()
        for ch in self._outfits:
            self.renderer.set_outfit(ch["param"], float(ch["states"][0]["value"]))
        self._bbox_cache["rect"] = None
        self._show_toast("换装：已恢复默认", 800)

    @guard_slot
    def _cycle_outfit(self, pos: QPoint | None):
        """中键换装：指向哪个部位就切那个部位的通道；同部位多通道每次轮流。"""
        if not self._outfits:
            return False
        zone = ""
        if pos is not None:
            zone = zone_at_norm(pos.x() / max(1.0, self.width()),
                                pos.y() / max(1.0, self.height()))
        if zone:
            group = [c for c in self._outfits if zone_of_channel(c) == zone]
            if group:
                cur = int(self._outfit_zone_cursor.get(zone, 0) or 0) % len(group)
                ch = group[cur]
                self._set_outfit_state(ch, int(self._outfit_sel.get(ch["param"], 0) or 0) + 1)
                self._outfit_zone_cursor[zone] = (cur + 1) % len(group)
                return True
            self._show_toast("%s没有可换的服装" % ZONE_LABEL.get(zone, zone), 900)
            return False
        cur = int(self._outfit_cursor or 0) % len(self._outfits)
        ch = self._outfits[cur]
        self._set_outfit_state(ch, int(self._outfit_sel.get(ch["param"], 0) or 0) + 1)
        self._outfit_cursor = (cur + 1) % len(self._outfits)
        return True

    # ======================= 双击部位 =======================
    @guard_slot
    def _on_double_click(self, pos: QPoint):
        """双击：就近原则命中热区（每个动画一块领地）；只有地图建不出来才按部位兜底。"""
        if self._part_mode["active"]:
            return          # 部件点选期间屏蔽热区（双击的第二下已改交 _part_pick 切层）
        hs = self._hotspot_at(pos)
        if hs:
            self._play_hotspot(hs)
            return
        if (self._hotspot.get("model") == self._model_key()
                and self._hotspot.get("geom") == self._hotspot_geom()
                and (self._hotspot.get("map") or [])):
            return      # 点到的空白处（剪影外）：不响应，原版也是这个语义
        # ② 兜底（只在没有剪影/没有动作、地图都建不出来时才会走到）
        ny = pos.y() / max(1.0, self.height())
        zone, builtin, hint = zone_for_point([], ny)
        motion = self._find_zone_motion(hint)
        if motion:
            self.renderer.play_motion(motion[0], 2, False)
            label = motion[1]
        else:
            self.renderer.play_motion(builtin, 2, False)
            label = BUILTIN_ANIM.get(builtin, {}).get("label", builtin)
        self._flash_zone_hint("%s · %s" % (DBLCLICK_ZONE_LABEL.get(zone, zone), label))

    def _find_zone_motion(self, hint):
        """在模型自带动作里找名字含 hint 的那个（组名 + 文件名一起比对）。"""
        if not hint:
            return None
        for m in self.renderer.motion_list():
            if m.get("builtin"):
                continue
            nm = ("%s %s" % (m.get("group") or "", m.get("name") or "")).lower()
            if hint in nm:
                return m["label"], m["name"]
        return None

    @guard_slot
    def _sound_duration(self, snd: str) -> float:
        """查配音时长（wav 用标准库 wave；其它格式查不到就兜底 3.6s）。"""
        try:
            p = snd if os.path.isabs(snd) else os.path.join(
                os.path.dirname(self.renderer.model_path or ""), snd.replace("\\", "/"))
            if p.lower().endswith(".wav") and os.path.exists(p):
                import wave
                with wave.open(p, "rb") as w:
                    return min(30.0, max(0.8, w.getnframes() / float(w.getframerate() or 1)))
        except Exception:
            pass
        return 3.6

    def _menu_play(self, key: str, group: str = "", index=None):
        res = self.renderer.play_motion(key, 2, bool(self._anim_loop))
        snd = res.get("sound") if isinstance(res, dict) else ""
        if snd and self.sound_getter() and self.on_motion_sound:
            self.on_motion_sound(snd)
        # 带配音的动作用台词做字幕（原版同款：只有真能出声的那几条才显示）
        if self._subs_on:
            txt = self._motion_text(group, index) if group or index is not None else ""
            if txt:
                self.sub_karaoke(txt, 0, self._sound_duration(snd))
            elif not snd:
                self._sub["text"] = ""
                self.update()

    # ======================= 部件点选 / 隐藏 =======================
    @guard_slot
    def enter_part_mode(self):
        """进入部件点选（原版 `_enter_part_mode`）：冻结姿态、十字光标、顶部提示。"""
        pm = self._part_mode
        pm.update({"active": True, "part": None, "parts": [],
                   "cycle": 0, "pick_pos": None, "anchor": None})
        self.setCursor(Qt.CrossCursor)
        self.renderer.clear_overlay()
        self.renderer.clear_overlay_mask()
        self.renderer.freeze = True      # 原版 partMode：模型保持当前姿态不动
        # 顺手收掉屏幕上的黄色热区圆点：选部件时它们既是干扰，也容易被误当成可点的东西
        self._hotspot["pts"] = []
        self._pm_ok.hide()
        self._pm_cancel.hide()
        self._show_pm_hint("点击要隐藏的部件（同一位置再点可切到下一层，到底回顶层）", None)
        self.update()

    @guard_slot
    def exit_part_mode(self, clear: bool = True):
        pm = self._part_mode
        pm.update({"active": False, "part": None, "parts": [],
                   "cycle": 0, "pick_pos": None, "anchor": None})
        self.unsetCursor()
        self.renderer.freeze = False
        if clear:
            self.renderer.clear_overlay()
            self.renderer.clear_overlay_mask()
        self._pm_hint.hide()
        self._pm_ok.hide()
        self._pm_cancel.hide()
        self.update()

    @guard_slot
    def _part_pick(self, pos: QPoint):
        """点选部件：算出这个点上**从上到下**的所有层，再按叠放顺序逐层切换。

        顺序靠 peel（逐层剥离）拿：先把上层压掉，看谁让这个像素变，那就是下一层。
        同一位置再点一次 = 切到下面一层，到底后回到顶层。列表缓存在 pm["parts"]，
        不再每次重算 —— 以前每点一次都重算，重算结果只要差一项，
        `pm["parts"] == parts` 就为假、cycle 归零，表现就是"再点还是同一块"。
        """
        pm = self._part_mode
        same = (pm["pick_pos"] is not None and pm["parts"] and
                math.hypot(pos.x() - pm["pick_pos"][0],
                           pos.y() - pm["pick_pos"][1]) <= 8)
        if same:
            parts = list(pm["parts"])
            cycle = (int(pm["cycle"]) + 1) % len(parts)
        else:
            t0 = time.monotonic()
            parts = [int(i) for i in self.renderer.parts_stack_at(pos.x(), pos.y())]
            self.log("[part] 点选 (%d,%d)：%d 层，%.0fms（候选 %d / 探测 %d），%s" % (
                pos.x(), pos.y(), len(parts), (time.monotonic() - t0) * 1000,
                (self.renderer._last_peel[0] if getattr(self.renderer, "_last_peel", None) else -1),
                (self.renderer._last_peel[1] if getattr(self.renderer, "_last_peel", None) else -1),
                [self.renderer.part_id(i) for i in parts]))
            cycle = 0
        if not parts:
            pm.update({"part": None, "parts": [], "cycle": 0, "pick_pos": None,
                       "anchor": None})
            self._pm_last_local = (pos.x(), pos.y())
            self.renderer.clear_overlay_mask()
            self._pm_ok.hide()
            self._pm_cancel.hide()
            self._show_pm_hint("未选中部件（这个位置没有可隐藏的层）", None)
            self.update()
            return
        idx = int(parts[cycle])
        pm.update({"part": idx, "parts": list(parts), "cycle": cycle,
                   "pick_pos": (pos.x(), pos.y()), "anchor": (pos.x(), pos.y())})
        self._pm_last_local = (pos.x(), pos.y())
        mesh = bool(self.renderer.set_overlay_mask(idx))
        pid = self.renderer.part_id(idx)
        name = self.renderer.part_name(pid) or pid
        if len(name) > 18:
            name = name[:17] + "…"
        self._pm_ok.setText("确认隐藏 " + name)
        self._pm_ok.adjustSize()
        self._pm_ok.show()
        self._pm_ok.raise_()
        self._pm_cancel.show()
        self._pm_cancel.raise_()
        tail = "（蓝色网格会整层消失）" if mesh else "（没解析出网格，但整层会消失）"
        if len(parts) > 1:
            txt = ("已选中部件 %s（第 %d/%d 层，同一位置再点切下一层，到底回顶层）"
                   % (name, cycle + 1, len(parts)))
            if cycle > 0:
                txt += "；上面还挡着 %d 层" % cycle
        else:
            txt = "已选中部件 %s%s" % (name, tail)
        self._show_pm_hint(txt, (pos.x(), pos.y()))
        self.update()

    @guard_slot
    def _part_confirm(self):
        """确认隐藏这个部件 —— SetPartOpacity(部件索引, 0.0)，并保持选中模式接着点下一块。

        不再做"逐块试渲染探归属"：部件层在点选时已经按官方接口探清楚了，
        这里只是把透明度的值写进隐藏集合，一帧之内整层就消失。
        """
        pm = self._part_mode
        idx = pm.get("part")
        if idx is None:
            return
        if not self._apply_part_hidden(int(idx), True):
            self._show_toast("该部件不存在，换一处在点", 1000)
            return
        pid = self.renderer.part_id(int(idx))
        name = self.renderer.part_name(pid) or pid
        self.log("[part] 已隐藏部件 %s（%s，累计 %d 层）"
                 % (name, pid, len(self._hidden_parts_ui)))
        pm.update({"part": None, "parts": [], "cycle": 0, "pick_pos": None})
        self.renderer.clear_overlay_mask()
        self._pm_ok.hide()
        self._pm_cancel.hide()
        if pm["active"]:
            self._show_pm_hint("点击要隐藏的部件（整层一起隐藏；同一位置再点可切到下一层，到底回顶层）", None)
        self._bbox_cache["rect"] = None
        self.update()

    @guard_slot
    def _apply_part_hidden(self, index, hidden: bool = True) -> bool:
        """改一层的显示状态并落盘（按钮、worker action、启动恢复都走这里）。"""
        idx = int(index)
        pid = self.renderer.part_id(idx)
        if not self.renderer.set_part_hidden(idx, bool(hidden)):
            return False
        if hidden:
            self._hidden_parts_ui[idx] = pid
        else:
            self._hidden_parts_ui.pop(idx, None)
        self._save_hidden()
        self._bbox_cache["rect"] = None
        self.update()
        return True

    def _save_hidden(self):
        key = os.path.abspath(self.renderer.model_path)
        self._hidden_parts_by_model[key] = [
            pid for _, pid in sorted(self._hidden_parts_ui.items()) if pid]
        self._save_cfg(hidden_parts_by_model=self._hidden_parts_by_model)

    def _apply_hidden_cfg(self):
        """启动时把上次隐藏的部件接回去（按模型记 part id）。"""
        key = os.path.abspath(self.renderer.model_path)
        rec = self._hidden_parts_by_model.get(key)
        ids = []
        if isinstance(rec, dict):
            # 旧格式：{drawable 索引: part 索引} → 按 part 索引换成 id 迁移过来
            plist = self.renderer.part_list()
            for v in rec.values():
                try:
                    i = int(v)
                except (TypeError, ValueError):
                    continue
                if 0 <= i < len(plist):
                    ids.append(plist[i])
        elif isinstance(rec, (list, tuple)):
            ids = [str(x) for x in rec]
        for pid in ids:
            i = self.renderer.part_index(pid)
            if i < 0:
                continue
            if self.renderer.set_part_hidden(i, True):
                self._hidden_parts_ui[i] = pid
        if self._hidden_parts_ui:
            self._save_hidden()
            self.log("[part] 恢复上次隐藏的 %d 个部件" % len(self._hidden_parts_ui))

    @guard_slot
    def restore_parts(self):
        n = self.renderer.clear_hidden_parts()
        self._hidden_parts_ui.clear()
        self._save_hidden()
        self.exit_part_mode()
        self._bbox_cache["rect"] = None
        if n:
            self._show_toast("已恢复 %d 个部件" % n, 900)
        self.log("[part] 恢复 %d 个部件" % n)

    def hidden_parts_info(self) -> list[dict]:
        out = []
        for i, pid in sorted(self._hidden_parts_ui.items()):
            pid = pid or self.renderer.part_id(int(i))
            out.append({"part": int(i), "id": pid,
                        "name": self.renderer.part_name(pid) or pid})
        return out


    def reload_renderer(self) -> dict:
        """重新加载渲染器：换掉 ModelRenderer（模型文件其实没变，用来救驱动/贴图异常）。"""
        path = self.renderer.model_path
        old = self.renderer
        # 重载同样是同步的 10s 量级：先给「重新加载中…」，别让窗口干等
        self._spawn_loading("重新加载中", self.geometry())
        try:
            self.renderer = ModelRenderer(path, self._w, self._h)
        except Exception as exc:
            self._done_loading()
            self._show_toast("重新加载失败：%s" % exc, 1600)
            return {"ok": False, "error": str(exc)}
        self._done_loading()
        try:
            old.close()
        except Exception:
            pass
        self._hidden_parts_ui.clear()
        self._zoom_target = None         # 新渲染器尺寸已对齐当前窗口，未完成的缩放动画作废
        self._last_frame = None          # 别把旧模型的最后一帧当兜底画出来
        self._apply_hidden_cfg()
        self._apply_bg_cfg()
        self._sway_init()       # 新渲染器 = 新参数表，通道要重新解析
        self._bbox_cache["rect"] = None
        self._show_toast("渲染器已重新加载", 900)
        return {"ok": True, "load_ms": round(self.renderer.load_ms)}

    # ======================= 关闭背景 =======================
    # 首选模型自带的背景参数（背景TMD / 背景切换 / 背景透明度…）：压到最小值，布景整片消失，
    # 角色和动作完全不受影响。只有模型不带这类参数时，才退回"把布景所在 part 整层压掉"。
    def _bg_key(self) -> str:
        return os.path.abspath(self.renderer.model_path)

    def _apply_bg_cfg(self):
        """启动/换模型后把上次记下的背景设置接回去（参数优先，其次 part）。"""
        self._bg_off = False
        try:
            key = self._bg_key()
            if key not in self._bg_off_by_model:
                self.renderer.set_background_off(False)
                return
            cfg = self._bg_param_by_model.get(key) or {}
            pid = str(cfg.get("id") or "")
            if pid:
                self._bg_off = bool(self.renderer.set_post(pid, float(cfg.get("value") or 0.0)))
                return
            parts = list(self._bg_parts_by_model.get(key) or [])
            self._bg_off = self.renderer.set_background_off(True, parts or None)
        except Exception as exc:
            self._bg_off = False
            try:
                self.log("[bg] 应用背景设置失败：%r" % (exc,))
            except Exception:
                pass

    def _bg_clear_runtime(self):
        """把已经生效的背景手段撤掉（参数 + part 两条都撤，谁在用就撤谁）。"""
        cfg = self._bg_param_by_model.get(self._bg_key()) or {}
        pid = str(cfg.get("id") or "")
        if pid:
            try:
                self.renderer.restore_param_default(pid)
            except Exception:
                pass
        try:
            self.renderer.set_background_off(False)
        except Exception:
            pass
        self._bg_off = False

    def _toggle_bg(self, checked: bool):
        """右键「关闭背景」：勾上关掉布景，取消就还原。"""
        key = self._bg_key()
        if not checked:
            self._bg_timer.stop()
            self._bg_job = None
            self._bg_clear_runtime()
            if key in self._bg_off_by_model:
                self._bg_off_by_model.remove(key)
            self._save_bg()
            self._bbox_cache["rect"] = None
            self.update()
            self._show_toast("已恢复背景", 900)
            return
        cfg = self._bg_param_by_model.get(key) or {}
        pid = str(cfg.get("id") or "")
        if pid:
            self.renderer.set_post(pid, float(cfg.get("value") or 0.0))
            self._bg_off = True
            if key not in self._bg_off_by_model:
                self._bg_off_by_model.append(key)
            self._save_bg()
            self._bbox_cache["rect"] = None
            self.update()
            self._show_toast("已关闭背景（%s）" % (cfg.get("cn") or pid), 900)
            return
        parts = list(self._bg_parts_by_model.get(key) or [])
        if parts:
            self.renderer.set_background_off(True, parts)
            self._bg_off = True
            if key not in self._bg_off_by_model:
                self._bg_off_by_model.append(key)
            self._save_bg()
            self._bbox_cache["rect"] = None
            self.update()
            self._show_toast("已关闭背景", 900)
            return
        # 第一次点：先试背景参数，再退回 part
        job = None
        try:
            job = self.renderer.bgp_job()
        except Exception as exc:
            self.log("[bg] 准备参数探测失败：%r" % (exc,))
        if not job:
            self._show_toast("模型还没画出来，稍后再试", 1200)
            self._sync_bg_menu()
            return
        if job.get("done") and not job.get("cands"):
            # 这个模型没有背景参数，直接走 part 方案
            job = None
        if job is None:
            self._bg_start_part_job()
            return
        self._bg_job = job
        self._bg_job_kind = "param"
        self._show_toast("正在识别背景参数…", 1400)
        self._bg_timer.start()

    def _bg_start_part_job(self):
        job = None
        try:
            job = self.renderer.bg_job()
        except Exception as exc:
            self.log("[bg] 准备 part 探测失败：%r" % (exc,))
        if not job:
            self._sync_bg_menu()
            return
        self._bg_job = job
        self._bg_job_kind = "part"
        self._show_toast("正在识别背景层…", 1400)
        self._bg_timer.start()

    def _bg_probe_tick(self):
        job = self._bg_job
        if not job:
            self._bg_timer.stop()
            return
        kind = getattr(self, "_bg_job_kind", "part")
        done = False
        try:
            if kind == "param":
                done = self.renderer.bgp_step(job, budget=2)
            else:
                done = self.renderer.bg_step(job, budget=3)
        except Exception as exc:
            self.log("[bg] 探测中断：%s" % exc)
            job["best"] = None
            done = True
        if not done:
            return
        self._bg_timer.stop()
        self._bg_job = None
        best = job.get("best")
        key = self._bg_key()
        if best is None:
            if kind == "param":
                # 没找到能关掉布景的参数 → 退回 part 方案（真没有就提示）
                self._bg_start_part_job()
                return
            self._bg_parts_by_model.pop(key, None)
            self._bg_param_by_model.pop(key, None)
            self._sync_bg_menu()
            self._show_toast("这个模型没有可关的背景层", 1400)
            return
        if kind == "param":
            self._bg_param_by_model[key] = {"id": best["id"], "cn": best.get("cn") or "",
                                            "value": float(best["value"])}
            self.renderer.set_post(best["id"], float(best["value"]))
            self.renderer.set_background_off(False)
            self.log("[bg] 背景参数 = %s（消失 %.0f%%，外圈 %.0f%%）"
                     % (best["id"], best["frac"] * 100, best["outer"] * 100))
            news = "%s" % (best.get("cn") or best["id"])
        else:
            picked = [int(p) for p in (best if isinstance(best, (list, tuple)) else [best])]
            self._bg_parts_by_model[key] = picked
            self.renderer.set_background_off(True, picked)
            self.log("[bg] 背景层 = part %s" % picked)
            news = "part " + "、".join(str(p) for p in picked)
        self._bg_off = True
        if key not in self._bg_off_by_model:
            self._bg_off_by_model.append(key)
        self._save_bg()
        self._bbox_cache["rect"] = None
        self.update()
        self._show_toast("已关闭背景（%s）" % news, 1000)

    def _sync_bg_menu(self):
        """探测失败时把菜单里的勾选状态扳回去（菜单可能是常驻复用的）。"""
        try:
            act = getattr(self, "_bg_action", None)
            if act is not None:
                act.setChecked(bool(self._bg_off))
        except Exception:
            pass

    def _save_bg(self):
        self._save_cfg(bg_parts_by_model=self._bg_parts_by_model,
                       bg_param_by_model=self._bg_param_by_model,
                       bg_off_by_model=list(self._bg_off_by_model))

    def background_info(self) -> dict:
        key = self._bg_key()
        return {"off": bool(self._bg_off),
                "param": dict(self._bg_param_by_model.get(key) or {}),
                "parts": list(self.renderer.bg_parts_list)}

    # ======================= 双击热区（原版 click map）=======================
    # 照搬原版 pet_window.py L7292-7500：动画→部位语义优先归位，其余最远点采样，
    # 保证每个动画都点在剪影里某个互不重合的位置（不挤成一团，也不再是"随机点"）。
    MAX_HOTSPOTS = 48
    BUILTIN_ZONE = {"nod": "head", "shake": "head", "tilt": "head",
                    "sway": "body", "look_around": "face", "cheer": "hand"}
    NAME_ZONE_HINTS = (
        ("head", ("head", "hair", "头", "发")),
        ("face", ("face", "eye", "cheek", "mouth", "kiss", "脸红", "脸", "眼", "嘴", "眉")),
        ("hand", ("hand", "arm", "finger", "手", "臂", "指")),
        ("body", ("body", "chest", "skirt", "waist", "breast",
                  "衣", "身", "胸", "裙", "腰")),
        ("lower", ("leg", "foot", "thigh", "腿", "脚", "鞋")),
    )

    def _hint_of_name(self, name: str):
        """动作名 → 部位 hint（"touch_head" → head）；认不出语义返回 None。"""
        s = str(name or "").lower()
        for zone, kws in self.NAME_ZONE_HINTS:
            if any(k in s for k in kws):
                return zone
        return None

    def _hotspot_entries(self) -> list[dict]:
        """待分配热区的动画清单：模型自带动作在前，内置动画在后（同原版）。"""
        entries = []
        for m in self.renderer.motion_list():
            label = str(m.get("label") or "").strip()
            if not label:
                continue        # 空条目（个别模型有 File:""）：播不出来，别占热区
            if m.get("builtin"):
                entries.append({"kind": "builtin", "label": m.get("cn") or label,
                                "key": label, "group": "builtin", "index": -1,
                                "sound": "", "hint": self.BUILTIN_ZONE.get(label)})
            else:
                nm = "%s %s" % (m.get("group") or "", label)
                entries.append({"kind": "motion", "label": label, "key": label,
                                "group": m.get("group"), "index": m.get("index"),
                                "sound": m.get("sound") or "",
                                "hint": self._hint_of_name(nm)})
        return entries

    def _hotspot_cells(self) -> list[dict]:
        """剪影内的候选格子（画布归一化坐标 + 相对高度/相对横向位置决定的部位）。"""
        arr = self.renderer._alpha_arr()
        if arr is None:
            return []
        W, H = self.renderer.width, self.renderer.height
        # 采样密度跟着**剪影**走：全屏可见时画布是整块屏幕，按画布算步长会把只有
        # 几百像素宽的角色切成七八格，热区既铺不满、位置也粗得没法点。
        bb = None
        try:
            bb = self.renderer.alpha_bbox(60)
        except Exception:
            bb = None
        if bb and bb[2] > 8 and bb[3] > 8:
            bx, by, bw_, bh_ = bb
            step = max(6, min(bw_, bh_) // 26)
            xs = range(max(0, bx + step // 2), min(W, bx + bw_), step)
            ys = range(max(0, by + step // 2), min(H, by + bh_), step)
        else:
            step = max(8, min(W, H) // 26)
            xs = range(step // 2, W, step)
            ys = range(step // 2, H, step)
        # 先量每条采样行的剪影左右边界：行内相对横向位置 rx 能区分
        # "身体中段"和"两侧肢体"，否则手臂上的格子会被当成头部（点头 → 点手臂）。
        rows = {}
        for y in ys:
            row = arr[y]
            lo = hi = -1
            for x in xs:
                if int(row[x]) > 60:
                    if lo < 0:
                        lo = x
                    hi = x
            if lo >= 0:
                rows[y] = (lo, hi)
        cells = []
        maxw = float(max((hi - lo) for lo, hi in rows.values())) if rows else 1.0
        for y, (lo, hi) in rows.items():
            row = arr[y]
            span_x = float(max(1, hi - lo))
            # 只有接近最宽的行（真正张开手臂那一行）才把这些行的两端当"手"，
            # 否则裙摆/披风的两侧也会被算成手。
            wide = (hi - lo) >= 0.90 * max(1.0, maxw)
            for x in range(lo, hi + 1, step):
                if int(row[x]) > 60:
                    cells.append({"x": x / float(W), "y": y / float(H),
                                  "rx": (x - lo) / span_x, "wide": wide})
        if not cells:
            return []
        cel_ys = [c["y"] for c in cells]
        y0, y1 = min(cel_ys), max(cel_ys)
        span = max(1e-6, y1 - y0)
        # 剪影相对高度 → 可选部位集合。一个格子可以同时属于几个部位：
        # 头顶格子既算 head 也算 face，否则 look_around 这类"摸脸"的动画
        # 一格都分不到，只能退到全局最远点（跑到脚上去）。
        for c in cells:
            rel = (c["y"] - y0) / span
            lateral = bool(c.get("wide")) and (c["rx"] < 0.16 or c["rx"] > 0.84)
            zs = set()
            if rel < 0.34 and not lateral:
                zs.update(("head", "face"))
            elif rel < 0.68:
                zs.update(("body", "chest", "waist"))
            else:
                zs.update(("lower", "leg", "foot"))
            if 0.18 <= rel <= 0.82 and lateral:
                zs.add("hand")
            c["z"] = zone_for_point([], rel)[0]     # 主部位（仅兜底比较用）
            c["zs"] = zs
        return cells

    def _assign_hotspots(self, entries, cells) -> list[dict]:
        """每个动画挑一个格子：语义优先归位，其余贪心最远点采样（互不重合）。"""
        asp = max(1.0, self.height() / float(max(1, self.width())))
        chosen = []

        def _mind(c):
            best = 2.0
            for s in chosen:
                dx = c["x"] - s["nx"]
                dy = (c["y"] - s["ny"]) * asp
                d = (dx * dx + dy * dy) ** 0.5
                if d < best:
                    best = d
            return best

        def _pick(pool):
            live = [c for c in pool if not c.get("_used")]
            if not live:
                return None, -1.0
            if not chosen:
                # 第一个点压在部位重心：没有参照点时"最远点采样"会挑到边角
                # （发梢/裙摆），看着像点错地方，也把后续的点挤到奇怪的位置。
                cx = sum(c["x"] for c in live) / float(len(live))
                cy = sum(c["y"] for c in live) / float(len(live))
                best = min(live, key=lambda c: (c["x"] - cx) ** 2 + (c["y"] - cy) ** 2)
                return best, 2.0
            best, bd = None, -1.0
            for c in live:
                d = _mind(c)
                if d > bd:
                    bd, best = d, c
            return best, bd

        if len(entries) <= self.MAX_HOTSPOTS:
            ordered = entries
        else:
            ordered = ([e for e in entries if e.get("hint")]
                       + [e for e in entries if not e.get("hint")])[: self.MAX_HOTSPOTS]
        out = []
        for i, e in enumerate(ordered):
            c, d0 = None, -1.0
            if e.get("hint"):
                c, d0 = _pick([c2 for c2 in cells
                               if e["hint"] in (c2.get("zs") or (c2["z"],))])
                if c is not None and d0 < 0.02:      # 这个部位挤满了 → 退回全局
                    c = None
            if c is None:
                c, _ = _pick(cells)
            if c is None:
                break
            c["_used"] = True
            chosen.append({"nx": c["x"], "ny": c["y"]})
            out.append({"nx": c["x"], "ny": c["y"], "n": i + 1, **e})
        return out

    def _model_key(self) -> str:
        """当前模型的唯一键（热区缓存按模型隔离）。"""
        try:
            return os.path.abspath(self.renderer.model_path or "")
        except Exception:
            return ""

    def _hotspot_geom(self) -> tuple:
        """热区地图的几何签名：模型 + 画布像素尺寸。

        热区坐标是"当时那块画布"的归一化值，画点/命中时又乘当前窗口宽高；
        切「全屏可见」会把画布换成整屏（ppu 不变、用 SetOffset 把角色钉在原处），
        同一个 0.2 就从窗口里的 80px 变成屏上的 512px —— 圆点整片甩到模型外。
        签名一变就重建地图，别拿旧坐标乘新窗口。
        """
        key = self._model_key()
        try:
            return (key, int(self.renderer.width), int(self.renderer.height))
        except Exception:
            return (key, 0, 0)

    def _ensure_click_map(self) -> list:
        """取当前模型的热区地图；还没建过 / 换了模型 / 画布尺寸变了就重建一次。"""
        hs = self._hotspot
        mp = hs.get("map")
        if (mp and hs.get("model") == self._model_key()
                and hs.get("geom") == self._hotspot_geom()):
            return mp
        try:
            self.build_click_map(force=True)
        except Exception as e:
            self.log("[hotspot] 建图失败：%r" % (e,))
        mp = self._hotspot.get("map") or []
        if (self._hotspot.get("model") == self._model_key()
                and self._hotspot.get("geom") == self._hotspot_geom()):
            return mp
        return []

    def build_click_map(self, force: bool = False) -> dict:
        """把每个动画分配到剪影上一个互不重合的点（原版「重建双击热区」）。"""
        if (self._hotspot["map"] and not force
                and self._hotspot.get("model") == self._model_key()
                and self._hotspot.get("geom") == self._hotspot_geom()):
            return {"ok": True, "cached": True, "n": len(self._hotspot["map"])}
        entries = self._hotspot_entries()
        if not entries:
            self._hotspot.update({"map": [], "model": self._model_key(),
                                  "geom": self._hotspot_geom()})
            return {"ok": True, "n": 0}
        self.renderer.step(0.0)          # 保证有帧可采样
        cells = self._hotspot_cells()
        if not cells:
            self.log("[hotspot] 剪影为空（模型还没出帧），暂时不铺热区")
            return {"ok": False, "n": 0, "error": "没有可采样的剪影"}
        m = self._assign_hotspots(entries, cells)
        self._hotspot.update({"map": m, "model": self._model_key(),
                              "geom": self._hotspot_geom()})
        self._hotspot["pts"] = []
        self.log("[hotspot] 热区 %d 个：%s" % (
            len(m), ", ".join("#%d %s @(%.3f,%.3f)" % (x["n"], x["label"], x["nx"], x["ny"])
                              for x in m)))
        return {"ok": True, "n": len(m), "items": m}

    def show_hotspots(self, pts=None, secs: float = 3.0) -> dict:
        hs = self._hotspot
        if pts is None:
            if not hs["map"] or hs.get("geom") != self._hotspot_geom():
                self._ensure_click_map()
            pts = [(x["nx"], x["ny"], x["n"]) for x in (hs["map"] or [])]
        hs["pts"] = list(pts or [])
        hs["until"] = time.monotonic() + float(secs)
        self._bbox_cache["rect"] = None      # 圆点可能在剪影外，避让包围盒要放宽
        self.update()
        return {"shown": len(hs["pts"]), "secs": secs}

    # 透明像素上仍算"正压着圆点"的距离（画布短边 2.2%，与原版一致）
    HOTSPOT_EDGE_TOL = 0.022

    def _hotspot_at(self, pos: QPoint):
        """双击命中：就近原则（原版同款），不是"必须点在圆点 10px 内"。

        每个动画在剪影上独占一块领地（见 _assign_hotspots 的最远点采样），
        双击落在谁的领地里就播谁 —— 点不同位置必然是不同的动画。
        只有落在剪影外的透明像素上时才收紧：必须几乎正压着圆点才算点到，
        否则模型一动、贴在发梢/轮廓上的热区就"点不动"。
        """
        mp = self._ensure_click_map()
        if not mp:
            return None
        W, H = max(1, self.width()), max(1, self.height())
        px, py = float(pos.x()), float(pos.y())
        best, bd = None, float("inf")
        for it in mp:
            try:
                dx = float(it["nx"]) * W - px
                dy = float(it["ny"]) * H - py
            except (KeyError, TypeError, ValueError):
                continue
            d = math.hypot(dx, dy)
            if d < bd:
                bd, best = d, it
        if best is None:
            return None
        if self.alpha_at(pos) < 24 and bd > self.HOTSPOT_EDGE_TOL * min(W, H):
            return None         # 点在模型外的空白处：不响应，别把空白点的账算到最近的热区
        return best

    def _play_hotspot(self, it):
        if it.get("kind") == "builtin":
            self.renderer.play_motion(it["key"], 2, False)
        else:
            self.renderer.play_motion(it["label"], 2, False)
        snd = it.get("sound") or ""
        if snd and self.sound_getter() and self.on_motion_sound:
            self.on_motion_sound(snd)
        self.show_hotspots([(it["nx"], it["ny"], it["n"])], 1.2)
        self._flash_zone_hint("#%d %s" % (it["n"], it["label"]))
        self.log("[hotspot] dblclick #%d %s @(%.3f,%.3f)" % (
            it["n"], it["label"], it["nx"], it["ny"]))
        return it

    def _flash_zone_hint(self, text: str):
        self._zone_hint["text"] = str(text)
        self._zone_hint["until"] = time.monotonic() + 0.9
        self._zone_hint["pos"] = None
        self.update()

    # ======================= 显示范围 =======================
    def set_display_mode(self, mode: str, save: bool = True):
        """local=局部包围盒（窗口只包住模型可见区）；full=全屏可见（窗口铺满整屏）。

        原生引擎里窗口就是渲染视口：Resize 会按窗口高度重新贴合画布（ppu=H/画布高），
        所以铺满全屏后模型会被放大约 2.5 倍。这里用 SetScale 把 ppu 精确还原到切换前
        的值（实测误差 0.0%），再用 SetOffset 把角色钉回原来的屏幕位置——SetOffset 的
        单位经实测是「窗口半宽/半高」（dx=off*W/2，dy=-off*H/2）。
        """
        mode = "full" if str(mode) == "full" else "local"
        if mode == self._display_mode and getattr(self, "_display_applied", False):
            return self._display_mode
        old_center = self.geometry().center()
        scr = self._screen()
        old_w, old_h = self.width(), self.height()
        try:
            ppu_old = float(self.renderer.model.GetMvp()[0]) * old_w / 2.0
        except Exception:
            ppu_old = 0.0
        self._display_mode = mode
        if mode == "full":
            self._w, self._h = scr.width(), scr.height()
            self.renderer.resize(self._w, self._h)
            try:
                self.renderer.model.SetScale(1.0)       # Resize 会保留旧缩放，先归一再量
                self.renderer.resize(self._w, self._h)
                ppu_new = float(self.renderer.model.GetMvp()[0]) * self._w / 2.0
                if ppu_old > 1e-6 and ppu_new > 1e-6:
                    self.renderer.model.SetScale(float(ppu_old / ppu_new))
                c = scr.center()
                dx = old_center.x() - c.x()
                dy = old_center.y() - c.y()
                self.renderer.model.SetOffset(float(2.0 * dx / self._w),
                                             float(-2.0 * dy / self._h))
            except Exception as e:
                self.log("[display] 全屏换算失败：%r" % (e,))
            self.setGeometry(scr)
        else:
            self._w, self._h = int(BASE_W * self.scale), int(BASE_H * self.scale)
            self.renderer.resize(self._w, self._h)
            try:
                self.renderer.model.SetScale(1.0)
                self.renderer.model.SetOffset(0.0, 0.0)
                self.renderer.resize(self._w, self._h)
                ppu_new = float(self.renderer.model.GetMvp()[0]) * self._w / 2.0
                if ppu_old > 1e-6 and ppu_new > 1e-6:
                    self.renderer.model.SetScale(float(ppu_old / ppu_new))
                self.renderer.model.SetOffset(0.0, 0.0)
            except Exception as e:
                self.log("[display] 局部换算失败：%r" % (e,))
            nx = old_center.x() - self._w // 2
            ny = old_center.y() - self._h // 2
            nx, ny = self._clamp_work(nx, ny, self._w, self._h)
            self.setGeometry(nx, ny, self._w, self._h)
        self._bbox_cache["rect"] = None
        # 画布尺寸/偏移都变了：旧热区是按旧画布归一化的，坐标和圆点都会甩出去，
        # 直接作废，下次显示/双击时按新几何重建（见 _hotspot_geom）。
        self._hotspot.update({"map": [], "pts": [], "model": "", "geom": None})
        self._sync_norm()
        self._display_applied = True
        if save:
            key = os.path.abspath(self.renderer.model_path or "")
            if key:
                self._display_modes[key] = self._display_mode
            self._save_cfg(display_mode=self._display_mode,
                           display_modes=self._display_modes)
        self._show_toast("显示范围：%s" % ("全屏可见" if mode == "full" else "局部包围盒"), 900)
        return self._display_mode


    # ======================= 跟随 / 避让 / 惯性 =======================
    def _visible_rect(self):
        """模型可见区（相对窗口左上角）。0.3s 缓存，换装/缩放时作废。"""
        now = time.monotonic()
        c = self._bbox_cache
        if c["rect"] and now - c["t"] < 0.3:
            return c["rect"]
        bb = self.renderer.alpha_bbox(20)
        if bb:
            sx = self.width() / max(1.0, float(self.renderer.width))
            sy = self.height() / max(1.0, float(self.renderer.height))
            rect = (int(bb[0] * sx), int(bb[1] * sy),
                    max(1, int(bb[2] * sx)), max(1, int(bb[3] * sy)))
        else:
            rect = (0, 0, self.width(), self.height())
        c["rect"], c["t"] = rect, now
        return rect

    def _cursor_in_pet(self, gp: QPoint) -> bool:
        local = self.mapFromGlobal(gp)
        if not self.rect().contains(local):
            return False
        return self.alpha_at(local) > 20

    def _flush_pose(self):
        """把说话微动作写进逐帧覆盖层；跟随走 renderer 的分层平滑，拖拽惯性自己直写。"""
        r = self.renderer
        total: dict[str, float] = {}
        for src in (self._pose.get("gesture") or {},):
            for k, v in src.items():
                total[k] = total.get(k, 0.0) + float(v)
        pids = set()
        for k, v in total.items():
            pid = r.resolve_param(k)
            if pid:
                pids.add(pid)
                r.set_post(pid, v)
        for pid in list(self._pose_keys):
            if pid not in pids:
                r.post_params.pop(pid, None)
        self._pose_keys = pids
        self._push_track()

    # ---- 跟随：原版映射 + 原版每帧分层指数平滑 ----
    def _track_targets(self, dx: float, dy: float) -> dict:
        """dx/dy ∈ [-1,1]（dy 正方向朝下）→ 参数目标值，幅度逐值照搬原版。"""
        return {
            "ParamEyeBallX": dx * 1.0,
            "ParamEyeBallY": -dy * 1.0,
            "ParamAngleX": dx * 16.0,
            "ParamAngleY": -dy * 12.0,
            "ParamAngleZ": -dx * dy * 4.0,
            "ParamBodyAngleX": dx * 7.0,
            "ParamBodyAngleZ": dx * 3.0,
        }

    def _push_track(self):
        """把当前跟随目标 + 说话微动作偏移一起推给渲染器（渲染器每帧再分层逼近）。"""
        r = self.renderer
        dx = float(self._pose.get("track_dx", 0.0)) if self._track_on else 0.0
        dy = float(self._pose.get("track_dy", 0.0)) if self._track_on else 0.0
        tgt = self._track_targets(dx, dy)
        for k, v in (self._pose.get("gesture") or {}).items():
            try:
                tgt[k] = float(tgt.get(k, 0.0)) + float(v)
            except (TypeError, ValueError):
                continue
        # 目标已经是「正前方」（鼠标移出近场 / 回到正中 / 关掉跟随）：保留 7 个通道、
        # 把值置 0 推下去，让渲染层按 tau 平滑归零；基座收敛到 0 附近后由 _apply_track
        # 自动 pop 通道、把呼吸/物理交还回去。
        # 这里**不能**换成空表：空表等于「放手不写」，saved 会停在最后一次跟随的姿态上，
        # 鼠标一移开模型就永远歪在离开的方向（本次修复的问题）。
        for k in list(tgt):
            try:
                if abs(float(tgt[k])) < 0.02:
                    tgt[k] = 0.0
            except (TypeError, ValueError):
                continue
        self._pose["track"] = tgt
        r.set_track_target(tgt)

    @guard_slot
    def _follow_tick(self, gp: QPoint | None = None):
        """鼠标跟随：以**可见包围盒**为中心归一化，近场 300px 内才响应。

        原版就是这么算的（Stage 矩形中心 + 近场半径 max(300, 半宽/半高)），
        离开近场立刻清零并停更 —— 鼠标跑到别的窗口上，桌宠要回到正面。
        """
        if not self._track_on or self._dragging or not self.isVisible():
            return
        gp = gp or QCursor.pos()
        local = self.mapFromGlobal(gp)
        # 归一化基准照搬原版：用 Stage 矩形（原生版里 Stage == 窗口）而不是可见包围盒。
        # 原版 hw = 舞台半宽、hh = 舞台半高，指针到舞台边缘 dx=±1，和渲染器坐标系一致。
        vx, vy, vw, vh = 0, 0, self.width(), self.height()
        nr_x = max(300, vw // 2)
        nr_y = max(300, vh // 2)
        near = (vx - nr_x <= local.x() <= vx + vw + nr_x and
                vy - nr_y <= local.y() <= vy + vh + nr_y)
        st = self._track_smooth
        if not near:
            if st["near"]:
                st.update({"near": False, "x": 0.0, "y": 0.0, "t": 0.0,
                           "sent": (None, None)})
                self._pose["track_dx"] = 0.0
                self._pose["track_dy"] = 0.0
                self._push_track()
            return
        st["near"] = True
        hw = max(1.0, vw / 2.0)
        hh = max(1.0, vh / 2.0)
        dx = max(-1.0, min(1.0, (local.x() - (vx + hw)) / hw))
        dy = max(-1.0, min(1.0, (local.y() - (vy + hh)) / hh))
        now = time.monotonic()
        last = st["t"] or (now - 0.02)
        k = max(0.12, min(0.90, 1.0 - math.exp(-max(0.001, now - last) / 0.055)))
        st["t"] = now
        st["x"] += (dx - st["x"]) * k
        st["y"] += (dy - st["y"]) * k
        if now - st["sent_t"] < 0.033:
            return          # 33ms 节流，真正的平滑交给渲染器逐帧做
        px, py = st["sent"]
        if px is not None and abs(st["x"] - px) < 0.006 and abs(st["y"] - py) < 0.006:
            return
        st["sent"] = (st["x"], st["y"])
        st["sent_t"] = now
        self._pose["track_dx"], self._pose["track_dy"] = st["x"], st["y"]
        self._push_track()

    # ---- 拖拽惯性：逐值照搬原版 renderer.html 的 _sway ----
    # 用户要的"惯性"不是拖动滞后，而是**手一拽、身体/头发/裙摆还甩两下**：
    # 窗口位移 → 速度 EMA → 每通道一套二阶弹簧（K/C 越小越软）→ 叠加到参数上。
    def _sway_reset_feed(self):
        """按下/换模型时清掉喂位置的时间基准，避免第一帧 dt 过大把速度打满。"""
        s = self._sway
        s["t"] = 0.0
        s["tx"], s["ty"] = float(self.x()), float(self.y())
        s["vx"] = s["vy"] = 0.0
        s["fed"] = False

    def _sway_init(self):
        """解析通道（原版 `_swayInit`）：只认真实存在的参数，幅度按"默认值到最近边界"收敛。"""
        s = self._sway
        self._sway_clear_post()
        ch, defs = [], {}
        try:
            items = self.renderer.param_table().get("items") or []
        except Exception:
            items = []
        for tag, pat, axis, k, damp, vmax, soft in SWAY_DEFS:
            hits = [it for it in items if re.search(pat, str(it.get("id") or ""),
                                                    re.IGNORECASE)]
            if tag in ("hair", "cloth"):
                hits = hits[:8]          # 别一次改几十个参数
            for it in hits:
                pid = str(it.get("id") or "")
                d0 = float(it.get("def") or 0.0)
                lo = abs(d0 - float(it.get("min") or 0.0))
                hi = abs(float(it.get("max") or 0.0) - d0)
                cap = min(vmax, min(lo, hi) * 0.82)   # 留 18% 余量，永远碰不到边界
                if not (cap > vmax * 0.1):
                    # 单向/量程极窄的参数（如 0..1 开关）：写进去只会被夹，别算通道
                    continue
                ch.append({"tag": tag, "param": pid, "axis": axis, "K": k, "C": damp,
                           "max": cap, "x": 0.0, "v": 0.0, "tv": 0.0})
                defs[pid] = d0
        s.update({"ch": ch, "defs": defs, "applied": {}, "init": bool(ch)})
        self._sway_reset_feed()
        if ch:
            self.log("[sway] 通道=%d 参数=%s" % (
                len(ch), ",".join(c["tag"] + ":" + c["param"] for c in ch)))

    def _sway_feed(self, x, y):
        """拖拽位置 → 速度（EMA，原版 `_swayFeed`）。喂入即代表"这一帧有人拖"。"""
        s = self._sway
        now = time.monotonic()
        if not s["t"]:
            s["t"], s["tx"], s["ty"] = now, float(x), float(y)
            s["fed"] = True
            return
        dt = now - s["t"]
        dx, dy = float(x) - s["tx"], float(y) - s["ty"]
        s["t"], s["tx"], s["ty"] = now, float(x), float(y)
        s["fed"] = True
        if 0.0005 < dt < 0.25:
            kv = 1.0 - math.exp(-dt / SWAY_TAU_V)
            s["vx"] += (dx / dt - s["vx"]) * kv
            s["vy"] += (dy / dt - s["vy"]) * kv

    def _sway_step(self, h: float):
        """一个物理子步：目标角限速 + 二阶弹簧（速度不在这里动）。"""
        s = self._sway
        maxd = SWAY_SLEW * h
        for c in s["ch"]:
            v = s["vy"] if c["axis"] == "y" else s["vx"]
            tgt = _sway_ratio(v) * c["max"]
            d = tgt - c["tv"]
            if d > maxd:
                tgt = c["tv"] + maxd
            elif d < -maxd:
                tgt = c["tv"] - maxd
            c["tv"] = tgt
            c["v"] += (c["K"] * (tgt - c["x"]) - c["C"] * c["v"]) * h
            c["x"] += c["v"] * h
            if not (math.isfinite(c["x"]) and math.isfinite(c["v"])):
                c["x"] = c["v"] = c["tv"] = 0.0
            lim = c["max"] * 1.8
            c["x"] = max(-lim, min(lim, c["x"]))   # 数值安全边界，不清速度
            if abs(c["x"]) < c["max"] * 0.004 and abs(c["v"]) < 0.05:
                c["x"] = c["v"] = c["tv"] = 0.0

    def _sway_clear_post(self):
        for pid in list(self._sway.get("applied") or {}):
            self.renderer.post_params.pop(pid, None)
        if self._sway.get("applied") is not None:
            self._sway["applied"] = {}

    def _sway_busy(self) -> set:
        """被更高优先级写入者占用的参数：跟随目标 / 说话微动作。sway 必须让路。"""
        r = self.renderer
        busy = set(r.track_values().keys())
        for k in (self._pose.get("gesture") or {}):
            busy.add(r.resolve_param(k) or k)
        return busy

    def _sway_apply(self, out: dict):
        """写「默认值 + 偏移」这个确定量（原版同款）；偏移小到看不见就不写。"""
        s, r = self._sway, self.renderer
        applied = s["applied"]
        # 动作在播：惯性整层让路并撤掉自己写过的覆盖层。post 是逐帧写的，
        # 留着会把动作姿态盖掉（动画与惯性同样写 ParamAngleX/Z、ParamBodyAngleX）。
        if r.motion_hold:
            for pid in list(applied):
                if applied[pid]:
                    r.post_params.pop(pid, None)
                applied[pid] = 0.0
            # 速度一起清零：动作结束那一帧别把积攒的惯性一次性甩回去
            s["vx"] = s["vy"] = 0.0
            s["fed"] = False
            return
        busy = self._sway_busy()
        for pid, y in out.items():
            if pid in busy:
                # 跟随/说话微动作正在写这些参数：让路。不 pop——post_params 里留着
                # 的可能是 gesture 的写入；跟随本身每帧都会重写，不会被这里的残值影响。
                applied[pid] = 0.0
                continue
            prev = applied.get(pid, 0.0)
            if abs(y) < SWAY_WRITE_EPS and abs(prev) < SWAY_WRITE_EPS:
                # 静止：撤掉覆盖层，别每帧写默认值把呼吸/物理抹平
                applied[pid] = 0.0
                r.post_params.pop(pid, None)
                continue
            r.set_post(pid, float(s["defs"].get(pid, 0.0)) + y)
            applied[pid] = y
        for pid in list(applied):
            if pid in out or pid in busy:
                continue
            if applied[pid]:
                applied[pid] = 0.0
                r.post_params.pop(pid, None)

    @guard_slot
    def _sway_tick(self, dt: float):
        s = self._sway
        if not s.get("init") or not s["ch"]:
            return
        real = max(0.0, min(SWAY_DT_MAX, float(dt)))
        if not s["fed"]:
            # 本帧没有新的位置输入 → 速度按 0.10^t 慢衰减（松手后自然收干净）
            decay = 0.10 ** real
            s["vx"] *= decay
            s["vy"] *= decay
            if abs(s["vx"]) < 0.5:
                s["vx"] = 0.0
            if abs(s["vy"]) < 0.5:
                s["vy"] = 0.0
        s["fed"] = False
        h = real / max(1, SWAY_SUBSTEPS)
        for _ in range(SWAY_SUBSTEPS):
            self._sway_step(h)
        out: dict[str, float] = {}
        for c in s["ch"]:
            u = c["x"] / c["max"] if c["max"] else 0.0
            y = c["max"] * _sway_soft(u)
            out[c["param"]] = out.get(c["param"], 0.0) + y
        self._sway_apply(out)

    @guard_slot
    def _slow_tick(self):
        self._follow_tick()
        self._avoid_tick()
        self._sway_tick(0.020)
        self._move_tick()

    def _cursor_speed(self, gp: QPoint) -> float:
        now = time.monotonic()
        a = self._avoid
        last_pos, last_t = a["cursor"], a["cursor_t"]
        if last_pos is None or last_t <= 0:
            speed = 0.0
        else:
            dt = now - last_t
            dist = math.hypot(gp.x() - last_pos[0], gp.y() - last_pos[1])
            speed = (dist / dt) if dt > 1e-3 else 0.0
        a["cursor"], a["cursor_t"] = (gp.x(), gp.y()), now
        return speed

    @guard_slot
    def _avoid_tick(self, gp: QPoint | None = None):
        """像素级避让：鼠标碰到可见像素就让开；离开模型并且回到原位附近才回位。"""
        a = self._avoid
        if not self._avoid_on or not self.isVisible():
            return
        if self._menu_open or self._dragging or self._frozen:
            return
        if a["orig"] is None:
            a["orig"] = (self.x(), self.y())
            a["vis"] = self._visible_rect()
        if time.monotonic() < self._avoid_grace:
            return
        if time.monotonic() < float(a["hold_until"] or 0.0):
            return

        gp = gp or QCursor.pos()
        speed = self._cursor_speed(gp)
        on_pet = self._cursor_in_pet(gp)
        vr = a["vis"] or (0, 0, self.width(), self.height())

        # 已经躲过一次 + 鼠标慢速凑近 → 不再躲，否则永远躲、右键都关不掉
        if on_pet and a["pushing"] and speed < 300:
            return

        ox, oy = a["orig"]
        in_zone = QRect(ox, oy, self.width(), self.height()).contains(gp)
        sx, sy = self.x(), self.y()

        if on_pet:
            if not a["pushing"]:
                a["pushing"] = True
                a["target"] = None
                self._move["active"] = False
                a["burst"] += 1
                if a["burst"] >= 4:      # 连续躲 4 次还想抓 → 暂停 2 秒
                    a["burst"] = 0
                    a["hold_until"] = time.monotonic() + 2.0
            if a["target"] is None or \
                    avoid_dist_sq(sx, sy, vr, (gp.x(), gp.y())) < AVOID_PUSH_MARGIN ** 2:
                scr = self._screen()
                tx, ty, _dx, _dy = avoid_plan(
                    vr, (gp.x(), gp.y()), a["orig"],
                    scr.width(), scr.height(), AVOID_PUSH_MARGIN)
                a["target"] = (tx, ty)
            tx, ty = a["target"]
            if (tx, ty) != (sx, sy):
                self.move(tx, ty)
                self.repaint()
                a["notify_n"] += 1
                if a["notify_n"] >= 10:
                    a["notify_n"] = 0
                    self._sync_norm()
        else:
            if a["pushing"] and not in_zone:
                a["pushing"] = False
                a["target"] = None
                a["burst"] = 0
                if (sx, sy) != a["orig"]:
                    self._animate_move_to(*a["orig"], on_done=self._sync_norm)

    def _animate_move_to(self, tx, ty, on_done=None):
        sx, sy = self.x(), self.y()
        if abs(tx - sx) < 2 and abs(ty - sy) < 2:
            if on_done:
                on_done()
            return
        self._move.update({"active": True, "from": (sx, sy), "to": (tx, ty),
                           "start": time.monotonic(), "on_done": on_done})

    @guard_slot
    def _move_tick(self):
        m = self._move
        if not m["active"] or self._menu_open:
            return
        k = min(1.0, (time.monotonic() - m["start"]) / 0.18)
        ease = 3 * k * k - 2 * k * k * k
        fx, fy = m["from"]
        tx, ty = m["to"]
        self.move(int(round(fx + (tx - fx) * ease)), int(round(fy + (ty - fy) * ease)))
        self.repaint()
        if k >= 1.0:
            m["active"] = False
            cb = m.get("on_done")
            m["on_done"] = None
            if cb:
                cb()

    # ======================= 快捷键落地（由 worker 的钩子调用）=======================
    def cycle_animation(self, step: int) -> str:
        items = self.renderer.motion_list()
        if not items:
            return ""
        self._anim_cursor = (self._anim_cursor + (1 if step > 0 else -1)) % len(items)
        m = items[self._anim_cursor]
        self.renderer.play_motion(m["label"], 2, False)
        snd = m.get("sound") or ""
        if snd and self.sound_getter() and self.on_motion_sound:
            self.on_motion_sound(snd)
        self._show_toast("动作：%s（%d/%d）" % (m["label"], self._anim_cursor + 1, len(items)), 800)
        return m["label"]

    # ======================= 诊断 =======================
    def interact_info(self) -> dict:
        return {
            "track": self._track_on, "avoid": self._avoid_on,
            "motion": self.renderer.motion_hold,
            "dblclick": self._dblclick_on, "dragging": self._dragging,
            "display_mode": self._display_mode,
            "part_mode": bool(self._part_mode["active"]),
            "hidden_parts": self.hidden_parts_info(),
            "hotspots": [{"n": it["n"], "label": it["label"], "kind": it["kind"],
                          "nx": round(it["nx"], 4), "ny": round(it["ny"], 4)}
                         for it in (self._hotspot["map"] or [])],
            "visible_rect": list(self._visible_rect()),
            "outfits": [{"param": c["param"], "label": c["label"],
                         "state": int(self._outfit_sel.get(c["param"], 0) or 0),
                         "states": [s["name"] for s in c["states"]]}
                        for c in self._outfits],
            "pose": {k: round(v, 3) for k, v in self.renderer.post_params.items()},
            "track_target": {k: round(v, 3) for k, v in self.renderer.track_values().items()},
            "outfit_lock": {k: round(v, 3) for k, v in self.renderer.outfit_lock().items()},
        }

    # ======================= 生命周期 =======================
    def close_pet(self):
        self._timer.stop()
        self._slow.stop()
        if self._menu is not None:
            self._menu.close()
        self.renderer.close()
        self.hide()
        if self.on_closed:
            self.on_closed(self)
        else:
            QApplication.instance().quit()

    def closeEvent(self, ev):
        self._pm_hint.hide()          # 顶层浮窗不随主窗销毁，得自己收
        self._timer.stop()
        self._slow.stop()
        self.renderer.close()
        super().closeEvent(ev)

    def hideEvent(self, ev):
        # 右键「隐藏」/最小化时，模型看不见了，贴在窗口上方的提示条也得一起收掉
        self._pm_hint.hide()
        super().hideEvent(ev)

    def moveEvent(self, ev):
        super().moveEvent(ev)
        # 提示条是独立浮窗，不会跟着窗口自己走：拖动时按记录的相对偏移跟着搬。
        # 这里只搬位置、不重算 alpha 包围盒，拖动时才不会卡。
        if self._part_mode.get("active") and self._pm_hint.isVisible():
            self._sync_pm_hint()

    def _sync_pm_hint(self):
        try:
            off = self._pm_hint_local
            origin = self.mapToGlobal(QPoint(0, 0))
            self._pm_hint.move(origin.x() + int(off[0]), origin.y() + int(off[1]))
        except Exception:
            pass
