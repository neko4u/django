let currentConversationId = null;
let isStreaming = false;
let abortController = null;
let userPermissions = {};
let activeStreamConversationId = null;
let streamAbortControllers = {};
let userScrolledUp = false;
let scrollToBottomBtn = null;


document.addEventListener('DOMContentLoaded', () => {
    setHasConversation(false);
    checkPermissions();
    setupEventListeners();
    loadConversations();
});


async function checkPermissions() {
    try {
        const resp = await fetch('/chat/permissions/');
        if (!resp.ok) throw new Error('权限检查失败');
        const data = await resp.json();
        userPermissions = data;
        if (!userPermissions.can_access_chat) {
            document.body.innerHTML = '<div style="color: var(--text-primary); text-align: center; margin-top: 100px;">您无权使用聊天功能</div>';
            return;
        }
        buildParamsPanel();
    } catch (e) {
        console.error('权限检查失败:', e);
    }
}

function setupEventListeners() {
    document.getElementById('new-chat-btn').addEventListener('click', createNewConversation);
    const emptyNewChatBtn = document.getElementById('empty-new-chat');
    if (emptyNewChatBtn) emptyNewChatBtn.addEventListener('click', createNewConversation);
    document.getElementById('send-btn').addEventListener('click', sendMessage);
    document.getElementById('stop-btn').addEventListener('click', stopGeneration);
    document.getElementById('toggle-sidebar').addEventListener('click', toggleSidebar);
    document.getElementById('toggle-params').addEventListener('click', toggleParams);
    scrollToBottomBtn = document.getElementById('scroll-to-bottom-btn');

    if (scrollToBottomBtn) {
        scrollToBottomBtn.addEventListener('click', () => {
            const chatEl = document.getElementById('chat-messages');
            chatEl.scrollTop = chatEl.scrollHeight;
            userScrolledUp = false;
            scrollToBottomBtn.style.display = 'none';
        });
    }
    const chatMessages = document.getElementById('chat-messages');
    chatMessages.addEventListener('scroll', () => {
        const threshold = 50; // 容差像素
        const isAtBottom = chatMessages.scrollHeight - chatMessages.scrollTop - chatMessages.clientHeight < threshold;
        userScrolledUp = !isAtBottom;
        if (scrollToBottomBtn) {
            scrollToBottomBtn.style.display = userScrolledUp ? 'block' : 'none';
        }
    });
    const textarea = document.getElementById('user-input');
    textarea.addEventListener('keydown', (e) => {
        if (e.key === 'Enter' && !e.shiftKey) {
            e.preventDefault();
            sendMessage();
        }
    });
}

function toggleSidebar() {
    document.getElementById('sidebar').classList.toggle('collapsed');
}

function toggleParams() {
    const panel = document.getElementById('params-panel');
    panel.classList.toggle('collapsed');
    const btn = document.getElementById('toggle-params');
    if (panel.classList.contains('collapsed')) {
        btn.innerHTML = '▶';
        btn.title = '展开面板';
    } else {
        btn.innerHTML = '◀';
        btn.title = '隐藏面板';
    }
}

async function loadConversations() {
    const resp = await fetch('/chat/list/');
    const conversations = await resp.json();
    const listEl = document.getElementById('conversation-list');
    listEl.innerHTML = '';
    conversations.forEach(conv => {
        const item = document.createElement('div');
        item.className = 'conversation-item';
        item.dataset.id = conv.id;
        item.innerHTML = `
            <div class="conversation-info">
                <div class="conversation-title">${escapeHtml(conv.title)}</div>
                <div class="conversation-time">${formatDate(conv.updated_at)}</div>
            </div>
            <button class="conversation-delete" title="删除对话">✕</button>
        `;
        item.querySelector('.conversation-info').addEventListener('click', () => loadConversation(conv.id));
        item.querySelector('.conversation-title').addEventListener('dblclick', (e) => {
            e.stopPropagation();
            renameConversation(conv.id, item.querySelector('.conversation-title'));
        });
        item.querySelector('.conversation-delete').addEventListener('click', (e) => {
            e.stopPropagation();
            deleteConversation(conv.id);
        });
        listEl.appendChild(item);
    });
}

