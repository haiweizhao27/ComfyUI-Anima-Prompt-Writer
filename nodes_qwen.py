# -*- coding: utf-8 -*-
"""Qwen-Image-2.1 提示词扩写节点（官方 PE 权重 + 官方 system prompt）。

======================================================================
为什么单独一个节点、而不是塞进 anima 那个
======================================================================
官方 PE（Prompt Enhancer）是**微调过的 Qwen3.5-VL 9B**，官方 README 明写三件事：

  1 **每个任务一套 checkpoint + 一套 system prompt，不通用**（t2i / edit 各一个）
  2 **thinking 必须开**：两个模型都是带 <think> 训练的，关掉会退化
  3 **presence_penalty：t2i = 1.5、edit = 0**，且"填错不会报错，只会悄悄换分布"

这三条和 anima 那一套（空 `<think>` + repeat_penalty 1.1）**正好相反**。
混在一个节点里，两边都会不对 —— 所以这里单独起一条调用路径：
`llama-server --jinja` + `/v1/chat/completions`，让 GGUF 自带的 chat 模板去渲染。

预设 = 官方 `system_prompt.txt`（10,045 字节）。
本机 `~/.dsh/skills/image-prompt-t2i/references/system_prompt.txt` 与
`QwenLM/Qwen-Image-2.1` 仓库逐字节相同（git blob sha1 已核），所以"用 skill 当预设"
和"用官方预设"是同一份东西。插件里内置一份，另可用 `presets_dir.txt` 指向你的
skill 目录做实时同步。

权重：官方的能跑；社区 Heretic（abliterated）版把拒答从 98/100 降到 3/100，
暗示类内容不会被洗 —— 用哪个由「模型」下拉框决定。
"""
import json
import os
import re
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

try:                                  # 作为包导入（ComfyUI 的方式）
    from . import nodes as A
except ImportError:                   # 直接以顶层模块加载（自检脚本）
    import nodes as A

TAG = "[QwenPromptWriter]"

# t2i 的官方采样默认值（README 的 Sampling defaults 表）
T2I_TEMP = 1.0
T2I_TOP_P = 0.95
T2I_TOP_K = 20
T2I_PRESENCE = 1.5
T2I_MAX_NEW = 16256
PE_CTX = 16384                        # 官方建议 `-c 16384`

PRESET_NAME = "qwen_t2i_official.txt"

# 风格指令 —— 这是"关于怎么做"的指令，不是画面内容。
# 官方 Step 1 明写：这类指令要**被静默遵守，且永远不许照抄进描述里**。
# 为什么需要它（实测）：输入里没有「动漫/anime/插画」时，PE 会写成
# `a realistic beach photograph` —— 对动漫工作流是错的取向；
# 写了「动漫少女」才出 `an anime-style illustration`。
STYLE_HINT = {
    "动漫插画": "（画面风格：动漫插画，不是照片。）",
    "写实照片": "（画面风格：写实摄影。）",
    "电影感": "（画面风格：电影感画面。）",
    "3D 渲染": "（画面风格：3D 渲染。）",
    "不追加": "",
}
ANIME_KW = ("动漫", "二次元", "anime", "插画", "漫画", "manga", "acg", "anima",
            "galgame", "番剧", "画风")


def style_suffix(风格, desc):
    """把风格档翻成一句追加指令（空字符串 = 不追加）。"""
    s = str(风格 or "")
    if s in STYLE_HINT:
        return STYLE_HINT[s]
    # 「自动」：输入里写了动漫类的词才追加，没写就交给 PE 自己判断
    low = str(desc or "").lower()
    if any(k.lower() in low for k in ANIME_KW):
        return STYLE_HINT["动漫插画"]
    return ""


def preset_dirs():
    """预设目录：插件内置一份；可用 `presets_dir.txt`（或环境变量）指向你的 skill 目录。

    为什么要能指出去：预设来自 skill，而 skill 会更新。内置一份保证"装了就能用"，
    指出去保证"skill 改了节点跟着改"。跟 llama_dir.txt / model_dirs.txt 一个套路。
    """
    dirs = []
    env = os.environ.get("QWEN_PRESET_DIR", "")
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


def load_preset():
    """取 t2i 的 system prompt。返回 (正文, 来源说明)。"""
    for d in preset_dirs():
        for rel in (os.path.join("image-prompt-t2i", "references", "system_prompt.txt"),
                    PRESET_NAME):
            p = os.path.join(d, rel)
            if os.path.exists(p):
                return open(p, encoding="utf-8", errors="replace").read(), p
    p = os.path.join(_HERE, "presets", PRESET_NAME)
    if os.path.exists(p):
        return open(p, encoding="utf-8", errors="replace").read(), p
    return "", "（找不到预设）"


