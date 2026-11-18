/* ============================================================
   AI 对话前端
   ------------------------------------------------------------
   契约（2026-11-17 冻结）：
   - POST /api/chat/messages → 200（终态 result）或 202（同形状超集 + task_id）
   - 202 不能用 TaskResume.request()（它会丢掉 202 响应体），必须自己 fetch
     再 TaskResume.watch() 接管进度。
   - kind 是唯一分流依据：reply / task / confirm。
   ============================================================ */
(function () {
    'use strict';

    const $ = (id) => document.getElementById(id);
    const STORE_KEY = 'toolbox.chat.conversation';
    const ATTACH_LIMIT = 6;

    const state = {
        conversationId: null,
        attachments: [],
        sending: false,
        streams: new Set(),
        stateTimer: null,
    };

    const SUGGESTIONS = [
        { label: '一句话成片', text: '做个介绍故宫的视频' },
        { label: '文字转语音', text: '把这段文字配成语音：欢迎来到产品发布会' },
        { label: 'AI 生图', text: '生成一张黄昏海边灯塔的图片' },
        { label: '查看队列', text: '现在队列里还有什么在跑？' },
    ];

    const TASK_KIND_LABELS = {
        tts: '语音合成', imagegen: 'AI 生图', videogen: 'AI 视频生成',
        topic_plan: '一句话成片', video: '讲解视频', audio_conversion: '音频转换',
        cutout: '抠图', voice_transcribe: '音频转文稿', singing_vc: 'AI 唱歌',
    };

    const STATE_LABELS = {
        pending: '排队中', processing: '执行中', completed: '已完成',
        done: '已完成', failed: '失败', error: '失败', cancelled: '已取消',
    };

    // 编排阶段会主动腾显存，这一步比「进度百分比」更需要用户看见。
    const STAGE_LABELS = {
        queued: '排队中',
        compose: '正在编排…',
        cleanup: '正在释放显存…',
    };

    // ---------------------------------------------------------------- 工具
    function node(tag, cls, text) {
        const el = document.createElement(tag);
        if (cls) el.className = cls;
        if (text != null) el.textContent = text;
        return el;
    }

    function escapeHTML(value) {
        return String(value == null ? '' : value).replace(/[&<>"']/g, (ch) => ({
            '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
        }[ch]));
    }

    // 极简渲染：段落 / 列表 / 粗体 / 行内代码 / 站内链接。不引入 markdown 库。
    function renderRich(text) {
        const lines = String(text || '').split('\n');
        const html = [];
        let listOpen = false;
        lines.forEach((line) => {
            const trimmed = line.trim();
            if (!trimmed) {
                if (listOpen) { html.push('</ul>'); listOpen = false; }
                return;
            }
            const bullet = /^[-*]\s+(.*)$/.exec(trimmed);
            if (bullet) {
                if (!listOpen) { html.push('<ul>'); listOpen = true; }
                html.push('<li>' + inline(bullet[1]) + '</li>');
                return;
            }
            if (listOpen) { html.push('</ul>'); listOpen = false; }
            html.push('<p>' + inline(trimmed) + '</p>');
        });
        if (listOpen) html.push('</ul>');
        return html.join('') || '<p></p>';
    }

    function inline(text) {
        return escapeHTML(text)
            .replace(/\*\*(.+?)\*\*/g, '<strong>$1</strong>')
            .replace(/`([^`]+)`/g, '<code>$1</code>')
            .replace(/\[([^\]]+)\]\(([^)]+)\)/g, (m, label, href) => {
                if (!/^\/(?!\/)/.test(href)) return label;
                return '<a href="' + href + '">' + label + '</a>';
            });
    }

    function scrollToBottom() {
        const stream = $('chatStream');
        stream.scrollTop = stream.scrollHeight;
    }

    function setHint(text) {
        $('composerHint').textContent = text;
    }

    // ---------------------------------------------------------------- 会话
    function persist() {
        try {
            if (state.conversationId) localStorage.setItem(STORE_KEY, state.conversationId);
        } catch (err) { /* 隐私模式/配额满不影响对话 */ }
    }

    function forget() {
        try { localStorage.removeItem(STORE_KEY); } catch (err) { /* 同上 */ }
    }

    async function ensureSession() {
        if (state.conversationId) return state.conversationId;
        let saved = null;
        try { saved = localStorage.getItem(STORE_KEY); } catch (err) { saved = null; }
        const response = await fetch('/api/chat/session', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ conversation_id: saved || '' }),
        });
        const body = await response.json().catch(() => ({}));
        if (!response.ok) throw new Error(body.error || '无法建立会话');
        state.conversationId = body.conversation_id;
        persist();
        if (Array.isArray(body.messages) && body.messages.length) replay(body.messages);
        return state.conversationId;
    }

    function replay(messages) {
        $('chatEmpty')?.remove();
        messages.forEach((message) => {
            if (message.role === 'user') {
                appendMessage('user', message.text, message.attachments || []);
                return;
            }
            if (message.role !== 'assistant') return;
            // 旧版会话把任务卡存在 card（单张）/ cards（多张），这里统一迁移。
            const legacy = message.card || null;
            const cards = Array.isArray(message.cards) ? message.cards.slice()
                : (legacy ? [legacy] : []);
            if (message.task_id || cards.length) {
                if (message.text) appendMessage('assistant', message.text, null, message.warnings);
                if (cards.length) {
                    cards.forEach((card) => renderTask({
                        task_id: card.task_id || message.task_id,
                        text: card.title || card.text || '已提交任务',
                        page: card.page || message.page,
                        warnings: card.warnings || message.warnings,
                        tool_calls: card.tool_calls || message.tool_calls,
                    }));
                } else {
                    renderTask({
                        task_id: message.task_id,
                        text: taskTitle(message),
                        page: message.page,
                        warnings: message.warnings,
                        tool_calls: message.tool_calls,
                    });
                }
                return;
            }
            appendMessage('assistant', message.text, null, message.warnings);
        });
        scrollToBottom();
    }

    function taskTitle(message) {
        const calls = message && message.tool_calls;
        const tool = calls && calls[0] && calls[0].tool;
        return (tool && TASK_KIND_LABELS[tool]) || '已提交任务';
    }

    // ---------------------------------------------------------------- 渲染
    function inner() {
        return $('chatStreamInner');
    }

    function appendMessage(role, text, attachments, warnings) {
        $('chatEmpty')?.remove();
        const wrap = node('div', 'msg msg-' + role);
        if (role === 'user') {
            if (attachments && attachments.length) {
                const list = node('div', 'msg-attachments');
                attachments.forEach((file) => {
                    list.append(node('span', 'attach-chip', file.name || file.file || '文件'));
                });
                wrap.append(list);
            }
            const body = node('div', 'msg-body');
            body.textContent = text;
            wrap.append(body);
        } else {
            wrap.append(node('div', 'msg-role', 'AI'));
            const body = node('div', 'msg-body');
            body.innerHTML = renderRich(text);
            wrap.append(body);
        }
        appendWarnings(wrap, warnings);
        inner().append(wrap);
        scrollToBottom();
        return wrap;
    }

    function appendWarnings(wrap, warnings) {
        const list = (Array.isArray(warnings) ? warnings : []).filter(Boolean);
        if (!list.length) return;
        const box = node('div', 'msg-warnings');
        list.forEach((warning) => box.append(node('div', 'msg-warning', String(warning))));
        wrap.append(box);
    }

    function setWarnings(wrap, warnings) {
        wrap.querySelector('.msg-warnings')?.remove();
        appendWarnings(wrap, warnings);
    }

    function renderResult(body) {
        if (!body) return;
        if ((body.kind === 'task' || body.kind === 'pending') && body.task_id) {
            renderTask(body);
            if (body.kind === 'pending') {
                appendMessage('assistant', '已排到下一个任务，不会打断当前执行。');
            }
            return;
        }
        if (body.kind === 'confirm') {
            appendMessage('assistant', body.text || '这个操作需要确认后再执行。', null, body.warnings);
            return;
        }
        appendMessage('assistant', body.text || '（没有返回内容）', null, body.warnings);
    }

    function renderTask(body) {
        $('chatEmpty')?.remove();
        const tool = body.tool_calls?.[0]?.tool || '';
        const label = TASK_KIND_LABELS[tool] || '任务';
        const card = node('div', 'task-card');
        if (body.task_id) card.dataset.taskId = body.task_id;
        const head = node('div', 'task-head');
        const copy = node('div');
        const kind = node('div', 'task-kind', label);
        copy.append(
            node('div', 'task-title', body.text || (label + '任务已提交')),
            kind
        );
        const badge = node('span', 'task-state is-running', '排队中');
        head.append(copy, badge);
        const bar = node('div', 'task-progress');
        const fill = document.createElement('i');
        bar.append(fill);
        const message = node('div', 'task-message', '正在加入队列…');
        card.append(head, bar, message);
        setWarnings(card, body.warnings);

        if (typeof body.queued_ahead === 'number' && body.queued_ahead > 0) {
            message.textContent = '已插队，前面还有 ' + body.queued_ahead + ' 个任务';
        }
        inner().append(card);
        scrollToBottom();
        watchTask(body.task_id, card, badge, fill, message, kind);
    }

    function watchTask(taskId, card, badge, fill, message, kind) {
        if (!taskId) return;
        const stop = TaskResume.watch({
            taskId,
            interval: 1000,
            onTask(task) {
                // 刷新会话时 tool_calls 可能缺失，用队列里任务的真实 type 兜底。
                if (kind && task.type && kind.textContent === '任务') {
                    kind.textContent = TASK_KIND_LABELS[task.type] || task.type;
                }
                const status = task.status || 'pending';
                badge.textContent = STATE_LABELS[status] || status;
                badge.className = 'task-state' + (
                    status === 'processing' ? ' is-running' :
                    (status === 'completed' || status === 'done') ? ' is-done' :
                    (status === 'failed' || status === 'error') ? ' is-failed' : '');
                fill.style.width = Math.max(0, Math.min(100, Number(task.progress) || 0)) + '%';
                if (task.stage === 'cleanup' || task.stage === 'compose') {
                    message.textContent = STAGE_LABELS[task.stage]
                        + (task.message ? ' · ' + task.message : '');
                } else {
                    message.textContent = task.message || STAGE_LABELS[task.stage] || '';
                }
                setWarnings(card, task.warnings || (task.result || {}).warnings);
            },
            onDone(task) {
                state.streams.delete(taskId);
                decorateOutputs(card, task);
                scrollToBottom();
            },
            onFail(task) {
                state.streams.delete(taskId);
                message.textContent = task.message || '任务未完成';
                setWarnings(card, task.warnings || (task.result || {}).warnings);
                scrollToBottom();
            },
            onLost(reason) {
                state.streams.delete(taskId);
                message.textContent = '任务丢失：' + (reason || '服务可能重启过');
            },
        });
        state.streams.add(stop);
    }

    function decorateOutputs(card, task) {
        const actions = node('div', 'task-actions');
        const add = (label, url) => {
            if (!url || url.includes('\\') || !/^\/(?!\/)/.test(url)) return;
            const link = document.createElement('a');
            link.className = 'secondary btn-sm';
            link.textContent = label;
            link.href = url;
            actions.append(link);
        };
        const result = task.result || {};
        add('下载', result.download_url || task.download_url || result.video_url);
        add('下载音频', result.audio_url || result.download_url);
        if (task.type === 'imagegen') add('查看图片', '/api/imagegen/file/' + encodeURIComponent(task.task_id));
        if (task.type === 'videogen') add('下载视频', '/api/videogen/file/' + encodeURIComponent(task.task_id));
        if (task.type === 'video') add('下载视频', '/api/download/' + encodeURIComponent(task.task_id));
        if (task.type === 'topic_plan') add('下载视频', '/api/download/' + encodeURIComponent(task.task_id));
        const page = task.page || result.page || '/queue';
        add('打开功能页', /^\/(?!\/)/.test(page) ? page : '/queue');
        add('查看队列', '/queue');
        if (actions.childElementCount) card.append(actions);
    }

    // ---------------------------------------------------------------- 发送
    async function send(text) {
        const trimmed = String(text || '').trim();
        if (!trimmed || state.sending) return;
        state.sending = true;
        $('sendBtn').disabled = true;
        $('newChatBtn').disabled = true;
        try {
            const conversationId = await ensureSession();
            const attachments = state.attachments.slice();
            appendMessage('user', trimmed, attachments);
            clearAttachments();
            $('chatInput').value = '';
            autoGrow();
            setHint('正在理解…');

            const response = await fetch('/api/chat/messages', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ conversation_id: conversationId, text: trimmed, attachments }),
            });
            const body = await response.json().catch(() => ({}));
            if (!response.ok) throw new Error(body.error || ('服务返回 ' + response.status));
            renderResult(body);
        } catch (err) {
            appendMessage('assistant', '发送失败：' + (err && err.message ? err.message : err));
        } finally {
            state.sending = false;
            $('sendBtn').disabled = false;
            $('newChatBtn').disabled = false;
            setHint('本地模型 · 数据不出机器');
        }
    }

    // ---------------------------------------------------------------- 附件
    function clearAttachments() {
        state.attachments = [];
        $('attachRow').replaceChildren();
    }

    function renderAttachments() {
        const row = $('attachRow');
        row.replaceChildren();
        state.attachments.forEach((file, index) => {
            const chip = node('span', 'attach-chip', file.name || file.file);
            const remove = node('button', 'icon-btn', '×');
            remove.type = 'button';
            remove.style.width = '22px';
            remove.style.height = '22px';
            remove.setAttribute('aria-label', '移除 ' + (file.name || ''));
            remove.addEventListener('click', () => {
                state.attachments.splice(index, 1);
                renderAttachments();
            });
            chip.append(remove);
            row.append(chip);
        });
    }

    async function uploadFiles(fileList) {
        const files = Array.from(fileList || []).slice(0, ATTACH_LIMIT - state.attachments.length);
        if (!files.length) return;
        const form = new FormData();
        files.forEach((file) => form.append('files', file));
        setHint('正在上传…');
        try {
            const response = await fetch('/api/chat/upload', { method: 'POST', body: form });
            const body = await response.json().catch(() => ({}));
            if (!response.ok) throw new Error(body.error || '上传失败');
            (body.files || []).forEach((item) => state.attachments.push(item));
            renderAttachments();
            setHint('已附加 ' + state.attachments.length + ' 个文件');
        } catch (err) {
            setHint('上传失败：' + (err.message || err));
        }
    }

    // ---------------------------------------------------------------- 状态
    async function refreshState() {
        try {
            const response = await fetch('/api/chat/state', { cache: 'no-store' });
            const data = await response.json();
            $('stOllama').textContent = data.ollama?.ok ? '在线' : '离线';
            $('stRouter').textContent = data.router_warm ? '已就绪（CPU）' : '未加载';
            const vram = data.vram || {};
            $('stVram').textContent = (vram.free_gb == null)
                ? (vram.total_gb ? vram.total_gb.toFixed(1) + ' GB 总' : '不可读')
                : vram.free_gb.toFixed(1) + ' / ' + (vram.total_gb || 0).toFixed(1) + ' GB 可用';
            $('stTier').textContent = data.tier || '—';
            $('stTts').textContent = (data.tts_loaded && data.tts_loaded.length) ? data.tts_loaded.join('、') : '未加载';
            $('stAsr').textContent = data.asr_running ? '常驻中' : '未运行';
            const queue = data.queue || {};
            $('stQueue').textContent = queue.active_task_id
                ? ('执行中 · ' + (queue.waiting_count || 0) + ' 项等待')
                : ((queue.waiting_count || 0) + ' 项等待');

            const composer = data.composer_resident || [];
            $('chatSub').textContent = composer.length
                ? '本地模型 · 编排模型驻留中（用完即卸）'
                : '本地模型 · 随时可用';
        } catch (err) {
            $('stOllama').textContent = '连接失败';
        }
    }

    // ---------------------------------------------------------------- 初始化
    function autoGrow() {
        const input = $('chatInput');
        input.style.height = 'auto';
        input.style.height = Math.min(160, Math.max(46, input.scrollHeight)) + 'px';
    }

    function buildSuggestions() {
        const row = $('suggestRow');
        SUGGESTIONS.forEach((item) => {
            const chip = node('button', 'chip', item.label);
            chip.type = 'button';
            chip.addEventListener('click', () => {
                $('chatInput').value = item.text;
                autoGrow();
                $('chatInput').focus();
            });
            row.append(chip);
        });
    }

    function bind() {
        $('composer').addEventListener('submit', (event) => {
            event.preventDefault();
            send($('chatInput').value);
        });

        $('chatInput').addEventListener('input', autoGrow);
        $('chatInput').addEventListener('keydown', (event) => {
            if (event.key === 'Enter' && !event.shiftKey && !event.isComposing && event.keyCode !== 229) {
                event.preventDefault();
                send($('chatInput').value);
            }
        });

        $('attachBtn').addEventListener('click', () => $('fileInput').click());
        $('fileInput').addEventListener('change', (event) => {
            uploadFiles(event.target.files);
            event.target.value = '';
        });

        // 拖拽上传
        const composer = $('composer');
        ['dragenter', 'dragover'].forEach((name) => {
            composer.addEventListener(name, (event) => {
                event.preventDefault();
                composer.classList.add('is-dragging');
            });
        });
        ['dragleave', 'drop'].forEach((name) => {
            composer.addEventListener(name, (event) => {
                event.preventDefault();
                if (name === 'dragleave' && composer.contains(event.relatedTarget)) return;
                composer.classList.remove('is-dragging');
            });
        });
        composer.addEventListener('drop', (event) => {
            if (event.dataTransfer && event.dataTransfer.files.length) {
                uploadFiles(event.dataTransfer.files);
            }
        });

        $('newChatBtn').addEventListener('click', () => {
            state.streams.forEach((stop) => stop());
            state.streams.clear();
            state.conversationId = null;
            forget();
            clearAttachments();
            inner().replaceChildren();
            const empty = node('div', 'chat-empty');
            empty.id = 'chatEmpty';
            empty.append(
                node('h2', '', '今天想做什么？'),
                node('p', '', '用一句话说需求，我来调用对应的功能。也可以直接拖文件进来。')
            );
            const row = node('div', 'chip-row');
            row.id = 'suggestRow';
            empty.append(row);
            inner().append(empty);
            buildSuggestions();
            $('chatInput').value = '';
            autoGrow();
            setHint('本地模型 · 数据不出机器');
            $('chatInput').focus();
            refreshState();
        });

        function setStateOpen(open) {
            const aside = $('chatAside');
            aside.hidden = !open;
            $('chatShell').classList.toggle('with-aside', open);
            $('stateToggle').classList.toggle('is-active', open);
            $('stateToggle').setAttribute('aria-expanded', String(open));
            if (open) { $('stateTitle').focus(); refreshState(); }
            else $('stateToggle').focus();
        }
        $('stateToggle').addEventListener('click', () => setStateOpen($('chatAside').hidden));
        $('closeStateBtn').addEventListener('click', () => setStateOpen(false));
        document.addEventListener('keydown', (event) => {
            if (event.key === 'Escape' && !$('chatAside').hidden) setStateOpen(false);
        });
    }

    async function init() {
        buildSuggestions();
        bind();
        // A tool-page "new session" link clears the old session only after arriving here.
        const url = new URL(location.href);
        const fresh = url.searchParams.get('new') === '1';
        if (fresh) {
            forget();
            url.searchParams.delete('new');
            history.replaceState(null, '', url.pathname + url.search + url.hash);
            $('chatInput').focus();
        }
        let saved = null;
        try { saved = localStorage.getItem(STORE_KEY); } catch (err) { /* optional storage */ }
        // Restore the visible conversation immediately when returning from a tool.
        if (saved) {
            state.sending = true;
            $('sendBtn').disabled = true;
            $('newChatBtn').disabled = true;
            setHint('正在恢复会话…');
            try { await ensureSession(); }
            catch (err) { setHint('会话暂时无法恢复，发送时将重试'); }
            finally {
                state.sending = false;
                $('sendBtn').disabled = false;
                $('newChatBtn').disabled = false;
                if (state.conversationId) setHint('本地模型 · 数据不出机器');
            }
        }
        refreshState();
        state.stateTimer = setInterval(() => {
            if (!document.hidden) refreshState();
        }, 5000);
        window.addEventListener('pagehide', () => {
            clearInterval(state.stateTimer);
        }, { once: true });
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', init);
    } else {
        init();
    }
}());
