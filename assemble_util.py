# -*- coding: utf-8 -*-
"""组装公共件（V1.2.5 结构优化第一步）

背景：nodes_v2.py 里 _write_impl 有 2229 行，_whole 被拼了 23 次，
      画风强度只在树路径实现过一次，程序拼装路径各自又写一份。
做法：把"反复写三遍"的三件事抽成纯函数，两条流水线都调用它。

约束（用户 2026-11-27）：只做结构优化，不改变任何可见行为。
"""

# 画风强度 -> 保留几个画风词
STRENGTH_CAP = {"弱": 3, "中": 6, "自动": 6}   # 强 = 不限


def apply_strength(styles, strength, cap=None):
    """按「画风强度」截断画风词。返回 (kept, dropped_count)。

    弱=3 / 中=6 / 自动=6 / 强=全部（None 或未知值也按不限处理）
    """
    if cap is None:
        cap = STRENGTH_CAP.get(str(strength or "自动").strip(), None)
    if cap is None or cap <= 0:
        return list(styles), 0
    kept = list(styles)[:cap]
    return kept, max(0, len(styles) - len(kept))


# 观察词：这些词属于"画风证据"，不该散落在角色/衣着/环境块里
STYLE_MARKERS = (
    "lineart", "line art", "lineless", "outline", "contour",
    "shading", "highlight", "specular", "matte",
    "light direction", "contrast", "saturation", "palette",
    "flat color", "cel ", "cel-", "gradient", "grain", "texture",
    "chiaroscuro", "halftone", "impasto", "painterly", "rendered",
    "monochrome", "grayscale", "greyscale",
)


def is_style_word(word):
    w = str(word or "").lower()
    return any(k in w for k in STYLE_MARKERS)


def route_style_tokens(blocks, style_key="画风"):
    """把散落在其它块里的画风证据词搬进画风块。

    blocks: {块名: [词, ...]}（原地修改）
    返回搬过去的词列表（按搬运顺序，已去重）。
    """
    moved = []
    if not isinstance(blocks, dict):
        return moved
    for key in list(blocks.keys()):
        if key == style_key:
            continue
        keep = []
        for w in blocks.get(key) or []:
            if is_style_word(w):
                moved.append(w)
            else:
                keep.append(w)
        blocks[key] = keep
    if moved:
        cur = list(blocks.get(style_key) or [])
        seen = {str(x).lower() for x in cur}
        for w in moved:
            if str(w).lower() not in seen:
                cur.append(w)
                seen.add(str(w).lower())
        blocks[style_key] = cur
    return moved


def dedupe(seq):
    """保序去重（大小写不敏感）。"""
    seen, out = set(), []
    for x in seq:
        k = str(x).strip().lower()
        if k and k not in seen:
            seen.add(k)
            out.append(x)
    return out


if __name__ == "__main__":
    import sys
    sys.stdout.reconfigure(encoding="utf-8")
    demo = {"角色": ["blonde hair", "lineart thin"], "环境": ["dark background"],
            "画风": ["shading soft gradient"]}
    moved = route_style_tokens(demo)
    print("搬走:", moved)
    print("结果:", demo)
    for s in ("弱", "中", "强", "自动"):
        kept, drop = apply_strength(demo["画风"] * 4, s)
        print(s, "->", len(kept), "个（砍掉", drop, "）")

# 媒介/笔触词 -> 画风块
MEDIUM_MARKERS = (
    "airbrush", "airbrushed", "watercolour", "watercolor", "pencil", "graphite",
    "gouache", "impasto", "oil paint", "ink wash", "cel ", "cel-", "flat fill",
    "hatching", "painterly", "digital painting", "lineart", "brushwork",
    # 外观证据（不猜媒材名，只看得到就写）
    "matte", "satin finish", "glossy surface", "opaque", "transparent wash",
    "visible strokes", "smooth blending", "paper texture", "canvas weave",
    "no visible texture", "flat blocks",
)

# 手势/眼部状态词 -> 动作块
GESTURE_MARKERS = (
    "eye open", "eyes open", "one eye closed", "wink", "squint", "half-closed",
    "hand holding", "holding object", "holding a ", "arms behind", "hand up",
    "raised hand", "pointing", "fist", "open palm", "fingers", "gesture",
)


def route_by_kind(blocks, style_key="画风", action_key="动作"):
    """媒介词搬 ⑤，手势/眼部状态搬 ③。返回 (媒介数, 手势数)。"""
    med, ges = 0, 0
    for key in list(blocks.keys()):
        if key in (style_key, action_key):
            continue
        keep = []
        for w in blocks.get(key) or []:
            lw = str(w).lower()
            if any(k in lw for k in MEDIUM_MARKERS):
                blocks.setdefault(style_key, []).append(w)
                med += 1
            elif any(k in lw for k in GESTURE_MARKERS):
                blocks.setdefault(action_key, []).append(w)
                ges += 1
            else:
                keep.append(w)
        blocks[key] = keep
    for k in (style_key, action_key):
        if k in blocks:
            blocks[k] = dedupe(blocks[k])
    return med, ges
