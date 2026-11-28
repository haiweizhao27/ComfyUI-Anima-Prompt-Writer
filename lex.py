# -*- coding: utf-8 -*-
"""词汇库检索器 —— 新流程的「优先从词汇库匹配」这一步。

设计原则（都是被审计逼出来的，不是想当然）：

1 **贪心最长匹配 + 占位**。
   审计实测：「荷叶边装饰」里的 `荷叶边`(frills) 会被短键 `荷叶`(lily pad) 抢注，
   一次检索就塞进 lotus leaf / lily pad 两个错标签。
   所以从左到右取**最长**的键，吃掉的字不再参与匹配。

2 **单字键只允许整词相等，不参与子串扫描**。
   库里有 375 个单字键（脚/心/花/角…），拿它们做子串会灾难性误命中。

3 **只回答「整词命中」，不猜**。
   整串命中，或由 2~3 个键**完整覆盖**整串 → 用库里的英文（拼接）。
   只要有一截没覆盖（如 `深乳沟` 的「深」）→ **整条交给模型**，绝不半猜。
   理由：danbooru 没有 `deep_cleavage` 这个 tag，硬拆会丢掉「深」这个修饰词；
   而模型的兜底翻译本来就是对的（anima 编码器是语言模型，`deep cleavage` 直接用）。

4 **中文键 -> 多个英文是正常的**（`水手服` 有 serafuku / aqua serafuku / sailor wear）。
   排序键：无括号优先 -> **频次高优先** -> 块归属不冲突优先 -> 英文短的优先。
   （频次排在块提示前面 —— 块提示是拆解阶段猜出来的，可能是错的，
     实测它曾把频次差 27 倍的错词顶上来；见 `_rank` 的说明。）
   `poster (object)` 这种带括号的排在 `poster` 后面。

⚠️ 已知局限（**故意不修**）：`维多利亚` 在机翻源里只对应 `pictoria`（频次 38），
   排序救不了这种情况。对策是把匹配结果**摊开给用户看**（核对框里写成
   `① 维多利亚时代 → pictoria`），由人枪毙 —— 而不是再加一堆启发式规则去猜。
   本项目已经栽过两次同类跟头：概率性的规则一旦自动生效，删掉的是合法内容。
"""
import json
import os
import re
import sqlite3
import sys
import threading
import time

_HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(_HERE, "lex_v2.json")
# ★ 2026-10-28 双词库：主库 lex_v2.json **只读不动**，模型译出来的词写进 lex_ext.json。
#   查询顺序：主库整串 -> 主库拆段 -> **拓展库整串** -> 主库近似（带 residual）-> 交模型。
EXT = os.environ.get("ANIMA_LEX_EXT") or os.path.join(_HERE, "lex_ext.json")
# ★ 第三本库：33 万 tag 的**标准库**（有就用，没有就跳过）。
#   作用：短中文直接对上 danbooru 的正规 tag（「手插兜」-> hand_in_pocket），
#   避免「left hand puts in the left pocket」这种句子式译法。
TAGDB = os.environ.get("ANIMA_TAGDB") or os.path.join(_HERE, "tag.sqlite")
_TDB = {"ok": None, "conn": {}}

_LOCK = threading.Lock()
_ST = {"loaded": False, "entries": [], "idx": {}, "maxlen": 2, "meta": {}}
_EXT = {"mtime": None, "data": {}}

_PUNCT = re.compile(r"^[\s　·、,，.。;；:：!！?？\"'“”‘’()（）\[\]【】<>《》\-—_/\\|]+"
                    r"|[\s　·、,，.。;；:：!！?？\"'“”‘’()（）\[\]【】<>《》\-—_/\\|]+$")
_PAREN = re.compile(r"\([^)]*\)")

# ⚠️ 块名带不带圈号 —— 本项目在这个"键格式不一致"上栽过**五次**。
#    库里存的是 `②衣着`（themes/Anima-Tools 的原始格式），
#    而节点侧 SYM["②"] 返回的是纯块名 `衣着`。
#    不做归一化比对，`水手服` 就会因为"块冲突"把频次 38 万的 serafuku
#    让给频次 17 的 sailor wear —— 而且**不报错**，只是悄悄选错。
# ⚠️ 六个圈号都要认：v2 加了 ⑥镜头，这里当时漏了它。
#    目前库里还没有 ⑥ 开头的块名（实测最大是 ⑤），所以是**潜伏**问题；
#    一旦建库开始给 ⑥ 标块，⑥ 的条目会被判成"块冲突"而降权 —— 又是不报错的那种错。
_BLK_SYM = re.compile(r"^\s*[①②③④⑤⑥]\s*")

# 近似命中的覆盖率阈值（见 lookup 第 3 档）。**这正是"置信度"那个旋钮**：
#   0.5 = 一半以上被库键覆盖就采用
#   ★ 2026-10-28 用户定调：**再降一档**（0.35）—— 8B 当主力，"宁可匹配多了让模型去删，
#     也少让模型自己编"。带 residual 的近似命中会把词库那半截当 hint 交给模型，
#     模型有锚点就不容易瞎编。
#   0.7 = 更严；1.0 = 等于关掉这一档
# 可以在 env 里临时改，不用动代码：$env:ANIMA_NEAR_COVER = "0.7"
NEAR_COVER = float(os.environ.get("ANIMA_NEAR_COVER", "0.35") or 0.35)

