# -*- coding: utf-8 -*-
"""V1.2.3：画风测量层（程序测，不猜）。

思路来自 style-reverse 类 skill：「风格槽用算的，语义槽用看的」。
颜色占比 / 明度 / 对比 / 饱和 / 颗粒 / 边缘密度这些能量化的东西，交给 PIL+numpy；
VL 只负责它擅长的语义判断（有没有线稿、上色方式、高光类型、光向、材质）。
"""

import numpy as np


def _to_np(image):
    """ComfyUI IMAGE 张量 -> uint8 RGB ndarray。"""
    try:
        arr = image
        if hasattr(arr, "detach"):
            arr = arr.detach().cpu().numpy()
        arr = np.asarray(arr)
        if arr.ndim == 4:
            arr = arr[0]
        if arr.dtype != np.uint8:
            arr = np.clip(arr * 255.0, 0, 255).astype(np.uint8)
        if arr.shape[-1] == 4:
            arr = arr[..., :3]
        return arr
    except Exception:
        return None


def _palette(rgb, k=3):
    """粗量化取主色 + 占比（不引 sklearn，用 16 级分箱统计）。"""
    try:
        small = rgb[::4, ::4].reshape(-1, 3)
        q = (small // 32) * 32
        keys, counts = np.unique(q, axis=0, return_counts=True)
        order = np.argsort(-counts)
        total = counts.sum()
        out = []
        for idx in order[:k]:
            c = keys[idx]
            pct = int(round(100.0 * counts[idx] / total))
            r, g, b = int(c[0]), int(c[1]), int(c[2])
            out.append((_color_name(r, g, b), pct, (r, g, b)))
        # 同名色合并（black 19% + black 18% -> black 37%）
        merged = {}
        for n, pct, _c in out:
            merged[n] = merged.get(n, 0) + pct
        pairs = sorted([(n, v) for n, v in merged.items()], key=lambda x: -x[1])
        tot = sum(v for _n, v in pairs) or 1
        return [(n, int(round(100.0 * v / tot)), None) for n, v in pairs]
    except Exception:
        return []


def _color_name(r, g, b):
    mx, mn = max(r, g, b), min(r, g, b)
    if mx - mn < 24:
        return "black" if mx < 70 else ("grey" if mx < 170 else "white")
    if r >= g and r >= b:
        return "red-orange" if g > b + 30 else ("dark red" if mx < 120 else "red")
    if g >= r and g >= b:
        return "green" if b < g - 20 else "teal"
    if b >= r and b >= g:
        if r > 120 and g > 120:
            return "light blue"
        return "cyan-blue" if g > r + 20 else "blue-purple"
    return "mixed"


def probe(image, max_side=384):
    """返回测量结果 dict + 一行英文摘要。"""
    rgb = _to_np(image)
    if rgb is None:
        return {}, ""
    try:
        h, w = rgb.shape[:2]
        step = max(1, int(max(h, w) / max_side))
        s = rgb[::step, ::step].astype(np.float32)
        lum = (0.299 * s[..., 0] + 0.587 * s[..., 1] + 0.114 * s[..., 2])
        mx = s.max(axis=2)
        mn = s.min(axis=2)
        sat = float(np.mean((mx - mn) / np.maximum(mx, 1.0)))
        contrast = float(np.std(lum) / 128.0)
        # 明度分布：暗/中/亮占比
        d = float(np.mean(lum < 64))
        m = float(np.mean((lum >= 64) & (lum < 176)))
        l = float(np.mean(lum >= 176))
        # 颗粒：与 3x3 均值之差的高频能量
        k = np.array([[1, 1, 1], [1, 1, 1], [1, 1, 1]], np.float32) / 9.0
        try:
            from numpy.lib.stride_tricks import sliding_window_view
            win = sliding_window_view(lum, (3, 3)).mean(axis=(2, 3))
            hf = float(np.mean(np.abs(lum[1:-1, 1:-1] - win)))
        except Exception:
            hf = 0.0
        # 边缘密度（线稿倾向）：相邻像素差的比例
        gx = np.abs(np.diff(lum, axis=1))
        edge = float(np.mean(gx > 24))
        # 色温（R-B）、锐度（Laplacian 方差）、曝光、画幅
        temp = float(np.mean(s[..., 0]) - np.mean(s[..., 2])) / 128.0
        try:
            lap = (np.abs(4 * lum[1:-1, 1:-1] - lum[:-2, 1:-1] - lum[2:, 1:-1]
                          - lum[1:-1, :-2] - lum[1:-1, 2:]))
            sharp = float(np.mean(lap)) / 32.0
        except Exception:
            sharp = 0.0
        exposure = float(np.mean(lum)) / 255.0
        # 高光强度：接近纯白的像素占比 + 亮度峰值，用于判断 glossy / matte
        try:
            specular = float(np.mean(lum > 235))
            peak = float(np.percentile(lum, 99.5)) / 255.0
        except Exception:
            specular, peak = 0.0, 0.0
        aspect = "portrait" if h > w * 1.15 else ("landscape" if w > h * 1.15 else "square")
        pal = _palette(rgb, k=10)
        main3 = ", ".join("%s %d%%" % (n, p) for n, p, _ in pal[:3])
        rest = ", ".join("%s %d%%" % (n, p) for n, p, _ in pal[3:])
        pal_txt = main3 + ((" | secondary: " + rest) if rest else "")
        txt = ("measured: palette %s; saturation %.2f; contrast %.2f; "
               "value split dark %d%% mid %d%% light %d%%; grain %.1f; "
               "edge density %.2f; temperature %.2f; sharpness %.2f; exposure %.2f; "
               "specular ratio %.3f; peak %.2f; %s"
               % (pal_txt, sat, contrast,
                  int(d * 100), int(m * 100), int(l * 100), hf, edge,
                  temp, sharp, exposure, specular, peak, aspect))
        return {"palette": pal_txt, "sat": sat, "contrast": contrast,
                "dark": d, "mid": m, "light": l, "grain": hf, "edge": edge,
                "temperature": temp, "sharpness": sharp, "exposure": exposure,
                "aspect": aspect, "specular": specular, "peak": peak}, txt
    except Exception as e:
        return {}, "measure failed: %s" % e


def summary_hint(image):
    """给 VL 的"已测量"前缀（英文，短）。"""
    d, txt = probe(image)
    if not txt:
        return ""
    return ("MEASURED BY PROGRAM (trust these numbers, do not contradict them):\n"
            + txt + "\n\n")


if __name__ == "__main__":
    import sys
    from PIL import Image
    sys.stdout.reconfigure(encoding="utf-8")
    im = Image.open(sys.argv[1]) if len(sys.argv) > 1 else None
    if im is not None:
        print(summary_hint(np.asarray(im.convert("RGB"))))
