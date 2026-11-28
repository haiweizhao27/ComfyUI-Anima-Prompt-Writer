# -*- coding: utf-8 -*-
"""进程内 LLM：直接用 llama.dll 跑 GGUF，不起 llama-server 子进程。

对应 llama.cpp build 11029（commit 5c53396b8）的头文件布局。
只保留三件事：加载模型 / 应用对话模板 / 生成。

用法：
    llm = LocalLLM(r"D:\\hx_models\\xxx.gguf", n_ctx=4608, n_gpu_layers=99)
    print(llm.chat("你是提示词写作者", "银发少女站在教堂里", n_predict=200))
    llm.close()
"""

from __future__ import annotations

import ctypes
import os
import sys

DLL_DIRS = [r"D:\hx_llamacpp"]


# ─────────────────────────── 结构体（照 llama.h） ───────────────────────────
class LlamaModelParams(ctypes.Structure):
    _fields_ = [
        ("devices", ctypes.c_void_p),
        ("tensor_buft_overrides", ctypes.c_void_p),
        ("n_gpu_layers", ctypes.c_int32),
        ("split_mode", ctypes.c_int),
        ("load_mode", ctypes.c_int),
        ("lazy_mode", ctypes.c_int),
        ("main_gpu", ctypes.c_int32),
        ("tensor_split", ctypes.c_void_p),
        ("progress_callback", ctypes.c_void_p),
        ("progress_callback_user_data", ctypes.c_void_p),
        ("kv_overrides", ctypes.c_void_p),
        ("vocab_only", ctypes.c_bool),
        ("check_tensors", ctypes.c_bool),
        ("use_extra_bufts", ctypes.c_bool),
        ("no_host", ctypes.c_bool),
        ("no_alloc", ctypes.c_bool),
        ("load_mtp", ctypes.c_bool),
    ]


class LlamaContextParams(ctypes.Structure):
    _fields_ = [
        ("n_ctx", ctypes.c_uint32),
        ("n_batch", ctypes.c_uint32),
        ("n_ubatch", ctypes.c_uint32),
        ("n_seq_max", ctypes.c_uint32),
        ("n_rs_seq", ctypes.c_uint32),
        ("n_outputs_max", ctypes.c_uint32),
        ("n_outputs_max_per_seq", ctypes.c_uint32),
        ("n_threads", ctypes.c_int32),
        ("n_threads_batch", ctypes.c_int32),
        ("ctx_type", ctypes.c_int),
        ("rope_scaling_type", ctypes.c_int),
        ("pooling_type", ctypes.c_int),
        ("attention_type", ctypes.c_int),
        ("flash_attn_type", ctypes.c_int),
        ("rope_freq_base", ctypes.c_float),
        ("rope_freq_scale", ctypes.c_float),
        ("yarn_ext_factor", ctypes.c_float),
        ("yarn_attn_factor", ctypes.c_float),
        ("yarn_beta_fast", ctypes.c_float),
        ("yarn_beta_slow", ctypes.c_float),
        ("yarn_orig_ctx", ctypes.c_uint32),
        ("defrag_thold", ctypes.c_float),
        ("cb_eval", ctypes.c_void_p),
        ("cb_eval_user_data", ctypes.c_void_p),
        ("type_k", ctypes.c_int),
        ("type_v", ctypes.c_int),
        ("abort_callback", ctypes.c_void_p),
        ("abort_callback_data", ctypes.c_void_p),
        ("embeddings", ctypes.c_bool),
        ("offload_kqv", ctypes.c_bool),
        ("no_perf", ctypes.c_bool),
        ("op_offload", ctypes.c_bool),
        ("swa_full", ctypes.c_bool),
        ("kv_unified", ctypes.c_bool),
        ("samplers", ctypes.c_void_p),
        ("n_samplers", ctypes.c_size_t),
        ("ctx_other", ctypes.c_void_p),
    ]


