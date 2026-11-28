# -*- coding: utf-8 -*-
"""中文画风句：模板拼装 + 词库供给（2026-11-25 用户定）。

为什么不给模型自由写画风：
  · Qwen-Image 2.1 官方 PE 的结论 —— **风格词放第一句最有效**；MOSS 的 caption
    也是在开头定调。所以画风句固定放在中文输出的第一句。
  · 模型自由写画风 = 每次换词、每次不一样，还爱堆"电影感/插画感/高级感"。
    改成**模板拼装**：词库供给 + 固定句式，输出稳定。

定稿句模板（槽位顺序固定，来自调研）：
  【媒介+基底】；【笔触形态】，【颜料行为】，【边缘处理】，【色层厚度】，
  【承载面质感】；整体【明度/主色数量】，【完成度收束】

词库链路（只查表，不编）：
  ① 原文里抓画风用语 -> lex.style_lookup（中文 -> 标准 tag）
  ② style_tags.json：该 tag 的 cn / mean -> 模板第一槽（媒介+基底）
  ③ ZH_VISIBLE_BEHAVIOR：该媒材的中文可见行为（每条 5~7 个短语，写物理后果）
  ④ 认不出标准词 -> 退回**原文里的画风用语**（照原文，不换词）

中文可见行为表与 style.py:VISIBLE_BEHAVIOR 一一对应：
  gouache / watercolor / impasto 是同名同义的三条（中英各一份），
  cel_rendering / pencil / pixel_art 按同一套"六轴·只见行为"的方法补齐。

本模块只提供**纯函数**（不写文件、不调模型、不打印）：
  build_style_sentence(text)              -> 定稿画风句（认不出画风时返回 ""）
  strip_style_words(text, style_sent="")  -> 删掉模型自己写的画风词
  detect_style(text)                      -> 识别结果 dict（便于将来测试）
"""
import json
import os
import re

TAG = "[AnimaPromptWriter]"

_CACHE = {"entries": None, "alias": None}

# 模板第二段的槽位顺序（不许改：改了等于换模板）
_ROLES = ("笔触形态", "颜料行为", "边缘处理", "色层厚度", "承载面质感")

# ---------------------------------------------------------------------------
# 一、中文可见行为表（每条 5~7 个短语，写"颜料在纸上干了什么"，不写形容词）
#     键名与 style.py:VISIBLE_BEHAVIOR 对齐：gouache / watercolor / impasto 同名同义
# ---------------------------------------------------------------------------
ZH_VISIBLE_BEHAVIOR = {
    # ★ V1.2.1 用户定：**专业术语锚定 + 去掉废话**（不写比喻式长句）
    # 水粉：哑光、不透明、覆盖力强
    "gouache": {
        "笔触形态": ["笔触叠压"],
        "颜料行为": ["哑光不透明", "覆盖力强、能盖住下一层"],
        "边缘处理": ["边缘一侧硬、一侧被水带开"],
        "色层厚度": ["浅底压深色"],
        "承载面质感": ["纸纹从薄涂处透出"],
    },
    # 水彩：透明、罩染、靠水痕定形
    "watercolor": {
        "笔触形态": ["一笔带过"],
        "颜料行为": ["透明罩染", "水痕结成深边"],
        "边缘处理": ["边缘先干、内部仍湿"],
        "色层厚度": ["叠两层发灰"],
        "承载面质感": ["纸纹起伏处积色更深"],
    },
    # 厚涂：颜料有厚度、刮刀痕
    "impasto": {
        "笔触形态": ["堆叠出颜料脊"],
        "颜料行为": ["厚涂不透明"],
        "边缘处理": ["刮刀痕与笔尖毛边"],
        "色层厚度": ["多层堆叠、凸起处先干"],
        "承载面质感": ["画布经纬从薄处外露"],
    },
    # 赛璐璐：硬边、平涂、勾线
    "cel_rendering": {
        "笔触形态": ["硬边平涂"],
        "颜料行为": ["纯色平铺、只分两阶"],
        "边缘处理": ["描线勾边、明暗交界为硬线"],
        "色层厚度": ["一层底色、一层阴影"],
        "承载面质感": ["表面平、无纸纹"],
    },
    # 铅笔：按用户改过的写法（专业术语锚定）
    "pencil": {
        "笔触形态": ["素描线稿"],
        "颜料行为": ["黑白色"],
        "边缘处理": ["边缘由线头和留白断开、不封口"],
        "色层厚度": ["淡的一层打底、深的一层压在轮廓和交界"],
        "承载面质感": ["纸的颗粒顶住笔尖、留下断断续续的白点"],
    },
    # Q 版：头身比夸张、五官简化、抹线粗
    "chibi": {
        "笔触形态": ["头大身小的两头身比例"],
        "颜料行为": ["平涂纯色、少过渡"],
        "边缘处理": ["粗抹线包边、边界圆润"],
        "色层厚度": ["两到三层色块就停"],
        "承载面质感": ["表面平、带贴纸感"],
    },
    # 像素：格子、纯色、阶梯
    "pixel_art": {
        "笔触形态": ["全部由方格构成"],
        "颜料行为": ["一格一色、不混色"],
        "边缘处理": ["硬锯齿、无过渡"],
        "色层厚度": ["两三色阶并排、无渐变"],
        "承载面质感": ["只有格子网格"],
    },
}

