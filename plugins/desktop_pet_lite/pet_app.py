# -*- coding: utf-8 -*-
"""pet_app.py —— 桌宠轻量运行器（单模型）

用法：
  python pet_app.py                          # 默认符玄，居中，1.0 倍
  python pet_app.py --model <model3.json> --scale 0.6 --x 0.85 --y 0.7
  python pet_app.py --self-test              # 不开窗，渲染 60 帧后打印指标

关闭：模型身上右键 → 关闭。
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(PLUGIN_DIR))

os.environ.setdefault("QT_ENABLE_HIGHDPI_SCALING", "0")
os.environ.setdefault("QT_AUTO_SCREEN_SCALE_FACTOR", "0")
os.environ.setdefault("QT_OPENGL", "desktop")

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import QApplication

import pet_render


def default_model() -> str:
    p = PLUGIN_DIR / "assets" / "符玄" / "符玄.model3.json"
    return str(p)


def open_log():
    path = PLUGIN_DIR / "_pet_lite.log"
    try:
        if path.exists() and path.stat().st_size > 4 * 1024 * 1024:
            path.replace(path.with_suffix(".log.old"))
    except Exception:
        pass
    f = open(path, "a", encoding="utf-8", buffering=1)

    def log(*a):
        line = " ".join(str(x) for x in a)
        f.write("[%s] %s\n" % (time.strftime("%H:%M:%S"), line))
        print(line, flush=True)
    return log


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="")
    ap.add_argument("--scale", type=float, default=1.0)
    ap.add_argument("--x", type=float, default=0.5)
    ap.add_argument("--y", type=float, default=0.5)
    ap.add_argument("--fps", type=int, default=60)
    ap.add_argument("--self-test", action="store_true")
    ap.add_argument("--frames", type=int, default=60)
    args = ap.parse_args(argv)

    log = open_log()
    model = args.model or default_model()
    if not os.path.isfile(model):
        log("model not found:", model)
        return 2

    from PyQt5.QtGui import QSurfaceFormat
    QSurfaceFormat.setDefaultFormat(pet_render.surface_format())
    QApplication.setAttribute(Qt.AA_DisableHighDpiScaling, True)
    app = QApplication([sys.argv[0]])
    app.setQuitOnLastWindowClosed(False)

    if args.self_test:
        return self_test(model, args, log)

    from pet_window import PetWindow
    pet = PetWindow(model, x=args.x, y=args.y, scale=args.scale,
                    fps=args.fps, log=log)
    log("vram:", pet.renderer.vram)
    pet.show()
    pet.raise_()
    log("shown", pet.geometry().getRect(), "fps_target", args.fps)
    code = app.exec_()
    log("exit", code)
    return code


def self_test(model: str, args, log) -> int:
    import psutil
    proc = psutil.Process()
    t0 = time.perf_counter()
    r = pet_render.ModelRenderer(model, int(700 * args.scale), int(800 * args.scale))
    load_ms = (time.perf_counter() - t0) * 1000

    n = max(5, args.frames)
    step_times = []
    for _ in range(n):
        t = time.perf_counter()
        r.step(1.0 / 60.0)
        step_times.append((time.perf_counter() - t) * 1000)

    img = r.image
    alpha_counts = {"zero": 0, "opaque": 0, "partial": 0}
    w, h = img.width(), img.height()
    from PyQt5.QtGui import QImage
    conv = img.convertToFormat(QImage.Format_RGBA8888)
    ptr = conv.constBits()
    ptr.setsize(conv.byteCount())
    data = bytes(ptr)
    alphas = data[3::4]
    for a in alphas[::7]:
        if a == 0:
            alpha_counts["zero"] += 1
        elif a == 255:
            alpha_counts["opaque"] += 1
        else:
            alpha_counts["partial"] += 1

    avg = sum(step_times) / len(step_times)
    p95 = sorted(step_times)[int(len(step_times) * 0.95) - 1]
    log("SELFTEST load %.0fms  frame avg %.2fms p95 %.2fms  est %.0ffps" %
        (load_ms, avg, p95, 1000.0 / max(0.001, avg)))
    log("SELFTEST alpha", alpha_counts, "fmt", int(img.format()))
    log("SELFTEST rss %.0fMB private %.0fMB vram_est %.0fMB" %
        (proc.memory_info().rss / 1048576,
         proc.memory_info().private / 1048576,
         r.vram.get("mb", 0)))
    log("SELFTEST model params %d parts %d motions %d expr %d" % (
        len(r.model.GetParamIds()), len(r.part_list()),
        len(r.motion_list()), len(r.expression_list())))
    r.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
