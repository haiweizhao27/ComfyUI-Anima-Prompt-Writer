# -*- coding: utf-8 -*-
"""视觉效果五段组装（V1.2.1 → 若验收通过升 1.2.2）

思路（用户 2026-11-27 定调）：
    目标不是"画风名词正确"，而是"这段提示词能产出相同的视觉效果"。
    所以 ⑤ 按固定五段 + 一个媒介锚输出，每段只写看得见的结果。

顺序：medium 媒介锚 → surface 表面 → light 光 → edge 边缘 → color 色 → mood 氛围
输入：VL 的观察词（字符串）+ 程序测量 dict
输出：有序 tag 短语列表
"""

import re

# 只留一个媒介锚，按优先级取第一个命中
_MEDIUM_ORDER = [
    ("airbrushed", "airbrushed illustration"),
    ("airbrush", "airbrushed illustration"),
    ("cel", "cel shading"),
    ("flat color", "flat color fill"),
    ("painterly", "painterly rendering"),
    ("impasto", "impasto brushwork"),
    ("watercolor", "watercolor medium"),
    ("watercolour", "watercolor medium"),
    ("pencil", "pencil drawing"),
    ("graphite", "graphite drawing"),
    ("pixel", "pixel art"),
    ("3d", "3D render"),
    ("photo", "photograph"),
]

_GLOSSY = ("mirrored", "specular", "glossy", "gloss")
_MATTE = ("matte", "diffuse highlight")
_SOFT = ("soft", "diffused", "gentle")
_HARD = ("hard", "crisp", "sharp shadow")


def _first_hit(text, words):
    for w in words:
        if w in text:
            return w
    return None


def compose(observed, probe=None):
    """返回按视觉效果排序的短语列表。"""
    t = " ".join(str(observed or "").lower().split())
    p = probe or {}
    out = []

    # ① 媒介锚（只一个）
    for key, phrase in _MEDIUM_ORDER:
        if key in t:
            out.append(phrase)
            break
    else:
        # 没点明媒介，但有可见笔触 -> 补 painterly 锚
        if "visible brushwork" in t or "visible brush stroke" in t:
            out.append("painterly rendering")

    # ② 表面：哑光/半光/镜面 + 笔触 + 承载面
    spec = float(p.get("specular", 0) or 0)
    peak = float(p.get("peak", 0) or 0)
    if any(k in t for k in _GLOSSY) or spec >= 0.05:
        out.append("glossy specular highlights")
    elif any(k in t for k in _MATTE) or (spec < 0.01 and peak < 0.95):
        out.append("matte finish")
    if "visible brush" in t or "brushwork" in t:
        out.append("visible brushwork")
    if "paper texture" in t:
        out.append("paper grain")
    elif "canvas weave" in t:
        out.append("canvas weave")
    elif "no visible substrate" in t or "no visible texture" in t:
        out.append("smooth surface")

    # ③ 光：方向 + 软硬 + 对比
    m = re.search(r"light (?:direction )?(?:from )?(front|left|right|top|upper left|upper right|back)", t)
    if m:
        out.append("light from %s" % m.group(1))
    elif "light from" in t:
        out.append("directional light")
    if any(k in t for k in _HARD):
        out.append("hard light with crisp shadow edges")
    elif any(k in t for k in _SOFT):
        out.append("soft diffused light")
    c = float(p.get("contrast", 0) or 0)
    if c >= 0.5:
        out.append("high contrast lighting")
    elif c and c < 0.35:
        out.append("low contrast lighting")

    # ④ 边缘：线稿
    if "lineart absent" in t or "lineless" in t:
        out.append("no lineart")
    elif "thick" in t and "line" in t:
        out.append("bold thick outlines")
    elif "lineart" in t or "line art" in t:
        out.append("thin ink lineart")

    # ⑤ 色：主色 + 暗部色偏
    pal = str(p.get("palette", ""))
    if pal:
        head = pal.split("|")[0]
        tops = [x.strip() for x in head.split(",") if x.strip()][:3]
        for x in tops:
            name = re.sub(r"\d+\s*%", "", x).strip()
            pct = re.search(r"(\d+)\s*%", x)
            if not name:
                continue
            if pct:
                _v = int(pct.group(1))
                if _v >= 60:
                    out.append("mostly %s" % name)
                elif _v >= 40:
                    out.append("large areas of %s" % name)
                elif _v >= 20:
                    out.append("%s about a quarter" % name)
                elif _v >= 8:
                    out.append("a little %s" % name)
                else:
                    out.append("a touch of %s" % name)
            else:
                out.append("a touch of %s" % name)
    if "cool shadow" in t or "blue shadow" in t:
        out.append("cool color shift in shadows")
    elif "warm shadow" in t:
        out.append("warm color shift in shadows")

    # ⑥ 氛围：可见介质
    for kw, phrase in (("underwater", "underwater atmosphere"),
                       ("bubble", "floating bubbles"),
                       ("mist", "atmospheric haze"),
                       ("fog", "atmospheric haze"),
                       ("glow", "glow bloom"),
                       ("god ray", "volumetric light shafts"),
                       ("caustic", "water caustics")):
        if kw in t:
            out.append(phrase)

    out = resolve(out, p)

    # 纸面媒材（水彩/水粉/铅笔/墨）不会有镜面反光 -> 强制哑光
    try:
        _paper = [w for w in out if w in ("watercolor medium", "pencil drawing",
                                          "graphite drawing", "watercolor on paper")]
        if _paper and "glossy specular highlights" in out:
            out = [("matte paper surface" if w == "glossy specular highlights" else w) for w in out]
    except Exception:
        pass

    # 去重保序
    seen, res = set(), []
    for x in out:
        k = x.lower()
        if k not in seen:
            seen.add(k)
            res.append(x)
    return res




