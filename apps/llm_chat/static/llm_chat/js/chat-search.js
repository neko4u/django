/* ============================================================
 * 联网搜索过程与来源展示（阶段 5A）
 *
 * 后端 SSE 会推两种事件：
 *   {"tool_event": {type, step, kind, query, status, page, sources, error}}
 *       对应 DeepSeek 的 server_tool_event（call_started / call_completed）
 *   {"citations": [{type,url,title,start_index,end_index}, ...]}
 *       对应最后一个 chunk 里的 annotations
 *
 * 历史消息从 /messages/ 回来时带 blocks（server_tool_calls + annotations），
 * 用 ChatSearch.restore() 还原成同样的样子。
 *
 * 注意：这一步只把来源**列在正文下方**，不往正文里插角标。
 * 角标要按 Unicode 码点切正文，必须在 Markdown 终稿渲染后做，放到阶段 5B。
 * ============================================================ */
(function () {
    const KIND_LABEL = {
        search: '搜索',
        deep_search: '深度搜索',
        read_link: '阅读链接',
        image_search: '搜图',
        deep_image_search: '深度搜图'
    };

    function esc(s) {
        return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
            return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#039;' }[c];
        });
    }

    function hostOf(url) {
        try { return new URL(url).hostname.replace(/^www\./, ''); } catch (e) { return url; }
    }

    function state(msgDiv) {
        if (!msgDiv._searchState) {
            msgDiv._searchState = { steps: {}, order: [], sources: [] };
        }
        return msgDiv._searchState;
    }

    function ensurePanel(msgDiv) {
        let panel = msgDiv.querySelector('.search-panel');
        if (!panel) {
            panel = document.createElement('div');
            panel.className = 'search-panel';
            panel.innerHTML = '<div class="search-steps"></div><div class="search-sources"></div>';
            msgDiv.insertBefore(panel, msgDiv.firstChild);
        }
        return panel;
    }

    function addSources(msgDiv, list) {
        const st = state(msgDiv);
        const seen = {};
        st.sources.forEach(function (s) { seen[s.url] = true; });
        (list || []).forEach(function (s) {
            if (!s || !s.url || seen[s.url]) return;
            seen[s.url] = true;
            st.sources.push({ url: s.url, title: s.title || '' });
        });
        if (st.sources.length > 12) st.sources = st.sources.slice(0, 12);
    }

    function renderSteps(msgDiv) {
        const st = state(msgDiv);
        const box = ensurePanel(msgDiv).querySelector('.search-steps');
        if (!st.order.length) { box.style.display = 'none'; return; }
        box.style.display = '';
        box.innerHTML = st.order.map(function (key) {
            const s = st.steps[key];
            const label = KIND_LABEL[s.kind] || '联网';
            let target = s.query ? '：' + esc(s.query) : '';
            if (s.kind === 'read_link' && s.query) {
                try { target = '：' + esc(new URL(s.query).hostname.replace(/^www\./, '')); } catch (e) { /* 保持原样 */ }
            }

            const done = s.status && s.status !== 'in_progress' && s.status !== 'started';
            const err = s.error ? '<span class="err">' + esc(s.error) + '</span>' : '';
            return '<div class="search-step">'
                + '<span class="dot' + (done ? ' done' : '') + '"></span>'
                + '<span class="txt">' + label + target + '</span>'
                + err
                + '</div>';
        }).join('');
    }

    function renderSources(msgDiv) {
        const st = state(msgDiv);
        const box = ensurePanel(msgDiv).querySelector('.search-sources');
        if (!st.sources.length) { box.style.display = 'none'; return; }
        box.style.display = '';
        box.innerHTML = '<div class="src-title">参考来源（' + st.sources.length + '）</div>'
            + '<ol class="src-list">'
            + st.sources.map(function (s) {
                return '<li><a href="' + esc(s.url) + '" target="_blank" rel="noopener noreferrer">'
                    + esc(s.title || hostOf(s.url)) + '</a>'
                    + '<span class="src-host">' + esc(hostOf(s.url)) + '</span></li>';
            }).join('')
            + '</ol>';
    }

    function onEvent(msgDiv, ev) {
        if (!msgDiv || !ev) return;
        const st = state(msgDiv);
        const step = (ev.step == null ? 0 : ev.step);
        const key = 's' + step;          // 按 step 归并：call_started / call_completed 同一行

        if (!st.steps[key]) {
            st.steps[key] = { kind: '', query: '', status: '' };
            st.order.push(key);
        }
        const cur = st.steps[key];
        if (ev.kind) cur.kind = ev.kind;                 // 以最后到达的为准
        if (ev.query && !cur.query) cur.query = ev.query; // 先到的非空 query 保留
        if (ev.status) cur.status = ev.status;
        if (ev.error) cur.error = ev.error;

        if (ev.sources && ev.sources.length) addSources(msgDiv, ev.sources);
        if (ev.page && ev.page.url) addSources(msgDiv, [ev.page]);

        renderSteps(msgDiv);
        renderSources(msgDiv);
    }

    function onCitations(msgDiv, citations) {
        if (!msgDiv || !citations || !citations.length) return;
        addSources(msgDiv, citations);
        renderSources(msgDiv);
    }

    function restore(msgDiv, blocks) {
        if (!msgDiv || !blocks) return;
        (blocks.server_tool_calls || []).forEach(function (step) {
            (step.calls || []).forEach(function (call) {
                const action = call.action || {};
                onEvent(msgDiv, {
                    type: 'call_completed',
                    step: step.index == null ? 0 : step.index,
                    kind: call.kind || action.type || 'search',
                    query: action.query || action.url || '',
                    status: call.status || 'completed',
                    sources: call.sources || [],
                    page: call.page || null,
                    error: call.error || ''
                });
            });
        });
        if (blocks.annotations && blocks.annotations.length) {
            onCitations(msgDiv, blocks.annotations);
        }
    }

    window.ChatSearch = {
        onEvent: onEvent,
        onCitations: onCitations,
        restore: restore
    };
})();