# -*- coding: utf-8 -*-
"""MiniMax H3 视频提示词节点（用本机通用模型 + 你的 h3 skill 当预设）。

======================================================================
为什么必须"分步写"，而不是一次成文（实测）
======================================================================
拿本机 8B 按官方口径跑过一次（skill + base-en.txt 全喂、thinking 开）：
  · **结构**：三个字段齐、顺序对、`[Shot 1]` + `00:05.000` 时间记法都会写 ✓
  · **分量**：15 秒只写出 **1 个镜头**、213 token —— 自己就收尾了（不是被截断）
所以这里把任务拆开：先出镜头表 -> 逐个镜头写 -> 再写声音与配乐 -> 组装。
每一步都很短，模型不会"觉得自己写完了"；结构由代码拼，不指望模型记。

预设 = 你的 skill 文本（SKILL.md + base-en.txt / ref-en.txt），
与 `~/.dsh/skills/h3-prompt-writing/` 逐字节相同；可用 `presets_dir.txt` 指向 skill 目录实时同步。

⚠️ 这一档要**通用对话模型**（本机 8B 就行）。别选 PE 权重 —— 那是图像提示词专用的，
chat 模板和输出契约都不一样。
"""
import os
import re
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

try:
    from . import nodes as A
except ImportError:
    import nodes as A

TAG = "[H3PromptWriter]"

MODES = ["T2VA（纯文生视频）", "I2VA（给定首帧）", "FL2VA（首尾帧）",
         "L2VA（只给尾帧）", "Ref2VA（参考图/视频/音频）"]
BASE_FIELDS = ("integrated_multimodal_description", "overall_soundscape",
               "non_diegetic_music")
REF_FIELDS = ("subject_definitions", "summary", "retention_analysis",
              "detailed_description", "overall_soundscape", "non_diegetic_music")


def preset_dirs():
    dirs = []
    env = os.environ.get("H3_PRESET_DIR", "")
    if env:
        dirs.append(env.strip())
    try:
        p = os.path.join(_HERE, "presets_dir.txt")
        if os.path.exists(p):
            for ln in re.split(r"[;\r\n]+", open(p, encoding="utf-8-sig").read()):
                ln = ln.strip().strip('"')
                if ln and not ln.startswith("#"):
                    dirs.append(ln)
    except Exception as e:
        print("%s 读 presets_dir.txt 失败: %s" % (TAG, e))
    return [d for d in dirs if os.path.isdir(d)]


def load_preset(mode):
    """返回 (系统提示, 来源说明)。Ref2VA 用 ref-en，其余用 base-en。"""
    ref = mode.startswith("Ref2VA")
    names = [("h3_ref_en.txt" if ref else "h3_base_en.txt"), "h3_skill.md"]
    skill_names = [
        (os.path.join("h3-prompt-writing", "references",
                      "ref-en.txt" if ref else "base-en.txt"), True),
        (os.path.join("h3-prompt-writing", "SKILL.md"), True),
    ]
    for d in preset_dirs():
        for rel, _ in skill_names:
            p = os.path.join(d, rel)
            if os.path.exists(p):
                parts = [open(os.path.join(d, r), encoding="utf-8", errors="replace").read()
                         for r, _ in skill_names if os.path.exists(os.path.join(d, r))]
                return "\n\n".join(parts), p
    got = []
    for n in names:
        p = os.path.join(_HERE, "presets", n)
        if os.path.exists(p):
            got.append((p, open(p, encoding="utf-8", errors="replace").read()))
    if not got:
        return "", "（找不到预设）"
    return "\n\n".join(t for _p, t in got), got[0][0]


def _dur(text, default=15):
    m = re.search(r"(\d+(?:\.\d+)?)\s*(?:秒|s\b|sec)", str(text), re.I)
    return m.group(1) if m else str(default)


# 模型自己写的时间码（`At 00:04.000,`）—— 一律剥掉，由代码按规格统一加。
# 实测：8B 会自己编时间，编出过 `At 09:00.000`（15 秒的视频里出现 9 分钟）。
_TIME_RE = re.compile(r"\bAt\s+\d{1,2}:\d{2}\.\d{3}\s*[,，]?\s*")
# 模型自己在正文开头写的镜头号：`[Shot 1]` / `Shot 1:` / `[Shot 1] -`
_SHOT_RE = re.compile(r"^\s*\[?\s*Shot\s*\d+\s*\]?\s*[:：\-–—]?\s*", re.I)
# 中英混杂检查：**只提示，不重试**（用户 2026-10-08 裁定）。
# H3 的文本编码器是 Qwen3-VL，吃多语言，混一个汉字不是失败（实测漏过 `water洼`）；
# 但规格希望正文用英文，所以照样报出来 —— 风格类规则降级成提示（踩坑 §24）。
_CJK = re.compile(r"[\u4e00-\u9fff]")