# 认不出具体媒材时用的中性行为（照样是模板，只是不点名媒材）
_GENERIC_BEHAVIOR = {
    "笔触形态": ["笔触有明确走向，能看出是从哪一笔落下去的"],
    "颜料行为": ["不透明色块为主，不靠渐变过渡"],
    "边缘处理": ["边缘有硬有软，不全部封口"],
    "色层厚度": ["底色铺一层，上层压住其中一部分"],
    "承载面质感": ["表面留一点手作的不平"],
}

# 模板第三段：整体明度/主色数量 + 完成度收束
ZH_TONE = {
    "gouache": ("整体明度偏亮、主色不超过三种", "收束在干透发粉的色块边上"),
    "watercolor": ("整体明度偏高、主色不过三种", "收束在一处洇开的湿边"),
    "impasto": ("整体明暗拉开、主色两到三种", "收束在最高的一道颜料脊上"),
    "cel_rendering": ("整体明度高、主色两到四种", "收束在一条干净的外轮廓线上"),
    "pencil": ("整体只用黑白灰三阶，不上彩色", "收束在几根最重的轮廓线上"),
    "pixel_art": ("整体靠色阶分档、主色四到六种", "收束在轮廓最外的深色格上"),
}

_GENERIC_TONE = ("整体明度集中、主色不超过四种", "收束在最实的一块色上")

# ---------------------------------------------------------------------------
# 二、互斥校验（用户定）：命中就删
#     水粉不出现"厚涂/厚笔触/刮刀"；厚涂不出现"平涂/纸纹/水痕"；水彩不出现"不透明/厚涂"
# ---------------------------------------------------------------------------
# ★ V1.2.1：画风句不许写构图与场景（那些属于画面段）
_COMPOSE_BAN = ("背景", "地面", "椅", "视线", "脚", "前景", "后景", "画面",
                "构图", "三分", "位置", "边缘被光", "口袋光")

MUTEX = {
    "gouache": ("厚涂", "厚笔触", "刮刀"),
    "impasto": ("平涂", "纸纹", "水痕"),
    "watercolor": ("不透明", "厚涂"),
}

# 媒介+基底：第一槽补"画在什么上"
_BASE = {
    "gouache": "画在纸上",
    "watercolor": "画在纸上",
    "impasto": "画在绷紧的画布上",
    "cel_rendering": "画在平整的数码画布上",
    "pencil": "画在纸面上",
    "pixel_art": "画在像素网格上",
}

# 标准 tag -> 中文行为表的键（一个 tag 只归一个媒材）
TAG_TO_MEDIUM = {
    "chibi": "chibi",
    "gouache_(medium)": "gouache",
    "watercolor_(medium)": "watercolor",
    "watercolor_effect": "watercolor",
    "impasto": "impasto",
    "cel_rendering": "cel_rendering",
    "graphite_(medium)": "pencil",
    "colored_pencil_(medium)": "pencil",
    "watercolor_pencil_(medium)": "pencil",
    "sketch": "pencil",
    "pixel_art": "pixel_art",
}

