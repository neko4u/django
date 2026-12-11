/* ============================================================
 * 参数面板 v2（阶段 3B）
 *
 * - 分组：模型 / 常用（联网搜索、Tavily、深度思考）/ 高级设置（可折叠）
 * - 改即存：change 入队 + 500ms 防抖 + rev 乐观锁 + 失败退避重试
 * - 发送时带 config_patch，服务端在同一事务里先落库再生成
 * - 「恢复默认设置」按钮：恢复出厂参数，不重置模型
 *
 * 说明：本文件必须在 chat.js 之后加载，它会覆盖同名的
 * buildParamsPanel() / loadConfig()，并提供发送用的三个小助手。
 * ============================================================ */

const PANEL_SAVE_DEBOUNCE_MS = 500;
const PANEL_SAVE_RETRY_DELAYS = [1000, 3000, 8000];

let panelModels = [];
let panelCaps = {};
let panelProvider = '';
let panelConvId = null;          // 面板当前对应的会话
let panelConfig = { rev: 0, data: {} };
let pendingPatch = {};           // 未落盘的改动（chat.js 发送时会取走）
let panelSaveTimer = null;
let panelSaveInFlight = null;
let panelRetryCount = 0;

/* ---------------- 小工具 ---------------- */

function panelToast(msg, type) {
    let box = document.getElementById('chat-toast');
    if (!box) {
        box = document.createElement('div');
        box.id = 'chat-toast';
        box.className = 'chat-toast';
        document.body.appendChild(box);
    }
    const item = document.createElement('div');
    item.className = 'chat-toast-item' + (type ? ' ' + type : '');
    item.textContent = msg;
    box.appendChild(item);
    setTimeout(function () {
        item.classList.add('out');
        setTimeout(function () { item.remove(); }, 320);
    }, 2600);
}

function panelSetSaveState(text, cls) {
    const el = document.getElementById('save-state');
    if (!el) return;
    el.textContent = text || '';
    el.className = 'save-state' + (cls ? ' ' + cls : '');
}

function panelCapsFor(modelName) {
    for (let i = 0; i < panelModels.length; i++) {
        if (panelModels[i].id === modelName) {
            return panelModels[i].capabilities || {};
        }
    }
    return {};
}

function panelProviderFor(modelName) {
    for (let i = 0; i < panelModels.length; i++) {
        if (panelModels[i].id === modelName) return panelModels[i].provider || '';
    }
    return '';
}

function panelSetVal(id, val) {
    const el = document.getElementById(id);
    if (el) el.value = val;
}

function panelSetNum(id, val, decimals) {
    panelSetVal(id, val);
    const label = document.getElementById(id + '-value');
    if (!label) return;
    if (val === null || val === undefined || val === '') { label.textContent = ''; return; }
    const num = Number(val);
    label.textContent = isNaN(num) ? String(val) : num.toFixed(decimals === undefined ? 1 : decimals);
}

function panelSetCheck(id, val) {
    const el = document.getElementById(id);
    if (el) el.checked = !!val;
}

/* ---------------- 面板骨架 ---------------- */

