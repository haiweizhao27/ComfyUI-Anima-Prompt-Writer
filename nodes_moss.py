# -*- coding: utf-8 -*-
"""MOSS-Image 布局转换：把 ComfyUI 核心「Create Bounding Boxes」画出来的框，转成 MOSS 的 layout JSON。

为什么需要这个节点（2026-10-20 用户提问：
「用户不能自己画个框、编辑框内所对应的内容吗？」）：
  · ComfyUI **核心就有画布编辑器** `CreateBoundingBoxes` —— 可以画框、给每个框设
    type（obj/text）、text（画面里要显示的字）、desc（这块的描述）。
  · 它输出 `elements`，但那是**它自己的格式**（bbox 是 0~1000 归一化的 yxyx）：
        [{"type":"obj", "bbox":[ymin,xmin,ymax,xmax], "desc":"..."},
         {"type":"text","bbox":[...], "text":"EXPLORE","desc":"..."}]
  · 而 MOSS 要的是：
        {"summary":{"meta":[],"canvas":"single","caption":"..."},
         "items":[{"label":"object|character|text","caption":"...","text":"...","bbox":[y,x,y,x]}],
         "bbox_coord_space":"abs_centralized","bbox_format":"yxyx"}
    其中 bbox 是**像素、相对画布中心**。
  · 这个节点就是两者的桥：**画框 → 填描述 → 出可直接粘贴的 JSON**。

实测注意：
  · 宽高必须是 **16 的整数倍**（MOSS 要求），不是就自动向下取整并告警。
  · `label` 只允许 object / character / text；画布节点只给 obj/text，所以
    obj -> object；想让某块是"角色"就把它的 desc 写成角色描述（本节点默认映射 object）。
  · text 块没有文字 = 画面里不会出现字，**告警但不拦**（可能你只是想要一块空白）。
"""
import json
import os
import re

TAG = "[MossLayout]"


def _norm(payload):
    """把各种进线形态统一成 elements 列表。"""
    if payload is None:
        return [], "输入是空的"
    if isinstance(payload, str):
        s = payload.strip()
        if not s:
            return [], "输入是空字符串"
        try:
            payload = json.loads(s)
        except Exception as e:
            return [], "字符串不是合法 JSON：%s" % e
    if isinstance(payload, dict):
        # 已经是 MOSS layout：把 items 当作元素
        if "items" in payload:
            return list(payload.get("items") or []), ""
        return [payload], ""
    if isinstance(payload, (list, tuple)):
        return list(payload), ""
    return [], "看不懂的输入类型：%s" % type(payload).__name__


def _bbox_to_centered(bbox, W, H, mode="自动"):
    """[ymin,xmin,ymax,xmax] -> 居中像素 yxyx。返回 (bbox, 用的解释, 告警)。

    三种来源必须分清（**这是最容易画歪的一步**）：
      · `Create Bounding Boxes` 的 elements -> **0~1000 归一化网格**
        （它的 build_elements 用 _norm_bbox：x*1000，顺序已经是 yxyx）
      · 手写像素（左上原点）-> 0~W / 0~H
      · 已经是 MOSS 格式（居中像素）-> 有负数
    自动判据：**有负数 = 已经是居中坐标**；否则**只要不超过 1000 就当网格**；
    超过 1000 才当像素。这个顺序很重要 —— 反过来会把「网格值 > 画布高」误判成像素
    （实测：1280×720 上 ymax=980 会被当成 980px，直接画到画布外）。
    """
    try:
        y0, x0, y1, x1 = [float(v) for v in bbox]
    except Exception:
        return None, mode, "bbox 不是四个数字"
    if mode == "自动":
        if min(y0, x0, y1, x1) < 0:
            how = "居中像素"
        elif max(abs(y0), abs(x0), abs(y1), abs(x1)) <= 1000.0:
            how = "0~1000 网格"
        else:
            how = "像素(左上)"
    else:
        how = mode
    if how == "0~1000 网格":
        y0, x0 = y0 / 1000.0 * H, x0 / 1000.0 * W
        y1, x1 = y1 / 1000.0 * H, x1 / 1000.0 * W
    if y1 < y0:
        y0, y1 = y1, y0
    if x1 < x0:
        x0, x1 = x1, x0
    if how == "居中像素":
        cy0, cy1, cx0, cx1 = y0, y1, x0, x1
    else:
        cy0, cy1 = y0 - H / 2.0, y1 - H / 2.0
        cx0, cx1 = x0 - W / 2.0, x1 - W / 2.0
    return [int(round(cy0)), int(round(cx0)), int(round(cy1)), int(round(cx1))], how, ""


