# -*- coding: utf-8 -*-
"""画风控制（2026-11-02 拨乱反正版 · 只做两件事）。

铁律一：**画风词排最前**（style_boost + 调用方先拼 ⑤）
铁律二：**命中配方时内容词 ≤ 12**（在 nodes 里执行，一个数，不做第二种机制）

本模块只提供四个纯函数，不含任何"判断策略"：
  · style_boost(tags)  线稿/单色类提到最前并补 monochrome
  · style_expand(tags) 画风词 -> 补配方词（最多 8 个）
  · no_cjk(text)       整体框不许出现中文（译不出就丢）+ 英文去重
  · _lookup(tag)       配方查找：可见行为表 -> style_merged -> Fooocus/自建兜底

V1.1.6：三本库（style_tags / style_recipes / style_recipes_fooocus）由
merge_styles.py 合并成 style_merged.json；_lookup 先查它的 words，再走旧兜底。
水粉/水彩/厚涂仍走 VISIBLE_BEHAVIOR（**输出不变**）。

已删除（都是层层加码的产物，别再加回来）：
  三档强度 / 画风强度控件 / 配方自学习 / 画风负面 / 类别 scope /
  style_hint 传给树 / 一致性调整 pass / 权重语法
"""
import json
import os
import re

import lex
from tables import _STYLE_DOMINANT

TAG = "[AnimaPromptWriter]"

_CACHE = {"own": None, "foo": None, "merged": None}


def _norm_style(tag):
    """与 merge_styles.py 同一套归一化：小写 / 下划线=空格 / 去媒材后缀。"""
    t = str(tag or "").strip().lower().replace("_", " ")
    t = re.sub(r"\s+", " ", t).strip()
    for suf in ("(medium)", " style", " art"):
        if t.endswith(suf):
            t = t[:-len(suf)].strip()
    return t


def _load(name):
    """读表：style_recipes.json / style_recipes_fooocus.json。"""
    key = "own" if name.startswith("style_recipes.") else "foo"
    if _CACHE[key] is not None:
        return _CACHE[key]
    d = {}
    try:
        p = os.path.join(os.path.dirname(os.path.abspath(__file__)), name)
        if os.path.exists(p):
            raw = json.load(open(p, encoding="utf-8")) or {}
            # 兼容旧的三档结构：只取 normal（或整条 list）
            for k, v in raw.items():
                if isinstance(v, dict):
                    v = v.get("normal") or v.get("strong") or v.get("weak") or []
                if isinstance(v, list) and v:
                    d[str(k).lower()] = v
    except Exception as e:
        print("%s 画风表加载失败 %s: %s" % (TAG, name, e))
    _CACHE[key] = d
    return d


def _recipes():
    return _load("style_recipes.json")


def _fooocus():
    return _load("style_recipes_fooocus.json")


def _merged():
    """style_merged.json -> {归一化tag: [技法词]}；缺失时返回空表（退回旧兜底）。"""
    if _CACHE["merged"] is not None:
        return _CACHE["merged"]
    d = {}
    try:
        p = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                         "style_merged.json")
        if os.path.exists(p):
            raw = json.load(open(p, encoding="utf-8")) or {}
            for k, v in raw.items():
                words = v.get("words") if isinstance(v, dict) else v
                if isinstance(words, list) and words:
                    d[_norm_style(k)] = [str(x) for x in words if str(x).strip()]
    except Exception as e:
        print("%s 合并画风表加载失败（退回旧兜底）: %s" % (TAG, e))
    _CACHE["merged"] = d
    return d


def style_boost(tags):
    """线稿/单色这类**全局色彩约束**排最前，并补 monochrome。"""
    tags = [str(t) for t in tags if str(t).strip()]
    dom = [t for t in tags if t.lower() in _STYLE_DOMINANT]
    if not dom:
        return tags
    rest = [t for t in tags if t not in dom]
    has_grey = any("monochrome" in t.lower() or "greyscale" in t.lower() for t in tags)
    if not has_grey:
        dom.append("monochrome")
    print("%s 🎨 画风优先：%s 提到最前%s"
          % (TAG, "、".join(dom[:3]), "，并补 monochrome" if not has_grey else ""))
    return dom + rest


# 标准词 -> 团队（Fooocus）配方名：**优先走团队调过的**
TEAM_ALIAS = {
    "mosaic art": "MK mosaic",
    "collage": "papercraft-collage",
    "stained glass": "misc-stained glass",
    "punk collage": "MK Punk Collage",
    "carnival glass": "MK Carnival Glass",
}


# 这些画风**必须用自建配方**（团队版方向不对：如 glitchcore 给的是 dynamic/distorted，
# 而我们要的是色相偏移/屏幕故障）
OWN_FIRST = {"glitch art", "chibi", "glitch", "vhs artifacts"}


