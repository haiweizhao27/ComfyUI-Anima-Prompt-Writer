# -*- coding: utf-8 -*-
"""因素表压瘦版：只留真影响观感的类，笔触与边缘加厚（用户点的 3、4）。

砍掉：造型 / 完成度 / 后期(只留 1 个) / 风格(与锚点重复) / 构图(与⑥镜头重复)
加厚：笔触 3~4 词、边缘 2~3 词
色板：自然语言量词，不写百分比
"""

import re


def _qty(pct):
    if pct >= 60:
        return "mostly"
    if pct >= 40:
        return "large areas of"
    if pct >= 20:
        return "%s about a quarter"
    if pct >= 8:
        return "a little"
    return "a touch of"


def build_by_class(vl, probe=None, per_class=2):
    t = " ".join(str(vl or "").lower().split())
    p = probe or {}
    spec = float(p.get("specular", 0) or 0)
    con = float(p.get("contrast", 0) or 0)
    has = lambda *ks: any(k in t for k in ks)
    g = {}

    # 媒介（CLIP 参数内的常用词，不分档）
    med = []
    for k, v in (("watercolor", "watercolor"), ("gouache", "gouache"),
                 ("acrylic", "acrylic"), ("oil paint", "oil painting"),
                 ("pencil", "pencil drawing"),
                 ("ink drawing", "ink drawing"), ("pen and ink", "ink drawing"),
                 ("brush ink", "ink drawing"),
                 ("marker", "marker drawing"), ("pixel", "pixel art"),
                 ("3d", "3D render"), ("photo", "photograph"),
                 ("cel", "cel shading"), ("airbrush", "airbrushed"),
                 ("painterly", "painterly")):
        if k in t:
            med.append(v)
    _brushy = has("brush strokes", "brushwork", "uneven pressure", "tapered", "dry brush")
    if _brushy:
        med = [m for m in med if m != "airbrushed"] or ["painterly"]
    if has("impasto", "thick paint", "thick brushstrokes", "palette knife"):
        med = ["impasto"] + [m for m in med if m != "impasto"]
    g["媒介"] = med[:2] or ["digital painting"]

    # 笔触（重点 1）：手工感 —— VL 没说时用测量兜底（grain 高 = 有笔触/颗粒）
    grain = float(p.get("grain", 0) or 0)
    sharp = float(p.get("sharpness", 0) or 0)
    brushy_meas = False  # 测量无法区分干净图与厚涂（实测 6.4 vs 5.4），只信 VL
    brush = []
    _explicit_air = "airbrush_smooth" in t
    if _explicit_air:
        brush = ["smooth airbrushed blending"]
    elif has("brushwork", "strokes", "brush_strokes_visible") or brushy_meas:
        brush += ["visible brush strokes", "uneven pressure"]
    else:
        brush += ["smooth airbrush blending"]
    if has("taper", "dry brush", "rough"):
        brush += ["tapered stroke ends", "dry brush marks"]
    else:
        brush += ["tapered stroke ends"]
    if has("layer", "transparent", "wash"):
        brush += ["layered translucent passes"]
    g["笔触"] = brush[:4]

    # 边缘（重点 2）：用模型认识的词，不用抽象句
    edge = []
    _brushy2 = has("brush_strokes_visible", "visible strokes", "brushwork", "rough edges")
    if has("no lineart", "lineless"):
        edge += ["no outline"]
    elif _brushy2:
        edge += ["rough sketchy lines", "messy linework", "rough edges"]
    else:
        edge += ["thin clean linework"]
    g["边缘"] = edge[:3]

    # 光（只两条）
    m = re.search(r"light (?:direction )?(?:from )?(front|left|right|top|upper left|upper right|back)", t)
    d = m.group(1) if m else "side"
    _rim = has("rim light", "backlight", "rim glow")
    g["光"] = [("soft light from %s" % d)] + (["bright rim light on the silhouette"] if _rim else [])

    # 明度（只一条，不写"三档"这种模型半懂的话）
    g["明度"] = ["bright highlights over dark shadows" if con >= 0.5 else "gentle tonal range"]

    # 色彩（减法：⑤ 不再写色板，颜色归内容块；只保留灰阶这一风格属性）
    _sat = float(p.get("sat", 1) or 1)
    if _sat <= 0.10:
        col = ["greyscale"]
        if has("colored eyes", "color eyes", "colored pupils"):
            col.append("colored eyes")
        g["色彩"] = col

    # 材质（只一条）
    g["材质"] = ["matte skin" if spec < 0.05 else "glossy skin highlights"]

    # 氛围（只一条）
    _peak = float(p.get("peak", 0) or 0)
    if spec >= 0.20 and has("glow", "bloom", "halo"):
        _glow = "soft bloom glow"
    else:
        _glow = ""   # 减法：没有明确发光就不写，别塞"clean background"这类废话
    if _glow:
        g["氛围"] = [_glow]

    cap = {"笔触": 4, "边缘": 3}
    return {k: v[:cap.get(k, per_class)] for k, v in g.items()}


def build_flat(vl, probe=None, per_class=2):
    flat = []
    for ws in build_by_class(vl, probe, per_class).values():
        flat.extend(ws)
    return flat


if __name__ == "__main__":
    import sys
    sys.stdout.reconfigure(encoding="utf-8")
    demo = "watercolor medium, color bleeding, paper texture, thin lineart, soft diffused light, visible brushwork, rough edges"
    probe = {"specular": 0.02, "contrast": 0.5, "edge": 0.14,
             "palette": "white 45%, light blue 27%, black 22%"}
    g = build_by_class(demo, probe)
    total = 0
    for k, v in g.items():
        total += len(v)
        print("%-4s %s" % (k, " / ".join(v)))
    print("共", total, "个词")
