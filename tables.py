# -*- coding: utf-8 -*-
"""关键词表（从 nodes_v2.py 拆出，2026-11-01）。

**纯数据，不含逻辑** —— 方便单独审阅/改词，也不会和逻辑互相踩。
改词只改这里，
odes_v2.py 通过 rom tables import * 使用。
"""
import re

_BLK_KW = [
    ("⑤", ("画风", "厚涂", "赛璐璐", "色调", "饱和", "光影", "氛围", "梦幻", "浪漫",
           "质感", "风格", "笔触", "唯美")),
    ("③", ("坐", "站", "躺", "跪", "蹲", "趴", "前倾", "后仰", "抬头", "低头", "回头",
           "看向", "举手", "双手", "手持", "持", "笑", "燃烧", "照亮", "动作",
           "插兜", "揣兜", "揣", "手入兜", "口袋", "扶", "抱", "握", "触", "贴", "靠", "歪头",
           "侧头", "凝视", "注视", "闭眼", "睁眼", "伸手", "搭在", "握着", "趴着", "挑",
           "打湿", "翻找", "拿起", "放下", "抬头看", "低头看")),
    ("②", ("旗袍", "裙", "衣", "衬衫", "水手服", "丝袜", "袜", "鞋", "靴", "手套",
           "领口", "衣襟", "袖", "刺绣", "暗纹", "蕾丝", "比基尼", "内衣", "帽",
           "夹克", "外套", "大衣", "风衣", "毛衣", "裤", "吊带", "腰带", "扣", "围巾",
           "紧身衣", "渔网", "碎钻", "饰品", "耳饰", "项圈")),
    ("①", ("头发", "长发", "短发", "发", "眼睛", "瞳", "表情", "脸", "身材", "肤色",
           "萝莉", "少女", "女孩", "男孩", "耳朵", "狐耳", "尾巴",
           "睫毛", "眉毛", "眉眼", "指甲", "脖颈", "肩", "胸前", "锁骨",
           "高中生", "学生", "少年", "女子", "男子", "少女")),
    ("④", ("房间", "闺房", "窗", "墙", "地毯", "家具", "镜", "盒", "桌", "湖", "水",
           "烟花", "天空", "云", "建筑", "屋檐", "光", "影", "夜", "街道", "阳台",
           "景色", "暮色", "山", "远处", "地平线", "天色", "霞", "雾", "霜", "雪",
           "风", "树", "花", "草", "地", "路", "桥", "海", "岸", "村", "城", "塔",
           "货架", "便利店", "店", "灯管", "灯", "风铃", "雨", "细雨", "货", "柜台",
           "泡面", "包装袋", "硬币", "饮料瓶", "文字", "闷响", "目光", "墙面",
           "铜", "锈", "金属", "边角")),
]


_BLK_6 = ("特写", "半身", "全身", "远景", "中景", "平视", "俯视", "仰视", "侧面",
          "背面", "镜头", "视角", "构图")


_TAG_STATE = re.compile(
    # ★ 2026-10-29 最终版：**只丢"纯评价"**（没有可见等价物）。
    #   情绪/氛围/声音交给预设**侧描**成可见项（心动→脸红+粉光+特写），代码不拦。
    r"(很美丽|太美|好看|迷人|优雅|充满魅力|令人心动|显得高级|唯美|绝美|精美|"
    r"声响|声音|笑声|喊声|嘶哑|气息|混香|香味|香气|气味|味道|嗡鸣|闷响|"
    r"滋啦|喧闹|嘈杂|呢喃|低语)")


_TAG_SIDE = ("另一只手", "另一只", "一只", "那只", "这只", "左手", "右手",
             "左肩", "右肩", "左脚", "右脚")


_EN_ORDER = (
    ("⑥", ("close-up", "closeup", "cowboy shot", "full body", "upper body", "lower body",
           "from above", "from below", "from side", "from behind", "profile", "portrait",
           "eye level", "dutch angle", "depth of field", "blurry background")),
    ("⑤", ("style", "painting", "sketch", "watercolor", "monochrome", "greyscale", "realistic",
           "photo", "render", "illustration", "highres", "absurdres", "anime", "cg",
           "flat color", "thick paint", "cel shading", "vivid", "pastel")),
    ("②", ("shirt", "skirt", "dress", "jacket", "coat", "gloves", "boots", "shoes", "socks",
           "pantyhose", "thighhighs", "panties", "bra", "swimsuit", "uniform", "bow", "bowtie",
           "choker", "belt", "hat", "cap", "scarf", "ribbon", "apron", "cape", "hood", "armor",
           "strap", "jewelry", "earring", "necklace", "ring", "bag", "purse", "backpack",
           "sleeves", "collar", "lace", "frills", "zipper", "buttons", "shorts", "pants",
           "eyewear", "sunglasses", "glasses", "goggles", "monocle", "hairband", "hairpin",
           "leotard", "bodysuit", "kimono", "serafuku", "necktie", "garter")),
    ("③", ("standing", "sitting", "lying", "kneeling", "squatting", "looking", "holding",
           "smile", "smiling", "eating", "drinking", "running", "walking", "waving", "leaning",
           "hand", "hands", "arms", "legs", "finger", "crossed", "spread", "mouth", "open mouth",
           "head tilt", "bending", "stretching", "reaching", "hugging", "carrying")),
    ("①", ("hair", "eyes", "eye ", "ears", "tail", "horn", "fang", "girl", "boy", "face",
           "skin", "breasts", "blush", "ahoge", "ponytail", "braid", "halo", "wings", "solo",
           "1girl", "1boy", "character", "expression", "lips", "teeth")),
    ("④", ("sky", "tree", "flower", "water", "ocean", "sea", "beach", "city", "street", "room",
           "indoor", "outdoor", "night", "day", "sunset", "sunrise", "rain", "snow", "cloud",
           "grass", "forest", "mountain", "window", "building", "chair", "table", "food",
           "bread", "toast", "cake", "cup", "book", "bed", "wall", "floor", "lamp", "plant",
           "garden", "park", "school", "classroom", "图书馆")),
)