# 原文里没经 style_tags 也说得出的常见媒材词（兜底识别）
_MEDIUM_WORDS = (
    ("水粉", "gouache"),
    ("水彩", "watercolor"),
    ("厚涂", "impasto"),
    ("赛璐璐", "cel_rendering"),
    ("赛璐", "cel_rendering"),
    ("像素", "pixel_art"),
    ("铅笔", "pencil"),
    ("彩铅", "pencil"),
    ("素描", "pencil"),
    ("石墨", "pencil"),
)

# 常见媒材词后面跟这些字时不算画风（"水粉色"是颜色、"铅笔裙"是裙子、
# "像素级"是精度、"石墨灰"是灰）
_MEDIUM_NEXT_SKIP = {
    "水粉": ("色",),
    "水彩": ("色",),
    "铅笔": ("裙", "裤"),
    "石墨": ("灰",),
    "像素": ("级",),
}


# style_tags.json 里没有、但用户会用的字面说法
_EXTRA_ALIASES = {
    "吉卜力": "anime_coloring", "宫崎骏": "anime_coloring", "新海诚": "anime_coloring",
    "黏土": "3d", "黏土定格": "3d", "泥塑": "3d",

    # ★ V1.2.1：口语别名补充（提高画风识别率）
    "日系": "anime_coloring", "日漫": "anime_coloring", "二次元": "anime_coloring",
    "动漫风": "anime_coloring", "动画风": "anime_coloring", "日系动漫": "anime_coloring",
    "动漫上色": "anime_coloring", "平涂": "cel_rendering", "平涂上色": "cel_rendering",
    "赛璐璐风": "cel_rendering", "硬边": "cel_rendering",
    "油画感": "impasto", "友厚涂": "impasto", "颜料堆叠": "impasto",
    "淡彩": "watercolor_(medium)", "水彩风": "watercolor_(medium)",
    "铅笔画": "graphite_(medium)", "铅笔稿": "graphite_(medium)", "石墨": "graphite_(medium)",
    "铅笔草稿": "graphite_(medium)", "素描稿": "graphite_(medium)",
    "速写": "sketch", "稿子": "sketch", "草稿": "sketch",
    "彩铅": "colored_pencil_(medium)", "彩色铅笔": "colored_pencil_(medium)",
    "蜡笔画": "crayon_(medium)", "马克笔": "marker_(medium)", "麦克笔": "marker_(medium)",
    "国画": "ink_wash_painting", "中国画": "ink_wash_painting", "水墨写意": "sumi-e",
    "写意": "sumi-e", "工笔": "lineart", "白描": "lineart", "线描": "lineart",
    "线稿": "lineart", "浮世绘": "ukiyo-e", "版画": "ukiyo-e",
    "像素风": "pixel_art", "像素画": "pixel_art", "8bit": "pixel_art", "16bit": "pixel_art",
    "低多边形": "low_poly", "低模": "low_poly", "三维渲染": "3d", "cg": "3d",
    "伪3d": "faux_3d", "2.5d": "faux_3d", "网点": "screentones", "漫画网点": "screentones",
    "美漫": "western_comics_(style)", "欧美漫画": "western_comics_(style)",
    "卡通风": "toon_(style)", "卡通化": "cartoonized", "怀旧": "retro_artstyle",
    "平成复古": "heisei_retro", "蒸汽波": "vaporwave",
    "故障风": "glitch_art", "故障艺术": "glitch_art", "胶片感": "film_grain",
    "胶片颗粒": "film_grain", "油彩": "oil_painting_(medium)", "胶带画": "masking_tape_(medium)",

    "Q版": "chibi", "q版": "chibi", "chibi": "chibi", "二头身": "chibi",
    "三头身": "chibi", "萌版": "chibi",
    "水粉": "gouache_(medium)",
    "水彩": "watercolor_(medium)",
    "厚涂": "impasto",
    "赛璐璐": "cel_rendering",
    "赛璐璐上色": "cel_rendering",
    "赛璐璐风格": "cel_rendering",
    "赛璐": "cel_rendering",
    "铅笔": "graphite_(medium)",
    "彩铅": "colored_pencil_(medium)",
    "水溶彩铅": "watercolor_pencil_(medium)",
    "像素": "pixel_art",
}

