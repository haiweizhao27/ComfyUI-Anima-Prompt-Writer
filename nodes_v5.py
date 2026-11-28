# -*- coding: utf-8 -*-
"""V5 外壳 v2：不再把六框有值的请求交回旧节点。

原因：跑过一轮后六框必然有值，旧逻辑每次都会退回旧节点，
导致 V5 的清洗/折叠/画风归位全部失效（用户实测 3 分钟 + 一堆 finished/2-step）。

新规则：
· V5 永远自己跑；
· 六框（若用户填了/上一轮留下的）只作为「该块的覆盖值」参与装配；
· 六框为空则完全由 V5 决定。
"""
from __future__ import annotations

import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
for p in (HERE, os.path.join(HERE, "v5")):
    if p not in sys.path:
        sys.path.insert(0, p)

import nodes_old as OLD          # noqa: E402
import lex                       # noqa: E402
from v5 import core              # noqa: E402
from v5 import adapter           # noqa: E402


BOXES = ("①角色", "②衣着", "③动作", "④环境", "⑤画风", "⑥镜头")


class AnimaPromptWriter(OLD.AnimaPromptWriter):
    """同名类；输入/返回/分类全部继承旧节点，只覆盖 write()。"""

    def _empty(self, msg):
        return {"ui": {"text": ["", "", "", "", "", "", ""],
                       "tags": [""], "cn": [msg]},
                "result": ("",)}

    def _boxes_to_blocks(self, boxes):
        """六框文本 -> {块: [英文 tag]}（框里是中文或"中文（english）"）。"""
        out = {}
        for name, txt in zip(BOXES, boxes):
            tags = []
            for _sym, zh, en0 in core._split_tag_string(txt or ""):
                if not zh and not en0:
                    continue
                en = en0
                if not en:
                    en = core._lookup_en(zh)
                en = core.clean_tag(en or zh)
                if en and en.lower() not in [x.lower() for x in tags]:
                    tags.append(en)
            out[name] = tags
        return out

    def write(self, 描述, 模式, 阶段=None, 思考=None,
              模型=OLD.AUTO_MODEL, 生成角色=True, 生成衣着=True, 生成动作=True,
              生成环境=True, 生成画风=True, 生成镜头=True,
              拆解来源="原话+拓展(默认)", 流程="自动（一步到底）",
              外接图片=None, 外接模型=None, 外接文本="", 外接tag="",
              输出来源="中文tag框（逐标签，默认）",
              框1角色="", 框2衣着="", 框3动作="", 框4环境="", 框5画风="",
              框6镜头="", 整体框="", 中文tag框="", 拓展框="", 中文注释="",
              输出语言="英文", 画风强度="自动", unique_id=None, **_ignored):

        text = str(描述 or "").strip()
        if 外接文本 and str(外接文本).strip():
            text = (text + "\n" + str(外接文本).strip()).strip()
        if 外接tag and str(外接tag).strip():
            text = (text + "\n" + str(外接tag).strip()).strip()

        clip = adapter.load_clip_if_needed(模型, 外接模型)
        llm = adapter.make_llm(模型, "自动", clip)
        vl = adapter.make_vl(clip) if 外接图片 is not None else None

        try:
            r = core.run(text=text, mode=模式, lang=输出语言,
                         image=外接图片, vl=vl, llm=llm)
        except Exception as e:
            return self._empty("V5 执行失败：%s" % e)

        blocks = r["blocks"]

        # 六框覆盖（用户改过的块优先；空框不影响结果）
        box_blocks = self._boxes_to_blocks(
            (框1角色, 框2衣着, 框3动作, 框4环境, 框5画风, 框6镜头))
        overridden = [b for b in BOXES if box_blocks.get(b)]
        for b in overridden:
            blocks[b] = box_blocks[b]
        if overridden:
            print("%s V5：六框覆盖 %s" % (OLD.TAG, "、".join(x[1:] for x in overridden)))

        # 开关
        for name, flag in zip(BOXES, (生成角色, 生成衣着, 生成动作,
                                     生成环境, 生成画风, 生成镜头)):
            if not flag:
                blocks[name] = []

        blocks = core.filter_blocks(blocks)
        sentence = r["sentence"] if r["mode"] != "原文" else ""
        if str(输出语言).startswith("中文"):
            out = core.compose_cn(blocks, None, core.make_cn_sentences(blocks, llm))
        else:
            out = core.compose_en(blocks, sentence)

        box6 = ["、".join((lex.en_to_zh(x) or x) for x in blocks.get(b, [])) for b in BOXES]
        note = "V5 · %s · 输入=%s/%s%s" % (
            r["mode"], r["input"]["lang"], r["input"]["kind"],
            "（六框覆盖）" if overridden else "")
        print("%s V5 输出：%s" % (OLD.TAG, note))
        return {"ui": {"text": box6 + [out], "tags": [core.tagbox(blocks)], "cn": [note]},
                "result": (out,)}