def _lookup(tag):
    """一个画风词 -> 配方列表：可见行为表 -> 合并表 -> Fooocus/自建兜底。"""
    t = str(tag or "").strip().lower()
    base = t.replace(" (medium)", "").replace("(medium)", "").strip()
    for suf in (" style", " artwork", " art"):
        if base.endswith(suf):
            base = base[:-len(suf)].strip()
    keys = [t, t.replace(" ", "_"), base, base.replace(" ", "_"),
            base.replace(" ", "_") + "_art"]
    # ① 媒材词优先走"可见行为"表（避免被配方带成平涂/油画）
    for _mk, _mv in VISIBLE_BEHAVIOR.items():
        if t.startswith(_mk):
            return list(_mv)
    # ② V1.1.6：三库合并表（归一化后对齐；可见行为词已在 words 最前）
    _mg = _merged()
    for _probe in dict.fromkeys((_norm_style(t), _norm_style(base))):
        if _probe in _mg:
            print("%s 🎨 用合并画风表：%s（%d 词）" % (TAG, _probe, len(_mg[_probe])))
            return list(_mg[_probe])
    # ③ 指定用自建配方的，直接返回
    if base.replace("_", " ").strip() in OWN_FIRST or t.replace("_", " ").strip() in OWN_FIRST:
        if base in _recipes():
            return _recipes()[base]
        for k in keys:
            if k in _recipes():
                return _recipes()[k]
    # ① 标准词先查别名表（团队版）
    _probe = (t.replace("_", " ") + " | " + base.replace("_", " "))
    for _ak, _av in TEAM_ALIAS.items():
        if _ak in _probe:
            _fo0 = _fooocus()
            if _av.lower() in _fo0:
                print("%s 🎨 用团队配方（别名）：%s -> %s" % (TAG, _ak, _av))
                return _fo0[_av.lower()]
    # ★ 2026-11-03 用户定：**优先用团队调过的 Fooocus 272 条**，查不到再退回自建
    for k in keys:
        if k in _fooocus():
            print("%s 🎨 用团队配方（Fooocus）：%s" % (TAG, k))
            return _fooocus()[k]
    # ★ 团队配方前缀匹配：colored pencil -> Colored Pencil Art
    _fo = _fooocus()
    _b2 = base.replace("_", " ").strip().lower()
    if _b2:
        for fk, fv in _fo.items():
            fk2 = fk.lower()
            if fk2.startswith(_b2) or _b2.startswith(fk2):
                print("%s 🎨 用团队配方（Fooocus 前缀匹配）：%s" % (TAG, fk))
                return fv
    for k in keys:
        if k in _recipes():
            return _recipes()[k]
    return []


# 与"手绘/装饰/结构类"画风**真冲突**的词（会把画面拉回普通高清插画）。
# 注意：重复不算冲突 —— 只剔真正矛盾的词。
CONFLICT_TAGS = [
    "soft shading", "smooth shading", "gradient shading", "soft gradient",
    "smooth skin", "detailed shading", "rendered", "realistic",
    "photorealistic", "photo", "3d render", "depth of field", "bokeh",
    "blurry background", "soft focus", "soft shadows", "soft shadow",
    "ambient occlusion", "specular highlights", "glossy highlights", "rim light",
]


def drop_conflict(tags, style_words=()):
    """从内容词里剔掉与画风冲突的词（保留重复，只去矛盾）。"""
    low_style = " ".join(str(w).lower() for w in style_words)
    bad = []
    for c in CONFLICT_TAGS:
        if c in low_style:          # 画风词自己要求的效果，不算冲突
            continue
        bad.append(c)
    keep, dropped = [], []
    for t in tags:
        lt = str(t).lower()
        if any(b in lt for b in bad):
            dropped.append(t)
        else:
            keep.append(t)
    if dropped:
        print("%s 🚫 剔掉冲突词 %d 个：%s"
              % (TAG, len(dropped), "、".join(dropped[:5])))
    return keep


def style_expand(tags, cap=8):
    """画风词 -> 插入它的技法辅助词（最多 cap 个），其余不动。"""
    tags = [str(t) for t in tags if str(t).strip()]
    low = {t.lower() for t in tags}
    out, added = [], []
    for t in tags:
        out.append(t)
        aux = _lookup(t)
        n = 0
        for a in aux:
            if n >= cap:
                break
            if a.lower() in low or a.lower() in {x.lower() for x in added}:
                continue
            added.append(a)
            out.append(a)
            n += 1
    if added:
        print("%s 🎨 画风配方：补 %d 个辅助词（%s）"
              % (TAG, len(added), "、".join(added[:5])))
    return out


