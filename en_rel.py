# -*- coding: utf-8 -*-
"""V1.1.6_rel · 英文「关系层」：用 2~3 句极短英文先写关系，tag 再补细节。

背景（用户 2026-11-25 实测）——纯 tag 串会丢关系：
  · "applying ice cream" 没写涂在哪      -> 画面里人没在涂
  · swim ring 与 pool 并列、没有关系     -> 人像坐在地上
  · "lying down" 与 "sitting" 同时存在   -> 姿态折中

做法：
    英文提示词 = 关系短句（2~3 句，每句 ≤10 词）+ 六块 tag
    短句放整串最前（模型先读关系），画风 tag 仍放最后。
    ANIMA_REL=0 关闭本层，回到纯 tag。

为什么是 10 词：anima 的文本编码器是 Qwen3-0.6B，长难句吃不稳；
拆成多条短句比压成一条长句可靠（用户 2026-11-25 拍板）。

对外接口（nodes_v2 只调这三个）：
    build_user(zh, blocks)                 拼短句层的输入
    make_sentences(call, zh, blocks)       -> (sentences, notes)
    attach(whole, sentences, blocks)       -> (new_whole, dropped_pose_tags)
"""
import re

REL_MAX_WORDS = 10       # 每句词数上限（用户 2026-11-25 修正：18 -> 10）
REL_MAX_SENTS = 3        # 句数上限
REL_NPREDICT = 90        # 生成预算（3 句 × 10 词足够）

EN_REL_SYS = """你是英文画面提示词的「关系层」写句子器。输入 = 中文原文 + 已拆好的六块英文 tag。
你的任务不是罗列 tag，而是用 2~3 句极短英文，把原文里的人和物**怎么发生关系**写清楚。
这些短句会放在整串提示词的最前面，让模型先读到关系；细节全部由后面的 tag 负责。

【句子规则，必须全部满足】
1. 每句 ≤10 个英文单词，句末用句号。
2. 每句只做一个关系：主语 + 动词 + 对象 + 一个介词短语；不要从句、不要逗号。
3. 一句只放一个动作；不要用 and 连接两个动作，不要 while / because / which 从句，不要分词短语堆叠。
4. 名词前不加形容词：颜色、大小、材质、情绪、光泽都交给 tag。句子里只出现主语、动词、对象、介词短语。
5. 用一般现在时；1girl / 1boy 用 She / He，多角色用 A girl / A man 或原文里的角色名；不写 I / you。
6. 位置关系必须写成介词短语：in / on / inside / floating in / submerged in / leaning on。
   原文出现容器、水面、床、座椅时，短句里必须有这种短语，否则不合格。
7. 动作对象必须照原文写落点：涂抹要写清涂在哪个部位（chest、stomach、shoulder、thigh），
   不许只写 applying ice cream；「往身上」没点名部位时取 chest；不许把「涂抹」换成 brush。
8. 姿态互斥时只取一个：原文「躺坐」取 sitting；不要同时出现 sitting 和 lying down / lying。
9. 只写原文已有的元素；没提的道具、服装、人物、场景不许加；「往身上」这类表述取一个最合理部位即可。
10. 不写画风、媒材、光线、镜头、色调、画质；这些由 tag 负责。

【输出格式】只输出句子本身，一行一句。不要编号、引号、解释、markdown，不要输出 tag。

【示例】
原文：水粉画风，女孩躺坐在游泳圈内，游泳圈飘在泳池中，穿比基尼，往身上涂抹冰淇淋，看向观众。
输出：
She smears ice cream on her chest.
She sits in a swim ring.
The ring floats in the pool.

【反例，不许这样写】
· She is applying ice cream while lying down and sitting in the pool.（一句两个姿态，且没写涂在哪）
· A young girl with long hair smears sweet ice cream on her chest.（堆形容词，且加了原文没有的长发）
"""

# 失败重试时追加的「点名」提示（只重试一次）
_RETRY_HEAD = "\n\n【上一次不合格，请重写】\n"

# 句子开头必须是这些主语/角色词，防止把 tag 行误当句子
_SUBJECT_START = {
    "she", "he", "they", "it", "a", "an", "the", "her", "his", "its",
    "girl", "boy", "woman", "man", "character", "someone", "people",
    "girls", "boys", "women", "men", "two", "three", "both",
}

_SYM_RE = re.compile(r"[①②③④⑤⑥]")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")

# 原文提示「容器 / 水面 / 承载面」-> 短句必须有位置短语
_CONTAINER_HINTS = (
    "游泳圈", "泳圈", "泳池", "水池", "浴缸", "水面", "水中", "水里",
    "池中", "海里", "湖里", "河里", "漂浮", "浮在", "泡在", "浸在",
    "泡澡", "洗澡", "浴池", "水盆", "浴盆", "床", "沙发", "椅子", "窗台",
)

# 原文提示「涂抹 / 贴附」-> 短句必须写出落点（on / onto / over）
_CONTACT_HINTS = ("涂抹", "涂在", "涂到", "抹在", "抹到", "擦在", "蹭在", "敷在", "喷在")