# Shot 1 里**散文式**的时间引用（实测：`and the camera holds a static shot at 0.00 seconds`）。
# 规格禁的是"给第一镜加时间码"，这种读起来像时间码的散文也一并清掉（用户 2026-10-08）。
_PROSE_T = re.compile(r"(?i)\s*(?:,|，)?\s*(?:and\s+)?(?:the\s+camera\s+)?"
                      r"at\s+(?:00:00\.000|0(?:\.0+)?)\s*(?:seconds?|s)\b\s*,?")


def strip_lead_time(text):
    """清掉第一镜正文里"在 0.00 秒"这类散文式时间引用，并收拾多出来的空格/逗号。"""
    t = _PROSE_T.sub(" ", str(text or ""))
    t = re.sub(r"\s{2,}", " ", t)
    t = re.sub(r"\s+([,.])", r"\1", t)
    return t.strip()


def _mmss(sec):
    """5.0 -> 00:05.000（规格要求两位小数、冒号格式）。"""
    sec = max(0.0, float(sec))
    m, s = divmod(sec, 60)
    return "%02d:%06.3f" % (int(m), s)


def _fmt2(dur):
    return "%.2f" % float(dur)


def mode_head(mode, dur, n_shots):
    """规格里那句「参考图对齐」指令 —— **由代码写死**，不让模型自由发挥。

    为什么必须写死：base-en 2.1 给了四种固定句式，而 8B 拿到整份 guide（四种模式都在里面）
    会**串味** —— 实测它在 T2VA 里也冒出 `The reference image appears fully at 0.00 seconds`，
    可 T2VA 根本不该有这句。T2VA 返回空串。
    """
    n = max(1, int(n_shots))
    d = _fmt2(dur)
    if str(mode).startswith("I2VA"):
        return ("For the target video, at 0.00 seconds into the target video, "
                "<Picture 1> (from [Shot 1]) is fully referenced.")
    if str(mode).startswith("FL2VA"):
        return ("How the reference pictures align with the target video — Picture 1 "
                "(from Shot 1) aligns with the 0.00-second mark of the target video; "
                "Picture 2 (from Shot %d) aligns with the %s-second mark of the target video."
                % (n, d))
    if str(mode).startswith("L2VA"):
        return ("How the reference pictures align with the target video — <Picture 1> "
                "(from [Shot %d]) aligns with the %s-second mark of the target video." % (n, d))
    return ""


# T2VA 里**不许**出现"参考图/参考内容对齐"这类句子（那是 I2VA/FL2VA/L2VA 的）
_REF_RE = re.compile(r"(?i)(reference image|reference picture|reference content|"
                     r"<Picture|Picture \d|fully referenced|aligns with the)")


def strip_ref_mentions(text):
    out = []
    for s in re.split(r"(?<=[.!?])\s+", str(text or "")):
        if s.strip() and not _REF_RE.search(s):
            out.append(s.strip())
    return " ".join(out).strip()