_IDENTITY_JOB = (
    "virtual youtuber", "vtuber", "idol", "cosplay", "cosplayer",
    "alternate costume", "halloween costume", "costume", "uniform",
    "nurse", "maid", "knight", "fighter", "warrior", "soldier",
    "witch", "nun", "police", "pilot", "waitress", "shrine maiden", "miko",
)


_CAMERA_KW = (
    # azimuth
    "from front", "from behind", "facing right", "facing left",
    # elevation
    "high angle", "eye-level", "eye level", "low angle",
    # distance
    "extreme close-up", "close-up", "closeup", "medium shot",
    "cowboy shot", "full body", "wide shot",
    # tilt
    "dutch angle",
    # lens / dof
    "shallow depth of field", "depth of field", "fisheye", "panorama",
    # 别名（模型常说，等价于上面某条）
    "from above", "from below", "from side", "upper body", "lower body",
    "portrait", "profile", "front view", "back view", "wide angle",
    "bird's eye", "worm's eye", "overhead shot",
)


_EN_EXTRA = (
    ("⑤", ("movement blur", "motion blur", "depth blur", "film grain")),
    ("②", ("wrinkled clothes", "wrinkled skirt", "clothes", "outfit", "garment",
            "earring", "hairpin", "collar")),
)


_META_JUNK = re.compile(
    r"(^|\b)(watermark|watermarked|signature|url|http|www\.|https|\.com|\.net|\.org|"
    r"patreon|twitter|pixiv|danbooru|deviantart|tumblr|subscribestar|ko-?fi|"
    r"artist name|copyright notice|sample watermark|text watermark|logo watermark)(\b|$)",
    re.I)


_META_ZH = ("水印", "签名", "网址", "链接", "二维码", "版权声明", "作者签名", "出处标注")


_META_SOLO_LOGO = re.compile(r"^\s*(logo|logos|solo logo)\s*$", re.I)


_STYLE_DOMINANT = {
    "lineart": ["monochrome"],
    "line art": ["monochrome"],
    "sketch": ["monochrome"],
    "monochrome": [],
    "greyscale": [],
    "grayscale": [],
    "monochrome lineart": ["lineart"],
    "ink drawing": ["monochrome"],
    "pencil drawing": ["monochrome"],
}


_ENR_JUNK = re.compile(
    r"(detailed|fine detail|high quality|masterpiece|sharp focus|depth of field|"
    r"high definition|high resolution|vibrant|saturat|soft lighting|dramatic lighting|"
    r"high contrast|low contrast|background blur|natural shading|clear outline|"
    r"artistic style|rich texture|bold shape|balanced symmetry|focused composition|"
    r"multiple layers|fabric texture|skin texture|bright color|faded color|colorful|"
    r"dynamic pose|dynamic movement|youthful appearance|perfect|beautiful|amazing|stunning|"
    r"dramatic|posture|grip|threads|diagonal|color tone|textured|stitch)", re.I)


_ENR_PREFIX = re.compile(r"^\s*(environment|style|camera|appearance|clothing|action|outfit|pose)\s*:\s*", re.I)



# --------------------------------------------------------------------------- #
# 统一索引（2026-11-01）：**一张表说明所有表的用途**，避免"表散落、规则互搏"。
#   原来的名字全部保留（老代码直接用），这里只是加一层"按用途取"的入口。
#   以后加词先看这里属于哪一类，别新开第 15 张表。
# --------------------------------------------------------------------------- #
TABLES = {
    # 中文 -> 块
    "block_zh": _BLK_KW,            # (块符号, 关键词元组) 列表
    "block_camera": _BLK_6,         # 镜头词（中文）
    "side_words": _TAG_SIDE,        # 方位/左右手这类要剥掉的前缀
    # 中文清洗
    "drop_state": _TAG_STATE,       # 画不出来/纯评价 -> 丢
    # 英文 -> 块
    "en_order": _EN_ORDER,          # (块符号, 关键词元组) 列表，按优先级排
    "identity_job": _IDENTITY_JOB,  # 身份/装扮 -> ②
    "camera": _CAMERA_KW,           # 镜头词（英文，来自 camera_angle 插件）
    "extra": _EN_EXTRA,             # 补漏词（movement blur 之类）
    # 垃圾过滤
    "meta_junk": _META_JUNK,        # 水印/署名/网址
    "meta_zh": _META_ZH,            # 中文水印类
    "meta_solo_logo": _META_SOLO_LOGO,
    "enr_junk": _ENR_JUNK,          # 英文补充时禁用的套话
    "enr_prefix": _ENR_PREFIX,      # 剥掉 "environment: " 这类前缀
    # 画风
    "style_dominant": _STYLE_DOMINANT,   # 全局色彩约束（线稿/单色）
}


def by_purpose(kind):
    """按用途取表；不存在返回空列表（不抛异常，调用方自己判）。"""
    return TABLES.get(kind, [])


def summary():
    """打印每张表有多少条 —— 用来发现"某张表被忘掉了"。"""
    rows = []
    for k, v in TABLES.items():
        try:
            n = len(v)
        except Exception:
            n = -1
        rows.append((k, n))
    return rows