# 近似命中里**不许出现**的英文：单个颜色/明暗词。
# 它们覆盖率够、但信息几乎全丢（「红色主调」-> red 等于没写），这种宁可不命中、交模型翻。
_NEAR_TOO_THIN = {"red", "white", "black", "blue", "green", "yellow", "gold",
                  "silver", "pink", "purple", "brown", "grey", "gray",
                  "light", "dark", "bright", "color", "colour"}


def _blk(s):
    """块名归一化：`②衣着` 与 `衣着` 视为同一个块。"""
    return _BLK_SYM.sub("", str(s or "").strip())


def load(path=None):
    """加载库并建倒排索引。只做一次，线程安全。"""
    if _ST["loaded"]:
        return _ST
    with _LOCK:
        if _ST["loaded"]:
            return _ST
        p = path or DATA
        if not os.path.exists(p):
            _ST["meta"] = {"error": "找不到 %s" % p}
            _ST["loaded"] = True
            return _ST
        d = json.load(open(p, encoding="utf-8"))
        rows = d["entries"]
        idx = {}
        mx = 2
        for i, r in enumerate(rows):
            for z in r[1]:
                idx.setdefault(z, []).append(i)
                if len(z) > mx:
                    mx = len(z)
        _ST.update(entries=rows, idx=idx, maxlen=mx, meta=d.get("meta", {}),
                   loaded=True, path=p)
    return _ST


def stats():
    st = load()
    return {"entries": len(st["entries"]), "keys": len(st["idx"]),
            "maxlen": st["maxlen"], "meta": st["meta"]}


def clean(zh):
    return _PUNCT.sub("", str(zh or "")).strip()


def _rank(i, block=None):
    """消歧排序键：越小越优先。

    ⚠️ **频次必须排在块提示前面**。实测踩过：
        `微笑` 在 themes 里把 `smile`（频次 421 万）错标成了 `②衣着`，
        而拆解传的是 `①角色` -> 判成"块冲突" -> 降权，
        结果频次 15 万的 `^ ^` 把 `smile` 顶掉了，输出成 `^ ^`。
       **块提示只配当"同频次时的仲裁"，不配盖过 27 倍的频次差。**
       所以顺序是：括号惩罚 -> 频次 -> 块冲突 -> 英文长度。
    """
    r = _ST["entries"][i]
    en, _zh, blk, _cat, freq = r[0], r[1], r[2], r[3], r[4]
    paren = 1 if _PAREN.search(en) else 0
    # 块冲突：拆解阶段给的块和库里记的块**明确冲突**时降权；
    # 库里没记块（约 4.3 万条）不算冲突。
    # 两边都要**去掉圈号**再比（见文件顶部 _blk 的说明）。
    conflict = 1 if (block and blk and _blk(blk) != _blk(block)) else 0
    return (paren, -freq, conflict, len(en))


def best(zh, block=None):
    """单个中文键 -> 最佳条目下标；没有返回 None。"""
    st = load()
    ids = st["idx"].get(clean(zh))
    if not ids:
        return None
    return min(ids, key=lambda i: _rank(i, block))


# --------------------------------------------------------------------------- #
# 拓展词库（自学习）：lex_ext.json —— 主库 lex_v2.json **只读不动**
# --------------------------------------------------------------------------- #
# 用户 2026-10-28：「词库没有的交给模型翻译，然后把翻译后的词汇写进新的辅助词库…
#   相当于双词库，给其一个自学习的功能。」
_EXT = {"mtime": None, "data": {}}
_CJK = re.compile(r"[\u4e00-\u9fff]")

# ★ 2026-10-28 用户定调：**程度词由模型在翻译时自己加，但不入库**。
#   原因：程度词是组合爆炸源（微侧头 / 轻轻侧头 / 略侧头 / 侧头…），
#   而且它属于"措辞"不属于"概念"，学进去只会污染词库。
_DEGREE = ("微微", "轻轻", "略略", "稍稍", "略微", "稍显", "略显", "有点",
           "些许", "十分", "非常", "极其", "相当", "颇为", "隐约", "淡淡",
           "浅浅", "缓缓", "慢慢", "静静", "悄悄", "默默", "悠然", "极了",
           "得很", "非常地", "略显出", "一一")
_DEGREE_HEAD = ("微", "略", "稍", "轻")


# ★ 2026-10-29 用户定调："多语素长短语…直接让模型翻译，但多语素短语不入库"。
#   判据：中文 ≥8 字、且能看出 ≥2 个修饰成分（颜色/材质/版型/尺寸/款式）——
#   这种组合是无穷的，学进去只会把库撑爆，而且每次都可能不同。
_MODIFIER = ("白色", "黑色", "红色", "蓝色", "绿色", "紫色", "粉色", "灰色",
             "棕色", "金色", "银色", "深色", "浅色", "墨绿", "深紫", "浅灰",
             "貂绒", "蕾丝", "皮质", "麂皮", "雪纺", "棉", "丝", "网纱",
             "宽松", "高腰", "短款", "长款", "修身", "紧身", "超大", "拼接",
             "渐变", "透明", "露腰", "吊带", "高领", "圆领", "开衫", "连体")
