# -*- coding: utf-8 -*-
"""pet_hotkeys.py —— 系统级键盘钩子（Ctrl + 方向键）

桌宠窗口是"置顶但不抢焦点"的（WA_ShowWithoutActivating / Tool），普通 QShortcut 与
keyPressEvent 根本收不到按键 —— 只能用 WH_KEYBOARD_LL 钩子。

设计要点（照搬原版语义）：
  * **不吞键**：回调一律 CallNextHookEx，编辑器里 Ctrl+← 照样移动光标；
  * 只在 hit_test() 为真时入队 —— 多模型时同一次按键只落到光标所在的那个模型；
  * 回调里只做 GetAsyncKeyState + 入队，Qt 对象一律留给主线程。
"""
from __future__ import annotations

import ctypes
import os
import threading
import time

# 方向键有两套 vkCode：主键盘 VK_LEFT/UP/RIGHT/DOWN(0x25..0x28) 与小键盘
# VK_NUMPAD4/6/8/2(0x64/0x66/0x68/0x62)。紧凑键盘/笔记本常只给小键盘码。
HOTKEY_VKS = {
    0x25: "left", 0x26: "up", 0x27: "right", 0x28: "down",
    0x64: "left", 0x68: "up", 0x66: "right", 0x62: "down",
}
VK_CONTROL, VK_SHIFT, VK_MENU = 0x11, 0x10, 0x12

# 最近一次观测（钩子线程写、诊断读）：用户说"按了没反应"时能直接看出卡在哪
HK_STAT = {"vk": 0, "name": "", "hit": "", "seq": 0, "ts": ""}


class GlobalHotkeys:
    def __init__(self, hit_test, on_key, log=None):
        self._hit_test = hit_test
        self._on_key = on_key
        self._log = log
        self._proc = None          # 必须留引用：被 GC 掉钩子会直接失效
        self._hook = None
        self._thread = None
        self._running = False

    def _logline(self, msg, level="WARN"):
        try:
            if self._log:
                self._log(level, msg)
        except Exception:
            pass

    def start(self):
        if os.name != "nt" or self._running:
            return False
        self._running = True
        self._thread = threading.Thread(target=self._loop, name="pet-hotkey", daemon=True)
        self._thread.start()
        return True

    def stop(self):
        self._running = False

    def _loop(self):
        from ctypes import wintypes as wt

        user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32
        HOOKPROC = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_int, wt.WPARAM, wt.LPARAM)

        class KBDLLHOOKSTRUCT(ctypes.Structure):
            _fields_ = [("vkCode", wt.DWORD), ("scanCode", wt.DWORD),
                        ("flags", wt.DWORD), ("time", wt.DWORD),
                        ("dwExtraInfo", ctypes.c_size_t)]

        WH_KEYBOARD_LL, HC_ACTION = 13, 0
        WM_KEYDOWN, WM_SYSKEYDOWN = 0x0100, 0x0104
        WKEYUP, WSYSKEYUP = 0x0101, 0x0105

        user32.GetAsyncKeyState.restype = ctypes.c_short
        user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
        user32.CallNextHookEx.restype = ctypes.c_int
        user32.CallNextHookEx.argtypes = [ctypes.c_void_p, ctypes.c_int, wt.WPARAM, wt.LPARAM]
        user32.SetWindowsHookExW.restype = ctypes.c_void_p
        user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, ctypes.c_void_p, wt.DWORD]
        user32.GetMessageW.argtypes = [ctypes.POINTER(wt.MSG), ctypes.c_void_p, wt.UINT, wt.UINT]
        kernel32.GetModuleHandleW.restype = ctypes.c_void_p

        def _down(vk):
            return bool(user32.GetAsyncKeyState(vk) & 0x8000)

        # 钩子自己维护修饰键状态：GetAsyncKeyState 在注入键 / 某些驱动 / IME 抢占时
        # 不可靠，两条路取或 —— 宁多多响应一次，也别让用户按了没反应。
        _mods = {"ctrl": False, "shift": False, "alt": False}
        VK_CTRL_LR = (0x11, 0xA2, 0xA3)
        VK_SHIFT_LR = (0x10, 0xA0, 0xA1)
        VK_MENU_LR = (0x12, 0xA4, 0xA5)
        _dbg = {"ts": 0.0}
        # 按住方向键时系统会连发 WM_KEYDOWN（没有中间的 KEYUP）；这些自动重复
        # 不能算"又按了一次"，否则按住不放会被攒成十几步、跳到目录外面去。
        _pressed = set()

        def _dbgline(text):
            now = time.monotonic()
            if now - _dbg["ts"] < 0.5:
                return
            _dbg["ts"] = now
            self._logline("HOTKEY " + text)

        def _proc(nCode, wParam, lParam):
            try:
                if nCode == HC_ACTION:
                    kb = ctypes.cast(lParam, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
                    vk, wp = int(kb.vkCode), int(wParam)
                    is_down = wp in (WM_KEYDOWN, WM_SYSKEYDOWN)
                    is_up = wp in (WKEYUP, WSYSKEYUP)
                    if is_down or is_up:
                        if vk in VK_CTRL_LR:
                            _mods["ctrl"] = is_down
                        elif vk in VK_SHIFT_LR:
                            _mods["shift"] = is_down
                        elif vk in VK_MENU_LR:
                            _mods["alt"] = is_down
                    name = HOTKEY_VKS.get(vk)
                    repeat = False
                    if name:
                        if is_down:
                            repeat = vk in _pressed      # 自动重复，不是新的一次按下
                            _pressed.add(vk)
                        elif is_up:
                            _pressed.discard(vk)
                    # 必须正好是 Ctrl（左右皆可）；带 Alt/Shift 时当作别人的快捷键
                    if is_down and name and not repeat:
                        ctrl = _down(VK_CONTROL) or _mods["ctrl"]
                        shift = _down(VK_SHIFT) or _mods["shift"]
                        alt = _down(VK_MENU) or _mods["alt"]
                        if ctrl and not alt and not shift:
                            hit, why = self._hit_test()
                            try:
                                HK_STAT.update({"vk": vk, "name": name, "hit": why,
                                                "seq": int(HK_STAT.get("seq") or 0) + 1,
                                                "ts": time.strftime("%H:%M:%S")})
                            except Exception:
                                pass
                            _dbgline("vk=0x%02X name=%s ctrl=%d alt=%d shift=%d hit=%s"
                                     % (vk, name, ctrl, alt, shift, why))
                            if hit:
                                self._on_key(name)
            except Exception:
                pass
            # 永远下发：绝不抢走按键
            return user32.CallNextHookEx(None, nCode, wParam, lParam)

        self._proc = HOOKPROC(_proc)
        try:
            self._hook = user32.SetWindowsHookExW(
                WH_KEYBOARD_LL, self._proc, kernel32.GetModuleHandleW(None), 0)
        except Exception as exc:
            self._logline("快捷键钩子安装异常: %r" % (exc,))
            self._hook = None
        if not self._hook:
            self._logline("快捷键钩子安装失败（SetWindowsHookEx 返回 0）")
            self._running = False
            return
        self._logline("快捷键钩子已安装（Ctrl+↑/↓ 动作，Ctrl+←/→ 换当前模型）", "INFO")

        msg = wt.MSG()
        while self._running:
            try:
                r = int(user32.GetMessageW(ctypes.byref(msg), None, 0, 0))
            except Exception:
                break
            if r <= 0:
                break
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