async function loadConversation(id) {
    showLoading();
    currentConversationId = id;
    document.querySelectorAll('.conversation-item').forEach(el => el.classList.remove('active'));
    const activeItem = document.querySelector(`.conversation-item[data-id="${id}"]`);
    if (activeItem) activeItem.classList.add('active');

    const resp = await fetch(`/chat/${id}/messages/`);
    const data = await resp.json();
    const messages = data.messages;
    const chatEl = document.getElementById('chat-messages');
    chatEl.innerHTML = '';
    messages.forEach(msg => {
        const el = addMessageToUI(msg.role, msg.content);
        if (msg.role === 'assistant' && msg.reasoning_content) {
            addThinkingBlock(el, msg.reasoning_content, false);
        }
        // 历史消息里的服务端工具块（搜索过程 + 来源 + 正文角标）一并还原
        if (msg.role === 'assistant' && msg.blocks && window.ChatSearch) {
            window.ChatSearch.restore(el, msg.blocks, msg.content);
        }
    });

    chatEl.scrollTop = chatEl.scrollHeight;

    userScrolledUp = false;
    if (scrollToBottomBtn) scrollToBottomBtn.style.display = 'none';

    if (data.is_generating) {
        activeStreamConversationId = id;
        addMessageToUI('assistant', '思考中...');
    } else {
        if (activeStreamConversationId === id) activeStreamConversationId = null;
    }
    updateSendButton();

    loadConfig(id);
    setHasConversation(true);
    hideLoading();
}


/**
 * 有会话 -> 显示消息区/输入区/参数面板，隐藏空态
 * 无会话 -> 反过来（进入页面、删掉当前会话时）
 */
function setHasConversation(has) {
    const empty = document.getElementById('empty-state');
    const msgs = document.getElementById('chat-messages');
    const inputArea = document.getElementById('chat-input-area');
    const panel = document.getElementById('params-panel');
    const scrollBtn = document.getElementById('scroll-to-bottom-btn');
    if (empty) empty.style.display = has ? 'none' : 'flex';
    if (msgs) msgs.style.display = has ? '' : 'none';
    if (inputArea) inputArea.style.display = has ? '' : 'none';
    if (panel) panel.style.display = has ? '' : 'none';
    if (scrollBtn && !has) scrollBtn.style.display = 'none';
}

function updateSendButton() {
    const sendBtn = document.getElementById('send-btn');
    const stopBtn = document.getElementById('stop-btn');
    if (currentConversationId && activeStreamConversationId === currentConversationId) {
        sendBtn.style.display = 'none';
        stopBtn.style.display = 'inline-block';
    } else {
        sendBtn.style.display = 'inline-block';
        stopBtn.style.display = 'none';
    }
}

async function createNewConversation() {
    showLoading();
    const resp = await fetch('/chat/new/', { method: 'POST' });
    const data = await resp.json();
    if (data.conversation_id) {
        await loadConversations();
        loadConversation(data.conversation_id);
    }
    hideLoading();
}

async function deleteConversation(id) {
    if (!confirm('确定要删除这个对话吗？')) return;
    showLoading();
    await fetch(`/chat/${id}/delete/`, { method: 'DELETE' });
    if (currentConversationId === id) {
        currentConversationId = null;
        document.getElementById('chat-messages').innerHTML = '';
        setHasConversation(false);
    }
    loadConversations();
    hideLoading();
}

async function renameConversation(id, titleElement) {
    const oldTitle = titleElement.innerText;
    const input = document.createElement('input');
    input.value = oldTitle;
    input.style.width = '100%';
    input.style.padding = '2px';
    input.className = 'rename-input';
    titleElement.replaceWith(input);
    input.focus();
    input.addEventListener('blur', async () => {
        const newTitle = input.value.trim();
        if (newTitle && newTitle !== oldTitle) {
            await fetch(`/chat/${id}/rename/`, {
                method: 'PATCH',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ title: newTitle }),
            });
        }
        loadConversations();
    });
    input.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') input.blur();
    });
}

