# -*- coding: utf-8 -*-
"""① 角色块：按「开关 > 描述 > 角色库」补角色。

用法：
    import characters as C
    C.load()                                  # 懒加载 34,302 条
    C.find("粉色头发的原神荧（lumine）")       # -> ['lumine']
    C.build("lumine", "粉色头发的原神荧")      # -> ['lumine (genshin impact)', 'pink hair', ...]

覆盖规则（描述优先）：
    描述里出现的「颜色/长度/发型/瞳色」等词，会替换角色库里同类的项，
    例如库里有 blonde hair，描述写"粉色头发" -> 换成 pink hair。
"""
import json
import os
import re
import sys

PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "characters_moss.json")
_DATA = {"chars": None}

# 覆盖用的中文 -> 英文（只覆盖"外观"类，不含服装）
_HAIR_COLOR = {
    "粉发": "pink hair", "粉色头发": "pink hair", "粉红发": "pink hair",
    "金发": "blonde hair", "金色头发": "blonde hair", "银发": "silver hair",
    "白发": "white hair", "黑发": "black hair", "棕发": "brown hair",
    "褐发": "brown hair", "红发": "red hair", "橙发": "orange hair",
    "蓝发": "blue hair", "绿发": "green hair", "紫发": "purple hair",
    "灰发": "grey hair", "亚麻色头发": "ash blonde hair",
    "粉红色头发": "pink hair", "樱花粉头发": "pink hair",
}
_EYE_COLOR = {
    "红瞳": "red eyes", "红眼": "red eyes", "蓝瞳": "blue eyes", "蓝眼": "blue eyes",
    "绿瞳": "green eyes", "绿眼": "green eyes", "紫瞳": "purple eyes",
    "紫眼": "purple eyes", "金瞳": "yellow eyes", "黄瞳": "yellow eyes",
    "橙瞳": "orange eyes", "灰瞳": "grey eyes", "黑瞳": "black eyes",
    "粉瞳": "pink eyes", "异色瞳": "heterochromia",
}
_HAIR_LEN = {
    "长发": "long hair", "短发": "short hair", "及腰长发": "very long hair",
    "超长发": "very long hair", "中长发": "medium hair", "齐肩发": "shoulder-length hair",
}
_HAIR_STYLE = {
    "双马尾": "twintails", "马尾": "ponytail", "麻花辫": "braid", "双麻花辫": "twin braids",
    "呆毛": "ahoge", "丸子头": "hair bun", "齐刘海": "blunt bangs", "卷发": "curly hair",
    "直发": "straight hair", "短发波波头": "bob cut",
}
_KIND = [(k, v, "hair") for k, v in _HAIR_COLOR.items()] + \
        [(k, v, "eyes") for k, v in _EYE_COLOR.items()] + \
        [(k, v, "len") for k, v in _HAIR_LEN.items()] + \
        [(k, v, "style") for k, v in _HAIR_STYLE.items()]




_BASE = {"map": None}
_SQLITE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tag.sqlite")


def _base_index():
    if _BASE["map"] is not None:
        return _BASE["map"]
    chars = load()
    m = {}
    for key, rec in chars.items():
        base = re.sub(r"\s*\\([^)]*\\)\s*$", "", key).strip()
        base = re.sub(r"\s*\([^)]*\)\s*$", "", base).strip()
        if len(base) < 3:
            continue
        # 同名多作品：**优先"无后缀"的本体**（hatsune miku 胜过 hatsune miku (nt)），
        # 没有本体才退而取 tag 最多的。
        cur = m.get(base)
        if cur is None:
            m[base] = key
            continue
        cur_exact = (_norm(chars[cur]["name"]) == base)
        new_exact = (_norm(rec["name"]) == base)
        if new_exact and not cur_exact:
            m[base] = key
        elif new_exact == cur_exact and len(chars[cur]["tags"]) < len(rec["tags"]):
            m[base] = key
    _BASE["map"] = m
    return m