MULTI_ZH_LEN = int(os.environ.get("ANIMA_MULTI_LEN", "8") or 8)


def has_multi_morpheme(zh):
    """是不是"多语素长短语"（≥8 字且 ≥2 个修饰成分）—— 这种不入库。"""
    t = str(zh or "").strip()
    if len(t) < MULTI_ZH_LEN:
        return False
    n = sum(1 for w in _MODIFIER if w in t)
    return n >= 2


# ★ 2026-10-31：**画风标准词表**（139 条，来自 画风.xlsx）。
#   用户对画风的描述往往不准（"很干净的厚涂感"），这里用中文名做包含匹配，
#   命中就直接给标准 tag —— 零模型调用；没命中再交给模型做映射。
_STYLE = {"data": None}


def _style_load():
    if _STYLE["data"] is not None:
        return _STYLE["data"]
    rows = []
    try:
        import json as _j
        p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "style_tags.json")
        for e in _j.load(open(p, encoding="utf-8"))["entries"]:
            rows.append((str(e.get("cn") or "").strip(),
                         str(e.get("tag") or "").strip()))
    except Exception:
        rows = []
    _STYLE["data"] = rows
    return rows


# ★ 2026-10-31：英文 -> 中文 反查（树模式要在节点里显示中文、输出英文）。
#   顺序：主词库 en->zh -> 33 万库 cn_name -> 放弃（返回 None）。
_EN_ZH = {"data": None}


def _en_zh_index():
    if _EN_ZH["data"] is not None:
        return _EN_ZH["data"]
    idx = {}
    try:
        for r in load().get("entries") or []:
            en = str(r[0] or "").strip().lower()
            zhs = r[1]
            if isinstance(zhs, str):
                zhs = [zhs]
            z = next((str(x).strip() for x in (zhs or []) if str(x).strip()), "")
            if en and z:
                idx.setdefault(en, z)
    except Exception:
        idx = {}
    _EN_ZH["data"] = idx
    return idx


def en_to_zh(en):
    """英文 tag -> 中文（查不到返回 None，不编）。"""
    e = str(en or "").strip()
    if not e:
        return None
    k = e.lower()
    idx = _en_zh_index()
    z = idx.get(k) or idx.get(k.replace(" ", "_"))
    # ★ V1.1.5：学习库里的词也能反查中文（存的是 zh->en，这里反过来用）
    if not z:
        try:
            for _zh, _v in (_ext_load() or {}).items():
                if str(_v.get("en", "")).strip().lower() == k:
                    z = _zh
                    break
        except Exception:
            pass
    if z:
        return z
    c = _tdb()
    if c is None:
        return None
    try:
        row = c.execute("select cn_name from tags where name = ?",
                        (k.replace(" ", "_"),)).fetchone()
        if row and row[0]:
            return str(row[0]).strip()
    except Exception:
        pass
    return None


def style_lookup(zh):
    """中文画风词 -> 标准 tag（包含匹配，取最长命中的中文名）。"""
    _raw = str(zh or "").replace(" ", "").strip()
    t = re.sub(r"(画风|风格|上色|质感|效果|绘画|画|琉璃|壁画)$", "", _raw)
    if len(t) < 2:
        # ★ 2026-11-07：「国画」剥掉"画"只剩"国" → 匹配不到。剥完太短就不剥。
        t = _raw
    if len(t) < 2:
        return None
    # ★ 2026-11-10：镜头/构图类词**不是画风**，别让"镜头"命中 lens flare
    if t in ("镜头", "视角", "景别", "构图", "机位", "特写", "俯视", "仰视",
             "远景", "中景", "近景", "半身", "全身", "大特写"):
        return None
    best = None
    for cn, tag in _style_load():
        # 中文名里常有"素描/草图"这种多写法，按 / 拆开逐个比
        for c in [x for x in re.split(r"[/／、,，]", cn.replace(" ", "")) if x]:
            if len(c) < 2 or not tag:
                continue
            if c == t:
                return tag                  # 完全同名，直接用
            # ★ 2026-11-03：彩铅 不能被 水溶彩铅 抢走 —— 以输入开头的候选优先，且取最短
            if c.startswith(t):
                if best is None or (not best[0].startswith(t)) or len(c) < len(best[0]):
                    best = (c, tag)
                continue
            if (c in t or t in c) and best is None:
                best = (c, tag)
    if best:
        return best[1]
    # ★ 2026-10-31：英文输入也走这条路（mosaic painting -> mosaic_art）
    raw = str(zh or "").strip().lower()
    if raw and not re.search(r"[\u4e00-\u9fff]", raw):
        words = [w for w in re.split(r"[\s_\-]+", raw) if len(w) >= 3]
        best_tag, best_score = None, 0
        for cn, tag in _style_load():
            tl = str(tag).lower()
            if not tl:
                continue
            if raw.replace(" ", "_") == tl:
                return tag
            # ★ 2026-11-10 用户报："美瞳"被匹配成 colored pencil、"镜头"被匹配成 lens flare。
            #   根因是这里只要求"首词命中"，单字 generic 词（colored / lens）就能带走画风。
            #   收紧：至少两个词，且命中数不少于一半。
            if len(words) < 2 or words[0] not in tl:
                continue
            _score = sum(1 for w in words if w in tl)
            _GENERIC = {"painting", "art", "style", "medium", "effect",
                        "picture", "image", "artwork", "drawing"}
            _rest_generic = all(w in tl or w in _GENERIC for w in words)
            # 至少两个词命中过半；或者首个实词命中、其余都是 painting/art 这类通用词
            if not (_score >= 2 and _score / float(len(words)) >= 0.5
                    or (_score >= 1 and _rest_generic)):
                continue
            if _score > best_score:
                best_tag, best_score = tag, _score
        if best_tag:
            return best_tag
    return None