# 从中文名里剥掉的类名尾缀（"水粉画" -> "水粉"）
# 只留这一小撮：剥太狠会得到"中国/传统"这种通用词，反而把普通描述认成画风
_ALIAS_SUFFIX = ("画风", "风格", "效果", "颜料", "画")
# 剥出来太通用的，不认（"中国画" -> "中国" 会把"中国传统服饰"认成国画）
_ALIAS_DROP = ("中国", "传统", "绘画", "数码")

# 模型可能抄下来的标签（一律当噪声删掉）
_LABELS = ("【画风句】", "【定稿画风句】", "【画风】", "【第二句起】")

# 这些类别不是"画风"（逆光/景深/胶片颗粒/剪影…）：除非用户明写"画风："
# 或者同时点名了媒材，否则不许抢第一句
_NOT_STYLE_CLS = ("纹理与特殊效果",)

# "画风：xxx" 这种显式标注
_STYLE_MARK = re.compile(
    r"(?:画风|风格|媒介|媒材|style)\s*"
    r"(?:是|为|用|走|要|偏|采用|取|想要|[:：])?\s*"
    r"([^。；;!?！？\n，,]{1,16})", re.I)


# ---------------------------------------------------------------------------
# 三、词库
# ---------------------------------------------------------------------------
def _entries():
    """style_tags.json -> [{tag, cn, mean, cls}]（缓存；缺文件返回空表）。"""
    if _CACHE["entries"] is not None:
        return _CACHE["entries"]
    rows = []
    try:
        p = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                         "style_tags.json")
        raw = json.load(open(p, encoding="utf-8")) or {}
        for e in raw.get("entries") or []:
            tag = str(e.get("tag") or "").strip()
            cn = str(e.get("cn") or "").strip()
            mean = str(e.get("mean") or "").strip()
            cls = str(e.get("cls") or "").strip()
            if tag and cn:
                rows.append({"tag": tag, "cn": cn, "mean": mean, "cls": cls})
    except Exception as e:
        print("%s 中文画风表加载失败：%s" % (TAG, e))
    _CACHE["entries"] = rows
    return rows


def _by_tag(tag):
    for r in _entries():
        if r["tag"] == tag:
            return r
    return None


def _alias_index():
    """中文名/别名 -> 标准 tag（长的优先匹配，避免"水彩"抢走"水溶彩铅"）。"""
    if _CACHE["alias"] is not None:
        return _CACHE["alias"]
    idx = {}
    for r in _entries():
        for part in re.split(r"[/／、,，]", r["cn"]):
            part = re.sub(r"\s+", "", str(part or "")).strip()
            if not part:
                continue
            forms = [(part, False)]
            for suf in _ALIAS_SUFFIX:
                if part.endswith(suf) and len(part) - len(suf) >= 2:
                    forms.append((part[:-len(suf)], True))
            for f, derived in forms:
                if len(f) < 2:
                    continue
                if derived and f in _ALIAS_DROP:
                    continue
                idx.setdefault(f, r["tag"])
    for k, v in _EXTRA_ALIASES.items():
        idx.setdefault(k, v)
    _CACHE["alias"] = idx
    return idx


def _medium_hits(text):
    """常见媒材词（"水粉色/铅笔裙"这类不算画风）。"""
    t = str(text or "")
    out = []
    for w, m in _MEDIUM_WORDS:
        i = t.find(w)
        if i < 0:
            continue
        nxt = t[i + len(w):i + len(w) + 1]
        if nxt and nxt in (_MEDIUM_NEXT_SKIP.get(w) or ()):
            continue
        out.append((w, m))
    return out


def _word_medium(text):
    hits = _medium_hits(text)
    return hits[0][1] if hits else ""


def _clip(s, n):
    s = str(s or "").strip()
    if len(s) <= n:
        return s
    cut = s[:n]
    return (re.split(r"[，、；,]", cut)[0] or cut).strip()


def _clean_frag(f):
    f = re.sub(r"^\s*(?:是|为|用|走|要|偏|采用|取|想要|做成)+", "",
               str(f or "").strip())
    return f.lstrip("的 ").strip("的 　")


