# -*- coding: utf-8 -*-
"""zoom_fixedwin_test.py —— 滚轮缩放两种做法的轻量 A/B 测试窗（不依赖 Live2D）

两种模式（空格切换）
  smooth  —— 推荐方案：**动画期间窗口矩形完全不动**，只改内容的缩放与位移。
             窗口尺寸只在"手势开始 / 滚轮把目标顶到更大"时定成
             max(起点 scale, 目标 scale) 的内容包围盒，动画期间一个像素都不改；
             每帧按当前 scale 直接矢量绘制（等价于 GL 里按目标像素投影，
             不存在"先渲染大图再缩回来"的重采样），锚点可以精确贴住光标。
  classic —— 复刻桌宠现在的通路：每帧 setGeometry 改窗口位置+尺寸，
             内容只在像素差 ≥3px 时重画一次，其余帧把旧画面拉伸铺满（就是抖的来源）。

操作
  滚轮        缩放（以鼠标为锚点，一格 ±0.06，指数逼近，参数与插件一致）
  左键拖动    移动窗口
  空格        切 smooth / classic
  Esc         退出
  --self-check 不开窗跑完整一次手势，打印两种模式的几何指标

运行
  F:\\anaconda3\\python.exe E:\\appdata\\AgentCluster\\plugins\\desktop_pet_lite\\tools\\zoom_fixedwin_test.py
"""
from __future__ import annotations

import math
import sys
import time

from PyQt5.QtCore import QPoint, QPointF, QRectF, Qt, QTimer
from PyQt5.QtGui import (QBrush, QColor, QFont, QImage, QPainter, QPen,
                         QPolygonF, QRadialGradient)
from PyQt5.QtWidgets import QApplication, QWidget

CONTENT = 200.0                  # "小图形"的逻辑尺寸，画在 200×200 里
MIN_SCALE, MAX_SCALE = 0.45, 1.8
INIT_SCALE = 1.0
ZOOM_STEP = 0.06                 # 每格滚轮
ZOOM_TAU = 0.05                  # 指数逼近时间常数（与插件同值）
ZOOM_REBUILD_PX = 3              # classic 模式：像素差 ≥3px 才重画内容
KEEP_VISIBLE = 60                # 允许窗口略微出屏，但至少留这么多能抓回来


def _draw_emblem(p: QPainter, size: float) -> None:
    """小图形：渐变圆底 + 1px 同心环 + 8 条辐条 + 五角星。
    细线多、对比强，任何亚像素错位都看得出来。"""
    cx = cy = size / 2.0
    r = size * 0.46

    g = QRadialGradient(cx, cy - r * 0.3, r * 1.25)
    g.setColorAt(0.00, QColor(255, 255, 255, 255))
    g.setColorAt(0.40, QColor(120, 190, 255, 255))
    g.setColorAt(1.00, QColor(18, 36, 84, 255))
    p.setBrush(QBrush(g))
    p.setPen(Qt.NoPen)
    p.drawEllipse(QPointF(cx, cy), r, r)

    p.setBrush(Qt.NoBrush)
    w1 = max(1.0, size * 0.005)
    for k in (0.60, 0.72, 0.84, 1.0):
        p.setPen(QPen(QColor(255, 255, 255, 240), w1))
        p.drawEllipse(QPointF(cx, cy), r * k, r * k)

    p.setPen(QPen(QColor(255, 255, 255, 230), w1))
    for i in range(8):
        a = math.radians(i * 45.0 + 22.5)
        p.drawLine(QPointF(cx + math.cos(a) * r * 0.18, cy + math.sin(a) * r * 0.18),
                   QPointF(cx + math.cos(a) * r * 0.95, cy + math.sin(a) * r * 0.95))

    star = QPolygonF()
    for i in range(10):
        a = math.radians(-90 + i * 36)
        rr = r * (0.34 if i % 2 == 0 else 0.16)
        star.append(QPointF(cx + math.cos(a) * rr, cy + math.sin(a) * rr))
    p.setBrush(QBrush(QColor(255, 214, 92, 255)))
    p.setPen(QPen(QColor(90, 40, 0, 255), w1))
    p.drawPolygon(star)

    p.setPen(QPen(QColor(255, 255, 255, 120), w1))
    p.drawRect(QRectF(cx - r * 0.12, cy - r * 0.12, r * 0.24, r * 0.24))