def has_degree(zh):
    """这条中文里有没有程度词（有就不入库）。"""
    t = str(zh or "").strip()
    if not t:
        return False
    if any(w in t for w in _DEGREE):
        return True
    return t[0] in _DEGREE_HEAD and len(t) >= 2


def _ext_load():
    """读拓展库（按 mtime 热更新，改完不用重启 ComfyUI）。"""
    try:
        mt = os.path.getmtime(EXT) if os.path.exists(EXT) else 0
    except OSError:
        mt = 0
    if _EXT["mtime"] == mt:
        return _EXT["data"]
    data = {}
    if mt:
        try:
            d = json.load(open(EXT, encoding="utf-8"))
            for zh, v in (d.get("entries") or {}).items():
                if isinstance(v, dict) and v.get("en"):
                    data[clean(zh)] = v
                elif isinstance(v, str) and v:
                    data[clean(zh)] = {"en": v, "hits": 1}
        except Exception as e:
            print("[lex] 拓展库读取失败（忽略，按空库处理）: %s" % e)
    _EXT["mtime"] = mt
    _EXT["data"] = data
    return data


def _ext_usable(v):
    """这条学到的词**现在能不能用**（隔离机制）。

    用户 2026-10-28 的担心：模型偶尔会把「光脚」译成 light feet 那种错译，
    一旦入库就会一直命中、还被当成标准答案。所以：
      · conf 高（>=0.85，有词库锚点/多词/非薄弱词）-> 一次即可用
      · 否则要**两次一致**才转正（错译很难重复得一模一样）
      · 两次不一致（conflict）-> 一律不用，等审计
    """
    if v.get("conflict"):
        return False
    # ★ 2026-10-28 用户定调：**门槛 0.45**。
    #   temp（本轮临时入库）最高只给 0.44 -> 这一轮绝不参与出词；
    #   任务结束后用 33 万库检验，通过的才升到 0.45 以上。
    return float(v.get("conf", 0.0)) >= 0.45


def _tdb():
    """拿一个只读连接（按线程缓存；库不在就返回 None）。"""
    if _TDB["ok"] is False:
        return None
    if not os.path.exists(TAGDB):
        _TDB["ok"] = False
        return None
    _TDB["ok"] = True
    tid = threading.get_ident()
    c = _TDB["conn"].get(tid)
    if c is None:
        try:
            c = sqlite3.connect("file:%s?mode=ro" % TAGDB.replace("\\", "/"),
                                uri=True, check_same_thread=False)
        except Exception:
            _TDB["ok"] = False
            return None
        _TDB["conn"][tid] = c
    return c


def tagdb_lookup(zh, max_len=8, min_freq=20000):
    """短中文 -> danbooru 标准 tag（第三本库）。

    只处理 **≤max_len 字**的短词：长串会被"半截匹配"吞掉修饰（§64 的教训）。
    """
    c = _tdb()
    z = clean(zh)
    if c is None or not z or len(z) > max_len:
        return None
    # ① 中文名整串命中
    row = c.execute("select name, cn_name, post_count from tags where cn_name = ? "
                    "order by post_count desc limit 1", (z,)).fetchone()
    cond = (row[1] or "") if row else None
    # ② 包含关系（「手插兜」⊂「单手插兜」）：要求双向覆盖 ≥0.5
    if not row:
        zc = set(z)
        best = None
        for L in range(len(z), 1, -1):
            for i in range(0, len(z) - L + 1):
                seg = z[i:i + L]
                for r in c.execute(
                        "select name, cn_name, post_count from tags "
                        "where cn_name like ? and post_count >= ? "
                        "order by post_count desc limit 6",
                        ("%" + seg + "%", min_freq)).fetchall():
                    cc = set(r[1] or "")
                    if not cc:
                        continue
                    ov = len(zc & cc) / float(len(zc))
                    ov2 = len(zc & cc) / float(len(cc))
                    if ov >= 0.5 and ov2 >= 0.5:
                        if best is None or r[2] > best[2]:
                            best = r
            if best:
                break
        row = best
    if not row:
        return None
    return {"en": row[0].replace("_", " "), "zh_used": [row[1] or z],
            "how": "tagdb", "block": "", "freq": row[2]}