# 位置介词（用于判定，不要求逐字一致）
_PREP_RE = re.compile(
    r"\b(?:floating\s+(?:in|on)|submerged\s+in|soaked\s+in|dipped\s+in|"
    r"sitting\s+(?:in|on)|lying\s+(?:in|on)|standing\s+(?:in|on)|"
    r"leaning\s+on|inside|into|atop|in|on)\b", re.I)

# 位置短语后面允许出现的「容器类」名词（兜底；环境 tag 里的词也会加进来）
_WATER_WORDS = {
    "pool", "water", "sea", "ocean", "lake", "river", "pond", "tub",
    "bathtub", "ring", "swim", "swimming", "float", "floats", "floating",
    "bed", "sofa", "couch", "chair", "windowsill", "floor", "mattress",
    "boat", "sand", "beach", "blanket",
}
_STOP = {
    "the", "a", "an", "of", "in", "on", "at", "with", "and", "or", "to",
    "for", "from", "by", "as", "is", "are", "was", "were", "her", "his",
    "its", "their", "this", "that", "very", "some", "many", "no", "not",
}

_CONTACT_RE = re.compile(r"\b(?:on|onto|over)\b", re.I)

# 姿态 -> 该姿态成立时要删掉的矛盾 tag
_POSE_CONFLICT = {
    "sitting": ("lying", "lying down", "reclining", "on back", "on stomach"),
    "lying": ("sitting", "sitting on", "seiza"),
    "standing": ("sitting", "lying", "lying down", "reclining"),
}
_POSE_RE = {
    "sitting": re.compile(r"\b(?:sits?|sitting)\b", re.I),
    "lying": re.compile(r"\b(?:lies?|lying)\b", re.I),
    "standing": re.compile(r"\b(?:stands?|standing)\b", re.I),
}


def _one_line(text):
    return " ".join(str(text or "").replace("\r", " ").replace("\n", " ").split())


def build_user(zh, blocks):
    """拼短句层输入：中文原文 + 六块英文 tag（每块最多 12 条）。"""
    lines = ["ORIGINAL (原文): " + _one_line(zh)]
    names = ("角色", "衣着", "动作", "环境", "画风", "镜头")
    syms = "①②③④⑤⑥"
    for name, sym in zip(names, syms):
        vals = [str(v).strip() for v in (blocks.get(name) or []) if str(v).strip()]
        if not vals:
            continue
        vals = vals[:12]
        if name == "画风":
            lines.append("%s %s（这些是画风，不要写进句子）: %s"
                         % (sym, name, ", ".join(vals)))
        else:
            lines.append("%s %s: %s" % (sym, name, ", ".join(vals)))
    if needs_position(zh):
        lines.append("NOTE: 原文涉及容器/水面/承载面 -> 句子中必须有位置短语"
                     "（in / on / inside / floating in / submerged in + 容器名），"
                     "例如 in a swim ring / floating in the pool。")
    if needs_contact(zh):
        lines.append("NOTE: 原文有涂抹/贴附类动作 -> 必须写出落点，"
                     "例如 on her chest / on his shoulder。")
    return "\n".join(lines)


def needs_position(zh):
    z = str(zh or "")
    return any(k in z for k in _CONTAINER_HINTS)


def needs_contact(zh):
    z = str(zh or "")
    return any(k in z for k in _CONTACT_HINTS)


def clean_sentences(raw, max_words=REL_MAX_WORDS, max_sents=REL_MAX_SENTS):
    """把模型回包清洗成合格短句；不合格的整句丢弃（不截断，避免半句）。"""
    txt = str(raw or "").strip()
    if not txt:
        return []
    txt = re.sub(r"```[a-zA-Z]*", "", txt).replace("```", "")
    out, seen = [], set()
    for ln in txt.splitlines():
        ln = ln.strip()
        if not ln:
            continue
        ln = re.sub(r"^\s*(?:[-*•·—]+|\d+[.)、:：]|\(\d+\))\s*", "", ln)
        ln = re.sub(r"^(?:sentences?|english|output|sentence|句子|输出)\s*[:：]\s*",
                    "", ln, flags=re.I)
        ln = ln.replace("**", "").strip()
        if not ln:
            continue
        for part in re.split(r"(?<=[.!?])\s+", ln):
            part = part.strip().strip(' "\'“”‘’()[]{}')
            part = _SYM_RE.sub(" ", part)
            part = " ".join(part.split())
            if not part:
                continue
            if not part.endswith((".", "!", "?")):
                part += "."
            if _CJK_RE.search(part) or ":" in part or ";" in part:
                continue
            words = part[:-1].split()
            if not (3 <= len(words) <= max_words):
                continue
            first = re.sub(r"[^a-z']", "", words[0].lower())
            if first not in _SUBJECT_START:
                continue
            part = part[0].upper() + part[1:]
            key = re.sub(r"[^a-z0-9 ]", "", part.lower()).strip()
            if key in seen:
                continue
            seen.add(key)
            out.append(part)
            if len(out) >= max_sents:
                return out
    return out


