import { app } from "../../scripts/app.js";

/**
 * Anima Prompt Writer v2 前端
 *
 * 输出框是**节点输入**（nodes.py 里声明成 multiline STRING），
 * 所以 ComfyUI 原生把它们渲染成真正的多行文本框 —— 可编辑、可滚动、内容不被截断。
 * 用 JS 的 addWidget("text") 只能得到单行 widget，文字会被截断。
 *
 * ============ v2 与 v1 在交互上的差别 ============
 * v1 是「一次执行出五块」，前端只要把结果写回去。
 * v2 是**两段式，中间有一个必须由人确认的闸门**：
 *
 *     阶段①  描述 -> 拓展 -> 拆成原子中文 tag  -> 写进「中文tag框」
 *                              ★ 你在这里核对、删改 ★
 *     阶段②  中文tag框 -> 查 7.2 万词库 -> 六块英文
 *             （「输出来源」还有两档：整段模式把拓展文整段翻成英文 -> 整体框；
 *               混合 = 六块给标签 + 整体框给整段）
 *
 * 前端的责任就是把这两段串起来，并且**不能让程序自己的写入覆盖掉你的核对结果**：
 *   1. 后端执行完 -> 写六个框 + 中文注释；有 tags 时才写「中文tag框」
 *   2. 改「描述」  -> 清空输出框 + 清空「拓展框」+ 清空「中文tag框」（都对应旧描述）
 *   3. 改「拓展框」-> 清空输出框 + 清空「中文tag框」（tag 是从拓展来的，拓展变了就失效）
 *   4. 改「中文tag框」-> **只清空输出框**，让你改完直接跑阶段②就能重算
 *   5. 「清空修正并重新生成」按钮
 *
 * ⚠️ 第 4 条是 v2 的关键：不清空输出框的话，后端会命中"输出框非空就沿用"的
 *    复用路径，把你核对过的修改**静默丢掉**（v1 时期"改了拓展没生效"就是这个形状）。
 */
const BLOCKS = ["框1角色", "框2衣着", "框3动作", "框4环境", "框5画风", "框6镜头"];
const WHOLE = "整体框";
const CN = "中文注释";
const EXPAND = "拓展框";
const TAGS = "中文tag框";
const ALL = BLOCKS.concat([WHOLE]);

// onExecuted 往框里写结果时置位。用于区分"用户改的"和"程序写的"。
let writing = false;

/**
 * 思考开关只在**阶段①**有意义（用户 2026-10-19：思考仅 1 阶段，二阶段不思考）。
 * 阶段②时把开关**锁住**（视觉上灰掉、点击无效并回弹），避免"我开了它却不生效"的困惑。
 */
function applyThinkLock(node) {
    const sw = w(node, "思考");
    const st = w(node, "阶段");
    if (!sw || !st) return;
    const locked = String(st.value).indexOf("②") >= 0;
    if (sw.__animaLocked === locked) return;
    const wasLocked = sw.__animaLocked;
    sw.__animaLocked = locked;
    if (locked) {
        // 记住当前值，点击后回弹
        sw.__animaKeep = sw.value;
        if (!sw.__animaOrigCb) sw.__animaOrigCb = sw.callback;
        sw.callback = function (v) {
            if (sw.__animaLocked) {
                sw.value = sw.__animaKeep;
                return;
            }
            if (sw.__animaOrigCb) sw.__animaOrigCb.apply(this, arguments);
        };
        if (sw.inputEl) {
            sw.inputEl.disabled = true;
            sw.inputEl.style.opacity = "0.45";
        }
        sw.label = "思考（阶段②不生效）";
    } else if (wasLocked) {
        if (sw.inputEl) {
            sw.inputEl.disabled = false;
            sw.inputEl.style.opacity = "1";
        }
        sw.label = "思考";
    }
}

/**
 * 「阶段」一变就同步前端表现：
 *   · 阶段②-> 锁定思考、整段框可见性
 *   · 阶段①-> 解锁思考
 */
function onStageChanged(node) {
    applyThinkLock(node);
    try { applyMode(node); } catch (e) { /* 忽略 */ }
}