async function sendMessage() {
    const textarea = document.getElementById('user-input');
    const message = textarea.value.trim();
    if (!message) return;
    
    // 固化当前会话 ID，防止切换时污染
    let sendingConversationId = currentConversationId;

    // 如果目标会话正在生成，禁止重复发送
    if (activeStreamConversationId === sendingConversationId) return;

    // 若无会话，新建一个
    if (!sendingConversationId) {
        const resp = await fetch('/chat/new/', { method: 'POST' });
        const data = await resp.json();
        if (!data.conversation_id) {
            toast('创建新对话失败，请刷新页面重试', 'error');
            return;
        }
        sendingConversationId = data.conversation_id;
        currentConversationId = sendingConversationId;
        await loadConversations();
        document.querySelectorAll('.conversation-item').forEach(el => el.classList.remove('active'));
        const newItem = document.querySelector(`.conversation-item[data-id="${sendingConversationId}"]`);
        if (newItem) newItem.classList.add('active');
    }

    textarea.value = '';

    // 添加用户消息和占位 assistant 消息
    addMessageToUI('user', message);
    addMessageToUI('assistant', '思考中...');
    const chatEl = document.getElementById('chat-messages');
    chatEl.scrollTop = chatEl.scrollHeight;

    userScrolledUp = false;
    // 标记该会话为生成中
    activeStreamConversationId = sendingConversationId;
    updateSendButton();

    const abortController = new AbortController();
    streamAbortControllers[sendingConversationId] = abortController;

    let assistantContent = '';
    let assistantReasoning = '';

    try {
        // 发送时把未落盘的配置一起带上：服务端在同一事务里先落库再生成，
        // 保证「页面显示的参数」= 「这次生成实际用的参数」= 「库里存的参数」
        const patchForSend = (typeof takeConfigPatchForSend === 'function') ? takeConfigPatchForSend() : null;
        const revForSend = (typeof getConfigRev === 'function') ? getConfigRev() : undefined;

        const response = await fetch(`/chat/${sendingConversationId}/send/`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                message: message,
                config_patch: patchForSend,
                rev: revForSend,
            }),
            signal: abortController.signal,
        });

        if (response.status === 409) {
            const data = await response.json().catch(function () { return {}; });
            if (typeof onConfigConflict === 'function') onConfigConflict(data);
            throw new Error('配置冲突');
        }

        if (!response.ok) throw new Error('请求失败');

        if (patchForSend && typeof onSendSucceededWithPatch === 'function') onSendSucceededWithPatch();


        const reader = response.body.getReader();
        const decoder = new TextDecoder();
        let buffer = '';

        while (true) {
            const { done, value } = await reader.read();
            if (done) break;
            buffer += decoder.decode(value, { stream: true });
            const lines = buffer.split('\n');
            buffer = lines.pop();
            for (const line of lines) {
                if (line.startsWith('data: ')) {
                    const jsonStr = line.slice(6);
                    try {
                        const data = JSON.parse(jsonStr);
                        // 错误处理
                        if (data.error) {
                            if (currentConversationId === sendingConversationId) {
                                const chatEl = document.getElementById('chat-messages');
                                const lastAssistant = chatEl.querySelector('.message.assistant:last-child .content');
                                if (lastAssistant) lastAssistant.innerHTML = `<span style="color:var(--danger);">${escapeHtml(data.error)}</span>`;
                                if (!userScrolledUp) {
                                    chatEl.scrollTop = chatEl.scrollHeight;
                                }
                            }
                            throw new Error(data.error);
                        }
                        // 服务端要求清屏（DSML 文本被转成工具调用，等真正的回答）
                        if (data.reset && currentConversationId === sendingConversationId) {
                            assistantContent = '';
                            const chatEl = document.getElementById('chat-messages');
                            const lastAssistant = chatEl.querySelector('.message.assistant:last-child .content');
                            if (lastAssistant) lastAssistant.innerHTML = '';
                        }
                        // 用户停止
                        if (data.stopped) {

                            if (currentConversationId === sendingConversationId) {
                                const chatEl = document.getElementById('chat-messages');
                                const lastAssistant = chatEl.querySelector('.message.assistant:last-child .content');
                                if (lastAssistant) lastAssistant.innerHTML += '<br><span style="color:var(--danger);">已停止生成</span>';
                            }
                            break;
                        }
                        // 深度思考（流式展开，回答结束后折叠）
                        if (data.reasoning) {
                            assistantReasoning += data.reasoning;
                            if (currentConversationId === sendingConversationId) {
                                const msgDiv = document.querySelector('#chat-messages .message.assistant:last-child');
                                if (msgDiv) addThinkingBlock(msgDiv, assistantReasoning, true);
                            }
                        }
                        // 正常内容流
                        if (data.content) {

                            assistantContent += data.content;
                            // 仅当用户正在查看该会话时才更新 UI
                            if (currentConversationId === sendingConversationId) {
                                const chatEl = document.getElementById('chat-messages');
                                const lastAssistant = chatEl.querySelector('.message.assistant:last-child .content');
                                if (lastAssistant) {
                                    lastAssistant.innerHTML = marked.parse(assistantContent);
                                    document.querySelectorAll('pre code').forEach(block => hljs.highlightElement(block));
                                    if (!userScrolledUp) {
                                        chatEl.scrollTop = chatEl.scrollHeight;
                                    }
                                }
                            }
                        }
                        // 服务端工具（原生联网 / 读链接）：进度与来源
                        if ((data.tool_event || data.citations) && window.ChatSearch
                                && currentConversationId === sendingConversationId) {
                            const msgDiv = document.querySelector('#chat-messages .message.assistant:last-child');
                            if (msgDiv) {
                                if (data.tool_event) window.ChatSearch.onEvent(msgDiv, data.tool_event);
                                if (data.citations) {
                                    window.ChatSearch.onCitations(msgDiv, data.citations);
                                    // 角标要等正文完整后按「码点下标」插进原始 markdown 再重渲染
                                    window.ChatSearch.applyCitations(msgDiv, assistantContent);
                                }

                            }
                        }
                        // 需要自动生成标题
                        if (data.need_title) {

                            generateTitle(sendingConversationId);
                        }
                    } catch (e) {
                        // 忽略 JSON 解析错误或内部抛出的中断信号
                    }
                }
            }
        }
    } catch (err) {
        // 网络错误或请求中断
        if (err.name !== 'AbortError' && currentConversationId === sendingConversationId) {
            const chatEl = document.getElementById('chat-messages');
            const lastAssistant = chatEl.querySelector('.message.assistant:last-child .content');
            if (lastAssistant) lastAssistant.innerHTML = '<span style="color:var(--danger);">网络错误，请重试</span>';
        }
    } finally {
        // 生成结束：把深度思考折叠起来
        if (currentConversationId === sendingConversationId) {
            const box = document.querySelector('#chat-messages .message.assistant:last-child .thinking-block');
            if (box) box.open = false;
        }
        // 清理状态，使用固化的会话 ID

        delete streamAbortControllers[sendingConversationId];
        if (activeStreamConversationId === sendingConversationId) {
            activeStreamConversationId = null;
        }
        updateSendButton();
    }
}

