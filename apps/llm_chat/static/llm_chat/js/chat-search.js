/* ============================================================
 * 联网搜索过程、来源与正文角标（阶段 5B）
 *
 * 后端 SSE 会推两种事件：
 *   {"tool_event": {type, step, kind, query, status, page, sources, error}}
 *   {"citations": [{type,url,title,start_index,end_index}, ...]}
 *
 * 角标口径：annotations 的 start_index / end_index 是「原始正文的 Unicode 码点下标」，
 * 不是 UTF-16 下标、也不是渲染后的 HTML 位置。所以做法是：
 *   把 <sup>[n]</sup> 直接插进**原始 markdown 文本**（按码点切），
 *   最后整段再跑一次 marked.parse —— 这样不会因为 markdown 语法被吃掉而错位。
 * 代码块 / 行内代码里的位置跳过，避免把代码弄脏。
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
            msgDiv._searchState = { steps: {}, order: [], sources: [], annotations: [] };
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
        if (ev.kind) cur.kind = ev.kind;                  // 以最后到达的为准
        if (ev.query && !cur.query) cur.query = ev.query;  // 先到的非空 query 保留
        if (ev.status) cur.status = ev.status;
        if (ev.error) cur.error = ev.error;

        if (ev.sources && ev.sources.length) addSources(msgDiv, ev.sources);
        if (ev.page && ev.page.url) addSources(msgDiv, [ev.page]);

        renderSteps(msgDiv);
        renderSources(msgDiv);
    }

    function onCitations(msgDiv, citations) {
        if (!msgDiv || !citations || !citations.length) return;
        const st = state(msgDiv);
        citations.forEach(function (a) {
            if (a && a.url) st.annotations.push(a);
        });
        addSources(msgDiv, citations);
        renderSources(msgDiv);
    }

    // 把 [n] 插进原始正文（码点下标），再整体重新渲染 markdown
    function applyCitations(msgDiv, rawText) {
        if (!msgDiv || !rawText) return;
        const st = state(msgDiv);
        const anns = st.annotations || [];
        if (!anns.length) return;
        const content = msgDiv.querySelector('.content');
        if (!content) return;

        const numByUrl = {};
        st.sources.forEach(function (s, i) { numByUrl[s.url] = i + 1; });

        const pts = Array.from(rawText);
        function toCp(utf16Idx) { return Array.from(rawText.slice(0, utf16Idx)).length; }

        // 代码块 / 行内代码区间（换算成码点下标）
        const ranges = [];
        let m;
        const fence = /```[\s\S]*?```/g;
        while ((m = fence.exec(rawText))) ranges.push([toCp(m.index), toCp(m.index + m[0].length)]);
        const tick = /`[^`\n]*`/g;
        while ((m = tick.exec(rawText))) ranges.push([toCp(m.index), toCp(m.index + m[0].length)]);
        function protectedAt(pos) {
            for (let i = 0; i < ranges.length; i++) {
                if (pos >= ranges[i][0] && pos < ranges[i][1]) return true;
            }
            return false;
        }

        const marks = [];
        const seen = {};
        anns.forEach(function (a) {
            const n = numByUrl[a.url];
            if (!n) return;
            let pos = (a.end_index != null) ? a.end_index : a.start_index;
            if (pos == null) return;
            pos = Math.max(0, Math.min(pts.length, pos));
            if (protectedAt(pos)) return;
            const key = pos + '|' + n;
            if (seen[key]) return;
            seen[key] = 1;
            marks.push({ pos: pos, n: n });
        });
        if (!marks.length) return;

        marks.sort(function (x, y) { return y.pos - x.pos; });   // 从后往前插，前面下标不漂移
        marks.forEach(function (mk) {
            pts.splice(mk.pos, 0, '<sup class="cite" data-n="' + mk.n + '">[' + mk.n + ']</sup>');
        });

        content.innerHTML = marked.parse(pts.join(''));
        if (window.hljs) {
            content.querySelectorAll('pre code').forEach(function (b) { hljs.highlightElement(b); });
        }
    }

    function restore(msgDiv, blocks, rawText) {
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
        if (rawText) applyCitations(msgDiv, rawText);
    }

    // 点角标 -> 打开对应来源
    document.addEventListener('click', function (ev) {
        const t = ev.target && ev.target.closest ? ev.target.closest('sup.cite') : null;
        if (!t) return;
        const n = parseInt(t.getAttribute('data-n'), 10);
        const msgDiv = t.closest('.message');
        const st = msgDiv ? state(msgDiv) : null;
        const src = st && st.sources[n - 1];
        if (src && src.url) window.open(src.url, '_blank', 'noopener');
    });

    window.ChatSearch = {
        onEvent: onEvent,
        onCitations: onCitations,
        applyCitations: applyCitations,
        restore: restore
    };
})();