class ZoomTest(QWidget):
    def __init__(self, mode: str = "smooth"):
        super().__init__(None, Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint |
                         Qt.NoDropShadowWindowHint | Qt.Tool)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_NoSystemBackground, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setAutoFillBackground(False)
        self.setWindowTitle("缩放几何测试")

        self.mode = "classic" if mode == "classic" else "smooth"
        self.scale = INIT_SCALE
        self.target = None               # 缩放目标
        self.anchor = None               # 手势起点（全局坐标）
        self.c0 = QPointF(CONTENT / 2.0, CONTENT / 2.0)   # 锚点对应的内容坐标
        self.origin = QPointF(0.0, 0.0)                   # smooth：内容(0,0) 在窗口内的位置
        self._s0 = INIT_SCALE            # 手势起点 scale
        self._win_scale = INIT_SCALE     # smooth：窗口矩形是按哪个 scale 的包裹定的
        self._px = self.scale             # classic：内容单位 → 像素
        self.img = None                   # classic：已提交的内容图
        self._last = time.perf_counter()
        self.frame_ms = 0.0
        self.dt_ms = 0.0
        self.gesture_frames = 0
        self.drift = 0.0
        self.rect_changes = 0
        self._prev_rect = None
        self._drag = None
        self._place_window()

        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)
        self._timer.start(16)

    # ---------------- 几何 ----------------
    def _win_size(self):
        s = self._win_scale if self.mode == "smooth" else self.scale
        px = max(64, int(round(CONTENT * s)))
        return px, px

    def _place_window(self):
        """初始化/切模式：窗口放到屏幕中心。"""
        w, h = self._win_size()
        scr = QApplication.primaryScreen().availableGeometry()
        self.setGeometry(int(scr.center().x() - w / 2), int(scr.center().y() - h / 2), w, h)
        self._prev_rect = self.geometry()

    def _fix_rect(self):
        """窗口矩形 = `_win_scale` 下的内容包围盒，位置按锚点定。
        只在手势开始或滚轮把目标顶到更大时调用 —— 动画期间不再调用。"""
        s = max(MIN_SCALE, min(MAX_SCALE, self._win_scale))
        w = h = max(64, int(round(CONTENT * s)))
        nx = int(round(self.anchor.x() - self.c0.x() * s))
        ny = int(round(self.anchor.y() - self.c0.y() * s))
        scr = QApplication.primaryScreen().availableGeometry()
        nx = max(scr.left() - w + KEEP_VISIBLE, min(nx, scr.right() - KEEP_VISIBLE))
        ny = max(scr.top() - h + KEEP_VISIBLE, min(ny, scr.bottom() - KEEP_VISIBLE))
        self.setGeometry(nx, ny, w, h)

    def _begin(self, gpos: QPoint):
        """开始一次缩放手势：记下光标位置 → 它是内容上的哪个点。"""
        self.anchor = QPointF(gpos.x(), gpos.y())
        self.gesture_frames = 0
        self.drift = 0.0
        self._s0 = self.scale
        if self.mode == "smooth":
            self.c0 = QPointF((gpos.x() - self.x() - self.origin.x()) / self.scale,
                              (gpos.y() - self.y() - self.origin.y()) / self.scale)
            self._win_scale = self.scale
            self._fix_rect()
        else:
            w, _ = self._win_size()
            self._px = w / CONTENT
            self.c0 = QPointF((gpos.x() - self.x()) / self._px,
                              (gpos.y() - self.y()) / self._px)

    def _advance(self, dt: float):
        if self.target is None:
            return
        gap = self.target - self.scale
        if abs(gap) < 0.005:
            self.scale = self.target
            self.target = None
            self._apply_geometry(final=True)
            return
        k = 1.0 - math.exp(-max(0.0, min(0.05, dt)) / ZOOM_TAU)
        k = min(1.0, max(0.12, k))
        self.scale = max(MIN_SCALE, min(MAX_SCALE, self.scale + gap * k))
        self.gesture_frames += 1
        self._apply_geometry(final=False)

    def _apply_geometry(self, final: bool):
        if self.anchor is None:
            return
        if self.mode == "smooth":
            if final:                       # 手势结束：窗口收到当前尺寸（一次，之后不动）
                self._win_scale = self.scale
                self._fix_rect()
            lax = self.anchor.x() - self.x()
            lay = self.anchor.y() - self.y()
            self.origin = QPointF(lax - self.c0.x() * self.scale,
                                  lay - self.c0.y() * self.scale)
            self.drift = math.hypot(
                self.x() + self.origin.x() + self.c0.x() * self.scale - self.anchor.x(),
                self.y() + self.origin.y() + self.c0.y() * self.scale - self.anchor.y())
            return
        # classic：复刻插件 _scale_to —— 每帧同时改窗口位置和尺寸，整像素取整
        w, h = self._win_size()
        nx = int(round(self.anchor.x() - self.c0.x() * (w / CONTENT)))
        ny = int(round(self.anchor.y() - self.c0.y() * (h / CONTENT)))
        scr = QApplication.primaryScreen().availableGeometry()
        nx = max(scr.left() - w + KEEP_VISIBLE, min(nx, scr.right() - KEEP_VISIBLE))
        ny = max(scr.top() - h + KEEP_VISIBLE, min(ny, scr.bottom() - KEEP_VISIBLE))
        self.setGeometry(nx, ny, w, h)
        self._px = w / CONTENT
        self.drift = math.hypot(self.x() + self.c0.x() * self._px - self.anchor.x(),
                                self.y() + self.c0.y() * self._px - self.anchor.y())

    def _ensure_img(self):
        """classic 模式：按已提交尺寸把内容画进 QImage，尺寸差 ≥3px 才重画。"""
        w, h = self._win_size()
        if self.img is not None and \
                abs(self.img.width() - w) < ZOOM_REBUILD_PX and \
                abs(self.img.height() - h) < ZOOM_REBUILD_PX:
            return
        img = QImage(w, h, QImage.Format_ARGB32_Premultiplied)
        img.fill(0)
        p = QPainter(img)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.scale(w / CONTENT, h / CONTENT)
        _draw_emblem(p, CONTENT)
        p.end()
        self.img = img

    # ---------------- 交互 ----------------
    def wheelEvent(self, ev):
        delta = ev.angleDelta().y()
        if delta == 0:
            return
        if self.target is None:
            self._begin(ev.globalPos())
        base = self.target if self.target is not None else self.scale
        t = max(MIN_SCALE, min(MAX_SCALE, base + (ZOOM_STEP if delta > 0 else -ZOOM_STEP)))
        self.target = None if abs(t - self.scale) < 1e-6 else t
        if self.mode == "smooth" and self.target is not None and self.target > self._win_scale:
            self._win_scale = self.target          # 只有"目标变大"才扩窗，且是一下，不是每帧
            self._fix_rect()
        ev.accept()

    def mousePressEvent(self, ev):
        if ev.button() == Qt.LeftButton:
            self.target = None                     # 拖动即结束手势
            self._drag = ev.globalPos() - self.pos()

    def mouseMoveEvent(self, ev):
        if self._drag is not None and ev.buttons() & Qt.LeftButton:
            self.move(ev.globalPos() - self._drag)

    def mouseReleaseEvent(self, ev):
        self._drag = None

    def keyPressEvent(self, ev):
        if ev.key() == Qt.Key_Escape:
            QApplication.quit()
        elif ev.key() == Qt.Key_Space:
            self.toggle_mode()

    def toggle_mode(self):
        self.mode = "classic" if self.mode == "smooth" else "smooth"
        self.target = None
        self.anchor = None
        self.img = None
        self.scale = max(MIN_SCALE, min(MAX_SCALE, self.scale))
        self._win_scale = self.scale
        self.origin = QPointF(0.0, 0.0)
        self._place_window()

    # ---------------- 渲染 ----------------
    def _tick(self):
        now = time.perf_counter()
        dt = now - self._last
        self._last = now
        self.dt_ms = dt * 1000.0
        t0 = time.perf_counter()
        self._advance(dt)
        if self.mode == "classic":
            self._ensure_img()
        geo = self.geometry()
        if self._prev_rect is not None and geo != self._prev_rect:
            self.rect_changes += 1
        self._prev_rect = geo
        self.frame_ms = (time.perf_counter() - t0) * 1000.0
        self.update()

    def paintEvent(self, _ev):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing, True)
        p.setRenderHint(QPainter.SmoothPixmapTransform, True)
        if self.mode == "smooth":
            p.save()
            p.translate(self.origin)
            p.scale(self.scale, self.scale)
            _draw_emblem(p, CONTENT)
            p.restore()
        else:
            if self.img is not None:
                p.drawImage(self.rect(), self.img)    # 尺寸不一致就拉伸
        self._paint_hud(p)
        self._paint_anchor(p)

    def _paint_anchor(self, p: QPainter):
        if self.anchor is None:
            return
        ax = self.anchor.x() - self.x()
        ay = self.anchor.y() - self.y()
        if not (0 <= ax < self.width() and 0 <= ay < self.height()):
            return
        p.setPen(QPen(QColor(255, 0, 140, 255), 1.0))
        p.setBrush(Qt.NoBrush)
        p.drawLine(QPointF(ax - 9, ay), QPointF(ax + 9, ay))
        p.drawLine(QPointF(ax, ay - 9), QPointF(ax, ay + 9))
        p.drawEllipse(QPointF(ax, ay), 3, 3)

    def _paint_hud(self, p: QPainter):
        lines = [
            "%s  |  scale %.3f  |  %d×%d @ (%d,%d)" % (
                "smooth  窗口不动" if self.mode == "smooth" else "classic 每帧改窗",
                self.scale, self.width(), self.height(), self.x(), self.y()),
            "窗口矩形改变 %d 次  |  tick %.1fms / 周期 %.1fms" % (
                self.rect_changes, self.frame_ms, self.dt_ms),
            "锚点漂移 %.2fpx  |  手势帧 %d" % (self.drift, self.gesture_frames),
            "滚轮缩放 · 拖动移动 · 空格切换 · Esc 退出",
        ]
        p.save()
        font = QFont("Microsoft YaHei")
        font.setPixelSize(12)
        p.setFont(font)
        fm = p.fontMetrics()
        w = max(fm.horizontalAdvance(t) for t in lines) + 16
        h = fm.height() * len(lines) + 12
        p.setPen(Qt.NoPen)
        p.setBrush(QBrush(QColor(16, 20, 30, 210)))
        p.drawRoundedRect(QRectF(6, 6, w, h), 6, 6)
        p.setPen(QColor(190, 220, 255, 255))
        for i, t in enumerate(lines):
            p.drawText(QPointF(14, 6 + 6 + fm.ascent() + i * fm.height()), t)
        p.restore()