def _zh_to_en(zh):
    """中文角色名 -> 英文 tag（查 tag.sqlite 的 cn_name）。"""
    try:
        import sqlite3
        con = sqlite3.connect(_SQLITE)
        cur = con.cursor()
        cur.execute(
            "SELECT name FROM tags WHERE (cn_name LIKE ? OR name LIKE ?) "
            "AND post_count > 200 ORDER BY post_count DESC LIMIT 1",
            ("%" + zh + "%", "%" + zh + "%"))
        row = cur.fetchone()
        con.close()
        return row[0].replace("_", " ") if row else None
    except Exception:
        return None


def load():
    if _DATA["chars"] is not None:
        return _DATA["chars"]
    try:
        d = json.load(open(PATH, encoding="utf-8"))
        _DATA["chars"] = d.get("chars") or {}
    except Exception as e:
        print("[characters] 角色库加载失败: %s" % e)
        _DATA["chars"] = {}
    return _DATA["chars"]


def _norm(t):
    return re.sub(r"\s+", " ", str(t or "").strip().lower().replace("_", " "))




_ZH = {"map": None}


def _zh_index():
    """中文角色名 -> 英文 tag。来自 tag.sqlite 的 category=4（角色类）。"""
    if _ZH["map"] is not None:
        return _ZH["map"]
    m = {}
    try:
        import sqlite3
        con = sqlite3.connect(_SQLITE)
        cur = con.cursor()
        cur.execute(
            "SELECT name, cn_name, post_count FROM tags "
            "WHERE category = 4 AND cn_name IS NOT NULL AND post_count >= 500")
        for name, cn, pc in cur.fetchall():
            cn = str(cn)
            for sep in ("（", "(", "：", ":"):
                if sep in cn:
                    cn = cn.split(sep)[0]
                    break
            cn = cn.strip()
            if len(cn) < 1 or (len(cn) < 2 and pc < 3000):
                continue
            if cn not in m or pc > m[cn][1]:
                m[cn] = (str(name).replace("_", " "), pc)
        con.close()
    except Exception as e:
        print("[characters] 中文索引失败: %s" % e)
    _ZH["map"] = m
    print("[characters] 中文角色名 %d 条" % len(m))
    return m


_MASK_WORDS = ("赛璐璐", "赛璐珞", "赛璐璐风格")


def _mask(text):
    """把含角色名的普通词先挖掉（"赛璐璐"里有"璐璐"，会把 lulu 认出来）。"""
    t = str(text or "")
    for w in _MASK_WORDS:
        t = t.replace(w, "＿" * len(w))
    return t


def find(text):
    text = _mask(text)
    """在文本里找**确切**角色名（整词；中文名走 tag.sqlite 反查）。不做模糊猜测。"""
    chars = load()
    t = _norm(text)
    if not t or not chars:
        return []
    base = _base_index()
    hits = []

    # ① 英文基名（长->短）
    for b in sorted(base, key=len, reverse=True):
        if re.search(r"(?<![a-z0-9])" + re.escape(b) + r"(?![a-z0-9])", t):
            k = base[b]
            hits.append((k, chars[k]["name"]))
            if len(hits) >= 2:
                return hits

    # ② 中文名：滑动窗口**精确**匹配（"初音未来在唱歌" -> "初音未来"），不做模糊
    zmap = _zh_index()
    zh = re.sub(r"[^\u4e00-\u9fff]", "", str(text or ""))
    if zh and zmap:
        for L in range(min(len(zh), 12), 0, -1):   # 允许 1 字名（"荧"）
            for st in range(0, len(zh) - L + 1):
                cand = zh[st:st + L]
                # 单字名只在"整句就是这一个字"时才认（否则"夜"会从长句里被误命中）
                if len(cand) == 1 and len(zh) > 1:
                    continue
                if cand in zmap:
                    en = zmap[cand][0]
                    base = _base_index()
                    en_b = re.sub(r"\s*\([^)]*\)\s*$", "", _norm(en)).strip()
                    k = base.get(en_b) or (en_b if en_b in chars else None)
                    if k:
                        hits.append((k, chars[k]["name"]))
                    return hits
    return hits