# 正向提示里"否定式"tag 没意义，还会和正向内容打架
_NEG_TAG = re.compile(r"^\s*(无|no\b|not\b|without\b)", re.I)
# 模板/编号漏出来的残片
_JUNK_TAG = re.compile(r"^\s*(style of|style|art style|scene style|style's|unknown|n/?a)\s*$", re.I)


def _dedup_en(parts):
    """输出口去重：完全相同 + 单复数。保守，不做词集包含。"""
    seen, out = set(), []
    for t in parts:
        t = re.sub(r"\s+", " ", str(t or "").strip()).strip(",")
        if not t or "/" in t:
            continue
        if _NEG_TAG.match(t) or _JUNK_TAG.match(t):
            continue
        k = re.sub(r"(.*\w)s$", r"\1", t.lower())
        if k in seen:
            continue
        seen.add(k)
        out.append(t)
    if len(out) != len(parts):
        print("%s 🧹 输出口去重：%d -> %d" % (TAG, len(parts), len(out)))
    return out


JUNK2 = re.compile(r"^[\d.]+$|^(me|poi|toe|you|it)$|\([^()]*\([^()]*\)[^()]*\)$|\((meme|game|band|phrase|artist|studio|company|idolmaster|deemo|vocaloid|text|lettering|caption)\)$", re.I)


UNTRANSLATED = []   # 整体框里译不出的中文，上层取走写进中文注释


def no_cjk(text):
    """整体框**不许出现中文**：中文先查词库翻，译不出就丢（并出声）。"""
    out, dropped = [], []
    for t in [x.strip() for x in str(text or "").split(",") if x.strip()]:
        if JUNK2.search(t):
            continue
        t = re.sub(r"^[①②③④⑤⑥]\s*", "", t)
        t = re.sub(r"^(character|clothing and accessories|clothing|action|environment|"
                   r"camera|coloring|palette|line work|shading|brushwork/texture|"
                   r"lighting/post|composition/finish|visible but missing)\s*[:：]\s*", "",
                   t, flags=re.I)
        # ★ 2026-11-05 用户定：tag 一个不漏 —— 不再改写/删除数字与百分号，
        #   `year 2025`、`highres`、`anime screenshot` 等 anima 合法元数据必须原样保留。
        #   只删黑名单里的已知垃圾（JUNK2，见上）；文字类敏感词单独处理。
        if re.search(r"\b(meme|watermark|lettering|speech bubble)\b", t, re.I):
            continue
        t = " ".join(t.split()).strip(" ,;:")
        if not t:
            continue
        if not re.search(r"[\u4e00-\u9fff]", t):
            out.append(t)
            continue
        i = lex.best(t)
        en = None
        if i is not None:
            try:
                en = (lex.load()["entries"][i] or [None])[0]
            except Exception:
                en = None
        if en and not re.search(r"[\u4e00-\u9fff]", str(en)):
            out.append(en)
        else:
            dropped.append(t)
    if dropped:
        UNTRANSLATED[:] = dropped
        print("%s 🚮 整体框暂时译不出 %d 个中文（已记下，会写进中文注释）：%s"
              % (TAG, len(dropped), "、".join(dropped[:6])))
    return ", ".join(out)

# ============================================================================
# 画师匹配（2026-11-05）
#   用途：用户粘贴 `@lilac (k32420276)` 或 `lilac`，清洗后匹配本地画师总表，
#         输出我们库里的规范写法（尾缀以本地库为准）。
#   数据：artists_master.json（59,953 条，Anima 2B 权重快照 + works/uniqueness）
#   规则：先精确匹配 -> 再去尾缀按基名匹配 -> 同名多条取 works 最大的那个
# ============================================================================
_ART = {"data": None}


def _artists():
    if _ART["data"] is not None:
        return _ART["data"]
    rows = []
    try:
        pth = os.path.join(os.path.dirname(os.path.abspath(__file__)), "artists_master.json")
        rows = json.load(open(pth, encoding="utf-8"))
    except Exception as e:
        print("%s 画师总表加载失败: %s" % (TAG, e))
    exact, base = {}, {}
    for r in rows:
        t = str(r.get("tag") or "").strip()
        if not t:
            continue
        exact[_akey(t)] = t
        b = re.sub(r"\s*\\?\([^)]*\\?\)\s*$", "", t.replace("\\", "")).strip().lower()
        if b:
            base.setdefault(b, []).append((t, r.get("works") or 0))
    _ART["data"] = {"exact": exact, "base": base, "n": len(rows)}
    _ART["rows"] = rows
    print("%s 画师总表已加载：%d 条" % (TAG, len(rows)))
    return _ART["data"]


