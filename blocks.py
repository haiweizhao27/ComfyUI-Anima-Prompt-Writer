# -*- coding: utf-8 -*-
"""六块分类（2026-11-01 从 nodes_v2.py 拆出第一片）。

职责边界：
  · 只做"中文/英文 tag -> ①②③④⑤⑥"这一件事
  · 关键词表在 tables.py；这里只放判定逻辑
  · 不做翻译、不碰词库写操作
"""
import re

import lex
from tables import (_BLK_6, _BLK_KW, _CAMERA_KW, _EN_EXTRA, _EN_ORDER, _IDENTITY_JOB)

TAG = "[AnimaPromptWriter]"

_ZH_BLK = {"idx": None}


BL = ["角色", "衣着", "动作", "环境", "画风", "镜头"]
# ⑥镜头 是**选择**，不是拆分 —— 描述里本来就不会写景别/视角，
# 但成品提示词必须有（用户自己的 ANIMA3 模板也是分 ⑥镜头 的）。
# `full body` / `close up` / `from below` 这些在词库里都是高频词，命中率很高。


SYM = {"①": "角色", "②": "衣着", "③": "动作", "④": "环境", "⑤": "画风",
       "⑥": "镜头"}


BLOCKS = "①②③④⑤⑥"

# 拆解出少于这个数就自动重跑一次（拆解有随机性，实测同一条描述能差 2.5 倍）。
# 见 write() 阶段① 里的说明。想关掉就设成 0。


def _zh_block_index():
    """从 lex_v2 建 中文 -> 块符号 索引（一次构建，之后 O(1)）。"""
    if _ZH_BLK["idx"] is not None:
        return _ZH_BLK["idx"]
    idx = {}
    try:
        for r in (lex.load().get("entries") or []):
            blk = r[2] or ""
            m = re.match(r"^([①②③④⑤⑥])", str(blk))
            if not m:
                continue
            zhs = r[1]
            if isinstance(zhs, str):
                zhs = [zhs]
            for z in (zhs or []):
                z = str(z).strip()
                if z:
                    idx.setdefault(z, m.group(1))
    except Exception as e:
        print("%s 建 中文->块 索引失败（退回关键词表）: %s" % (TAG, e))
    _ZH_BLK["idx"] = idx
    return idx


# ★ 2026-10-31 用户实测：lineart 没生效，被颜色 tag 稀释了。
#   画风里有些是**全局色彩约束**（线稿/单色/素描），它们必须**排在最前**，
#   并且补上配套的 mono 词，否则编码器会去追具体的颜色。


def classify_zh(zh):
    """中文标签 -> 块符号。顺序：词库块标 -> 关键词表 -> 兜底。"""
    t = str(zh or "").strip()
    if not t:
        return "④"
    # 镜头优先（`全身特写` 别被"全身"判成角色）
    if any(k in t for k in _BLK_6):
        return "⑥"
    # ★ 先人工表（小但准），再词库（大但有噪声）—— 与英文分类同一个教训
    for s, kws in _BLK_KW:
        if any(k in t for k in kws):
            return s
    sym = _zh_block_index().get(t)
    if sym:
        return sym
    # ★ 2026-10-29：兜底改**④**。实测光秃秃的名词（泡面/硬币/包装袋/目光/闷响）
    #   大多是道具或环境元素，落 ① 角色是错的（原来是①，全靠后面 _BLK_6 兜）。
    return "④"