async function buildParamsPanel() {
    const container = document.getElementById('params-content');
    if (!container) return;

    try {
        const resp = await fetch('/chat/models/');
        if (resp.ok) panelModels = await resp.json();
    } catch (e) {
        console.error('获取模型列表失败', e);
    }
    if (!panelModels.length) {
        panelModels = [{ id: 'deepseek-v4-flash', name: 'deepseek-v4-flash', provider: '', capabilities: {} }];
    }

    const optionsHTML = panelModels.map(function (m) {
        return '<option value="' + m.id + '">' + escapeHtml(m.name || m.id) + '</option>';
    }).join('');

    const advancedOpen = localStorage.getItem('chat.advancedOpen') === '1';

    container.innerHTML = `
        <div class="param-group">
            <label>模型</label>
            <select id="model-select">${optionsHTML}</select>
        </div>

        <div class="param-section-title" id="common-title">常用</div>

        <div class="param-group param-group-inline" id="row-web-search">
            <label>联网搜索</label>
            <div class="toggle-switch">
                <input type="checkbox" id="web-search-toggle">
                <label for="web-search-toggle" class="toggle-label"></label>
            </div>
        </div>

        <div class="param-group param-group-inline" id="row-tavily">
            <label>Tavily 搜索</label>
            <div class="toggle-switch">
                <input type="checkbox" id="tavily-search-toggle">
                <label for="tavily-search-toggle" class="toggle-label"></label>
            </div>
        </div>

        <div class="param-group param-group-inline" id="row-thinking">
            <label>深度思考</label>
            <div class="toggle-switch">
                <input type="checkbox" id="thinking-toggle">
                <label for="thinking-toggle" class="toggle-label"></label>
            </div>
        </div>

        <div class="param-section-title param-section-toggle" id="advanced-title">
            <span>高级设置</span>
            <span class="badge" id="advanced-badge" style="display:none;">由服务端接管</span>
            <span class="caret" id="advanced-caret">${advancedOpen ? '▾' : '▸'}</span>
        </div>

        <div id="advanced-body" style="display:${advancedOpen ? 'block' : 'none'};">
            <div class="param-group">
                <label>Temperature</label>
                <input type="range" id="temperature" min="0" max="2" step="0.1">
                <span class="range-value" id="temperature-value">1.0</span>
            </div>
            <div class="param-group">
                <label>Top P</label>
                <input type="range" id="top_p" min="0" max="1" step="0.05">
                <span class="range-value" id="top_p-value">1.0</span>
            </div>
            <div class="param-group">
                <label>Presence Penalty</label>
                <input type="range" id="presence_penalty" min="0" max="2" step="0.1">
                <span class="range-value" id="presence_penalty-value">0.0</span>
            </div>
            <div class="param-group">
                <label>Frequency Penalty</label>
                <input type="range" id="frequency_penalty" min="0" max="2" step="0.1">
                <span class="range-value" id="frequency_penalty-value">0.0</span>
            </div>
            <div class="param-group">
                <label>Max Tokens</label>
                <input type="number" id="max_tokens" min="1" max="65536" step="1">
                <span class="range-value" id="max_tokens-value">8192</span>
            </div>
            <div class="param-group param-group-inline" id="row-safety">
                <label>安全校验</label>
                <div class="toggle-switch">
                    <input type="checkbox" id="safety-toggle">
                    <label for="safety-toggle" class="toggle-label"></label>
                </div>
            </div>
        </div>

        <div class="panel-footer">
            <span class="save-state" id="save-state"></span>
            <button type="button" class="btn-reset" id="reset-btn">恢复默认设置</button>
        </div>
    `;

    panelBindEvents();
    panelUpdateVisibility();
    panelUpdateDisabled();
}

function panelBindEvents() {
    const select = document.getElementById('model-select');
    if (select) {
        select.addEventListener('change', function () {
            // 换模型：先按本地能力位刷新 UI，再入队保存（服务端会再归一化一次）
            panelCaps = panelCapsFor(select.value);
            panelProvider = panelProviderFor(select.value);
            panelUpdateVisibility();
            panelUpdateDisabled();
            panelMarkDirty('model_name', select.value);
        });
    }

    ['temperature', 'top_p', 'presence_penalty', 'frequency_penalty'].forEach(function (id) {
        const el = document.getElementById(id);
        if (!el) return;
        el.addEventListener('input', function () {
            const label = document.getElementById(id + '-value');
            if (label) label.textContent = el.value;
        });
        el.addEventListener('change', function () {
            panelMarkDirty(id, parseFloat(el.value));
        });
    });

    const maxTokens = document.getElementById('max_tokens');
    if (maxTokens) {
        maxTokens.addEventListener('input', function () {
            const label = document.getElementById('max_tokens-value');
            if (label) label.textContent = maxTokens.value;
        });
        maxTokens.addEventListener('change', function () {
            panelMarkDirty('max_tokens', parseInt(maxTokens.value, 10) || 8192);
        });
    }

    const webSearch = document.getElementById('web-search-toggle');
    if (webSearch) {
        webSearch.addEventListener('change', function () {
            if (webSearch.checked) {
                const tavily = document.getElementById('tavily-search-toggle');
                if (tavily && tavily.checked) {
                    tavily.checked = false;
                    panelMarkDirty('tavily_search_enabled', false);
                    panelToast('已切换到原生联网搜索（两种联网不能同时开）');
                }
            }
            panelMarkDirty('web_search_enabled', webSearch.checked);
            panelUpdateDisabled();
        });
    }

    const tavily = document.getElementById('tavily-search-toggle');
    if (tavily) {
        tavily.addEventListener('change', function () {
            if (tavily.checked) {
                const ws = document.getElementById('web-search-toggle');
                if (ws && ws.checked) {
                    ws.checked = false;
                    panelMarkDirty('web_search_enabled', false);
                    panelToast('已切换到 Tavily 搜索（两种联网不能同时开）');
                }
            }
            panelMarkDirty('tavily_search_enabled', tavily.checked);
            panelUpdateDisabled();
        });
    }

    const thinking = document.getElementById('thinking-toggle');
    if (thinking) {
        thinking.addEventListener('change', function () {
            panelMarkDirty('thinking_enabled', thinking.checked);
        });
    }

    const safety = document.getElementById('safety-toggle');
    if (safety) {
        safety.addEventListener('change', function () {
            panelMarkDirty('safety_check_enabled', safety.checked);
            panelUpdateDisabled();
        });
    }

    const advTitle = document.getElementById('advanced-title');
    if (advTitle) {
        advTitle.addEventListener('click', function () {
            const body = document.getElementById('advanced-body');
            const caret = document.getElementById('advanced-caret');
            if (!body) return;
            const open = body.style.display !== 'none';
            body.style.display = open ? 'none' : 'block';
            if (caret) caret.textContent = open ? '▸' : '▾';
            localStorage.setItem('chat.advancedOpen', open ? '0' : '1');
        });
    }

    const resetBtn = document.getElementById('reset-btn');
    if (resetBtn) resetBtn.addEventListener('click', panelResetConfig);
}