async function stopGeneration() {
    const convoId = currentConversationId;
    if (!convoId) return;

    if (streamAbortControllers[convoId]) {
        streamAbortControllers[convoId].abort();
        delete streamAbortControllers[convoId];
    }

    await fetch('/chat/stop/', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ conversation_id: currentConversationId }),
    });
    if (activeStreamConversationId === convoId) {
        activeStreamConversationId = null;
    }
    updateSendButton();
}

async function generateTitle(conversationId) {
    const resp = await fetch(`/chat/${conversationId}/generate_title/`, { method: 'POST' });
    const data = await resp.json();
    if (data.title) loadConversations();
}

// 深度思考折叠块（流式时展开，结束后折叠；历史消息默认折叠）
function addThinkingBlock(msgDiv, text, open) {
    let box = msgDiv.querySelector('.thinking-block');
    if (!box) {
        box = document.createElement('details');
        box.className = 'thinking-block';
        const sum = document.createElement('summary');
        sum.textContent = '深度思考';
        const body = document.createElement('div');
        body.className = 'thinking-body';
        box.appendChild(sum);
        box.appendChild(body);
        const content = msgDiv.querySelector('.content');
        if (content) msgDiv.insertBefore(box, content); else msgDiv.appendChild(box);
    }
    box.querySelector('.thinking-body').textContent = text || '';
    box.open = !!open;
    return box;
}

function addMessageToUI(role, content) {
    const chatEl = document.getElementById('chat-messages');
    const msgDiv = document.createElement('div');
    msgDiv.className = `message ${role}`;
    if (content) {
        msgDiv.innerHTML = `<div class="content">${role === 'assistant' ? marked.parse(content) : escapeHtml(content)}</div>`;
    } else {
        msgDiv.innerHTML = `<div class="content"></div>`;
    }
    chatEl.appendChild(msgDiv);
    if (role === 'assistant') {
        document.querySelectorAll('pre code').forEach(block => hljs.highlightElement(block));
    }
    // chatEl.scrollTop = chatEl.scrollHeight;
    return msgDiv;
}

function escapeHtml(text) {
    const map = {
        '&': '&amp;',
        '<': '&lt;',
        '>': '&gt;',
        '"': '&quot;',
        "'": '&#039;'
    };
    return text.replace(/[&<>"']/g, m => map[m]);
}

function formatDate(isoString) {
    if (!isoString) return '';
    const date = new Date(isoString);
    return date.toLocaleString('zh-CN', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' });
}

function showLoading() {
    const overlay = document.getElementById('loading-overlay');
    if (overlay) overlay.style.display = 'flex';
}
function hideLoading() {
    const overlay = document.getElementById('loading-overlay');
    if (overlay) overlay.style.display = 'none';
}