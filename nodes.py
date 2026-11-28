# -*- coding: utf-8 -*-
"""Anima Prompt Writer v2 —— 中文描述 -> 原子中文 tag -> 六块英文提示词。

======================================================================
工作思路（v2 与 v1 的根本区别）
======================================================================
v1：整段中文 --[4B 模型]--> 五块英文（一次调用做完所有事）
    模型有完全的改写自由，丢失/错译/串味都发生在那一步，只能靠
    backfill / 接地检查 / 情绪互斥 一层层事后打补丁。

v2：一步到位 —— 老的两段式（阶段①拓展拆解 / 阶段②查库翻译）已于 V1.1.6
整体删除，现在只有**刻板印象树**这一条路径：

    中文描述 --[刻板印象树]--> 原子 tag（带块归属）--[词库/翻译]--> 六块英文

  · 树从种子出发按六块联想，产出后直接查库/翻译，**中间不再要求人工切阶段**；
  · 想改就改六框（二级编辑入口），未改的行复用上一轮英文；
  · 「中文tag框」仍是只读核对视图，但不再作为阶段②的输入闸门。

关键收益：原文有的必须有、原文没的可以补、冲突听原文；失真被树 + 词库结构性堵住。

======================================================================
v1 里被删掉的东西（连同删掉的理由，免得以后又被加回来）
======================================================================
  · SYSTEM 的 15 条规则 + 15 行五块范例 —— 换成三段小预设（anima_presets.py）。
    旧范例占了系统提示词的大头，而新流程的输出格式简单到不需要示例。
  · backfill（术语回填）—— 它存在是因为"模型不照抄库里的词"。
    新流程里英文**直接来自库**，没有可回填的东西。
  · 接地检查（grounding.py）—— 它存在是为了事后抓"翻译阶段编造"。
    新流程的英文来自库或逐词翻译，源头已经可控，检查失去意义。
  · 情绪互斥（resolve_emotion）—— 它存在是为了修"模型把负面情绪洗成平静"。
    新流程不做整段改写，不会被洗。
  · 凑数虚词过滤（FILLER）—— 那是"要求每块写满 N 个"逼出来的。
    新流程的 tag 数量由你的描述决定，没有凑数压力。

保留的：姿态互斥（**物理上不可能**的组合，见踩坑记录第 24 条）、
幼态标签禁入、跨块去重、显存策略、模型下拉框。
"""
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request

# ⚠️ 必须把本目录加进 sys.path（ComfyUI 把插件当**包**导入，目录不在 sys.path 上）。
#    用 insert(0) 而**不是** append —— append 会让别处的同名模块抢先（踩过）。
_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import anima_presets as PS
import style as ST
from style import style_expand, style_boost, no_cjk, drop_conflict
import style as style_lib
from blocks import BL, SYM, BLOCKS, classify_zh
from tables import (_BLK_KW, _BLK_6, _TAG_STATE, _TAG_SIDE, _EN_ORDER, _IDENTITY_JOB, _CAMERA_KW, _EN_EXTRA, _META_JUNK, _META_ZH, _META_SOLO_LOGO, _STYLE_DOMINANT, _ENR_JUNK, _ENR_PREFIX)   # 关键词表（2026-11-01 拆出）
import tree as _tree      # noqa: E402
import en_rel as _en_rel  # noqa: E402  V1.1.6_rel：英文关系短句层
import lex                      # noqa: E402

_FILLER_EN = re.compile(
    r"^(finished|centered|centre|center|complete|polished|clean|"
    r"2-step|two-step|smooth digital|no visible strokes|minimal texture|"
    r"simple shading|flat color|flat colors|centered composition|"
    r"stylized cover|cover art|key visual|\d{1,3}\s*%|"
    r"[a-z]+\s+\d{1,3}\s*%)$", re.I)


def _drop_filler(items):
    """空泛填充词过滤：移除对画面几乎无作用的完成度/占位词（纯黑名单）。"""
    out = []
    for t in items:
        t = " ".join(str(t).split()).strip(" ,;.")
        if not t or _FILLER_EN.match(t):
            continue
        out.append(t)
    return out


def _fold_dups(items, cap=3):
    """全局折叠：同类说法最多保留 cap 个（默认 3），纯规则、不调模型。

    同族判定（满足任一即算同族）：
      · 首词相同：cel shading / cel edge blending / cel outlines -> 都是 "cel"
      · 互相包含：soft light / soft lighting
    同族超过 cap 个时，丢掉后出现的（先出现的通常是用户原话或更具体的那条）。
    """
    STOP = {"a", "an", "the", "of", "with", "and", "on", "in", "to", "at", "by"}
    kept, keys, fam_n, keys_info = [], [], {}, []
    for t in items:
        t = str(t).strip()
        if not t:
            continue
        k = re.sub(r"[^a-z0-9 ]", " ", t.lower())
        k = " ".join(k.split())
        if not k:
            continue
        if k in keys:
            continue
        toks = [w for w in k.split() if w not in STOP]
        head = toks[0] if toks else k
        # 同族编号：首词 + 所有"包含关系"的邻居
        fam = {head}
        for o, ohead in keys_info:
            if ohead == head or o in k or k in o:
                fam.add(ohead)
        # 合并这些族的计数
        total = sum(fam_n.get(f, 0) for f in fam)
        if total >= cap:
            continue
        for f in fam:
            fam_n[f] = fam_n.get(f, 0) + 1
        kept.append(t)
        keys.append(k)
        keys_info.append((k, head))
    return kept


# --------------------------------------------------------------------------- #
# V1.1.6_noconflict · 生成端去矛盾
#   用户 2026-11-25 原话：「让生成端生成的不矛盾」。
#   树产出六块之后、组装整串之前先自洽，下游清洗只当兜底。
#   四类实测矛盾：景别互斥 / 原文没提的发色 / 纸面媒材+现实场景 / 坐与躺。
#   每条规则独立函数，便于单测（test_conflicts.py）。
# --------------------------------------------------------------------------- #
# 景别（framing）：同一串只留 1 个。角度词（eye-level / low angle / high angle）
# 不是景别，不在表里，所以不受影响。
_SHOT_PATTERNS = (
    ("extreme close-up", re.compile(r"\bextreme\s+close-?up\b", re.I)),
    ("medium close-up", re.compile(r"\bmedium\s+close-?up\b", re.I)),
    ("close-up", re.compile(r"\bclose-?up\b|\bcloseup\b", re.I)),
    ("medium wide shot", re.compile(r"\bmedium[-\s]+wide\s+shot\b", re.I)),
    ("cowboy shot", re.compile(r"\b(?:cowboy|american)\s+shot\b", re.I)),
    ("full body", re.compile(r"\bfull[-\s]?(?:body|shot)\b", re.I)),
    ("wide shot", re.compile(r"\b(?:wide|long|establishing)\s+shot\b", re.I)),
    ("medium shot", re.compile(r"\bmedium\s+shot\b", re.I)),
    ("upper body", re.compile(r"\bupper\s+body\b", re.I)),
)
# 中文原文里明确写的景别（优先级最高）；从前往后找，取**最先出现**的那个
_SHOT_ZH = (
    ("大特写", "extreme close-up"),
    ("中近景", "medium close-up"),
    ("近景", "medium close-up"),
    ("特写", "close-up"),
    ("中景", "medium shot"),
    ("全景", "wide shot"),
    ("远景", "wide shot"),
    ("全身", "full body"),
    ("半身", "upper body"),
)

# 发色/长相颜色：英文词 -> 中文里**同义**说法（只收毛发/眼睛类，避免
# 「水粉」被当成 pink、「白裙」被当成白发 —— 用户实测的假阳性）
_HAIR_COLORS = {
    "blonde": ("金发", "金色头发", "浅金"),
    "blond": ("金发", "金色头发", "浅金"),
    "brunette": ("棕发", "褐发", "栗色头发"),
    "yellow": ("黄发", "黄色头发", "黄瞳", "黄眼"),
    "pink": ("粉发", "粉色头发", "粉毛", "粉瞳"),
    "blue": ("蓝发", "蓝色头发", "蓝瞳", "蓝眼", "蓝色眼睛"),
    "green": ("绿发", "绿色头发", "绿瞳", "绿眼"),
    "white": ("白发", "白色头发", "白毛"),
    "black": ("黑发", "黑色头发", "黑瞳", "黑眼"),
    "red": ("红发", "红色头发", "红瞳", "红眼"),
    "purple": ("紫发", "紫色头发", "紫瞳", "紫眼"),
    "orange": ("橙发", "橘发", "橙色头发"),
    "brown": ("棕发", "褐发", "栗色"),
    "golden": ("金发", "金色头发", "金色眼睛"),
    "silver": ("银发", "银白", "银色头发"),
    "grey": ("灰发", "灰色头发", "银灰"),
    "gray": ("灰发", "灰色头发", "银灰"),
    "cyan": ("青发", "青色头发"),
    "teal": ("青发", "青色头发"),
    "magenta": ("品红发", "洋红发"),
    "navy": ("藏青发", "深蓝发"),
}

# 纸面媒材（⑤画风）：这些画风的"环境"就是纸/画布，不该再叠现实场景
_PAPER_MEDIA_RE = re.compile(
    r"\b(?:gouache|watercolou?r|water[-\s]?color|acrylic|pastel|crayon|"
    r"colou?red\s+pencil|pencil|charcoal|ink|paper|marker)\b", re.I)
_SURFACE_RE = re.compile(
    r"^\s*(?:plain|blank|white|paper)\b.*\bbackground\b", re.I)

# 原文出现这些词 -> 画面要的是现实场景（不是一张空纸）
_SCENE_ZH = ("泳池", "水池", "泳馆", "海边", "海滩", "沙滩", "海边",
             "街道", "街头", "房间", "卧室", "客厅", "厨房", "教室",
             "浴室", "森林", "树林", "草地", "公园", "天空", "城市",
             "广场", "商店", "室内", "室外", "床上", "床", "沙发",
             "椅子", "浴缸", "浴池", "餐厅", "咖啡厅")
_SCENE_EN = ("pool", "street", "room", "beach", "forest", "garden",
             "classroom", "bedroom", "indoor", "outdoor", "city", "park")

# 姿态互斥：sitting 与 lying/reclining 并存时保留 sitting（原文「躺坐」按坐处理）
_SIT_RE = re.compile(r"\b(?:sits?|sitting)\b", re.I)
_LIE_RE = re.compile(
    r"\b(?:lies?|lying)\b|\breclining\b|\bon\s+back\b|"
    r"\bon\s+(?:her|his|their|its)\s+back\b|\bon\s+stomach\b", re.I)


def _shot_kind(tag):
    """tag 属于哪种景别；不是景别返回 None。"""
    t = str(tag or "").strip()
    for kind, rx in _SHOT_PATTERNS:
        if rx.search(t):
            return kind
    return None


def _src_shot_kind(src):
    """中文原文里明确写的景别（最先出现的那个）；没写返回 None。"""
    s = str(src or "")
    best = None
    for zh, kind in _SHOT_ZH:
        pos = s.find(zh)
        if pos < 0:
            continue
        if best is None or pos < best[0]:
            best = (pos, kind)
    return best[1] if best else None


def _fix_camera(blk, src=""):
    """景别只留 1 个：原文明确写的 > 镜头块第一个 > 其余删除。

    角度词（eye-level / low angle / high angle）不是景别，保持原样。
    """
    logs = []
    found = []          # (块名, 下标, tag, 景别)
    for k in BL:
        for i, t in enumerate(blk.get(k) or []):
            kind = _shot_kind(t)
            if kind:
                found.append((k, i, str(t), kind))
    if len(found) <= 1:
        return blk, logs
    keep = None
    src_kind = _src_shot_kind(src)
    if src_kind:
        for f in found:
            if f[3] == src_kind:
                keep = f
                break
    if keep is None:
        for f in found:
            if f[0] == "镜头":
                keep = f
                break
    if keep is None:
        keep = found[0]
    removed = [f for f in found if f is not keep]
    # 按块、按下标倒序删，避免同名 tag 误删 kept
    for k in BL:
        idxs = sorted((f[1] for f in removed if f[0] == k), reverse=True)
        for i in idxs:
            if 0 <= i < len(blk.get(k) or []):
                del blk[k][i]
    blknames = []
    for k, _i, _t, _kind in removed:
        if k not in blknames:
            blknames.append(k)
    rtags = [f[2] for f in removed]
    joined = ("、".join(rtags) if len(rtags) > 2
              else " 与 ".join(rtags))
    logs.append("%s %s 冲突 -> 保留 %s"
                % ("、".join(blknames), joined, keep[2]))
    return blk, logs


def _colors_in(tag):
    """tag 里出现的颜色词（英文词边界；下划线/连字符当空格）。"""
    tl = " " + re.sub(r"[_\-]+", " ", str(tag).lower()) + " "
    out = []
    for c in _HAIR_COLORS:
        if re.search(r"(?<![a-z])" + re.escape(c) + r"(?![a-z])", tl):
            if c not in out:
                out.append(c)
    return out


def _color_mentioned(color, src):
    """原文（描述+外接文本）里提到过这个颜色吗（英文词或中文同义说法）。"""
    s = str(src or "").lower()
    if re.search(r"(?<![a-z])" + re.escape(color) + r"(?![a-z])", s):
        return True
    return any(k in s for k in _HAIR_COLORS.get(color, ()))


def _fix_hair_color(blk, src=""):
    """原文没提的发色/颜色，从 ①角色 里删掉（V1.1.4 的规则扩展到发色）。

    背景：树会补 blonde / brunette / red hair 这类原文没有的发色。
    注意只删带颜色词的 tag；"long hair" 这类无颜色的不动。
    """
    logs = []
    vals = list(blk.get("角色") or [])
    if not vals:
        return blk, logs
    keep = []
    for t in vals:
        bad = [c for c in _colors_in(t) if not _color_mentioned(c, src)]
        if bad:
            logs.append("角色 %s（原文未提 %s）-> 删"
                        % (t, "/".join(bad)))
            continue
        keep.append(t)
    blk["角色"] = keep
    return blk, logs


def _is_surface(tag):
    return bool(_SURFACE_RE.search(str(tag or "")))


def _src_scene_word(src):
    s = str(src or "")
    low = s.lower()
    for z in _SCENE_ZH:
        if z in s:
            return z
    for w in _SCENE_EN:
        if re.search(r"(?<![a-z])" + w + r"(?![a-z])", low):
            return w
    return ""


def _fix_env_conflict(blk, src=""):
    """纸面媒材（水粉/水彩…）不许既"空纸背景"又"现实场景"。

    规则：⑤是纸面媒材，且 ④有现实场景（或原文明确要场景）-> 删 plain paper background。
    反之若原文只要纸面（没有场景），保留 paper background，不加场景。
    """
    logs = []
    env = list(blk.get("环境") or [])
    if not env:
        return blk, logs
    style_low = " ".join(str(t) for t in (blk.get("画风") or [])).lower()
    if not _PAPER_MEDIA_RE.search(style_low):
        return blk, logs
    surface = [t for t in env if _is_surface(t)]
    if not surface:
        return blk, logs
    scene = [t for t in env if not _is_surface(t)]
    scene_zh = _src_scene_word(src)
    if not scene and not scene_zh:
        return blk, logs
    blk["环境"] = [t for t in env if not _is_surface(t)]
    where = ("、".join(scene[:3]) if scene else ("原文「%s」" % scene_zh))
    logs.append("环境 %s 与真实场景 %s 冲突 -> 删 %s（画风是纸面媒材）"
                % ("、".join(surface), where, "、".join(surface)))
    return blk, logs


def _fix_pose(blk, src=""):
    """sitting 与 lying down / lying 并存时保留 sitting，删 lying 类 tag。"""
    logs = []
    sits, lies = [], []
    for k in BL:
        for t in (blk.get(k) or []):
            if _SIT_RE.search(str(t)):
                sits.append((k, str(t)))
            elif _LIE_RE.search(str(t)):
                lies.append((k, str(t)))
    if not sits or not lies:
        return blk, logs
    keep = sits[0][1]
    lyings = {t for _k, t in lies}
    for k in BL:
        blk[k] = [t for t in (blk.get(k) or []) if str(t) not in lyings]
    for k, t in lies:
        logs.append("%s %s 与 %s 冲突 -> 保留 %s" % (k, t, keep, keep))
    return blk, logs


def _dedupe_conflicts(blocks, src=""):
    """生成端去矛盾：树产出的六块先自洽，再组装整串。

    输入：六块 dict（{块名: [英文 tag, ...]}），src = 原文（描述+外接文本）
    输出：(清理后的六块, 清理日志列表)。日志每条一条人话，调用方加 🧹 打印。
    每条规则独立、可单测；单条失败不影响其他规则，也不会中断主流程。
    """
    blk = {k: list(v or []) for k, v in (blocks or {}).items()}
    for k in BL:
        blk.setdefault(k, [])
    logs = []
    for fn in (_fix_camera, _fix_hair_color, _fix_env_conflict, _fix_pose):
        try:
            blk, lg = fn(blk, src)
            logs.extend(lg or [])
        except Exception as e:      # 规则是"减冲突"，坏了也不许拖垮主流程
            logs.append("⚠️ %s 失败：%s" % (fn.__name__, e))
    return blk, logs


# --------------------------------------------------------------------------- #
# V1.1.6_light · 光影 / 质感 / 氛围 的中文关键词映射与自动补全
#
# 用户 2026-11-25 实测原话：
#   「输出的并未有内容上的丰富和创作，而是给原提示词添加长度，元素还是那么几个」
# 根因：树只把 ② 服装摊开写细节；原文里的「光影复杂/光影分明/质感逼真」没有任何
#       一条落到 ⑤，环境也只有 swimming pool / underwater light rays 两个孤词。
#
# 这一层不改六块、不改顺序，只在**分块之后、组装之前**做三件事：
#   ① 光/质感（中文关键词表）-> ⑤ 画风块，排画风词之前，画风仍在整串最末
#   ② 环境/氛围（水面细节、背景层次）-> ④ 环境（仅「自动丰富」）
#   ③ 人物状态/湿感（湿发、水珠、皮肤反光）-> ① 角色（仅「自动丰富」）
# 补全遵守「原文硬约束」：原文已有的不重复；特写不补远景；没水的地方不补湿感。
# 纯规则、零模型调用；表放模块级，便于 test_light.py 固定输入单测。
# --------------------------------------------------------------------------- #

# 水景判定：有这些词才允许补 caustics / 水波 / 湿感（干房间补水珠 = 冲突）
_WATER_RE = re.compile(
    r"泳池|水池|水面|水下|水波|波光|水光|游泳圈|游泳|泳装|海边|海滩|"
    r"湖面|湖里|河里|浴缸|淋浴|雨水|雨中|海域")

# (规则名, 中文关键词, 英文 tag)
# 顺序有意义：先对比/轮廓，再柔光/体积光/阳光/阴影，水景光最后统一加。
LIGHT_RULES = (
    ("contrast", ("光影复杂", "光影分明", "强对比", "高对比", "明暗对比",
                  "对比强烈", "光暗对比", "明暗交界"),
     ("dramatic lighting", "high contrast lighting", "hard light", "cast shadows")),
    ("rim", ("逆光", "侧逆光", "轮廓光", "边缘光", "背光"),
     ("backlight", "rim light")),
    ("soft", ("柔和光", "柔光", "漫射光", "光线柔和", "柔和的光"),
     ("soft diffused light", "even lighting")),
    ("volumetric", ("光柱", "丁达尔", "体积光", "光束"),
     ("god rays", "volumetric lighting")),
    ("sun", ("阳光", "日光", "晴天", "阳光直射"),
     ("sunbeams", "dappled light")),
    ("shadow", ("阴影", "投影", "影子"),
     ("cast shadows", "deep shadows")),
    ("glow", ("发光", "辉光", "霓虹", "光晕"),
     ("glow", "bloom")),
    ("bokeh", ("背景虚化", "浅景深", "散景"),
     ("shallow depth of field", "bokeh")),
    ("quality", ("质感逼真", "质感真实", "写实", "逼真", "照片级",
                 "摄影感", "细节丰富", "精细质感", "材质真实"),
     ("realistic texture", "detailed surface", "crisp rendering")),
    ("air", ("空气感", "雾气", "薄雾", "水汽", "湿气", "朦胧", "烟尘"),
     ("atmospheric haze", "moisture in air")),
)

# 光类预算：映射来的最多 4 条（对比/轮廓/水景光），环境光另加 2 条，
# 主光方向/亮暗分布 2 条 —— 保证「光与影」这一层 >=4 且不无限堆。
_LIGHT_CAP = 4
_WATER_CAP = 2
_ENV_LIGHT = 2
_ENV_CAP = 5
_WET_CAP = 5
_FG_CAP = 3
_MOMENT_CAP = 3
CLOTH_CAP = 8           # 同一件衣服最多 8 个细节 tag（用户 2026-11-25 定）
TAG_BUDGET_MAX = 45     # 自动丰富整串 30~45 个 tag（超了从最大块裁，保护补全词）
TAG_BUDGET_MIN = 30

# --------------------------------------------------------------------------- #
# V1.1.6_wardrobe · ② 服装块的「价值排序白名单」
#
# 用户 2026-11-25 实测：自动丰富时树把 ② 塞满 8 个，里面常是
#   `lace trim detail` / `metallic sheen` / `glossy finish` 这类对画面贡献低的
#   装饰词，把光/肤色/湿感的额度挤掉了。
#
# 三档（模块级常量 + 纯函数，便于 test_wardrobe.py 固定输入单测）：
#   高 = 服装类型/结构、穿着状态、**原文提到的**颜色   -> 优先保留
#   中 = 材质、纹样、原文未提的颜色                    -> 低价值删完仍超 8 才删（从末尾）
#   低 = 装饰词（蕾丝边/金属光泽/亮面/褶边/刺绣/亮片/珠饰/扣饰/拉链）-> 先删
# 原文明确提到的低价值词**不删**（原文写"蕾丝"就保留 lace trim）——原文硬约束。
# --------------------------------------------------------------------------- #

# 高价值：服装类型与结构 + 穿着状态（整词匹配，避免 top 命中 laptop、lace 命中 palace）
WARDROBE_HIGH = (
    # 类型 / 结构
    "bikini", "swimsuit", "one-piece", "one piece", "monokini", "bodysuit",
    "leotard", "swimwear", "top", "bottoms", "bottom", "straps", "strap",
    "side tie", "side ties", "tie side", "tie sides", "neckline", "halter",
    "bandeau", "triangle", "armhole", "backless", "cutout",
    # 穿着状态
    "wet fabric", "clinging fabric", "clinging", "sheer", "translucent",
    "tight", "see-through", "draped", "drape",
)

# 中价值：材质 + 纹样
WARDROBE_MID = (
    "fabric", "chiffon", "nylon", "cotton", "satin", "silk", "mesh", "lycra",
    "spandex", "velvet", "denim", "leather", "knit", "terry cloth",
    "polka dot", "polka dots", "striped", "stripes", "floral", "plaid",
    "checkered", "gingham", "pattern", "print", "textured", "texture",
)

# 低价值：装饰词（自动丰富时优先剔除；原文点名的除外）
WARDROBE_LOW = (
    "lace trim", "lace", "ruffle", "ruffles", "frill", "frills",
    "metallic sheen", "metallic", "glossy finish", "glossy", "sheen",
    "embroidery", "embroidered", "sequins", "sequin", "beadwork", "beads",
    "bead", "buckle detail", "buckle", "zipper detail", "zipper",
    "studs", "rivets",
)

# 英文颜色词（原文提到的颜色算高价值，没提到的颜色算中价值）
WARDROBE_COLORS = (
    "red", "pink", "white", "black", "blue", "green", "yellow", "purple",
    "orange", "gold", "silver", "brown", "beige", "cream", "navy", "cyan",
    "magenta", "grey", "gray", "teal", "coral", "ivory", "maroon",
    "lavender", "mint", "peach",
)

# 颜色中文同义词：原文命中即「提到了这个颜色」（英文原文也认，见 _wb_color_mentioned）
_WB_COLOR_ZH = {
    "red": ("红",), "pink": ("粉", "桃红"), "white": ("白",), "black": ("黑",),
    "blue": ("蓝",), "green": ("绿",), "yellow": ("黄",), "purple": ("紫",),
    "orange": ("橙", "橘"), "gold": ("金",), "silver": ("银",),
    "brown": ("棕", "褐"), "beige": ("米色", "米白"), "cream": ("奶白", "奶油"),
    "navy": ("藏青", "海军蓝"), "cyan": ("青",), "grey": ("灰",), "gray": ("灰",),
    "teal": ("蓝绿",), "coral": ("珊瑚",), "ivory": ("象牙",),
    "maroon": ("酒红",), "lavender": ("薰衣草", "淡紫"), "mint": ("薄荷",),
    "peach": ("蜜桃", "桃色"), "magenta": ("洋红",),
}

# 低价值词 <-> 中文：原文点了中文名就不许删（用户规则 2 的「原文保护」）
_WB_LOW_ZH = (
    (("lace",), ("蕾丝", "花边", "镂空花边")),
    (("metallic", "sheen"), ("金属", "金属光泽", "金属质感", "反光")),
    (("glossy",), ("亮面", "亮光", "光泽", "漆面")),
    (("ruffle", "frill"), ("荷叶边", "褶边", "皱边", "木耳边")),
    (("embroidery", "embroidered"), ("刺绣", "绣花", "绣片")),
    (("sequins", "sequin"), ("亮片", "闪光片")),
    (("beadwork", "beads", "bead"), ("珠饰", "珠子", "串珠")),
    (("buckle",), ("扣饰", "搭扣", "皮带扣", "金属扣")),
    (("zipper",), ("拉链",)),
    (("studs", "rivets"), ("铆钉",)),
)

# 中价值词 <-> 中文：原文点名的材质/纹样同样受保护（原文硬约束）
_WB_MID_ZH = (
    (("fabric",), ("面料", "布料", "织物", "布")),
    (("chiffon",), ("雪纺",)),
    (("nylon",), ("尼龙",)),
    (("cotton",), ("棉", "棉质")),
    (("satin",), ("缎面", "缎子")),
    (("silk",), ("丝绸", "真丝", "丝质")),
    (("mesh",), ("网纱", "网眼", "网格")),
    (("velvet",), ("天鹅绒", "丝绒")),
    (("denim",), ("牛仔",)),
    (("leather",), ("皮革", "皮质")),
    (("knit",), ("针织",)),
    (("polka dot", "polka dots"), ("波点", "圆点")),
    (("striped", "stripes"), ("条纹",)),
    (("floral",), ("碎花", "花卉")),
    (("plaid",), ("格纹", "格子")),
    (("checkered",), ("棋盘格", "方格")),
    (("pattern", "print"), ("花纹", "图案", "印花")),
)

# 腾出额度后的补词池（用户规则 3）：光/影 -> ⑤，肤色细节 / 湿感 -> ①
_WB_REFILL_WET = (
    ("光", "warm rim light on the shoulder"),
    ("肤色", "skin shading"),
    ("湿感", "water droplets on skin"),
    ("肤色", "collarbone highlight"),
    ("光", "soft shadow gradient on skin"),
    ("肤色", "wet skin highlights"),
)
# 干场景不凭空补水珠：湿感换成肤色细节
_WB_REFILL_DRY = (
    ("光", "warm rim light on the shoulder"),
    ("肤色", "skin shading"),
    ("肤色", "collarbone highlight"),
    ("光", "soft highlight on bare skin"),
    ("肤色", "natural skin tone variation"),
    ("肤色", "soft skin texture"),
)


def _light_hits(src):
    """原文 -> [(tag, 规则名, 命中的中文词)]，保持表顺序；水景光按需追加。"""
    s = str(src or "")
    hits = []
    for key, kws, tags in LIGHT_RULES:
        for kw in kws:
            if kw in s:
                for t in tags:
                    hits.append((t, key, kw))
                break
    # 水景 + 任何光/水线索 -> 水面折射光（没有水的地方绝不加）
    if _WATER_RE.search(s):
        _water_cue = [k for k in ("水面", "水下", "水波", "波光", "水光",
                                  "阳光", "日光", "光线", "光影") if k in s]
        if _water_cue or hits:
            for t in ("caustics", "refracted sunlight", "water reflections"):
                hits.append((t, "water", _water_cue[0] if _water_cue else "水景"))
    return hits


def detect_light_tags(text):
    """中文原文 -> (英文光/质感 tag 列表, 命中证据列表)；去重、保序、不臆造。

    预算：光影映射 <=4 条，水景光 <=1 条，质感 <=3 条；超出部分不取，
    保证「光与影」这一层 >=4 条但不无限堆。
    """
    hits = _light_hits(text)
    tags, seen = [], set()
    light_n, water_n, quality_n = 0, 0, 0
    for t, key, kw in hits:
        k = str(t).strip().lower()
        if not k or k in seen:
            continue
        if key == "quality":
            if quality_n >= 3:
                continue
            quality_n += 1
        elif key == "water":
            if water_n >= _WATER_CAP:
                continue
            water_n += 1
        else:
            if light_n >= _LIGHT_CAP:
                continue
            light_n += 1
        seen.add(k)
        tags.append(t)
    return tags, hits


def env_light_tags(text):
    """至少 2 个环境光词：水景给水面反射光，其它给环境光/反弹光。"""
    if _WATER_RE.search(str(text or "")):
        return ["reflected light on water", "shimmering water reflections"]
    return ["ambient light", "bounce light"]


def light_design_tags(text, shot=None):
    """主光方向 + 亮暗分布（对应中文模式的「暖光从右上方、左侧脸在冷影里」）。

    没有原文依据时自选一套**自洽**的打光（右上方暖主光 + 左侧冷阴影），
    这是丰富层允许的"补画面"，但绝不改原文的景别与场景。
    """
    src = str(text or "")
    close = shot in ("extreme close-up", "close-up", "medium close-up")
    if _WATER_RE.search(src):
        out = ["warm key light from upper right", "cool shadows on the left side",
               "warm light on shoulder and collarbone", "highlights on wet hair"]
        if _ICECREAM_RE.search(src):
            out.append("light catching melting ice cream")
        if not close:
            out.append("warm highlights against cool shadows")
    else:
        out = ["key light from upper left", "soft shadows on the opposite side",
               "warm light on face and shoulder"]
    return out


def _new_only(items, existing):
    """去掉原文/六块里已经有的（大小写归一 + 词集包含，不按字面顺序）。

    例：已有 `wet skin glistening`，就不再加 `glistening skin`（词集是子集）。
    """
    ex = {str(x).strip().lower() for x in (existing or ())}
    out = []
    for t in items:
        k = str(t).strip().lower()
        if not k or k in ex:
            continue
        if any(k in e for e in ex):
            continue
        ks = set(k.split())
        if any(ks <= set(e.split()) for e in ex):
            continue
        out.append(t)
    return out


def atmosphere_tags(text, shot=None, existing=()):
    """环境/背景层次：水景给水面细节+水下光斑+背景深度；特写不补远景。"""
    src = str(text or "")
    close = shot in ("extreme close-up", "close-up", "medium close-up")
    if _WATER_RE.search(src):
        out = ["water surface ripples", "underwater light shafts",
               "blurred water background", "background depth"]
        if not close:
            out.append("distant pool edge")
    else:
        out = ["background depth", "layered background", "ambient shadows"]
    return _new_only(out, existing)[:_ENV_CAP]


def foreground_tags(text, existing=()):
    """前景/水面细节：水花、前景水面反光（不凭空加冰/道具）。"""
    src = str(text or "")
    if _WATER_RE.search(src):
        out = ["foreground water reflections", "water splashes", "rippling foreground water"]
    else:
        out = ["foreground depth", "out-of-focus foreground"]
    return _new_only(out, existing)[:_FG_CAP]


def wetness_tags(text, existing=()):
    """人物湿感/材质：只在水景里补，干场景补水珠就是与原文冲突。"""
    if not _WATER_RE.search(str(text or "")):
        return []
    out = ["wet hair strands", "water droplets on skin", "glistening skin"]
    return _new_only(out, existing)[:_WET_CAP]


_SMEAR_RE = re.compile(r"涂抹|抹开|抹|涂")
_ICECREAM_RE = re.compile(r"冰淇淋|雪糕|甜筒|冰激凌")


def moment_tags(text, existing=()):
    """瞬间状态：涂抹/冰淇淋 -> 「正在抹」「将滴未滴」，对应中文模式的瞬时感。"""
    src = str(text or "")
    out = []
    if _ICECREAM_RE.search(src) and _SMEAR_RE.search(src):
        out += ["ice cream mid-smear", "melting ice cream"]
    elif _ICECREAM_RE.search(src):
        out += ["melting ice cream"]
    elif _SMEAR_RE.search(src):
        out += ["mid-motion"]
    return _new_only(out, existing)[:_MOMENT_CAP]


def _wb_hit(tag, token):
    """tag 里是否**整词**含 token（避免 top 命中 laptop、lace 命中 palace）。"""
    t = str(token or "").strip().lower()
    if not t:
        return False
    return bool(re.search(r"(?<![a-z])" + re.escape(t) + r"(?![a-z])",
                          str(tag or "").lower()))


def _wb_any(tag, tokens):
    return any(_wb_hit(tag, x) for x in tokens)


def _wb_zh_hit(src, kws):
    """原文是否出现这些中文词（原文保护用；不做分词，只做子串命中）。"""
    s = str(src or "")
    return any(str(k) and str(k) in s for k in (kws or ()))


def wardrobe_color_of(tag):
    """tag 里提到的英文颜色（取白名单里第一个）；没有返回 ""。"""
    for c in WARDROBE_COLORS:
        if _wb_hit(tag, c):
            return c
    return ""


def _wb_color_mentioned(color, src):
    """原文是否提到这个颜色（中文同义词或英文原词）。"""
    c = str(color or "").strip().lower()
    if not c:
        return False
    if _wb_zh_hit(src, _WB_COLOR_ZH.get(c) or ()):
        return True
    return _wb_hit(src, c)


def wardrobe_protected(tag, src=""):
    """原文明确提到的词 -> True（低/中价值都不许删；含原文提到的颜色）。

    用户规则：「原文写蕾丝就保留 lace trim」——原文硬约束优先于价值排序。
    """
    k = str(tag or "").strip().lower()
    if not k:
        return False
    for toks, zhs in (_WB_LOW_ZH + _WB_MID_ZH):
        if _wb_any(k, toks) and _wb_zh_hit(src, zhs):
            return True
    c = wardrobe_color_of(k)
    return bool(c and _wb_color_mentioned(c, src))


def classify_wardrobe(tag, src=""):
    """单个服装 tag -> (档位, 依据)。档位 ∈ {"高", "中", "低"}。

    判定顺序（低优先，保证 ② 里不残留装饰词）：
      低 -> 高 -> 原文提/未提的颜色 -> 中 -> 未在白名单（保守当高，不删）
    """
    k = str(tag or "").strip().lower()
    if not k:
        return "高", "空 tag"
    if _wb_any(k, WARDROBE_LOW):
        return "低", "装饰词"
    if _wb_any(k, WARDROBE_HIGH):
        return "高", "类型/结构/穿着状态"
    c = wardrobe_color_of(k)
    if c:
        if _wb_color_mentioned(c, src):
            return "高", "原文提到的颜色（%s）" % c
        return "中", "原文未提的颜色（%s）" % c
    if _wb_any(k, WARDROBE_MID):
        return "中", "材质/纹样"
    return "高", "未在白名单（保守保留）"


def wardrobe_trim(cloth, src="", cap=CLOTH_CAP):
    """服装价值白名单：先删低价值（原文提到的除外），仍超 cap 再删中价值最末项。

    用户规则 2：
      · 低价值先删到 0~1 个（只有原文点名的才留下）；
      · 仍超上限，从**末尾**删中价值（原文点名的材质/纹样不删）；
      · 全是高价值还超上限 -> 从末尾截断（树给了太多结构词）。
    返回 (保留的服装 tag, 日志列表)；纯函数，便于 test_wardrobe.py 单测。
    """
    items = [str(t).strip() for t in (cloth or []) if str(t).strip()]
    n0 = len(items)
    logs = []
    kept = []
    for t in items:
        lvl, why = classify_wardrobe(t, src)
        if lvl == "低":
            if wardrobe_protected(t, src):
                kept.append(t)
                logs.append("👗 服装白名单：保留 %s（低价值，但原文提到）" % t)
            else:
                logs.append("👗 服装白名单：删 %s（低价值）" % t)
            continue
        kept.append(t)
    # 仍超上限：从末尾删中价值（原文点名的除外）
    if len(kept) > int(cap):
        for i in range(len(kept) - 1, -1, -1):
            if len(kept) <= int(cap):
                break
            if classify_wardrobe(kept[i], src)[0] == "中" \
                    and not wardrobe_protected(kept[i], src):
                logs.append("👗 服装白名单：删 %s（中价值，超上限 %d）"
                            % (kept[i], int(cap)))
                kept.pop(i)
    # 还超：只能截断高价值（树的结构词给太多）
    if len(kept) > int(cap):
        for t in kept[int(cap):]:
            logs.append("👗 服装白名单：删 %s（高价值，但超上限 %d）"
                        % (t, int(cap)))
        kept = kept[:int(cap)]
    if len(kept) != n0:
        logs.append("服装克制（白名单）%d -> %d（同一件衣服最多 %d 个细节）"
                    % (n0, len(kept), int(cap)))
    return kept, logs


def wardrobe_refill_tags(src="", existing=(), n=0):
    """服装白名单腾出的额度 -> 光/影、肤色细节、湿感（按序取，不重复补）。

    返回 [(类别, tag)]；类别 ∈ {"光","肤色","湿感"}，"光" 由调用方排进 ⑤ 画风块
    （画风词之前），其余进 ① 角色。干场景不凭空补水珠（换成肤色细节）。
    """
    if int(n or 0) <= 0:
        return []
    pool = (_WB_REFILL_WET if _WATER_RE.search(str(src or ""))
            else _WB_REFILL_DRY)
    ex = {str(x).strip().lower() for x in (existing or ())}
    out = []
    for kind, tag in pool:
        if len(out) >= int(n):
            break
        if _new_only([tag], ex):
            out.append((kind, tag))
            ex.add(str(tag).strip().lower())
    return out


def enrich_picture(blk, src="", mode="自动丰富"):
    """自动补全画面（原地改 blk），返回 (光/质感 tag 列表, 日志列表, 补词列表)。

    · 光/质感/主光方向/亮暗分布：两种模式都补（原文说了就必须有对应英文）；
    · 环境层次、前景、人物湿感、瞬间状态：只在「自动丰富」补；
    · 光 tag 不在这里写进 ⑤ —— 调用方要把它们排在画风词之前、画风仍在最末。
    · 第三个返回值 = 本次补进去的**受保护 tag**（整串超 45 时不许被裁掉）。
    """
    logs = []
    src = str(src or "")
    auto = _mode(mode) == "自动丰富"
    shot = _src_shot_kind(src)
    existing = {str(t).strip().lower() for k in BL for t in (blk.get(k) or [])}
    added = []

    light, _hits = detect_light_tags(src)
    light = _new_only(light, existing)
    if auto and _hits:
        # 主光方向 + 亮暗分布（2 条） + 环境光（至少 2 条），与映射词去重
        light = _new_only(
            list(light) + light_design_tags(src, shot=shot) + env_light_tags(src),
            existing)
    if light:
        added.extend(light)
        logs.append("光影/质感 +%d：%s" % (len(light), "、".join(light)))

    if auto:
        env_add = atmosphere_tags(src, shot=shot, existing=existing)
        if env_add:
            blk.setdefault("环境", []).extend(env_add)
            existing.update(str(t).lower() for t in env_add)
            added.extend(env_add)
            logs.append("环境/背景层次 +%d：%s" % (len(env_add), "、".join(env_add)))
        fg_add = foreground_tags(src, existing)
        if fg_add:
            blk.setdefault("环境", []).extend(fg_add)
            existing.update(str(t).lower() for t in fg_add)
            added.extend(fg_add)
            logs.append("前景/水面细节 +%d：%s" % (len(fg_add), "、".join(fg_add)))
        wet_add = wetness_tags(src, existing)
        if wet_add:
            blk.setdefault("角色", []).extend(wet_add)
            existing.update(str(t).lower() for t in wet_add)
            added.extend(wet_add)
            logs.append("人物状态与湿感 +%d：%s" % (len(wet_add), "、".join(wet_add)))
        mom_add = moment_tags(src, existing)
        if mom_add:
            blk.setdefault("动作", []).extend(mom_add)
            existing.update(str(t).lower() for t in mom_add)
            added.extend(mom_add)
            logs.append("瞬间状态 +%d：%s" % (len(mom_add), "、".join(mom_add)))

    # 服装白名单（仅自动丰富）：先按价值排序删装饰词（原文点名的除外），
    # 仍超 8 个再删中价值最末项；腾出的额度补给光/影、肤色细节、湿感。
    # 「仅处理原文」不许删原文已有的服装，所以不受此限。
    if auto:
        cloth = list(blk.get("衣着") or [])
        kept, _wlogs = wardrobe_trim(cloth, src, CLOTH_CAP)
        blk["衣着"] = kept
        logs.extend(_wlogs)
        freed = len(cloth) - len(kept)
        if freed > 0:
            _ref = wardrobe_refill_tags(src, existing, freed)
            _got = {}
            for _kind, _tag in _ref:
                if _kind == "光":
                    if _tag not in light:
                        light.append(_tag)
                else:
                    blk.setdefault("角色", []).append(_tag)
                    added.append(_tag)
                existing.add(str(_tag).strip().lower())
                _got.setdefault(_kind, []).append(_tag)
            if _got:
                logs.append("👗 服装腾出 %d 个额度 -> %s"
                            % (freed, "；".join(
                                "%s +%d（%s）" % (k, len(v), "、".join(v))
                                for k, v in _got.items())))
            else:
                logs.append("👗 服装腾出 %d 个额度 -> 无可补词（都是已有词，未补）"
                            % freed)
    return light, logs, added


def _budget_trim(parts, style, protect=(), anchor=(), cap=TAG_BUDGET_MAX):
    """整串预算：非画风 tag + 画风 tag 超过 cap 时，从**未受保护**的尾部删。

    受保护三层：
      · protect：本次光/环境/湿感补全词 + 画风词（验收项，不许裁）
      · anchor ：原文词库切出的英文锚点（pool / bikini / ice cream …），
                 命中即保护 —— 否则「原文有的必须有」会被预算裁掉
      · 景别词（镜头块）永远保护，避免整串没有景别
    返回 (保留的 parts, 被删列表)。纯函数，便于 test_light.py 单测。
    """
    protected = {str(x).strip().lower() for x in (protect or ())}
    anchors = [str(x).strip().lower() for x in (anchor or ()) if str(x).strip()]

    def _is_anchor(k):
        for a in anchors:
            if re.search(r"(?<![a-z])" + re.escape(a) + r"(?![a-z])", k):
                return True
        return False

    keep = list(parts)
    dropped = []
    while len(keep) + len(style) > int(cap):
        idx = None
        for i in range(len(keep) - 1, -1, -1):
            t = keep[i]
            k = str(t).strip().lower()
            if k in protected or _is_anchor(k) or _shot_kind(t) is not None:
                continue
            idx = i
            break
        if idx is None:
            break
        dropped.append(keep.pop(idx))
    return keep, dropped


TAG = "[AnimaPromptWriter]"

# 本插件起的 llama-server 都挂这个别名，清理残留时**只认它**。
#
# ⚠️ 为什么必须有个自己的记号（实测事故）：
#   原来按"命令行里含这个模型的文件名"来挑残留 —— 而**别的程序可能用的是同一个 gguf**。
#   本机实测：DSH 的本地模型路由（llama-server --models-dir …\models\LLM --port 8081）
#   它的 worker 命令行里就含 `Huihui-Qwen3-4B-…-Q4_K_M.gguf`，
#   于是节点只要选 4B，启动前那一步就会把**别人的进程**杀掉。
#   挂上自己的别名后，"清残留"退化成"只清自己起的"，误伤问题从原理上消失。
MARK = "anima-prompt-writer"

# H3 的 non_diegetic_music **不许**出现抽象情绪词（官方 4.7：只写器乐/速度/节奏/力度变化）。
# 放这里是为了只有**一份** —— 两个新节点都用它，免得各写一份然后漂移（踩坑 §22.3）。
MOOD_WORDS = ("melancholic", "sad", "emotional", "hopeful", "nostalgic", "tense",
              "joyful", "mood", "feeling", "atmosphere", "poignant", "uplifting")


# 圈号 -> 纯块名。⚠️ 键必须与 parse/render 的格式一致，
#    本项目在这个"键格式不一致"上栽过四次（`①角色` vs `角色`）。
RETRY_BELOW = 18

# 补漏：跑几轮、以及目标标签数。
# ⚠️ **目标数由「模式」决定** —— 用户的心智模型就是「丰富=70、简约=40」。
#    之前 TARGET_TAGS 写死 70、而 expand_zh 收下 mode 却从没用过，
#    于是选简约和选丰富跑出来一样长（这是个真 bug，不是设计）。
MODE_PLAN = {
    "仅处理原文": {
        "target": 40,
        "expand": "**不要扩写**：只把用户给的内容整理成 tag",
        "hint": "不要新增画面元素，只做整理与归类。",
        "lines": "总共 15~25 行，**最多 25 行**；同一样东西只写一次",
        "n": 420, "cap": 120,
    },
    "自动丰富": {
        "target": 70,
        "expand": "输入信息不足时把画面补完整，**中文上限 200 字**就停；"
                  "补的是**画面内容**（场景/主体/关系/证据），不是形容词",
        "hint": "先把场景、主体、动作定清楚，再补能证明这个场景存在的细节；"
                "够画了就停，别为了凑字注水。",
        "lines": "总共最多 70 行，**没有下限**：同一样东西只写一次，**重复比少更糟**",
        "n": 700, "cap": 260,
    },
}
MODE_ALIAS = {"简单": "仅处理原文", "简约": "仅处理原文",
              "丰富": "自动丰富", "模创": "自动丰富"}
MODE_ALIAS = {"简单": "仅处理原文", "简约": "仅处理原文",
              "丰富": "自动丰富", "模创": "自动丰富"}
TARGET_TAGS = MODE_PLAN["自动丰富"]["target"]   # 兜底值，实际按模式取
# ★ 2026-10-28 刀2：补漏 3 轮 -> 2 轮（每轮都是一次完整带思考的调用，太贵）
PATCH_ROUNDS = int(__import__("os").environ.get("ANIMA_PATCH_ROUNDS", "2") or 2)

# 补漏的**目标条数**怎么定：不写死 70，而是按拓展文的篇幅折算。
#
# 为什么（真模型实测）：预设里写着"丰富 = 70 个"，于是补漏会**一路填到 70** ——
#   同一个场景（46 字描述）实测拆出 55~64 个，其中一大半是"同一个东西换个说法"
#   （阳光直射／阳光穿透云层／阳光亲吻发丝；天空湛蓝／天际线清晰）。
#   而"拓展文有多长"本来就隐含了它写了多少个不同的东西。
#   密度按**实测**取 12 字/标签（固定同一份 426 字拓展文、4B：
#   首轮拆解只有 30~44 个，补漏之外并不需要更多）—— 原来的 5~9 是旧管线的数，
#   在这个场景上等于把目标定到 70，正是"填满为止"的来源。
#   目标 = 拓展字数 ÷ 12，夹在 [20, 模式目标] 之间：
#   · 拓展 426 字 -> 目标 35；拓展 579 字 -> 48；写到 1200+ 字 -> 就是模式上限 70
TAGS_PER_CHARS = 12


def _target_tags(expanded, mode):
    cap = MODE_PLAN[_mode(mode)]["target"]
    n = len(expanded or "")
    return max(20, min(cap, n // TAGS_PER_CHARS))


# 整段（综合）翻译的长度闸 —— 用户 2026-10-17：「编码器吃短句/tag混合，长难句吃力」。
# 所以整段的目标形态改成**按块顺序的短句**，长度也压下来（原来 180/220 会写出长难句）。
PARA_MAX_WORDS = 200         # 超过它 -> 重问一次（用户 2026-10-17 定：200 词）
PARA_HARD_WORDS = 220        # 重问还超 -> 按标点裁到这里


def para_from_blocks(blocks):
    """由六块英文按块序拼成一整段（块内逗号、块间句号，空块跳过）。

    这是**唯一**的英文整体形态（2026-10-28 定稿，用户：「英文不用分段了」）：
    anima 的编码器是 Qwen3-0.6B，吃 danbooru 风格 tag 逗号串；
    `(Character):` 小标题、括号（`(x)` 是权重语法）、画质头都是分布外噪声。
    模型重写的整段一律作废 —— 它必然重排块序、糊掉衣着、自带抒情。
    """
    parts = []
    for b in blocks:
        s = str(b or "").strip().strip(",").strip()
        if s:
            parts.append(s + ".")
    return " ".join(parts)


# --------------------------------------------------------------------------- #
# 输出语言：英文（默认）/ 中文（2026-10-24 用户要求）
# --------------------------------------------------------------------------- #
# 为什么要中文档：Qwen-Image-2.1 与 MOSS 的文本编码器都是**语言模型**
#（Qwen3-8B / Qwen3.5-9B），它们吃"分段 + 小标题"的中文结构化写法，
# 比一长条英文逗号 tag 更好懂。选中文时**阶段②完全不调模型**：
# 直接拿「中文tag框」按块分组，某块空就用「拓展框」的句子兜底。
SEC_ZH = [("①", "角色特征"), ("②", "服装细节"), ("③", "动作与道具"),
          ("④", "环境与背景"), ("⑤", "画风与光影"), ("⑥", "镜头与构图")]

ZH_HEAD = "【画面主体】二次元插画风格，高质量立绘"
ZH_TAIL = "【画质】高细节，高分辨率，杰作，最佳画质，精细渲染"


def build_zh_blocks(items, expanded, only=None):
    """按块分组的**中文**（六块）。「中文tag框」优先，空块用拓展文句子兜底。"""
    out = {s: [] for s in BLOCKS}
    for sym, zh in items:
        if only and sym not in only:
            continue
        out.setdefault(sym, []).append(zh)
    full = [s for s in BLOCKS if not only or s in only]
    if expanded and any(not out[s] for s in full):
        for sent in re.split(r"[。！？；\n]+", str(expanded)):
            sent = sent.strip()
            if len(sent) < 6:
                continue
            for s2, kws in _BLK_KW:
                if s2 in full and not out.get(s2) and any(k in sent for k in kws):
                    out[s2].append(sent)
                    break
    return {s: out.get(s, []) for s in BLOCKS}


def build_zh_whole(blocks):
    """结构化中文整段：画面主体 → ①..⑥ → 画质。空块跳过（顺序即优先级）。"""
    lines = [ZH_HEAD + "。"]
    for sym, label in SEC_ZH:
        items = [x for x in blocks.get(sym, []) if x]
        if items:
            lines.append("【%s】%s。" % (label, "，".join(items)))
    lines.append(ZH_TAIL + "。")
    return "\n".join(lines)


def resplit_sentences(t, max_words=10):
    """把"逗号一路到底"的长句**按逗号重新断句**，每句 ≤ max_words 词。

    为什么必须由代码做（用户 2026-10-17 的诊断：8B 的**句读**有问题）：
    实测 3 组输入，8B 无论怎么要求都会写成**一句 130~139 词**的长句，
    而下游编码器读不动；4B 反而会老实断成 12~22 个短句。
    断句只改标点、不改内容、不改顺序 —— 这是最安全的确定性兜底。
    """
    t = re.sub(r"\s+", " ", str(t or "")).strip()
    if not t:
        return t, False
    chunks = [c.strip() for c in re.split(r"(?<=[,;])\s+", t) if c.strip()]
    if len(chunks) < 2:
        return t, False
    out, cur = [], []
    for c in chunks:
        if cur and sum(len(x.split()) for x in cur) + len(c.split()) > max_words:
            out.append(" ".join(cur))
            cur = [c]
        else:
            cur.append(c)
    if cur:
        out.append(" ".join(cur))
    if len(out) < 2:
        return t, False
    return " ".join(x.rstrip(",;.").rstrip() + "." for x in out), True


def cap_words(t, limit):
    """超过 limit 就裁到以内：**先按段落、再句号、最后逗号**（保留换行）。

    ⚠️ 不能像以前那样 
e.sub(r"\s+", " ") —— 那会把分段英文的
    \n\n(Clothing): … 压成一行，等于把刚做好的结构又揉成一坨（实测踩过）。
    """
    t = re.sub(r"[ \t]+", " ", str(t or "")).strip()
    if not t or len(t.split()) <= limit:
        return t, False
    for pat, joiner in ((r"\n\n+", "\n\n"),
                        (r"(?<=[.!?])\s+", " "),
                        (r"(?<=[,;])\s+", " ")):
        parts = [p for p in re.split(pat, t) if p.strip()]
        if len(parts) < 2:
            continue
        out, n = [], 0
        for s2 in parts:
            w = len(s2.split())
            if out and n + w > limit:
                break
            out.append(s2)
            n += w
        if out:
            return joiner.join(out).rstrip(" ,;"), True
    return " ".join(t.split()[:limit]), True


# 幼态标签禁入（内容过滤，**以用户的设定为准**）
# ⚠️ 2026-10-17：`loli` 是**用户主动移除**的（他要用这个词），不是被改坏。
#    我一度误判成"正则被编辑截断"，还把它加回去了 —— 已按用户原意退回。
#    ⚠️ 教训（与第 51 条同源）：**看到配置跟"我记的版本"不一样，先问是不是用户改的，别修。**
# 另：`mid-teen / mid_teen / mid teen` 三种写法都认（`assemble()` 会先把下划线换成空格，
#     所以只写 `mid_teen` 的旧正则其实永远匹配不到空格写法 —— 这是顺带修的一个真 bug）。
BAN = re.compile(r"shota|child|kid|mid[-_ ]?teen|petite|\bteen\b|"
                 r"\byoung\b|toddler|infant|baby", re.I)
# 钉子：只钉**用户当前保留**的那些词，防止被后续编辑悄悄截断（loli 不在其中）
BAN_MUST = ("child", "kid", "teen", "shota", "toddler", "infant", "baby", "petite")


def strip_banned(text):
    """把红线词从一段英文里**逐词删掉**（不是整段作废）。返回 (文本, 删掉的词)。

    为什么不是作废（用户 2026-10-19 实测「整段输出为空」）：
    纯整段模式下，模型把「萝莉体型」译成 `child`，旧逻辑"整段作废"让**输出全空**。
    删一个形容词 -> `a girl`，语义几乎不变；作废 -> 用户什么都拿不到。
    所以首选**删词**，并把删掉的词打进日志（不静默）。
    """
    t = str(text or "")
    hits = [m.group(0) for m in BAN.finditer(t)]
    if not hits:
        return t, []
    t = BAN.sub(" ", t)
    t = re.sub(r"(?i)\s*-\s*like\b", "", t)      # "child-like" 删剩的 "-like"
    t = re.sub(r"\s*[,]\s*(?=[,.;])", "", t)     # 连续逗号
    t = re.sub(r"\s{2,}", " ", t)
    t = re.sub(r"\s+([,.;])", r"\1", t)
    return t.strip(), hits

# 姿态互斥表：同一张图里**物理上不可能**同时成立。
# ⚠️ 只收物理互斥。概率上不常见的一律不拦（踩坑记录第 24 条：
#    凡是"删东西"的概率规则全部栽过，凡是物理互斥的全部活下来了）。
POSE_CONFLICT = [
    (("hanging",), ("standing", "on_ground", "on_the_ground", "foot_on_ground")),
    (("hanging",), ("arms_outstretched", "arms_spread", "arms_extended")),
    (("holding", "carrying", "gripping", "grabbing", "clutching",
      "holding_out", "reaching"),
     ("arms_outstretched", "arms_spread", "arms_extended", "riding", "hugging", "sleeping", "dancing")),
    (("lying",), ("standing",)),
    (("sitting",), ("standing", "on_ground")),
]


# --------------------------------------------------------------------------- #
# llama.cpp 运行时与模型发现（v1 原样保留，这几处是被反复验证过的）
# --------------------------------------------------------------------------- #
def _local_llama_dir():
    """读插件目录下的 llama_dir.txt（本机专用，已 gitignore）。"""
    try:
        p = os.path.join(_HERE, "llama_dir.txt")
        if os.path.exists(p):
            d = open(p, encoding="utf-8-sig").read().strip().strip('"')
            if d and os.path.isdir(d):
                return d
    except Exception:
        pass
    return ""


LLAMA_DIRS = [
    os.environ.get("LLAMA_CPP_DIR", ""),
    _local_llama_dir(),
    os.path.join(_HERE, "bin"),
    os.path.join(os.getcwd(), "llama.cpp"),
]
# 不要把本机路径写死在这里 —— 别人 clone 下来会直接跑不起来。


def find_llama():
    for d in LLAMA_DIRS:
        if d and os.path.exists(os.path.join(d, "llama-server.exe")):
            return os.path.join(d, "llama-server.exe")
    return None


def _extra_model_dirs():
    """额外的模型目录（**机器专用，不入库**）。

    为什么要有：GGUF 动辄几个 GB，用户不想为了"能选到"就往
    `models/LLM/` 里复制一份。而 `llama-server -m <路径>` 本来就接受任意路径 ——
    限制只在"我扫哪几个目录"。

    两个来源（都是本机专用，跟 `llama_dir.txt` 一个套路）：
      · 环境变量 `ANIMA_MODEL_DIRS`（分号分隔）
      · 插件目录下的 `model_dirs.txt`（一行一个路径，或分号分隔）
    """
    out = []
    env = os.environ.get("ANIMA_MODEL_DIRS", "")
    if env:
        out += [d.strip() for d in env.split(";") if d.strip()]
    try:
        p = os.path.join(_HERE, "model_dirs.txt")
        if os.path.exists(p):
            txt = open(p, encoding="utf-8-sig").read()
            # 支持一行一个，也支持分号分隔；# 开头是注释
            for ln in re.split(r"[;\r\n]+", txt):
                ln = ln.strip().strip('"')
                if ln and not ln.startswith("#"):
                    out.append(ln)
    except Exception as e:
        print("%s 读 model_dirs.txt 失败: %s" % (TAG, e))
    # 去重 + 只留真实存在的目录
    seen, keep = set(), []
    for d in out:
        if d and d not in seen and os.path.isdir(d):
            seen.add(d)
            keep.append(d)
    return keep


def _model_roots():
    roots = []
    try:
        import folder_paths
        for key in ("LLM", "llm", "text_encoders"):
            try:
                roots += list(folder_paths.get_folder_paths(key))
            except Exception:
                pass
        roots.append(folder_paths.models_dir)
    except Exception:
        pass
    roots.append(os.path.normpath(os.path.join(_HERE, "..", "..", "models")))
    roots.append(os.path.join(_HERE, "llm"))       # ★ 插件自带 llm 文件夹
    roots.append(os.path.join(_HERE, "models"))
    roots += _extra_model_dirs()          # ← 机器专用的额外目录
    if os.environ.get("COMFY_MODELS"):
        roots.append(os.environ["COMFY_MODELS"])
    return roots


def _all_ggufs():
    """扫出所有可用的 .gguf。

    ⚠️ **必须排除"还在下载中"的文件** —— 实测踩过：
       8B 下到 44% 时下拉框里就出现了它（只看后缀的话认不出来），
       这时选中它必然加载失败。所以：
         · 排除 .part / .tmp / .crdownload / .download 这类**下载中**的命名
         · `.gguf.part` 这种（.gguf 后面还挂着别的）也算下载中
       下载流程也配套改成"先写 .part，下完再改名"，两头对齐。
    """
    bad = (".part", ".tmp", ".crdownload", ".download", ".partial", ".!qb")
    cands = []
    for r in _model_roots():
        if not r or not os.path.isdir(r):
            continue
        for dp, _dn, fn in os.walk(r):
            for f in fn:
                low = f.lower()
                if not low.endswith(".gguf") or low.startswith("."):
                    continue
                if any(b in low for b in bad):
                    continue
                cands.append(os.path.join(dp, f))
    return cands


# ★ 2026-11-05 用户定：角色用自己的（LoRA/参考图），生成侧不再出角色 tag
# ★ 2026-11-07 用户报：输入"裸体"却被补了一堆衣着 —— 六块不是必须每块都有内容。
#   命中裸体意图时：② 只留饰物（项圈/纹身/锁链等），不补任何衣物，也不加打码。
_NUDE_RE = re.compile(r"(全裸|裸体|裸身|一丝不挂|没穿|无衣物|脱光|裸的|nude|naked)", re.I)
_CLOTH_RE = re.compile(
    r"(shirt|dress|skirt|jacket|coat|bra\b|panties|shorts|pants|trousers|jeans|"
    r"socks|stockings|thighhighs|boots|shoes|heels|kimono|uniform|swimsuit|bikini|"
    r"leotard|robe|cloak|vest|sweater|hoodie|sleeve|collar|belt|glove|hat\b|cap\b|"
    r"scarf|necktie|tie\b|apron|armor|lingerie|underwear|camisole|blouse|"
    r"clothing|outfit|attire|wear|underpants|"
    r"裙|衣|裤|袜|靴|鞋|外套|夹克|衬衫|布料|面料|蕾丝|蕾丝花边|丝|缎|针织|毛衣|"
    r"大衣|披风|围巾|领带|领口|袖|腰带|手套|帽|内衣|泳装|制服|和服|旗袍|吊带|"
    r"背心|短裤|长袜|丝袜|风衣|马甲|披肩|绒布|布面|"
    r"fabric|cloth|textile|sheer|draped|drape|velvet|silk|satin|lace|"
    r"sofa|couch|cushion|pillow|curtain)", re.I)
# ★ 2026-11-07 用户报：输入「花瓣遮住私处」被当成打码删掉 → 只剩全裸。
#   只认**审查类**（打码/马赛克/审查条/蒸汽遮罩），画面里的自然遮挡（花瓣/手/纱）一律保留。
_COVER_RE = re.compile(
    r"(censor bar|mosaic censoring|mosaic censored|steam censorship|censorship|"
    r"censor\b|打码|马赛克遮挡|审查|和谐)", re.I)

try:
    import characters as _chr      # ① 角色块：角色库（34,302 条）
except Exception as _ec:           # noqa: BLE001
    _chr = None
    print("[AnimaPromptWriter] 角色库没加载上（不影响其他功能）: %s" % _ec)

try:
    import understand as _und        # 理解层：先把意图读成 JSON，再交给树
except Exception as _eu:             # noqa: BLE001
    _und = None
    print("[AnimaPromptWriter] 理解层没加载上（不影响其他功能）: %s" % _eu)

DROP_CHARACTER = True
_APPEARANCE = re.compile(
    r"(hair|eyes?\b|pupils?|eyelash|eyebrow|skin|face|blush|freckle|mole\b|"
    r"breasts?|cleavage|navel|ears?\b|fangs?|teeth|tongue|lips?|"
    r"1girl|1boy|solo|female|male)", re.I)

AUTO_MODEL = "自动(按体积挑)"


def _model_rank(p, size=None):
    """模型的挑选优先级（越小越优先）。「自动」档和下拉框排序共用。

    ⚠️ **实测 Qwen3-4B 的质量明显好于 Qwen3.5-4B**（用户跑图对比的结论）。
    而旧规则是"优先含 qwen3，其次体积大" —— 3.5（2.52G）比 3（2.33G）大，
    于是「自动」档**一直在偷偷选 3.5**。这条按实测结论改掉了。

    ⚠️ `p` 可能是**文件名**（下拉框排序传的是 basename），也可能是完整路径。
       这里对拿不到体积的情况兜底成 0 —— 否则 `os.path.getsize` 会抛，
       而 `INPUT_TYPES` 是在**导入时**调 `model_choices()` 的，
       一抛就是**整个节点加载失败**（这个坑实测踩过一次）。
    """
    b = os.path.basename(p).lower()
    if size is None:
        try:
            size = os.path.getsize(p)
        except Exception:
            size = 0
    # ★ 2026-11-01 用户定：**4B 和 pe_t2i 不参与本节点的自动挑选**（实测 4B 质量不够、
    #   pe_t2i 是 PE 专用模型只吐长句）。文件不删 —— nodes_qwen 还在用 pe_t2i。
    _excluded = ("4b" in b) or b.startswith("pe_t2i")
    return (bool(_excluded),              # 被排除的排最后
            ("3.5" in b),                 # 明确压低 3.5
            ("qwen3" not in b),           # 其次优先 Qwen3 系
            -size)                        # 再次才比体积


def _text_encoder_files():
    """扫 ComfyUI 的 text_encoders 目录，返回可用于看图的 .safetensors 文件名。

    只收名字里带 qwen / vl / clip / t5 / llm 这类文本编码器的文件，
    避免把 VAE、LoRA 等无关权重列进来。
    """
    dirs = []
    try:
        import folder_paths
        for key in ("text_encoders", "clip", "CLIP"):
            try:
                dirs += list(folder_paths.get_folder_paths(key))
            except Exception:
                pass
        dirs.append(os.path.join(folder_paths.models_dir, "text_encoders"))
    except Exception:
        pass
    dirs.append(os.path.normpath(os.path.join(_HERE, "..", "..", "models", "text_encoders")))
    dirs.append(os.path.join(_HERE, "text_encoders"))

    want = ("qwen", "vl", "clip", "t5", "llm")
    seen, out = set(), []
    for d in dirs:
        try:
            if not d or not os.path.isdir(d):
                continue
            for fn in sorted(os.listdir(d)):
                low = fn.lower()
                if not low.endswith(".safetensors"):
                    continue
                if any(w in low for w in want) and fn not in seen:
                    seen.add(fn)
                    out.append(fn)
        except Exception:
            continue
    return out


def model_choices():
    names = []
    for p in _all_ggufs():
        b = os.path.basename(p)
        if b not in names:
            names.append(b)
    # 按同样的优先级排，好模型排在前面（只是显示顺序，选哪个还是用户定）
    names.sort(key=lambda n: _model_rank(n))
    # ★ 2026-11-01 用户要求：把两个 text_encoder 也作为**可选处理模型**
    #   （实测 24s，与 gguf 持平；还带看图能力）。前缀 [CLIP]  用来区分加载方式。
    for _saf in _text_encoder_files():
        _tag = "[CLIP] " + _saf
        if _tag not in names:
            names.append(_tag)
    # ⚠️ **不提供「自动(按体积挑)」**：实测这个档会**在你不知情的时候换模型** ——
    #    最初它按体积挑中了 Qwen3.5（用户实测质量不如 Qwen3）；
    #    等 8B 下进来，它又会悄悄换成 8B。用户明确要求取消。
    #    现在必须显式选一个，日志里那行 `实际使用：模型=...` 也就能对得上了。
    return names


def find_model():
    cands = _all_ggufs()
    if not cands:
        env = os.environ.get("ANIMA_LLM_GGUF", "")
        return env if env and os.path.exists(env) else None
    cands.sort(key=_model_rank)
    return cands[0]


def resolve_model(choice):
    c = str(choice or "").strip()
    if c and not c.startswith("自动"):
        for p in _all_ggufs():
            if os.path.basename(p) == c:
                return p
        _picked = find_model()
        print("%s ⚠️ 下拉框选的模型 %r **找不到** -> 已改用 %s（质量可能不同，日志请核对）"
              % (TAG, c, os.path.basename(_picked) if _picked else "（一个都没有）"))
        return _picked
    _auto = find_model()
    if not _auto:
        # ★ 2026-10-29：**找不到任何 gguf 时要说人话**。
        #   否则错误会在下游变成"llama-server 启动即退出"，根本看不出是路径问题。
        print("%s ❌ 一个 gguf 都没找到：请检查插件目录下的 model_dirs.txt"
              "（每行一个模型目录）或设置环境变量 ANIMA_LLM_GGUF" % TAG)
    return _auto


def free_vram_mb():
    exe = shutil.which("nvidia-smi") or r"C:\Windows\System32\nvidia-smi.exe"
    try:
        out = subprocess.run(
            [exe, "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
        return int(out.strip().split("\n")[0])
    except Exception:
        return None


def _cim_lines():
    """拿 `PID\\t命令行` 列表。**多级降级**，任何一级成功就返回。

    为什么要降级（2026-10-19 实测）：原来的实现直接 `subprocess.run(["powershell", ...])`，
    而 ComfyUI 进程的 PATH 里可能**没有 `powershell`**（这机器只有 `pwsh`，或 PATH 被收窄），
    于是每次运行都打一行红字 `[WinError 2] 系统找不到指定的文件`。
    这只是一步**兜底清理**，失败了当然应该继续跑，但不该吓人。

    顺序：psutil（最稳，纯 Python）-> powershell 绝对路径 -> pwsh -> powershell -> wmic。
    """
    # ---- 1) psutil：不需要外部程序，最可靠 ----
    try:
        import psutil
        out = []
        for p in psutil.process_iter(["pid", "name", "cmdline"]):
            try:
                if (p.info.get("name") or "").lower() != "llama-server.exe":
                    continue
                cmd = " ".join(p.info.get("cmdline") or [])
                out.append("%d\t%s" % (p.info["pid"], cmd))
            except Exception:
                continue
        return out
    except Exception:
        pass

    # ---- 2) 没有 psutil 就直接跳过 ----
    # ★ 2026-11-16：原来会降级调 powershell / pwsh / wmic，每个超时 20 秒，
    #   最多阻塞 80 秒（用户报：每次运行前卡将近一分钟）。
    #   这只是一步兜底清理，失败就应该直接跳过，不该拖主流程。
    return []


def llama_pids(model_path=None):
    """找出**本插件自己**残留的 llama-server 进程 PID。

    为什么要这一步：`_Server.__exit__` 只能杀掉**自己启动的那个进程**。
    如果上一次崩溃/被中断留下了 llama-server，它会**一直占着端口和显存**；
    下一次启动时新进程绑定失败（"启动即退出"），而旧的那只永远漏在显存里 ——
    表现就是"显存越用越少，重启 ComfyUI 才好"。

    ⚠️ 只认**带 MARK 别名**的进程（= 本插件起的），不看模型文件名。
    曾经的判据（命令行含模型文件名）会误伤别人的进程：同一台机器上
    DSH 的本地模型路由用的就是同一个 gguf（见 MARK 的说明）。
    代价：升级**之前**留下的老残留认不出来 —— 那属于"别人/旧版"，只列不杀，
          nvidia-smi 那段会把占着显存的进程列给人看。
    """
    out = _cim_lines()
    if not out:
        # 查不到 ≠ 出错：这只是兜底清理，静默跳过即可（用户 2026-10-19 反馈过红字吓人）
        print("%s 查残留：这次拿不到进程列表（正常，跳过清理）" % TAG)
        return []
    want = os.path.basename(model_path or "").lower()
    pids = []
    for ln in out:
        ln = ln.strip()
        if "\t" not in ln:
            continue
        pid, cmd = ln.split("\t", 1)
        if MARK not in cmd.lower():          # ← 不是本插件起的，一律不碰
            continue
        if want and want not in cmd.lower():
            continue
        if pid.isdigit():
            pids.append(int(pid))
    return pids



def kill_pids(pids, why=""):
    """按**精确 PID** 强杀。绝不按进程名批量杀（踩坑记录：铁律）。"""
    n = 0
    for pid in pids:
        try:
            subprocess.run(["taskkill", "/F", "/PID", str(pid)],
                           capture_output=True, text=True, timeout=15,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            n += 1
        except Exception as e:
            print("%s 杀 PID %d 失败: %s" % (TAG, pid, e))
    if n:
        print("%s 清理残留 llama-server %d 个%s: %s"
              % (TAG, n, ("（%s）" % why) if why else "", pids))
    return n


def free_port(bind_host="127.0.0.1"):
    """要一个空闲端口。

    固定用 8099 的话，残留进程会把它占住 -> 新进程绑定失败 -> 又漏一只。
    让系统分配就没这个问题。
    """
    import socket
    s = socket.socket()
    try:
        s.bind((bind_host, 0))
        return s.getsockname()[1]
    finally:
        s.close()


_TEXT_ENGINE = {"clip": None, "model": None, "vram": "自动"}


def set_text_engine(clip, model, vram="自动"):
    """记下当前可用的文本引擎（CLIP 优先）。"""
    _TEXT_ENGINE["clip"] = clip
    _TEXT_ENGINE["model"] = model
    _TEXT_ENGINE["vram"] = vram


def gen_text(sys_prompt, user_prompt, n_predict=256, temp=0.7):
    """统一文本生成：有 CLIP 用 CLIP（不起 llama-server）。"""
    clip = _TEXT_ENGINE.get("clip")
    if clip is not None:
        return _clip_complete(clip, sys_prompt, user_prompt, n_predict, temp)
    model_choice = _TEXT_ENGINE.get("model")
    # ★ V1.1.0：gguf 优先走进程内，不再起子进程
    # ★ 2026-11-18：进程内引擎会被 ComfyUI 已加载的 cublas64_13.dll 顶掉（符号不对），
    #   默认关闭；要试就设 ANIMA_LOCAL_LLM=1。
    try:
        _p = resolve_model(model_choice)
        _llm = _get_local_llm(_p) if os.environ.get("ANIMA_LOCAL_LLM", "1") != "0" else None
        if _llm is not None:
            return _llm.chat(sys_prompt, user_prompt, n_predict=n_predict, temp=temp)
    except Exception as _e:
        print("%s ⚠️ 进程内生成失败：%s" % (TAG, _e))
    return enrich_once(model_choice, _TEXT_ENGINE.get("vram", "自动"),
                       sys_prompt, user_prompt, n_predict=n_predict, temp=temp)


class _ShimSrv:
    """把 gen_text 包成和 _Server 一样的接口（只需 .complete）。"""

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def complete(self, sys_prompt, user_prompt, n_predict=900, temp=0.3, **kw):
        return gen_text(sys_prompt, user_prompt, n_predict=n_predict, temp=temp)


class _LocalSrv:
    """进程内引擎的包装：和 _Server 一样只需 .complete()。"""

    def __init__(self, llm):
        self.llm = llm

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def complete(self, sys_prompt, user_prompt, n_predict=900, temp=0.3, **kw):
        return self.llm.chat(sys_prompt, user_prompt,
                             n_predict=int(n_predict), temp=float(temp))


def _open_llm(exe, model, ngl=99, ctx=4608):
    """选引擎：默认进程内；ANIMA_LOCAL_LLM=0 才回退 llama-server。"""
    if os.environ.get("ANIMA_LOCAL_LLM", "1") != "0":
        llm = _get_local_llm(model, n_ctx=ctx, ngl=ngl)
        if llm is not None:
            return _LocalSrv(llm)
    return _Server(exe, model, ngl=ngl, ctx=ctx)


class _Server:
    """一次性的 llama-server：起 -> 用 -> 杀，并等显存回落到起之前的水位。

    `extra` 是给别的节点用的**额外启动参数**（例如 PE 那种需要 `--jinja`
    才能用 /v1/chat/completions 的模型）。默认空元组 = 现有行为一字不变。
    """

    def __init__(self, exe, model, port=None, ngl=99, ctx=6144, extra=()):
        self.exe, self.model = exe, model
        # 端口每次现要一个空闲的 —— 固定端口会被残留进程占住（见 free_port 注释）
        self.port = port or free_port()
        self.ngl, self.ctx = ngl, ctx
        self.extra = list(extra)
        self.proc = None
        self.vram_before = None

    def __enter__(self):
        if not self.exe or not self.model:
            raise RuntimeError("找不到 llama-server.exe 或 gguf 模型")
        # ★ 开工前先清残留：上一次没死干净的 llama-server 会一直占着显存，
        #   而且会让新进程绑定端口失败。**只杀命令行里含同一个模型的那些**，
        #   不会碰你另外起的 llama-server。
        stale = llama_pids(self.model)
        if stale:
            kill_pids(stale, why="上次没退干净")
            time.sleep(1.0)
        self.vram_before = free_vram_mb()
        self.proc = subprocess.Popen(
            [self.exe, "-m", self.model, "-ngl", str(self.ngl),
             "-c", str(self.ctx), "-t", "6", "-fa", "on", "-np", "1",
             "-a", MARK,                       # ← 自己的记号，清理时只认它（见 MARK）
             ] + self.extra +
            ["--host", "127.0.0.1", "--port", str(self.port)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        url = "http://127.0.0.1:%d/health" % self.port
        for _ in range(180):
            if self.proc.poll() is not None:
                raise RuntimeError("llama-server 启动即退出（显存不够？试纯CPU档）")
            try:
                with urllib.request.urlopen(url, timeout=2) as r:
                    if r.status == 200:
                        return self
            except Exception:
                time.sleep(0.5)
        self.__exit__(None, None, None)
        raise RuntimeError("llama-server 启动超时")

    def __exit__(self, *a):
        """任务跑完就 offload —— 结束子进程，并**等到显存真的还回来**才返回。

        为什么要"等"：不等就返回的话，出图那边可能拿到一张还被占着的卡，
        表现为"生成提示词之后紧接着出图就 OOM"。
        日志里会把水位写清楚，方便确认真的释放了。
        """
        p = self.proc
        self.proc = None
        if p and p.poll() is None:
            p.terminate()
            try:
                p.wait(timeout=10)
            except Exception:
                p.kill()                    # 赖着不走就强杀
                try:
                    p.wait(timeout=5)
                except Exception:
                    pass
        # ★ 兜底核对：真死了才算 offload 成功。
        #   `terminate()` 偶尔会失败（进程卡在驱动调用里），
        #   这时必须用 taskkill /F 按 PID 补一刀，否则显存就漏了。
        if p is not None and p.poll() is None:
            print("%s ⚠️ 子进程没退掉（PID %d），按 PID 强杀" % (TAG, p.pid))
            kill_pids([p.pid], why="退不掉，兜底强杀")
        if self.vram_before is not None:
            # ★ 2026-10-28 用户反馈：「gpu 跑完、显存卸载以后，还要等好久」。
            #   旧逻辑是最多 40 次 × 0.5s = **20 秒**，而且每次都 spawn 一次
            #   nvidia-smi（实测 0.1~0.3s/次），最坏能拖到 25~30 秒 ——
            #   而进程一死，驱动通常**几百毫秒**就把显存还回来了。
            #   现在：进程确认退出后，最多探 3 次（≈1 秒），探不到就**记一笔走人**。
            #   出图那边有 ComfyUI 自己的显存管理兜着，不值得为"探到完美水位"再等 20 秒。
            freed = None
            for i in range(3):
                now = free_vram_mb()
                if now is None or now >= self.vram_before - 64:
                    freed = now
                    break
                time.sleep(0.3)
            if freed is None:
                freed = free_vram_mb()
            if freed is not None:
                print("%s 任务结束，已 offload 模型：空闲显存 %d MB -> %d MB%s"
                      % (TAG, self.vram_before, freed,
                         "" if freed >= (self.vram_before - 64)
                         else "（差 %d MB，驱动还在回收，不阻塞）"
                              % (self.vram_before - freed)))
            else:
                print("%s 任务结束，已 offload 模型（读不到显存水位）" % TAG)

    def complete(self, sys_prompt, user_prompt, n_predict=900, temp=0.3,
                 timeout=300, think=None, create=False):
        """Qwen 的对话模板。

        ⚠️ assistant 后面那个空 `<think></think>` **必须写死**：
        apply_chat_template(add_generation_prompt=True) 会硬塞这六个 token，
        而官方 SFTDataset(add_generation_prompt=False) 不产生它 ——
        训练/推理错配曾让连续几个版本"全崩"（见踩坑记录 §3.1）。
        这里统一按**推理侧**的模板来，输出端再统一剥残片。

        ★ 思考模式（2026-10-19 实测 + 用户裁定：「生成的时候思考，翻译不用」）
          · 调用点决定：**生成步骤**（拓展/拆解/补漏）传 `think=True`；
            **翻译步骤**（逐标签/未覆盖句/整段）传 `think=False`（或由全局开关统一开）。
          · 模型能力自动判：`Instruct-2507` 这一线（本机 4B）**没有思考能力** ——
            把 `<think>` 留着不闭合它也不写推理，所以自动跳过并打一行日志。
          · `Qwen3-8B-abliterated` **会思考**：实测同一拆解任务 202 tok/5.8s ->
            **1235 tok/31.7s**（5.5×），命中 15->17。所以思考只给生成步骤，且预算要放大。
          · `ANIMA_THINK=1` 是全局强制开（含翻译），默认不设。
        """
        use_think = THINK if think is None else bool(think)
        if use_think and not model_can_think(getattr(self, "model", "")):
            use_think = False
            print("%s 思考：模型不支持（%s 属非思考线），自动跳过"
                  % (TAG, os.path.basename(str(getattr(self, "model", "")))))
        base_budget = n_predict
        if use_think:
            # ★ 2026-10-28：只给生成步骤加"思考清单"，让它想"怎么合规 / 模创怎么创造"，
            #   而不是自由发挥。关思考时**不追加**，所以没有额外上下文成本。
            sys_prompt = sys_prompt + (PS.THINK_HINT_CREATE if create else PS.THINK_HINT)
            tail = "<|im_start|>assistant\n<think>\n"
            # ★ 2026-10-28 用户要求「有效思考，不做无效思考浪费时间」：
            #   思考预算**封顶**（原来是 base*2.5+400，1400 词的拆解会给到 3900 token，
            #   实测有把预算全烧在推理上、答案一个字没出的情况）。
            #   现在：答案预算不动，思考最多再给 THINK_BUDGET（默认 1200）。
            n_predict = base_budget + min(THINK_BUDGET, max(400, base_budget))
        else:
            tail = "<|im_start|>assistant\n<think>\n\n</think>\n\n"
        prompt = ("<|im_start|>system\n%s<|im_end|>\n"
                  "<|im_start|>user\n%s<|im_end|>\n%s"
                  % (sys_prompt, user_prompt, tail))
        body = json.dumps({"prompt": prompt, "n_predict": n_predict,
                           "temperature": temp, "top_p": 0.9,
                           "repeat_penalty": 1.1, "stream": False,
                           "stop": ["<|im_end|>", "<|im_start|>"],
                           "cache_prompt": True}).encode("utf-8")
        req = urllib.request.Request("http://127.0.0.1:%d/completion" % self.port,
                                     data=body,
                                     headers={"Content-Type": "application/json"})
        _t0 = time.time()
        with urllib.request.urlopen(req, timeout=timeout) as r:
            _js = json.loads(r.read().decode("utf-8"))
            out = _js.get("content", "")
        # ★ 2026-10-28：逐次调用计时（判断"慢在哪"用，别再靠猜）
        _dt = time.time() - _t0
        _tk = (_js.get("timings") or {}).get("predicted_n") or 0
        print("%s ⏱ %.1fs | 生成 %s tok | 预算 %d | think=%s"
              % (TAG, _dt, _tk, n_predict, "on" if use_think else "off"))
        out = re.sub(r"<think>.*?</think>", "", out, flags=re.S)
        if use_think:
            if "</think>" in out:
                # 剥掉推理段，顺手体检一下"想得值不值"
                reason, _, ans = out.partition("</think>")
                out = ans
                _r, _a = len(reason.strip()), len(out.strip())
                if _r > 40 and _a < max(20, _r // 8):
                    print("%s ⚠️ 思考 %d 字、答案只有 %d 字（想得多产出少，注意）"
                          % (TAG, _r, _a))
                elif _r:
                    print("%s 思考 %d 字 -> 答案 %d 字" % (TAG, _r, _a))
            else:
                # ★ 没闭合 = 思考把预算吃光了，答案根本没出来。
                #   直接**关掉思考重跑一次**，别拿推理当答案（旧代码就是这样漏的）。
                print("%s ⚠️ 思考没闭合（预算被推理吃光，答案未产出）-> 关思考重跑"
                      % TAG)
                return self.complete(sys_prompt, user_prompt, n_predict=base_budget,
                                     temp=temp, timeout=timeout, think=False)
        return out.strip()

    def chat(self, messages, n_predict=2000, temp=1.0, top_p=0.95, top_k=20,
             presence_penalty=None, timeout=1800):
        """OpenAI 式对话端点（**启动时必须带 `--jinja`**）。

        为什么要单独一条路：Qwen-Image-2.1 的 PE 权重是**按它自己的 chat 模板**
        训练的，而且官方明说 **thinking 必须开**（关掉会退化）。手拼模板差一个
        token 就可能跑偏，所以交给 llama-server 用 GGUF 里的模板渲染。
        返回 (正文, 推理段, 原始返回)；正文已剥掉 thinking。
        """
        body = {"messages": messages, "max_tokens": n_predict,
                "temperature": temp, "top_p": top_p, "top_k": top_k,
                "stream": False}
        if presence_penalty is not None:
            body["presence_penalty"] = presence_penalty
        req = urllib.request.Request(
            "http://127.0.0.1:%d/v1/chat/completions" % self.port,
            data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            d = json.loads(r.read().decode("utf-8"))
        try:
            msg = d["choices"][0]["message"]
            txt = msg.get("content") or ""
            reasoning = msg.get("reasoning_content") or ""
        except Exception:
            txt, reasoning = json.dumps(d, ensure_ascii=False)[:400], ""
        # 有些构建把 thinking 留在正文里（<think>…</think>），一并剥掉
        i = txt.rfind("</think>")
        if i >= 0:
            reasoning = reasoning or txt[:i].split("<think>")[-1]
            txt = txt[i + len("</think>"):]
        return txt.strip(), (reasoning or "").strip(), d


# --------------------------------------------------------------------------- #
# 「中文tag框」的解析与渲染 —— 这是人机之间的接口，格式必须稳
# --------------------------------------------------------------------------- #
# 框里的样子（每一行一个 tag，圈号在前）：
#     ① 狐耳
#     ② 水手服
#     ③ 盘腿坐
_TAGS_LINE = re.compile(r"^\s*([①②③④⑤⑥])\s*(?:角色|衣着|动作|环境|画风|镜头)?\s*[.、,，:：\-]?\s*(.+?)\s*$")
# 行首的排版垃圾：项目符号、破折号、竖线、多余标点
_JUNK = re.compile(r"^[\s　·•*\-–—>»|\.、,，;；:：]+")
_NUMFIX = re.compile(r"^\s*(?:\d{1,3}\s*[.\u3001)\uff09\uff0e:：]|[\(\uff08]\d{1,3}[\)\uff09])\s*")
# 句子标点：带这些的行**不是标签**，是模型顺手吐出来的散文
_SENT = re.compile(r"[。！？；，、,;!?]")


# 预设正文里的结构性标记 —— 一旦出现在**圈号后面的内容**里，说明模型在
# **复述系统提示词**而不是在拆解。实测见过整段 `① 能拆就拆两行 / ① 【不许出现】`。
# ⚠️ 必须拿"圈号后面的内容"判：整行匹配会被前面的 `① ` 挡掉，漏掉大半。
_PRESET_NOISE = re.compile(
    r"[【】]|^(?:能拆就拆|不许出现|块归属|输出格式|只拆不造|其他|格式|圈号|要求|规则)")
# 圈号只有这六种。模型用尽 ⑥ 之后会开始 ⑦⑧⑨⑩… 甚至 ㉑㉒㉟ / 焦凯鹿牡牝垢，
# 而那些行会被"沿用上一行圈号"的容错规则全部算成⑥ —— 整块变成垃圾。
_BAD_SYM = re.compile(r"^[⑦-⑳㉑-㊿]|^[焦凯鹿牡牝垢]\s")


# 混合模式：一句话的字二元组有 ≥ 这个比例出现在「中文tag框」里，就算"标签已经表达了"，
# 不再单独翻；低于它 -> 这句交模型按句翻（用户 2026-10-19 的逻辑）。
# 想更省调用就调高（0.6），想更保内容就调低（0.3）。
GAP_COVER = float(os.environ.get("ANIMA_GAP_COVER", "0.4") or 0.4)


def uncovered_clauses(text, tags_text, thresh=None):
    """找出原文里**没有被任何标签覆盖的句子**（用户 2026-10-19 的混合模式逻辑）。

    混合模式的正解：命中的 tag 直接用确定性英文；**没被标签表达出来的句子**
    才交模型，而且按"它所在的句子"整句翻（不是整段重写）。
    判据：按句号/分号切句，句子的字二元组有多少出现在「中文tag框」里；
    低于 thresh（默认 40%）→ 这句没被标签表达出来。
    """
    def norm(x):
        return re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]", "", str(x or ""))

    if thresh is None:
        thresh = GAP_COVER
    have = norm(tags_text)
    out = []
    for c in re.split(r"[。！？；\n]+", str(text or "")):
        c = c.strip()
        cn = norm(c)
        if len(cn) < 4:
            continue
        cg = [cn[i:i + 2] for i in range(len(cn) - 1)]
        r = sum(1 for g in cg if g in have) / float(len(cg)) if cg else 1.0
        if r < thresh:
            out.append(c)
    return out


def semantic_cover(desc, have):
    """原文语义覆盖率（确定性，不调模型）。返回 (覆盖率, 没覆盖到的原文片段)。

    用户 2026-10-17 的要求：**「中文tag框」+「拓展」合计要 ≥95% 覆盖原文**。
    做法：把原文切成**字二元组**，看有多少能在"拓展+标签"里原样找到 ——
    这能抓到"整句丢"（如坐姿、女孩），而对改写/同义不太敏感（那是模型的事）。
    返回的 lost 是按标点切出来的**原文片段**，供人工核对或被补进 tag 框。
    """
    def norm(x):
        return re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]", "", str(x or ""))

    d, h = norm(desc), norm(have)
    if not d:
        return 1.0, []
    total = covered = 0
    lost = []
    for c in re.split(r"[，,。.；;、\s]+", str(desc or "")):
        c = c.strip()
        cn = norm(c)
        if len(cn) < 2:
            continue
        total += 1
        cg = [cn[i:i + 2] for i in range(len(cn) - 1)]
        r = sum(1 for g in cg if g in h) / float(len(cg)) if cg else 1.0
        # ≥60% 的字对得上 = 这条信息被写进去了（允许正常改写，如 湖泊夜景/湖边夜景）
        if r >= 0.6:
            covered += 1
        elif r < 0.3:
            lost.append(c)          # <30% 才是**真的丢了**，值得补进 tag 框
    cov = covered / float(total) if total else 1.0
    return cov, lost


# ★ 2026-10-28：无影响力的修饰词，删掉画面不变，纯占行（用户："有些形容词是无影响力的"）
_FILLER = ("自然", "微微", "轻轻", "悄悄", "仿佛", "似乎", "略显", "稍稍",
           "有点", "略带", "显得", "看起来", "带着", "透出", "浮现", "弥漫着",
           "洋溢着", "不禁", "忍不住", "静静地", "默默地", "隐约", "仿佛在")


def strip_filler(zh):
    """剥掉无影响力的修饰词；剥完不足 2 字就返回原文（别剥没了）。"""
    t = str(zh or "")
    for w in _FILLER:
        t = t.replace(w, "")
    t = t.strip(" 　·、,，;；:：-—_()（）")
    return t if len(t) >= 2 else str(zh or "").strip()


# ★ 2026-10-28：拆解产物**代码级清洗**（预设约束不住时兜底）
#   用户实测的一批坏 tag："麂皮皮靴边角泛亮 / 貂绒短裤垂至膝盖 / 紧身衣贴合身形 /
#   腰带晃动 / 背景虚化 / 另一只手揣在兜里" —— 都是**状态描写**，不是 tag。



# ★ 2026-10-28：补漏那批 tag 经常**一律标 ④**（实测鞋带平整/皮靴泛亮/指尖微动 全进环境）。
#   这里按关键词做确定性纠正 —— 只纠 ④ 的误判，别的块不动。


# ★ 2026-10-31 用户：过滤**水印/logo/网址**这类"不是画面内容"的东西。
#   注意：golden M logo buckle 这种是**服饰细节**，不能删 —— 所以只删
#   "单独成词"的 logo，以及明确是署名/链接的字样。

# 单独的 logo 也算垃圾；但带 logo 的服饰（logo buckle/logo print）保留


def is_meta_junk(t):
    """水印/署名/网址/单独 logo -> True（这些对画面没贡献，还占 token）。"""
    x = str(t or "").strip()
    if not x:
        return False
    if _META_JUNK.search(x) or _META_SOLO_LOGO.match(x):
        return True
    return any(w in x for w in _META_ZH) and len(x) <= 8


def tidy_tags(items, maxlen=12):
    """把拆解产物清洗成**能当 tag 用的短词**。返回 (新列表, 丢弃明细)。"""
    out, dropped = [], []
    for sym, zh in items:
        t = str(zh or "").strip()
        for w in _TAG_SIDE:          # "另一只手揣在兜里" -> "揣在兜里"
            t = t.replace(w, "")
        t = t.strip(" 　·、,，;；:：-—_()（）")
        if not t:
            continue
        if is_meta_junk(t):                 # 水印/署名/网址/单独 logo
            dropped.append((zh, "水印/署名"))
            continue
        if _TAG_STATE.search(t):  # 2 字也要拦（"闷响"这种就是 2 字）
            dropped.append((zh, "状态描写"))
            continue
        if len(t) > maxlen:
            dropped.append((zh, "太长(%d字)" % len(t)))
            continue
        out.append((classify_zh(t), t))
    # 近重复：共享 ≥60% 的字 -> 只留**短的那条**（短 = 更接近 tag）
    kept = []
    for sym, t in out:
        dup = None
        for i, (s2, t2) in enumerate(kept):
            st, st2 = set(t), set(t2)
            ov = len(st & st2) / float(max(1, min(len(st), len(st2))))
            if ov >= 0.6:
                dup = i
                break
        if dup is None:
            kept.append((sym, t))
        elif len(t) < len(kept[dup][1]):
            dropped.append((kept[dup][1], "与「%s」重复" % t))
            kept[dup] = (sym, t)
        else:
            dropped.append((t, "与「%s」重复" % kept[dup][1]))
    return kept, dropped


def split_clauses(zh, maxlen=20):
    """把一句中文拆成若干短标签 —— **防丢**用（2026-10-28）。

    为什么需要：解析器原来遇到"超过 20 字 / 像句子"的行就**整行丢掉**。
    实测（显存紧张、ctx 被压到 4096 时）模型会输出逗号连写的长句，
    于是整批被判"散文"，最后 **0 个标签、整条链空手而归**。
    这里改成：先按标点切，再把超长片段硬切 —— **内容不丢，只是变碎**。
    """
    parts = re.split(r"[，,、；;：:。！？!?\s]+", str(zh or ""))
    out = []
    for p in parts:
        p = p.strip(" \t·、,，;；:：-—_()（）[]【】")
        if not p:
            continue
        if len(p) <= maxlen:
            if len(p) >= 2:
                out.append(p)
        else:
            for i in range(0, len(p), maxlen):
                seg = p[i:i + maxlen].strip()
                if len(seg) >= 2:
                    out.append(seg)
    return out


# ★ 2026-10-29 内部修正①：**块归属由代码判**，不再让模型标圈号。
#   根因：8B 拆解时经常把块标错（实测 `鞋带平整`/`指尖微动` 全标成 ④），
#   于是我们加了 reattribute() 事后纠正 —— 那是外部补丁。现在改成：
#   拆解只输出标签，块由这里判定，补丁即可删除。


def blocks_from_boxes(boxes, translate_fn):
    """六框 -> {块名: [英文tag]}。**框非空就以框为准**（用户 2026-10-31 定的规则）。

    boxes: [(块名, 框内容)]，按 ①..⑥ 顺序。
    每行可能是 中文（english）（复用英文）、纯中文（翻译）、纯英文（直接用）。
    translate_fn(list) -> {行号: 英文}
    """
    out, todo, idx2line = {}, [], []
    for kname, txt in boxes:
        lines = [x.strip() for x in str(txt or "").split("\n") if x.strip()]
        for ln in lines:
            sym = "①②③④⑤⑥"[BL.index(kname)]
            m = re.match(r"^(.*?)[（(]([^）)]*)[）)]\s*$", ln)
            if m and re.search(r"[A-Za-z]", m.group(2)):
                out.setdefault(kname, []).append(m.group(2).strip())   # 复用英文
            elif re.fullmatch(r"[A-Za-z0-9 ,._'\-]+", ln):
                out.setdefault(kname, []).append(ln)                    # 纯英文，直接用
            else:
                todo.append(ln)
                idx2line.append(kname)
    if todo:
        got = translate_fn(todo) or {}
        for i, kname in enumerate(idx2line):
            en = str(got.get(i, "") or "").strip()
            if en:
                out.setdefault(kname, []).append(en)
    return out


def parse_tags_box(text):
    """把「中文tag框」的文本解析成 [(圈号, 中文), ...]。

    容错（模型和用户都可能写歪，实测每一条都真的出现过）：
      · 圈号后面跟了块名（`①角色：狐耳`）-> 吃掉块名
      · 行首有项目符号（`· ② 水手服`）-> 先剥掉再判
      · 整行没有圈号 -> **沿用上一行的圈号**（模型经常省略重复的圈号）
      · 行尾的括号注释（`狐耳（狐狸耳朵）`）-> 去掉
      · **整行像句子 -> 跳过，不当标签**。
      · **整行像预设正文 -> 跳过**（模型崩的时候会复述系统提示词）
    解析不出任何行时返回 []，由调用方出声，绝不静默当成空。
    """
    out = []
    cur = None
    skipped = dup = noise = 0
    split_long = 0
    seen = set()
    for raw in str(text or "").split("\n"):
        ln = _NUMFIX.sub("", _JUNK.sub("", raw.strip()))
        if not ln or ln.startswith("#"):
            continue
        m = _TAGS_LINE.match(ln)
        if m:
            cur = m.group(1)
            zh = m.group(2)
        else:
            zh = ln
        # ① 拦"复述预设正文"（拿圈号后面的内容判，不是整行）
        if _PRESET_NOISE.search(zh):
            noise += 1
            continue
        # ② 拦非法圈号残留（⑦⑧⑨… 以及飘掉的怪字）
        if _BAD_SYM.match(zh):
            noise += 1
            continue
        if _SENT.search(zh) or len(zh) > 20:
            # ★ 防丢：**先拆再判**，不再整行丢弃
            pieces = split_clauses(zh)
            if not pieces:
                skipped += 1
                continue
            split_long += 1
            for p in pieces:
                if len(p) < 2:
                    continue
                if _PRESET_NOISE.search(p):
                    noise += 1
                    continue
                key = (cur or "①", p)
                if key in seen:
                    dup += 1
                    continue
                seen.add(key)
                out.append(key)
            continue
        zh = re.sub(r"[（(][^）)]*[）)]\s*$", "", zh).strip(" \t·、,，;；:：-—_")
        if not zh:
            continue
        # ③ 去重：同一个（圈号, 中文）只留一次。
        #    实测小模型会**退化循环** —— 一次跑出 200 多行 `④ 亮`，
        #    把 n_predict 预算烧光（stop_type=limit），真正的标签全被挤掉。
        # ★ 2026-10-29：模型**不写圈号**时，块归属由代码判（classify_zh）。
        key = (cur or classify_zh(zh), zh)
        if key in seen:
            dup += 1
            continue
        seen.add(key)
        out.append(key)
    if noise:
        print("%s ⚠️ 拆解输出里有 %d 行像**预设正文**（模型在复述提示词），已丢弃"
              % (TAG, noise))
    if skipped:
        print("%s ⚠️ 「中文tag框」里有 %d 行像散文，已跳过（不是标签）" % (TAG, skipped))
    if dup:
        print("%s ⚠️ 拆解结果里有 %d 行是重复标签，已去重（模型退化时会这样）"
              % (TAG, dup))
    if split_long:
        print("%s 🧩 防丢：有 %d 行长句被**拆成短标签**保留（旧逻辑会整行丢弃）"
              % (TAG, split_long))
    # ④ 崩了的标志：丢掉的行比留下的还多 -> 整批作废，让上层的"自动重试"接手
    if out and noise + skipped > len(out):
        print("%s ⚠️ 丢弃的行（%d）比留下的标签（%d）还多，判定这次拆解崩了，"
              "整批作废（外面会自动重跑）" % (TAG, noise + skipped, len(out)))
        return []
    return out


def render_tags_box(items):
    """[(圈号, 中文)] -> 框里的文本。与 parse_tags_box 严格互逆。"""
    return "\n".join("%s %s" % (s, z) for s, z in items)


# --------------------------------------------------------------------------- #
# 阶段①：拓展 -> 拆解
# --------------------------------------------------------------------------- #
def _block_tail(only, mode):
    tail = []
    if only and len(only) < 6:
        tail.append("只拆这几块，其他块的标签一个都不要出现：%s"
                    % "、".join("%s %s" % (s, SYM[s]) for s in only))
    plan = MODE_PLAN[_mode(mode)]
    # 行数要求按模式给 —— 简约就该短，别让它跟丰富一样写 70 行
    tail.append("%s。" % plan["lines"])
    return tail


# 思考模式（用户 2026-10-19 裁定：「生成的时候思考，翻译不用」）。
# · 生成步骤（拓展/拆解/补漏）传 think=True；翻译步骤传 think=False。
# · 模型不支持思考（Instruct-2507 线）会自动跳过并打日志。
# · `ANIMA_THINK=1` = 全局强制开（含翻译），默认不设。
# 实测代价：8B 同一拆解任务 202 tok/5.8s -> 1235 tok/31.7s（5.5×）。
THINK = os.environ.get("ANIMA_THINK", "0") == "1"
# 已知**不支持思考**的模型名特征（Qwen3 Instruct-2507 线把 thinking 关掉了）
_NO_THINK_MARK = ("2507", "instruct")


def model_can_think(model_path):
    """这个 gguf 有没有思考能力（按名字判，保守：认不出就当能思考）。"""
    name = os.path.basename(str(model_path or "")).lower()
    if not name:
        return False
    return not any(m in name for m in _NO_THINK_MARK)


# 阶段①跑完 -> 自动切到阶段②（用户 2026-10-19）。
# ⚠️ 只**单向**切：切到②之后不再回跳①，除非用户自己把「阶段」改回去。
# 思考预算上限（token）。用户 2026-10-28："有效思考，不做无效思考浪费时间"
# ★ 2026-10-28 刀3：1200 -> 700。实测有 2181 字的"想得多产出少"，纯浪费。
THINK_BUDGET = int(__import__("os").environ.get("ANIMA_THINK_BUDGET", "700") or 700)
# ⚠️ 2026-10-28：跳过拓展实测会连拆解一起跳过（0 tag、24s、未调模型）—— 默认关闭。
#    要试就设 ANIMA_SKIP_EXPAND=80。控制流查清前不要默认开。
SKIP_EXPAND_CHARS = int(os.environ.get("ANIMA_SKIP_EXPAND", "9999") or 9999)
# 老前端仍会读 ui.stage；保留常量，值不变（键名/值都不改）
SWITCH_TO_2 = "②匹配生成六块"


def _mode(m):
    """模式名归一：老工作流存的「简约」-> 「简单」，未知值退回「丰富」。"""
    m = MODE_ALIAS.get(str(m or ""), str(m or ""))
    return m if m in MODE_PLAN else "自动丰富"


# 预设词泄漏检测（用户 2026-10-19：「现在会时不时地蹦出预设的提示词，而非我要的」）。
# 实测：模型偶尔把「按块顺序写」「不要输出英文」「示例」这类**说明文字**当成正文写出来。
# 这些词在正常的**中文画面描述**里几乎不可能出现，所以拿它们当哨兵。
_LEAK = ("【", "★", "⚠", "示例", "要求：", "篇幅", "模式=", "不要输出", "不许",
         "必须", "拓展", "拆解", "标签", "段落要求")


# 「只可能来自预设」的强哨兵：命中任意一个就算泄漏（画面描述里不会出现这些）
_LEAK_STRONG = ("【", "★", "⚠", "示例", "要求：", "不要输出", "篇幅要求", "模式=")


def leak_markers(text):
    """返回命中的哨兵词（空 = 没泄漏）。"""
    t = str(text or "")
    return [m for m in _LEAK if m in t]


def looks_like_prompt(text):
    """是不是把预设说明写出来了（而不是画面）。

    判据：命中任意**强哨兵**（【 ★ 示例 要求： 不要输出 …），
    或命中 ≥2 个普通哨兵（拓展/拆解/标签/必须/不许 …）。
    """
    hits = leak_markers(text)
    return bool(hits) and (len(hits) >= 2
                           or any(h in _LEAK_STRONG for h in hits))


def expand_zh(srv, desc, mode="丰富", think=False):
    """第 1 步：中文 -> 更完整的中文。失败就退回原文。

    ⚠️ `mode` **必须真的用上**：拓展的篇幅直接决定最后能拆出多少标签。
       「简单/丰富/模创」三档各自有篇幅要求**和各自的思路提示**（用户 2026-10-19：
       切模式就是切预设）。
    ⚠️ 还要防**预设词泄漏**：命中哨兵 -> 重问一次 -> 还漏就退回原文（宁可短，不要交一段说明文）。
    """
    mode = _mode(mode)
    plan = MODE_PLAN[mode]
    q = "%s\n\n[篇幅要求] %s。\n[怎么写] %s" % (desc, plan["expand"], plan["hint"])
    out = srv.complete(PS.EXPAND_SYS, q, n_predict=plan["n"], temp=0.5, think=think)

    # --- 泄漏检测：一次重问，仍漏就退回原文 ---
    if looks_like_prompt(out):
        hits = leak_markers(out)
        print("%s ⚠️ 拓展输出里蹦出预设词（%s），重问一次" % (TAG, "、".join(hits[:5])))
        out2 = srv.complete(
            PS.EXPAND_SYS,
            q + "\n\n⚠️ 上一个回答把**说明文字**写进了正文（出现了「%s」这类字样）。"
                "重写：**只写画面本身**，一个【】★示例要求都不许出现，也不要解释。" % hits[0],
            n_predict=plan["n"], temp=0.4, think=think)
        if looks_like_prompt(out2):
            print("%s ⛔ 两次都泄漏预设词 —— 退回原文（这次不拓展，产物会短但不跑偏）" % TAG)
            return desc
        out = out2

    if len(out) < len(desc) * 0.9:
        print("%s ⚠️ 拓展结果比原文还短（%d -> %d 字），退回原文"
              % (TAG, len(desc), len(out)))
        return desc
    # 反向异常也要出声（实测见过 4586 字的复读，紧接着拆解崩成 <tool_call>）
    if len(out) > plan["cap"]:
        print("%s ⚠️ 拓展文异常长（%d 字，%s 档预期上限约 %d）—— 多半在复读。"
              "建议清空「拓展框」重跑一次阶段①"
              % (TAG, len(out), mode, plan["cap"]))
    return out


def split_zh(srv, src, mode="丰富", only=None, original=None, think=False):
    """第 2 步：一段中文 -> 原子中文 tag。返回 [(圈号, 中文), ...]。

    `original` 是**用户原话**。给了就**纯拼接**到补充描述前面，一起拆。

    为什么要带上原话（实测数据）：
      拓展那一步会**淡化甚至丢掉原话里的词**。用户的「勒肉」在库里精准对应
      `skindentation`（频次 16.4 万），拓展成「身体被紧身衣紧紧勒住曲线」后
      拆出来只剩「紧身衣」；「遮住乳沟」也会被改写成「遮胸」。

    ⚠️ **必须是"纯拼接"，不能在预设里加一段"两段输入"的说明。**
       受控对照（固定同一份拓展文，只改拆解输入）：

         F1 只喂拓展文              26 个  命中 46%  原话存活 遮住乳沟、高举
         F2 两段 + 预设加说明        17 个  命中 47%  原话存活 +呼唤
         F3 纯拼接、预设不动         32 个  命中 53%  原话存活 +呼唤   ← 采用

       **预设长度是稀缺资源**：4B 模型对总长的容忍很有限，
       我加的那段"两段说明"把原子化规则稀释掉了，结果标签更少、粒度更差。
    """
    q = src
    if original and original.strip() and original.strip() != str(src).strip():
        q = "%s\n%s" % (original.strip(), src)
    tail = _block_tail(only, mode)
    if tail:
        q = q + "\n\n[输出要求] " + " ".join(tail)
    # 输出行数多（20~40 行 × 约 12 token），n_predict 给足
    raw = srv.complete(PS.SPLIT_SYS + (PS.NO_INVENT if mode == "仅处理原文" else ""),
                       q, n_predict=1400, temp=0.2, think=think,
                       create=(mode == "模创"))
    items = parse_tags_box(raw)
    # 兜底：模型完全没按格式写时，把非空行当纯中文标签，圈号默认 ①
    if not items:
        # ★ 防丢：兜底也**按句拆**，不再拿 24 字去卡（实测长句全被卡掉 -> 0 个标签）
        for ln in raw.split("\n"):
            ln = ln.strip()
            if not ln:
                continue
            for p in split_clauses(ln):
                items.append(("①", p))
        if items:
            print("%s ⚠️ 拆解输出没有圈号，全部按①角色处理（%d 行）"
                  % (TAG, len(items)))
    return _fix_block_attr(items)


# --------------------------------------------------------------------------- #
# 块归属的**确定性**纠正：只纠「⑥ 的污染」
# --------------------------------------------------------------------------- #
# 实测（用户 2026-10-17 的成品）：模型写完
#     「⑥ 特写」「⑥ 俯视镜头」之后，**后面的行忘了写圈号**，
# 而解析器有"无圈号行沿用上一行"的兜底 —— 于是
#     `1girl looking down looking at viewer`（角色+动作）
#     `burning fairy wand tracing a path`（动作）
#     `dreamy romantic atmosphere`（画风氛围）
# 全被打成 ⑥，最后 ⑥ 里塞了半个画面，而 ① 反而空着。
# 所以：**只在 ⑥ 里**按关键词把明显不属于镜头的行搬回去（保守，不动别的块）。


def _fix_block_attr(items):
    """把误标成 ⑥ 的角色/衣着/动作/环境/画风行搬回正确块。返回新的 items。"""
    out, moved = [], []
    for sym, zh in items:
        if sym == "⑥" and not any(k in zh for k in _BLK_6):
            for s2, kws in _BLK_KW:
                if any(k in zh for k in kws):
                    moved.append((zh, s2))
                    sym = s2
                    break
        out.append((sym, zh))
    if moved:
        print("%s 块归属纠正：%d 个从 ⑥ 搬走（%s）"
              % (TAG, len(moved), "、".join("%s->%s" % (z, s) for z, s in moved[:8])))
    return out


def patch_split(srv, src, items, original=None, max_add=40, think=False):
    """第 2.5 步：补漏 —— 拿「源文本 + 已拆清单」再问一遍还有哪些没拆出来。

    实测（固定同一段拓展文，见 anima_presets.PATCH_SYS 的注释）：
        正常拆一轮 37 个 -> 补漏后 48 个，命中率 46% -> 50%，只多花 1.6 秒。

    ⚠️ 返回的是**新增**的那些；调用方要自己去重合并。
    """
    if not items:
        return []
    text = src
    if original and original.strip() and original.strip() != str(src).strip():
        text = "%s\n%s" % (original.strip(), src)
    listing = "\n".join("%s %s" % (s, z) for s, z in items)
    q = "【画面描述】\n%s\n\n【已经拆出来的标签】\n%s" % (text, listing)
    raw = srv.complete(PS.PATCH_SYS, q, n_predict=900, temp=0.2, think=think)
    return parse_tags_box(raw)[:max_add]


# 预设里出现过的**示例词**。万一模型把它们当译文吐出来，这里做一道确定性拦截。
#
# 为什么要这么硬：实测代价不只是文字难看 ——
#   用户原文是「沙滩比基尼」，出图里**真的画出了一只金色机械狗和一把全息伞**，
#   就因为我用 `金色机械小狗 -> golden mechanical dog`、`holding holo umbrella`
#   当过示例（一个示范"修饰词要保留"，一个示范"别写下划线"）。
#   预设里的示例改成占位符（`aa bb`）之后，这里再兜一道。
EXAMPLE_LEAK = {
    "worn teddy bear", "golden mechanical dog", "holding holo umbrella",
    "holo umbrella", "broken jewelry", "dunder kitchen",
}


def merge_tags(a, b):
    """合并两批标签并按（圈号, 中文）去重，保持先出现的顺序。"""
    out, seen = [], set()
    for s, z in list(a) + list(b):
        if (s, z) in seen:
            continue
        seen.add((s, z))
        out.append((s, z))
    return out


# --------------------------------------------------------------------------- #
# 折叠「换个说法再说一遍」—— 实测是"数量够、内容不够"的根因
# --------------------------------------------------------------------------- #
# 为什么需要（真模型实测，固定同一份拓展文）：
#   47 个标签里 8 对是同一件事的不同说法，库命中率只有 40%：
#       ④ 海边 / 沙滩            -> 都是 beach
#       ④ 阳光 / 阳光直射         -> 都是 sunlight
#       ④ 海风 / 咸味海风 / 海风咸味
#       ④ 白色浪花 / 浪花白色
#   而**这些改写的说法基本都查不到库**（查得到的那条早就先写出来了）。
#   也就是说：凑出来的行数不但没用，还在稀释命中率。
#   （踩坑 §43 的另一面：标签数由拓展字数决定 —— 但"字多"不等于"内容多"。）
#
# 判据（同块内，任一成立即算重复；**保守**，宁可漏折叠也不误删）：
#   1 两条查库得到**同一个标准英文**           —— 铁证（海边/沙滩 -> beach）
#   2 一条包含另一条，**且至少一方查不到库**    —— 长的那条是查不到库的改写
#      （「阳光」/「阳光直射」走判据 1 已经抓到了；这条抓「海风」/「咸味海风」）
#   3 字符二元组 Jaccard ≥ 0.5                 —— 抓「白色浪花」/「浪花白色」
#   保留哪条：能查库的那条优先（库里的英文是确定性的）；
#             都行/都不行时保留**先出现的**（模型通常把重点写在前面）。
#
# ⚠️ 只在**同一块**内折叠。跨块重复交给 assemble() 的英文去重
#    （那里有块归属可判：`waves sound` 在④和⑥都出现，留一处）。
# ⚠️ 判据 2 特意加了"至少一方查不到库"：否则「长发」(long hair) 会把
#    「粉色长发」(pink hair) 吃掉 —— 那是**两个不同属性**，不是重复。
def _bg(s):
    s = _norm_zh(s)
    return {s[i:i + 2] for i in range(len(s) - 1)} or {s}


def _en_exact(zh, sym):
    """只取**确证**命中（exact/split）的英文；近似命中的不算，免得把折叠判据放松了。"""
    r = lex.lookup(zh, SYM[sym])
    return r["en"] if r["how"] in ("exact", "split") else ""


def _dup_why(sym, a, b):
    """同块内判「换了个说法再说一遍」。返回理由，或 None（不是重复）。"""
    if a == b:
        return "完全相同"
    ea = _en_exact(a, sym)
    eb = _en_exact(b, sym)
    if ea and eb and ea == eb:
        return "同一标准英文 %s" % ea
    if (a in b or b in a) and not (ea and eb):
        return "包含（长的那条查不到库）"
    ba, bb = _bg(a), _bg(b)
    j = len(ba & bb) / float(len(ba | bb))
    if j >= 0.5:
        return "字面重合 %.0f%%" % (j * 100)
    return None


def collapse_near_dups(items):
    """折叠同块内的近重复标签。返回 (保留的标签, 折叠记录)。

    折叠记录元素：(圈号, 被丢的中文, 留下的中文, 理由)。
    **每一条都打日志**，并且会被写进「中文注释」—— 删的是"重复表达"，
    不是"合法内容"，但也不能静默（踩坑 §22.4 / §23 的主线）。
    """
    kept, folded = [], []
    for sym, zh in items:
        hit = None
        for i, (s2, z2) in enumerate(kept):
            if s2 != sym:
                continue
            why = _dup_why(sym, z2, zh)
            if why:
                hit = (i, z2, why)
                break
        if not hit:
            kept.append((sym, zh))
            continue
        i, z2, why = hit
        e_new = _en_exact(zh, sym)
        e_old = _en_exact(z2, sym)
        if e_new and not e_old:
            folded.append((sym, z2, zh, why + "；留能查库的那条"))
            kept[i] = (sym, zh)
        else:
            folded.append((sym, zh, z2, why))
    if folded:
        print("%s 折叠同义重复 %d 个: %s"
              % (TAG, len(folded),
                 "；".join("%s%s≈%s" % (s, b, a) for s, b, a, _w in folded[:12])))
    return kept, folded


def hint_near_dups(items, jac=0.3):
    """**只提示、不删**的"疑似同一件事换个说法"。

    为什么这一档不能自动删（踩坑 §24 划的界线：概率规则一律降级成提示）：
    折叠那套判据是"铁证"（同一个标准英文 / 包含且长的那条查不到库）。
    而还有一大类**字面关系很弱**的重复，实测抓不住：
        ④ 天蓝如洗   /  ④ 天空湛蓝如洗      Jaccard 33%
        ④ 白云飘浮   /  ④ 白云悠然飘浮      Jaccard 33%
    再放宽阈值就会误伤合法组合 —— 「长发」/「粉色长发」也是 33%，
    可那是**两个不同属性**（long hair vs pink hair），删了就是损坏交付物。
    所以：能确证的用代码折叠，不能确证的**列出来给人看**，删不删由你。
    """
    out = []
    for i in range(len(items)):
        for j in range(i + 1, len(items)):
            s1, z1 = items[i]
            s2, z2 = items[j]
            if s1 != s2:
                continue
            e1 = lex.lookup(z1, SYM[s1])["en"]
            e2 = lex.lookup(z2, SYM[s2])["en"]
            if e1 and e2 and e1 != e2:
                continue                      # 两个不同属性，不许报成重复
            if z1 in z2 or z2 in z1:
                why = "包含"
            else:
                b1, b2 = _bg(z1), _bg(z2)
                v = len(b1 & b2) / float(len(b1 | b2))
                if v < jac:
                    continue
                why = "字面重合 %.0f%%" % (v * 100)
            out.append((s1, z1, z2, why))
    return out



# --------------------------------------------------------------------------- #
# 阶段②：查库 -> 未命中批量交模型
# --------------------------------------------------------------------------- #
def match_items(items, only=None):
    """逐个 tag 查库。返回 (命中表, 未命中列表)。

    命中表元素：{"sym","zh","en","how","block","freq"}
    """
    hits, misses = [], []
    st = lex.load()
    if not st.get("entries"):
        print("%s ⚠️ 词库没加载成功，全部交给模型翻译：%s"
              % (TAG, st.get("meta", {}).get("error", "")))
    for sym, zh in items:
        if only and sym not in only:
            continue
        r = lex.lookup(zh, SYM[sym])
        if r["en"]:
            # ★ 2026-10-28 防丢：near 命中会**漏掉修饰词**
            #   （「墨绿色宽松飞行员夹克敞着」-> bomber jacket，墨绿色/宽松 全丢）。
            #   这类不再直接采用词库结果，而是**整条交模型**（词库那半截当兜底）。
            if r["how"] == "near" and (r.get("residual") or "").strip():
                misses.append({"sym": sym, "zh": zh, "hint": r["en"],
                               "hint_residual": r.get("residual", "")})
            else:
                hits.append({"sym": sym, "zh": zh, "en": r["en"], "how": r["how"],
                             "block": r["block"], "freq": r["freq"]})
        else:
            misses.append({"sym": sym, "zh": zh})
    return hits, misses


def translate_misses(srv, misses):
    """把未命中的中文词交给模型翻译。返回 ({中文: 英文}, [还没译出来的中文])。

    ======================================================================
    2026-10-16 重写：改成**带编号**的协议（用户报"翻译时爆中文/整批对不上"）
    ======================================================================
    旧协议要求模型回 `中文 = 英文`。用 4B 实测（日志里连续 5 次）：
        「翻译输出里有 14 行没有分隔符，数量（14）也对不上待译的 15 个，不敢按顺序对齐，跳过」
    于是那一整批词**全丢**（闺房/青瓷香炉/飞檐翘角/梳妆镜台…），用户看到的就是
    "命中率掉了一大截 + 想要的词没了"。

    新协议：**我们发带编号的清单，要求它回带编号的行**。
    编号对齐比"位置对齐"稳得多 —— 少一行、多一行、顺序打乱都还能对上号；
    实在没编号，才退回"数量正好就按顺序"的老办法。

    另外三个硬校验（都在 _parse_translation 里）：
      · 英文值里**出现汉字** -> 不算译出（用户说的"爆中文"就是这里漏进去的）
      · 值太长（> 8 个词）-> 不是标签，是句子，丢掉（交给人看）
      · 仍然是"没译出的**必须出声**"，绝不静默
    """
    if not misses:
        return {}, []
    want = [m["zh"] for m in misses]
    got = {}
    # ★ 2026-10-31：**画风走标准词表**（139 条）—— 命中就直接用，不问模型。
    #   用户说得对：他对画风的描述本来就不准，让 8B 自由翻只会翻出
    #   `smiling maxillary rictus` 这种词；映射到标准 tag 才稳。
    _style_hit = 0
    for _z in list(want):
        _t = lex.style_lookup(_z)
        if _t:
            got[_z] = _t
            _style_hit += 1
    if _style_hit:
        print("%s 🎨 画风标准词命中 %d 个（零模型）：%s"
              % (TAG, _style_hit,
                 "、".join("%s→%s" % (z, t) for z, t in list(got.items())[:5])))
    want = [z for z in want if z not in got]
    # ★ 2026-10-28 防丢：near 命中漏修饰的条目走**单独一遍**（带词库提示），
    #   要求它把颜色/松紧/开合/材质补回来，而不是只给核心名词。
    hinted = [m for m in misses if m.get("hint")]
    plain = [z for z in want if z not in {m["zh"] for m in hinted}]
    CHUNK = 15
    for i in range(0, len(plain), CHUNK):
        part = plain[i:i + CHUNK]
        q = "\n".join("%d. %s" % (k + 1, z) for k, z in enumerate(part))
        raw = srv.complete(PS.TRANSLATE_SYS, q,
                           n_predict=120 + 60 * len(part), temp=0.2, think=False)
        got.update(_parse_translation(raw, part))
    if hinted:
        NEAR_SYS = ("下面每个中文词，词库只覆盖了一部分（括号里给出已覆盖的英文）。\n"
                    "请给出**完整**英译：\n"
                    "· 保留括号里那个核心词；\n"
                    "· 把没覆盖到的修饰**全部补进去**（颜色、深浅、松紧、开合、材质、数量）；\n"
                    "· 一行一条、编号对齐；只写英文，不要解释，不要带括号原文。")
        for i in range(0, len(hinted), 10):
            part = hinted[i:i + 10]
            q2 = "\n".join("%d. %s（词库只给到: %s）" % (k + 1, m["zh"], m["hint"])
                           for k, m in enumerate(part))
            try:
                raw = srv.complete(NEAR_SYS, q2, n_predict=140 + 50 * len(part),
                                   temp=0.2, think=False)
                got.update(_parse_translation(raw, [m["zh"] for m in part]))
                _okn = len([m for m in part if _norm_zh(m["zh"]) in got])
                print("%s 🧩 防丢：near 漏词 %d 个 -> 补充翻译成功 %d 个"
                      % (TAG, len(part), _okn))
            except Exception as e:
                print("%s near 补充翻译失败: %s" % (TAG, e))
    # 还没译出来的，单独再问一次（一次一个词，任务最小、最不容易跑偏）
    # ★ 2026-10-28 提速：**逐词重问最多问 6 个**。每个词一次调用 = 一次 8B 生成，
    #   实测 15 个未命中时这一圈能吃掉 100 秒以上；剩下的直接进"救援批量"（10 个一批）。
    left = [z for z in want if z not in got]
    _cap = int(os.environ.get("ANIMA_RETRY_EACH", "6") or 6)
    if len(left) > _cap:
        print("%s 逐词重问只做前 %d 个（还有 %d 个直接进救援批量，省时间）"
              % (TAG, _cap, len(left) - _cap))
        left = left[:_cap]
    for z in left:
        try:
            raw = srv.complete(PS.TRANSLATE_SYS, "1. " + z, n_predict=120, temp=0.2,
                               think=False)
            got.update(_parse_translation(raw, [z]))
        except Exception as e:
            print("%s 单词重译失败 %s: %s" % (TAG, z, e))
    # ★ 第三道：**救援式直译**（用户 2026-10-19：「模型翻译的时候会不认而舍弃」）。
    #   前两次都是在"找标准 tag"，找不到它就放弃。这一道明确规定：
    #   **不许放弃** —— 不认识标准 tag 就用简单英文把它**描述**出来，宁可不标准也别空着。
    #   因为"措辞不标准"最多让画面略偏，而"整条消失"是画面直接缺一块。
    left = [z for z in want if z not in got]
    if left:
        print("%s 有 %d 个前两次没译出 -> 走救援式直译（不许放弃）: %s"
              % (TAG, len(left), "、".join(left[:8])))
        RESCUE = ("下面这些中文词，**不许空着、不许写 ?**。你不需要知道标准 tag，"
                  "直接用最简单的英文把它描述出来就行（哪怕不标准、哪怕是直译）。\n"
                  "输出格式：编号. 英文")
        for i in range(0, len(left), 10):
            part = left[i:i + 10]
            q = "\n".join("%d. %s" % (k + 1, z) for k, z in enumerate(part))
            try:
                raw = srv.complete(RESCUE, q, n_predict=100 + 40 * len(part), temp=0.3,
                                   think=False)
                for z, v in _parse_translation(raw, part).items():
                    if z not in got:
                        got[z] = v
            except Exception as e:
                print("%s 救援直译失败: %s" % (TAG, e))
    # 最后一道闸：值里还有汉字的，一律当没译出（不让中文漏进英文框）
    bad = {z: v for z, v in got.items() if re.search(r"[\u4e00-\u9fff]", str(v))}
    if bad:
        print("%s ⚠️ 有 %d 个「译出来还是中文」，已丢弃: %s"
              % (TAG, len(bad), "、".join("%s→%s" % (k, v) for k, v in list(bad.items())[:6])))
        for z in bad:
            got.pop(z, None)
    still = [z for z in want if z not in got]
    # ★ 2026-10-28 防丢（第二道）：near 命中的整条交模型失败时，**退回词库那半截**，
    #   绝不整条消失。少了修饰词是"不完整"，整条没了是"画面缺一块"。
    hint_used = 0
    for m in misses:
        z, h = m.get("zh"), m.get("hint")
        if h and z in still:
            got[z] = h
            still.remove(z)
            hint_used += 1
    if hint_used:
        print("%s 🧩 防丢：%d 个「词库只覆盖一部分」的条目，模型没译好 -> "
              "退回词库那半截（修饰词缺失，但主体保留）" % (TAG, hint_used))
    # ★ 自学习（2026-10-28）：模型译出来的写进**拓展词库**（主库 lex_v2.json 不动）。
    #   下次同一个词直接命中，不再问模型。
    _learned = []
    for z in want:
        v = got.get(z)
        if not v:
            continue
        _h = next((m.get("hint") for m in misses if m.get("zh") == z), None)
        if _h and v == _h:
            continue                     # 这是退回的词库半截，别学成"标准答案"
        _sym = next((m.get("sym") for m in misses if m.get("zh") == z), "")
        if lex.learn(z, v, SYM.get(_sym, "")):
            _learned.append((z, v))
    if _learned:
        print("%s 🧠 自学习：写入拓展词库 %d 个（共 %d 条）：%s"
              % (TAG, len(_learned), len(lex._ext_load()),
                 "、".join("%s→%s" % (a, b) for a, b in _learned[:4])))

    if still:
        # ⚠️ **必须出声** —— 静默丢词是这个项目最难查的一类 bug
        print("%s ⚠️ 三道都救不回来这 %d 个（它们不会出现在英文里）: %s"
              % (TAG, len(still), "、".join(still)))
    # 只把**清单里真的要的词**交出去。
    # 模型偶尔会连预设里的例子一起吐出来（`破旧的泰迪熊 -> worn teddy bear`），
    # 这些键不在清单里，过滤掉，免得下游有任何机会串进去。
    return {z: got[z] for z in want if z in got}, still


_SEP = re.compile(r"\s*(?:=|＝|:|：|->|→|=>|--)\s*")
_NUM = re.compile(r"^\s*(\d{1,3})\s*[.、)．:：]\s*(.+)$")
_CJK_ANY = re.compile(r"[\u4e00-\u9fff]")


def _clean_en(v, max_words=8, truncate=False):
    """收拾一个英文值；不合格（含汉字/空）返回 ""。

    ⚠️ `max_words` 可放宽到 60，给**整句翻译**用（混合模式的"未覆盖句子"）：
    那句本来就是整句，用标签的 8 词上限会把它整句拒掉 ——
    实测后果是 `未覆盖句子译文: 1 词 | .`，整段只剩标签那部分。

    ★ 2026-10-28 防丢：`truncate=True` 时超长**截断保留**（按词切），
      而不是整条丢弃 —— 截短一个词，比整条内容消失轻得多。
    """
    v = str(v or "").strip().strip("。.,，;；\"'`* ")
    if not v or v == "?":
        return ""
    if _CJK_ANY.search(v):                 # ← "爆中文"就堵在这儿
        return ""
    words = v.split()
    if len(words) > max_words:
        if not truncate:
            return ""
        v = " ".join(words[:max_words]).rstrip(",;.- ")
        if not v:
            return ""
    return v


def _parse_translation(raw, part, max_words=8):
    """解析翻译输出。优先**按编号**对齐，其次"带分隔符"，最后"数量正好才按顺序"。"""
    out = {}
    lines = [ln.strip() for ln in str(raw or "").split("\n") if ln.strip()]
    bare = []
    for ln in lines:
        m = _NUM.match(ln)
        if m:                             # ① 编号行：按编号对齐（最稳）
            k = int(m.group(1))
            if 1 <= k <= len(part):
                rest = m.group(2)
                sep = _SEP.search(rest)
                v = rest[sep.end():] if sep else rest
                v = _clean_en(v, max_words, truncate=True)
                if v:
                    out[_norm_zh(part[k - 1])] = v
            continue
        sep = _SEP.search(ln)
        if sep:                           # ② 中文 = English
            k, v = _norm_zh(ln[:sep.start()]), _clean_en(ln[sep.end():], max_words, truncate=True)
            if k and v:
                out[k] = v
            continue
        bare.append(ln)                   # ③ 裸英文，先攒着

    # 没编号时，只有**数量正好**才按顺序对齐（老办法，保住向后兼容）
    if not out:
        todo = [z for z in part if z not in out]

        def _is_bare_en(s):
            if _CJK_ANY.search(s):
                return False
            if re.search(r"->|→|=>|=|：|:", s):
                return False
            return bool(re.fullmatch(r"[A-Za-z0-9 ,'\-\.\(\)/&]+", s))

        bare = [ln for ln in bare if _is_bare_en(ln)]
        if bare and len(bare) == len(todo):
            for z, v in zip(todo, bare):
                v = _clean_en(v, max_words, truncate=True)
                if v:
                    out[_norm_zh(z)] = v
        elif bare:
            print("%s 翻译输出里有 %d 行既没编号也没分隔符，数量（%d）也对不上待译的 %d 个，"
                  "跳过（这 %d 个会进「没译出」清单）"
                  % (TAG, len(bare), len(bare), len(todo), len(todo)))
    return out


def _norm_zh(s):
    return re.sub(r"[\s　·、,，.。;；:：\"'“”‘’()（）\-—_/\\|]+", "", str(s or ""))


def _nz(t):
    """互斥键统一成下划线再比 —— 标签本体是空格写法，但互斥表用下划线键。"""
    return re.sub(r"\s+", "_", str(t or "").strip().lower())


def _hit_any(tag, keys):
    t = _nz(tag)
    return any(k in t for k in keys)


def resolve_pose(tags):
    """姿态互斥：先出现的留下，后出现的丢掉（模型通常把重点写在前面）。"""
    kept, dropped = [], []
    for t in tags:
        bad = False
        for grp_a, grp_b in POSE_CONFLICT:
            for k in kept:
                if ((_hit_any(t, grp_a) and _hit_any(k, grp_b)) or
                        (_hit_any(t, grp_b) and _hit_any(k, grp_a))):
                    bad = True
                    break
            if bad:
                break
        (dropped if bad else kept).append(t)
    return kept, dropped


def assemble(pairs, trans, only=None):
    """把 (圈号, 英文) 组装成 {块名: [英文]}，并做去重/互斥/红线过滤。

    pairs: [(圈号, 英文, 中文, how), ...]  —— 顺序就是用户框里的顺序
    跨块去重**保留先出现的**：块归属由拆解/用户决定，重复说明他写了两遍，
    留第一处最小惊讶；同时把重复打进日志，不静默丢。
    """
    p = {k: [] for k in BL}
    seen = {}
    for sym, en, zh, how in pairs:
        blk = SYM[sym]
        if only and sym not in only:
            continue
        # 下划线一律换成空格（anima 的编码器是 Qwen3，不吃下划线）
        e = re.sub(r"\s+", " ", str(en or "").replace("_", " ")).strip()
        e = e.strip(" ,，;；")
        if not e:
            continue
        if BAN.search(e):
            print("%s 幼态标签，丢弃: %s（来自 %s）" % (TAG, e, zh))
            continue
        # 拦掉"预设示例词"（见 EXAMPLE_LEAK 的说明 —— 它们曾经真的被画进了图）
        if e.lower().strip() in EXAMPLE_LEAK:
            print("%s ⚠️ 这是预设里的示例词，丢弃: %s（来自 %s）" % (TAG, e, zh))
            continue
        key = e.lower()
        if key in seen:
            print("%s 跨块/重复标签，丢弃后面的: %s（已在 %s，现在 %s）"
                  % (TAG, e, seen[key], blk))
            continue
        seen[key] = blk
        p[blk].append(e)
    # 姿态互斥：跨全部块判定
    flat = [(k, t) for k in BL for t in p[k]]
    kept, dropped = resolve_pose([t for _k, t in flat])
    if dropped:
        print("%s 姿态互斥，丢弃: %s" % (TAG, ", ".join(dropped)))
        kept_l = list(kept)
        out = {k: [] for k in BL}
        for k in BL:
            for t in p[k]:
                if t in kept_l:
                    kept_l.remove(t)
                    out[k].append(t)
        p = out
    return p


def _tidy_para(srv, src_cn, raw):
    """收拾整段翻译的结果，**并保证它有逗号分隔**。

    为什么要盯这个：实测踩过 —— 预设里只写"用空格分隔"，模型就吐出一长串
    **没有任何逗号的连写**（`a girl in a bikini standing on the beach long hair...`）。
    对出图来说这是灾难：编码器分不出哪里算一个元素。
    预设已经改清楚了，但**不能只靠模型自觉** —— 这里再加一道确定性兜底：
    没有逗号且超过 12 个词，就带着明确要求重问一次；还不行就出声警告。
    """
    out = " ".join(str(raw or "").split())
    if not out:
        return out
    if out.count(",") == 0 and len(out.split()) > 12:
        print("%s ⚠️ 整段翻译没给逗号，重问一次" % TAG)
        try:
            again = srv.complete(
                PS.PARA_SYS + "\n\n★ 上一个回答里**一个逗号都没有**，这是不允许的。"
                              "这次每一小段内部的元素之间都要有「逗号＋空格」，"
                              "但**句与句之间仍然用句号断开**（不要写成一条逗号串）。",
                src_cn, n_predict=600, temp=0.2)
            again = " ".join(str(again or "").split())
            if again.count(",") > out.count(","):
                out = again
        except Exception as e:
            print("%s 重问整段翻译失败: %s" % (TAG, e))
        if out.count(",") == 0:
            print("%s ⚠️ 整段翻译仍然没有逗号 —— 出图时会分不清元素。"
                  "建议改用「中文tag框（逐标签）」" % TAG)
    return out


def render_blocks(p):
    return [", ".join(p[k]) for k in BL]


def render_overall(p):
    return ", ".join(t for k in BL for t in p[k])


def render_cn(pairs):
    """中文注释：把「每个中文 tag 走了哪条路」摊开给用户看。

    这是本流程**唯一**能让人发现"库选错了词"的地方
    （实测 `维多利亚` 在机翻源里只对应 `pictoria`，排序救不了，只能靠人枪毙）。
    """
    if not pairs:
        return ""
    lines = []
    cur = None
    for sym, en, zh, how in pairs:
        if sym != cur:
            cur = sym
            lines.append("%s %s" % (sym, SYM[sym]))
        mark = {"exact": "库命中", "split": "库拼出", "near": "库近似",
                "ext": "拓展库", "miss": "模型译"}.get(how, how)
        lines.append("   %-14s -> %-34s [%s]" % (zh, en or "（空）", mark))
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# 节点
# --------------------------------------------------------------------------- #
_CLIP_DIRECT = {"on": False}


def _safe_generate(clip, toks, **kw):
    """先试带 mtp 的调用；不支持就去掉 mtp 重试。"""
    try:
        out = clip.generate(toks, **kw)
        globals()["_MTP_OK"] = True
        return out
    except TypeError as e:
        globals()["_MTP_OK"] = False
        print("%s ⚠️ 这个 ComfyUI 的 generate 不认 mtp/presence_penalty：%s" % (TAG, e))
        kw.pop("mtp", None)
        kw.pop("presence_penalty", None)
        return clip.generate(toks, **kw)


_ENSURED = set()
_LOADED_REFS = {}      # ★ V1.1.3：持有 LoadedModel 引用，ComfyUI 就不会吧它卸掉


def _ensure_on_gpu(clip):
    """请 ComfyUI 把这份 CLIP 的权重加载到显存。

    ★ V1.1.3：同一份 clip 只强制完整加载**一次**；之后用普通 load（已在显存就直接返回）。
    否则每次调用都重传 6.8GB（实测 10 次调用 = 155 秒）。
    """
    _key = id(clip)
    _force = _key not in _ENSURED

    try:
        import comfy.model_management as mm
        patcher = getattr(clip, "patcher", None)
        if patcher is not None:
            # ★ 回滚：**每次都强制完整加载**。
            #   之前改成"只第一次强制"后，后续调用又被降成低显存，
            #   每个 token 都要流式搬权重 -> 1 tok/s。
            _lms = mm.load_models_gpu([patcher], force_full_load=True)
            # ★ 保留返回的 LoadedModel（持有引用），否则下一次调用又要重传 6.8GB
            _LOADED_REFS[_key] = _lms
            if _force:
                _ENSURED.add(_key)
                print("%s \U0001f4be CLIP 已加载到显存（首次）" % TAG)
    except Exception as e:
        print("%s ⚠️ CLIP 加载到显存失败（会慢）：%s" % (TAG, e))


# ★ V1.1.0：GGUF 走进程内推理（llama.dll），不再启动 llama-server
_LOCAL_LLM = {}          # 模型路径 -> LocalLLM


def _get_local_llm(model_path, n_ctx=4608, ngl=99):
    """取（或创建）进程内 LLM；失败返回 None。"""
    p = str(model_path or "")
    if not p or not p.lower().endswith(".gguf") or not os.path.exists(p):
        return None
    if p in _LOCAL_LLM:
        return _LOCAL_LLM[p]
    # ★ V1.1.3：建立引擎前先让 ComfyUI 交还显存，
    #   否则 torch 占着缓存，llama 只能拿到一半带宽 -> 15 tok/s（直接调 32 tok/s）
    try:
        import comfy.model_management as _mm0
        _mm0.unload_all_models()
        _mm0.soft_empty_cache()
    except Exception:
        pass
    try:
        import torch as _tor
        if _tor.cuda.is_available():
            _free, _total = _tor.cuda.mem_get_info()
            print("%s 📊 建引擎前显存：空闲 %.2f GB / %.2f GB"
                  % (TAG, _free / 1024 ** 3, _total / 1024 ** 3))
    except Exception:
        pass
    # ★ 参考 arkennemasis：启动前先把显存还回去（release_everything）
    try:
        import gc as _gc
        import torch as _t2
        _t2.cuda.synchronize()
        import comfy.model_management as _mm2
        _mm2.unload_all_models()
        _t2.cuda.empty_cache()
        _t2.cuda.ipc_collect()
        _gc.collect()
    except Exception:
        pass
    try:
        import llm_local
        llm = llm_local.LocalLLM(p, n_ctx=n_ctx, n_gpu_layers=ngl)
        _LOCAL_LLM[p] = llm
        print("%s ⚡ GGUF 进程内引擎就绪：%s" % (TAG, os.path.basename(p)))
        return llm
    except Exception as e:
        print("%s ⚠️ 进程内引擎失败（回退 llama-server）：%s" % (TAG, e))
        return None


def release_local_llm():
    """释放进程内 GGUF 引擎（真释放：llama_free + model_free）。"""
    if not _LOCAL_LLM:
        return 0
    _n = len(_LOCAL_LLM)
    for _p, _llm in list(_LOCAL_LLM.items()):
        try:
            _llm.close()
        except Exception as _e:
            print("%s ⚠️ 释放 GGUF 失败：%s" % (TAG, _e))
    _LOCAL_LLM.clear()
    # ★ V1.1.3：光靠 llama_free 不够，torch 缓存分配器还占着，
    #   必须让 ComfyUI 一起收回，否则下一个模型只剩几百 MB
    try:
        pass   # ★ 已去掉：不再动 ComfyUI 的显存管理
    except Exception:
        pass
    print("%s 🧹 已释放进程内 GGUF 引擎（%d 个）" % (TAG, _n))
    return _n


def release_clip_cache(keep=None):
    """释放 CLIP 缓存（除 keep 外），并让 ComfyUI 回收显存。"""
    _n = 0
    for _name in list(_CLIP_CACHE.keys()):
        if keep is not None and _name == keep:
            continue
        _CLIP_CACHE.pop(_name, None)
        _n += 1
    if _n:
        try:
            import comfy.model_management as _mm
            _mm.unload_all_models()      # ★ 真正卸掉 ComfyUI 手里的 CLIP
            _mm.soft_empty_cache()
        except Exception:
            pass
        print("%s 🧹 已释放 CLIP 缓存（%d 个）" % (TAG, _n))
    return _n


_CLIP_CACHE = {}          # 文件名 -> clip 对象（避免每次运行都重读盘）


def load_clip_cached(clip_name, clip_type=None):
    """加载 ComfyUI 的 text_encoder；同一文件只加载一次。"""
    name = str(clip_name or "").strip()
    if not name:
        return None
    if name in _CLIP_CACHE:
        print("%s ♻️ CLIP 命中缓存：%s" % (TAG, name))
        return _CLIP_CACHE[name]
    try:
        import folder_paths as fp
        import comfy.sd as csd
        path = fp.get_full_path("text_encoders", name)
        ct = clip_type or getattr(csd.CLIPType, "IDEOGRAM4", csd.CLIPType.STABLE_DIFFUSION)
        clip = csd.load_clip([path], embedding_directory=fp.get_folder_paths("embeddings"),
                             clip_type=ct)
        if clip is not None:
            _CLIP_CACHE[name] = clip
            print("%s 🔌 CLIP 已加载并缓存：%s" % (TAG, name))
        return clip
    except Exception as e:
        print("%s ❌ CLIP 加载失败：%s" % (TAG, e))
        return None


def _clip_complete(clip, system, user, n_predict=256, temp=0.7):
    """把 ComfyUI 的 CLIP（Qwen3-VL 等）包成我们的 complete(system,user) 接口。

    与原生 TextGenerate 同一套 API：
        clip.tokenize(...) -> clip.generate(...) -> clip.decode(...)
    """
    _sys = str(system or "").strip()
    _usr = str(user or "").strip()
    # ★ 2026-11-01 依据 comfy/text_encoders/qwen35.py 的真实模板：
    #   · qwen3.5 用 ChatML (<|im_start|>) + <think> 空块关思考，**不认** /no_think
    #   · 它支持独立 system 角色 -> 必须用 system_prompt= 传，别把 system 并进 user
    #   · thinking=False 时模板会插 "<think>\n\n</think>\n\n"，即关思考
    if _CLIP_DIRECT.get("on"):
        _usr = "只输出最终结果，不要任何推理或解释。\n" + _usr
    _kw = dict(skip_template=False, min_length=1, thinking=False)
    toks = None
    if _sys:
        try:
            toks = clip.tokenize(_usr, system_prompt=_sys, **_kw)
        except TypeError:
            toks = None
    if toks is None:
        try:
            toks = clip.tokenize((_sys + "\n\n" + _usr).strip(), **_kw)
        except TypeError:
            toks = clip.tokenize((_sys + "\n\n" + _usr).strip())
    ids = clip.generate(toks, do_sample=True, max_length=int(n_predict),
                        temperature=float(temp), top_k=40, top_p=0.9, min_p=0.0,
                        repetition_penalty=1.0, seed=0)
    text = clip.decode(ids)
    _r, sep, _t = str(text).partition("</think>")
    _out = (_t if sep else str(text)).strip()
    # ★ V1.2.5：用测量值纠正可证伪的误判（只看得到数字能反驳的）
    try:
        _d = {}
        try:
            import style_probe as _sp2
            _d, _ = _sp2.probe(image)
        except Exception as _spe:
            _d = {}
            print("%s \u26a0\ufe0f probe \u5931\u8d25\uff1a%s" % (TAG, _spe))
        _low = _out.lower()
        if _d:
            if "lineart absent" in _low and _d.get("edge", 0) >= 0.08:
                _out = _out.replace("lineart absent", "lineart present")
                print("%s \U0001f527 \u7ea0\u6b63\uff1aline art absent -> present\uff08edge %.2f\uff09"
                      % (TAG, _d.get("edge")))
            if "matte" in _low and _d.get("specular", 0) >= 0.03:
                _out = _out.replace("matte highlights", "glossy specular highlights")
                print("%s \U0001f527 \u7ea0\u6b63\uff1amatte -> glossy\uff08specular %.3f\uff09"
                      % (TAG, _d.get("specular")))
    except Exception:
        pass
    # 抽掉 § 那一行（画风属性），存起来给 NL 用，六块正文照旧返回
    _lines, _fac = [], ""
    for _ln in _out.split("\n"):
        if _ln.strip().startswith("§") or _ln.strip().startswith("{\"medium\""):
            _fac = _ln.strip().lstrip("§").strip()
        else:
            _lines.append(_ln)
    if _fac:
        _VL_FACETS["raw"] = _fac
        print("%s 🎨 VL 同次带回画风属性：%s" % (TAG, _fac[:80]))
    return "\n".join(_lines).strip()


def _seg_zh(text, max_len=8):
    """把中文句子切成**词库认识的词**（最大匹配），返回 [(中文, 英文)]。

    用户规则：原文是硬约束（原文有的必须有）。要检查覆盖，先得把原文切成词；
    直接整句匹配会把\"少女在舞蹈室扫地\"整条塞进提示词（错的）。
    """
    try:
        st = lex.load()
        keys = st.get("idx") or {}
        ents = st.get("entries") or []
    except Exception:
        return []
    s = "".join(str(text or "").split())
    out, i = [], 0
    while i < len(s):
        hit = None
        for L in range(min(max_len, len(s) - i), 1, -1):
            k = s[i:i + L]
            if k in keys:
                idxs = keys[k]
                if idxs:
                    try:
                        en = (ents[idxs[0]] or [None])[0]
                    except Exception:
                        en = None
                    if en:
                        hit = (k, str(en))
                        break
        if hit:
            out.append(hit)
            i += len(hit[0])
        else:
            i += 1
    return out



# ★ V1.2.4：VL 会把 style_probe 的测量结果（MEASURED BY PROGRAM 段）原样当 tag
#   回显，例如 "edge density, temperature -0.06, sharpness, exposure"。
#   这些不是画面内容，必须在 VL 回答**落地前**删掉；正常 tag
#   （lineart / matte / light direction / hair strands ...）必须保留。
_MEASURE_HEAD = re.compile(
    r"^(edge density|temperature|sharpness|exposure|mean saturation|"
    r"value split|high[- ]frequency grain|measured\b|program measured|"
    r"aspect( ratio)?|resolution|palette)\b", re.I)
_MEASURE_NUM = re.compile(r"[-+]?\d+(?:\.\d+)?\s*%?")
_MEASURE_TAIL = re.compile(
    r"(saturation|contrast|grain|palette|split|dark|mid|light|aspect|"
    r"resolution|ratio|density|temperature|sharpness|exposure|%)", re.I)


def _strip_measure_echo(text, where=""):
    """删掉 VL 回显的测量片段（测量词 / 数字），返回 (干净文本, 删掉的片段)。"""
    s = str(text or "")
    if not s.strip():
        return s, []
    kept, dropped = [], []
    for _seg in re.split(r"[,，;；\n]+", s):
        _p = " ".join(_seg.split()).strip(" .:;，。")
        if not _p:
            continue
        _low = _p.lower()
        _is_meas = bool(_MEASURE_HEAD.match(_low))
        if not _is_meas and re.fullmatch(r"[-+]?\d+(?:\.\d+)?\s*%?", _low):
            _is_meas = True
        if not _is_meas and _MEASURE_NUM.search(_low) and _MEASURE_TAIL.search(_low):
            _is_meas = True
        (dropped if _is_meas else kept).append(_p)
    out = ", ".join(kept)
    if dropped:
        print("%s 🧹 VL 测量回显%s：删掉 %d 个（%s）"
              % (TAG, (" " + where) if where else "", len(dropped),
                 "、".join(dropped[:8])))
    return out, dropped

_VL_FACETS = {"raw": ""}


def _clip_caption(clip, image, hint="", style_only=False):
    """VL 看图：英文指令 -> 用行业术语说画风 + 补内容。

    style_only=True 时**只问画风**（不补内容），用于“仅处理原文”与画风为空的情况。
    """
    if style_only:
        prompt = (
            "You are a senior anime art director. Describe ONLY the ART STYLE of this image "\
            "as short lowercase English tags, comma separated.\n"
            "Cover: medium, coloring, line work, shading, brushwork/texture, lighting/post, "\
            "palette (dominant colours with rough %%), finish level.\n"
            "Rules: at most 12 tags, 1-3 words each, no sentences, no objects, no characters, "\
            "no clothing, no text. Output the tags only."
        )
        _sys = "You answer with tags only."
        _usr = prompt
        if _CLIP_DIRECT.get("on"):
            _usr = prompt
        raw = _clip_complete(clip, _sys, _usr, n_predict=220, temp=0.3)
        # ★ V1.2.4：测量回显删在 VL 返回点（不在文本引擎里）
        raw, _drop = _strip_measure_echo(raw, "画风")
        # 这个路径不读图（需要 image 已在 clip 里）——若不支持就返回空
        return " ".join(str(raw or "").split())[:300]

    _h = str(hint or "").strip()
    # ★ V1.1.3：看图只要一小把 tag。实测：10 tag=9s / 18 tag=12.6s / 写760字=25s。
    #   画风细节交给树和画风模块，不让 VL 写分析报告。
    _measured = ""
    try:
        import style_probe as _sp
        _measured = _sp.summary_hint(image)
        _ln = _measured.splitlines()[1] if len(_measured.splitlines()) > 1 else ""
        print("%s \U0001f4d0 \u753b\u98ce\u6d4b\u91cf\uff1a%s" % (TAG, _ln[:150]))
    except Exception as _spx:
        print("%s \u26a0\ufe0f \u6d4b\u91cf\u5931\u8d25\uff1a%s" % (TAG, _spx))

    # ★ 测量只用于日志与排查，不再塞进提示词（模型会复述数字）
    prompt = (
              "Reverse-engineer this image into a prompt recipe that would recreate "
                "its LOOK. Output exactly three lines, nothing else.\n"
                "Write only what is clearly visible in this picture. When something is unclear, "
                "leave it out rather than guessing.\n"
                "Line 1 starts with [RECIPE] and gives 8~12 short phrases about HOW this image is painted. "
                "Spend at least two phrases on shadows: where they fall, what shape they take, and how hard or soft their edge is. "
                "Spend at least two phrases on the brush marks (how the strokes are made, their size, "
                "pressure and edge) and two on shading (how skin, hair and cloth carry their light and "
                "shadow, with what kind of gradients or shapes). "
                "Then cover, only where visible: linework colour and weight, colour application, "
                "ornament or pattern, particles or atmosphere, finishing texture, recurring motif. "
                "Every phrase is a visible fact about painting, not an object. "
                "The head-to-body ratio goes in as a number. Write only the phrases, no layer names.\n"
                "Line 2 starts with [ANCHOR] and picks 1~2 labels ONLY from this list, "
                "whichever the image truly looks like: watercolor (medium), traditional media, "
                "painterly, cel shading, flat color, airbrushed, 3D render, photograph, "
                "pixel art, ink drawing, pencil drawing, semi-realistic, anime. "
                "Never use words about body proportions, character design, emotion "
                "or quality. If nothing fits, write unsure.\n"
                "Line 3 starts with [CONTENT] and lists, in lowercase tags: who they are, "
                "what they wear, what they do or hold, where they are, one shot size and "
                "one camera angle.\n"
                "Name an object only when you are certain what it is. Marks, spots, blotches "
                "or colour patches that belong to the artwork count as pattern or paint.\n"
                "Never name an art movement. No numbering, no colons, no extra sentences.\n")

    toks = None
    for _kw in (dict(image=image, skip_template=False, min_length=1, thinking=False),
                dict(image=image, skip_template=False, min_length=1),
                dict(image=image)):
        try:
            toks = clip.tokenize(prompt, **_kw)
            break
        except TypeError:
            continue
    if toks is None:
        raise RuntimeError("该模型的 tokenize 不接受 image（不是 VL 模型）")
    ids = clip.generate(toks, do_sample=True, max_length=160, temperature=0.3,
                        top_k=40, top_p=0.9, min_p=0.0, repetition_penalty=1.0, seed=0)
    text = clip.decode(ids)
    _r, sep, _t = str(text).partition("</think>")
    _out = (_t if sep else str(text)).strip()
    # ★ V1.2.4：**看图这条**才带测量前缀，回显在此处落地前删掉
    _out, _drop = _strip_measure_echo(_out, "看图")
    # ★ V1.2.5：用测量值纠正可证伪的误判（edge 高却说无稿、specular 高却说哑光）
    try:
        import style_probe as _sp2
        _d, _ = _sp2.probe(image)
        _low = _out.lower()
        if _d.get("edge", 0) >= 0.08 and "lineart absent" in _low:
            _out = _out.replace("lineart absent", "lineart present")
            print("%s 🔧 纠正：无稿->有线稿（edge %.2f）" % (TAG, _d.get("edge")))
        if _d.get("specular", 0) >= 0.05 and "matte" in _low:
            _out = _out.replace("matte highlights", "glossy specular highlights")
            print("%s 🔧 纠正：哑光->镜面（specular %.3f）" % (TAG, _d.get("specular")))
    except Exception as _spe:
        print("%s ⚠️ 纠正失败：%s" % (TAG, _spe))
    return _out


class _ExtSrv:
    """把外接 CLIP（Qwen3-VL / qwen3.5）伪装成 _Server，复用 `with ... as srv` 的写法。

    ★ 2026-11-01 用户要求：**接了外接模型就用它，没接才用自带 llama-server**。
    """

    def __init__(self, clip):
        self.clip = clip

    def complete(self, system, user, n_predict=256, temp=0.7, **kw):
        return _clip_complete(self.clip, system, user, n_predict, temp)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class AnimaPromptWriter:
    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "描述": ("STRING", {"multiline": True, "default": "",
                                    "tooltip": "中文画面描述。也可写 模式:丰富|简约 | 描述:…"}),
                # ⚠️ 主开关。放在最前面是有意的：它决定这次执行干哪一段。
                "模式": (["仅处理原文", "自动丰富"], {
                    "default": "自动丰富",
                    "tooltip": "两档，直白：\n\n"
                               "· **仅处理原文**：只把「描述」里已有的东西整理成 tag/中文，"
                               "**不扩写、不新增元素**。\n"
                               "  （适合你已经写得很清楚、只想让节点做整理时）\n"
                               "· **自动丰富**：输入信息不足时，像 GPT 那样**猜意图、补画面内容**"
                               "（场景/主体/关系/证据），补到约 250~350 字就停，不注水。\n\n"
                               "老工作流的「简单/简约」-> 仅处理原文；「丰富/模创」-> 自动丰富。"}),
                "模型": (model_choices() or [AUTO_MODEL], {
                    # ★ 默认选**排第一的那个**（按 _model_rank：优先 Qwen3、压低 3.5）。
                    #   「自动(按体积挑)」这一项**已取消** —— 见 model_choices() 的说明。
                    "default": (model_choices() or [AUTO_MODEL])[0],
                    "tooltip": "用哪个 GGUF 跑。列表是**插件加载时**扫模型目录得到的，\n"
                               "新丢进去的 gguf 要重启 ComfyUI 才会出现。\n"
                               "额外目录写在插件目录的 model_dirs.txt 里（一行一个）。\n"
                               "⚠️ 阶段②若全部命中词库，压根不会起服务，这一项不影响。\n"
                               "⚠️ 没有「自动」档：实测自动按体积挑会在你不知情的时候换模型\n"
                               "（先偷偷选了 Qwen3.5，加进 8B 之后又会偷偷换成 8B），所以取消，\n"
                               "**必须是显式选定的那一个**。"}),
                "生成角色": ("BOOLEAN", {"default": True}),
                "生成衣着": ("BOOLEAN", {"default": True}),
                "生成动作": ("BOOLEAN", {"default": True}),
                "生成环境": ("BOOLEAN", {"default": True}),
                "生成画风": ("BOOLEAN", {"default": True}),
                # ⚠️ 同样加在必填项**最后**（打乱位置会让老工作流的控件值整体错位）
                "生成镜头": ("BOOLEAN", {"default": True,
                    "tooltip": "⑥镜头 = 景别（特写/半身/全身/远景）+ 视角（俯视/仰视/侧面/背面）。\n"
                               "它和⑤画风一样是**选择**：描述里不会写，但成品提示词需要。"}),
                # ⚠️ 新控件一律加在**必填项最后**：ComfyUI 按位置存控件值，
                #    插在中间会让老工作流的开关整体串位。
                # ⚠️ 这两个下拉**必须留在 required**：放 optional 会被渲染成
                #    "输入插槽式"控件，还会把那一排文本框挤掉（实测踩过）。
                #    代价：它们排在文本框之前，加新控件会让文本框的存档错位 ——
                #    **改完这类布局后要右键 -> Fix node (recreate) 重建一次节点**。
            },
            "optional": {
                # 🔌 单一外接口（2026-11-01 用户定）：只留「外接图片」。
                #   接了 -> 让 VL 模型看图，转成"画面+画风"描述，补充进「描述」。
                #   没接 -> 自动忽略，行为和以前完全一样。
                #   前提：所选模型必须是 VL（[CLIP] qwen3vl_*）；gguf 看不见图，会出声并忽略。
                # ★ 2026-11-16：和官方一样，允许把 CLIPLoader 的输出接进来。
                #   好处：ComfyUI 会缓存这个 CLIP，不再每次运行重新加载（官方 9s 的原因）。
                "外接模型": ("CLIP", {"forceInput": True,
                                    "tooltip": "把 CLIPLoader（qwen3vl_8b，type=ideogram4）的 CLIP 接这里。\n"
                                               "接了就不再内部加载，速度和官方一致；\n"
                                               "不接则按“模型”下拉框自行加载。"}),
                "外接图片": ("IMAGE", {"forceInput": True,
                                    "tooltip": "🔌 外接参考图：用 VL 模型看图，自动补充画面/画风描述。\n"
                                               "没接就忽略；非 VL 模型会提示并忽略。"}),
                "框1角色": ("STRING", {"multiline": True, "default": "",
                                      "tooltip": "✏️ **二级编辑入口**：这里的内容会直接生效。\n"
                                                 "改完再运行 = 以六框为准，只重算你改过的行。"}),
                "框2衣着": ("STRING", {"multiline": True, "default": ""}),
                "框3动作": ("STRING", {"multiline": True, "default": ""}),
                "框4环境": ("STRING", {"multiline": True, "default": ""}),
                "框5画风": ("STRING", {"multiline": True, "default": ""}),
                "框6镜头": ("STRING", {"multiline": True, "default": ""}),
                "整体框": ("STRING", {"multiline": True, "default": ""}),
                # ★ 新流程的人工闸门
                "中文tag框": ("STRING", {"multiline": True, "default": "", "tooltip": "🔒 只读展示：双语清单（中文＋english）；改它不生效（改上面的六框）。",
                                        "tooltip": "★ 你要核对的就是这个框 ★\n\n"
                                                   "阶段①的产物：每行一个原子中文标签，圈号表示块。\n"
                                                   "例：\n"
                                                   "    ① 狐耳\n"
                                                   "    ② 水手服\n"
                                                   "    ③ 盘腿坐\n\n"
                                                   "在这里删掉模型编多的、改掉拆错的，\n"
                                                   "然后再跑阶段② —— 它会拿这个框里的内容去查词库。\n"
                                                   "阶段②只读这个框，**不会回写**（免得覆盖你的编辑）。"}),
                "中文注释": ("STRING", {"multiline": True, "default": "",
                                      "tooltip": "每个中文标签走了哪条路：库命中 / 库拼出 / 模型译。\n"
                                                 "**库选错词就在这里看**（排序救不了的那种错），\n"
                                                 "看到不对就回「中文tag框」改掉那个中文词。"}),
                # ★ 放在**可选区最后**：ComfyUI 按位置存 widgets_values，
                #   插在中间会让已有工作流的框值整体错位（§56.2 的坑）。
                "输出语言": (["英文", "中文"], {
                    "default": "英文",
                    "tooltip": "· **英文（默认，给 anima 用）**：纯 tag 逗号串（块内逗号、块间句号）。\n"
                               "  anima 的编码器是 Qwen3-0.6B，训练分布就是 danbooru 风格 tag；\n"
                               "  括号/小标题/画质词对它是**分布外噪声**（实测准确度明显下降，故不做分段）。\n"
                               "· 中文：**阶段②完全不调模型**，输出【角色特征】【服装细节】… 结构化中文，\n"
                               "  给 Qwen-Image-2.1 / MOSS（编码器是语言模型，吃分段小标题）。"}),
                "画风强度": (["自动", "弱", "中", "强"], {
                    "default": "弱",
                    "tooltip": "· 弱（默认）：画风词留 3 个 —— 2B base 实测最稳\n· 中：留 6 个\n· 强：全部保留（只加词数，不在开头重复；2.9B 实测不适合但留着备用）\n· 自动 = 中（6 个）"}),
            },
            "hidden": {"unique_id": "UNIQUE_ID"},
        }

    RETURN_TYPES = ("STRING",)
    RETURN_NAMES = ("提示词",)
    FUNCTION = "write"
    CATEGORY = "Anima/提示词"
    DESCRIPTION = ("中文描述 -> 原子中文tag（人工核对）-> 词库匹配 -> 六块英文。\n"
                   "命中库的直接用标准写法；未命中的交本地 4B 模型翻成英文短语。")

    @classmethod
    def IS_CHANGED(cls, **kw):
        return float("nan")          # 每次都重跑

    # ---- 内部小工具：所有出口都走 _finish，避免"有的分支忘了带某个 ui 键" ----
    def _empty(self, note, expanded=None, tags=None, switch_stage=False):
        # ui.text 仍然 7 个（控件显示用）；socket 只有一个（整体/提示词）
        r = self._finish([""] * 7, ("",), cn=[note], tags=tags,
                         stage=[SWITCH_TO_2] if switch_stage else None)
        if expanded is not None:
            r["ui"]["expanded"] = [expanded]
        return r

    def write(self, *args, **kwargs):
        """V1.1.6：统一出口——任何模式跑完都卸载本地模型，释放显存。"""
        try:
            return self._write_impl(*args, **kwargs)
        finally:
            if os.environ.get("ANIMA_RELEASE", "1") != "0":
                try:
                    release_local_llm()
                    print("%s \U0001f9f9 任务结束，已卸载模型（显存释放）" % TAG)
                except Exception as _erz:
                    print("%s \u26a0\ufe0f 卸载失败：%s" % (TAG, _erz))

    def _finish(self, text, result, cn=None, tags=None, stage=None):
        """V1.1.6：统一出口——模式只准备 text/result，拼 ui 只写一次。"""
        ui = {"text": text}
        if cn is not None:
            ui["cn"] = cn
        if tags is not None:
            ui["tags"] = tags
        if stage is not None:
            ui["stage"] = stage
        return {"ui": ui, "result": result}

    def _write_impl(self, 描述, 模式, 阶段=None, 思考=None,
              模型=AUTO_MODEL, 生成角色=True, 生成衣着=True, 生成动作=True,
              生成环境=True, 生成画风=True, 生成镜头=True,
              拆解来源="原话+拓展(默认)", 流程="自动（一步到底）",
              外接图片=None, 外接模型=None, 外接文本="", 外接tag="",
              输出来源="中文tag框（逐标签，默认）",
              框1角色="", 框2衣着="", 框3动作="", 框4环境="", 框5画风="",
              框6镜头="", 整体框="", 中文tag框="", 拓展框=None, 中文注释="", 输出语言="英文",
              画风强度="自动",
              unique_id=None, **_ignored):
        # ─────────────────────────────────────────────────────────────
        # 每轮必须清空的"运行期全局"（1.2.0 遗留：只在成功时写 -> 会残留上一轮）
        #   _VL_STYLE_TXT   VL 逆向出的配方段（[STYLE]）
        #   _VL_FACETS      VL 带回的画风属性
        #   _VL_EV_LAST     上一轮的证据词
        #   _VL_RECIPE_TXT  上一轮的配方文本（不登记会导致换图沿用旧配方）
        #   _VL_ANCHOR_TXT  上一轮的风格锚
        # 清空失败会表现为：换图后画风仍带上一张的影子。新增全局请一并登记。
        # ─────────────────────────────────────────────────────────────
        # ★ 每轮开始清空上一轮的 VL 配方（否则上一张图的画风会残留）
        globals()["_VL_STYLE_TXT"] = ""
        globals()["_VL_RECIPE_TXT"] = ""
        globals()["_VL_ANCHOR_TXT"] = ""
        try:
            globals().get("_VL_FACETS", {}).clear()
            globals()["_VL_EV_LAST"] = {}
        except Exception:
            pass
        # `**_ignored` 是为了**向后兼容**：UI 重构删掉的四个控件
        # （输出方式/用拓展中文/显存策略/启用）如果还被外部脚本按名传进来，
        # 不要直接抛 TypeError —— 那是"界面改了、调用方没改"的正常过渡。
        # 2026-10-19 UI 重构后，这 4 项**不再是控件**（用户说"意义不明"），
        # 后端按固定值跑：块输出 / 用拓展 / 显存自动 / 启用。
        输出方式 = "块输出"
        用拓展中文 = "是(更丰富)"
        显存策略 = "自动"
        启用 = True
        # 思考只给**生成步骤**（拓展/拆解/补漏）；翻译步骤一律不思考（用户 2026-10-19）
        think = bool(思考)
        # ---- 生成开关：只处理勾选的块 ----
        _sw = {"①": 生成角色, "②": 生成衣着, "③": 生成动作,
               "④": 生成环境, "⑤": 生成画风, "⑥": 生成镜头}
        only = [s for s in BLOCKS if _sw[s]]
        if not 启用:
            return self._empty("节点已关闭（启用=否）。")
        if not only:
            return self._empty("六块全关了，没有东西可生成。")

        # ★ 2026-10-29：**思考已取消**（用户要求默认关、并去掉开关）——
        #   老工作流可能还带着 思考 这个值，收到也一律忽略。
        think = False

        # ★ V1.1.6：老的「阶段①/阶段②」两段路径已整体删除。
        #   老工作流若仍按名传「阶段」，这里只做占位，不参与任何分派。
        # ★ V1.1.3：**两套引擎互斥**——每次运行前按当前选择重设，并释放另一套。
        #   否则：GGUF 占 5.4G + CLIP 6.8G 争 8G 显存 -> 加载超长；
        #   用过 CLIP 后全局状态不重置 -> 回不去 GGUF。
        _is_clip_model = str(模型 or "").startswith("[CLIP]")
        if _is_clip_model:
            release_local_llm()
            print("%s 🧠 引擎切换：CLIP（文本+看图）" % TAG)
        else:
            release_clip_cache()
            if 外接图片 is not None:
                print("%s ⚠️ 当前是 GGUF（无读图能力），已忽略外接图片" % TAG)
                外接图片 = None
            外接模型 = None
            # ★ 恢复被 CLIP 路线 monkeypatch 掉的 enrich_once，否则回不去 GGUF
            try:
                globals()["enrich_once"] = _ENRICH_ORIG
            except Exception:
                pass
            print("%s 🧠 引擎切换：GGUF（仅文本）" % TAG)
        # ★ 2026-11-01：模型选的是 `[CLIP] xxx.safetensors` -> 用 ComfyUI 加载器装成 LLM
        # ★ V1.1.3：没有图就不加载 CLIP（省 6.8GB 和每次 6 秒）
        # ★ 没图就不加载 CLIP（文本反正走 GGUF），省 6.8GB 和一次加载
        if (str(模型 or "").startswith("[CLIP] ") and 外接模型 is None
                and 外接图片 is not None):
            _c = load_clip_cached(str(模型)[7:].strip())
            if _c is not None:
                外接模型 = _c
        # 2026-11-02：把"画风 -> 技法词"的生成能力交给当前模型（外接或自带）
        try:
            set_recipe_llm(lambda sp, up, **k: enrich_once(模型, 显存策略, sp, up, **k))
        except Exception:
            pass
        if 外接模型 is not None:
            print("%s 🔌 外接模型已接入：全部 LLM 请求走它（不启动 llama-server）" % TAG)
            # ★ 2026-11-18 双路线：
            #   模型下拉 = gguf  -> 文本用 llama-server，外接 CLIP 只负责看图
            #   模型下拉 = [CLIP] -> 文本也用 CLIP（不起 llama）
            if str(模型 or "").startswith("[CLIP]"):
                set_text_engine(外接模型, 模型, 显存策略)
                print("%s 🧠 看图引擎：CLIP（%s）" % (TAG, str(模型)[7:]))
            else:
                set_text_engine(None, 模型, 显存策略)
                print("%s 🧠 文本引擎：llama-server（%s）" % (TAG, str(模型)))
            _clip0 = 外接模型
            globals()["enrich_once"] = (
                lambda mc, vp, sp, up, n_predict=256, temp=0.7, **kw:
                _clip_complete(_clip0, sp, up, n_predict, temp))
        else:
            # ★ V1.1.3：gguf 路线：文本引擎必须重设为进程内，否则会用上一次残留的 CLIP
            set_text_engine(None, 模型, 显存策略)
            print("%s 🧠 文本引擎：进程内 GGUF（%s）"
                  % (TAG, os.path.basename(str(模型))))
        # ★ 2026-11-01 用户定：只留「外接图片」一个口。
        #   有图 -> 让 VL 看图写"画面+画风"描述，补充进「描述」；没图 -> 忽略。
        # 用户原文（锚点检查只认它，图片/外接文本的合并不能污染）
        _user_text = str(描述 or "").strip()
        _PURE_IMAGE = False
        _INPUT_CLASS, _INPUT_NAME = classify_input(_user_text, has_image=外接图片 is not None)
        import time as _t
        _T0 = _t.time()
        def _lap(msg):
            print("%s ⏱[%6.2fs] %s" % (TAG, _t.time() - _T0, msg))
        print("%s 🧾 输入类别：第 %d 类 · %s" % (TAG, _INPUT_CLASS, _INPUT_NAME))
        # ★ 2026-11-15：模型是 [CLIP] 时，辅助调用会另起 llama-server -> 这些步骤全部跳过
        _CLIP_MODE = str(模型 or "").startswith("[CLIP]")
        if 外接图片 is not None:
            _cap = ""
            _vl = 外接模型
            if _vl is None:
                print("%s ⚠️ 接了外接图片，但当前模型不是 VL（[CLIP] qwen3vl_*），已忽略图片"
                      % TAG)
            else:
                try:
                    # ★ 给 VL 的是**洗好的英文 tag**，不是原始中文
                    _lap("VL 之前：开始构造 hint")
                    _hint_en = ", ".join(e for _z, e in _seg_zh(_user_text) if e) or str(描述 or "")
                    _lap("hint 构造完成，准备调用 VL")
                    _cap = _clip_caption(_vl, 外接图片, _hint_en)
                    _lap("VL 返回（%d 字）" % len(str(_cap or "")))
                    _cs = str(_cap or "")
                    _mk = re.search(r"[①【]", _cs)
                    _head = _cs[:_mk.start()] if _mk else _cs
                    _head = " ".join(_head.split())
                    if len(_head) > 80:
                        _VL_FACETS["style"] = _head
                        print("%s 🎨 VL 画风段落已保留（%d 字）" % (TAG, len(_head)))
                except Exception:
                    pass
                    print("%s 🖼 外接图片已解析：%s" % (TAG, (_cap or "")[:60]))
                except Exception as _e:
                    print("%s ⚠️ 外接图片解析失败（忽略）: %s" % (TAG, _e))
            # ★ 2026-11-15 用户定：「仅处理原文」时，VL 只负责**画风**，
            #   不把看图内容并进种子（否则等于用图补原文，违背该模式）。
            _strict_vl = str(模式 or "").startswith("仅")
            if _cap and _strict_vl:
                if not _VL_FACETS.get("style"):
                    # ★ 2026-11-15：3VL 把画风写在 § 属性行里，优先用它
                    _sf = str(_VL_FACETS.get("raw") or "").strip()
                    _VL_FACETS["style"] = (" ".join(_sf.split()) if _sf
                                           else " ".join(str(_cap).split()))[:300]
                print("%s 🖼 原文模式：VL 只贡献画风，不并入种子" % TAG)
            elif _cap and _INPUT_CLASS == 5:
                # 纯图：VL 出的 tags 就是全部内容，直接进清洗，不进树
                # ★ V1.2.2：VL 给的配方分两段，[STYLE] 给 ⑤，[CONTENT] 进描述
                _stxt, _ctxt = "", _cap
                try:
                    _cstr = str(_cap or "")
                    # ★ 解析 [ANCHOR]（提示词样式的风格名，放 ⑤ 最前）
                    _atxt = ""
                    if "[ANCHOR]" in _cstr:
                        _a0 = _cstr.split("[ANCHOR]", 1)[1]
                        if "[CONTENT]" in _a0:
                            _a1, _c2 = _a0.split("[CONTENT]", 1)
                            _atxt, _ctxt = _a1.strip(" ,\n"), _c2.strip(" ,\n")
                        else:
                            _atxt = _a0.strip(" ,\n")
                        _OKA = ("watercolor", "traditional media", "painterly", "cel",
                                "flat color", "airbrushed", "3d", "photograph", "pixel",
                                "ink drawing", "pencil", "semi-realistic", "anime", "gouache",
                                "acrylic", "oil", "marker")
                        _BAD = ("chibi", "deformed", "big head", "small body", "head tall",
                                "cute", "vibrant", "beautiful", "kawaii", "adorable",
                                "pretty", "quality")
                        _al = [w.strip() for w in _atxt.split(",") if w.strip()]
                        _al = [w for w in _al if not any(b in w.lower() for b in _BAD)]
                        _al = [w for w in _al if any(o in w.lower() for o in _OKA)]
                        # ★ 干频证据：有可见笔触/笔压/渐隐尾 -> 不得选 airbrushed，改 painterly
                        _brushy = any(k in _cstr.lower() for k in (
                            "brush strokes", "brushwork", "uneven pressure", "tapered", "dry brush",
                            "rough lines", "visible strokes"))
                        if _brushy:
                            _al = [("painterly" if w.lower().strip() == "airbrushed" else w) for w in _al]
                        _AMAP = {"painterly": "painterly rendering",
                                 "airbrushed": "airbrushed illustration",
                                 "watercolor": "watercolor medium",
                                 "cel": "cel shading",
                                 "flat color": "flat color fill",
                                 "pixel": "pixel art",
                                 "pencil": "pencil drawing",
                                 "ink": "ink drawing"}
                        _al = [_AMAP.get(w.lower().strip(), w) for w in _al]
                        _atxt = ", ".join(_al[:2])
                        if _atxt and "unsure" not in _atxt.lower():
                            globals()["_VL_ANCHOR_TXT"] = _atxt
                            print("%s ⚓ 风格锚：%s" % (TAG, _atxt[:100]))
                    # [RECIPE] 优先：CLIP 自给的成套技法词
                    if "[RECIPE]" not in _cstr and ("[CONTENT]" in _cstr or "[ANCHOR]" in _cstr):
                        # 模型偶尔忘了写标记：把第一个标记之前的内容当作配方
                        _head = _cstr
                        for _mk in ("[CONTENT]", "[ANCHOR]", "[STYLE]"):
                            if _mk in _head:
                                _head = _head.split(_mk, 1)[0]
                        _head = _head.strip(" ,\n")
                        if len(_head) > 15:
                            globals()["_VL_RECIPE_TXT"] = _head
                            print("%s \U0001f9ea CLIP 配方（无标记兜底）：%s" % (TAG, _head[:100]))
                    if "[RECIPE]" in _cstr:
                        _r0 = _cstr.split("[RECIPE]", 1)[1]
                        for _mk in ("[ANCHOR]", "[CONTENT]", "[STYLE]"):
                            if _mk in _r0:
                                _r0 = _r0.split(_mk, 1)[0]
                        _rtxt = _r0.strip(" ,\n")
                        if _rtxt:
                            globals()["_VL_RECIPE_TXT"] = _rtxt
                            print("%s \U0001f9ea CLIP 配方：%s" % (TAG, _rtxt[:120]))
                    if "[STYLE]" in _cstr:
                        _s0 = _cstr.split("[STYLE]", 1)[1]
                        if "[CONTENT]" in _s0:
                            _s1, _c1 = _s0.split("[CONTENT]", 1)
                            _stxt, _ctxt = _s1.strip(" ,\n"), _c1.strip(" ,\n")
                        else:
                            _stxt = _s0.strip(" ,\n")
                    if _stxt:
                        globals()["_VL_STYLE_TXT"] = _stxt
                        print("%s 🧪 VL 配方段：%s" % (TAG, _stxt[:110]))
                except Exception as _rce:
                    print("%s ⚠️ 配方分段失败：%s" % (TAG, _rce))
                # ★ 内容段独立提取（模型常常不给 [STYLE]，只有 [RECIPE]/[CONTENT]）
                if "[CONTENT]" in _cstr:
                    _c0 = _cstr.split("[CONTENT]", 1)[1]
                    for _mk in ("[RECIPE]", "[ANCHOR]", "[STYLE]"):
                        if _mk in _c0:
                            _c0 = _c0.split(_mk, 1)[0]
                    _ctxt = _c0.strip(" ,\n")
                    print("%s \U0001f4cb 内容段：%d 字" % (TAG, len(_ctxt)))
                for _m in ("[RECIPE]", "[ANCHOR]", "[CONTENT]", "[STYLE]"):
                    _ctxt = str(_ctxt).replace(_m, "")
                描述 = normalize_caption(_ctxt)
                _PURE_IMAGE = True
                print("%s 🖼 纯图：VL 输出直接进清洗（不跑树/理解层）" % TAG)
            elif _cap:
                描述 = (str(描述 or "").strip() + "\n" + _cap).strip()
        # ★ V1.1.3：**CLIP 只看图，文本一律走 GGUF**
        #   实测：CLIP 生成 ~4 tok/s（长提示词更慢），GGUF 进程内 32 tok/s。
        if _is_clip_model:
            release_clip_cache()
            外接模型 = None
            _gguf_pick = next((m for m in model_choices()
                               if str(m).lower().endswith(".gguf")), None)
            if _gguf_pick:
                set_text_engine(None, _gguf_pick, 显存策略)
                print("%s 🔁 看图完成：已释放 CLIP，文本改用 GGUF（%s）"
                      % (TAG, os.path.basename(str(_gguf_pick))))
        # ★ 2026-11-01：外接文本作为**补充**并入描述（参考图 -> QwenVL 的输出走这里）
        _ext_txt = str(外接文本 or "").strip()
        if _ext_txt:
            print("%s 🔌 外接文本 %d 字：补充在描述后面" % (TAG, len(_ext_txt)))
            描述 = (str(描述 or "").strip() + "\n" + _ext_txt).strip()
        # 外接 tag（WD14 等）：一坨英文 tag，直接并进描述 -> 走英文清洗通道
        _ext_tag = str(外接tag or "").strip()
        _ext_tag_merged = False
        if _ext_tag:
            print("%s 🔌 外接 tag %d 字 -> 并入清洗" % (TAG, len(_ext_tag)))
            描述 = (str(描述 or "").strip() + "\n" + _ext_tag).strip()
            _ext_tag_merged = True
        # ★ 路由日志：只剩一条路径 —— 一步到底（刻板印象树）
        print("%s 🧭 路由：流程=%s 模式=%s -> **一步到底（树）**"
              % (TAG, 流程, 模式))

        # ★ 2026-10-31 用户定的运行规则：
        #   六框有内容 -> **用六框**；六框空 -> 用「描述」；描述改过 -> 前端已清空六框。
        _bx = [(BL[i], x) for i, x in enumerate(
            (框1角色, 框2衣着, 框3动作, 框4环境, 框5画风, 框6镜头))]
        _bx_txt = "\n".join(str(x or "").strip() for _n, x in _bx).strip()
        if _bx_txt:
            # ============================================================
            # 阶段二：**微改**（用户 2026-10-31 定的分层）
            #   一级=描述（变了就重新长树）；二级=六框（中文，可改）
            #   六框是**唯一编辑入口**：未改的行复用上次英文（0 成本），
            #   只有改过/新增的行才翻译。回传的六框**仍是中文**（节点内保中文）。
            # ============================================================
            _swb0 = {"角色": 生成角色, "衣着": 生成衣着, "动作": 生成动作,
                     "环境": 生成环境, "画风": 生成画风, "镜头": 生成镜头}
            # ★ 2026-11-02 用户实测：六框里是"一行一个块、用、分隔"
            #   以前只按换行切 -> 整块被当成 1 个 tag，缓存全不命中、翻译整行，最后全丢。
            _SEP = re.compile(r"[\n、,，;；]+")
            _box_lines = {k: [x.strip() for x in _SEP.split(str(t or "")) if x.strip()]
                          for k, t in _bx}

            # 缓存 = 「中文tag框」里的 中文（english）（上一轮的翻译结果）
            _cache = {}
            def _key(z):
                return re.sub(r"\s+", "", str(z or "")).strip("、,，,;")
            for _ln in re.split(r"[\n、,，;；]+", str(中文tag框 or "")):
                _m = re.match(r"^\s*[①②③④⑤⑥]?\s*(.+?)[（(]([^）)]*)[）)]\s*$", _ln.strip())
                if _m and _m.group(1).strip() and _m.group(2).strip():
                    _cache[_key(_m.group(1))] = _m.group(2).strip()

            def _only_zh(ln):
                return re.sub(r"[（(][^）)]*[）)]\s*$", "", ln).strip()

            _miss = []
            for _k, _lines in _box_lines.items():
                for _ln in _lines:
                    _zh = _only_zh(_ln)
                    if _zh and _zh not in _cache and _zh not in _miss:
                        _miss.append(_zh)
            if _miss:
                _q = "\n".join("%d. %s" % (i + 1, z) for i, z in enumerate(_miss))
                _rawt = enrich_once(
                    模型, 显存策略,
                    "把下面每一行中文翻成动漫图像 tag 的英文，一行对一行、编号对齐，"
                    "只写英文，不要解释。", _q,
                    n_predict=40 * len(_miss) + 60, temp=0.15)
                for _ln in str(_rawt or "").split("\n"):
                    _m2 = re.match(r"\s*(\d+)[.、)]\s*(.+)", _ln)
                    if not _m2:
                        continue
                    _i2 = int(_m2.group(1)) - 1
                    if not (0 <= _i2 < len(_miss)):
                        continue
                    _v2 = _m2.group(2).strip()
                    # ★ 2026-11-02 qwen3.5 会把"翻译"结果又吐回中文 -> 这种不算数
                    if _CJK_ANY.search(_v2):
                        _ib = lex.best(_miss[_i2])
                        _vb = None
                        if _ib is not None:
                            try:
                                _vb = (lex.load()["entries"][_ib] or [None])[0]
                            except Exception:
                                _vb = None
                        if _vb and not _CJK_ANY.search(str(_vb)):
                            _v2 = str(_vb)
                        else:
                            print("%s ⚠️ 翻译返回中文，丢弃：%s" % (TAG, _v2[:20]))
                            continue
                    _cache[_key(_miss[_i2])] = _v2

            # ★ 2026-11-01 修：缓存没命中的行**必须补齐**，否则整体框会缺块/为空
            _lost = []
            for _kname in BL:
                for _ln in _box_lines.get(_kname, []):
                    _z = _only_zh(_ln)
                    if _z and not _cache.get(_z):
                        _lost.append(_z)
            if _lost:
                try:
                    _q2 = "\n".join("%d. %s" % (i + 1, z) for i, z in enumerate(_lost))
                    _raw2 = enrich_once(模型, 显存策略,
                                        "把下面每一行中文翻成动漫图像 tag 的英文，一行对一行、"
                                        "编号对齐，只写英文，不要解释。", _q2,
                                        n_predict=40 * len(_lost) + 60, temp=0.15)
                    for _ln2 in str(_raw2 or "").split("\n"):
                        _m3 = re.match(r"\s*(\d+)[.、)]\s*(.+)", _ln2)
                        if _m3:
                            _i3b = int(_m3.group(1)) - 1
                            if 0 <= _i3b < len(_lost):
                                _cache[_lost[_i3b]] = _m3.group(2).strip()
                except Exception as _e2:
                    print("%s ⚠️ 微改补译失败: %s" % (TAG, _e2))
            _b9, _all9, _tag9 = [], [], []
            _per9 = {k: [] for k in BL}          # ★ 2026-11-15 按块收集，组装时才能分清画风
            for _i3, _kname in enumerate(BL):
                _lines = _box_lines.get(_kname, [])
                if not _swb0[_kname]:
                    _b9.append("")
                    continue
                # ★ 2026-10-31：六框**永远是中文**。哪怕进来的是英文（旧版本/手输），
                #   也先反查成中文再回传 —— 否则"加一个词再跑"就整块变英文。
                _shown = []
                for _ln in _lines:
                    _z = _only_zh(_ln)
                    if not _z:
                        continue
                    if re.search(r"[\u4e00-\u9fff]", _z):
                        _shown.append(_z)
                    else:
                        _shown.append(lex.en_to_zh(_z) or _z)
                _b9.append(", ".join(_shown))
                for _ln in _lines:
                    _zh = _only_zh(_ln)
                    _en = _cache.get(_key(_zh), "")
                    if _en:
                        _all9.append(_en)
                        _per9[_kname].append(_en)
                    _tag9.append("%s %s（%s）" % ("①②③④⑤⑥"[_i3], _zh, _en))
            print("%s 🔬 微改汇总：块数=%d 行数=%d 命中=%d 整体前80=%r"
                  % (TAG, len([x for x in _b9 if x]), sum(len(v) for v in _box_lines.values()),
                     len(_all9), ""))
            if not _all9:
                # 翻译全失败（模型没起来/吐中文）-> 至少别给空，保留中文并出声
                # 用**框里原始的写法**兜底（英文输入就还是英文，中文就是中文）
                _raw_all = []
                for _k5 in BL:
                    _raw_all.extend(_box_lines.get(_k5, []))
                _whole9 = ", ".join(_raw_all)
                print("%s ⚠️ 微改翻译全失败：用六框原文兜底（%d 行）" % (TAG, len(_raw_all)))
            else:
                # ★ 2026-11-15 用户报：微改路径输出「画风在最前 + 末尾一堆配方」。
                #   原因：把全部 tag 当成画风去 style_boost，还把画风排在最前。
                #   现在：按 ①②③④⑥ 顺序拼，⑤ 单独放最后，并过滤充贫词/近义折叠。
                _sty_list9 = [str(t) for t in _per9.get("画风", [])]
                _rest9 = [str(t) for k9 in BL if k9 != "画风" for t in _per9[k9]]
                _rest9 = _fold_dups(_drop_filler(_rest9), cap=3)
                _sty_list9 = _fold_dups([t for t in _drop_filler(_sty_list9)
                                         if t.lower() not in [x.lower() for x in _rest9]], cap=3)[:12]
                _whole9 = no_cjk(", ".join(_rest9 + _sty_list9)) if (_rest9 or _sty_list9) else ""
                if len(_all9) != len(_rest9) + len(_sty_list9):
                    print("%s ✂️ 微改整体：%d -> %d（去重/填充词）"
                          % (TAG, len(_all9), len(_rest9) + len(_sty_list9)))
            print("%s 🔍 进出对照：%r -> %r"
                  % (TAG, (_box_lines.get(BL[0]) or [""])[0][:30],
                     (_b9[0] or "")[:30]))
            print("%s 📌 微改模式：六框 %d 行，复用 %d、新译 %d（描述忽略）"
                  % (TAG, sum(len(v) for v in _box_lines.values()),
                     sum(len(v) for v in _box_lines.values()) - len(_miss), len(_miss)))
            _lap("程序路径完成，准备返回")
            return self._finish(
                _b9 + [_whole9], (_whole9,),
                cn=["【微改】六框 %d 行，新译 %d 行"
                    % (sum(len(v) for v in _box_lines.values()), len(_miss))],
                tags=["\n".join(_tag9)])

        # ★★ 2026-10-29 用户要求：**「描述」里是一堆英文 tag 时，自动清洗+分块**
        #    （不去问模型；只识别、整理、清洗格式：去 ? 行、去频次、下划线转空格、去重）
        # ★ 2026-11-15 用户定：先识别输入类型，再决定路径。
        #   无图 + 仅处理原文 + 中文 tag 串 -> 拆分/查库翻译后走纯程序清洗路径
        _in_lang, _in_kind = detect_input_kind(描述)
        _force_prog = bool(_PURE_IMAGE) if '_PURE_IMAGE' in dir() else False
        if _force_prog:
            print("%s 🖼 纯图模式：直接清洗分块" % TAG)
        if (str(模式 or "").startswith("仅") and 外接图片 is None
                and _in_lang == "zh" and _in_kind == "tags"):
            _conv = zh_tags_to_en(描述)
            if _conv:
                print("%s 🔄 中文 tag 串：拆分+查库翻译（%d 个）" % (TAG, len(_conv.split(","))))
                描述 = _conv
                _force_prog = True
        # ★ V1.1.3 用户定：输入非常长时，**不做丰富**，
        #   只清洗+翻译（否则树会无脑堆词）。
        # ★ V1.1.4 用户定：超长输入（≥50 个 tag 或 ≥60 字）
        #   在「自动丰富」下直接**降档为「仅处理原文」**（清洗+翻译）。
        _LONG_TAGS = int(os.environ.get("ANIMA_LONG_TAGS", "50") or 50)
        _LONG_CHARS = int(os.environ.get("ANIMA_LONG_CHARS", "200") or 200)
        _n_segs = len([x for x in re.split(r"[,，、;；\n]+", str(描述 or "")) if x.strip()])
        _is_zh_out = str(输出语言 or "").startswith("中文")
        if (not _force_prog and 外接图片 is None and not _is_zh_out
                and (_n_segs >= _LONG_TAGS or len(str(描述 or "")) >= _LONG_CHARS)):
            print("%s 📏 输入过长（%d 段 / %d 字）-> 降档为「仅处理原文」（清洗+翻译）"
                  % (TAG, _n_segs, len(str(描述 or ""))))
            _conv = zh_tags_to_en(描述) if _in_lang == "zh" else ""
            if _conv:
                描述 = _conv
            _force_prog = True
        # ★ V1.1.5 用户定：中文模式**短路**——不跑树/拆词/翻译（代码保留）
        if _is_zh_out:   # V1.1.6：中文短路恒开（去掉开关）
            try:
                import zh_preset as _zp
                _zs = _zp.ZH_SYS + "\n\n" + _zp.ZH_CHECK
            except Exception:
                _zs = "把下面原文扩写成一段中文画面描述。"
            # ★ 2026-11-25 用户定：中文画风**不许模型自由写**。
            #   链路：词库（lex.style_lookup -> style_tags.json 的 cn/mean）
            #        -> zh_style 模板拼装 -> 定稿句放**输出第一句**
            #   （Qwen-Image 2.1 官方 PE：风格词放首句最有效；MOSS caption 也靠开头定调）
            _zh_style = ""
            _zsty = None
            try:
                import zh_style as _zsty_mod
                _zsty = _zsty_mod
                _zh_style = str(
                    _zsty.build_style_sentence(str(描述 or "")) or "").strip()
            except Exception as _e0:
                print("%s ⚠️ 画风句拼装失败（本次不写画风句）：%s" % (TAG, _e0))
            if not _zh_style:
                print("%s 🎨 未识别到画风词：本次不拼画风句（第一句交给模型按原文写）"
                      % TAG)
            elif not 生成画风:
                print("%s 🎨 画风句不写（生成画风=关）：%s" % (TAG, _zh_style[:60]))
                _zh_style = ""
            else:
                print("%s 🎨 画风句（词库->模板，放第一句）：%s" % (TAG, _zh_style))
                _zs = (_zs +
                       "\n\n▍本次只写画面，**一个字画风都不要写**（画风句由系统另外拼）。\n"
                       "顺序：角色与表情 → 动作 → 光 → 环境 → 机位 → 收束。\n"
                       "媒材名、笔触、颜料、纸纹、赛璐璐、像素这类词一律不出现。")
            _seed = str(描述 or "").strip()[:600]
            if str(模式 or "").startswith("仅"):
                _seed = "（仅整理原文，不要新增元素）" + _seed
            print("%s ⚡ 中文短路：原文 %d 字 -> 直接出中文（跳过树/拆词/翻译）"
                  % (TAG, len(_seed)))
            _zh = str(enrich_once(模型, 显存策略, _zs, _seed,
                                  n_predict=700, temp=0.4) or "").strip()
            # ★ V1.2.1：灰阶画风不得与彩色词共存（程序层兜底）
            if _zh_style and ("不上彩色" in _zh_style or "灰阶" in _zh_style or "黑白灰" in _zh_style):
                # ★ V1.2.1：矛盾规则（灰阶 vs 彩色）——彩色词库覆盖常见写法，不含黑白灰
                _MONO_BAN = ("暖粉", "粉红", "粉色", "橙红", "橙色", "金色", "金边", "青绿", "青蓝", "天蓝",
                             "湖蓝", "藏青", "靛青", "灰蓝", "赭石", "朱红", "米黄", "杏色", "藕荷", "橄榄",
                             "珊瑚", "薄荷", "酒红", "玫红", "鲜红", "红色", "黄色", "绿色", "紫色",
                             "褐色", "蓝色", "彩色", "上色", "鲜艳", "彩调", "高饱和",
                             # ★ V1.2.1：CLIP 模型爱写的"氛围色"，也与灰阶矛盾
                             "暖黄", "暖橙", "暖光", "红晕", "泛红", "微红", "粉嫩",
                             "金黄", "橙黄", "粉红", "嫩粉", "青蓝色", "翡翠",
                             "红", "黄", "绿", "蓝", "紫", "橙")
                # ★ 用户定：灰阶时允许保留**一处点缀色**（例：草莓红），其余彩色词才删
                _segs = re.split(r"([；;。])", _zh)
                _out_seg, _kept_accent = [], False
                for _sg in _segs:
                    if not _sg:
                        continue
                    if ("点缀色" in _sg or "一处彩色" in _sg) and not _kept_accent:
                        _kept_accent = True
                        _out_seg.append(_sg)
                        continue
                    _orig = _sg
                    for _mb in _MONO_BAN:
                        _sg = _sg.replace(_mb, "")
                    if _sg != _orig:
                        _sg = re.sub(r"，{2,}", "，", _sg).strip("，, ")
                    _out_seg.append(_sg)
                _new_zh = "".join(_out_seg)
                if _new_zh != _zh:
                    _zh = re.sub(r"；{2,}", "；", _new_zh)
                    _zh = re.sub(r"。{2,}", "。", _zh)
                    print("%s 🚫 灰阶画风：已删掉彩色词%s"
                          % (TAG, "（保留了一处点缀色）" if _kept_accent else ""))
            # 清理：去七维标题 / 去灯具名词 / 去术语 / 截 500 字
            for _lb in ("瞬间", "明度结构", "光", "空间与镜头", "色彩",
                        "材质", "收尾", "第一原则", "写完自检", "画风（必须"):
                _zh = _zh.replace("**%s**" % _lb, "")
            for _a2 in ("路灯", "钠灯", "灯管", "灯泡", "台灯", "日光灯"):
                _zh = _zh.replace(_a2, "光源")
            for _ja, _jb in (("主光", "光"), ("补光", "另一侧的光"), ("光比", "亮暗差"),
                             ("硬光", "光边很利"), ("柔光", "光边很软"), ("色温", "色"),
                             ("衰减", "光停"), ("景深", "背景"), ("焦段", "镜头"),
                             ("三分法", "三分位置"), ("电影感", "画面感"), ("stop", "档")):
                _zh = _zh.replace(_ja, _jb)
            _zh = re.sub(r"\d{4}\s*[Kk]", "", _zh)
            _zh = re.sub(r"\d+\s*[:：]\s*\d+", "", _zh)
            _zh = re.sub(r"\s{2,}", " ", _zh).strip()
            # ★ V1.2.1：内容保底——画面段太短就重写一次，再不行就用原文兜底
            _body_check = _zh
            if _zsty is not None:
                try:
                    _body_check = _zsty.strip_style_words(_zh, _zh_style)
                except Exception:
                    _body_check = _zh
            if _zh_style and len(re.sub(r"[\s，,。；;：:]", "", _body_check or "")) < 40:
                print("%s ⚠️ 画面段只剩 %d 字，重写一次" % (TAG, len(_body_check or "")))
                try:
                    _zh2 = str(enrich_once(模型, 显存策略,
                                           _zs.split("◍")[0],   # 去掉本次追加的画风指令
                                           描述, n_predict=700, temp=0.5) or "").strip()
                    _body2 = (_body_check or "")
                    if _zsty is not None:
                        try:
                            _body2 = _zsty.strip_style_words(_zh2, _zh_style)
                        except Exception:
                            _body2 = _zh2
                    if len(_body2) > len(_body_check):
                        _zh = _body2
                        print("%s ✅ 重写生效：画面 %d 字" % (TAG, len(_body2)))
                except Exception as _er3:
                    print("%s ⚠️ 重写失败：%s" % (TAG, _er3))
                if len(re.sub(r"[\s，,。；;：:]", "", _zh or "")) < 40:
                    _zh = str(描述 or "").strip()
                    print("%s 🛟 内容保底：用原文当画面段" % TAG)

            # ★ 2026-11-25：模型自己又写了画风词 -> 删；定稿画风句放最前（第一句）
            if _zh and _zh_style:
                if _zsty is not None:
                    _zh = _zsty.strip_style_words(_zh, _zh_style)
                _zh = _zh.strip().strip("，,、；; ")
                _zbudget = max(120, 500 - len(_zh_style) - 1)
                if len(_zh) > _zbudget:
                    _cut = _zh[:_zbudget]
                    _dot = max(_cut.rfind("。"), _cut.rfind("；"))
                    _zh = (_cut[:_dot + 1] if _dot > 60 else _cut).strip()
                _zh = ((_zh_style + _zh) if _zh else _zh_style).strip()
                print("%s 🎨 已放第一句：画风 %d 字 + 画面 %d 字"
                      % (TAG, len(_zh_style), max(0, len(_zh) - len(_zh_style))))
            if len(_zh) > 360:
                _cut = _zh[:360]
                _dot = max(_cut.rfind("。"), _cut.rfind("；"))
                _zh = (_cut[:_dot + 1] if _dot > 200 else _cut).strip()
            if not _zh:
                print("%s ⚠️ 中文短路没出内容，回退到原流程" % TAG)
            else:
                print("%s ✅ 中文短路完成：%d 字" % (TAG, len(_zh)))
                return self._finish(
                    ["", "", "", "", "", "", _zh], (_zh,),
                    cn=["中文短路：原文直写（不过树）"
                        + ("＋画风句模板" if _zh_style else "")])

        _lap("进入分派：force_prog=%s looks_en=%s" % (_force_prog, looks_like_en_tags(描述)))
        if _force_prog or looks_like_en_tags(描述):
            print("%s 🧭 branch=program（纯图/标签清洗路径）" % TAG)
            # ★ V1.1.5：先把每行内部的逗号也拆开，避免“整行 = 1 个 tag”
            _before = str(描述 or "")
            描述 = normalize_caption_lines(描述)
            if _before.strip() != str(描述 or "").strip():
                print("%s ✂️ 逐行拆分：%d 行 -> %d 个 tag"
                      % (TAG, len(_before.splitlines()), len(str(描述 or "").splitlines())))
            # ★ 2026-10-31 用户："框内的修改根本不生效" —— 根因是这个分支只读「描述」，
            #   重跑就把框覆盖了。现在：**框里有内容就以框为准**（带（english）的行复用，
            #   只翻新写/改过的行）—— 和树模式的增量是同一套机制。
            _pairs, _secs = clean_en_tags(描述)
            _tags = [t for t, _ in _pairs]
            _pre = {}
            if _tags:
                _lap("开始分类 %d 个 tag" % len(_tags))
                _blocks, _unknown, _banned = classify_en_tags(_pairs)
                _lap("分类完成")
                # 符号 -> 块名（BL 用的是中文名）
                _blocks = {SYM[k]: v for k, v in _blocks.items()}
                # 框里带块标的（用户/模型标的）优先覆盖分类器结果
                for _k9, _v9 in (_pre or {}).items():
                    _rest9 = [t for t in _blocks.get(_k9, []) if t not in _v9]
                    _blocks[_k9] = _v9 + _rest9
                # ★ 2026-10-29：**六块开关必须生效**（用户：把角色关了，输出还有角色）。
                #   关掉的块直接清空，且不参与「整体」。
                _sw = {"角色": 生成角色, "衣着": 生成衣着, "动作": 生成动作,
                       "环境": 生成环境, "画风": 生成画风, "镜头": 生成镜头}
                _off = [k for k, on in _sw.items() if not on]
                for _k in _off:
                    _blocks[_k] = []
                # ★ 2026-11-16：这条路径也要清洗（纯图的 VL 输出就走这里）
                #   否则 finished / 60% navy blue / 2-step / a / b 这些全会留下。
                _SLASH = re.compile(r"[/|]")
                for _kb in list(_blocks):
                    _vals = []
                    for _t in _blocks[_kb]:
                        for _piece in _SLASH.split(str(_t)):
                            _piece = " ".join(_piece.split()).strip(" ,;.")
                            if _piece:
                                _vals.append(_piece)
                    _blocks[_kb] = _fold_dups(_drop_filler(_vals), cap=3)
                # ★ 2026-10-29 用户："自动丰富对英文 tag 并没有发挥作用" ——
                #   英文 tag 堆走的是早返回，绕过了补充逻辑。这里补上：
                #   仅处理原文 -> 原样返回；自动丰富且不足 30 个 -> 起服务补到 45。
                _emin2 = int(os.environ.get("ANIMA_ENRICH_MIN", "30") or 30)
                _etgt2 = int(os.environ.get("ANIMA_ENRICH_TO", "45") or 45)
                if (_mode(模式) == "自动丰富" and len(_tags) < _emin2
                        and _INPUT_CLASS != 5):
                    # ★ V1.1.1 用户定：补词也是查表，不让模型编。
                    #   词库没有就保持现有数量，由用户自己决定要不要加。
                    print("%s 📚 tag 偏少（%d），保持现有（不调模型补词）"
                          % (TAG, len(_tags)))
                # ★ 2026-10-31：英文 tag 也要在节点内显示**中文**（输出仍是英文）。
                #   先查词库反查（零成本）；查不到的一次批量翻（起临时服务器）。
                _zhmap = {}
                _missz = []
                for _s0 in BL:
                    for _t0 in _blocks[_s0]:
                        _z0 = lex.en_to_zh(_t0)
                        if _z0:
                            _zhmap[_t0.lower()] = _z0
                        else:
                            _missz.append(_t0)
                if _missz:
                    # ★ V1.1.1 用户定：翻译是**查表**，不该调模型。
                    #   词库查不到就保留英文显示（不影响出图）。
                    print("%s 📖 中文显示：词库外 %d 个（保留英文）"
                          % (TAG, len(_missz)))
                _zof = lambda t_: _zhmap.get(str(t_).lower()) or t_
                # ★ V1.2.4：VL 观察词归 ⑤（线稿/上色/高光/光/材质），由画风强度决定保留数量
                _STYKW = ("lineart", "line art", "outline", "line work", "shading",
                          "highlight", "specular", "matte", "light direction",
                          "contrast", "saturation", "flat color", "flat block",
                          "cel ", "gradient", "grain", "texture", "palette",
                          "brushwork", "brush stroke", "thick paint", "halftone",
                          "coloring", "colour")
                # 色板轴（⑤ 的定义里含「色板」）：VL 给的色名也归 ⑤
                _PALETTE_EN = re.compile(
                    r"\b(black|white|grey|gray|red|orange|yellow|green|blue|"
                    r"purple|pink|brown|beige|teal|cyan|magenta|violet|indigo|"
                    r"gold|golden|silver|navy|maroon|olive|turquoise|lavender|"
                    r"crimson|scarlet|amber|ivory|charcoal|cobalt|emerald|azure|"
                    r"peach|coral|rose|mint|cream)\b", re.I)
                _mv = []
                for _bk0 in list(_blocks):
                    if _bk0 == "画风":
                        continue
                    _keep0 = []
                    for _t0 in _blocks[_bk0]:
                        _l0 = str(_t0).lower()
                        if any(k in _l0 for k in _STYKW):
                            _mv.append(_t0)
                        else:
                            _keep0.append(_t0)
                    _blocks[_bk0] = _keep0
                # ★ V1.2.4：分类器认不出的 VL 观察词（lineart thin / shading soft
                #   gradient / highlights matte / light direction soft ...）落在
                #   _unknown 里，也要归 ⑤ —— 否则纯图路径 ⑤ 恒为 0，强度截断无对象。
                _unk_keep = []
                for _t0 in _unknown:
                    _l0 = str(_t0).lower()
                    if any(k in _l0 for k in _STYKW) or _PALETTE_EN.search(_l0):
                        _mv.append(_t0)
                    else:
                        _unk_keep.append(_t0)
                _unknown = _unk_keep
                if _mv:
                    _blocks["画风"] = list(dict.fromkeys(_blocks.get("画风", []) + _mv))
                    print("%s 🎨 观察词归 ⑤：+%d（%s）" % (TAG, len(_mv), "、".join(_mv[:4])))
                # ★ V1.2.5：媒介词归 ⑤、手势/眼部状态归 ③（VL 新增槽位产生的词要落对地方）
                try:
                    from assemble_util import route_by_kind as _rbk
                    _m_n, _g_n = _rbk(_blocks, "画风", "动作")
                    if _m_n or _g_n:
                        print("%s 🎨 媒介→⑤ %d 个，手势→③ %d 个" % (TAG, _m_n, _g_n))
                except Exception as _rbke:
                    print("%s ⚠️ 媒介/手势归位失败：%s" % (TAG, _rbke))
                # ★ V1.2.1→1.2.2：⑤ 改用「视觉效果五段」（medium/surface/light/edge/color/mood）
                try:
                    from visual_compose import compose as _vcompose
                    import style_probe as _sp3
                    _pd = {}
                    try:
                        _pd, _ = _sp3.probe(外接图片)
                    except Exception:
                        _pd = {}
                    try:
                        _anch = str(globals().get("_VL_ANCHOR_TXT") or "").strip()
                        if _anch:
                            _pd = _pd or {}
                            print("%s ⚓ ⑤ 前置风格锚：%s" % (TAG, _anch[:80]))
                    except Exception:
                        _anch = ""
                    # ★ ⑤ 只留「锚点 + 因素」，五段仅用于裁决（避免重复堆积）
                    _vis = []
                    if _anch:
                        _anch_list = [w.strip() for w in _anch.replace("\n", ",").split(",") if w.strip()]
                        _vis = list(dict.fromkeys(_anch_list + list(_vis)))
                    # ★ 每类 1~2 个词（约 26 个）
                    try:
                        from visual_factors import build_flat as _vflat
                        from visual_compose import resolve as _vres
                        _extra = _vflat(globals().get("_VL_STYLE_TXT") or _cap or 描述, _pd)
                        _seen_v = {str(x).lower() for x in _vis}
                        for _w in _extra:
                            if str(_w).lower() not in _seen_v:
                                _vis.append(_w)
                                _seen_v.add(str(_w).lower())
                        # 锚点与因素共用一套规范名，合并去重
                        _CANON = {"painterly": "painterly rendering", "airbrushed": "airbrushed illustration"}
                        _seen_c, _vis2 = set(), []
                        for _w in _vis:
                            _c = _CANON.get(str(_w).lower().strip(), str(_w))
                            if _c.lower() not in _seen_c:
                                _seen_c.add(_c.lower())
                                _vis2.append(_c)
                        _vis = _vis2
                        # RECIPE 原文优先（上游已自洽，下游只去重）
                        _rp = str(globals().get("_VL_RECIPE_TXT") or "").strip()
                        if _rp:
                            _vis = [w.strip() for w in _rp.split(",") if w.strip()]
                            _seen_r, _vis2 = set(), []
                            for _w in _vis:
                                if _w.lower() not in _seen_r:
                                    _seen_r.add(_w.lower()); _vis2.append(_w)
                            _vis = _vis2
                            print("%s \U0001f9ea ⑤ 用 CLIP 配方：%d 项" % (TAG, len(_vis)))
                        # 清掉协议标记残留（模型有时把 [RECIPE]/[CONTENT] 写在结果里）
                        _MARK = ("[RECIPE]", "[ANCHOR]", "[CONTENT]", "[STYLE]", "[EVIDENCE]")
                        _vis = [w for w in _vis if not any(m.lower() in str(w).lower() for m in _MARK)]
                        for _m in _MARK:
                            _vis = [str(w).replace(_m, "").strip(" ,:") for w in _vis if str(w).replace(_m, "").strip(" ,:")]
                        # 清掉 "no xxx" 这类空值噪声（模型把缺席层写成否定）
                        _vis = [w for w in _vis if not str(w).lower().startswith("no ")]
                        _vis = _vres(_vis, _pd)
                        print("%s 🧪 ⑤ 分类因素：%d 项" % (TAG, len(_vis)))
                    except Exception as _vfe:
                        print("%s ⚠️ 分类因素失败：%s" % (TAG, _vfe))
                    if _vis:
                        _blocks["画风"] = _vis
                        print("%s 🖼 ⑤ 视觉效果五段：%s" % (TAG, " | ".join(_vis)))
                except Exception as _vce:
                    print("%s ⚠️ 视觉效果组装失败（用原词）：%s" % (TAG, _vce))
                _sty6 = [t for t in _blocks.get("画风", [])]
                # ★ 微改路径也对齐：画师匹配后追加到 ⑤ 末尾（先加，再按强度截断）
                try:
                    _arts6 = style_lib.artist_pick(_user_text) or style_lib.artist_pick(描述) or []
                    if _arts6:
                        _sty6 = list(_sty6) + ["@" + a for a in _arts6]
                        print("%s 🖌 微改：画师置顶 %d 个" % (TAG, len(_arts6)))
                except Exception as _ea6:
                    print("%s ⚠️ 微改画师匹配失败: %s" % (TAG, _ea6))
                # ★ V1.2.4：纯图 / 英文 tag 清洗这条分支也要吃「画风强度」：
                #   弱=3 / 中=6 / 自动=6 / 强=不限
                # ★ V1.2.5 结构：强度截断统一走 assemble_util（弱3 / 中6 / 自动6 / 强不限）
                try:
                    from assemble_util import apply_strength as _ap_str
                    _kept6, _cut6 = _ap_str(_sty6, 画风强度)
                    if _cut6:
                        print("%s ✂️ 画风强度=%s：⑤ 从 %d 收到 %d" % (TAG, 画风强度, len(_sty6), len(_kept6)))
                    _sty6 = _kept6
                except Exception as _aps:
                    print("%s ⚠️ 强度截断失败（用原列表）：%s" % (TAG, _aps))
                # 截断后**回写** _blocks（⑤框与tag框都读它）
                _blocks["画风"] = list(_sty6)
                _rest6 = [t for k6 in BL if k6 != "画风" for t in _blocks[k6]]
                _b = [", ".join(_zof(t) for t in _blocks[s]) for s in BL]
                _whole = no_cjk(", ".join(style_boost(style_expand(_sty6)) + _rest6))
                if _unknown:
                    # ★ 2026-10-29 用户："不自己在我设定的边界之外丢词"。
                    #   未归类的**只留在「整体」末尾**（喂模型不会被丢），
                    #   但**不塞进任何块**（不污染六块显示，也不冒充环境）。
                    _whole = ", ".join(x for x in (_whole, no_cjk(", ".join(_unknown))) if x)
                _note = ("【英文 tag 清洗】识别到「描述」里是 %d 个英文 tag（%s）-> 已自动清洗并分块，"
                         "**没有调用模型**。\n"
                         "  去掉：? 占位行、行尾频次（195k/1.8M）；下划线转空格。**不删词、不去重。**\n"
                         "  分块：%s\n"
                         "%s"
                         % (len(_tags),
                            "含分段标题 " + "/".join(_secs) if _secs else "无分段标题",
                            "、".join("%s %d" % (BL[i], len(_blocks[BL[i]])) for i in range(6))
                            + (("　（已关闭：%s）" % "、".join(_off)) if _off else ""),
                            ("  ⚠️ 没能归类的 %d 个放进「环境」：%s\n"
                             % (len(_unknown), "、".join(_unknown[:8]))) if _unknown else ""))
                print("%s 英文 tag 清洗：%d 个 -> 六块（未归类 %d），零模型调用"
                      % (TAG, len(_tags), len(_unknown)))
                # ★ 2026-10-29 用户选 B：英文清洗完**也切阶段②**，
                #   并把清洗结果写进「中文tag框」供核对/继续（前端只在带 tags 时才写）。
                _tagbox = "\n".join(
                    "%s %s（%s）" % ("①②③④⑤⑥"[i3], _zof(t), t)
                    for i3, k in enumerate(BL) for t in _blocks[k])
                return self._finish(_b + [_whole], (_whole,), cn=[_note],
                                    tags=[_tagbox], stage=[SWITCH_TO_2])

        # ================= 一步到底：刻板印象树 =================
        desc = _strip_head(描述)
        if not desc.strip():
            return self._empty("「描述」是空的，没东西可拆。")
        mode = _mode(模式)
        print("%s 模式=%s  拓展要求=%s"
              % (TAG, mode, MODE_PLAN[mode]["expand"].replace("**", "")))
        exe, model = find_llama(), resolve_model(模型)
        ngl, ctx, vram_note = _vram_plan(显存策略)

        # ★ V1.1.6：一步到底——**刻板印象树是唯一路径**（老两段已删）。
        _sw2 = {"①": 生成角色, "②": 生成衣着, "③": 生成动作,
                "④": 生成环境, "⑤": 生成画风, "⑥": 生成镜头}
        _on = [k for k in ("①②③④⑤⑥") if _sw2[k]]
        _tn = int(os.environ.get("ANIMA_TREE_N", "35") or 35)
        print("%s 🌳 树模式：种子=%r 目标=%d 块=%s"
              % (TAG, desc[:24], _tn, "".join(_on)))
        # ★ 2026-10-31 增量：框里已经有内容 -> 只重算**你改过的行**
        # ★ 2026-10-31 用户：编辑分级 —— 二级是**六框**，tag框只做展示。
        #   六框有内容时上面已经短路返回了，所以这里只在六框为空时才跑树。
        # ★ 2026-11-13 恢复增量：以「中文tag框」里上一轮的常驻内容为基线，
        #   用户改过的行才会重译，其余直接复用（这是原本就有的机制）。
        _box = str(中文tag框 or "").strip()
        _inc = bool(_box)
        # ★ V1.1.5：中文输出不靠 tag，也就不能走增量复用——
        #   否则改了描述也会被上一轮的 tag 框拦住，表现为“不扩写”。
        if _inc and str(输出语言 or "").startswith("中文"):
            _inc = False
            _box = ""
            print("%s 🔁 中文模式：忽略上一轮的 tag 框，重新扩写" % TAG)
        # ★ V1.1.0：模型是 gguf 时，主会话也走进程内（不再起子进程）。
        _local = None
        if (外接模型 is None
                and os.environ.get("ANIMA_LOCAL_LLM", "1") != "0"):
            _local = _get_local_llm(model, n_ctx=ctx, ngl=ngl)
        try:
            with (_ExtSrv(外接模型) if 外接模型 is not None
          else (_LocalSrv(_local) if _local is not None
                else _open_llm(exe, model, ngl=ngl, ctx=ctx))) as _s3:
                if _local is not None:
                    _call = (lambda s, u, **kw:
                             _local.chat(s, u,
                                         n_predict=int(kw.get("n_predict", 500)),
                                         temp=float(kw.get("temp", 0.5)),
                                         think=bool(kw.get("think", False)),
                                         think_cap=float(kw.get("think_cap", 10.0))))
                    print("%s ⚡ 主会话走进程内引擎" % TAG)
                else:
                    _call = lambda s, u, **kw: _s3.complete(s, u, **kw)
                # ★ 2026-11-10 用户定：先让模型**读懂**，再联想。
                #   触发条件：出现"正在/假扮/摘/取/穿/戴/拿/脱"这类动作或关系词，
                #   或描述较长。简单输入不走，不拖慢日常。
                _intent, _intent_txt, _intent_en = None, "", ""
                # ★ 2026-11-15：只给图不给文字 -> 没东西可理解，跳过理解层
                _no_text = not str(_user_text or "").strip()
                _CLIP_MODE = str(模型 or "").startswith("[CLIP]")
                _writer_mode = False
                _icast = []          # 理解到的角色：[(角色位, 库 key)]
                _ref_feats = []      # 被参照角色的衣服/发型特征（写作模式要用）
                _ACT_RE = re.compile(
                    r"(正在|假扮|扮演|装成|摘|取下|脱下|穿上|戴着|拿着|握着|抱着|"
                    r"牵着|披着|掀起|解开|系上|交换|变成|伪装|换装)")
                # ★ 2026-11-10 用户：简单/复杂不该由代码看关键词定，交给理解层判断。
                if _und is not None:
                    try:
                        if not _no_text:
                            _su, _uu = _und.prompt(str(desc))
                            _raw_u = _call(_su, _uu, n_predict=320, temp=0.2, think=False, think_cap=10.0)
                            _intent = _und.parse(_raw_u)
                            _intent_txt = _und.compact(_intent)
                            if _intent_txt:
                                print("%s 🧠 已读懂意图：%s" % (TAG, _intent_txt[:140]))
                                # ★ 用户定：角色块开关关着时，完全不碰角色库
                                if 生成角色 and _chr is not None and _intent:
                                    for _role in ("主体", "扮演"):
                                        _nm = str(_intent.get(_role) or "").strip()
                                        if not _nm:
                                            continue
                                        _hit = _chr.lookup_exact(_nm) or _chr.find(_nm)
                                        if _hit:
                                            _icast.append((_role, _hit[0][0]))
                                    if _icast:
                                        print("%s 🎭 角色锁定：%s" % (
                                            TAG, "、".join("%s=%s" % (r, k) for r, k in _icast)))
                                # ★ 2026-11-10 用户实测：标签表达不了"左右手各做什么"，
                                #   过程只有句子能承载 -> 让模型把意图写成 1~2 句英文。
                                if _intent:
                                    try:
                                        _asys = ("把下面这份画面意图写成 1~2 句英文画面描述。\n"
                                                 "只许写意图里出现的内容，不许添加物件、服饰或风格；\n"
                                                 "必须把每个动作写成\"谁用哪只手、对什么做了什么\"，保持顺序；\n"
                                                 "只输出这一两句英文，不要解释。")
                                        _names = []
                                        for _r_, _k_ in _icast:
                                            _n_ = _chr.load().get(_k_, {}).get("name") or _k_
                                            _names.append("角色位%s=%s" % (_r_, _n_))
                                        _a_user = _intent_txt
                                        if _names:
                                            _a_user += ("\n【英文名必须照抄，不许音译】" +
                                                        "；".join(_names))
                                        _mnote = ("【原文模式】灵感就是清单：一项不丢、"
                                                  "一项不加，含糊词保留为形容词"
                                                  if str(模式 or "").startswith("仅") else
                                                  "【丰富模式】可补画面内容，但不得改原文")
                                        _a_user = _mnote + "\n" + _a_user
                                        # ★ V1.1.3：gguf 走“导演视角”提示词（治用力过猛）
                                        _wsys = (_und.WRITER_SYS if str(模型 or "").startswith("[CLIP]")
                                                 else getattr(_und, "WRITER_SYS_DIRECTOR", _und.WRITER_SYS))
                                        _aen = _call(_wsys, _a_user,
                                                     n_predict=520, temp=0.45,
                                                     think=False, think_cap=10.0)
                                        # ★ V1.1.1：拆成「正文 + TAGS 段」，TAGS 直接当树的产物
                                        _raw_aen = str(_aen or "")
                                        _pretags = []
                                        _mt = re.search(r"(?:^|\n)\s*TAGS\s*[:：]?\s*\n", _raw_aen, re.I)
                                        if _mt:
                                            _tag_txt = _raw_aen[_mt.end():]
                                            _raw_aen = _raw_aen[:_mt.start()]
                                            for _ln in _tag_txt.split("\n"):
                                                _ln = _ln.strip()
                                                if not _ln or _ln[0] not in "①②③④⑤⑥":
                                                    continue
                                                _sy = _ln[0]
                                                _tg = _ln[1:].strip(" :：|,-").lower()
                                                if _tg:
                                                    _pretags.append((_sy, _tg))
                                        _aen = " ".join(_raw_aen.split())
                                        # ★ 去掉堆叠形容词（用力过猛的典型表现）
                                        _aen = re.sub(r"\b(very|extremely|highly|ultra|incredibly|stunning|beautifully)\b\s*",
                                                      "", _aen, flags=re.I)
                                        _aen = " ".join(_aen.split())
                                        _cx = str(_intent.get("复杂")).strip().lower()
                                        _complex = _cx in ("true", "是", "1") or bool(
                                            (_intent.get("动作") or []) or _intent.get("扮演"))
                                        # ★ V1.2.0 用户定：英文**不写散文**，只输出六框整理的 tag
                                        #   要恢复写作模式就设 ANIMA_WRITER=1
                                        if (os.environ.get("ANIMA_WRITER", "0") == "1"
                                                and len(_aen.split()) >= 20 and _complex):
                                            _intent_en = _aen
                                            _writer_mode = True
                                            print("%s ✍️ 写作模式：%s" % (TAG, _aen[:120]))
                                    except Exception as _ea:
                                        print("%s ⚠️ 意图成句失败: %s" % (TAG, _ea))
                    except Exception as _ei:
                        print("%s ⚠️ 理解层失败（继续用原话）: %s" % (TAG, _ei))
                if _inc:
                    _tags, _note = _tree.resolve_edited(_call, _box, _on)
                    _note = "增量：" + _note
                    print("%s ♻️ 增量模式：以「中文tag框」为准（%s）"
                          % (TAG, _note))
                else:
                    _tree_in = str(desc)
                    _must = []
                    if _intent:
                        # ① 角色（主体 + 扮演对象）
                        for _r_, _k_ in _icast:
                            _n_ = _chr.load().get(_k_, {}).get("name") or _k_
                            _must.append("① %s" % _n_)
                        if len(_icast) > 1:
                            _must.append("① impersonation")
                        # ② 衣服归属
                        for _v_ in (_intent.get("穿着") or []):
                            _must.append("② %s" % _v_)
                        # ③ 动作：手 + 动作 + 对象（不许拆散）
                        for _a_ in (_intent.get("动作") or []):
                            if not isinstance(_a_, dict):
                                continue
                            _h_ = str(_a_.get("手") or "").strip()
                            _v2 = str(_a_.get("动作") or "").strip()
                            _o_ = str(_a_.get("对象") or "").strip()
                            _must.append("③ %s%s" % (
                                _h_ + " hand " if _h_ else "", (_v2 + " " + _o_).strip()))
                        # ④ 环境 / ⑥ 镜头
                        if _intent.get("环境"):
                            _must.append("④ %s" % _intent["环境"])
                        if _intent.get("镜头"):
                            _must.append("⑥ %s" % _intent["镜头"])
                    _strict = str(模式 or "").startswith("仅")
                    # ★ 2026-11-15 用户定：3VL 同时当“大脑”——
                    #   它从图里看到的东西是**事实**，模型不得编造图里没有的颜色。
                    _vf = str(_VL_FACETS.get("raw") or "").strip()
                    _vsty = str(_VL_FACETS.get("style") or "").strip()
                    if (外接图片 is not None and (_vf or _vsty)
                            and not _strict):
                        _tree_in = (_tree_in or "") + (
                            "\nIMAGE FACTS (authoritative, from the input image): "
                            + (_vf[:300] + " " + _vsty[:200]).strip()
                            + "\nDo NOT add colors, clothing items or objects that are "
                              "not present in IMAGE FACTS.")
                        print("%s 🖼 VL 事实已作为约束交给树" % TAG)
                    # ★ V1.1.1 回滚 ③：小模型给不出足够 tag，树仍单独跑
                    _tags, _note = _tree.stereotype_tree(
                        _call, [_tree_in],
                        (_tn if not _strict else min(20, max(8, 3 * len(_must or [])))),
                        _on, must=_must or None, strict=_strict)
                    if _must:
                        print("%s 📌 必做项 %d 条已交给树" % (TAG, len(_must)))
                print("%s 🧭 branch=tree（刻板树路径）" % TAG)
                print("%s 🔬 树种子=%r" % (TAG, desc[:120]))
                # ★ V1.1.3：上限 50（底线 35 由树的目标保证）
                print("%s 🔬 树产出：raw_tags=%d 前3=%r"
                      % (TAG, len(_tags), [t for _s, t in _tags[:3]]))
                # ★ 2026-10-31：节点内要显示**中文**，输出仍是英文。
                #   先查词库反查（零成本），查不到的**一次批量**问模型。
                _zhmap = {}
                # ★ 2026-11-10：理解到的角色名先占位，避免"荧"被直译成"荧光"
                try:
                    for _role, _ck in _icast:
                        _rec = _chr.load().get(_ck, {})
                        _cname = _rec.get("name") or _ck
                        _zh = str(_intent.get(_role) or "").strip()
                        if _zh:
                            _zhmap[_cname.lower()] = _zh
                            _zhmap[_zh] = _cname
                            # "原神荧" -> 也把能独立认出的"荧"登记上，
                            # 否则旧翻译会把"荧"直译成"荧光"
                            try:
                                _zi = _chr._zh_index()
                                _s2 = "".join(re.findall(r"[\u4e00-\u9fff]", _zh))
                                for _L in range(1, 4):
                                    for _st in range(0, len(_s2) - _L + 1):
                                        _sub = _s2[_st:_st + _L]
                                        if _sub in _zi:
                                            _zhmap[_sub] = _cname
                            except Exception:
                                pass
                except Exception:
                    pass
                _miss = []
                for _sym, _tg in _tags:
                    _z = lex.en_to_zh(_tg)
                    if _z:
                        _zhmap[_tg.lower()] = _z
                    else:
                        _miss.append(_tg)
                if _miss:
                    _q = "\n".join("%d. %s" % (i + 1, t)
                                   for i, t in enumerate(_miss))
                    _rawzh = _s3.complete(
                        "把下面每一行英文图像 tag 翻成**简短中文**，"
                        "一行对一行、编号对齐，只写中文，不要解释。",
                        _q, n_predict=60 + 30 * len(_miss), temp=0.1)
                    for _i, _ln in enumerate(_rawzh.split("\n")):
                        _m = re.match(r"\s*(\d+)[.、)]\s*(.+)", _ln)
                        if not _m:
                            continue
                        _k = int(_m.group(1)) - 1
                        if 0 <= _k < len(_miss):
                            _zhmap[_miss[_k].lower()] = _m.group(2).strip()
        except Exception as _e:
            return self._empty("树模式失败：%s" % _e)
        if not _tags:
            return self._empty("树没长出 tag（模型没给内容）。")
        # ★ 2026-10-31：树理论上只写英文；万一混进中文，
        #   **先统一成英文再按英文去重**（中文/英文是两套字符串，按字面去重会漏）。
        # ★ 2026-11-15 用户报：tag 太“规整”，像自编的复合词，与词库对不上。
        #   先按词库把中文 tag 切成原子词，再去翻译/匹配。
        _exp = []
        for _sy0, _tg0 in _tags:
            _ps = lex.atoms(_tg0) if _CJK_ANY.search(str(_tg0)) else [_tg0]
            for _p0 in _ps:
                _exp.append((_sy0, _p0))
        if len(_exp) != len(_tags):
            print("%s ✂️ 按词库拆原子词：%d -> %d" % (TAG, len(_tags), len(_exp)))
        _tags = _exp
        _cjk = [(i, tg) for i, (_sy, tg) in enumerate(_tags) if _CJK_ANY.search(tg)]
        if _cjk:
            try:
                _q2 = "\n".join("%d. %s" % (k + 1, tg) for k, (_, tg) in enumerate(_cjk))
                _raw2 = _s3.complete(
                    "把下面每一行翻成英文 image tag（小写、空格），一行对一行、编号对齐，"
                    "只写英文。", _q2, n_predict=40 * len(_cjk) + 60, temp=0.1)
                _got2 = {}
                for _ln in _raw2.split("\n"):
                    _m2 = re.match(r"\s*(\d+)[.、)]\s*(.+)", _ln)
                    if _m2:
                        _k2 = int(_m2.group(1)) - 1
                        if 0 <= _k2 < len(_cjk):
                            _got2[_k2] = _m2.group(2).strip()
                for _k2, (_i2, _t2) in enumerate(_cjk):
                    if _got2.get(_k2):
                        _tags[_i2] = (_tags[_i2][0], _got2[_k2])
                print("%s 🌐 中英统一：%d 个中文 tag 已转英文" % (TAG, len(_cjk)))
            except Exception as _e2:
                # ★ 2026-11-10：树的服务可能已 offload -> 连接被拒。
                #   这里用 enrich_once 另起一个服务重试一次，否则整批中文 tag 会被丢掉。
                try:
                    _q2b = "\n".join("%d. %s" % (i2 + 1, t2) for i2, (_i2, t2) in enumerate(_cjk))
                    if not _CLIP_MODE:
                        _raw2b = enrich_once(
                            模型, 显存策略,
                            "把下面每一行翻成英文 image tag（小写、空格），一行对一行、"
                            "编号对齐，只写英文。", _q2b,
                            n_predict=40 * len(_cjk) + 60, temp=0.1)
                    _got2b = {}
                    for _ln in str(_raw2b or "").split("\n"):
                        _m2 = re.match(r"\s*(\d+)[.、)]\s*(.+)", _ln)
                        if _m2:
                            _k2 = int(_m2.group(1)) - 1
                            if 0 <= _k2 < len(_cjk):
                                _got2b[_k2] = _m2.group(2).strip()
                    _n_ok = 0
                    for _k2, (_i2, _t2) in enumerate(_cjk):
                        if _got2b.get(_k2):
                            _tags[_i2] = (_tags[_i2][0], _got2b[_k2])
                            _n_ok += 1
                    print("%s 🌐 中英统一（重试）：%d/%d 已转英文" % (TAG, _n_ok, len(_cjk)))
                except Exception as _e2b:
                    print("%s 中英统一失败（保留原文）: %s / 重试也失败: %s"
                          % (TAG, _e2, _e2b))
        # 按**英文**去重（同一件东西中英各写一遍的，这里合并）
        _seen_en, _dedup = set(), []
        for _sy, _tg in _tags:
            _key = _tg.lower().strip()
            if _key in _seen_en:
                continue
            _seen_en.add(_key)
            _dedup.append((_sy, _tg))
        if len(_dedup) != len(_tags):
            print("%s 🧹 按英文去重：%d -> %d" % (TAG, len(_tags), len(_dedup)))
        _tags = _dedup
        # 模型自带块标的（树模式）直接采信；没带的用分类器兜
        _extra_other = []      # 认不出块的词（最后成【其他】段）
        _style_ask = []        # 认不出的**画风**描述 -> 交模型猜
        _char_names = []       # 已识别角色的中文名（防重复翻译）

        def _is_char_name(frag):
            """片段是否**就是**角色名（不允许子串命中，否则"荧光"会被"荧"吃掉）"""
            f = str(frag or "").strip()
            for cn in _char_names:
                if f == cn:
                    return True
                if len(cn) >= 2 and f.endswith(cn) and len(f) <= len(cn) + 4:
                    return True
            return False
        # ★ V1.1.5：强制别名优先（动漫风格 -> anime style 等）
        try:
            _tags = [((_sy, lex.force_alias(_tg) or _tg)) for _sy, _tg in _tags]
        except Exception:
            pass
        _blk = {k: [] for k in BL}
        _rest = []
        # ★ V1.1.2 回滚：通用的“词库复核”会把画风词挪进②（低饱和度/平涂这类），
        #   所以只保留下面的人工白名单，不再用词库反推。
        for _sym, _tg in _tags:
            _blkname = SYM[_sym] if _sym else None
            try:
                _jl = str(_tg).strip().lower().replace(" ", "_")
                _lb = _ENBLK.get(_jl)
                if _lb in BL:
                    _blkname = _lb
            except Exception:
                pass
            if _blkname:
                _blk[_blkname].append(_tg)
            else:
                _rest.append(_tg)
        _u2, _x2 = [], []      # ★ 兜底：没有未归类 tag 时也得有值
        if _rest:
            _b2, _u2, _x2 = classify_en_tags([(t, "") for t in _rest])
            _b2 = {SYM[k]: v for k, v in _b2.items()}
            for _k in BL:
                _blk[_k].extend(_b2.get(_k, []))
        # ★ V1.1.4：刻板印象只补场面，不补长相 / 衣物颜色
        _COLORS = ("yellow", "pink", "blue", "green", "white", "black", "red",
                   "purple", "orange", "brown", "golden", "silver", "grey", "gray",
                   "blonde", "brunette", "cyan", "magenta", "teal", "navy")
        _LOOK = ("hair", "eyes", "bangs", "ponytail", "twin tails", "twintails",
                 "expression", "smile", "smiling", "frown", "blush", "skin",
                 "ahoge", "braid", "curly", "straight hair", "bun", "hime cut",
                 "bob cut", "smirk", "grin", "pout", "gaze", "lashes", "freckles",
                 "tan", "sweatdrop", "teary", "half-closed eyes", "derp")
        _src = (str(描述 or "") + " " + str(_user_text or "")).lower()
        _dropped = 0
        for _bk in ("角色", "衣着"):
            _keep2 = []
            for _t in _blk.get(_bk, []):
                _tl = str(_t).lower()
                _has_color = any(_c in _tl for _c in _COLORS)
                _has_look = any(_k in _tl for _k in _LOOK)
                if not (_has_color or _has_look):
                    _keep2.append(_t)
                    continue
                # 原文里提到过这个颜色 / 外观词 -> 保留
                # ★ 精确词（不能用单字“发”，“发光”会误伤）
                _ZH_LOOK_RE = re.compile(
                    r"头发|发色|长发|短发|发梢|刘海|马尾|双马尾|"
                    r"眼睛|眼瞳|眼神|表情|微笑|冷笑|笑容|脸红|红晕|"
                    r"肤色|皮肤|黑发|白发|金发|银发|粉发|蓝发|红发")
                if (any(_c in _src for _c in _COLORS)
                        or any(_k in _src for _k in _LOOK)
                        or _ZH_LOOK_RE.search(_src)):
                    _keep2.append(_t)
                else:
                    _dropped += 1
            _blk[_bk] = _keep2
        if _dropped:
            print("%s ✂️ 丢掉 %d 个“碰巧补的长相/颜色”（原文没有）" % (TAG, _dropped))

        # ★ V1.1.2：已知错位词归位
        _FIX_BLK = {
            # 动作
            "grilling": "动作", "roasting": "动作",
            "grilling skewers": "动作",
            # 衣着
            "flashing": "衣着", "revealing": "衣着",
            # 画风（树经常把这些归到 ②）
            "low saturation": "画风", "high saturation": "画风",
            "flat color": "画风", "flat colour": "画风",
            "cel shading": "画风", "digital flat style": "画风",
            "vector flat": "画风", "vector style": "画风",
            "anime style": "画风", "cel shaded": "画风",
            "bold outlines": "画风", "outline-free": "画风",
            "outlineless": "画风", "lineart": "画风",
            "80s style": "画风", "retro anime": "画风",
        }
        def _fix_dst(_tag):
            _t0 = str(_tag).strip().lower()
            if _t0 in _FIX_BLK:
                return _FIX_BLK[_t0]
            # ★ 含该词的长 tag 也归位（如 "empty hand grilling barbecue"）
            for _kw, _dst0 in _FIX_BLK.items():
                if _kw in _t0:
                    return _dst0
            return None
        for _k in list(_blk):
            for _t in list(_blk[_k]):
                _dst = _fix_dst(_t)
                if _dst and _dst != _k:
                    _blk[_k].remove(_t)
                    _blk[_dst].append(_t)
        # ★ V1.1.2：同块去重（大小写/下划线归一）
        for _k in BL:
            _seen, _keep = set(), []
            for _t in _blk[_k]:
                _key = str(_t).lower().replace("_", " ").strip()
                if not _key or _key in _seen:
                    continue
                _words = set(_key.split())
                if any(_words and _words < set(o.split()) for o in _seen):
                    continue
                _seen.add(_key)
                _keep.append(_t)
            _blk[_k] = _keep
        # ★ V1.1.4 用户定：超过 50 个时，**从 tag 最多的块开刀**，
        #   不从头截（否则尾部的 ⑤镜头/⑤画风 会先被砍）。
        _TAG_MAX = int(os.environ.get("ANIMA_TAG_MAX", "125") or 125)
        _total = sum(len(v) for v in _blk.values())
        if _total > _TAG_MAX:
            _cut = _total - _TAG_MAX
            while sum(len(v) for v in _blk.values()) > _TAG_MAX:
                _big = max((k for k in BL if _blk.get(k)), key=lambda k: len(_blk[k]))
                if not _blk[_big]:
                    break
                _blk[_big].pop()
            print("%s ✂️ 超上限，从最多的块裁了 %d 个（今 %d）"
                  % (TAG, _cut, sum(len(v) for v in _blk.values())))
        # ★ V1.1.2：六块兜底（⑤ 镜头必须有；① 有角色开关时补 1girl）
        if 生成镜头 and not _blk.get("镜头"):
            _blk["镜头"] = ["medium shot"]
            print("%s 🧱 ⑤ 镜头为空 -> 补 medium shot" % TAG)
        if 生成角色 and not _blk.get("角色"):
            _blk["角色"] = ["1girl"]
            print("%s 🧱 ① 角色为空 -> 补 1girl" % TAG)
            _unk = list(_u2) + list(_extra_other)
        else:
            _unk = list(_extra_other)
        _swb = {"角色": 生成角色, "衣着": 生成衣着, "动作": 生成动作,
                "环境": 生成环境, "画风": 生成画风, "镜头": 生成镜头}
        for _k in BL:
            if not _swb[_k]:
                _blk[_k] = []
        # ★ 2026-11-01 用户规则：**原文是硬约束**
        #   原文有的必须有；图只能补充；原文与图打架时听原文。
        #   做法：把原文切成短词，逐个检查结果里有没有；没有就强制补回。
        try:
            # ★ 词库分词：原文 -> [(中文, 英文)]，英文直接用词库（零模型调用）
            _segs = _seg_zh(_user_text)
                # ★ 2026-11-07 用户报：狂野派/主体不上色 被"已覆盖"误判吃掉。
            #   原因：_pool 是字符串，"wild" in "wild eyes…" 子串命中 → 当已覆盖。
            #   改精确集合匹配：词必须完全一致才算覆盖。
            _pool = {str(t).strip().lower() for k in BL for t in _blk[k]}
            _zx = lambda t_: _zhmap.get(str(t_).lower()) or str(t_)
            _pool_zh = {str(_zx(t)).strip() for k in BL for t in _blk[k]}
            # 词库没覆盖到的大段中文残片（>=2 字）也要补
            _rest_s = "".join(str(_user_text or "").split())
            for _zh_a, _en_a in _segs:
                _rest_s = _rest_s.replace(_zh_a, "|", 1)
            _orphan = [x for x in _rest_s.split("|")
                       if len(x) >= 2 and re.fullmatch(r"[\\u4e00-\\u9fff]+", x)]
            # ★ 2026-11-07 用户定：分段器切漏的残片（如"狂野派/主体不上色"）不许丢，
            #   一并交给模型猜成英文 tag。
            if _orphan:
                _style_ask.extend(_orphan)
            print("%s 🔎 锚点：segs=%r orphan=%r"
                  % (TAG, [z for z, _ in _segs], _orphan))
            _gap = []
            for _zh_a, _en_a in _segs:
                if (_zh_a in _pool_zh) or (str(_en_a).strip().lower() in _pool):
                    continue
                _gap.append((_zh_a, _en_a))
            if _gap:
                _added = 0
                for _zh_a, _en_a in _gap:
                    # ★ 2026-11-07 用户报：毛笔/局部上色/狂野派 这些画风词丢了。
                    #   先问"这是不是画风词"，是就进 ⑤，不默认塞 ④环境。
                    _sv_a = None
                    try:
                        _sv_a = lex.style_lookup(_zh_a)
                    except Exception:
                        _sv_a = None
                    if _is_char_name(_zh_a):
                        continue        # 角色名已被角色 tag 代表
                    if _sv_a:
                        _blk["画风"].append(_sv_a)
                        _zhmap[str(_sv_a).lower()] = _zh_a
                        _added += 1
                        continue
                    # ★ 2026-11-07 用户定：查不到但明显是画风描述的（如"狂野派"
                    #   = 泼墨山水/齐白石/张大千），**交给模型猜**，代码不负责认。
                    if re.search(r"笔|色|墨|派|风|线|质感|晕染|描|画", _zh_a):
                        _style_ask.append(_zh_a)
                        _zhmap[str(_en_a).lower()] = _zh_a
                        continue
                    # ★ V1.1.2：中文白名单先定块，再用 classify_zh
                    _ZH_BLK = {"烧烤": "动作", "烤串": "动作", "签子": "动作",
                               "暴露": "衣着", "暴露的": "衣着",
                               "黑夜": "环境", "乡村路": "环境",
                               "低饱和度": "画风", "平涂": "画风",
                               "无线条": "画风", "高彩度": "画风"}
                    # ★ _ZH_BLK 的值就是块名（不要再经 SYM 转）
                    _sym_a = _ZH_BLK.get(_zh_a) or classify_zh(_zh_a)
                    if not _sym_a:
                        # 认不出块 -> 进"未归类"，最后单独成段，别硬塞也别扔
                        if _is_char_name(_zh_a):
                            continue        # 角色名残片，别再翻一遍
                        _extra_other.append(_en_a)
                        _zhmap[str(_en_a).lower()] = _zh_a
                        continue
                    # ★ V1.1.5：硬补的英文必须**能被词库反查回来**，
                    #   否则就是 `动漫 -> animaga` 这种噪声。
                    try:
                        if not lex.en_to_zh(_en_a):
                            print("%s 🚫 硬补跳过未知译名：%s -> %s"
                                  % (TAG, _zh_a, _en_a))
                            continue
                    except Exception:
                        pass
                    # ★ V1.1.2：原文硬补前查重——已被更长的 tag 覆盖就不再加
                    _kb_a = SYM[_sym_a]
                    _exist = " / ".join(str(_zhmap.get(str(t).lower(), t))
                                        for t in _blk[_kb_a])
                    if _zh_a and (_zh_a in _exist
                                  or _en_a.lower() in [str(t).lower() for t in _blk[_kb_a]]):
                        continue
                    _blk[_kb_a].append(_en_a)
                    _zhmap[str(_en_a).lower()] = _zh_a
                    _added += 1
                if _added:
                    print("%s 🧷 原文硬补 %d 条：%s"
                          % (TAG, _added,
                             "、".join("%s→%s" % (z, e) for z, e in _gap[:6])))
            # ★ 2026-11-07 用户定：认不出的画风描述（"狂野派"= 泼墨山水/齐白石/张大千）
            #   **交给模型猜**——查表是代码的活，猜是模型的活。
            if _style_ask:
                try:
                    _ask_sys = ("把下面的中文画风描述，转成 1~3 个英文画风 tag。\n"
                                "可以是画家名（zhang daqian / qi baishi）、流派名或技法词，"
                                "用下划线或空格连接。\n"
                                "只输出 tag，用逗号分隔，不要解释，不要中文。")
                    _ask_out = _call(_ask_sys, "、".join(_style_ask),
                                     n_predict=120, temp=0.3, think=False)
                    _guessed = [x.strip().strip(".") for x in re.split(r"[,，\n]", str(_ask_out or "")) if x.strip()]
                    _guessed = [x for x in _guessed
                                if re.fullmatch(r"[a-zA-Z0-9_ \-\(\)']{2,60}", x)]
                    for _g in _guessed[:3]:
                        _blk["画风"].append(_g)
                        _zhmap[_g.lower()] = "、".join(_style_ask)
                    if _guessed:
                        print("%s 🎨 画风猜测：%s -> %s"
                              % (TAG, "、".join(_style_ask), "、".join(_guessed[:3])))
                except Exception as _ea:
                    print("%s ⚠️ 画风猜测失败: %s" % (TAG, _ea))
                    _b = [", ".join(_zx(t) for t in _blk[k]) for k in BL]
            if _orphan:
                try:
                    _qo = "\n".join("%d. %s" % (i + 1, x)
                                     for i, x in enumerate(_orphan))
                    _rawo = _s3.complete(
                        "把下面每一行中文翻成英文 image tag（小写、空格），"
                        "一行对一行、编号对齐，只写英文。", _qo,
                        n_predict=40 * len(_orphan) + 60, temp=0.1)
                    _go = {}
                    for _lo in str(_rawo or "").split("\n"):
                        _mo = re.match(r"\s*(\d+)[.、)]\s*(.+)", _lo)
                        if _mo:
                            _jo = int(_mo.group(1)) - 1
                            if 0 <= _jo < len(_orphan):
                                _go[_jo] = _mo.group(2).strip()
                    for _jo, _xo in enumerate(_orphan):
                        _eno = _go.get(_jo)
                        if not _eno or _CJK_ANY.search(_eno):
                            continue
                        _sy_o = classify_zh(_xo) or "④"
                        _blk[SYM[_sy_o]].append(_eno)
                        _zhmap[_eno.lower()] = _xo
                        _added += 1
                except Exception as _eo:
                    print("%s ⚠️ 残片翻译失败: %s" % (TAG, _eo))
        except Exception as _e3:
            print("%s ⚠️ 原文覆盖检查失败（不影响出图）: %s" % (TAG, _e3))
        # 节点内显示**中文**；整体(socket)仍给**英文**
        def _zh_of(t_):
            return _zhmap.get(str(t_).lower()) or t_

        # VL 常把风格词分到④：把它们搬回⑤
        _STY_WORD = re.compile(r"渲染|光效|光照|色调|饱和|对比|模糊|粒子|碎裂|破碎|辉光|光晕|阴影|笔触|线条|轮廓|上色|风格|材质|质感|肌理|插画|美学|构图|焦点|高光|爆发|能量|光环|氛围|景深")
        _mv = [t for t in _blk.get("环境", []) if _STY_WORD.search(str(t))]
        if _mv:
            _blk["环境"] = [t for t in _blk["环境"] if t not in _mv]
            _blk["画风"] = list(_blk.get("画风", [])) + _mv
            print(("%s " + chr(0x1F501) + " 从④搬回⑤ %d 条：%s")
                  % (TAG, len(_mv), "、".join(str(x)[:14] for x in _mv[:3])))
        _PRI = [("色",0),("蓝",0),("青",0),("调",0),("平涂",1),("线",2),("轮廓",2),("爆",1),("碎",1),("光",2),("对比",3),("阴影",3),("明暗",3),("完成",4),("草稿",4)]
        def _prio(t):
            s2=str(t)
            for k,v in _PRI:
                if k in s2: return v
            return 9
        # ★ V1.1.5：画风词最后统一过一遍别名 + 去重（animification 等噪声）
        try:
            _sty2, _seen2 = [], set()
            for _t2 in _blk.get("画风", []):
                _t2 = lex.force_alias(_t2) or _t2
                _k2 = str(_t2).strip().lower()
                if _k2 and _k2 not in _seen2:
                    _seen2.add(_k2)
                    _sty2.append(_t2)
            _blk["画风"] = _sty2
        except Exception:
            pass
        _blk["画风"] = sorted(_blk.get("画风", []), key=_prio)
        import style as _st2
        # ★ 裸体意图：② 不补衣物，只留饰物；剔除遮挡/打码
        if _NUDE_RE.search(str(_user_text or "") + " " + str(描述 or "")):
            _keep_c = [t for t in _blk.get("衣着", [])
                       if not _CLOTH_RE.search(str(t)) and not _COVER_RE.search(str(t))]
            _blk["衣着"] = list(dict.fromkeys(_keep_c + ["nude"]))
            for _jk in _blk:
                _blk[_jk] = [t for t in _blk[_jk] if not _COVER_RE.search(str(t))]
            print("%s 👙 裸体意图：②衣着不补衣物（保留 %d 个饰物）"
                  % (TAG, len(_keep_c)))
        # ★ 2026-11-10 用户定：开关 > 描述 > 角色库
        _char_note = ""
        if 生成角色:
            _hits = []
            if _chr is not None:
                try:
                    _probe = str(_user_text or "") + " " + str(描述 or "")
                    if _intent:
                        _probe = "%s %s %s" % (
                            _intent.get("主体") or "",
                            _intent.get("扮演") or "", _probe)
                    _hits = _chr.find(_probe)
                except Exception as _eh:
                    print("%s ⚠️ 角色识别失败: %s" % (TAG, _eh))
            if _hits or _icast:
                # 主角色：优先理解出的"主体"，没有就用扫描结果
                _prim = next((k for r, k in _icast if r == "主体"), None) or _hits[0][0]
                _ckey = _prim
                _cname = _chr.load().get(_prim, {}).get("name") or _prim
                _blk["角色"] = _chr.build(
                    _ckey, str(_user_text or "") + " " + str(描述 or ""))
                # 扮演对象：也作为角色 tag 带上，并标 impersonation
                _other = [k for r, k in _icast if r == "扮演" and k != _prim]
                if _other:
                    _orec = _chr.load().get(_other[0], {})
                    _otag = _orec.get("name") or _other[0]
                    if _otag not in _blk["角色"]:
                        _blk["角色"].append(_otag)
                    if "impersonation" not in _blk["角色"]:
                        _blk["角色"].append("impersonation")
                    print("%s 🎭 扮演对象也带上：%s" % (TAG, _otag))
                # ★ 2026-11-10 用户实测：anima 不认"dressed as 某人"，要把
                #   被模仿者的**衣服/发型特征**摊开写进提示词。
                #   必须在 if _other 之外："穿某人的衣服"常常没有"扮演"。
                _FEAT = re.compile(
                    r"(dress|skirt|shirt|blouse|coat|cape|cloak|jacket|"
                    r"hat|cap|ribbon|bow|glove|boot|shoe|sock|stocking|"
                    r"uniform|apron|veil|tiara|headband|hair|braid|"
                    r"twin|ponytail|bangs|ahoge|ornament|sleeve|collar)", re.I)
                _cloth_cue = bool(re.search(
                    r"(衣服|服装|裙|发型|造型|打扮|服饰|cosplay|穿着)",
                    str(_user_text or "") + str(描述 or ""), re.I))
                if _cloth_cue and _other:
                    _extra = [t for t in (_orec.get("tags") or [])
                              if _FEAT.search(str(t))][:6]
                    for _t6 in _extra:
                        if _t6 not in _blk["角色"]:
                            _blk["角色"].append(_t6)
                    if _extra:
                        print("%s 👗 被模仿者特征：%s" % (TAG, "、".join(_extra[:6])))
                if _cloth_cue and _intent:
                    for _wear in (_intent.get("穿着") or []):
                        _cand = re.sub(r"(的衣服|的服装|的发型|的裙子|"
                                       r"的打扮|的造型|的服饰|衣服|服装|发型)",
                                       "", str(_wear)).strip()
                        if not _cand:
                            continue
                        _wh = _chr.lookup_exact(_cand)
                        if not _wh:
                            continue
                        _wk, _wn = _wh[0]
                        _wt = _wn if "(" in _wn else _wk
                        if _wt not in _blk["角色"]:
                            _blk["角色"].append(_wt)
                            print("%s 👗 服装参照：%s" % (TAG, _wt))
                        _wrec = _chr.load().get(_wk, {})
                        for _t7 in (_wrec.get("tags") or [])[:10]:
                            if _FEAT.search(str(_t7)) and _t7 not in _ref_feats:
                                _ref_feats.append(_t7)
                        for _t8 in _ref_feats:
                            if _t8 not in _blk["角色"]:
                                _blk["角色"].append(_t8)
                _cp = _chr.load().get(_ckey, {}).get("copyright") or ""
                # ★ 2026-11-10：名字已被角色 tag 代表，残片里再出现会被再翻一次
                #   （"爱莉希雅" -> alyssha 这种噪声），从待补残片里去掉。
                try:
                    _nm = _chr.load().get(_ckey, {}).get("name") or ""
                    for _frag in (_nm, _cname):
                        _frag = str(_frag).split("(")[0].strip()
                        if _frag and _frag in _style_ask:
                            _style_ask.remove(_frag)
                except Exception:
                    pass
                try:
                    _char_names.extend([str(_intent.get("主体") or "").strip(),
                                        str(_intent.get("扮演") or "").strip()])
                    _char_names = [x for x in _char_names if x]
                except Exception:
                    pass
                _char_note = "识别到角色：%s%s（按你的描述覆盖同类项）" % (
                    _cname, "（%s）" % _cp if _cp else "")
                print("%s 🧑‍🎤 %s -> %s" % (TAG, _cname, "、".join(_blk["角色"][:6])))
        else:
            _blk["角色"] = []
        # 外貌词从**其他块**剔除（① 自己留着）
        # ★ 2026-11-10 用户报：只说"爱莉希雅假扮"却冒出彩色铅笔。
        #   用户没提画风 -> 清空 ⑤，回到模型自身的默认画面（代码兜底，不靠模型自觉）。
        _CUE = re.compile(
            r"(画风|风格|笔|墨|彩铅|水彩|水粉|丙烯|蜡笔|马克笔|岩彩|粉彩|油画|国画|水墨|素描|像素|赛璐璐|"
            r"写实|厚涂|平涂|版画|浮世绘|3d|黏土|胶片|复古|年代|风格化|"
            r"anime|watercolor|oil|pencil|ink|pixel|cel|comic|manga|realistic)",
            re.I)
        # ★ 2026-11-15：用户在 tag 框里手写的 ⑤ 不能被「原话没提画风」清掉。
        _box_sty_lines = [ln for ln in str(中文tag框 or "").split("\n")
                          if ln.strip().startswith("⑤")]
        _box_has_style = any("（" in str(x) or "(" in str(x)
                             for x in _box_sty_lines)
        _vl_has_style = bool(str(_VL_FACETS.get("style") or "").strip())
        # ★ V1.1.6：词库能识别出画风就算"提了画风"（免得“水粉”这类用词被漏掉）
        _cue_hit = bool(_CUE.search(str(_user_text or "") + " " + str(描述 or "")))
        if not _cue_hit:
            try:
                for _z10, _e10 in _seg_zh(_user_text):
                    if lex.style_lookup(_z10) or lex.style_lookup(_e10):
                        _cue_hit = True
                        break
                if not _cue_hit:
                    _cue_hit = bool(lex.style_lookup(str(_user_text or "")))
            except Exception:
                pass
        if (not _cue_hit and not _box_has_style and not _vl_has_style):
            if _blk.get("画风"):
                print("%s 🎨 原话没提画风 -> 清空 ⑤（原 %d 个：%s）"
                      % (TAG, len(_blk["画风"]), "、".join(_blk["画风"][:4])))
                _blk["画风"] = []
        _SYM_ANY = re.compile(r"[①②③④⑤⑥\u2460-\u2465]")
        for _k2 in list(_blk):
            _tmp = []
            for _t2 in _blk[_k2]:
                # ★ 2026-11-15 用户报：贴进来的内容自带 ①② 和整句描述，
                #   被当成"一个 tag"收下（例：金发碧眼，双马尾…（① golden…））。
                #   这里：行内符号全清 + 按中英文逗号/顿号/分号拆成原子 tag。
                _x = _SYM_ANY.sub(" ", str(_t2))
                _x = re.sub(r"^(character|clothing|clothing and accessories|action|"
                            r"environment|camera)\s*[:：]\s*", "", _x, flags=re.I)
                for _piece in re.split(r"[，,、;；/|]", _x):
                    _piece = " ".join(_piece.split()).strip(" .。:：-")
                    _words = len(_piece.split())
                    _is_sent = (_piece.endswith(".")
                                or (_words >= 7 and re.search(r"\b(is|are|was|were)\b",
                                                              _piece, re.I)))
                    # ★ 2026-11-15：VL 的“可见但缺失”是元信息，不是 tag
                    _meta = bool(re.match(r"(visible but missing|可见但缺失|缺失\s*[:：])",
                                          _piece, re.I))
                    if _piece and len(_piece) <= 60 and not _is_sent and not _meta:
                        _tmp.append(_piece)
            _blk[_k2] = list(dict.fromkeys(_tmp))
        if DROP_CHARACTER:
            # ★ 2026-11-15 用户报："cat-face buttons" 被外貌词 face 误删。
            #   凡是带"服饰细节"词的，不按外貌处理。
            _DETAIL = re.compile(
                r"(button|trim|print|pattern|bow|ribbon|lace|embroidery|"
                r"stitch|seam|zipper|buckle|badge|patch|sticker|strap|clasp|"
                r"纽扣|花边|印花|图案|刺绣|缝线|拉链|腰带|扣)", re.I)
            for _jk in list(_blk):
                if _jk in ("画风", "角色"):
                    continue
                _blk[_jk] = [t for t in _blk[_jk]
                             if _DETAIL.search(str(t))
                             or not _APPEARANCE.search(str(t))]
        for _jk in list(_blk):
            _blk[_jk] = [t for t in _blk[_jk]
                       if str(t).strip().lower() not in ("none", "null", "n/a")]
            _blk[_jk] = [t for t in _blk[_jk] if not _st2.JUNK2.search(str(t))]
        # ★ 2026-11-05 用户定：tag 一个不漏 —— 不许按长度/句号/数字粗删。
        #   只按黑名单删已知垃圾（参见 style.JUNK2），其余一律保留。
        # ★ 2026-11-07 最终清洗：裸体意图时再筛一遍（后续阶段可能又塞回衣物）
        if _NUDE_RE.search(str(_user_text or "") + " " + str(描述 or "")):
            _blk["衣着"] = list(dict.fromkeys(
                [t for t in _blk.get("衣着", [])
                 if not _CLOTH_RE.search(str(t))
                 and not _COVER_RE.search(str(t))
                 and "沙发" not in str(t) and "织物" not in str(t)] + ["nude"]))
            print("%s 👙 裸体终检：②=%s" % (TAG, "，".join(_blk["衣着"])))
        for _k3, _flag3 in zip(BL, [生成角色, 生成衣着, 生成动作,
                                  生成环境, 生成画风, 生成镜头]):
            if not _flag3:
                _blk[_k3] = []          # 开关关掉的块，一律清空
        _PFX = re.compile(r"^[①②③④⑤⑥\u2460-\u2465]\s*")
        _LBL = re.compile(r"^(character|clothing|clothing and accessories|action|"
                          r"environment|camera|coloring|palette|line work|shading|"
                          r"lighting/post|composition/finish|visible but missing)"
                          r"\s*[:：]\s*", re.I)
        _PFX = re.compile(r"^[①②③④⑤⑥\u2460-\u2465]\s*")
        _LBL = re.compile(r"^(character|clothing|clothing and accessories|action|"
                          r"environment|camera|coloring|palette|line work|shading|"
                          r"lighting/post|composition/finish|visible but missing)"
                          r"\s*[:：]\s*", re.I)
        for _k2 in list(_blk):
            _tmp = []
            for _t2 in _blk[_k2]:
                _x = _PFX.sub("", str(_t2))
                _x = _LBL.sub("", _x).strip()
                if _x:
                    _tmp.append(_x)
            _blk[_k2] = _tmp
        _b = [", ".join(_zh_of(t) for t in _blk[k]) for k in BL]
        # ★ 2026-11-02：**画风必须排最前**。实测把 tagged glass 放末尾会被内容词稀释，
        #   结果只剩"背景是彩窗、人物还是普通动画"。所以先出⑤画风（含配方），再排其他块。
        _PFX = re.compile(r"^[①②③④⑤⑥]\s*")
        _LBL = re.compile(r"^(character|clothing and accessories|clothing|action|"
                          r"environment|camera|coloring|palette|line work|shading|"
                          r"brushwork/texture|lighting/post|composition/finish|"
                          r"visible but missing)\s*[:：]\s*", re.I)
        _NUM = [(re.compile(r"\b(\d+)\s*steps?\b", re.I), "multiple steps"),
                (re.compile(r"\b(\d+)\s*%"), "a part"),
                (re.compile(r"\b\d+\b"), "")]
        for _k2 in list(_blk):
            _tmp = []
            for _t2 in _blk[_k2]:
                _x = _PFX.sub("", str(_t2))
                _x = _LBL.sub("", _x)
                for _rx, _rp in _NUM:
                    _x = _rx.sub(_rp, _x)
                _x = " ".join(_x.split()).strip(" ,;")
                if _x:
                    _tmp.append(_x)
            _blk[_k2] = _tmp
        _style_tags = list(_blk.get("画风", []))
        _rest_tags = [t for k in BL if k != "画风" for t in _blk[k]]

        # ★ 2026-11-02 用户定的方向：**标准词是联想源头**。
        #   做法：从**用户原话**里认出标准画风词（140 条），拿它当⑤的主干，
        #   再围绕它补配方（联想），模型自造的画风词不进⑤。
        try:
            _std9 = None
            # ① 先拿**整句**匹配（"彩铅画的少女肖像" 里直接认出 彩铅画）
            _h9 = None
            # Q版/Chibi 优先（"Q版卡通"不能被"卡通化"抢走）
            if re.search(r"Q版|q版|chibi|SD比例", str(_user_text) + str(desc), re.I):
                _h9 = "chibi"
            _h9 = _h9 or lex.style_lookup(_user_text) or lex.style_lookup(desc)
            # ★ V1.2.0：汇总所有命中，按「媒材 > 上色方式 > 泛风格」优先级挑
            _cands9 = []
            for _z9, _e9 in _seg_zh(_user_text):
                _hx = lex.style_lookup(_z9) or lex.style_lookup(_e9)
                if _hx and _hx not in _cands9:
                    _cands9.append(_hx)
            if _h9 and _h9 not in _cands9:
                _cands9.insert(0, _h9)
            _PRI9 = ("impasto", "thick paint", "gouache", "watercolor", "oil_painting",
                     "oil painting", "cel_rendering", "cel shading", "pencil",
                     "charcoal", "pastel", "ink", "acrylic", "marker", "crayon",
                     "rich color", "vibrant", "saturated", "muted", "monochrome")
            def _rank9(_t):
                _l = str(_t).lower()
                for _i, _p in enumerate(_PRI9):
                    if _l.startswith(_p):
                        return _i
                return len(_PRI9) + 1
            if _cands9:
                _cands9.sort(key=_rank9)
                _h9 = _cands9[0]
            if _h9:
                _std9 = " ".join(w for w in str(_h9).replace("_", " ").split()
                                 if w != "(medium)") or str(_h9)
                if "(medium)" in str(_h9):
                    _std9 = _std9 + " (medium)"
            _VLSTY = _VL_FACETS.get("style", "")
            # ★ V1.2.0：画风强化——让模型先说"这种画风长什么样"，再自己拼 tag
            _sty_llm = []
            if (_std9 and not _VLSTY and not str(输出语言 or "").startswith("中文")
                    ):
                try:
                    _info = None
                    try:
                        _stg = style._load("style_tags.json").get("entries") or []
                        for _e9 in _stg:
                            if str(_e9.get("tag", "")).replace("_", " ") == str(_std9).replace("_", " "):
                                _info = _e9
                                break
                    except Exception:
                        _info = None
                    _cn9 = (_info or {}).get("cn") or _std9
                    _mn9 = (_info or {}).get("mean") or ""
                    _sys9 = ("你是动画美术指导。给定一种画风，"
                             "说出它在画面上具体长什么样：笔触、材质、"
                             "上色方式、色彩特征、边缘处理。"
                             "输出 4~6 个英文 tag，逗号分隔，不解释。")
                    _usr9 = "画风：%s%s" % (_cn9, ("；说明：" + _mn9) if _mn9 else "")
                    _o9 = str(_call(_sys9, _usr9, n_predict=120, temp=0.3) or "").strip()
                    for _tg9 in re.split(r"[,，\n]", _o9):
                        _tg9 = _tg9.strip().strip(".。;；").lower()
                        if _tg9 and 2 <= len(_tg9) <= 40 and _tg9 not in _sty_llm:
                            _sty_llm.append(_tg9)
                        if len(_sty_llm) >= 6:
                            break
                    if _sty_llm:
                        print("%s 🧠 画风强化（模型描述 %s）：%s"
                              % (TAG, _cn9, "、".join(_sty_llm)))
                except Exception as _es9:
                    print("%s ⚠️ 画风强化失败（用旧配方）：%s" % (TAG, _es9))
            _seed9 = _std9 or ", ".join(str(t) for t in _blk.get("画风", [])[:4])
            if _seed9 and not _VLSTY and not str(输出语言 or "").startswith("中文"):
                _old9 = _style_tags
                # ★ 2026-11-07 用户报：狂野派/主体不上色 又被顶掉了。
                #   标准词只替换掉"模型自己编的"风格词，**原文里来的必须留着**。
                _from_user9 = [t for t in _old9 if str(t).strip().lower() in _zhmap]
                _style_tags = ([_std9] + [_x for _x in _sty_llm
                                          if str(_x).lower() != str(_std9).lower()]
                               + [t for t in _from_user9
                                  if str(t).strip().lower() != str(_std9).strip().lower()])
                # ★ V1.2.0：媒材互斥——水粉/水彩/平涂是哑光平面，不能带油画厚堆笔触
                _MEDIA_FLAT = ("gouache", "watercolor", "flat color", "matte finish",
                               "cel shading", "cel_rendering", "flat shading")
                _THICK = ("impasto", "thick brushstrokes", "textured brushwork",
                          "thick paint", "palette knife", "oil painting", "oil_painting")
                _low9 = " ".join(str(x).lower() for x in _style_tags)
                if any(m in _low9 for m in _MEDIA_FLAT):
                    _before9 = len(_style_tags)
                    _style_tags = [t for t in _style_tags
                                   if not any(k in str(t).lower() for k in _THICK)]
                    if len(_style_tags) != _before9:
                        print("%s 🚫 媒材互斥：去掉 %d 个厚堆笔触词（水粉/平涂）"
                              % (TAG, _before9 - len(_style_tags)))
                print("%s 🎯 画风以标准词为源：%s（模型原词 %d 个已让位）"
                      % (TAG, _std9, len(_old9)))
                # ★ V1.1.6：同步回 ⑤，否则画风框会是空的
                # ★ V1.1.6：同一画风的变体去重（gouache / gouache (medium) / gouache painting 只留一个）
                def _canon10(_t):
                    # ★ 只去**完全相同**的；gouache / gouache (medium) / gouache painting
                    #   在 danbooru 里是不同 tag，不能当同义合并
                    return re.sub(r"\s+", " ", str(_t).strip().lower())
                _seen10 = set()
                _sty10 = []
                for _t10 in _style_tags:
                    _k10 = _canon10(_t10)
                    if _k10 and _k10 not in _seen10:
                        _seen10.add(_k10)
                        _sty10.append(_t10)
                _style_tags = _sty10
                _blk["画风"] = list(_sty10)
                # ★ 2026-11-02：**整幅画就是一种媒材**时，环境不该是现实场景。
                #   蜡笔画的背景就是纸，不是课桌铅笔盒 —— 环境只留"画布"。
                _env9 = _blk.get("环境", [])
                if _env9:
                    # ★ 2026-11-10：只有"整幅画是某媒材"时才把环境换成画布。
                    #   neon palette / lens flare 是效果不是媒材，不能顶掉环境。
                    _is_medium = bool(re.search(
                        r"(medium|paper|canvas|oil|watercolor|ink|pencil|crayon|"
                        r"painting|drawing|sketch|mosaic|glass|clay|pixel|3d|"
                        r"chalk|pastel|gouache|acrylic|print)", str(_std9), re.I))
                    _surface = ("plain paper background" if _is_medium else None)
                    if _surface:
                        if any(k in _std9.lower() for k in
                               ("glass", "mosaic", "collage", "pixel", "3d")):
                            _surface = "plain background"
                        print("%s 🖼 环境改为画布：%s（原 %d 个：%s）"
                              % (TAG, _surface, len(_env9),
                                 "、".join(_env9[:4])))
                        _blk["环境"] = [_surface]
                        # 环境块改了，必须重建内容串（否则改了等于没改）
                        _rest_tags = [t for k in BL if k != "画风" for t in _blk[k]]
        except Exception as _e9b:
            print("%s ⚠️ 标准词识别失败（用模型原词）: %s" % (TAG, _e9b))

        # ★ 2026-11-15：接了图但没拿到画风 -> 专问一次（只问画风）
        if 外接图片 is not None and not str(_VLSTY or "").strip():
            try:
                _vl2 = 外接模型
                if _vl2 is not None:
                    _VLSTY = _clip_caption(_vl2, 外接图片, "", style_only=True)
                    if _VLSTY:
                        _VL_FACETS["style"] = _VLSTY
                        print("%s 🎨 VL 画风补问：%s" % (TAG, _VLSTY[:80]))
            except Exception as _ev2:
                print("%s ⚠️ VL 画风补问失败：%s" % (TAG, _ev2))

        if _VLSTY:
            # 有图：⑤ = **一个标准词** + VL 的自然语言（anima 更吃自然语言）
            _one = lex.style_lookup(_VLSTY) or _std9 or ""
            _one = str(_one).replace("_", " ").strip()
            # ⑤ 只放画风：标准词 + 扁平三件套 + VL 的描述
            # 画师优先：粘贴里认出画师 -> @规范写法，排 ⑤ 最前
            _arts = []
            try:
                _arts = style_lib.artist_pick(_user_text) or []
                if not _arts:
                    _arts = style_lib.artist_pick(描述) or []
                if _arts:
                    print("%s 🖌 画师已匹配 %d 个并置顶：%s"
                          % (TAG, len(_arts), "、".join("@" + a for a in _arts[:3])))
            except Exception as _ea:
                print("%s ⚠️ 画师匹配失败: %s" % (TAG, _ea))
            _vl1 = " ".join(str(_VLSTY).split())[:300]
            # ★ 2026-11-05 用户定：画师放 ⑤ 的最后
            # ★ 2026-11-05 用户定：⑤ = 风格词 + @画师（去掉固定的 flat 三件套）
            _sty_final = ([_one] if _one else []) + ([_vl1] if _vl1 else []) + ["@" + a for a in _arts]
        elif _VLSTY:
            # 有 VL 段：⑤ 只用"标准词 + VL 段"，禁止再补配方（会串味）
            _sty_final = ([_one] if _one else []) + [_vl1]
        else:
            import style as _style_mod
            # ★ V1.1.6：媒材词强制走「可见行为」表（不再靠配方/模型推）
            _med9 = None
            for _mk9 in _style_mod.VISIBLE_BEHAVIOR:
                if str(_std9 or "").lower().startswith(_mk9):
                    _med9 = _mk9
                    break
            if _med9:
                _sty_final = list(_style_mod.VISIBLE_BEHAVIOR[_med9])
                print("%s 🎨 媒材词走可见行为表：%s（%d 词）"
                      % (TAG, _med9, len(_sty_final)))
            else:
                _sty_final = style_boost(style_expand(_style_tags))
            # ★ 2026-11-15 用户报"生成内容爆了"：3VL 输出长文被逐句拆开，
            #   ⑤ 没有上限 -> 60+ 个近义画风词。这里统一收口：
            #   ① 归一化去重（大小写/空格） ② 近义包含（短的被长的覆盖） ③ 上限 12
            _seen9b, _uniq2 = set(), []
            for _t in sorted(_sty_final, key=lambda x: -len(str(x))):
                _k = re.sub(r"[^a-z0-9 ]", "", str(_t).lower()).strip()
                if not _k or _k in _seen9b:
                    continue
                # 已经被更长的同类覆盖（如 cel shading ⊂ cel shading details）
                if any(_k in _o for _o in _seen9b):
                    continue
                _seen9b.add(_k)
                _uniq2.append(_t)
            _sty_final = _uniq2[:12]
            if len(_uniq2) > 12:
                print("%s ✂️ ⑤ 画风 %d -> 12（近义收口）" % (TAG, len(_uniq2)))
        _rest_tags = drop_conflict(_rest_tags, _style_tags)
        # ★ 2026-11-03 实证：**自然语言（成品描述）才是画风的强通道**。
        #   tag 版马赛克=高清插画；句子版马赛克=真马赛克（用户实测"立竿见影"）。
        #   所以认出标准画风词时，把 tag 重写成一段"成品描述"，整段当提示词。
        _nl_used = False
        _mood = ""
        _head9 = []
        _mood_used = False
        if _seed9 and not _VLSTY and not str(输出语言 or "").startswith("中文"):
            try:
                _NL_SYS = (
                    "Write ONE short English sentence (max 25 words) that sets the MOOD "
                    "and the edges of this picture - the feeling, the light, the air.\n"
                    "It must NOT list objects, clothing or body parts (the tags already do).\n"
                    "Output the sentence only, no quotes, no tags."
                )
                _nl_in = ("STYLE: %s\nTAGS: %s" % (_seed9, ", ".join(_rest_tags)))
                # 有参考图：VL 只提画风属性 + 文案漏掉的内容，交给 8B 去写
                if 外接图片 is not None:
                    try:
                        _fm = _VL_FACETS.get("raw") or ""   # 不再二次调 VL
                        if _fm and _fm.strip():
                            _nl_in += "\nIMAGE_STYLE_FACETS: " + _fm.strip()[:600]
                            print("%s 🖼 VL 画风属性已并入：%s"
                                  % (TAG, _fm.strip()[:80]))
                    except Exception as _e11:
                        print("%s ⚠️ VL 属性提取失败（忽略图）: %s" % (TAG, _e11))
                # 有参考图时 VL 已经给出画风段落，**直接用**，不让 8B 重写
                _vlsty = _VL_FACETS.get("style", "")
                # ★ 2026-11-15 用户报运行 70s：这句画风描述之前用 enrich_once 另起了
                #   一次服务（加载模型 ~8s）。主会话还开着就直接用它。
                # ★ 2026-11-15 速度：优先用理解层顺带产出的「氛围」句，
                #   它与意图同一次调用，不用再加载一次模型。
                _nl = _vlsty or str((_intent or {}).get("氛围") or "").strip()
                if not _nl:
                    try:
                        _nl = _call(_NL_SYS, _nl_in, n_predict=420, temp=0.4)
                    except Exception:
                        _nl = ""
                if not _nl:
                    try:
                        if not _CLIP_MODE:
                            _nl = enrich_once(模型, 显存策略, _NL_SYS, _nl_in,
                                              n_predict=420, temp=0.4)
                    except Exception:
                        _nl = ""
                _nl = " ".join(str(_nl or "").split())
                _mood = _nl
                if len(_nl.split()) >= 4:
                    print("%s 📜 自然语言画风（%d 词）：%s..."
                          % (TAG, len(_nl.split()), _nl[:90]))
                    _mood_used = True
            except Exception as _e10:
                print("%s ⚠️ 自然语言改写失败（退回 tag）: %s" % (TAG, _e10))
        # ★ V1.1.6_noconflict：生成端去矛盾 —— 树产出的六块先自洽，再组装整串。
        #   放在 _whole 组装之前，所以六块框和整串都拿到清理后的结果。
        #   中文模式不走这里（中文由 LLM 直接成句，改动另算）。
        if not str(输出语言 or "").startswith("中文"):
            try:
                _cfl_src = (str(_user_text or "") + " " + str(描述 or "")).strip()
                _blk, _cfl_logs = _dedupe_conflicts(_blk, _cfl_src)
                for _cfl in _cfl_logs:
                    print("%s 🧹 生成端去矛盾：%s" % (TAG, _cfl))
                if _cfl_logs:
                    _rest_tags = [t for k in BL if k != "画风" for t in _blk[k]]
            except Exception as _cfl_e:
                print("%s ⚠️ 生成端去矛盾失败（保持原样）：%s" % (TAG, _cfl_e))
        # ★ V1.1.6_light：光/质感/主光方向 -> ⑤（排画风词之前）；
        #   环境层次/前景 -> ④，湿感 -> ①，瞬间状态 -> ③（后四类只在自动丰富）。
        _light_tags, _light_added = [], []
        if not str(输出语言 or "").startswith("中文"):
            try:
                _light_src = (str(_user_text or "") + " " + str(描述 or "")).strip()
                _light_tags, _light_logs, _light_added = enrich_picture(
                    _blk, _light_src, 模式)
                for _lg in _light_logs:
                    print("%s ✨ %s" % (TAG, _lg))
                if _light_tags and 生成画风:
                    _blk["画风"] = list(dict.fromkeys(
                        list(_light_tags) + list(_blk.get("画风") or [])))
                elif _light_tags:
                    _light_tags = []
                _rest_tags = [t for k in BL if k != "画风" for t in _blk[k]]
            except Exception as _le:
                print("%s ⚠️ 光/氛围补全失败（保持原样）：%s" % (TAG, _le))
                _light_tags, _light_added = [], []
        if True:  # 情绪句只追加，不顶替 tag 串
            # ★ 开关=运行边界：装配前按开关最后裁剪一次（VL 合并后仍可能塞回内容）
            for _k8, _f8 in zip(BL, [生成角色, 生成衣着, 生成动作,
                                    生成环境, 生成画风, 生成镜头]):
                if not _f8:
                    _blk[_k8] = []
                    if _k8 == "画风":
                        _sty_final = []
            # ★ 顺序：①②③④⑤⑥ —— 画风自然落在 ④ 之后（anima 官方顺序）
            # ★ 2026-11-05 用户定：**每块 6~10 个 tag** 为宜，超了截断（⑤ 不截）
            _ordered = []
            for _k9 in BL:
                if _k9 == "画风":
                    continue          # ★ 2026-11-06 画风挪到最后（第 2 项实验）
                else:
                    _vals = _blk.get(_k9, [])
                    # ★ V1.1.5 用户定：每块上限 10 -> 25（原上限的 2.5 倍）
                    _BLK_CAP = int(os.environ.get("ANIMA_BLK_CAP", "25") or 25)
                    if len(_vals) > _BLK_CAP:
                        print("%s ✂️ %s 块 %d -> %d" % (TAG, _k9, len(_vals), _BLK_CAP))
                        _vals = _vals[:_BLK_CAP]
                    _ordered.extend(_vals)
            _whole = no_cjk(", ".join(_ordered))
            # ★ V1.1.5：最后一道字面清洗（画风配方会带进 animification 这类噪声）
            _whole = _whole.replace("animification", "anime style")
            _seenw, _keepw = set(), []
            for _w in [x.strip() for x in _whole.split(",") if x.strip()]:
                if _w.lower() not in _seenw:
                    _seenw.add(_w.lower())
                    _keepw.append(_w)
            _whole = ", ".join(_keepw)
            if _intent_en:
                if _writer_mode:
                    # ★ 2026-11-10 用户定：LLM 是**写作者**，不是填词器。
                    #   复杂意图 -> 只留极少量硬 tag（角色/扮演），其余交给这段文字。
                    _hard = []
                    # ★ 2026-11-10：前 6 个不够 —— 被模仿者的衣服/发型特征会被截掉
                    for _t_ in _blk.get("角色", [])[:10]:
                        if str(_t_).lower() not in [x.lower() for x in _hard]:
                            _hard.append(_t_)
                    _hard = [t for t in _hard if "impersonation" not in str(t).lower()]
                    if len(_icast) > 1:
                        _hard.append("impersonation")
                    for _t9 in _ref_feats[:6]:
                        if _t9 not in _hard:
                            _hard.append(_t9)
                    _whole = ", ".join(_hard + [_intent_en])
                    print("%s ✍️ 整体 = %d 个硬 tag + 作者文字（%d 词）"
                          % (TAG, len(_hard), len(_intent_en.split())))
                else:
                    _whole = (_whole + ", " + _intent_en) if _whole else _intent_en
                    print("%s 📝 意图句已并入整体（%d 词）" % (TAG, len(_intent_en.split())))
            if _mood_used and _mood and not _writer_mode:
                _whole = _whole + ", " + _mood if _whole else _mood
            _uniq9 = []
            for _t9 in _sty_final:
                _k9s = str(_t9).strip().lower()
                if _k9s and _k9s not in [u.lower() for u in _uniq9]:
                    _uniq9.append(_t9)
            _sty_final = _uniq9
            # ★ 2026-11-06 画风强度：弱=3 个 / 中=6 个 / 强=全部且在开头再放一次
            # ★ V1.2.5 结构：强度统一走 assemble_util（弱3 / 中6 / 自动6 / 强不限）
            _head9 = []
            try:
                from assemble_util import apply_strength as _ap9
                _kept9, _cut9 = _ap9(_sty_final, 画风强度)
                if _cut9:
                    print("%s ✂️ 画风强度=%s：⑤ 从 %d 收到 %d" % (TAG, 画风强度, len(_sty_final), len(_kept9)))
                _sty_final = _kept9
            except Exception as _ap9e:
                print("%s ⚠️ 强度截断失败（用原列表）：%s" % (TAG, _ap9e))
            # ★ V1.1.6_light：光/质感词放在画风词**之前**（画风仍在整串最末），
            #   且不受「画风强度=弱/中」的截断影响 —— 原文提到的光必须在。
            if _light_tags:
                _seenL = {str(x).strip().lower() for x in _light_tags}
                _sty_final = list(_light_tags) + [
                    x for x in _sty_final
                    if str(x).strip().lower() not in _seenL]
            # ★ V1.1.6：把最终画风词（含配方辅助词）同步回 ⑤，
            #   强档不截断 -> ⑤ 里能看到全部画风词
            _seenA, _styA = set(), []
            for _tA in _sty_final:
                _kA = str(_tA).strip().lower()
                if _kA and _kA not in _seenA:
                    _seenA.add(_kA)
                    _styA.append(_tA)
            _blk["画风"] = _styA
            if _head9:
                _whole = no_cjk(", ".join(_head9)) + ", " + _whole if _whole else no_cjk(", ".join(_head9))
            # ★ 2026-11-10：角色 tag 兜底补一次（可能被垃圾过滤/覆盖吃掉）
            try:
                _need = []
                for _r9, _k9 in _icast:
                    _nm9 = _chr.load().get(_k9, {}).get("name") or _k9
                    if _nm9.lower() not in _whole.lower():
                        _need.append(_nm9)
                if _need:
                    _whole = ", ".join(_need + [_whole]) if _whole else ", ".join(_need)
                    print("%s 🎭 角色 tag 兜底补回：%s" % (TAG, "、".join(_need)))
            except Exception:
                pass
        # ★ 2026-11-01 用户规则：原文是硬约束 —— 在**最终串**上补齐。
        #   词库能给的直接补英文；词库没有的交模型翻一次（只翻缺的那几个词）。
        try:
            _wl = _whole.lower()
            def _best_en(z, e):
                _sv = lex.style_lookup(z)
                if _sv:
                    return " ".join(w for w in str(_sv).replace("_", " ").split()
                                    if w != "(medium)") or str(_sv)
                return e
            _miss_seg = [(z, _best_en(z, e)) for z, e in _seg_zh(_user_text)
                         if str(e).lower() not in _wl and z not in _whole]
            if _miss_seg and not _writer_mode:
                _add2 = [e for _z, e in _miss_seg]
                _whole = ", ".join([_whole] + _add2) if _whole else ", ".join(_add2)
                print("%s 🧷 原文补齐：%s"
                      % (TAG, "、".join("%s→%s" % (z, e) for z, e in _miss_seg[:6])))
            # 词库切不出的残片（如"泡澡"）-> 交 LLM 翻一次
            _rest2 = str(_user_text or "")
            for _z2, _e2 in _seg_zh(_user_text):
                _rest2 = _rest2.replace(_z2, "|", 1)
            _orph2 = [x for x in _rest2.split("|")
                      if len(x) >= 2 and re.fullmatch(r"[\u4e00-\u9fff]+", x)]
            if _orph2:
                _q4 = "\n".join("%d. %s" % (i + 1, x)
                                 for i, x in enumerate(_orph2))
                if not _CLIP_MODE:
                    _raw4 = enrich_once(模型, 显存策略,
                                        "把下面每一行中文翻成英文 image tag（小写、空格），"
                                        "一行对一行、编号对齐，只写英文。", _q4,
                                        n_predict=40 * len(_orph2) + 60, temp=0.1)
                _g4 = {}
                for _l4 in str(_raw4 or "").split("\n"):
                    _m4 = re.match(r"\s*(\d+)[.、)]\s*(.+)", _l4)
                    if _m4:
                        _j4 = int(_m4.group(1)) - 1
                        if 0 <= _j4 < len(_orph2):
                            _g4[_j4] = _m4.group(2).strip()
                _JUNK4 = re.compile(r"^\s*(style of|art style|scene style|style's|style|unknown)\s*$", re.I)
                _TAILW = re.compile(r"\b(the|a|an|of|with|in|on|to|at|and|or|"
                                    r"for|by|from|as|is|are|was|were|her|his|its|them|their|she|he|it)$", re.I)
                _add4 = [v for k4, v in sorted(_g4.items())
                         if v and not _CJK_ANY.search(v)
                         and not _JUNK4.match(v)
                         and len(v.split()) >= 2          # ★ 半句（in the）不要
                         and not _TAILW.search(v)         # ★ 以冠词/介词结尾的不要
                         and v.lower() not in _whole.lower()]
                if _add4 and not _writer_mode:
                    _whole = ", ".join([_whole] + _add4) if _whole else ", ".join(_add4)
                    print("%s 🧷 残片补齐：%s" % (TAG, "、".join(_add4[:6])))
        except Exception as _e4:
            print("%s ⚠️ 原文补齐失败: %s" % (TAG, _e4))
        if _unk and not _writer_mode:
            _whole = ", ".join(x for x in (_whole, no_cjk(", ".join(_unk))) if x)
        # ★ 2026-11-15 用户报「画风位置还是错的」：画风后面还有
        #   原文硬补 / 残片补齐 / 未归类继续追加，把画风夹在中间。
        #   改为所有追加结束后再放画风。
        if _sty_final:
            # ★ 2026-11-15 用户定：跨块近义折叠交给程序，同类最多 3 个。
            if _whole:
                _flat = [x.strip() for x in _whole.split(",") if x.strip()]
                _nf = len(_flat)
                _flat = _drop_filler(_flat)
                if len(_flat) < _nf:
                    print("%s 🧹 空泛填充词：%d -> %d"
                          % (TAG, _nf, len(_flat)))
                _ft = _fold_dups(_flat, cap=3)
                if len(_ft) < len(_flat):
                    print("%s ✂️ 近义折叠：%d -> %d"
                          % (TAG, len(_flat), len(_ft)))
                _whole = ", ".join(_ft)
            # ★ 2026-11-15：画风也要过一遍去重/填充词（否则末尾会出现两次 cel rendering）
            _sty_final = _fold_dups(_drop_filler(_sty_final), cap=3)
            _whole = ((_whole + ", " + no_cjk(", ".join(_sty_final)))
                      if _whole else no_cjk(", ".join(_sty_final)))
            # ★ V1.1.6：最后一道去重——同一画风的变体只留后面那个（标准写法）
            try:
                def _ck2(_t):
                    return re.sub(r"\s+", " ", str(_t).strip().lower())
                _parts10 = [x.strip() for x in _whole.split(",") if x.strip()]
                _keys10 = [_ck2(x) for x in _parts10]
                _keep10 = []
                for _i10, _x10 in enumerate(_parts10):
                    if _keys10[_i10] and _keys10[_i10] in _keys10[_i10 + 1:]:
                        continue      # 后面还有同义的，丢
                    _keep10.append(_x10)
                if len(_keep10) != len(_parts10):
                    _whole = ", ".join(_keep10)
                    print("%s ✂️ 画风变体去重：%d -> %d"
                          % (TAG, len(_parts10), len(_keep10)))
            except Exception:
                pass
        # ★ V1.1.5：画风追加完之后再清一道（animification 等噪声）
        _whole = _whole.replace("animification", "anime style")
        _sw3, _kw3 = set(), []
        for _w3 in [x.strip() for x in _whole.split(",") if x.strip()]:
            if _w3.lower() not in _sw3:
                _sw3.add(_w3.lower())
                _kw3.append(_w3)
        _whole = ", ".join(_kw3)
        # ★ V1.1.6_light：自动丰富整串 30~45 个 tag（用户 2026-11-25 定的验收口径）。
        #   超 45 时从尾部删**未受保护**的词（补全的光/环境/湿感/景别不删）；
        #   低于 30 只告警，不注水补（用户原话：重复比少更糟）。
        if (not str(输出语言 or "").startswith("中文")
                and _mode(模式) == "自动丰富"):
            try:
                _partsB = [x.strip() for x in _whole.split(",") if x.strip()]
                _protectB = set(_light_added) | {
                    str(x).strip().lower() for x in _sty_final}
                # 原文锚点（pool / bikini / ice cream / close-up …）不许被预算裁掉
                _anchorB = {str(_eB).strip().lower()
                            for _zB, _eB in _seg_zh(_user_text)
                            if str(_eB).strip()}
                _keepB, _dropB = _budget_trim(
                    _partsB, [], protect=_protectB, anchor=_anchorB)
                if _dropB:
                    _whole = ", ".join(_keepB)
                    print("%s ✂️ 总量预算 45：删未受保护 %d 个（%s）"
                          % (TAG, len(_dropB), "、".join(_dropB[:4])))
                _nB = len(_keepB)
                print("%s 📊 整串 %d 个 tag（目标 30~45）" % (TAG, _nB))
                if _nB < TAG_BUDGET_MIN:
                    print("%s ⚠️ 整串只有 %d 个 tag（低于 30：树产出偏少，不注水补）"
                          % (TAG, _nB))
            except Exception as _be:
                print("%s ⚠️ 总量预算失败（保持原样）：%s" % (TAG, _be))
        # ★ 2026-10-31 块内合理性**交叉检查**：拿分类器复核模型标的块，
        #   不一致就**只提示、不删**（删不删让人决定，避免又一次"代码猜块"）。
        _chk = classify_en_tags([(t, "") for k in BL for t in _blk[k]])[0]
        _chk = {SYM[k]: set(v) for k, v in _chk.items()}
        _mism = []
        for _k in BL:
            for _t in _blk[_k]:
                for _k2, _v2 in _chk.items():
                    if _k2 != _k and _t in _v2:
                        _mism.append("%s(标%s/疑%s)" % (_t, _k, _k2))
        _note2 = ("【树模式】种子=%s → %d 个 tag（%s）；未归类 %d 个%s"
                  % (desc[:16], len(_tags), _note, len(_unk),
                     ("（%s）" % "、".join(_unk[:6])) if _unk else "")
)
        print("%s 🌳 %s" % (TAG, _note2))
        if _char_note:
            _note2 = _note2 + "\n  🧑‍🎤 " + _char_note
        # ★ V1.1.6：英文输出清洗——非视觉词 / 碎片 / 错译
        if not str(输出语言 or "").startswith("中文"):
            _BAD_EN = ("sweet scent", "scent", "smell", "fragrance", "taste",
                       "temperature", "sound", "bgm", "melody", "on the body",
                       "in the water", "of her", "of his", "on her body")
            _FIX_EN = {"": ""}
            _partsE = [x.strip() for x in str(_whole or "").split(",") if x.strip()]
            _keptE, _seenE = [], set()
            _droppedE = 0
            for _pe in _partsE:
                _le = _pe.lower()
                for _fa, _fb in _FIX_EN.items():
                    _le = _le.replace(_fa, _fb)
                _pe = _le if _le != _pe.lower() else _pe
                if _le in _BAD_EN or _le in ("", "the", "a", "an"):
                    _droppedE += 1
                    continue
                if _le in _seenE:
                    _droppedE += 1
                    continue
                _seenE.add(_le)
                _keptE.append(_pe)
            if _droppedE:
                _whole = ", ".join(_keptE)
                print("%s 🧹 英文清洗：指掉 %d 个非视觉/碎片/重复"
                      % (TAG, _droppedE))

        # ★ V1.1.6_rel：英文 = 关系短句（2~3 句，每句 ≤10 词）+ 六块 tag。
        #   短句放整串最前（模型先读关系），画风 tag 仍在最末；ANIMA_REL=0 关闭。
        #   纯 tag 输入 / 长输入降档走更早的返回，不经过这里（保持纯 tag）。
        if (not _is_zh_out) and not _writer_mode \
                and os.environ.get("ANIMA_REL", "1") != "0":
            try:
                _rel_blocks = {k: list(_blk.get(k, [])) for k in BL}
                _rel_sents, _rel_notes = _en_rel.make_sentences(
                    _call, str(_user_text or desc or ""), _rel_blocks,
                    log=lambda _m: print("%s %s" % (TAG, _m)))
                for _rn in (_rel_notes or []):
                    print("%s ⚠️ 关系短句：%s" % (TAG, _rn))
                if _rel_sents:
                    _whole, _rel_dropped = _en_rel.attach(
                        _whole, _rel_sents, _blk)
                    print("%s 🔗 关系短句 %d 句 / %d 词：%s"
                          % (TAG, len(_rel_sents),
                             sum(len(s[:-1].split()) for s in _rel_sents),
                             " ".join(_rel_sents)))
                    if _rel_dropped:
                        print("%s ✂️ 与短句冲突的姿态 tag 已删：%s"
                              % (TAG, "、".join(_rel_dropped)))
                else:
                    print("%s · 关系短句未产出，保持纯 tag" % TAG)
            except Exception as _rel_e:
                print("%s ⚠️ 关系短句失败（保持纯 tag）：%s" % (TAG, _rel_e))

        # 「中文tag框」写**中文（英文）**，前端解析时会去掉括号，剩中文
        _tagbox = "\n".join(
            "%s %s（%s）" % ("①②③④⑤⑥"[i3], _zh_of(t), t)
            for i3, k in enumerate(BL) for t in _blk[k])
        _tb2 = []
        for _ln2 in _tagbox.split("\n"):
            if _ln2.strip().startswith("⑤") and "（" in _ln2 and _ln2.endswith("）"):
                _head2, _rest2 = _ln2.split(" ", 1)
                _cn2, _en2 = _rest2.rsplit("（", 1)
                _en2 = _en2[:-1]
                _low2 = _en2.strip().lower()
                if _low2.startswith("gouache"):
                    _cn2 = "水粉画"
                elif _low2.startswith("watercolor"):
                    _cn2 = "水彩画"
                _ln2 = "%s %s（%s）" % (_head2, _cn2, _en2)
            _tb2.append(_ln2)
        _tagbox = "\n".join(_tb2)
        # ★ 2026-11-06 中文输出（MOSS 用）：六块本来就是中文，直接拼结构化中文整段
        if str(输出语言 or "").startswith("中文"):
            # ★ 2026-11-06 用户定：中文模式**不匹配 tag**，直接由模型联想成中文句子。
            #   中文与英文是两条独立通路（英文给 anima，中文给 MOSS/Qwen3.5）。
            _zb9 = {_sy9: [(_zh_of(_t9) or _t9) for _t9 in _blk.get(_kb9, [])]
                    for _kb9, _sy9 in zip(BL, "①②③④⑤⑥")}
            # ★ 2026-11-06 用户定：中文**基于 tag 群**成句，不许自由发挥；
            #   tag 是事实源，模型只负责把它们连成通顺的中文句子。
            _pts9 = []
            for _sy9, _lb9 in SEC_ZH:
                _v9 = [x for x in _zb9.get(_sy9, []) if x][:12]   # ★ 每块最多 12 个要点
                if _v9:
                    _pts9.append("%s：%s" % (_lb9, "，".join(_v9)))
            # ★ 用户定：原文（系统词+要点）总长控制在 1.5k 字以内
            # ★ V1.1.5 用户定：中文不靠 tag，直接拿**原文**去扩写
            _pts_txt = str(_user_text or 描述 or "").strip()
            if len(_pts_txt) > 600:
                _pts_txt = _pts_txt[:600]
            _pts9 = [_pts_txt]
            # ★ V1.1.5：中文模式用「从 prompt-craft 蒸馏」的写作预设
            try:
                import zh_preset as _zp
                _zh_sys2 = _zp.ZH_SYS + "\n\n" + _zp.ZH_CHECK
            except Exception:
                _zh_sys2 = "把下面要点写成六块中文。"
            print("%s 📏 中文成句输入：要点 %d 字 + 系统词 %d 字 = %d 字"
                  % (TAG, len(_pts_txt), len(_zh_sys2), len(_pts_txt) + len(_zh_sys2)))
            try:
                _zh6 = enrich_once(模型, 显存策略, _zh_sys2, "\n".join(_pts9), n_predict=700, temp=0.4)
                _zh6 = str(_zh6 or "").strip()
                # ★ V1.1.5：按「块」收集正文——模型常写成
                #   **【角色特征】** 占一行，正文另起一行。
                _LB9 = ("角色特征", "服装细节", "动作与道具",
                        "环境与背景", "画风与光影", "镜头与构图")
                _parts9 = {}
                _cur = None
                for _ln9 in str(_zh6 or "").splitlines():
                    _t9 = _ln9.strip().strip("*#-> ").strip()
                    if not _t9:
                        continue
                    _hit = None
                    for _lb9 in _LB9:
                        _pat = re.compile(r"^【?\s*" + _lb9 + r"\s*】?\s*[:：]?\s*(.*)$")
                        _m9 = _pat.match(_t9)
                        if _m9:
                            _hit = (_lb9, _m9.group(1).strip())
                            break
                    if _hit:
                        _cur = _hit[0]
                        _parts9.setdefault(_cur, "")
                        if _hit[1]:
                            _parts9[_cur] = (_parts9[_cur] + " " + _hit[1]).strip()
                        continue
                    if _cur:
                        _parts9[_cur] = (_parts9[_cur] + " " + _t9).strip()
                _have = [k for k in _LB9 if _parts9.get(k)]
                # ★ V1.1.5：中文不强制六块——拆不出块就整段用
                if len(_have) < 2:
                    _free = " ".join(str(_zh6 or "").split())
                    # ★ 剥掉模型自己写的七维标签（**瞬间** 等），只留正文
                    for _lbl in ("瞬间", "明度结构", "光", "空间与镜头", "色彩",
                                 "材质", "收尾", "第一原则", "写完自检"):
                        _free = _free.replace("**%s**" % _lbl, "")
                    _free = _free.replace("【", "").replace("】", "")
                    _free = re.sub(r"\s{2,}", " ", _free).strip()
                    # ★ V1.1.5：灯具名词会被画成具体的灯 → 换成光斑描述
                    #   用中性词，避免句子变扭；再把量词从"盏"换成"片"
                    for _a in ("路灯", "钠灯", "灯管", "灯泡", "台灯", "日光灯"):
                        _free = _free.replace(_a, "光源")
                    _free = _free.replace("那盏", "那片").replace("一盏", "一片")
                    _free = _free.replace("光源光", "光源").replace("光源的光晕", "光晕")
                    # ★ V1.1.5：**不许用摄影/电影光影术语** —— 换成大白话
                    _JARGON = (
                        ("主光与补光比例", "亮暗拉开"), ("主光", "光"), ("补光", "另一侧的光"),
                        ("光比", "亮暗差"), ("硬光", "光边很利"), ("半硬光", "光边偏利"),
                        ("柔光", "光边很软"), ("轮廓光", "背后的亮边"), ("逆光", "从背后来的光"),
                        ("侧逆光", "从侧后方来的光"), ("顶光", "从头顶下来的光"),
                        ("环境光", "周围的光"), ("氛围光", "气氛里的光"), ("边缘光", "边缘的亮边"),
                        ("衰减", "光停"), ("反差", "亮暗差"), ("明调", "整体偏亮"),
                        ("暗调", "整体偏暗"), ("低调", "整体偏暗"), ("高调", "整体偏亮"),
                        ("景深", "背景"), ("焦段", "镜头"), ("焦距", "镜头"),
                        ("三分法", "三分位置"), ("电影感", "画面感"), ("电影级", "画面感"),
                        ("色温", "色"), ("开尔文", ""), ("stop", "档"), ("stops", "档"),
                    )
                    for _ja, _jb in _JARGON:
                        _free = _free.replace(_ja, _jb)
                    # 清掉"3200K / 6500 K"这类色温数字
                    _free = re.sub(r"\d{4}\s*[Kk]", "", _free)
                    # 清掉"8:1 / 4:1"这类比例
                    _free = re.sub(r"\d+\s*[:：]\s*\d+", "", _free)
                    _free = _free.replace("档的", "档").replace("档比", "档")
                    # ★ 硬截断：中文上限 500 字，在句号处断
                    if len(_free) > 500:
                        _cut = _free[:500]
                        _dot = max(_cut.rfind("。"), _cut.rfind("；"))
                        _free = (_cut[:_dot + 1] if _dot > 200 else _cut).strip()
                        print("%s ✂️ 中文超 500 字，已截到 %d 字" % (TAG, len(_free)))
                    if len(_free) >= 60:
                        _whole = _free
                        _b = ["", "", "", "", "", _free]
                        print("%s ✅ 中文自由段：%d 字（不强制六块）"
                              % (TAG, len(_free)))
                print("%s 🧪 中文解析：回包 %d 字，识别到 %d 块"
                      % (TAG, len(_zh6 or ""), len(_have)))
                if len(_have) < 4:
                    print("%s 🧪 回包原文：%s"
                          % (TAG, str(_zh6 or "")[:260].replace(chr(10), " / ")))
                if len(_have) >= 4:
                    _whole = "\n".join("【%s】%s" % (k, _parts9[k]) for k in _LB9 if _parts9.get(k))
                    _b = [_parts9.get(x, "") for x in _LB9]
                    print("%s 中文通路：由 tag 群成句（%d 字）" % (TAG, len(_whole)))
            except Exception as _ez9:
                print("%s ⚠️ 中文成句失败，退回结构化: %s" % (TAG, _ez9))
            if not _whole:
                print("%s 🔍 中文成句原文前 200 字：%s"
                      % (TAG, str(_zh6 or "")[:200].replace(chr(10), " / ")))
            # ★ 2026-11-07 用户定：归类不到的**别扔**，单独成段放最后
            _u9 = [(_zh_of(t) or t) for t in (_unk or [])]
            _u9 = [x for x in _u9 if x]
            if _u9:
                _whole = (_whole.rstrip() + "\n【其他】" + "，".join(_u9)).strip()
                print("%s 📎 未归类 %d 个 -> 末尾【其他】段" % (TAG, len(_u9)))
        return self._finish(_b + [_whole], (_whole,), cn=[_note2],
                            tags=[_tagbox])


_ENSEC = re.compile(r"^\s*(copyrights?|series|characters?|general|artists?|meta)\s*:?\s*$", re.I)
_ENCNT = re.compile(r"\s+\d[\d,\.]*\s*[kKmM]?\s*$")
_ENJUNK = re.compile(r"^[\s?？·•\-—]+$")

# 块判定：**先镜头/画风，再衣着/动作，最后角色/环境**（顺序有意义）


def detect_input_kind(text):
    """识别输入类型：中文/英文 × tag 串/句子。

    返回 (lang, kind) -> ('zh'|'en'|'mixed', 'tags'|'sentence')
    · tag 串：逗号/顿号/换行分隔，分段多且每段很短
    · 句子：分段少、含标点或连词（的/在/着/了）
    """
    t = str(text or "").strip()
    if not t:
        return "zh", "sentence"
    cjk = len(re.findall(r"[\u4e00-\u9fff]", t))
    ascii_letters = len(re.findall(r"[A-Za-z]", t))
    lang = "zh" if cjk and cjk >= ascii_letters else ("en" if ascii_letters else "zh")
    parts = [x.strip() for x in re.split(r"[,，、\n]+", t) if x.strip()]
    if len(parts) >= 3:
        short = sum(1 for x in parts if len(x) <= 12)
        if short / float(len(parts)) >= 0.6:
            return lang, "tags"
    if re.search(r"(\u7684|\u5728|\u7740|\u4e86|\u548c|\u4e0e|\uff0c)", t) and len(parts) < 3:
        return lang, "sentence"
    return lang, "sentence"


def normalize_caption(text):
    """把 VL 的一整行 tags 拆成多行（一行一个 tag）。"""
    t = str(text or "").strip()
    if not t:
        return ""
    if "\n" in t and len(t.split("\n")) > 2:
        return t
    parts = [x.strip(" .;") for x in re.split(r"[,，、;；/|]+", t)]
    return "\n".join([x for x in parts if x])


def normalize_caption_lines(text):
    """把每一行再按逗号/顿号拆开（一行一个 tag）。

    ★ V1.1.5：纯程序路径只按换行切，遇到“一整行都是逗号连写的 tag”
    就会当成 1 个 tag，进而整行落到某一块（实测落到⑤镜头）。
    """
    out = []
    for line in str(text or "").splitlines():
        parts = [x.strip() for x in re.split(r"[,，、;；|]+", line)]
        out.extend([x for x in parts if x])
    return "\n".join(out)


def classify_input(text, has_image=False):
    """六类输入判定。返回 (类别号, 说明)。

    1 英文 tag 串   2 中文 tag 串   3 中文句子
    4 英文句子      5 纯图片        6 图片 + 文本
    """
    raw = str(text or "")
    t = raw.replace("\u200b", "").replace("\ufeff", "").replace("\xa0", "").strip()
    segs = [x for x in re.split(r"[,，、\n]+", t) if x.strip()]
    if has_image:
        if len(segs) < 3 or len(t) < 15:      # ★ 用户定阈值
            return 5, "纯图片"
        return 6, "图片+文本"
    if not t:
        return 3, "中文句子(空)"
    lang, kind = detect_input_kind(t)
    if kind == "tags":
        return (2 if lang == "zh" else 1), ("中文 tag 串" if lang == "zh" else "英文 tag 串")
    return (3 if lang == "zh" else 4), ("中文句子" if lang == "zh" else "英文句子")


def zh_tags_to_en(text):
    """中文 tag 串 -> 英文 tag 串（先按词库拆原子词，再逐个查语库；查不到就原样保留）。"""
    out = []
    for seg in re.split(r"[,，、\n]+", str(text or "")):
        seg = seg.strip().strip("?？").strip()
        if not seg:
            continue
        seg = re.sub(r"^[①②③④⑤⑥]\s*", "", seg)
        # 带括号的旧格式：中文（english） -> 直接取英文
        m = re.match(r"^(.*?)[（(]([^）)]*)[）)]\s*$", seg)
        if m and re.search(r"[A-Za-z]", m.group(2)):
            out.append(m.group(2).strip())
            continue
        for atom in (lex.atoms(seg) or [seg]):
            en = ""
            try:
                if re.search(r"[A-Za-z]", atom) and not re.search(r"[\u4e00-\u9fff]", atom):
                    en = atom
                else:
                    i = lex.best(atom)
                    if i is not None:
                        en = (lex.load()["entries"][i] or [None])[0] or ""
                    if not en:
                        en = lex.style_lookup(atom) or ""
            except Exception:
                en = ""
            out.append(en or atom)
    # ★ 清洗器按行切，这里必须逐行输出（否则整串被当成 1 个 tag）
    return "\n".join([x for x in out if x])


def looks_like_en_tags(text):
    """判断「描述」字段是不是一坨英文 tag（而不是中文句子）。"""
    t = str(text or "")
    if len(t) < 12:
        return False
    lines = [x.strip() for x in t.split("\n") if x.strip()]
    cjk = sum(1 for ch in t if "\u4e00" <= ch <= "\u9fff")
    ascii_letters = sum(1 for ch in t if ch.isalpha() and ch.isascii())
    if cjk and ascii_letters < cjk * 2:
        return False                      # 中文为主 -> 不是 tag 堆
    if len(lines) >= 6:
        return True
    # 单行/两行的：按逗号切，够多也算
    parts = [p for p in re.split(r"[,\n]", t) if p.strip()]
    return len(parts) >= 8 and ascii_letters >= 20


def clean_en_tags(text):
    """booru 粘贴体 -> [tag, ...]（去 ? 行、去频次、下划线转空格、去重）。返回 (tags, 段信息)。"""
    out, seen, sec_hits = [], set(), []
    for ln in str(text or "").split("\n"):
        t = ln.strip()
        if not t or _ENJUNK.match(t):
            continue
        m = _ENSEC.match(t)
        if m:
            sec_hits.append(m.group(1).lower().rstrip(":"))
            continue
        t = _ENCNT.sub("", t).strip().replace("_", " ")
        if is_meta_junk(t):
            continue
        t = re.sub(r"\s{2,}", " ", t).strip(" ,;")
        if not t or _ENJUNK.match(t):
            continue
        # ★ 2026-10-29 用户："清洗不删词" —— **不去重**，有几个留几个
        out.append((t, sec_hits[-1] if sec_hits else ""))
    return out, sec_hits


_EN_BLK = {"idx": None}


def _en_block_index():
    """从 lex_v2 建 en -> 块标（①~⑥）索引（24k 条，加载一次）。"""
    if _EN_BLK["idx"] is not None:
        return _EN_BLK["idx"]
    idx = {}
    try:
        for r in (lex.load().get("entries") or []):
            en, blk = r[0], (r[2] or "")
            m = re.match(r"^([①②③④⑤⑥])", blk)
            if m and en:
                idx.setdefault(en.lower(), m.group(1))
    except Exception as e:
        print("%s 建 en->块 索引失败（退回关键词表）: %s" % (TAG, e))
    # ★ V1.1.5：把「补充学习库」也并进来（遇到过的词下次就能分对）
    try:
        for _k, _v in (lex.ext_block_index() or {}).items():
            idx.setdefault(_k, _v)
    except Exception:
        pass
    _EN_BLK["idx"] = idx
    return idx


_CAT_CACHE = {}


def _tagdb_cat(name):
    """33 万库的 booru 类别（0通用 1画师 3版权 4角色 5元信息）。命中返回 int。"""
    k = str(name or "").lower().replace(" ", "_")
    if k in _CAT_CACHE:
        return _CAT_CACHE[k]
    v = None
    try:
        import sqlite3
        c = sqlite3.connect("file:%s?mode=ro" % lex.TAGDB.replace("\\", "/"),
                            uri=True, check_same_thread=False)
        row = c.execute("select category from tags where name = ?", (k,)).fetchone()
        c.close()
        v = row[0] if row else None
    except Exception:
        v = None
    _CAT_CACHE[k] = v
    return v


# ★ 2026-10-29 用户定调：**只屏蔽 "furry" 这一个词**（猫娘/马娘等照常分类，不屏蔽）。
#   屏蔽 = 不进任何块、不进整体，但说明里列出来（不静默丢）。
_ANIMAL_ROLE = ("furry",)


def is_animal_role(t):
    low = " %s " % str(t or "").lower()
    return any(k in low for k in _ANIMAL_ROLE)


# ★ 2026-10-29 用户定调：**身份/装扮类 -> ②衣着**（“身份靠衣着体现”）。
#   virtual youtuber 会跟 miku 这类角色绑定，所以它不是外貌（①）。


def is_identity_job(t):
    low = " %s " % str(t or "").lower()
    return any(k in low for k in _IDENTITY_JOB)


# ★ 2026-10-29：英文补充的**质量闸门**。实测模型会补 detailed/soft lighting/
#   sharp focus/depth of field/vibrant color scheme 这类“摄影套话”，还会自相矛盾
#   （已有 yellow eyes 又补 blue eyes；已有 solo 又补第二个人的衣服）。



# 互斥属性：同一名词只能有一个取值（眼睛/头发颜色等）
_ENR_ATTR = (("eyes", "eye"), ("hair",), ("skin",))


def _enr_conflict(new, existing):
    """新 tag 和已有 tag 是否互相矛盾（如 blue eyes vs yellow eyes）。"""
    nl = " %s " % new.lower()
    for noun in ("eyes", "hair", "skin"):
        if noun in nl:
            head = new.lower().split(noun)[0].strip()
            if not head:
                continue
            for e in existing:
                el = " %s " % e.lower()
                if noun in el and head not in el:
                    return True
    return False


# （2026-10-29 政策调整：`_ENR_GARMENT` 已删除 —— 允许编场景/编衣服，
#   只拦矛盾、重复、空泛套话。见 RULES.md「补充政策」。）


def enr_ok(new, existing):
    """一条补充 tag 能不能收：查套话 + 查矛盾 + 查重复。"""
    new = _ENR_PREFIX.sub("", str(new or "")).strip()
    if not new or len(new) > 60:
        return False
    if is_meta_junk(new):
        return False
    if _ENR_JUNK.search(new):
        return False
    # 句子式短语（	orn leotard revealing skin / street flooded with rainwater）不要
    if re.search(r"\b(revealing|flooded|casting|directed|drawn|outlined|glistening|"
                 r"stretched|toward the|towards the|under the|above the)\b", new, re.I):
        return False
    # ★ 2026-10-29 用户选 C：**只拦完全相同**，近义/包含关系放行
    #   （cowboy shot from below 和 cowboy shot 并存 → 允许，重复能提高命中率）。
    #   原来这里拦"包含关系"，把能用的补充也拦掉了，导致补不到 45。
    if new.lower() in {e.lower() for e in existing}:
        return False
    if _enr_conflict(new, existing):
        return False
    # 背景互斥：已有 blue sky / white background 之类，就不再补另一个背景
    _BG = ("background", "sky", "scenery", "backdrop")
    _nl2, _hv2 = new.lower(), " ".join(e.lower() for e in existing)
    if any(g in _nl2 for g in _BG) and any(g in _hv2 for g in _BG):
        return False
    # ★ 2026-10-29 政策调整（用户）：anima 对提示词宽容 —— **编场景/编衣服都放行**，
    #   只拦"会互相打架"和"纯吃槽位"的东西：
    #     ① 矛盾（眼色/发色/肤色/背景）  ② 重复   ③ 空泛套话
    #   （原来的"不许凭空造衣服"已删：只要不和已有 tag 冲突，加了画面更满。）
    return True


# ★ 2026-10-29：镜头词独立表（wide angle 之前被误归 ④环境）
# ★ 2026-10-29 镜头词表：**以 Comfyui-Anima_camera_angle 插件的 DEFAULT_TAGS 为准**
#   （源文件：custom_nodes/Comfyui-Anima_camera_angle-master/camera_angle_node.py）
#   它自己的五个轴：azimuth / elevation / distance / tilt / lens。
#   后面几条是模型常吐的别名，保留以免漏判（不算新发明，都是标准 booru 镜头 tag）。





# ★ 2026-10-29 补漏：这些词原表没有，实测被误归 ④环境


def classify_en_tags(tags):
    """把英文 tag 分到六块（**数据优先**）：

      ① 分段标题（Copyrights/Character）      -> ①
      ② tagdb 类别：meta->⑤，copyright/character->①
      ③ lex_v2 的 en->块（2.4 万条）           -> 直接落块
      ④ 关键词表（兜底）
      ⑤ 都没有 -> 未归类（调用方追加到整体，不塞任何块）
    """
    blocks = {s: [] for s in ("①", "②", "③", "④", "⑤", "⑥")}
    unknown, banned = [], []
    idx = _en_block_index()
    for item in tags:
        t, sec = (item if isinstance(item, tuple) else (item, ""))
        low = str(t).lower().strip()
        if is_animal_role(t):
            banned.append(t)          # furry -> 屏蔽（说明里列出）
            continue
        if any(k in (" %s " % low) for k in _CAMERA_KW):
            blocks["⑥"].append(t)
            continue
        for _sym3, _kws3 in _EN_EXTRA:
            if any(k3 in (" %s " % low) for k3 in _kws3):
                blocks[_sym3].append(t)
                break
        else:
            pass
        if any(k3 in (" %s " % low) for _s3, _k3s in _EN_EXTRA for k3 in _k3s):
            continue
        if is_identity_job(t):
            blocks["②"].append(t)     # 身份/装扮 -> ②衣着
            continue
        # ① 分段标题
        if sec in ("copyrights", "copyright", "series", "character", "characters"):
            blocks["①"].append(t)
            continue
        # ② booru 类别
        cat = _tagdb_cat(t)
        if cat == 5:
            blocks["⑤"].append(t)
            continue
        if cat in (3, 4):
            blocks["①"].append(t)
            continue
        # ③ 关键词（人工表：条目少但准）
        hit = None
        for sym, kws in _EN_ORDER:
            flat = []
            for k in kws:
                flat.extend(k) if isinstance(k, tuple) else flat.append(k)
            if any(k in (" %s " % low) for k in flat):
                hit = sym
                break
        if hit:
            blocks[hit].append(t)
            continue
        # ④ 词库块标（2.4 万条，覆盖广但块标有噪声 —— 只在前两级都没命中时用）
        b = idx.get(low) or idx.get(low.replace(" ", "_"))
        if b:
            blocks[b].append(t)
            continue
        unknown.append(t)
    return blocks, unknown, banned


def enrich_once(model_choice, vram_policy, sys_prompt, user_prompt,
                n_predict=420, temp=0.5):
    """**自带一个服务器**跑一次补充调用。

    为什么需要：阶段②收尾时 with _Server(...) 已经退出，srv 的进程没了，
    直接调它会 WinError 10061（连接被拒），然后被 try 吞掉 ——
    实测这就是"中文路径从来不补充"的真凶。
    """
    model = resolve_model(model_choice)
    # ★ V1.1.0：能进程内就不起服务（实测生成 10.3s -> 1.2s）
    _llm2 = _get_local_llm(model) if os.environ.get("ANIMA_LOCAL_LLM", "1") != "0" else None
    if _llm2 is not None:
        try:
            return _llm2.chat(sys_prompt, user_prompt, n_predict=n_predict, temp=temp)
        except Exception as _e:
            print("%s ⚠️ 进程内生成失败，回退服务：%s" % (TAG, _e))
    exe = find_llama()
    if not exe or not model:
        return ""                      # 没有模型就不起服务（测试/环境缺失时）
    ngl, ctx, _note = _vram_plan(vram_policy)
    with _open_llm(exe, model, ngl=ngl, ctx=ctx) as s2:
        return s2.complete(sys_prompt, user_prompt, n_predict=n_predict,
                           temp=temp, think=False)


_ENRICH_ORIG = enrich_once   # ★ V1.1.3：原始版本，CLIP 模式切回时恢复


def _vram_plan(显存策略):
    """按显存策略 + 实际空闲显存，一次算出 (ngl, ctx, 说明)。

    **上下文不能一味拉高**：Qwen3-8B 的 KV 约 200 KB/token 量级，
    ctx 8192 的 KV cache 是**启动时按上限预分配**的 —— 空着的部分纯属白占显存，
    而那些显存本该留给出图模型。

    ★ 2026-10-28 用户定调：「3200 token 用 8192 上下文，空余部分是浪费…
      还要留好余量，所以 5000 应该会好些」。
    实测一次拆解调用 ≈ 提示词 1600 + 思考 ≤1200 + 答案 600 ≈ 3400 token，
    所以档位改成：**5120 / 4096 / 3072**，并可用 `ANIMA_CTX` 覆盖。
    """
    import os as _o
    def _env(default):
        try:
            v = int(_o.environ.get("ANIMA_CTX", "0") or 0)
            return v or default
        except Exception:
            return default

    if 显存策略 == "纯CPU":
        return 0, _env(4608), "纯CPU（不占显存，上下文 4608）"
    if 显存策略 == "全GPU":
        free = free_vram_mb()
        return 99, _env(4608), "全GPU（强制上卡，上下文 4608%s）" % (
            "，当前空闲 %d MB" % free if free is not None else "")
    free = free_vram_mb()
    if free is None:
        return 99, _env(4096), "量不到显存，按 4096 保守走"
    # ⚠️ 门槛按**串行使用**定，不是并行。
    #    这个节点的常态是：先跑提示词 -> 模型 offload -> 再出图。
    #    两者不同时占卡，所以 LLM 跑的时候可以放心用。
    if free >= 5000:
        return 99, _env(4608), "空闲 %d MB，上下文 4608（省显存，够 3400 token 的调用）" % free
    if free >= 3500:
        return 99, _env(4096), "空闲 %d MB，上下文 4096" % free
    if free >= 2500:
        return 99, _env(3072), "空闲 %d MB 偏紧，上下文降到 3072（仍走 GPU）" % free
    return 99, _env(3072), ("空闲显存只剩 %d MB，上下文 3072、仍尝试 GPU；"
                            "若启动失败请改用「纯CPU」" % free)


def _strip_head(text):
    """剥掉 `模式:丰富 | 块:… | 描述:…` 这类前缀，只留下描述本体。"""
    t = str(text or "")
    m = re.search(r"描述\s*[:：]\s*(.+)$", t, re.S)
    if m:
        return m.group(1).strip()
    return t.strip()


def render_whole(boxes):
    return ", ".join(b for b in boxes if b and b.strip())


NODE_CLASS_MAPPINGS = {"AnimaPromptWriter": AnimaPromptWriter}
NODE_DISPLAY_NAME_MAPPINGS = {"AnimaPromptWriter": "Anima 提示词生成 V1.2.2 (一步到位 · 刻板树→六块)"}