function w(node, name) {
    return (node.widgets || []).find((x) => x.name === name);
}

function isOverall(node) {
    const m = w(node, "输出方式");
    return m && String(m.value).indexOf("整体") >= 0;
}

/**
 * 「输出来源」是不是**整段**那两档（拓展框整段 / 混合）。
 *
 * 为什么要问：整段的产物落在「整体框」，而整体框默认只在"整体输出"时可见。
 * 实测症状：用户把「输出来源」切成整段/混合执行，**屏幕上什么都没变**
 * （六块里要么是空的、要么整段那串被藏在看不见的整体框里），
 * 于是判断成"只有逐标签模式有输出"。
 */
function isParaSource(node) {
    const m = w(node, "输出来源");
    return m && String(m.value).indexOf("整段") >= 0;
}

function applyMode(node) {
    // 2026-10-19：「输出方式」控件已删除，**六个块 + 整体框一律显示**。
    // 原因：socket 只保留一个（= 整体/提示词），整体框就是用户要接的那根线，
    // 藏起来等于"接点不见了"；六块保留显示，方便肉眼核对。
    for (const name of BLOCKS) {
        const x = w(node, name);
        if (!x) continue;
        if (x.__orig) {                 // 之前为"整体输出"压扁过 -> 还原
            x.computeSize = x.__orig;
            x.__orig = null;
        }
        x.hidden = false;
    }
    const ow = w(node, WHOLE);
    if (ow) ow.hidden = false;
    // **不要在这里 setSize** —— 那会覆盖用户手动拉的大小，
    // 表现就是"出完提示词整个节点缩回去"。只重绘画布让隐藏生效即可。
    app.graph.setDirtyCanvas(true, true);
}

function clearBoxes(node) {
    for (const name of ALL) {
        const x = w(node, name);
        if (x) x.value = "";
    }
}

function clearWidget(node, name) {
    const x = w(node, name);
    if (x) {
        x.value = "";
        x.__animaLast = "";      // 同步"已知值"，免得下一次比较误判
    }
}

/**
 * 把某个多行框加高。
 *
 * 为什么需要：「中文tag框」是**核对闸门**，阶段①会往里写 20~40 行，
 * 而 ComfyUI 给多行 STRING 的默认高度只有七八行 —— 用户看到的是一小块带滚动条的
 * 区域，实测会被误认为"拆出来的内容丢了好多"（用户就是这么反馈的）。
 *
 * ⚠️ 只改**控件**的高度，**不碰节点尺寸** —— setSize 会把用户手动拉的尺寸覆盖掉
 *    （本项目踩过："出完提示词整个节点缩回去"）。
 */
function makeTall(node, name, px) {
    const x = w(node, name);
    if (!x || x.__animaTall) return;
    x.__animaTall = px;
    const orig = x.computeSize;
    x.computeSize = function (width) {
        const s = orig ? orig.call(this, width) : [width, px];
        return [s[0], Math.max(s[1] || 0, px)];
    };
    const setRows = () => {
        const el = x.inputEl ||
            (x.element && x.element.querySelector &&
             x.element.querySelector("textarea"));
        if (!el) return false;
        el.rows = Math.max(el.rows || 0, Math.round(px / 16));
        return true;
    };
    if (!setRows()) {
        let n = 0;
        const t = setInterval(() => { if (setRows() || ++n > 25) clearInterval(t); }, 200);
    }
}

/**
 * 让一个多行文本框**由用户拖动改高**，并且**节点跟着长高**。
 *
 * 为什么不能只写 `style.resize = "both"`（2026-10-19 的 bug）：
 *   textarea 是**叠在画布上的 DOM**，浏览器让它变高，但 LiteGraph 的布局
 *   完全不知道 —— 节点没长，后面的控件位置没动，于是输入框**盖住了下面的选项**。
 *   正确做法：把 textarea 的实际高度反馈给控件的 `computeSize`，
 *   再让节点按新高度重排（`node.setSize` 会触发 onResize -> 所有控件重新定位）。
 */