def _pe_choices():
    """模型下拉框：把 PE 权重排前面（其余 gguf 也列出来，方便对比）。"""
    names = A.model_choices()
    def rank(n):
        low = n.lower()
        return (0 if ("pe_t2i" in low or "pe-t2i" in low) else
                1 if "pe_" in low or "-pe" in low else 2)
    return sorted(names, key=lambda n: (rank(n), n))


def _parse_answer(txt):
    """从模型输出里取那一个 JSON 对象。返回 (dict 或 None, 说明)。

    官方语义：**解析不了不算失败** —— positive_prompt 里放原文，什么都不丢
    （它有自己的 `parse_ok` 字段就是为这个）。这里照做，并且出声。
    """
    t = txt.strip()
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", t, flags=re.S).strip()
    m = re.search(r"\{.*\}", t, re.S)
    cand = m.group(0) if m else t
    try:
        d = json.loads(cand)
        if isinstance(d, dict) and "rewritten_prompt" in d:
            return d, "ok"
    except Exception as e:
        return None, "%s: %s" % (type(e).__name__, e)
    return None, "JSON 里没有 rewritten_prompt"


class QwenPromptWriter:
    @classmethod
    def INPUT_TYPES(cls):
        ch = _pe_choices()
        return {
            "required": {
                "输入": ("STRING", {"multiline": True, "default": "",
                                    "tooltip": "你的画面想法，中文/英文都行。\n"
                                               "官方 PE 会把它扩写成一段 400~500 词的英文画面描述，\n"
                                               "并给出建议比例。"}),
                "模型": (ch or ["（没有任何 .gguf）"], {
                    "default": (ch or ["（没有任何 .gguf）"])[0],
                    "tooltip": "用哪个 gguf。列表是**插件加载时**扫模型目录得到的。\n"
                               "这一档要的是 **PE 权重**（Qwen-Image-2.1-PE-T2I，9B），\n"
                               "用普通聊天模型也能跑，但官方明说它没针对这套 prompt 训练过，\n"
                               "不会可靠地按 400~500 词 / JSON 契约输出。"}),
                "显存策略": (["自动", "纯CPU"], {
                    "default": "自动",
                    "tooltip": "PE 是 9B：Q4_K_M 约 5.5 GB，作者实测 8GB 卡可跑（-c 16384）。\n"
                               "显存不够会直接报「启动即退出」，那时改「纯CPU」（很慢）。"}),
                "风格": (["自动", "动漫插画", "写实照片", "电影感", "3D 渲染", "不追加"], {
                    "default": "自动",
                    "tooltip": "追加一句**风格指令**（属于「怎么做」的指令，不会写进描述里）。\n\n"
                               "为什么需要：实测输入里没有「动漫/anime/插画」时，PE 会写成\n"
                               "`a realistic beach photograph` —— 做动漫图就成了写实照片。\n\n"
                               "· 自动＝输入里出现 动漫/二次元/anime/插画/漫画/manga 等词就追加「动漫插画」，\n"
                               "  没出现就不追加（交给 PE 自己判断）\n"
                               "· 其余档＝强行指定；「不追加」＝完全按输入来"}),
            },
            "optional": {
                "输出": ("STRING", {"multiline": True, "default": "",
                                    "tooltip": "扩写后的英文提示词（可直接接文本编码节点）。只读性质：\n"
                                               "每次执行都会重写。"}),
                "比例": ("STRING", {"multiline": False, "default": "",
                                    "tooltip": "官方契约里的 wh_ratio（如 3:2 / 16:9）。\n"
                                               "**它是改写的一部分**：官方明确说忽略它、\n"
                                               "按原图画布去渲染，等于丢掉了整份改写的一部分。只读。"}),
                "中文注释": ("STRING", {"multiline": True, "default": "",
                                      "tooltip": "解析结果 / thinking 长度 / 词数是否达标。只读。"}),
            },
        }

    RETURN_TYPES = ("STRING", "STRING")
    RETURN_NAMES = ("提示词", "比例")
    FUNCTION = "write"
    CATEGORY = "Qwen Image"
    DESCRIPTION = ("Qwen-Image-2.1 官方 PE：一句想法 -> 一段 400~500 词的英文画面描述 + 建议比例。\n"
                   "用官方 system prompt（与 QwenLM 仓库逐字节相同）；权重可选官方或 Heretic 越狱版。")

    @classmethod
    def IS_CHANGED(cls, **kw):
        return float("nan")           # 每次都重跑

    def write(self, 输入, 模型, 显存策略="自动", 风格="自动",
              输出="", 比例="", 中文注释=""):
        desc = str(输入 or "").strip()
        if not desc:
            return self._ret("", "", "「输入」是空的。", 输出="", 比例="")

        sys_p, src = load_preset()
        if not sys_p:
            return self._ret("", "", "找不到预设 %s（见节点的说明）。" % PRESET_NAME)

        exe, model = A.find_llama(), A.resolve_model(模型)
        if not exe or not model:
            return self._ret("", "", "找不到 llama-server.exe 或 gguf 模型。")
        ngl = 0 if 显存策略 == "纯CPU" else 99
        ctx = PE_CTX
        hint = style_suffix(风格, desc)
        print("%s 模型=%s  ngl=%d  ctx=%d  风格=%s%s  预设=%s（%d 字）"
              % (TAG, os.path.basename(model), ngl, ctx, 风格,
                 "→追加风格指令" if hint else "→不追加", os.path.basename(src), len(sys_p)))

        # ---- 校验 + 重试：技能的门禁是**可判定**的，就别指望模型自觉 ----
        # 官方规格：一整段 400~500 词。实测 PE 会落在 368~611，
        # 低于 250 词基本就是"没按契约写"（多半不是 PE 权重），重问一次。
        MIN_WORDS = 250
        attempts = []
        prompt = ratio = note = ""
        try:
            with A._Server(exe, model, ngl=ngl, ctx=ctx, extra=("--jinja",)) as srv:
                for attempt in (1, 2):
                    user = desc + ("\n" + hint if hint else "")
                    if attempt == 2:
                        user += ("\n\n（上一个回答不合格：%s。请按规格重写："
                                 "一整段 400~500 个英文词，只输出那一个 JSON 对象。）"
                                 % attempts[-1][2])
                    txt, reasoning, raw = srv.chat(
                        [{"role": "system", "content": sys_p},
                         {"role": "user", "content": user}],
                        n_predict=T2I_MAX_NEW, temp=T2I_TEMP, top_p=T2I_TOP_P,
                        top_k=T2I_TOP_K, presence_penalty=T2I_PRESENCE)
                    d, why = _parse_answer(txt)
                    words = len(str(d.get("rewritten_prompt", "")).split()) if d else 0
                    attempts.append((attempt, words, why if not d else ""))
                    print("%s 第 %d 次：JSON %s / %d 词（%.0fs）"
                          % (TAG, attempt, "OK" if d else "失败", words, 0))
                    if d and words >= MIN_WORDS:
                        prompt = str(d.get("rewritten_prompt", "")).strip()
                        ratio = str(d.get("wh_ratio", "")).strip()
                        note = ("解析 OK，第 %d 次通过。thinking %d 字 / 正文 %d 字 / **%d 词**"
                                "（官方规格 400~500）\n比例 %s\n风格档：%s%s\n来源预设：%s"
                                % (attempt, len(reasoning), len(prompt), words,
                                   ratio or "（空）", 风格,
                                   "（已追加风格指令）" if hint else "（未追加）", src))
                        break
                    if attempt == 2:
                        # 两次都不合格：**原样返回，不假装成功**（官方也是这个语义）
                        if d:
                            prompt = str(d.get("rewritten_prompt", "")).strip()
                            ratio = str(d.get("wh_ratio", "")).strip()
                            note = ("⚠️ 两次都没达到 400~500 词（最后一次 %d 词）。\n"
                                    "   最可能的原因：**这个 gguf 不是 PE 权重** —— "
                                    "官方 PE 实测 2053~3351 字符。\n"
                                    "   下面是最后一次的结果（原样给你，没丢东西）。" % words)
                        else:
                            prompt = txt.strip()
                            note = ("⚠️ 两次都没能解析出 JSON（%s）。下面是模型原文。\n"
                                    "   thinking %d 字。" % (why, len(reasoning)))
        except Exception as e:
            print("%s 失败: %s" % (TAG, e))
            return self._ret("", "", "生成失败：%s" % e)

        print("%s 完成：%d 词 / 比例 %s" % (TAG, len(prompt.split()), ratio or "空"))
        return self._ret(prompt, ratio, note, 输出=prompt, 比例=ratio)

    @staticmethod
    def _ret(prompt, ratio, note, **ui_extra):
        ui = {"text": [prompt], "ratio": [ratio], "cn": [note]}
        for k, v in ui_extra.items():
            ui[{"输出": "text", "比例": "ratio"}.get(k, k)] = [v]
        return {"ui": ui, "result": (prompt, ratio)}


NODE_CLASS_MAPPINGS = {"QwenPromptWriter": QwenPromptWriter}
NODE_DISPLAY_NAME_MAPPINGS = {"QwenPromptWriter": "Qwen 提示词扩写 (2.1 PE)"}