def verify_temp(limit=300):
    """**任务结束后**用 33 万 tag 库检验本轮 temp 条目，通过的转正。

    用户 2026-10-28 的流程：拆词 -> 主库匹配 -> 不中交模型 -> **临时**入拓展 ->
    任务结束再检验这批临时条目，置信度提到 0.45 以上才参与下一轮出词。
    """
    c = _tdb()
    d = _ext_load()
    temps = [(zh, v) for zh, v in d.items() if str(v.get("src")) in ("temp", "model")]
    if not temps:
        return 0, 0, 0
    ok = bad = 0
    for zh, v in temps[:limit]:
        en = str(v.get("en") or "").strip()
        verdict = "none"
        if c is not None and en:
            def _has(name):
                return c.execute("select 1 from tags where name = ? limit 1",
                                 (name.lower().replace(" ", "_"),)).fetchone() is not None
            if _has(en):
                verdict = "ok"
            else:
                toks = [t for t in en.split() if len(t) >= 3]
                if toks and _has(toks[-1]):
                    verdict = "weak"          # 组合短语，中心词是 tag
        if verdict == "ok":
            v.update({"src": "verified", "conf": 0.6})
            ok += 1
        elif verdict == "weak":
            v.update({"src": "verified-weak", "conf": 0.45})
            ok += 1
        else:
            v.update({"src": "temp-unverified", "conf": 0.44})
            bad += 1
    _ext_save(d)
    return ok, bad, len(temps)


def ext_lookup(zh, block=None):
    """拓展库整串命中（隔离中的条目**不参与**）。"""
    v = _ext_load().get(clean(zh))
    if not v or not _ext_usable(v):
        return None
    return {"en": v.get("en", ""), "zh_used": [clean(zh)], "how": "ext",
            "block": v.get("block", ""), "freq": v.get("hits", 1)}


def _ext_save(d):
    try:
        payload = {"meta": {"version": 1, "count": len(d),
                            "updated": int(time.time()),
                            "note": "自学习拓展词库：模型译出的词。主库 lex_v2.json 只读，"
                                    "本文件可随时删除/清理，删了不影响主库。"},
                   "entries": d}
        tmp = EXT + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=1, sort_keys=True)
        os.replace(tmp, EXT)
        _EXT["mtime"] = os.path.getmtime(EXT)
        _EXT["data"] = d
        return True
    except Exception as e:
        print("[lex] 拓展库写入失败（不影响本次结果）: %s" % e)
        return False


def learn(zh, en, block=None, kind="temp", src_kind=None):
    """把模型译出来的词写进拓展库（自学习）。

    **保守原则**：学错比不学更糟。
      · 英文必须纯英文（无汉字）、1~8 词、不含 `(` 或 `:`（那是作品/歧义 tag）
      · 中文至少 2 字；主库已经能整串命中的不学（没意义）
      · 同一条已存在则只 `hits+1`，**不覆盖**（避免后一次的坏译覆盖前一次的好译）
    """
    # 开关：测试/批量跑时设 ANIMA_LEX_LEARN=0，避免把测试词条写进真词库
    if os.environ.get("ANIMA_LEX_LEARN", "1") == "0":
        return False
    # ★ 含程度词的**不入库**（程度词由模型在翻译时自己加）
    if has_degree(zh):
        return False
    # ★ 多语素长短语**不入库**（组合无穷，学了也没复用价值）
    if has_multi_morpheme(zh):
        return False
    zh = clean(zh)
    en = str(en or "").strip()
    if len(zh) < 2 or not en:
        return False
    if _CJK.search(en) or "(" in en or ":" in en:
        return False
    w = en.split()
    if not (1 <= len(w) <= 8):
        return False
    # 主库能**整串命中**或**拆段完整覆盖**的都不学 —— 学它只会增加维护面。
    if best(zh) is not None:
        return False
    _segs = _full_cover(zh)
    if _segs and len(_segs) <= 3:
        return False
    d = _ext_load()
    if len(d) >= 50000:
        print("[lex] 拓展库已到 5 万条上限，停止自学习（建议清理）")
        return False
    if src_kind == "temp":
        _c = 0.44
    else:
        _c = None
    if zh in d:
        old_en = d[zh].get("en") or ""
        d[zh]["hits"] = int(d[zh].get("hits", 1)) + 1
        if old_en and old_en != en:
            # 两次译得不一样 -> 标冲突，**不启用**，等审计
            d[zh]["conflict"] = True
            d[zh]["alt"] = sorted(set((d[zh].get("alt") or []) + [old_en, en]))
        d[zh]["en"] = old_en or en
    else:
        d[zh] = {"en": en, "block": block or "", "src": kind, "hits": 1,
                 "conf": (_c if _c is not None else min(_conf(zh, en), 0.44)),
                 "ts": int(time.time())}
    return _ext_save(d)


# 近似命中里**不许出现**的英文（单色/明暗词）—— 审计里也算可疑
_THIN = {"light", "dark", "bright", "color", "colour", "red", "white",
         "black", "blue", "green", "yellow", "gold", "silver", "pink",
         "purple", "brown", "grey", "gray", "big", "small", "little"}