function makeResizable(node, name, minH) {
    const x = w(node, name);
    if (!x || x.__animaResizable) return;
    const el = x.inputEl;
    if (!el) return;
    x.__animaResizable = true;
    // 只允许**纵向**拉：宽度由节点宽度决定，横向拉出来也会被裁。
    // ⚠️ **不要写 CSS min-height**：ComfyUI 会按布局给 textarea 设 height，
    //    两者打架时 DOM 比槽位高，就会盖住下面的控件（2026-10-19 实测）。
    //    高度**只由 `__animaH` 一个地方决定**，布局和 DOM 都看它。
    el.style.resize = "vertical";
    el.style.width = "100%";
    el.style.boxSizing = "border-box";
    el.style.overflow = "auto";
    x.__animaH = Math.max(minH, el.offsetHeight || minH);
    el.style.height = x.__animaH + "px";

    const orig = x.computeSize;
    // ⚠️ **槽位要比 DOM 高一点点**（+16px）：textarea 有边框/内边距，
    //    两者取相等时底边会压住下一行（实测「阶段」被盖住 10~15px）。
    x.computeSize = function (width) {
        const s = orig ? orig.call(this, width) : [width, x.__animaH];
        return [s[0], Math.max(s[1] || 0, x.__animaH + 16)];
    };

    const sync = () => {
        const h = el.offsetHeight;
        if (!h || Math.abs(h - x.__animaH) < 2) return;
        x.__animaH = Math.max(minH, h);
        // DOM 高度和布局高度保持同一个值，避免任何一边"越界"
        el.style.height = x.__animaH + "px";
        const want = node.computeSize();
        node.setSize([Math.max(node.size[0], want[0]), Math.max(want[1], node.size[1])]);
        if (node.onResize) {
            try { node.onResize(node.size); } catch (e) { /* 忽略 */ }
        }
        app.graph.setDirtyCanvas(true, true);
    };
    for (const ev of ["mouseup", "pointerup", "touchend", "input"]) {
        el.addEventListener(ev, () => setTimeout(sync, 0));
    }
    try { new ResizeObserver(() => sync()).observe(el); } catch (e) { /* 老浏览器 */ }
}

/**
 * 用户改过的中文，**另存一份在 node.properties 上**。
 *
 * 为什么要另存：v1 实测过「一入队拓展框就空了」，后端拿到空值只好重新拓展，
 * 于是回来的是**未修改**的文案。只依赖控件值不可靠 —— 它会被别的东西清掉。
 * v2 里「中文tag框」更贵重（那是你逐个核对过的工作量），所以同样另存。
 */
function saveProp(node, key, v) {
    if (!node.properties) node.properties = {};
    node.properties[key] = v || "";
}

function getProp(node, key) {
    return (node.properties && node.properties[key]) || "";
}

/**
 * 序列化前把存下来的编辑写回控件。这是「修改后的文案常驻」的关键一步。
 * 只在"存过、且控件被清空了"时恢复；用户主动清空会存成 ""，不会误恢复。
 */
function restoreEdits() {
    const nodes = (app.graph && app.graph._nodes) || [];
    for (const n of nodes) {
        if (!n || !n.type || n.type.indexOf("AnimaPromptWriter") < 0) continue;
        for (const [name, key] of [[EXPAND, "animaExpanded"], [TAGS, "animaTags"]]) {
            const x = w(n, name);
            const keep = getProp(n, key);
            if (x && keep && x.value !== keep) x.value = keep;
        }
        // ★ 2026-10-31：**六块 + 整体框也走这条老路**。
        //   根因：老代码只持久化了「拓展框/中文tag框」，六块被 onConfigure 清掉后
        //   没有任何代码恢复 —— 这就是"同样是框，只有 tag 框留下了"的原因。
        for (const nm of ALL.concat([WHOLE])) {
            const x = w(n, nm);
            const keep2 = getProp(n, "animaSaved_" + nm);
            if (x && keep2 && String(x.value || "") !== keep2) x.value = keep2;
        }
    }
}

let hookedGraphToPrompt = false;