def _akey(x):
    return re.sub(r"\\s+", " ", str(x or "").replace("\\", "").strip().lower())


def artist_lookup(text):
    """把粘贴的画师词清洗成库里的规范写法；认不出返回 None。"""
    d = _artists()
    t = str(text or "").strip().lstrip("@").strip()
    if not t or len(t) < 2:
        return None
    t = t.replace("（", "(").replace("）", ")")
    t = re.sub(r"\s+", " ", t)
    hit = d["exact"].get(_akey(t))
    if hit:
        return hit
    b = re.sub(r"\s*\\?\([^)]*\\?\)\s*$", "", t.replace("\\", "")).strip().lower()
    if b:
        hit = d["exact"].get(_akey(b))
        if hit:
            return hit
        cands = d["base"].get(b) or []
        if cands:
            best = max(cands, key=lambda x: x[1])   # 同名多条：取作品数最多的
            if len(cands) > 1:
                print("%s \u26a0\ufe0f 画师同名 %d 条，取作品最多：%s（%s 张；其余 %s）"
                      % (TAG, len(cands), best[0], best[1],
                         "、".join(x[0] for x in cands if x[0] != best[0])[:70]))
            return best[0]
    return None


def artist_pick(text):
    """从粘贴内容里认出画师，返回库里的规范写法列表。

    支持三种输入：
      1) danbooru 整段粘贴：`Artist` / 名字 作品数 / `Copyright` ... 分节
      2) 逗号分隔的 tag 串：`@zuzu \\(ywpd8853\\), dairi, blue eyes`
      3) 单独一个画师名：`lilac (k32420276)`
    """
    raw = str(text or "")
    out = []

    def _try(x):
        x = x.strip().strip("?？").strip()
        x = re.sub(r"\s+\d+(?:\.\d+)?\s*[kKmM]?$", "", x)   # 去掉行尾作品数 199 / 8.6M
        if not x or len(x) > 80:
            return
        hit = artist_lookup(x)
        if hit and hit not in out:
            out.append(hit)

    # ① 有 Artist 分节：只取该节
    lines = [ln.strip() for ln in raw.splitlines()]
    sec, taken = None, 0
    for ln in lines:
        low = ln.lower().rstrip(":")
        if low in ("artist", "artists", "画师", "艺术家"):
            sec = "artist"
            continue
        if low in ("copyright", "character", "general", "meta", "information",
                   "版权", "角色", "通用", "其他"):
            sec = None
            continue
        if sec == "artist" and ln:
            _try(ln)
            taken += 1
    if out:
        return out

    # ② 没有分节：按逗号/换行切，**只认明确写了 @ 的**。
    #   ★ 2026-11-15 用户报："没填画师却给我 @ 了一大堆"。
    #   原因：普通中文句子被逐块丢进 artist_lookup 做模糊匹配。
    #   现在没有 @ 前缀、也没有 Artist 分节时，一律不猜画师。
    for chunk in re.split(r"[,，\n]", raw):
        c = chunk.strip()
        if not c.startswith("@"):
            continue
        _try(c)
    return out

# ============================================================================
# 画师预览图（2026-11-05）
#   artists_master.json 里 image 字段是相对路径（images/<slug>.avif）
#   根目录在这里配置；插件运行时按需拼绝对路径
# ============================================================================
ART_IMG_ROOT = r"D:\Harness\_ref\mooshie_artists"


def artist_image(tag):
    """按画师 tag 返回本地预览图的绝对路径（没有则 None）。"""
    d = _artists()
    t = str(tag or "").strip().lstrip("@")
    hit = d["exact"].get(_akey(t))
    if not hit:
        return None
    for r in _ART.get("rows") or []:
        if r.get("tag") == hit and r.get("image"):
            p = os.path.join(ART_IMG_ROOT, r["image"].replace("/", os.sep))
            return p if os.path.exists(p) else None
    return None


# ★ V1.1.6 用户定：媒材不写"派名"，写**颜料在纸上干了什么**（可见行为）
VISIBLE_BEHAVIOR = {
    "gouache": ["gouache (medium)", "opaque pigment", "pigment granulation",
                "visible brush strokes", "uneven brush edges",
                "wet-on-wet blending at edges", "dry brush streaks",
                "paper grain showing through", "layered color patches",
                "chalky muted color", "soft irregular edges", "painterly rendering"],
    "watercolor": ["watercolor (medium)", "transparent wash", "color bleeding",
                   "wet edges", "bloom spots", "paper texture", "light pigment",
                   "soft irregular edges", "pigment granulation"],
    "impasto": ["impasto", "thick paint ridges", "palette knife scrapes",
                "visible brush strokes", "canvas weave showing", "layered thick paint",
                "textured highlights", "rich color layering"],
}