# ---------------------------------------------------------------------------
# 四、识别（纯函数）
# ---------------------------------------------------------------------------
def detect_style(text):
    """原文 -> {tag, cn, mean, raw, medium, source}；认不出画风返回 None。

    顺序：显式标注（画风：xxx）-> style_tags 中文名/别名 -> 常见媒材词；
    每个片段都走 lex.style_lookup（中文->标准 tag），命中即用；
    光效/纹理这类非画风 tag 不抢第一句；全不命中时，只有显式标注或
    点名了媒材，才退回**原文里的画风用语**（照原文，不换词）。
    """
    t = str(text or "").strip()
    if not t:
        return None
    explicit = []
    for m in _STYLE_MARK.finditer(t):
        f = _clean_frag(m.group(1))
        if f:
            explicit.append(f)
    frags = list(explicit)
    # ★ V1.2.1：媒材优先——"厚涂，油画"应认成厚涂，而不是油画
    _MEDIA_PRI = ("Q版", "q版", "chibi", "厚涂", "水粉", "水彩", "赛璐璐", "铅笔", "素描", "像素")
    for _mp in _MEDIA_PRI:
        if _mp in t:
            frags.insert(0, _mp)
            break
    for k in sorted(_alias_index(), key=len, reverse=True):
        if k and k in t:
            frags.append(k)
    for w, _m in _medium_hits(t):
        frags.append(w)

    clean, seen = [], set()
    for f in frags:
        if f and f not in seen:
            seen.add(f)
            clean.append(f)

    for f in clean:
        tag = _EXTRA_ALIASES.get(f, "") or ""
        if not tag:
            try:
                import lex as _lex
                tag = str(_lex.style_lookup(f) or "")
            except Exception:
                tag = ""
        if not tag:
            continue
        rec = _by_tag(tag) or {}
        medium = TAG_TO_MEDIUM.get(tag) or _word_medium(f)
        if (not medium and f not in explicit and f not in _EXTRA_ALIASES
                and str(rec.get("cls") or "") in _NOT_STYLE_CLS):
            continue
        return {"tag": tag,
                "cn": rec.get("cn", ""),
                "mean": rec.get("mean", ""),
                "raw": f, "medium": medium, "source": "lex"}
    # 标准词一个都没命中：只有"显式标注画风"或"点名了媒材"才退回原文用语，
    # 否则（比如原文只写了"逆光"）不写画风句，交给模型按原文写画面。
    if explicit:
        return {"tag": "", "cn": "", "mean": "", "raw": explicit[0],
                "medium": _word_medium(explicit[0]), "source": "raw"}
    med = _word_medium(t)
    if med:
        for f in clean:
            if _word_medium(f) == med:
                return {"tag": "", "cn": "", "mean": "", "raw": f,
                        "medium": med, "source": "raw"}
    return None


# ---------------------------------------------------------------------------
# 五、模板拼装（纯函数）
# ---------------------------------------------------------------------------
def _slot1(info, medium, plain=False):
    """第一槽：媒介+基底（标准词用 style_tags 的 cn/mean；否则用原文画风用语）。"""
    cn = str(info.get("cn") or "").strip()
    mean = str(info.get("mean") or "").strip()
    raw = str(info.get("raw") or "").strip()
    bits = []
    if cn:
        bits.append(cn)
        if mean and not plain:
            mean = re.split(r"[；;]", mean)[0]        # 只取定义句，丢掉"XX 时很实用"这类备注
            mean = mean.replace("。", "").strip()
            if mean.startswith(("不是", "并非")):    # "不是实际水彩媒材"是给用户看的备注，不进提示词
                mean = ""
            mean = _clip(mean, 40)
            if mean and mean != cn:
                bits.append(mean)
    elif raw:
        bits.append(raw)
    base = "" if plain else _BASE.get(medium, "")
    if base:
        bits.append(base)
    return "，".join(bits)