/**
 * 用户**真的动手改了**某个框时触发 fn。
 *
 * ⚠️ 只挂 `widget.callback` 是不够的 —— 踩过的坑：
 * ComfyUI 多数版本里，往 textarea 里打字只更新 `widget.value`，
 * **不调用 `widget.callback`**。
 *
 * ⚠️⚠️ 但**只监听 input 事件也是错的**：别的插件回写内容时会主动派发 input
 * （实测 prompt-assistant 的 UIToolkit.js 就是
 *  `inputEl.value = ...; dispatchEvent(new Event("input", {bubbles:true}))`），
 * 那会把"内容其实没变"误判成"用户改了"，于是清掉刚填好的框。
 * 所以判据是**值真的变了**（比较 __animaLast），而不是一个 writing 标志位
 * ——标志位只挡得住自己，挡不住别人的写入。
 */
function onUserEdit(node, name, fn) {
    const x = w(node, name);
    if (!x) return;
    if (x.__animaLast === undefined) x.__animaLast = x.value;
    const fire = () => {
        if (writing) return;
        const cur = x.value;
        if (cur === x.__animaLast) return;   // 值没变 -> 不是真编辑
        x.__animaLast = cur;
        fn();
    };
    const orig = x.callback;
    x.callback = function () {
        if (orig) orig.apply(this, arguments);
        fire();
    };
    const hook = () => {
        const el = x.inputEl ||
            (x.element && x.element.querySelector &&
             x.element.querySelector("textarea"));
        if (!el || el.__animaHooked) return !!el;
        el.__animaHooked = true;
        el.addEventListener("input", fire);
        return true;
    };
    if (!hook()) {
        let tries = 0;
        const timer = setInterval(() => {
            if (hook() || ++tries > 25) clearInterval(timer);
        }, 200);
    }
}

