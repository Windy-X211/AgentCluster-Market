#!/usr/bin/env python3
"""躺姿 / 坐姿库预览（只发 action.play，不动程序逻辑）

用法：
    python tools/pose_preview.py                 # 列出姿态库
    python tools/pose_preview.py lieKick         # 播这一套
    python tools/pose_preview.py liePropHead 0.6 # 先拉到 0.6 倍再播（躺下会横过来，缩小看得全）
    python tools/pose_preview.py --reset         # 视角复位

协议和 tool.py 一模一样：127.0.0.1:8766 上跑 JSON-lines，一行一个命令。
端口从 _runtime.json 的 tcp_port 取，取不到就用 config.json 的 tcpPort。
"""

from __future__ import annotations

import json
import socket
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def port() -> int:
    rt = _json(ROOT / "_runtime.json", {})
    if isinstance(rt, dict) and rt.get("tcp_port"):
        return int(rt["tcp_port"])
    cfg = _json(ROOT / "config.json", {})
    return int(cfg.get("tcpPort") or 8766)


def call(cmd: str, **payload) -> dict:
    msg = {"id": 1, "cmd": cmd}
    msg.update(payload)
    s = socket.create_connection(("127.0.0.1", port()), timeout=4.0)
    try:
        s.sendall((json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8"))
        buf = b""
        while b"\n" not in buf:
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
        return json.loads(buf.split(b"\n", 1)[0].decode("utf-8", "replace"))
    finally:
        s.close()


def main() -> int:
    args = [a for a in sys.argv[1:] if a]
    if not args or args[0] in ("-l", "--list", "list"):
        r = call("action.list")
        lib = r.get("poseLib") or []
        print("姿态库（%d 套）：" % len(lib))
        for n in lib:
            print("  " + n)
        print("\n用法：python tools/pose_preview.py <名称> [缩放 0.35~2.5]")
        return 0 if r.get("ok") else 1

    if args[0] in ("--reset", "reset"):
        print(json.dumps(call("view.reset"), ensure_ascii=False))
        return 0

    name = args[0]
    if len(args) > 1:
        try:
            z = float(args[1])
        except ValueError:
            print("缩放要给数字，0.35~2.5")
            return 2
        print(json.dumps(call("view.set", zoom=z), ensure_ascii=False))
    r = call("action.play", name=name)
    print(json.dumps(r, ensure_ascii=False))
    if not r.get("ok"):
        print("提示：先启动桌宠（python tool.py launch），且 renderer 要重载过新代码（重启桌宠即可）")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())