/* ---------------- 显隐 / 置灰 ---------------- */

function panelUpdateVisibility() {
    const show = function (id, on) {
        const el = document.getElementById(id);
        if (el) el.style.display = on ? '' : 'none';
    };
    const hasCommon = !!(panelCaps.native_web_search || panelCaps.tavily || panelCaps.thinking);
    show('row-web-search', !!panelCaps.native_web_search);
    show('row-tavily', !!panelCaps.tavily);
    show('row-thinking', !!panelCaps.thinking);
    show('common-title', hasCommon);
    // 安全校验是 DeepSeek 服务端能力，其他 provider 不显示
    show('row-safety', panelProvider === 'DeepSeek');
}

function panelUpdateDisabled() {
    const data = panelConfig.data || {};
    // 原生联网 / 安全校验开启时，采样参数由服务端决定（见 DeepSeek 文档「被忽略的参数」）
    const takeover = !!data.web_search_enabled || !!data.safety_check_enabled;
    const perms = userPermissions || {};
    const permMap = {
        temperature: perms.can_set_temperature,
        top_p: perms.can_set_top_p,
        presence_penalty: perms.can_set_presence_penalty,
        frequency_penalty: perms.can_set_frequency_penalty,
        max_tokens: perms.can_set_max_tokens
    };

    Object.keys(permMap).forEach(function (id) {
        const el = document.getElementById(id);
        if (!el) return;
        const blocked = !permMap[id] || (takeover && id !== 'max_tokens');
        el.disabled = blocked;
    });

    const badge = document.getElementById('advanced-badge');
    if (badge) badge.style.display = takeover ? '' : 'none';
}

/* ---------------- 读写配置 ---------------- */

function panelApplyConfig(config) {
    if (!config) return;
    panelConfig.data = Object.assign({}, config);
    panelConfig.rev = config.rev || 0;

    panelSetVal('model-select', config.model_name);
    panelCaps = panelCapsFor(config.model_name);
    panelProvider = panelProviderFor(config.model_name);

    panelSetNum('temperature', config.temperature, 1);
    panelSetNum('top_p', config.top_p, 2);
    panelSetNum('presence_penalty', config.presence_penalty, 1);
    panelSetNum('frequency_penalty', config.frequency_penalty, 1);
    panelSetNum('max_tokens', config.max_tokens, 0);

    panelSetCheck('web-search-toggle', config.web_search_enabled);
    panelSetCheck('tavily-search-toggle', config.tavily_search_enabled);
    panelSetCheck('thinking-toggle', config.thinking_enabled);
    panelSetCheck('safety-toggle', config.safety_check_enabled);

    panelUpdateVisibility();
    panelUpdateDisabled();
}

async function loadConfig(conversationId) {
    if (!conversationId) return;

    const switched = (panelConvId !== conversationId);
    if (switched) {
        // 切会话前，把上一个会话未落盘的改动先发出去（用旧 id，别串味）
        if (panelConvId && Object.keys(pendingPatch).length) {
            panelFlushSave(panelConvId);
        }
        pendingPatch = {};
        panelRetryCount = 0;
    }
    // 同一会话的刷新（例如发送后对齐 rev）不清空未落盘的改动

    panelConvId = conversationId;

    try {
        const resp = await fetch('/chat/' + conversationId + '/config/');
        if (!resp.ok) return;
        const config = await resp.json();
        if (!config || config.error) return;
        if (panelConvId !== conversationId) return;   // 期间又切走了
        panelApplyConfig(config);
        panelSetSaveState('已保存', 'ok');
    } catch (e) {
        console.error('读取配置失败', e);
    }
}

function panelMarkDirty(field, value) {
    if (!panelConvId) return;                 // 没有会话不发请求（空态时面板本来就隐藏）
    pendingPatch[field] = value;
    if (panelConfig.data) panelConfig.data[field] = value;
    panelSetSaveState('未保存', 'dirty');
    panelScheduleSave(PANEL_SAVE_DEBOUNCE_MS);
}

