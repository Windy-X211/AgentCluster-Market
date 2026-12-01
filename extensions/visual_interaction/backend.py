"""可视化交互拓展 · 后端服务（hybrid 拓展）。

职责边界：本模块只承载「可视化交互」拓展自身的校验逻辑，主程序对话循环不做任何改动。
通过主程序既有的 ``external_tools`` 机制给智能体注入自检工具 ``viz__check``：

- 智能体准备输出交互组件前，先调 ``viz__check`` 把类型 + 数据提交到本模块校验；
- 校验不合法 → 工具返回结构化错误清单（缺什么字段、哪处引用悬空等），由主程序既有
  工具结果回灌闭环把错误反馈给模型，模型在同一轮修正后重新提交；
- 校验通过 → 模型再在回复正文写出对应的 viz 代码块，前端 renderer.js 正常渲染。

另提供 ``POST /api/ext/visual_interaction/check`` 校验接口，供前端/管理页调试。

结构校验规则与前端 ``renderer.js`` 的兜底条件、``system_prompt.md`` 协议保持一致。
"""
from __future__ import annotations

import json
import logging
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

router = APIRouter()

_EXT_ID = "visual_interaction"
_TOOL_PREFIX = "viz__"
_TOOL_NAME = "viz__check"

_logger = logging.getLogger("visual_interaction_ext")

# 已注册的可视化类型（与 manifest.viz_types / renderer.js 注册表一致）
KNOWN_TYPES: tuple[str, ...] = (
    "choice", "fill", "image", "flowchart", "mindmap", "html", "layout",
)


# ==============================================================
# 结构校验（纯函数，自包含；不依赖主程序内部模块）
# ==============================================================
def _is_dict(v: Any) -> bool:
    return isinstance(v, dict)


def _nonempty_str(v: Any) -> bool:
    return isinstance(v, str) and bool(v.strip())


def _validate_mindmap_node(node: Any, path: str) -> list[str]:
    """递归校验思维导图节点：必须是对象、有 label，children 为数组。"""
    errs: list[str] = []
    if not _is_dict(node):
        return [f"{path}: 必须是对象"]
    if not _nonempty_str(node.get("label")):
        errs.append(f"{path} 缺少 label 文本")
    children = node.get("children")
    if children is None:
        return errs
    if not isinstance(children, list):
        errs.append(f"{path}.children 必须是数组")
        return errs
    for i, child in enumerate(children):
        errs.extend(_validate_mindmap_node(child, f"{path}.children[{i}]"))
    return errs


def _validate_block(vtype: str, data: Any, path: str = "$") -> list[str]:
    """校验单个 viz 块的数据，返回错误清单（空 = 合法）。"""
    errs: list[str] = []
    if not _is_dict(data):
        return [f"{path}: 数据必须是 JSON 对象（收到 {type(data).__name__}）"]

    if vtype == "choice":
        options = data.get("options")
        if not isinstance(options, list) or not options:
            errs.append("choice 缺少非空 options 数组")
        else:
            for i, opt in enumerate(options):
                if isinstance(opt, str):
                    if not opt.strip():
                        errs.append(f"choice options[{i}] 文本为空")
                elif _is_dict(opt):
                    if not _nonempty_str(opt.get("label")):
                        errs.append(f"choice options[{i}] 缺少 label 显示文本")
                else:
                    errs.append(f"choice options[{i}] 必须是字符串或 {{label, value}} 对象")

    elif vtype == "fill":
        blanks = data.get("blanks")
        if isinstance(blanks, list):
            if not blanks:
                errs.append("fill 缺少非空 blanks 数组")
            else:
                for i, blank in enumerate(blanks):
                    if isinstance(blank, str):
                        if not blank.strip():
                            errs.append(f"fill blanks[{i}] 标签为空")
                    elif _is_dict(blank):
                        if not _nonempty_str(blank.get("label")):
                            errs.append(f"fill blanks[{i}] 缺少 label")
                    else:
                        errs.append(f"fill blanks[{i}] 必须是字符串或 {{label, ...}} 对象")
        elif data.get("label") is None:
            errs.append("fill 缺少 blanks 数组，或顶层 label 字段")

    elif vtype == "image":
        if not _nonempty_str(data.get("url")):
            errs.append("image 缺少 url 字段（本地路径或 https/data: 地址）")

    elif vtype == "flowchart":
        nodes = data.get("nodes")
        if not isinstance(nodes, list) or not nodes:
            errs.append("flowchart 缺少非空 nodes 数组")
        else:
            ids: set[Any] = set()
            for i, node in enumerate(nodes):
                if not _is_dict(node):
                    errs.append(f"flowchart nodes[{i}] 必须是对象")
                    continue
                nid = node.get("id")
                if not _nonempty_str(nid):
                    errs.append(f"flowchart nodes[{i}] 缺少 id")
                elif nid in ids:
                    errs.append(f"flowchart 节点 id 重复：{nid}")
                else:
                    ids.add(nid)
            edges = data.get("edges")
            if edges is None:
                edges = []
            if not isinstance(edges, list):
                errs.append("flowchart edges 必须是数组")
            else:
                for i, edge in enumerate(edges):
                    if not _is_dict(edge):
                        errs.append(f"flowchart edges[{i}] 必须是对象")
                        continue
                    for key in ("from", "to"):
                        ref = edge.get(key)
                        if ref is None:
                            errs.append(f"flowchart edges[{i}] 缺少 {key}")
                        elif ref not in ids:
                            errs.append(
                                f"flowchart edges[{i}] 的 {key}=\"{ref}\" 未引用存在的节点"
                            )

    elif vtype == "mindmap":
        errs.extend(_validate_mindmap_node(data.get("root"), "root"))

    elif vtype == "html":
        if not _nonempty_str(data.get("html")):
            errs.append("html 缺少 html 字段（HTML 片段字符串）")

    elif vtype == "layout":
        items = data.get("items")
        if not isinstance(items, list) or not items:
            errs.append("layout 缺少非空 items 数组")
        else:
            for i, item in enumerate(items):
                if not _is_dict(item):
                    errs.append(f"layout items[{i}] 必须是对象")
                    continue
                child_type = str(item.get("type", "")).strip()
                if child_type not in KNOWN_TYPES:
                    errs.append(f"layout items[{i}] 未知子类型：{child_type or '(空)'}")
                else:
                    errs.extend(_validate_block(child_type, item.get("data"), f"items[{i}].data"))

    else:
        errs.append(f"未知可视化类型：{vtype or '(空)'}（可选：{', '.join(KNOWN_TYPES)}）")

    return errs


