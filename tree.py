# -*- coding: utf-8 -*-
"""新架构零件（2026-10-31）：刻板印象树 + 画风/镜头标准词映射。

**独立模块，先不接主流程** —— 跑通了再决定怎么接。

两个能力：

1. `stereotype_tree(...)` 刻板印象树
   种子（"教室"）-> 多层联想 -> 末梢全是 tag。达到目标数就停。
   **关掉的块不参与联想**（用户原话："我关闭的块，就是让模型不要往那个方向去想"）。

2. `standardize(...)` 标准词映射
   用户对画风/镜头的描述往往不准（"那种很干净的厚涂感"），
   让模型把它映射到**已有的标准词表**（139 条画风 / 镜头插件词表），而不是自由发挥。

约定：所有函数都收一个 `complete(sys_prompt, user_prompt, ...) -> str` 的回调，
这样单元测试可以喂假模型，不用起 llama-server。
"""

# 六块的允许清单（传给模型，让它只往这些方向想）
BLOCK_DESC = {
    "①": "角色外貌（发色/发型/瞳色/耳/角/尾/体型/表情）",
    "②": "衣着（版型/材质/颜色/鞋袜/配饰/破损）",
    "③": "动作（手在做什么/视线/身体朝向/姿态）",
    "④": "环境（地点/家具/道具/天气/光线）",
    "⑤": "画风（上色方式/笔触/媒材/流派）",
    "⑥": "镜头（景别/视角/角度）",
}

TREE_SYS = """You are building a **stereotype word tree** for an anime image prompt.

Start from the seed words the user gives, then extend them the way a painter would
associate: what else MUST be there for this scene to read correctly?

Rules:
- Only these categories are allowed: %(blocks)s
- **Every line must start with its category symbol** (one of: %(syms)s) then a space.
- Do NOT write anything outside those categories.
- Each tag is a noun or noun phrase, 2~6 words, **lowercase English**, spaces.
- **Never write Chinese characters inside a tag.** If you think of a Chinese word,
  translate it to English before writing.
- Extend in layers: seed -> things that occupy that place -> details of those things.
  e.g. `④ classroom` -> `④ desks` -> `④ chalk dust on desks`.
- **Stay faithful to the seed**: every tag must be an extension of what the seed
  says. Never contradict it. If the seed says the subject is naked, do NOT invent
  clothing; if the seed names a place, keep that place.
- **MANDATORY items first**: the user block lists MUST items (one per line with a
  category symbol). Every MUST item must appear as its own tag, keeping the exact
  relation (who does what to which object, which hand). Never replace a MUST item
  with a look-alike, never drop it, never contradict it.
- **Fill the empty categories first**: after each seed item, put the next tag into
  the category that currently has the FEWEST items (so ①~⑥ stay balanced), and only
  then go deeper into a category.
- **Do not invent a style**: fill ⑤ ONLY if the seed itself names a style, medium,
  rendering or era (watercolor, oil, cel shading, 90s anime, pixel art, realism...).
  If the seed says nothing about style, leave ⑤ EMPTY — the base model's own look is correct.
- Stop when you have written %(target)d tags. Do not pad, do not repeat.
- No sentences, no explanations, no numbering.
Output format (one per line):
④ chalkboard
① messy hair
② white blouse
"""

STYLE_SYS = """The user describes an art style or camera angle in loose Chinese.
Map it to the **standard vocabulary** below. Pick the closest entry, not a synonym of your own.

Standard vocabulary (tag | 中文 | 含义):
%(vocab)s

Rules:
- Output at most 2 tags, one per line, copied **exactly** from the vocabulary's tag column.
- If nothing fits, output `none`.
- No explanation, no numbering.
"""


def _lines(raw):
    out, seen = [], set()
    for x in str(raw or "").split("\n"):
        t = x.strip().strip("-*0123456789.、 ")
        if not t or t.lower() == "none":
            continue
        k = t.lower()
        if k in seen:            # 去重（模型常把同一个词写两遍）
            continue
        seen.add(k)
        out.append(t)
    return out