function panelScheduleSave(delay) {
    if (panelSaveTimer) clearTimeout(panelSaveTimer);
    panelSaveTimer = setTimeout(function () { panelFlushSave(); }, delay || PANEL_SAVE_DEBOUNCE_MS);
}

async function panelFlushSave(targetConvId) {
    const convId = targetConvId || panelConvId;
    if (!convId) return true;
    if (!Object.keys(pendingPatch).length) return true;
    if (panelSaveInFlight) return panelSaveInFlight;

    const patch = Object.assign({}, pendingPatch);
    const keys = Object.keys(patch);
    panelSaveTimer = null;
    panelSetSaveState('保存中…', 'saving');

    panelSaveInFlight = (async function () {
        try {
            const resp = await fetch('/chat/' + convId + '/config/update/', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ patch: patch, rev: panelConfig.rev })
            });

            if (resp.status === 409) {
                const data = await resp.json().catch(function () { return {}; });
                if (convId === panelConvId && data.config) panelApplyConfig(data.config);
                pendingPatch = {};
                panelRetryCount = 0;
                panelSetSaveState('已在别处修改，已刷新', 'warn');
                panelToast('配置已在别处修改，已为你刷新', 'warn');
                return true;
            }
            if (!resp.ok) throw new Error('save failed: ' + resp.status);

            const data = await resp.json();
            keys.forEach(function (k) {
                if (pendingPatch[k] === patch[k]) delete pendingPatch[k];
            });
            panelRetryCount = 0;
            if (convId === panelConvId) panelApplyConfig(data.config);

            const left = Object.keys(pendingPatch).length;
            panelSetSaveState(left ? '未保存' : '已保存', left ? 'dirty' : 'ok');
            return true;
        } catch (e) {
            const idx = Math.min(panelRetryCount, PANEL_SAVE_RETRY_DELAYS.length - 1);
            const delay = PANEL_SAVE_RETRY_DELAYS[idx];
            panelRetryCount += 1;
            if (panelRetryCount <= PANEL_SAVE_RETRY_DELAYS.length) {
                panelSetSaveState('未保存（重试中）', 'dirty');
                panelScheduleSave(delay);
            } else {
                panelSetSaveState('未保存（点按钮重试）', 'dirty');
                const btn = document.getElementById('reset-btn');
                if (btn) {
                    btn.dataset.retry = '1';
                    btn.textContent = '重试保存';
                }
            }
            return false;
        } finally {
            panelSaveInFlight = null;
        }
    })();

    return panelSaveInFlight;
}

/* ---------------- 恢复默认 ---------------- */

async function panelResetConfig() {
    const btn = document.getElementById('reset-btn');
    if (btn && btn.dataset.retry === '1') {
        delete btn.dataset.retry;
        btn.textContent = '恢复默认设置';
        panelRetryCount = 0;
        panelFlushSave();
        return;
    }

    if (!panelConvId) return;
    if (btn) btn.disabled = true;
    try {
        const resp = await fetch('/chat/' + panelConvId + '/config/reset/', { method: 'POST' });
        if (!resp.ok) throw new Error('reset failed: ' + resp.status);
        const data = await resp.json();
        pendingPatch = {};
        panelApplyConfig(data.config);
        panelSetSaveState('已保存', 'ok');
        panelToast('已恢复默认设置');
    } catch (e) {
        panelToast('恢复默认设置失败，请重试', 'warn');
    } finally {
        if (btn) btn.disabled = false;
    }
}

/* ---------------- 给 chat.js 的发送链路用 ---------------- */

function takeConfigPatchForSend() {
    const keys = Object.keys(pendingPatch);
    if (!keys.length) return null;
    const patch = {};
    keys.forEach(function (k) { patch[k] = pendingPatch[k]; });
    return patch;
}

function getConfigRev() {
    return panelConfig.rev;
}

function onConfigConflict(payload) {
    pendingPatch = {};
    if (payload && payload.config) panelApplyConfig(payload.config);
    panelSetSaveState('已在别处修改，已刷新', 'warn');
    panelToast('配置已在别处修改，已刷新，请重新发送', 'warn');
}

function onSendSucceededWithPatch() {
    pendingPatch = {};
    panelSetSaveState('已保存', 'ok');
    // 服务端 rev 已经变了，重新拉一次对齐（不影响正在进行的流）
    if (panelConvId) loadConfig(panelConvId);
}

/* 关页面前兜一枪：用 keepalive 把没落盘的改动发出去 */
window.addEventListener('pagehide', function () {
    if (!panelConvId || !Object.keys(pendingPatch).length) return;
    try {
        fetch('/chat/' + panelConvId + '/config/update/', {
            method: 'POST',
            keepalive: true,
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ patch: pendingPatch, rev: panelConfig.rev })
        });
    } catch (e) { /* 忽略 */ }
});