def validate_payload(vtype: str, data: Any) -> list[str]:
    """校验入口：返回错误清单，空列表表示合法。data 可为对象或 JSON 字符串。"""
    vtype = (vtype or "").strip()
    if isinstance(data, str):
        raw = data.strip()
        if not raw:
            return [f"{vtype or '?'}：data 为空"]
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as e:
            return [f"JSON 解析失败：{e.msg}"]
    return _validate_block(vtype, data)


# ==============================================================
# 自检工具（external_tools provider）
# ==============================================================
def _extension_enabled() -> bool:
    try:
        from api.extensions import is_extension_enabled
        return is_extension_enabled(_EXT_ID)
    except Exception:
        return False


_CHECK_SCHEMA = {
    "type": "function",
    "function": {
        "name": _TOOL_NAME,
        "description": (
            "输出可视化组件（choice/fill/image/flowchart/mindmap/html/layout）前，"
            "先调用本工具提交组件类型与数据做结构校验。返回不合法时，按错误清单修正字段后"
            "重新提交；校验通过后再在回复正文写出对应的 viz 代码块。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "type": {
                    "type": "string",
                    "enum": list(KNOWN_TYPES),
                    "description": "可视化类型",
                },
                "data": {
                    "type": "object",
                    "description": "组件数据对象，字段结构遵循可视化协议",
                },
                "raw": {
                    "type": "string",
                    "description": "可选：完整 viz JSON 字符串；与 data 二选一，便于直接粘贴拟输出的 JSON",
                },
            },
            "required": ["type"],
        },
    },
}


def _tools_fn(agent: dict | None) -> list[dict]:
    """拓展启用时才注入自检工具；停用/卸载后智能体拿不到该工具。"""
    if not _extension_enabled():
        return []
    return [dict(_CHECK_SCHEMA)]


def _call_fn(tool_name: str, arguments: dict, agent: dict | None) -> dict:
    """执行 viz__check 自检：返回合法/错误清单。结果回灌给模型据此修正。"""
    if not _extension_enabled():
        return {"ok": False, "valid": False, "error": "可视化交互拓展未启用"}

    vtype = str(arguments.get("type") or "").strip()
    data: Any = arguments.get("data")
    raw = arguments.get("raw")

    # 兼容模型只贴了一段 JSON 字符串的情况（raw 优先于 data）
    if isinstance(raw, str) and raw.strip():
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as e:
            return {
                "ok": False, "valid": False, "type": vtype,
                "errors": [f"JSON 解析失败：{e.msg}"],
                "fix_hint": "修正 JSON 语法（双引号、无注释、无尾逗号）后重新提交。",
            }

    errors = validate_payload(vtype, data)
    if errors:
        return {
            "ok": False,
            "valid": False,
            "type": vtype,
            "errors": errors,
            "fix_hint": (
                "按以上错误清单补齐/修正对应字段后重新调用 viz__check 提交；"
                "若该场景本不需要可视化，直接去掉 viz 代码块、用普通文本回答即可。"
            ),
        }
    return {
        "ok": True,
        "valid": True,
        "type": vtype,
        "message": "校验通过，可按该结构在回复中输出对应的 viz 代码块。",
    }


# ==============================================================
# 校验 API（供前端/管理页调试）
# ==============================================================
class CheckIn(BaseModel):
    type: str = ""
    data: Any = None
    raw: str | None = None


@router.post("/check")
def check(payload: CheckIn):
    """手动校验一段 viz 数据：``{type, data}`` 或 ``{type, raw: "<json 字符串>"}``。"""
    if not _extension_enabled():
        raise HTTPException(503, "可视化交互拓展未启用")
    data: Any = payload.data
    if isinstance(payload.raw, str) and payload.raw.strip():
        try:
            data = json.loads(payload.raw)
        except json.JSONDecodeError as e:
            return {"ok": False, "valid": False, "errors": [f"JSON 解析失败：{e.msg}"]}
    errors = validate_payload(payload.type, data)
    return {"ok": not errors, "valid": not errors, "errors": errors}


# ==============================================================
# on_mount / on_unmount 钩子
# ==============================================================
def on_mount(app: Any) -> None:
    """挂载时注册自检工具 provider；注销由 on_unmount 负责。"""
    from core.external_tools import register_provider
    register_provider(
        provider_id=_EXT_ID,
        tools_fn=_tools_fn,
        call_fn=_call_fn,
        prefix=_TOOL_PREFIX,
        label="可视化交互",
    )
    print("[extensions] visual_interaction 拓展已挂载：viz__check 自检工具 + 校验 API")


def on_unmount() -> None:
    """进程关闭时注销 provider。"""
    try:
        from core.external_tools import unregister_provider
        unregister_provider(_EXT_ID)
    except Exception:
        pass