def self_check() -> int:
    app = QApplication([sys.argv[0]])
    for mode in ("smooth", "classic"):
        w = ZoomTest(mode)
        w.show() if False else None
        # 光标落在图形偏右上（内容坐标约 0.7 / 0.35），最容易暴露亚像素漂移
        w.scale = INIT_SCALE
        w._win_scale = INIT_SCALE
        w._place_window()
        w._begin(QPoint(w.x() + int(CONTENT * 0.70), w.y() + int(CONTENT * 0.35)))
        w.target = INIT_SCALE + ZOOM_STEP * 6
        if mode == "smooth" and w.target > w._win_scale:
            w._win_scale = w.target
            w._fix_rect()
        frames, rects, drift, js = 0, set(), 0.0, 0.0
        t0 = time.perf_counter()
        while w.target is not None and frames < 300:
            t1 = time.perf_counter()
            w._advance(1.0 / 60.0)
            if mode == "classic":
                w._ensure_img()
            js += (time.perf_counter() - t1) * 1000
            rects.add(w.geometry().getRect())
            drift = max(drift, w.drift)
            frames += 1
        print("%-8s frames=%3d | 窗口矩形不同取值=%3d | 最大锚点漂移=%.3fpx | "
              "几何迭代均耗时=%.3fms | 终点 scale=%.3f" % (
                  mode, frames, len(rects), drift, js / max(1, frames), w.scale))
        # 离屏渲染一次，确认绘制通路没异常（不开窗、不上屏）
        shot = QImage(w.size(), QImage.Format_ARGB32_Premultiplied)
        shot.fill(0)
        w.render(shot)
        conv = shot.convertToFormat(QImage.Format_RGBA8888)
        ptr = conv.constBits()
        ptr.setsize(conv.byteCount())
        alphas = bytes(ptr)[3::4]
        print("         离屏绘制 OK：%d×%d，非全透明像素 %d 个" % (
            shot.width(), shot.height(), sum(1 for a in alphas if a > 0)))
        w.close()
    return 0


if __name__ == "__main__":
    if "--self-check" in sys.argv:
        sys.exit(self_check())
    app = QApplication(sys.argv[:1])
    w = ZoomTest("smooth")
    w.show()
    w.raise_()
    sys.exit(app.exec_())