class H3PromptWriter:
    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "输入": ("STRING", {"multiline": True, "default": "",
                                    "tooltip": "你的视频想法（中文可以）。\n"
                                               "时长老实写「15 秒」这样，节点会用它对齐时间码。"}),
                "模式": (MODES, {
                    "default": MODES[0],
                    "tooltip": "H3 的五种输入模式。**这一档必须自己选** ——\n"
                               "节点看不到你后面要喂给 H3 的图/视频，猜不出来。\n"
                               "选 Ref2VA 会改用六段式（subject_definitions / summary /\n"
                               "retention_analysis / detailed_description / soundscape / music）。"}),
                "模型": (A.model_choices() or ["（没有任何 .gguf）"], {
                    "default": (A.model_choices() or ["（没有任何 .gguf）"])[0],
                    "tooltip": "用通用对话模型（本机 8B）。**别选 PE 权重** —— "
                               "那是图像提示词专用的，chat 模板和输出契约都不同。"}),
                "显存策略": (["自动", "全GPU", "纯CPU"], {"default": "自动"}),
            },
            "optional": {
                "输出": ("STRING", {"multiline": True, "default": "",
                                    "tooltip": "组装好的 H3 提示词：固定字段名 + 顺序 + 时间码。只读性质。"}),
                "中文注释": ("STRING", {"multiline": True, "default": "",
                                      "tooltip": "每一步做了什么、镜头表、校验结果。只读。"}),
            },
        }

    RETURN_TYPES = ("STRING",)
    RETURN_NAMES = ("H3提示词",)
    FUNCTION = "write"
    CATEGORY = "MiniMax H3"
    DESCRIPTION = ("MiniMax H3 视频提示词。逐镜头分步生成再组装（实测一次成文只会写出 1 个镜头）。\n"
                   "预设 = 你的 h3-prompt-writing skill。")

    @classmethod
    def IS_CHANGED(cls, **kw):
        return float("nan")

    # ------------------------------------------------------------------ #
    def write(self, 输入, 模式, 模型, 显存策略="自动", 输出="", 中文注释=""):
        idea = str(输入 or "").strip()
        if not idea:
            return self._ret("", "「输入」是空的。")
        sys_p, src = load_preset(模式)
        if not sys_p:
            return self._ret("", "找不到 H3 预设（%s / %s）。" % ("ref-en.txt" if 模式.startswith("Ref2VA") else "base-en.txt", "SKILL.md"))

        exe, model = A.find_llama(), A.resolve_model(模型)
        if not exe or not model:
            return self._ret("", "找不到 llama-server.exe 或 gguf 模型。")
        ngl, ctx, note = A._vram_plan(显存策略)
        dur = _dur(idea)
        ref = 模式.startswith("Ref2VA")
        log = ["模式=%s  时长=%s 秒  模型=%s  ctx=%d" % (模式, dur, os.path.basename(model), ctx),
               "预设=%s（%d 字）" % (os.path.basename(src), len(sys_p)),
               "镜头/段落：%s" % ("六段式" if ref else "三段式")]

        def ask(srv, user, n=900, temp=0.4):
            return srv.complete(sys_p, user, n_predict=n, temp=temp)

        shots = []
        try:
            with A._Server(exe, model, ngl=ngl, ctx=ctx) as srv:
                # --- 1 镜头表（Ref2VA 则先出段落规划） ---
                # 实测：不写"至少几个镜头"，15 秒只会给你 1 个（模型自己就收尾了）。
                # 而 FL2VA/L2VA 反过来 —— 规格要单镜头（首尾帧之间连续插值）。
                need = self._need_shots(dur, 模式)
                shot_rule = ("**就用 1 个镜头**（首尾帧之间要连续插值，不要切）"
                             if need == 1 else "**至少 %d 个镜头**（每 3~5 秒一个切点）" % need)
                plan_q = ("%s\n\n[时长] %s 秒。\n"
                          "第一步：**只输出一张分镜表**，每行 `[Shot N] 起-止秒 | 一句话内容`。\n"
                          "%s，时间从 0 开始连续衔接、加起来正好 %s 秒。\n"
                          "不要写别的、不要写描述。"
                          % (idea, dur, shot_rule, dur))
                plan = ask(srv, plan_q, n=500, temp=0.3)
                shots = self._parse_shots(plan)
                if len(shots) < need:                 # 校验不过 -> 重问一次
                    print("%s 分镜只有 %d 个（要 ≥%d），重问一次" % (TAG, len(shots), need))
                    plan2 = ask(srv, plan_q + ("\n⚠️ 上一次只给了 %d 个镜头，不够；"
                                               "这一次必须给足 %d 个。" % (len(shots), need)),
                                n=500, temp=0.3)
                    s2 = self._parse_shots(plan2)
                    if len(s2) > len(shots):
                        plan, shots = plan2, s2
                if not shots:
                    shots = [("1", "0.0-%s" % dur, idea)]
                # 时间轴：**能用就保留模型给的节奏**；不合格先重问一次，再兜底均分。
                if self._spans_ok(shots, dur):
                    shots = [(str(i + 1), span, brief)
                             for i, (_n, span, brief) in enumerate(shots)]
                    log.append("时间轴：采用模型给的（%s）"
                               % " / ".join(s[1] + "s" for s in shots))
                else:
                    print("%s 时间轴不合格（重叠/越界/没铺满），重问一次" % TAG)
                    plan3 = ask(srv, plan_q + ("\n⚠️ 上一版的起止时间有重叠、越界或没铺满 %s 秒。"
                                               "重给：从 0 开始连续衔接，最后一个镜头正好结束在 %s 秒。"
                                               % (dur, dur)), n=500, temp=0.3)
                    s3 = self._parse_shots(plan3)
                    if s3 and len(s3) >= need and self._spans_ok(s3, dur):
                        plan, shots = plan3, [(str(i + 1), span, brief)
                                              for i, (_n, span, brief) in enumerate(s3)]
                        log.append("时间轴：重问后合格（%s）"
                                   % " / ".join(s[1] + "s" for s in shots))
                    else:
                        shots = self._normalize_shots(shots if len(shots) >= need else (s3 or shots), dur)
                        log.append("⚠️ 时间轴两次都不合格 -> 按镜头数均分（会抹平模型节奏）")
                plan_txt = "\n".join("[Shot %s] %s | %s" % (no, span, brief)
                                     for no, span, brief in shots)
                log.append("镜头表（%d 个，需 ≥%d）：%s"
                           % (len(shots), need, " / ".join("%s %ss" % (s[0], s[1]) for s in shots)))
                print("%s 分镜 %d 个（需 ≥%d）" % (TAG, len(shots), need))

                # --- 2 逐镜头写描述 ---
                per = []
                for idx, (no, span, brief) in enumerate(shots, 1):
                    q = ("%s\n\n[分镜表]\n%s\n\n"
                         "只写**第 %d 个镜头**（[Shot %s]，%s 秒）那一段。\n"
                         "只要这一段英文描述本身：composition / subjects / environment / "
                         "actions / camera / sound，以及引用内容出现的准确时刻。\n"
                         "运镜要写全**类型＋幅度＋速度**（如 `pushes in with small amplitude "
                         "at slow speed`），或明确的 `holds a static shot`。\n"
                         "⚠️ **不要自己写镜头号、也不要写时间码**（`[Shot 2]`、`At 00:05.000` "
                         "这类一律不要）—— 那些由程序按规格统一加。\n"
                         "只写一段话，不要字段名、不要写别的镜头、不要解释。"
                         % (idea, plan_txt, idx, no, span))
                    piece = self._clean(ask(srv, q, n=600, temp=0.5))
                    # 两道确定性清洗：剥掉模型自写的镜头号与时间码（见 _TIME_RE 的说明）
                    piece = _SHOT_RE.sub("", _TIME_RE.sub("", piece)).strip()
                    # 中英混杂：**只提示、不重试**（用户 2026-10-08 裁定）。
                    # 理由：H3 的文本编码器是 Qwen3-VL，本来就吃多语言，
                    # 混进一个汉字（实测 `shallow water洼`）**不是失败**；
                    # 而规格希望正文用英文，所以照样报出来，改不改由人定。
                    # 参考踩坑 §24：风格类规则降级成提示，只有硬约束才拦。
                    cjk = _CJK.findall(piece)
                    if cjk:
                        log.append("ℹ️ 镜头 %s 混了 %d 个汉字（%s）—— H3 编码器读得懂，未重试"
                                   % (no, len(cjk), "".join(cjk)[:12]))
                        print("%s ℹ️ 镜头 %s 混了 %d 个汉字（不重试）" % (TAG, no, len(cjk)))
                    # 第一镜里不许有时间引用（规格：第一镜不带时间码；散文式的一并清）
                    if idx == 1:
                        t2 = strip_lead_time(piece)
                        if t2 and t2 != piece:
                            log.append("镜头 1：清掉散文式时间引用")
                            piece = t2
                    # T2VA 里把"参考图对齐"那类句子删掉（那是别的模式才该有的）
                    if not 模式.startswith(("I2VA", "FL2VA", "L2VA")) and not ref:
                        cleaned = strip_ref_mentions(piece)
                        if cleaned and cleaned != piece:
                            log.append("镜头 %s：删掉 %d 处「参考图」串味句（T2VA 不该有）"
                                       % (no, piece.count(".") - cleaned.count(".")))
                            piece = cleaned
                    per.append(piece)
                    log.append("镜头 %s：%d 字" % (no, len(piece)))

                # --- 3 声音 + 配乐（Ref2VA 还要三段分析） ---
                head = ""
                if ref:
                    q1 = ("%s\n\n[分镜表]\n%s\n\n"
                          "按 ref-en 的六段式，**只写前三段**，每段先写字段名再写内容：\n"
                          "subject_definitions / summary / retention_analysis\n"
                          "标签要在后面几段里保持一致。不要写第四段以后。"
                          % (idea, plan_txt))
                    head = self._clean(ask(srv, q1, n=900, temp=0.4))
                    log.append("前三段：%d 字" % len(head))

                q2 = ("%s\n\n[分镜表]\n%s\n\n"
                      "只写这两段，每段先写字段名再写内容：\n"
                      "overall_soundscape: 环境声/拟音/非语言人声，按时间推进。\n"
                      "non_diegetic_music: 配器的进入、变化、退出；**只写器乐、速度、节奏、"
                      "力度的变化**，不写情绪。\n"
                      "只写英文，不要解释。"
                      % (idea, plan_txt))
                tail = self._clean(ask(srv, q2, n=900, temp=0.5))
                # 校验 + 重试（用户已同意这套）：① 两个字段名必须在 ② 配乐不许有情绪词
                missing = [f for f in ("overall_soundscape", "non_diegetic_music")
                           if f not in tail]
                bad_mood = [w for w in A.MOOD_WORDS if w in tail.lower()]
                if missing or bad_mood:
                    why = []
                    if missing:
                        why.append("缺字段名 %s" % "、".join(missing))
                    if bad_mood:
                        why.append("配乐里有情绪词 %s" % "、".join(bad_mood))
                    print("%s %s，重问一次" % (TAG, "；".join(why)))
                    tail2 = self._clean(ask(
                        srv, q2 + ("\n⚠️ 上一版不合格：%s。"
                                   "必须**每段先写字段名**（overall_soundscape: / "
                                   "non_diegetic_music:），且配乐只写器乐/速度/节奏/力度，"
                                   "不许写情绪词。重写。" % "；".join(why)),
                        n=900, temp=0.5))
                    if tail2 and (not [f for f in ("overall_soundscape", "non_diegetic_music")
                                       if f not in tail2]
                                  and not [w for w in A.MOOD_WORDS if w in tail2.lower()]):
                        tail = tail2
                        log.append("声音/配乐：重问后合格")
                # 兜底：字段名还是缺，就**按规格硬标上**（宁可形状对，也不要交一段没有字段名的声音）
                for f in ("overall_soundscape", "non_diegetic_music"):
                    if f not in tail:
                        tail = f + ": " + tail.strip()
                        log.append("⚠️ %s 字段名是程序补的" % f)
                log.append("声音/配乐：%d 字" % len(tail))
        except Exception as e:
            print("%s 分步失败: %s" % (TAG, e))
            return self._ret("", "生成失败：%s\n\n%s" % (e, "\n".join(log)))

        out = self._assemble(per, head, tail, ref, shots)
        # 规格 2.1：I2VA/FL2VA/L2VA 的"参考图对齐"指令必须是**第一行**，
        # 后跟一个空行再到核心字段。由代码写死（见 mode_head 的说明）。
        mh = mode_head(模式, dur, len(shots))
        if mh:
            out = mh + "\n\n" + out
        check = self._check(out, ref, dur)
        log.append("校验：" + check)
        print("%s 完成：%d 字；%s" % (TAG, len(out), check))
        return self._ret(out, "\n".join(log))

    # ------------------------------------------------------------------ #
    @staticmethod
    def _need_shots(dur, mode="T2VA"):
        """至少几个镜头 —— **按模式给**（规格里不同模式的要求不一样）。

        · FL2VA：规格明写"一般用单镜头"，好让模型从首帧连续插值到尾帧
        · L2VA ：示例也是单镜头（从头推演到尾帧）
        · I2VA ：要从首帧往后发展，至少两镜
        · T2VA / Ref2VA：每 3~5 秒一个切点
        """
        if str(mode).startswith(("FL2VA", "L2VA")):
            return 1
        try:
            return max(2, min(6, int(round(float(dur) / 5.0))))
        except Exception:
            return 3

    @staticmethod
    def _spans_ok(shots, dur):
        """模型给的起止时间**能不能直接用**（能用就保留它的节奏，别均分抹平）。

        判据：严格递增、不重叠、都在时长内，且最后一个镜头结束得不早于时长的 70%。
        """
        try:
            d = float(dur)
        except Exception:
            return False
        if not shots:
            return False
        prev = None
        for _no, span, _b in shots:
            m = re.match(r"\s*([\d.]+)\s*[-–~]\s*([\d.]+)\s*$", str(span))
            if not m:
                return False
            a, b = float(m.group(1)), float(m.group(2))
            if a < 0 or b <= a or b > d + 0.05:
                return False
            if prev is not None and a < prev - 0.01:
                return False
            prev = b
        return prev is not None and prev >= 0.7 * d

    @staticmethod
    def _normalize_shots(shots, dur):
        """把时间轴规整成**严格递增、落在时长内**（规格硬要求）。

        确定性兜底：模型给的时间经常重叠/越界，与其重试碰运气，
        不如按镜头数均分时间轴 —— 均分一定满足"严格递增且 < 时长"。
        """
        try:
            d = float(dur)
        except Exception:
            d = 15.0
        n = max(1, len(shots))
        out = []
        for i, (_no, _span, brief) in enumerate(shots):
            a, b = round(i * d / n, 2), round((i + 1) * d / n, 2)
            out.append((str(i + 1), "%s-%s" % (a, b), brief))
        return out

    @staticmethod
    def _parse_shots(plan):
        out = []
        for ln in str(plan or "").split("\n"):
            m = re.search(r"\[?Shot\s*(\d+)\]?\s*\|?\s*([\d.]+)\s*[-–~]\s*([\d.]+)", ln)
            if m:
                out.append((m.group(1), "%s-%s" % (m.group(2), m.group(3)), ln.strip()))
        return out

    @staticmethod
    def _clean(txt):
        t = re.sub(r"<think>.*?</think>", "", str(txt or ""), flags=re.S)
        t = re.sub(r"^\s*```.*$|^\s*```$", "", t, flags=re.M)
        return t.strip()

    @staticmethod
    def _assemble(per, head, tail, ref, shots):
        """组装：**镜头号与切点时间由这里统一加**。

        规格硬要求：第一镜**不带**时间码；后续镜头以**严格递增**的切点开头。
        实测让模型自己写，它会漏、会重复、还会编出 `At 09:00.000`（15 秒的视频里）。
        所以模型只负责正文，编号与时间由代码按 _normalize_shots 的结果统一加。
        """
        lines = []
        for i, body in enumerate(per):
            if i == 0:
                lines.append("[Shot 1] %s" % body)
            else:
                span = str(shots[min(i, len(shots) - 1)][1]) if shots else "0-0"
                try:
                    a = float(span.split("-")[0])
                except Exception:
                    a = i * 5.0
                lines.append("[Shot %d] At %s, %s" % (i + 1, _mmss(a), body))
        body_txt = "\n".join(lines)
        parts = []
        if ref and head:
            parts.append(head.strip())
            parts.append("detailed_description:\n" + body_txt)
        else:
            parts.append("integrated_multimodal_description:\n" + body_txt)
        parts.append(tail.strip())
        return "\n\n".join(p for p in parts if p.strip())

    @staticmethod
    def _check(out, ref, dur):
        fields = REF_FIELDS if ref else BASE_FIELDS
        missing = [f for f in fields if f not in out]
        # ⚠️ 只数**行首**的镜头标记：I2VA/FL2VA/L2VA 的首行指令里也写着 `[Shot 1]`，
        #    按全文数会把镜头数虚增（实测 I2VA 被数成 4 个）。行首标记只可能来自组装。
        shots = len(re.findall(r"(?m)^\[Shot\s*\d+\]", out))
        ascii_r = sum(1 for c in out if ord(c) < 128) / float(max(1, len(out)))
        n_cjk = len(_CJK.findall(out))
        bits = ["字段齐" if not missing else "**缺字段 %s**" % ",".join(missing),
                "镜头 %d 个" % shots,
                "英文占比 %.0f%%" % (ascii_r * 100),
                ("无中文 ✓" if not n_cjk else "混了 %d 个汉字（H3 编码器读得懂，不拦）" % n_cjk),
                "时长声明 %s 秒" % dur]
        return " / ".join(bits)

    @staticmethod
    def _ret(out, note):
        return {"ui": {"text": [out], "cn": [note]}, "result": (out,)}


NODE_CLASS_MAPPINGS = {"H3PromptWriter": H3PromptWriter}
NODE_DISPLAY_NAME_MAPPINGS = {"H3PromptWriter": "MiniMax H3 视频提示词"}
