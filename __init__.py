import importlib

from .nodes import NODE_CLASS_MAPPINGS as _M, NODE_DISPLAY_NAME_MAPPINGS as _D

# 本插件现在带四个节点：anima（主）+ Qwen 扩写 + MiniMax H3 + MOSS 布局转换。
# ⚠️ 新节点**各自 try/except**：一个加载不了（缺预设、语法错）绝不能把
#    anima 那个已经验收过的节点一起带走。加载失败要**出声**（踩坑 §22.8 的反面教材
#    就是"静默 try/except 把功能没生效伪装成功能正常"）。
NODE_CLASS_MAPPINGS = dict(_M)
NODE_DISPLAY_NAME_MAPPINGS = dict(_D)

for _name in ("nodes_qwen", "nodes_h3", "nodes_moss"):
    try:
        _m = importlib.import_module("." + _name, __package__)
        NODE_CLASS_MAPPINGS.update(getattr(_m, "NODE_CLASS_MAPPINGS", {}))
        NODE_DISPLAY_NAME_MAPPINGS.update(getattr(_m, "NODE_DISPLAY_NAME_MAPPINGS", {}))
        print("[AnimaPromptWriter] 已加载 %s：%s"
              % (_name, "、".join(getattr(_m, "NODE_DISPLAY_NAME_MAPPINGS", {}).values())))
    except Exception as _e:                      # noqa: BLE001
        print("[AnimaPromptWriter] ⚠️ %s 加载失败（不影响其它节点）: %s" % (_name, _e))

WEB_DIRECTORY = "./js"

__all__ = ["NODE_CLASS_MAPPINGS", "NODE_DISPLAY_NAME_MAPPINGS", "WEB_DIRECTORY"]


# --------------------------------------------------------------------------- #
# 注册一个「释放显存」接口，给前端那个 🧹 按钮用。
#
# 为什么需要：`_Server` 用 with 管着自己启动的进程，正常情况下跑完就死。
# 但如果 ComfyUI 被强杀、或者上一次运行被中断，llama-server 会**残留**下来
# 一直占着显存 —— 而节点下次启动时只能杀掉"自己新起的那个"，
# 旧的那只会永远漏在显存里（表现：显存越用越少，重启 ComfyUI 才好）。
# 这个接口只杀**本插件自己起的** llama-server（命令行带 nodes.MARK），不会误伤别人起的；
# 「现在谁还占着显存」也会一并列出来（有些占用的不是我们，光清自己看不出这一点）。
# --------------------------------------------------------------------------- #
try:
    from aiohttp import web
    from server import PromptServer

    from . import nodes as _N

    @PromptServer.instance.routes.post("/anima/free_vram")
    async def _anima_free_vram(request):
        try:
            import subprocess

            before = _N.free_vram_mb()
            # ★ 只清**本插件自己**起的那些（命令行里带 _N.MARK）。
            #   ⚠️ 原来传的是"模型文件名"，等于按"谁在用这个 gguf"来杀 ——
            #      实测本机上 DSH 的本地模型路由用的是**同一个 4B gguf**，
            #      于是选 4B 时启动前那一步会杀掉别人的进程。改成认自己的记号后，
            #      这个按钮永远只可能清到自己的残留。
            pids = _N.llama_pids()
            n = _N.kill_pids(pids, why="手动点按钮")
            # 顺带把"现在谁在占显存"列出来 —— 光知道"清掉了几个"不够，
            # 还得能看出是不是**别人**占着（ComfyUI 自己的模型、别的程序）。
            apps = ""
            try:
                smi = r"C:\Windows\System32\nvidia-smi.exe"
                apps = subprocess.run(
                    [smi, "--query-compute-apps=pid,process_name,used_memory",
                     "--format=csv,noheader"],
                    capture_output=True, text=True, encoding="utf-8",
                    errors="replace", timeout=20,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
                ).stdout.strip()
            except Exception as e:
                apps = "（列不出来: %s）" % e
            return web.json_response({"ok": True, "killed": n,
                                      "before_mb": before,
                                      "free_mb": _N.free_vram_mb(),
                                      "apps": apps})
        except Exception as e:
            return web.json_response({"ok": False, "error": str(e)}, status=500)

    print("[AnimaPromptWriter] 已注册 /anima/free_vram（释放显存按钮用）")
except Exception as _e:                      # noqa: BLE001
    # 注册不上不影响节点本身，只是那个按钮会报错
    print("[AnimaPromptWriter] 释放显存接口没注册上（不影响生成）: %s" % _e)

# ============================================================================
# 画师预览图路由（2026-11-06）
#   ComfyUI 静态服务不跟随目录联接，所以自己开路由。
#   · /anima_artists_avif/<slug>.avif   mooshieblob 全量库（35,027 张，新）
#   · /anima_artist_images/<p>/<id>.webp  Explorer 旧库（20,002 张，保留兜底）
# ============================================================================
try:
    import os as _os2
    from aiohttp import web as _web2
    from server import PromptServer as _PS2

    _IMG_DIRS = {
        "/anima_artists_avif": r"D:\Harness\_ref\mooshie_artists\images",
        "/anima_artist_images": r"D:\下载\模型，插件\Anima-Style-Explorer-main\images",
    }

    async def _serve_img(request):
        _prefix = request.path[:request.path.index("/", 1) + 1]
        _root = _os2.path.normpath(_IMG_DIRS[_prefix.rstrip("/")])
        _tail = request.match_info.get("tail", "")
        _p = _os2.path.normpath(_os2.path.join(_root, _tail))
        if not _p.startswith(_root) or not _os2.path.isfile(_p):
            return _web2.Response(status=404)
        return _web2.FileResponse(_p)

    _PS2.instance.routes.get("/anima_artists_avif/{tail:.*}")(_serve_img)
    _PS2.instance.routes.get("/anima_artist_images/{tail:.*}")(_serve_img)
    print("[AnimaPromptWriter] 画师图路由已启动：/anima_artists_avif/ 与 /anima_artist_images/")
except Exception as _e2:
    print("[AnimaPromptWriter] 画师图路由启动失败：%s" % _e2)