def _env_words(blocks):
    words = set(_WATER_WORDS)
    for tag in (blocks.get("环境") or []):
        for w in re.findall(r"[a-z]+", str(tag).lower()):
            if len(w) >= 3 and w not in _STOP:
                words.add(w)
    return words


def position_ok(sentences, blocks):
    """短句里是否有「位置介词 + 容器/水面类名词」的短语。"""
    text = " ".join(sentences).lower()
    env = _env_words(blocks)
    for m in _PREP_RE.finditer(text):
        window = " ".join(text[m.end():].split()[:4])
        if any(w in env for w in re.findall(r"[a-z]+", window)):
            return True
    return False


def contact_ok(sentences):
    """涂抹类动作是否写出了落点（on / onto / over）。"""
    return bool(_CONTACT_RE.search(" ".join(sentences)))


def _issues(sents, zh, blocks):
    if not sents:
        return ["没有合格句子"]
    out = []
    if needs_position(zh) and not position_ok(sents, blocks):
        out.append("缺容器/水面的位置短语")
    if needs_contact(zh) and not contact_ok(sents):
        out.append("涂抹类动作没写出落点(on/onto)")
    return out


def _retry_note(issues):
    tips = []
    if any("位置" in x for x in issues):
        tips.append("每句都必须带位置介词短语：in / on / floating in / submerged in + 容器名。")
    if any("落点" in x for x in issues):
        tips.append("涂抹类动作必须写 on her chest / on his shoulder 这样的落点。")
    if any("没有合格句子" in x for x in issues):
        tips.append("只输出 2~3 句英文，一行一句，每句 ≤10 词，句末句号。")
    tips.append("仍然遵守：一句一个关系、不加形容词、不写画风、不写光线。")
    return _RETRY_HEAD + "\n".join("- " + t for t in tips)


def make_sentences(call, zh, blocks, log=None):
    """调一次模型写关系短句；不合格时点名重试一次。

    返回 (sentences, notes)；notes 是给人看的中文警告，节点负责打印。
    """
    zh = _one_line(zh)
    blocks = {k: list(v or []) for k, v in (blocks or {}).items()}
    user = build_user(zh, blocks)
    notes = []

    def _say(msg):
        if log:
            try:
                log(msg)
            except Exception:
                pass

    try:
        raw = call(EN_REL_SYS, user, n_predict=REL_NPREDICT, temp=0.25)
    except Exception as e:
        return [], ["短句模型调用失败：%s" % e]
    sents = clean_sentences(raw)
    issues = _issues(sents, zh, blocks)
    if not issues:
        return sents, notes

    _say("关系短句首次不合格（%s），点名重试一次" % "、".join(issues))
    try:
        raw2 = call(EN_REL_SYS, user + _retry_note(issues),
                    n_predict=REL_NPREDICT, temp=0.15)
    except Exception as e:
        notes.append("重试失败：%s" % e)
        raw2 = ""
    sents2 = clean_sentences(raw2)
    issues2 = _issues(sents2, zh, blocks)
    if len(issues2) < len(issues) or (sents2 and not issues2):
        sents, issues = sents2, issues2
    if not sents:
        notes.append("模型没有给出合格短句（保持纯 tag）")
        return [], notes
    if issues:
        notes.append("短句仍不合格：" + "、".join(issues))
    return sents, notes


def _pose_words(sentences):
    text = " ".join(sentences).lower()
    return {p for p, rx in _POSE_RE.items() if rx.search(text)}


def _is_conflict(tag, conflicts):
    tl = str(tag or "").strip().lower()
    if not tl:
        return False
    for c in conflicts:
        if tl == c:
            return True
        if c in ("lying", "reclining") and tl.startswith(c + " "):
            return True
    return False


def drop_conflicting_poses(whole, sentences, blocks=None):
    """删掉与短句矛盾的姿态 tag（sitting 出现 -> 删 lying down / lying 等）。"""
    poses = _pose_words(sentences)
    conflicts = set()
    for p in poses:
        conflicts |= set(_POSE_CONFLICT.get(p, ()))
    if not conflicts:
        return str(whole or ""), []
    parts = [x.strip() for x in str(whole or "").split(",") if x.strip()]
    kept, dropped = [], []
    for p in parts:
        if _is_conflict(p, conflicts):
            dropped.append(p)
        else:
            kept.append(p)
    if blocks is not None:
        for k in list(blocks):
            vals = list(blocks.get(k) or [])
            keep_vals = [v for v in vals if not _is_conflict(v, conflicts)]
            if len(keep_vals) != len(vals):
                blocks[k] = keep_vals
    return ", ".join(kept), dropped


def attach(whole, sentences, blocks=None):
    """短句拼在整串最前（句子 + 空格 + tags），画风 tag 仍在最后。"""
    sents = [s for s in (sentences or []) if str(s).strip()]
    body = str(whole or "").strip()
    dropped = []
    if sents:
        body, dropped = drop_conflicting_poses(body, sents, blocks)
    head = " ".join(sents).strip()
    if not head:
        return body, dropped
    if not body:
        return head, dropped
    return head + " " + body, dropped