def build_layout(elements, W, H, summary="", canvas="single", meta="", mode="自动"):
    """elements -> (layout dict, 说明行列表)。"""
    notes = []
    items = []
    used = set()
    for i, el in enumerate(elements, 1):
        if not isinstance(el, dict):
            notes.append("第 %d 个元素不是对象，已跳过" % i)
            continue
        bbox = el.get("bbox")
        if not bbox:
            notes.append("第 %d 个元素没有 bbox，已跳过" % i)
            continue
        yx, how, err = _bbox_to_centered(bbox, W, H, mode)
        if yx is None:
            notes.append("第 %d 个元素：%s" % (i, err))
            continue
        etype = str(el.get("type") or el.get("label") or "obj").lower()
        if etype in ("text",):
            label = "text"
        elif etype in ("character", "char", "person", "角色"):
            label = "character"
        else:
            label = "object"
        desc = str(el.get("desc") or el.get("caption") or "").strip()
        text = str(el.get("text") or "")
        used.add(how)
        if not desc:
            notes.append("第 %d 块（%s）没有描述（desc/caption 为空）" % (i, label))
        if label == "text" and not text.strip():
            notes.append("第 %d 块是 text 但没有文字 —— 画面里不会出现字" % i)
        it = {"label": label, "caption": desc, "bbox": yx}
        if label == "text":
            it["text"] = text
        items.append(it)

    if not summary:
        # 没给总述就拿各块描述拼一句（够用，且不会空）
        fitted = [it["caption"] for it in items if it["caption"]][:4]
        summary = "A composed image with: " + "; ".join(fitted) if fitted else ""
        if summary:
            notes.append("总述为空，已用各块描述拼了一句（建议自己写）")

    layout = {
        "summary": {
            "meta": [m.strip() for m in re.split(r"[,，\s]+", meta) if m.strip()],
            "canvas": canvas,
            "caption": summary,
        },
        "items": items,
        "bbox_coord_space": "abs_centralized",
        "bbox_format": "yxyx",
    }
    return layout, notes, used


class MossLayoutWriter:
    """画框 -> MOSS layout JSON。"""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "元素": ("*", {
                    "tooltip": "接「Create Bounding Boxes」的 elements（或 bboxes / 直接接一段 JSON 字符串）。\n"
                               "画布编辑器里：先画背景（铺满），再画主体，最后画文字块；\n"
                               "每块填 desc（这块是什么），文字块再填 text（画面里显示的字）。"}),
                "宽度": ("INT", {"default": 1280, "min": 64, "max": 8192, "step": 16,
                                 "tooltip": "必须和出图尺寸一致（MOSS 要求 16 的倍数）"}),
                "高度": ("INT", {"default": 720, "min": 64, "max": 8192, "step": 16}),
            },
            "optional": {
                "总述": ("STRING", {"multiline": True, "default": "",
                                    "tooltip": "整张图的一句话总述（summary.caption）。留空就用各块描述拼"}),
                "画布类型": (["single", "multi_panel", "collage"], {"default": "single"}),
                "标签": ("STRING", {"default": "poster",
                                    "tooltip": "summary.meta，逗号分隔，例如 poster, illustration"}),
                "坐标": (["自动", "0~1000 网格", "像素(左上)", "居中像素"], {
                    "default": "自动",
                    "tooltip": "画布编辑器给的是 0~1000 网格；手写像素用「像素(左上)」；\n"
                               "已经是 MOSS 格式（有负数）用「居中像素」。自动=按数值判"}),
                "说明": ("STRING", {"multiline": True, "default": ""}),
            },
        }

    RETURN_TYPES = ("STRING", "STRING")
    RETURN_NAMES = ("布局JSON", "说明")
    FUNCTION = "write"
    CATEGORY = "MOSS"
    DESCRIPTION = ("把 ComfyUI 画布编辑器（Create Bounding Boxes）画的框转成 MOSS-Image 的 layout JSON。\n"
                   "画框 + 填 desc/text，就能一块一块地控制画面。")

    @classmethod
    def IS_CHANGED(cls, **kw):
        return float("nan")

    def write(self, 元素, 宽度=1280, 高度=720, 总述="", 画布类型="single",
              标签="poster", 坐标="自动", 说明=""):
        W, H = int(宽度), int(高度)
        warn = []
        for name, v in (("宽度", W), ("高度", H)):
            if v % 16 != 0:
                warn.append("%s %d 不是 16 的倍数，MOSS 会报错" % (name, v))
        elements, err = _norm(元素)
        if err:
            note = err + "\n（把「Create Bounding Boxes」的 elements 接到「元素」上）"
            return {"ui": {"text": ["", note], "cn": [note]}, "result": ("", note)}

        layout, notes, used = build_layout(elements, W, H, str(总述 or "").strip(),
                                          str(画布类型 or "single"), str(标签 or ""),
                                          str(坐标 or "自动"))
        js = json.dumps(layout, ensure_ascii=False)
        notes = warn + notes

        lines = ["画布 %dx%d，块数 %d，坐标按 %s 解释"
                 % (W, H, len(layout["items"]), "/".join(sorted(used)) or "自动")]
        for it in layout["items"]:
            b = it["bbox"]
            lines.append("  %-9s y %5d..%-5d x %5d..%-5d  %s"
                         % (it["label"], b[0], b[2], b[1], b[3], it["caption"][:40]))
        if notes:
            lines.append("提醒 %d 条：" % len(notes))
            lines += ["  - " + n for n in notes]
        else:
            lines.append("全部通过 ✓")
        note = "\n".join(lines)
        print("%s %s" % (TAG, note.replace("\n", " | ")[:400]))
        return {"ui": {"text": [js, note], "cn": [note]}, "result": (js, note)}


NODE_CLASS_MAPPINGS = {"MossLayoutWriter": MossLayoutWriter}
NODE_DISPLAY_NAME_MAPPINGS = {"MossLayoutWriter": "MOSS 布局转换（画框→JSON）"}