def stereotype_tree(complete, seeds, target=30, enabled_blocks=None, temp=0.7, must=None, strict=False):
    """刻板印象树：seeds -> 多层联想 -> (块, tag) 列表（最多 target 个）。

    `complete` 是一个 (sys, user, **kw) -> str 的回调。
    返回 (pairs, 说明)；pairs 是 [(块符号 or None, tag), ...]。
    模型自己写块标（树这个任务它知道自己在联想什么），代码只做**合法性校验**：
    块标不在允许的块里 -> 丢掉；没写块标 -> 留给调用方用分类器兜。
    关掉的块**不给模型**，它就不会往那想。
    """
    blocks = [b for b in ("①②③④⑤⑥") if not enabled_blocks or b in enabled_blocks]
    sys_prompt = TREE_SYS % {
        "blocks": "; ".join("%s=%s" % (b, BLOCK_DESC[b]) for b in blocks),
        "syms": " ".join(blocks),
        "target": target,
    }
    user = "Seeds: %s\n" % (
        ", ".join(seeds) if isinstance(seeds, (list, tuple)) else str(seeds))
    if must:
        user += ("\nMUST include these (write each as its own tag, same meaning, "
                 "same symbol):\n")
        for m in must:
            user += "- %s\n" % m
    if strict:
        user += ("\nSTRICT MODE: the seeds above already list everything. Turn them into tags "
                 "and add NOTHING new — no extra objects, clothing, background or style. "
                 "If something cannot be tagged, skip it.\n")
    user += "\nWrite up to %d tags, each with its category symbol." % target
    raw = complete(sys_prompt, user, n_predict=min(1600, 40 * target + 200), temp=temp)

    pairs, seen, bad = [], set(), 0
    for ln in _lines(raw):
        sym, tag = None, ln
        head = ln[:2]
        if head and head[0] in "①②③④⑤⑥":
            sym = head[0]
            tag = ln[1:].strip(" :：|,-")
        if not tag:
            continue
        k = tag.lower()
        if k in seen:
            continue
        if sym and sym not in blocks:      # 标了个我们没允许的块 -> 丢
            bad += 1
            continue
        seen.add(k)
        pairs.append((sym, tag))
        if len(pairs) >= target:
            break
    note = "块=%s 目标=%d 产出=%d%s" % ("".join(blocks), target, len(pairs),
                                     ("（越界 %d 个已丢）" % bad) if bad else "")
    return pairs, note


def standardize(complete, vague, vocab, temp=0.2):
    """把用户模糊的中文描述映射到标准词表。

    `vocab` 是 [(tag, 中文, 含义), ...]。
    返回 (标准tag列表, 说明)。一个都对不上时返回 ([], 说明)。
    """
    v = max(1, len(vocab))
    vocab_text = "\n".join("%s | %s | %s" % (t, cn, (mean or "")[:40])
                           for t, cn, mean in vocab[:200])
    sys_prompt = STYLE_SYS % {"vocab": vocab_text}
    user = "用户描述：%s" % (vague if isinstance(vague, str) else "；".join(vague))
    raw = complete(sys_prompt, user, n_predict=60, temp=temp)
    want = {str(t).lower(): t for t, _, _ in vocab}
    got = []
    for x in _lines(raw):
        k = x.lower().strip()
        if k in want and want[k] not in got:
            got.append(want[k])
    return got[:2], "词表 %d 条，命中 %d 个" % (v, len(got))


# ★ 2026-10-31 增量重算：「中文tag框」自带 中文（english） 就是状态。
#   带括号的行 = 用户没改 -> 直接复用英文（零成本）；
#   不带括号 = 用户新写/改了 -> 只翻这些行。
_PAIR = None


def resolve_edited(complete, text, enabled_blocks=None, temp=0.2):
    """把（可能被用户改过的）中文 tag 框解析成 [(块, 英文), ...]。

    返回 (pairs, 说明)。说明里会写复用几条、新译几条。
    """
    import re as _re
    blocks = [b for b in ("①②③④⑤⑥") if not enabled_blocks or b in enabled_blocks]
    pairs, todo = [], []
    for ln in str(text or "").split("\n"):
        ln = ln.strip()
        if not ln:
            continue
        sym, body = None, ln
        if ln[0] in "①②③④⑤⑥":
            sym, body = ln[0], ln[1:].strip(" :：|,-")
        m = _re.match(r"^(.*?)[（(]([^）)]*)[）)]\s*$", body)
        if m and m.group(2).strip() and _re.search(r"[A-Za-z]", m.group(2)):
            pairs.append((sym, m.group(2).strip()))     # 带英文 -> 复用
            continue
        if body:
            todo.append((sym, body))
    got = {}
    if todo:
        q = "\n".join("%d. %s" % (i + 1, z) for i, (_, z) in enumerate(todo))
        raw = complete("把下面每一行中文翻成动漫图像 tag 的英文，一行对一行、编号对齐，"
                       "只写英文，不要解释。", q,
                       n_predict=60 + 30 * len(todo), temp=temp)
        for ln in str(raw or "").split("\n"):
            m = _re.match(r"\s*(\d+)[.、)]\s*(.+)", ln)
            if m:
                k = int(m.group(1)) - 1
                if 0 <= k < len(todo):
                    got[k] = m.group(2).strip()
    for k, (sym, _zh) in enumerate(todo):
        if k in got and got[k]:
            pairs.append((sym, got[k]))
    note = "复用 %d 条、新译 %d 条" % (len(pairs) - len([1 for k in got if got[k]]),
                                     len([1 for k in got if got[k]]))
    return pairs, note