app.registerExtension({
    name: "Anima.PromptWriter",

    async beforeRegisterNodeDef(nodeType, nodeData) {
        if (nodeData.name !== "AnimaPromptWriter") return;
        const onCreated = nodeType.prototype.onNodeCreated;

        // 「下次启动时清」的开关 + 具体动作。
        // 为什么需要（用户 2026-10-16）：「任务完成后模型 offload，生成的缓存要在
        // 下一次启动 comfyui 时清掉，以免之前的内容影响后续的生成」。
        // 语义：**每个页面会话只清一次**（= 重启 ComfyUI / 刷新页面后的第一次），
        // 免得上一轮留下的拓展文和 tag 被当成这次的输入（尤其"拓展框非空就不再拓展"）。
        // 同一会话里后续加载的工作流**不再清**，否则会把你刚核对的内容也抹掉。
        let bootCleared = false;

        function clearStaleContent(node) {
            for (const nm of ALL.concat([EXPAND, TAGS])) clearWidget(node, nm);
            saveProp(node, "animaExpanded", "");
            saveProp(node, "animaTags", "");
            saveProp(node, "animaSavedDesc", "");
            const cn0 = w(node, CN);
            if (cn0) {
                cn0.value = "🧹 已清掉上一轮留下的内容（拓展框 / 中文tag框 / 六个输出框）。";
                cn0.__animaLast = cn0.value;
            }
        }

        /* ★ 2026-10-31 用户：切页面后六个框的内容会消失。
           根因：切页面/重载会走 onConfigure，而它无条件 clearStaleContent。
           改法：**只要「描述」没变**，就把上次的框内容原样恢复（含用户的修改）。 */
        const BOX_KEYS = ALL.concat([EXPAND, TAGS, CN]);

        function saveBoxes(node) {
            const d = w(node, "描述");
            saveProp(node, "animaSavedDesc", d ? String(d.value || "") : "");
            const obj = {};
            /* ★ 2026-10-31 用户定的编辑分级：
               一级=描述，二级=六框（可改）；**拓展框/中文tag框只做展示（改了立刻还原）**。 */
            try {
                for (const nm of [EXPAND, TAGS]) {
                    const x = w(node, nm);
                    if (!x || x.__animaReadOnly) continue;
                    const orig2 = x.callback;
                    x.callback = function () {
                        const r1 = orig2 ? orig2.apply(this, arguments) : undefined;
                        if (!writing) {
                            const keepRO = x.__animaLast;
                            if (keepRO !== undefined && String(x.value) !== String(keepRO)) {
                                x.value = keepRO;
                                const cnRO = w(node, CN);
                                if (cnRO) cnRO.value = "⛔ 这个框只做展示，改动不生效（请改上面的六框）。";
                            }
                        }
                        return r1;
                    };
                    x.__animaReadOnly = true;
                }
            } catch (e) { /* 忽略 */ }

            for (const nm of BOX_KEYS) {
                const x = w(node, nm);
                if (x) obj[nm] = String(x.value == null ? "" : x.value);
            }
            saveProp(node, "animaSavedBoxes", JSON.stringify(obj));
            // ★ 2026-10-31：**逐框也存一份** —— restoreEdits() 是按 key 逐框恢复的老路，
            //   六块必须跟「拓展框/中文tag框」走同一条路，否则切页面照样空。
            for (const nm of BOX_KEYS) {
                const x = w(node, nm);
                if (x) saveProp(node, "animaSaved_" + nm, String(x.value == null ? "" : x.value));
            }
        }

        function restoreBoxes(node) {
            let obj = {};
            try { obj = JSON.parse(getProp(node, "animaSavedBoxes") || "{}") || {}; } catch (e) { obj = {}; }
            let n = 0;
            for (const nm of BOX_KEYS) {
                if (!(nm in obj)) continue;
                const x = w(node, nm);
                if (!x) continue;
                const v = String(obj[nm] == null ? "" : obj[nm]);
                if (v && String(x.value || "") !== v) {
                    x.value = v;
                    x.__animaLast = v;
                    n++;
                }
            }
            return n;
        }

        // 工作流加载走 onConfigure（控件值在节点创建**之后**才灌进来）——
        // 这里再兜一次，保证"重启后的第一次加载"也清干净。
        const onConf = nodeType.prototype.onConfigure;
        nodeType.prototype.onConfigure = function () {
            const r = onConf ? onConf.apply(this, arguments) : undefined;
            const node = this;
            if (!bootCleared) {
                bootCleared = true;
                // ★ 描述没变 -> 恢复上次的框内容（含用户手改）；变了才清。
                const d = w(node, "描述");
                const cur = d ? String(d.value || "") : "";
                const saved = getProp(node, "animaSavedDesc");
                if (cur && saved && cur === saved) {
                    const n = restoreBoxes(node);
                    if (n) console.log("[anima] 已恢复上次的框内容（" + n + " 个框）");
                } else if (!saved) {
                    // 从来没跑过：不动任何框（用户可能手填了）
                } else {
                    clearStaleContent(node);
                }
            }
            return r;
        };

        nodeType.prototype.onNodeCreated = function () {
            const r = onCreated ? onCreated.apply(this, arguments) : undefined;
            const node = this;

            // ★ 2026-10-31 用户：切页面后六块又空了 —— 清空动作也在这里。
            //   和 onConfigure 一样：**描述没变就恢复**，变了才清。
            if (!bootCleared) {
                bootCleared = true;
                const d0 = w(node, "描述");
                const cur0 = d0 ? String(d0.value || "") : "";
                const saved0 = getProp(node, "animaSavedDesc");
                if (cur0 && saved0 && cur0 === saved0) { restoreBoxes(node); }
                else if (!saved0) { /* 没跑过，不动 */ }
                else { clearStaleContent(node); }
            }
            // 有些版本会在 onNodeCreated 之后才灌控件值 -> 再来一次（只补空框）
            setTimeout(function () {
                try {
                    const d1 = w(node, "描述");
                    const cur1 = d1 ? String(d1.value || "") : "";
                    const saved1 = getProp(node, "animaSavedDesc");
                    if (cur1 && saved1 && cur1 === saved1) restoreBoxes(node);
                } catch (e) { /* 忽略 */ }
            }, 400);

            // ★ 两个关键框加高，别让用户对着七行高的滚动条以为"内容丢了"
            makeTall(node, TAGS, 168);      // 中文tag框：核对闸门，20~40 行
            makeTall(node, EXPAND, 96);     // 拓展框
            // 六个块 + 整体框：**压小**（各 46px ≈ 2~3 行）——
            // 用户 2026-10-19：这几框内容短，占太多高度把下面的选项挤走了。
            for (const nm of ALL) makeTall(node, nm, 46);
            /* ★ 2026-10-31：框里**手改**也要存 —— 否则改完切页面就被"上次运行结果"覆盖。
               这里给每个框挂一个轻量 callback，只在用户改（writing=false）时存一次。 */
            try {
                for (const nm of BOX_KEYS) {
                    const x = w(node, nm);
                    if (!x || x.__animaSaveHooked) continue;
                    const orig = x.callback;
                    x.callback = function () {
                        const r0 = orig ? orig.apply(this, arguments) : undefined;
                        if (!writing) { try { saveBoxes(node); } catch (e) { /* 忽略 */ } }
                        return r0;
                    };
                    x.__animaSaveHooked = true;
                }
            } catch (e) { /* 忽略 */ }
            // 中文注释：**压到 ~3 行**（用户 2026-10-19："雷霆超大"）。
            // 它没设高度时 ComfyUI 会按内容撑开，而它有三千多字 -> 撑成一个巨框。
            // 内容长的时候用滚动条看，不占版面。
            makeTall(node, CN, 52);

            // ★ 描述框：**可拖动改高，且节点跟着长高**（否则会盖住下面的控件）
            makeResizable(node, "描述", 120);

            // ★ 思考开关：**阶段②锁定**（后端在阶段②一律不思考）
            applyThinkLock(node);

            // 中文注释框：只读，别让它被改
            const cn = w(node, CN);
            if (cn && cn.inputEl) {
                cn.inputEl.readOnly = true;
                cn.inputEl.style.opacity = "0.75";
            }

            // 描述一变：六个框 + 拓展 + 中文tag 全部作废（它们都对应旧描述）
            onUserEdit(node, "描述", () => {
                clearBoxes(node);
                saveProp(node, "animaExpanded", "");
                saveProp(node, "animaTags", "");
                clearWidget(node, EXPAND);
                clearWidget(node, TAGS);
                // ★ 描述一改 -> **自动回到阶段①**（用户 2026-10-19）。
                //   回到①只有两条路：① 你手动切；② 改这个输入框。
                //   理由：描述变了，阶段②的产物全部作废，回①重拆才对。
                const st = w(node, "阶段");
                if (st && String(st.value).indexOf("①") < 0) {
                    // ★ 2026-10-29：阶段选项改过名（旧值「①拆解成中文tag」已不存在）。
                    //   必须从**当前选项列表**里挑，不能写死字符串。
                    let pick = "①处理（tag＋中文）";
                    try {
                        const opts = (st.options && st.options.values) || [];
                        const hit = opts.find((o) => String(o).indexOf("①") === 0);
                        if (hit) pick = hit;
                    } catch (e) { /* 忽略 */ }
                    st.value = pick;
                    if (st.callback) st.callback(st.value);
                    onStageChanged(node);
                }
            });

            // 拓展框被改（用户 2026-10-16）：
            //   ❌ 旧行为 = 顺手把「中文tag框」也清了 —— 那是**你亲手核对过的工作量**，
            //      一改拓展就没了。用户报的就是这个 bug。
            //   ✅ 新行为 = 只清**输出框**（它们对应旧内容），tag 框原样保留，
            //      并在「中文注释」里写一句提醒：标签还是按**旧拓展**拆的。
            onUserEdit(node, EXPAND, () => {
                const ex = w(node, EXPAND);
                saveProp(node, "animaExpanded", ex ? ex.value : "");
                clearBoxes(node);                       // 只清六个块 + 整体框
                const cn = w(node, CN);
                if (cn) {
                    cn.value = "⚠️ 你改过「拓展框」，但「中文tag框」里的标签还是按**旧的拓展**拆出来的。\n"
                             + "   · 想按新拓展重拆：把「阶段」切到 ①拆解成中文tag 再执行一次\n"
                             + "     （「拓展框」非空时不会再重新拓展，直接按它拆）。\n"
                             + "   · 想直接跑：标签就是最终依据，阶段②只读「中文tag框」。";
                    cn.__animaLast = cn.value;
                }
            });

            // ★ 中文tag框被改：**只清空输出框**（保留你改的内容本身）
            //   这样你核对完直接跑阶段②，后端就会用你改过的版本重算，
            //   而不是命中"输出框非空就沿用"的复用路径把修改丢掉。
            onUserEdit(node, TAGS, () => {
                const t = w(node, TAGS);
                saveProp(node, "animaTags", t ? t.value : "");
                clearBoxes(node);
            });

            /* ★ 2026-10-31 用户："工作流一切，六框就丢了" ——
               原来 restoreEdits() 只在**排队时**（graphToPrompt）跑，界面一直是空的。
               这里补：加载后 / 定时 / 每次重绘前都恢复一次，并强刷画布。 */
            const restoreNow = function () {
                try {
                    restoreBoxes(node);
                    if (app.graph && app.graph.setDirtyCanvas) app.graph.setDirtyCanvas(true, true);
                } catch (e) { /* 忽略 */ }
            };
            setTimeout(restoreNow, 300);
            setTimeout(restoreNow, 1200);
            if (!window.animaRestoreTimer) {
                window.animaRestoreTimer = setInterval(function () {
                    try {
                        restoreEdits();
                        const g = app.graph;
                        if (g && g.setDirtyCanvas) g.setDirtyCanvas(true, true);
                    } catch (e) { /* 忽略 */ }
                }, 2000);
            }

            // 序列化前恢复存下来的编辑，只挂一次
            if (!hookedGraphToPrompt && app.graphToPrompt) {
                hookedGraphToPrompt = true;
                const origGTP = app.graphToPrompt;
                app.graphToPrompt = async function () {
                    try { restoreEdits(); } catch (e) { /* 忽略 */ }
                    return origGTP.apply(this, arguments);
                };
            }

            // 「阶段」切换：锁定/解锁思考 + 重排框的可见性
            const stageSel = w(node, "阶段");
            if (stageSel) {
                const origStage = stageSel.callback;
                stageSel.callback = function (v) {
                    if (origStage) origStage.apply(this, arguments);
                    onStageChanged(node);
                };
            }

            // 「输出来源」切换后也要重排 —— 整段/混合那两档的产物在「整体框」，
            // 不重排的话用户会以为"这两个模式没有输出"。
            const srcSel = w(node, "输出来源");
            if (srcSel) {
                const origSrc = srcSel.callback;
                srcSel.callback = function (v) {
                    if (origSrc) origSrc.apply(this, arguments);
                    applyMode(node);
                };
            }

            // 清空按钮：只清六个输出框，**保留「中文tag框」** ——
            // 于是再执行时阶段②会拿你核对过的 tag 重新查库，正是想要的行为。
            node.addWidget("button", "↻ 清空输出框重新生成", null, () => {
                clearBoxes(node);
                try { app.queuePrompt(0, 1); }
                catch (e) { try { app.queuePrompt(); } catch (e2) { /* 忽略 */ } }
            });

            // 释放显存：杀掉**残留**的 llama-server（只杀命令行里含当前所选模型的那些）。
            // 正常情况下节点跑完自己就 offload 了；这个按钮是给
            // 「ComfyUI 被强杀 / 上一次运行被中断」之后兜底用的。
            node.addWidget("button", "🧹 释放显存（清残留）", null, async () => {
                try {
                    const r = await fetch("/anima/free_vram", { method: "POST" });
                    const j = await r.json();
                    if (j.ok) {
                        alert(`已清理 ${j.killed} 个残留 llama-server\n` +
                              `空闲显存：${j.before_mb} MB -> ${j.free_mb} MB\n\n` +
                              `现在占着显存的进程：\n${j.apps || "（读不到）"}`);
                    } else {
                        alert("清理失败：" + (j.error || "未知错误"));
                    }
                } catch (e) {
                    alert("调用 /anima/free_vram 失败：" + e +
                          "\n（插件加载时接口可能没注册上，看 ComfyUI 控制台）");
                }
            });

            applyMode(node);
            return r;
        };

        const onExecuted = nodeType.prototype.onExecuted;
        nodeType.prototype.onExecuted = function (message) {
            if (onExecuted) onExecuted.apply(this, arguments);
            const node = this;
            const vals = (message && message.text) || [];
            // ★ 阶段①跑完 -> **自动切到阶段②**（用户 2026-10-19）。
            //   只单向：后端只在阶段①的回包里带 stage，切过去之后不会自己跳回来，
            //   除非用户手动把「阶段」改回 ①。
            try {
                const want = message && message.stage && message.stage[0];
                const st = w(node, "阶段");
                if (want && st && String(st.value) !== String(want)) {
                    st.value = want;
                    if (st.callback) st.callback(st.value);
                    onStageChanged(node);
                }
            } catch (e) { /* 忽略 */ }
            // 写入期间置位：这里的赋值不能触发"清空输出框"
            writing = true;
            try {
                const BLOCKS_WRITE = true;
                BLOCKS.forEach((name, i) => {
                    const x = w(node, name);
                    // ★ 2026-10-31 用户：\"六框内容消失\"的真凶就是这个 ——
                    //   后端在某些运行（阶段①、六框为准的短路）里返回**空块**，
                    //   这里却把空值写回去，等于每跑一次就把你的六框擦一遍。
                    //   规则：**后端给了非空内容才覆盖**，否则原样保留。
                    const v = vals[i];
                    if (x && v !== undefined && v !== null && String(v).trim() !== "") {
                        x.value = v;
                    }
                });
                const ow = w(node, WHOLE);
                // ⚠️ 这里的下标必须 = 「六个块的数量」。加了 ⑥镜头 之后
                //    整体输出排在第 7 位（下标 6）。写死这个数字是刻意的 ——
                //    它和后端 RETURN_NAMES 的顺序绑死，改动时两边一起改。
                // 整体框同理：**非空才覆盖**（空值保留旧内容，别擦掉用户的）
                if (ow && vals[6] !== undefined && String(vals[6]).trim() !== "") {
                    ow.value = vals[6];
                }
                const cn = w(node, CN);
                if (cn) {
                    cn.value = (message && message.cn && message.cn[0]) || "";
                    cn.__animaLast = cn.value;   // 同步"已知值"
                }
                // 拓展框：**用户改过的版本优先**（后端回传的可能是它重新拓展的结果）
                const ex = w(node, EXPAND);
                if (ex) {
                    const keep = getProp(node, "animaExpanded");
                    const e = (message && message.expanded && message.expanded[0]) || "";
                    if (keep) {
                        ex.value = keep;
                    } else if (e) {
                        ex.value = e;
                        saveProp(node, "animaExpanded", e);
                    }
                    ex.__animaLast = ex.value;
                }
                // ★ 中文tag框：**只有后端真的带了 tags 才写**（阶段①才带）。
                //   阶段②不带这个键 —— 那时绝不能清空，否则你核对的内容就没了。
                //   这里刻意用 `message.tags` 的存在性判断，而不是 `|| ""` 兜底。
                if (message && message.tags && message.tags.length) {
                    const tb = w(node, TAGS);
                    if (tb) {
                        tb.value = message.tags[0] || "";
                        tb.__animaLast = tb.value;
                        saveProp(node, "animaTags", tb.value);
                    }
                }
            } finally {
                writing = false;
            }
            // ★ 2026-10-31：把这一轮的框内容全部存进节点属性 ——
            //   切页面/重载走 onConfigure 时，只要「描述」没变就原样恢复。
            try { saveBoxes(node); } catch (e) { /* 忽略 */ }
            // **不要 setSize** —— 出完结果节点缩回去就是这个引起的。
            app.graph.setDirtyCanvas(true, true);
        };
    },
});