def build_style_sentence(text):
    """原文 -> 定稿中文画风句（纯函数；认不出画风返回 ""）。

    结构：媒介+基底；笔触，颜料，边缘，色层，承载面；整体明度/主色数，收束。
    互斥校验命中就删（只删短语，不整句重写）。
    """
    info = detect_style(text)
    if not info:
        return ""
    medium = str(info.get("medium") or "")
    beh = ZH_VISIBLE_BEHAVIOR.get(medium) or _GENERIC_BEHAVIOR
    tone, finish = ZH_TONE.get(medium) or _GENERIC_TONE
    ban = MUTEX.get(medium) or ()

    slot1 = _slot1(info, medium)
    if ban and slot1 and any(b in slot1 for b in ban):
        slot1 = _slot1(info, medium, plain=True)

    body = []
    for role in _ROLES:
        body.extend([str(x) for x in (beh.get(role) or []) if str(x).strip()])
    close = [x for x in (tone, finish) if x]

    groups = []
    if slot1:
        groups.append([slot1])
    if body:
        groups.append(body)
    if close:
        groups.append(close)
    if ban:
        groups = [[p for p in g if not any(b in p for b in ban)] for g in groups]
        groups = [g for g in groups if g]
    # ★ V1.2.1：去掉构图/场景句（画风句只说媒材与笔法）
    groups = [[p for p in g if not any(c in p for c in _COMPOSE_BAN)] for g in groups]
    groups = [g for g in groups if g]
    _extra = 0
    if not groups:
        return ""
    return "；".join("，".join(g) for g in groups) + "。"


# ---------------------------------------------------------------------------
# 六、删掉模型自己写的画风（纯函数）
# ---------------------------------------------------------------------------
def _hits(text):
    out = [a for a in _alias_index() if a and a in text]
    out.sort(key=len, reverse=True)
    return out


def _strip_lead(body, hits):
    """句首的画风前缀（"水粉画风的…" / "整体画风：水粉画，…"）剥掉。

    返回 (body, 是否剥到了)。剥到了说明句首那一组是画风，调用方可以整组删。
    """
    done = False
    for a in hits:
        pat = re.compile(
            r"^(?:整体|画面|整幅|这张图|这一张)?\s*"
            r"(?:画风|风格|上色|媒介|媒材)?\s*[：:]?\s*"
            r"(?:是|为|用|走|偏|采用|取)?\s*的?\s*"
            + re.escape(a) +
            r"(?:(?:的|画风|风格|风|上色|媒材|媒介|感|质感)(?:的)?\s*[，,、；;：:]?"
            r"|[，,、；;：:])")
        new = pat.sub("", body, count=1)
        if new != body:
            body, done = new, True
    return body.strip("，,、：: "), done


def strip_style_words(text, style_sentence=""):
    """模型输出 -> 删掉它自己又写的画风词（连同定稿画风句的重复副本）。

    判据（保守，宁可留内容也不把句子删碎）：
      · 整句以"画风/风格/上色/媒介"开头 -> 删整句
      · 删掉画风词后剩不到 6 个实字 -> 删整句
      · 画风词在句首 -> 只剥前缀（"水粉画风的少女…" -> "少女…"）
    """
    t = str(text or "")
    for lb in _LABELS:
        t = t.replace(lb, "")
    s = str(style_sentence or "").strip()
    if s:
        t = t.replace(s, "")
        t = t.replace(s.rstrip("。"), "")

    out = []
    for piece in re.split(r"(?<=[。！？；;])\s*", t):
        raw_piece = piece.strip()
        if not raw_piece:
            continue
        body = raw_piece.strip("。！？；;，,、 \n　")
        if not body:
            continue
        body = body.lstrip("▍◆●■□○·•#*-—>》 \t")
        if not body:
            continue
        if re.match(r"^(?:整体|画面|整幅|这张图)?(?:画风|风格|上色|媒介|媒材)", body):
            continue
        hits = _hits(body)
        if hits:
            left = body
            for a in hits:
                left = left.replace(a, "")
            if len(re.sub(r"[，,、。；;：:\s]", "", left)) < 6:
                continue
            body, lead = _strip_lead(body, hits)
            if lead:
                # 句首那一组是模型自己写的画风：删到组边界"；"（模板的组分隔）
                cut = body.find("；")
                if 0 <= cut < len(body) - 1:
                    body = body[cut + 1:].lstrip("，,、 ")
                elif len(re.sub(r"[，,、。；;：:\s]", "", body)) < 6:
                    continue
                if not body:
                    continue
        tail = raw_piece[-1] if raw_piece[-1] in "。！？；;" else "。"
        out.append(body.rstrip("，,、：: ") + tail)

    res = "".join(out)
    res = re.sub(r"[，,]{2,}", "，", res)
    res = re.sub(r"^[，,、；;。\s]+", "", res)
    res = re.sub(r"[，,、]\s*([。！？；;])", r"\1", res)
    return res.strip()