def _conf(zh, en):
    """给一条"学到的词"估个置信度（0~1，纯确定性，不调模型）。

    扣分项（都是实测见过的错法）：
      · 英文是**单个薄弱词**（light/dark/red…）—— 「光脚 -> light」这种
      · 中文 ≥2 字但英文只有 1 个词
      · 英文 ≤3 字符
      · 词库里有**子串锚点**，但学到的英文与锚点**一个词都不重合**（「光脚」锚到 foot，却给 light feet 还行，给 glow 就不行）
    """
    en_l = en.lower().strip()
    ws = en_l.split()
    c = 1.0
    if len(ws) == 1 and ws[0] in _THIN:
        c -= 0.5
    if len(ws) == 1 and len(zh) >= 2:
        c -= 0.2
    if len(en_l) <= 3:
        c -= 0.3
    # 子串锚点：找主库里能解释这串中文的键
    # 锚点：**所有长度**的子串都试（长句里常含短词，如「宽大的袖子」里的「袖子」）
    anchors = []
    for L in range(len(zh), 1, -1):
        for i in range(0, len(zh) - L + 1):
            seg = zh[i:i + L]
            if best(seg) is not None:
                anchors.append(seg)
    anchored = False
    if anchors:
        ref_ws = set()
        for a in anchors[:6]:
            ref_ws |= set((load()["entries"][best(a)][0] or "").lower().split())
        if ref_ws and (ref_ws & set(ws)):
            anchored = True              # 学到的英文与词库锚点**对得上** -> 有证据
        elif ref_ws:
            c -= 0.4                     # 有锚点却完全不重合 -> 更可疑
    if not anchored:
        # ★ 没有锚点（整串都查不到）-> 置信度上限 0.6，**必须两次一致才启用**。
        #   用户 2026-10-28 的反例：光脚 可能被译成 light feet（两个词，看着挺像），
        #   只看词数/薄弱词是抓不住的；没有证据就只能要第二次投票。
        c = min(c, 0.6)
    return round(max(0.0, min(1.0, c)), 2)


def lookup(zh, block=None):
    """查一个中文 tag。

    返回 dict：
      en      标准英文（空格写法）；未命中为 ""
      zh_used 实际命中的中文键（拆开覆盖时是若干键拼起来的）
      how     "exact" 整串命中 / "split" 多键完整覆盖 / "miss" 交给模型
      block   库里记的块归属（可能为 ""）
      freq    频次
    """
    st = load()
    s = clean(zh)
    if not s:
        return {"en": "", "zh_used": [], "how": "miss", "block": "", "freq": 0}

    # --- 1. 整串命中 ---
    i = best(s, block)
    if i is not None:
        r = st["entries"][i]
        return {"en": r[0], "zh_used": [s], "how": "exact",
                "block": r[2], "freq": r[4]}

    # --- 2. 多键完整覆盖（2~3 段）---
    segs = _full_cover(s)
    if segs and len(segs) <= 3:
        ens, ok = [], True
        for seg in segs:
            j = best(seg, block)
            if j is None:
                ok = False
                break
            e = st["entries"][j][0]
            # ⚠️ 某一段的英文**带括号**就放弃拼接。
            #    括号说明「那个词本身有歧义」（`slingshot (weapon)`、`poster (object)`），
            #    拼出来的复合词基本是错的：
            #    实测「弹弓比基尼」被拼成 `slingshot (weapon) bikini`，
            #    而 danbooru 的真标签是 `slingshot swimsuit`（库里有，键是「弹弓泳装」）。
            #    这种整条交模型译反而更准 —— 模型知道「弹弓比基尼」是一种泳装。
            if _PAREN.search(e):
                ok = False
                break
            if e.lower() not in [x.lower() for x in ens]:
                ens.append(e)
        if ok and ens:
            return {"en": " ".join(ens), "zh_used": segs, "how": "split",
                    "block": "", "freq": 0}

    # --- 2.5 拓展库（自学习）---
    #    顺序有意放在 near **之前**：学过的整条比"半截近似"更可信。
    _e = ext_lookup(s, block)
    if _e:
        return _e

    # --- 3. 近似命中（**置信度按用户要求下调过**）---
    # 用户 2026-10-16：「命中率降低了好多，把这匹配的置信度适当降低一些」。
    # 所以加这一档：只要**最长的那一段库键**覆盖了整条的一半以上（NEAR_COVER），
    # 就用它的英文，how="near" 并带上覆盖率 —— 注释里显示成 `[库近似 50%]`，看得见。
    # ★ 2026-10-28：不再"丢修饰" —— near 命中会带出 residual（没覆盖的那截），
    #    上层拿它去问模型（「墨绿色宽松飞行员夹克」-> emerald green loose pilot jacket；
    #    「青瓷香炉」-> celadon incense burner）。真正的兜底仍保留在这条分支里。
    #    原代价（已修）：没被覆盖的那截会丢掉（「青瓷香炉」只留「香炉」-> censer）。
    #    所以：① 阈值可调（NEAR_COVER / 环境变量 ANIMA_NEAR_COVER）
    #          ② 只在线上的"逐个 tag"路径生效，不改 scan()/离线统计
    #          ③ 带括号的英文不采用（那是歧义词，拼上必错 —— 见第 2 档的说明）
    seg, cover = _longest_key(s)
    if seg and cover >= NEAR_COVER:
        j = best(seg, block)
        if j is not None and not _PAREN.search(st["entries"][j][0]):
            r = st["entries"][j]
            # ⚠️ 单个颜色/明暗词别当近似命中（实测「红色主调」-> red、「白色纱帘」-> white、
            #    「倒映水面」-> water：覆盖率够了，但信息全丢了，这种英文等于没写）。
            if r[0].strip().lower() not in _NEAR_TOO_THIN:
                # ★ 2026-10-28 防丢：把"没被覆盖的那截"也报出去，
                #   上层据此决定"整条交模型"（而不是默默丢掉修饰词）。
                #   实测：「墨绿色宽松飞行员夹克敞着」near 只覆盖「飞行员夹克」（cover 0.5），
                #        墨绿色/宽松/敞着 全丢 -> bomber jacket, open coat。
                residual = s.replace(seg, "", 1).strip("的 ")
                return {"en": r[0], "zh_used": [seg], "how": "near",
                        "block": r[2], "freq": r[4], "cover": round(cover, 2),
                        "residual": residual}

    # --- 4. 交给模型，不猜 ---
    return {"en": "", "zh_used": [], "how": "miss", "block": "", "freq": 0}