def lookup_exact(name):
    """整名精确查（意图字段里给的名字用，允许 1 字）。"""
    chars = load()
    zmap = _zh_index()
    n = _mask(str(name or "").strip())
    if not n:
        return []
    zh = "".join(re.findall(r"[\u4e00-\u9fff]", n))
    # "原神荧" -> 从尾部取子串："荧" 命中即可（前缀常是作品名）
    # ★ 2026-11-15 误判："浴室里的少女" 尾巴"少女"命中了某个角色。
    #   只在**前缀是作品名**时才允许尾串匹配（原神荧/崩坏流萤…），否则必须整名匹配。
    _WORK = ("原神", "崩坏", "星穹铁道", "星铁", "明日方舟", "鸣潮", "蔚蓝档案",
             "碧蓝档案", "碧蓝航线", "少女前线", "Fate", "型月", "宝可梦", "东方",
             "初音", "世界计划", "赛马娘", "电锯人", "咒术回战", "鬼灭之刃")
    _hit_zh = None
    if zh in zmap:
        _hit_zh = zh
    else:
        for _L in range(min(len(zh), 6), 0, -1):
            _cand = zh[-_L:]
            if _cand in zmap:
                _prefix = zh[:-_L]
                if _prefix == "" or any(_prefix.startswith(w) for w in _WORK):
                    _hit_zh = _cand
                    break
    if _hit_zh:
        en = zmap[_hit_zh][0]
        _n = _norm(en)
        if "(" in _n:
            # ★ 中文名带作品标注（firefly (honkai: star rail)）时**只认全名**，
            #   绝不退回基名（否则会串成 firefly (stella sora) 这种别的角色）。
            if _n in chars:
                return [(_n, chars[_n]["name"])]
            return [(en, en)]
        base = _base_index()
        b = re.sub(r"\s*\([^)]*\)\s*$", "", _n).strip()
        k = base.get(b) or (b if b in chars else None)
        if k:
            return [(k, chars[k]["name"])]
        # ★ 2026-11-10：图鉴里没有这个角色（例：流萤/星穹铁道）——**用标准 tag 本身**，
        #   不要退回按基名乱配（会变成 firefly (stella sora) 这种别的角色）。
        return [(en, en)]
    return find(n)


def _kind_of(tag):
    low = _norm(tag)
    if re.search(r"\beyes?\b", low) or low.endswith(" eyes"):
        return "eyes"
    if re.search(r"\b(hair|bangs|braid|ponytail|twintails|ahoge|bob cut)\b", low):
        if re.search(r"\b(very long|long|short|medium|shoulder-length)\b", low):
            return "len"
        if re.search(r"\b(blonde|pink|silver|white|black|brown|red|orange|blue|green|purple|grey|ash)\b", low):
            return "hair"
        return "style"
    return "other"


def overrides(text):
    """从描述里提出外观覆盖项：{类别: 英文 tag}。"""
    out = {}
    s = str(text or "")
    for zh, en, kind in _KIND:
        if zh in s:
            out.setdefault(kind, en)
    return out


def build(key, text="", limit=12):
    """角色库补齐 + 描述覆盖 -> ① 角色块英文 tag 列表。"""
    chars = load()
    rec = chars.get(_norm(key))
    if not rec:
        return [str(key)] if key else []
    tags = list(rec["tags"])
    ov = overrides(text)
    if ov:
        kept = []
        for t in tags:
            k = _kind_of(t)
            if k in ov:
                # 同类被描述覆盖：丢掉库里的，稍后插入描述的
                if ov[k].lower() not in [x.lower() for x in kept]:
                    kept.append(ov[k])
                continue
            kept.append(t)
        tags = kept
    # 标记角色本体（anima 认 "名字 (作品)" 这种写法）
    # ★ 2026-11-10 用户实测：拼成 "elysia (honkai impact) (honkai (series))"
    #   会出现"括号套括号"，被垃圾过滤器当噪声删掉 -> 名字整条丢失。
    head = rec["name"]
    cp = rec.get("copyright") or ""
    if cp and "(" not in head and cp.lower() not in head.lower():
        head = "%s (%s)" % (head, cp)
    out = [head]
    for t in tags:
        if _norm(t) not in [_norm(x) for x in out]:
            out.append(t)
        if len(out) >= limit:
            break
    return out


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    for s in ("粉色头发的原神荧（lumine）", "lumine 站在山坡上", "银发红瞳的少女", "初音未来在唱歌"):
        hits = find(s)
        print("输入:", s)
        print("  命中:", hits)
        if hits:
            print("  ①内容:", build(hits[0][0], s))