class LlamaBatch(ctypes.Structure):
    _fields_ = [
        ("n_tokens", ctypes.c_int32),
        ("token", ctypes.POINTER(ctypes.c_int32)),
        ("embd", ctypes.POINTER(ctypes.c_float)),
        ("pos", ctypes.POINTER(ctypes.c_int32)),
        ("n_seq_id", ctypes.POINTER(ctypes.c_int32)),
        ("seq_id", ctypes.c_void_p),
        ("logits", ctypes.POINTER(ctypes.c_int8)),
    ]


class LlamaSamplerChainParams(ctypes.Structure):
    _fields_ = [("no_perf", ctypes.c_bool)]


class LlamaChatMessage(ctypes.Structure):
    _fields_ = [("role", ctypes.c_char_p), ("content", ctypes.c_char_p)]


# ─────────────────────────── 绑定 ───────────────────────────
class _Lib:
    def __init__(self):
        self.lib = None
        for d in DLL_DIRS:
            dll = os.path.join(d, "llama.dll")
            if not os.path.exists(dll):
                continue
            if hasattr(os, "add_dll_directory"):
                os.add_dll_directory(d)
            lib = ctypes.WinDLL(dll)
            lib.llama_backend_init.argtypes = []
            lib.llama_backend_init.restype = None

            lib.llama_model_default_params.argtypes = []
            lib.llama_model_default_params.restype = LlamaModelParams
            lib.llama_model_load_from_file.argtypes = [ctypes.c_char_p, LlamaModelParams]
            lib.llama_model_load_from_file.restype = ctypes.c_void_p
            lib.llama_model_free.argtypes = [ctypes.c_void_p]

            lib.llama_context_default_params.argtypes = []
            lib.llama_context_default_params.restype = LlamaContextParams
            lib.llama_init_from_model.argtypes = [ctypes.c_void_p, LlamaContextParams]
            lib.llama_init_from_model.restype = ctypes.c_void_p
            lib.llama_free.argtypes = [ctypes.c_void_p]

            lib.llama_model_get_vocab.argtypes = [ctypes.c_void_p]
            lib.llama_model_get_vocab.restype = ctypes.c_void_p

            lib.llama_tokenize.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int32,
                                           ctypes.POINTER(ctypes.c_int32), ctypes.c_int32,
                                           ctypes.c_bool, ctypes.c_bool]
            lib.llama_tokenize.restype = ctypes.c_int32
            lib.llama_token_to_piece.argtypes = [ctypes.c_void_p, ctypes.c_int32, ctypes.c_char_p,
                                                 ctypes.c_int32, ctypes.c_int32, ctypes.c_bool]
            lib.llama_token_to_piece.restype = ctypes.c_int32
            lib.llama_token_is_eog.argtypes = [ctypes.c_void_p, ctypes.c_int32]
            lib.llama_token_is_eog.restype = ctypes.c_bool

            lib.llama_model_chat_template.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
            lib.llama_model_chat_template.restype = ctypes.c_char_p
            lib.llama_chat_apply_template.argtypes = [ctypes.c_char_p,
                                                      ctypes.POINTER(LlamaChatMessage),
                                                      ctypes.c_size_t, ctypes.c_bool,
                                                      ctypes.c_char_p, ctypes.c_int32]
            lib.llama_chat_apply_template.restype = ctypes.c_int32

            lib.llama_sampler_chain_default_params.argtypes = []
            lib.llama_sampler_chain_default_params.restype = LlamaSamplerChainParams
            lib.llama_sampler_chain_init.argtypes = [LlamaSamplerChainParams]
            lib.llama_sampler_chain_init.restype = ctypes.c_void_p
            lib.llama_sampler_chain_add.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
            lib.llama_sampler_init_top_k.argtypes = [ctypes.c_int32]
            lib.llama_sampler_init_top_k.restype = ctypes.c_void_p
            lib.llama_sampler_init_top_p.argtypes = [ctypes.c_float, ctypes.c_size_t]
            lib.llama_sampler_init_top_p.restype = ctypes.c_void_p
            lib.llama_sampler_init_min_p.argtypes = [ctypes.c_float, ctypes.c_size_t]
            lib.llama_sampler_init_min_p.restype = ctypes.c_void_p
            lib.llama_sampler_init_temp.argtypes = [ctypes.c_float]
            lib.llama_sampler_init_temp.restype = ctypes.c_void_p
            lib.llama_sampler_init_dist.argtypes = [ctypes.c_uint32]
            lib.llama_sampler_init_dist.restype = ctypes.c_void_p
            lib.llama_sampler_init_penalties.argtypes = [ctypes.c_int32, ctypes.c_int32,
                                                         ctypes.c_float, ctypes.c_float,
                                                         ctypes.c_float]
            lib.llama_sampler_init_penalties.restype = ctypes.c_void_p
            lib.llama_sampler_sample.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int32]
            lib.llama_sampler_sample.restype = ctypes.c_int32
            lib.llama_sampler_free.argtypes = [ctypes.c_void_p]

            lib.llama_batch_get_one.argtypes = [ctypes.POINTER(ctypes.c_int32), ctypes.c_int32]
            lib.llama_batch_get_one.restype = LlamaBatch
            lib.llama_decode.argtypes = [ctypes.c_void_p, LlamaBatch]
            lib.llama_decode.restype = ctypes.c_int32
            lib.llama_get_memory.argtypes = [ctypes.c_void_p]
            lib.llama_get_memory.restype = ctypes.c_void_p
            lib.llama_memory_clear.argtypes = [ctypes.c_void_p, ctypes.c_bool]
            lib.llama_memory_clear.restype = None
            # ★ V1.1.4：静音 llama.cpp 刷屏日志（CUDA Graph reused 每 token 一行）
            try:
                _LOGFN = ctypes.CFUNCTYPE(None, ctypes.c_int, ctypes.c_char_p, ctypes.c_void_p)

                def _llama_log(level, msg, _ud):
                    try:
                        text = (msg or b"").decode("utf-8", "replace")
                    except Exception:
                        return
                    if level >= 2 or "error" in text.lower():
                        sys.stderr.write(text)

                _cb = _LOGFN(_llama_log)
                globals()["_LLAMA_LOG_CB"] = _cb
                if hasattr(lib, "llama_log_set"):
                    lib.llama_log_set.argtypes = [_LOGFN, ctypes.c_void_p]
                    lib.llama_log_set.restype = None
                    lib.llama_log_set(_cb, None)
            except Exception:
                pass
            lib.llama_model_n_ctx_train.argtypes = [ctypes.c_void_p]
            lib.llama_model_n_ctx_train.restype = ctypes.c_int32
            self.lib = lib
            self.dir = d
            break
        if self.lib is None:
            raise RuntimeError("找不到 llama.dll（目录：%s）" % DLL_DIRS)
        # ★ 先把 ggml 后端（CPU/CUDA）加载进来，否则 load 会报
        #   "no backends are loaded"。加载器在 ggml.dll 里，不在 llama.dll。
        # ★ 顺序很重要：先把 CUDA 运行库拉进来，否则 ggml-cuda.dll 加载失败，
        #   只剩 CPU 后端（实测：生成变成 1 token/s）。
        for _f in ("cudart64_13.dll", "cublas64_13.dll", "cublasLt64_13.dll",
                   "ggml-base.dll", "ggml.dll", "ggml-cuda.dll"):
            _p = os.path.join(d, _f)
            if os.path.exists(_p):
                try:
                    ctypes.WinDLL(_p)
                except OSError:
                    pass
        try:
            ggml = ctypes.WinDLL(os.path.join(d, "ggml.dll"))
            ggml.ggml_backend_load_all_from_path.argtypes = [ctypes.c_char_p]
            ggml.ggml_backend_load_all_from_path.restype = None
            ggml.ggml_backend_load_all_from_path(d.encode("utf-8"))
            ggml.ggml_backend_dev_count.restype = ctypes.c_size_t
            _n = int(ggml.ggml_backend_dev_count())
            print("[llm_local] 后端设备数：%d" % _n)
        except Exception as _e:
            print("[llm_local] ggml 后端加载失败：%s" % _e)
        self.lib.llama_backend_init()