# ── 互斥裁决：同一个维度只能留一个结论，优先级写死，避免"两头乌" ──
_DECIDE = [
    # (冲突组, 保留规则说明)
    ("medium", ["airbrushed illustration", "painterly rendering", "cel shading",
                "flat color fill", "impasto brushwork", "watercolor medium",
                "pencil drawing", "graphite drawing"]),
    ("edge", ["no lineart", "bold thick outlines", "thin ink lineart"]),
    ("gloss", ["glossy specular highlights", "matte finish"]),
]




# ── 作用强弱优先级（1 最强）——冲突时剔弱留强 ──
STRENGTH = {
    "medium": 1, "surface": 2, "edge": 3, "light": 4, "value": 5,
    "color": 6, "atmosphere": 7, "post": 8, "finish": 9, "weak": 10,
}

# 冲突对：(强项关键词, 弱项关键词)
_PAIRS = [
    # 纸面/哑光媒介 vs 镜面反光
    (["watercolor medium", "pencil drawing", "graphite drawing", "paper substrate",
      "matte paper surface", "gouache"],
     ["glossy highlights", "glossy specular highlights", "mirror finish"]),
    # 可见笔触 vs 平涂/平滑喷枪
    (["painterly rendering", "visible brushwork", "impasto brushwork", "uneven pressure"],
     ["flat color fill", "cel shading", "smooth airbrush blending"]),
    # 烟雾氛围 vs 干净背景
    (["smoky wash background", "dust motes", "fog"],
     ["clean background", "clean air"]),
    # 完成度 vs 锐化
    (["semi-finished look", "visible construction marks"],
     ["gentle sharpening", "crisp edges"]),
    # 半写实 vs 动漫比例（弱项）
    (["semi-realistic rendering", "painterly rendering"],
     ["anime proportions"]),
    # 无线稿/溶解边 vs 线稿（用测量裁决，这里给默认：溶解边强）
    (["dissolved edges", "silhouette dissolved into glow"],
     ["thin ink lineart"]),
]


def drop_weaker(out, probe=None):
    """冲突时剔弱留强。返回 (新列表, 删掉的词)。"""
    p = probe or {}
    removed = []
    edge = float(p.get("edge", 0) or 0)
    for strong, weak in _PAIRS:
        has_s = any(w in out for w in strong)
        has_w = [w for w in out if w in weak]
        if not has_s or not has_w:
            continue
        # 线稿这一对：测量 edge 高时线稿反而更强，跳过剔除
        if "thin ink lineart" in has_w and edge >= 0.12:
            continue
        out = [w for w in out if w not in has_w]
        removed.extend(has_w)
    return out, removed


def resolve(out, probe=None):
    """互斥裁决：medium 只留一个；edge 只留一个；gloss 只留一个。

    裁决依据：
      medium：若同时有 airbrushed 与 painterly/impasto → 有可见笔触就留 painterly/impasto
      edge  ：测量 edge 高 → 留线稿；否则留 no lineart
      gloss ：测量 specular 高 → 留 glossy；否则留 matte
    """
    p = probe or {}
    def pick(group):
        return [w for w in out if w in group]

    med = pick(_DECIDE[0][1])
    if len(med) > 1:
        # 有可见笔触 -> 优先 painterly（否则 airbrushed）
        painted = [m for m in med if m in ("painterly rendering", "impasto brushwork")]
        keep = painted[0] if painted else med[0]
        out = [w for w in out if w not in _DECIDE[0][1] or w == keep]
    elif med and "visible brushwork" in out and med[0] == "airbrushed illustration":
        # 既说平滑又说有笔触 -> 归到 painterly
        out = [("painterly rendering" if w == "airbrushed illustration" else w) for w in out]

    edge = pick(_DECIDE[1][1])
    if len(edge) > 1:
        want_line = float(p.get("edge", 0) or 0) >= 0.08
        keep = ("thin ink lineart" if want_line else "no lineart")
        if keep not in edge:
            keep = edge[0]
        out = [w for w in out if w not in _DECIDE[1][1] or w == keep]

    gl = pick(_DECIDE[2][1])
    if len(gl) > 1:
        keep = ("glossy specular highlights"
                if float(p.get("specular", 0) or 0) >= 0.05 else "matte finish")
        if keep not in gl:
            keep = gl[0]
        out = [w for w in out if w not in _DECIDE[2][1] or w == keep]

    out, _rm = drop_weaker(out, p)
    if _rm:
        try:
            print("剔除弱项：%s" % "、".join(_rm[:4]))
        except Exception:
            pass
    return out


if __name__ == "__main__":
    import sys
    sys.stdout.reconfigure(encoding="utf-8")
    demo = ("water texture, thin lineart, soft gradient shading, mirrored specular highlights, "
            "fabric texture, glossy finish, transparent washes, smooth airbrushed blending, "
            "no visible substrate, airbrushed medium, soft directional light, low camera angle, "
            "underwater, bubble")
    probe = {"specular": 0.09, "peak": 0.98, "contrast": 0.42,
             "palette": "cyan-blue 40%, white 30%, blue-purple 20% | secondary: grey 10%"}
    for x in compose(demo, probe):
        print(" -", x)