def _longest_key(s):
    """在 s 里找**最长的一段库键**（单字键不算）。返回 (键, 覆盖率) 或 (None, 0)。"""
    st = load()
    idx, mx = st["idx"], st["maxlen"]
    n = len(s)
    for L in range(min(mx, n), 1, -1):
        for i in range(0, n - L + 1):
            k = s[i:i + L]
            if k in idx:
                return k, L / float(n)
    return None, 0.0


def _full_cover(s):
    """用库键把 s **完整**切成若干段（贪心最长）。切不干净返回 None。"""
    st = load()
    idx, mx = st["idx"], st["maxlen"]
    n, i, out = len(s), 0, []
    while i < n:
        pick = None
        for L in range(min(mx, n - i), 0, -1):
            k = s[i:i + L]
            if k in idx and (L >= 2 or len(s) == 1):
                pick = (k, L)
                break
        if not pick:
            return None            # 有一截覆盖不了 -> 整条交模型
        out.append(pick[0])
        i += pick[1]
    return out if out else None


def scan(text):
    """在一段文本里扫出所有库命中（贪心最长 + 占位）。

    返回 (hits, unmatched)：hits 是 [(位置, 键, 条目下标)]，
    unmatched 是没被任何键覆盖的连续片段（这些才是该交给模型的部分）。
    ⚠️ 这个方法用于**离线分析与曝光率统计**；在线流程走 lookup()（逐个原子 tag）。
    """
    st = load()
    idx, mx, rows = st["idx"], st["maxlen"], st["entries"]
    n = len(text)
    taken = [False] * n
    hits = []
    i = 0
    while i < n:
        pick = None
        for L in range(min(mx, n - i), 1, -1):     # 单字键不参与子串扫描
            k = text[i:i + L]
            if k in idx:
                pick = (k, L)
                break
        if pick:
            k, L = pick
            hits.append((i, k, min(idx[k], key=lambda j: _rank(j))))
            for j in range(i, i + L):
                taken[j] = True
            i += L
        else:
            i += 1
    unmatched, start = [], None
    for i in range(n + 1):
        free = (i < n) and not taken[i]
        if free and start is None:
            start = i
        elif not free and start is not None:
            seg = text[start:i]
            if seg.strip():
                unmatched.append(seg)
            start = None
    return hits, unmatched