_LIB = None


def _lib():
    global _LIB
    if _LIB is None:
        _LIB = _Lib()
    return _LIB.lib


# ─────────────────────────── 封装 ───────────────────────────
class LocalLLM:
    def __init__(self, model_path, n_ctx=4608, n_gpu_layers=99, n_threads=None):
        lib = _lib()
        self.lib = lib
        mp = lib.llama_model_default_params()
        mp.n_gpu_layers = int(n_gpu_layers)
        mp.use_extra_bufts = True
        self.model = lib.llama_model_load_from_file(model_path.encode("utf-8"), mp)
        if not self.model:
            raise RuntimeError("模型加载失败：%s" % model_path)

        cp = lib.llama_context_default_params()
        cp.n_ctx = int(n_ctx)
        # ★ 提示词可能达 1600+ token，n_batch 必须大于它，
        #   否则 llama_decode 报 GGML_ASSERT(n_tokens_all <= cparams.n_batch)
        cp.n_batch = 4096
        cp.n_ubatch = 512
        cp.n_seq_max = 1
        if n_threads:
            cp.n_threads = int(n_threads)
            cp.n_threads_batch = int(n_threads)
        cp.flash_attn_type = 1
        self.ctx = lib.llama_init_from_model(self.model, cp)
        if not self.ctx:
            raise RuntimeError("上下文创建失败")
        self.vocab = lib.llama_model_get_vocab(self.model)
        self.n_ctx = int(n_ctx)
        _tmpl = lib.llama_model_chat_template(self.model, None) or b""
        self.supports_think = b"enable_thinking" in _tmpl

    # ---- 工具 ----
    def _apply_template(self, system, user):
        lib = self.lib
        tmpl = lib.llama_model_chat_template(self.model, None)
        msgs = (LlamaChatMessage * 2)(
            LlamaChatMessage(b"system", (system or "").encode("utf-8")),
            LlamaChatMessage(b"user", (user or "").encode("utf-8")),
        )
        need = lib.llama_chat_apply_template(tmpl, msgs, 2, True, None, 0)
        if need < 0:
            return (system + "\n\n" + user).encode("utf-8")
        buf = ctypes.create_string_buffer(need + 1)
        lib.llama_chat_apply_template(tmpl, msgs, 2, True, buf, need + 1)
        return buf.value

    def _tokenize(self, data):
        lib = self.lib
        arr = (ctypes.c_int32 * (len(data) * 4 + 64))()
        n = lib.llama_tokenize(self.vocab, data, len(data), arr, len(arr), True, True)
        if n < 0:
            arr = (ctypes.c_int32 * (-n + 8))()
            n = lib.llama_tokenize(self.vocab, data, len(data), arr, len(arr), True, True)
        return list(arr[:n])

    def _piece(self, tok):
        lib = self.lib
        buf = ctypes.create_string_buffer(256)
        n = lib.llama_token_to_piece(self.vocab, tok, buf, 256, 0, True)
        if n < 0:
            buf = ctypes.create_string_buffer(-n + 8)
            n = lib.llama_token_to_piece(self.vocab, tok, buf, -n + 8, 0, True)
        return buf.raw[:max(0, n)]

    def _sampler(self, temp, top_k, top_p, min_p, rep, seed=0):
        lib = self.lib
        chain = lib.llama_sampler_chain_init(lib.llama_sampler_chain_default_params())
        lib.llama_sampler_chain_add(chain, lib.llama_sampler_init_top_k(int(top_k)))
        lib.llama_sampler_chain_add(chain, lib.llama_sampler_init_top_p(float(top_p), 1))
        lib.llama_sampler_chain_add(chain, lib.llama_sampler_init_min_p(float(min_p), 1))
        lib.llama_sampler_chain_add(chain, lib.llama_sampler_init_temp(float(temp)))
        lib.llama_sampler_chain_add(chain, lib.llama_sampler_init_dist(int(seed)))
        return chain

    # ---- 生成 ----
    def chat(self, system, user, n_predict=256, temp=0.7, top_k=64, top_p=0.95,
             min_p=0.05, rep=1.15, seed=0, think=False, think_cap=10.0,
             think_tokens=220):
        lib = self.lib
        import time as _t
        _t0 = _t.time()
        # ★ V1.1.2：**每次调用前清空 KV 缓存**。
        #   否则位置编号只增不减，几次之后就超 n_ctx，报 "prefill decode 失败"。
        try:
            _mem = lib.llama_get_memory(self.ctx)
            if _mem:
                lib.llama_memory_clear(_mem, True)
        except Exception:
            pass
        data = self._apply_template(system, user)
        # ★ 关思考：Qwen3/3.5 的模板默认开思考，直接预填一个
        #   空的 <think></think> 块，模型就不会再写推理过程。
        if getattr(self, "supports_think", False) and not think:
            data = data + b"<think>\n\n</think>\n\n"
        toks = self._tokenize(data)
        chain = self._sampler(temp, top_k, top_p, min_p, rep, seed)
        out = []
        try:
            arr = (ctypes.c_int32 * len(toks))(*toks)
            batch = lib.llama_batch_get_one(arr, len(toks))
            if lib.llama_decode(self.ctx, batch) != 0:
                raise RuntimeError("prefill decode 失败")
            _closed = not think          # 本次是否已经进入正文
            for _ in range(int(n_predict)):
                tok = lib.llama_sampler_sample(chain, self.ctx, -1)
                if lib.llama_token_is_eog(self.vocab, tok):
                    break
                _pc = self._piece(tok)
                out.append(_pc)
                if not _closed and b"</think>" in _pc:
                    _closed = True
                # ★ V1.1.2：思考超时 -> 强制收尾，进入正文
                if (not _closed) and (len(out) >= int(think_tokens)
                                      or (_t.time() - _t0) > float(think_cap)):
                    _force = self._tokenize(b"</think>\n\n")
                    if _force:
                        _fa = (ctypes.c_int32 * len(_force))(*_force)
                        lib.llama_decode(self.ctx, lib.llama_batch_get_one(_fa, len(_force)))
                    _closed = True
                    print("[llm_local] ⏱ 思考已用 %d tok / %d tok（约 %.1fs），转入正文"
                          % (len(out), int(think_tokens), _t.time() - _t0))
                arr2 = (ctypes.c_int32 * 1)(tok)
                b2 = lib.llama_batch_get_one(arr2, 1)
                if lib.llama_decode(self.ctx, b2) != 0:
                    break
        finally:
            lib.llama_sampler_free(chain)
        _dt = _t.time() - _t0
        try:
            _in = len(self._tokenize(data))
        except Exception:
            _in = 0
        try:
            import inspect as _insp
            _who = _insp.stack()[1].function
        except Exception:
            _who = "?"
        print("[llm_local] \u23f1 %.1fs | \u8f93\u5165 %d tok | \u8f93\u51fa %d tok | %.1f tok/s | \u8c03\u7528\u8005=%s"
              % (_dt, _in, len(out), (len(out) / _dt) if _dt > 0 else 0, _who))
        text = b"".join(out).decode("utf-8", "replace")
        if "</think>" in text:                 # 万一还是写了，只留后半段
            text = text.split("</think>", 1)[1]
        return text.strip()

    def close(self):
        try:
            if self.ctx:
                self.lib.llama_free(self.ctx)
            if self.model:
                self.lib.llama_model_free(self.model)
        finally:
            self.ctx = None
            self.model = None