# --------------------------------------------------------------------------- #
# 自检：固定输入验判定逻辑（不许拿真模型碰运气）
# --------------------------------------------------------------------------- #
def _selftest():
    sys.stdout.reconfigure(encoding="utf-8")
    st = load()
    print("库: %d 条 / %d 键 / 最长键 %d 字\n"
          % (len(st["entries"]), len(st["idx"]), st["maxlen"]))

    # 固定输入 -> 期望。期望值由审计报告人工核对得出。
    cases = [
        # (tag, block, 期望的 en, 期望的 how)
        ("狐耳", "①角色", "fox ears", "exact"),
        ("湿发", "①角色", "wet hair", "exact"),
        ("水手服", "②衣着", "serafuku", "exact"),        # 消歧：三条里取频次最高
        ("教室", "④环境", "classroom", "exact"),
        ("蔚蓝档案", "", "blue archive", "exact"),
        ("赛璐珞上色", "⑤画风", "anime coloring", "exact"),
        ("深乳沟", "②衣着", "", "miss"),                # 「深」覆盖不了 -> 交模型
        ("光脚", "③动作", "", "miss"),                  # 库里只有「赤脚」
        # 复合词若能被库键**完整覆盖**，就拼出来 —— 这条是自检时发现的：
        # 我原本期望它 miss，实测 `破旧的`->dilapidated + `泰迪熊`->teddy bear
        # 完整覆盖，拼出来是对的（anima 编码器是语言模型，直接用）。
        ("破旧的泰迪熊", "", "dilapidated teddy bear", "split"),
        ("猫耳发饰", "①角色", "", None),                # 期望见下方动态判定
    ]
    ok = bad = 0
    for tag, blk, want_en, want_how in cases:
        r = lookup(tag, blk)
        if want_how is None:
            print("  %-12s -> %-26s how=%s   (仅观察)" % (tag, r["en"], r["how"]))
            continue
        good = (r["en"] == want_en) and (r["how"] == want_how)
        ok, bad = (ok + 1, bad) if good else (ok, bad + 1)
        print("  %-12s -> %-26s how=%-6s %s"
              % (tag, r["en"], r["how"], "✓" if good else
                 "**期望 %s / %s**" % (want_en, want_how)))

    print("\n--- 贪心最长匹配：必须由 `荷叶边` 吃掉，`荷叶` 不能单独命中 ---")
    hits, un = scan("一位穿着带有荷叶边装饰的浅蓝色水手服")
    for pos, k, i in hits:
        print("    pos=%-3d %-8s -> %s" % (pos, k, st["entries"][i][0]))
    print("    未覆盖片段:", un)
    ens = [st["entries"][i][0] for _p, _k, i in hits]
    good = ("frills" in ens) and ("lily pad" not in ens) and ("lotus leaf" not in ens)
    print("    荷叶边命中且没有被荷叶抢注:", "✓" if good else "**失败**")
    ok, bad = (ok + 1, bad) if good else (ok, bad + 1)

    print("\n--- 单字键不做子串 ---")
    hits2, _ = scan("她心花怒放地站在花丛里")
    ens2 = [st["entries"][i][0] for _p, _k, i in hits2]
    print("    命中:", ens2)
    good = all(len(k) >= 2 for _p, k, _i in hits2)
    print("    全部键长 >=2:", "✓" if good else "**失败**")
    ok, bad = (ok + 1, bad) if good else (ok, bad + 1)

    print("\n  自检: %d 通过 / %d 失败" % (ok, bad))
    return bad == 0


if __name__ == "__main__":
    sys.exit(0 if _selftest() else 1)


def atoms(zh):
    """把一个中文 tag 切成词库里的原子词。

    ★ 2026-11-15 用户报：「粉色调布料衶盱」这种自造复合词跟词库对不上。
    规则：库里有这个词 -> 原样保留；没有 -> 贪心最长切分，
    并把 1 字的碎段并回前一段（「粉色」+「调」->「粉色调」）。
    切不出 ≥2 段就原样交模型。
    """
    t = clean(zh)
    if not t:
        return []
    try:
        st = load()
        idx, mx = st.get("idx", {}), st.get("maxlen", 8)
        if t in idx:
            return [t]
    except Exception:
        return [t]

    n, i, raw_parts = len(t), 0, []
    while i < n:
        pick = None
        for L in range(min(mx, n - i), 1, -1):
            k = t[i:i + L]
            if k in idx:
                pick = (k, L)
                break
        if pick:
            raw_parts.append(pick[0])
            i += pick[1]
        else:
            raw_parts.append(t[i])          # 字典外的字，先当碎段
            i += 1

    # 合并 1 字碎段：并到前一段（没有前一段就并到后一段）
    merged = []
    for p in raw_parts:
        if len(p) == 1 and merged:
            merged[-1] += p
        elif len(p) == 1 and not merged:
            merged.append(p)
        elif merged and len(merged[-1]) == 1:
            merged[-1] += p
        else:
            merged.append(p)

    if len(merged) >= 2 and all(len(x) >= 2 for x in merged):
        return merged
    return [t]


_BLK_SYM_MAP = {"角色": "①", "衣着": "②", "动作": "③",
            "环境": "④", "画风": "⑤", "镜头": "⑥"}


def ext_block_index():
    """学习库里的 en -> 块标（①~⑥），供纯程序分块使用。"""
    idx = {}
    try:
        for _zh, v in (_ext_load() or {}).items():
            en = str(v.get("en") or "").strip().lower()
            blk = str(v.get("block") or "").strip()
            sym = _BLK_SYM_MAP.get(blk) or (blk[:1] if blk[:1] in "①②③④⑤⑥" else "")
            if en and sym:
                idx.setdefault(en, sym)
    except Exception:
        pass
    return idx


# ★ V1.1.5：强制别名（优先于主库）——主库把“动漫风格”译成了 animification，导致不像二次元
_FORCE_ALIAS = {
    "动漫风格": "anime style",
    "动漫风": "anime style",
    "二次元": "anime style",
    "日系动漫": "anime style",
    "厚涂": "impasto",
    "厚涂风": "impasto",
    # ★ 化等于动画化的噪声词，统一归到 anime style
    "animification": "anime style",
    "动画化": "anime style",
    "动画化风格": "anime style",
}


def force_alias(zh):
    """强制别名：命中就直接用它，不走主库。"""
    return _FORCE_ALIAS.get(clean(zh) if "clean" in globals() else str(zh or "").strip())

