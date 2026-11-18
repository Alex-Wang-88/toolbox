/* Shared navigation, secondary settings views, and live queue. No resource changes on navigation. */
(function () {
    'use strict';
    const $ = (id) => document.getElementById(id);
    const labels = { material_upload: '导入素材', voice_analyze: '分析参考音频', video: '讲解视频', manuscript: '文稿', tts: '语音合成', tts_batch: '批量配音', singing_vc: 'AI 唱歌', ncm_conversion: '音频转换', audio_conversion: '音频转换', voice_create: '创建音色', voice_transcribe: '识别逐字稿', imagegen: 'AI 生图', videogen: 'AI 视频生成', topic_plan: '一句话成片', cutout: '抠图', chain: '视频续写' };
    const states = { pending: '等待执行', processing: '正在执行', completed: '已完成', done: '已完成', failed: '失败', error: '失败', cancelled: '已取消' };
    const terminal = ['completed', 'done', 'failed', 'error', 'cancelled'];
    function node(tag, cls, text) {
        const el = document.createElement(tag); if (cls) el.className = cls;
        if (text != null) el.textContent = text; return el;
    }
    function link(text, href, cls) {
        const el = node('a', cls, text); el.href = href; return el;
    }
    // One navigation model for the chat and every tool, including route aliases.
    const NAV = [
        { label: 'AI 对话', href: '/', icon: 'chat', paths: ['/', '/chat'] },
        { label: '视频与图像', children: [
            { label: '素材转视频', href: '/materials', icon: 'materials', paths: ['/materials', '/manuscript', '/generate'] },
            { label: '一句话成片', href: '/topic-video', icon: 'topic' },
            { label: 'AI 视频生成', href: '/videogen', icon: 'video' },
            { label: 'AI 生图', href: '/imagegen', icon: 'image' },
        ] },
        { label: '音频工具', children: [
            { label: '语音合成', href: '/tts', icon: 'mic' },
            { label: 'AI 唱歌', href: '/singing', icon: 'music' },
            { label: '音频转换', href: '/audio-converter', icon: 'convert', paths: ['/audio-converter', '/ncm-converter'] },
        ] },
    ];
    const ICONS = {
        chat: '<path d="M21 11.5a8.4 8.4 0 0 1-9 8.4 8.4 8.4 0 0 1-3.8-.9L3 21l1.9-5.7A8.5 8.5 0 1 1 21 11.5z"/>',
        materials: '<rect x="3" y="4" width="18" height="16" rx="2"/><path d="M8 4v16M16 4v16M3 9h5M3 15h5M16 9h5M16 15h5"/>',
        topic: '<path d="m12 3 2.5 6.5L21 12l-6.5 2.5L12 21l-2.5-6.5L3 12l6.5-2.5z"/>',
        video: '<rect x="3" y="5" width="18" height="14" rx="2"/><path d="m10 9 5 3-5 3z"/>',
        image: '<rect x="3" y="3" width="18" height="18" rx="2"/><circle cx="8.5" cy="8.5" r="1.5"/><path d="m21 15-5-5L5 21"/>',
        mic: '<rect x="9" y="2" width="6" height="12" rx="3"/><path d="M19 10v2a7 7 0 0 1-14 0v-2M12 19v3"/>',
        music: '<path d="M9 18V5l12-2v13"/><circle cx="6" cy="18" r="3"/><circle cx="18" cy="16" r="3"/>',
        convert: '<path d="m17 2 4 4-4 4M3 11V9a3 3 0 0 1 3-3h15M7 22l-4-4 4-4M21 13v2a3 3 0 0 1-3 3H3"/>',
        queue: '<path d="M9 6h12M9 12h12M9 18h12M3 6h1M3 12h1M3 18h1"/>',
        plus: '<path d="M12 5v14M5 12h14"/>',
        menu: '<path d="M4 6h16M4 12h16M4 18h16"/>',
        close: '<path d="m6 6 12 12M18 6 6 18"/>',
    };
    function icon(name) {
        const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
        svg.setAttribute('viewBox', '0 0 24 24'); svg.setAttribute('aria-hidden', 'true');
        svg.innerHTML = ICONS[name]; return svg;
    }
    function navActive(item) {
        return (item.paths || [item.href]).includes(location.pathname.replace(/\/$/, '') || '/');
    }
    function navLink(item) {
        const anchor = link('', item.href, 'shell-link');
        anchor.append(icon(item.icon), node('span', '', item.label));
        if (navActive(item)) anchor.setAttribute('aria-current', 'page');
        return anchor;
    }
    function buildShell(main) {
        const chat = main.classList.contains('chat-shell');
        if (!main.id) main.id = 'mainContent';
        main.tabIndex = -1;
        const skip = link('跳到主要内容', '#' + main.id, 'skip-link');
        const sidebar = node('aside', 'app-sidebar'); sidebar.id = 'appSidebar';
        sidebar.setAttribute('aria-label', '工作区导航');
        const brandRow = node('div', 'shell-brand-row');
        const brand = link('', '/', 'shell-brand');
        const mark = node('span', 'shell-brand-mark'); mark.append(icon('materials'));
        const brandCopy = node('span'); brandCopy.append(node('strong', '', 'TOOLBOX'), node('small', '', '本地创作工作台'));
        brand.append(mark, brandCopy);
        const close = node('button', 'icon-btn shell-close'); close.type = 'button';
        close.setAttribute('aria-label', '关闭功能导航'); close.append(icon('close'));
        brandRow.append(brand, close);
        const create = chat ? node('button', 'shell-create') : link('', '/?new=1', 'shell-create');
        if (chat) { create.type = 'button'; create.id = 'newChatBtn'; }
        create.append(icon('plus'), node('span', '', '新会话'));
        const navigation = node('nav', 'shell-navigation'); navigation.setAttribute('aria-label', '功能导航');
        NAV.forEach((item) => {
            if (!item.children) { navigation.append(navLink(item)); return; }
            const group = node('section', 'shell-nav-group');
            group.append(node('h2', '', item.label));
            item.children.forEach(child => group.append(navLink(child))); navigation.append(group);
        });
        const footer = node('div', 'shell-footer');
        const queue = navLink({ label: '任务队列', href: '/queue', icon: 'queue' });
        const strip = link('', '/queue', 'queue-strip'); strip.setAttribute('aria-label', '查看全站任务队列');
        strip.append(node('span', 'queue-indicator'), node('span', 'queue-strip-copy', '正在连接…'));
        const settings = node('div', 'shell-settings');
        footer.append(queue, strip, settings); sidebar.append(brandRow, create, navigation, footer);
        const mobile = node('header', 'shell-mobilebar');
        const toggle = node('button', 'icon-btn'); toggle.id = 'navigationToggle'; toggle.type = 'button';
        toggle.setAttribute('aria-label', '打开功能导航'); toggle.setAttribute('aria-expanded', 'false'); toggle.setAttribute('aria-controls', sidebar.id);
        toggle.append(icon('menu'));
        const current = NAV.flatMap(item => item.children || [item]).find(navActive);
        mobile.append(toggle, node('span', '', current?.label || '任务队列'), link('TOOLBOX', '/', 'shell-mobile-brand'));
        const scrim = node('button', 'shell-scrim'); scrim.type = 'button'; scrim.tabIndex = -1;
        scrim.hidden = true; scrim.setAttribute('aria-label', '关闭功能导航');
        document.body.prepend(skip, mobile, scrim, sidebar);
        const narrow = matchMedia('(max-width: 760px)');
        function setOpen(open, restoreFocus = false) {
            open = narrow.matches && open;
            document.body.classList.toggle('navigation-open', open);
            toggle.setAttribute('aria-expanded', String(open)); scrim.hidden = !open;
            sidebar.inert = narrow.matches && !open; main.inert = open;
            if (open) {
                sidebar.setAttribute('role', 'dialog'); sidebar.setAttribute('aria-modal', 'true');
                requestAnimationFrame(() => requestAnimationFrame(() => {
                    if (toggle.getAttribute('aria-expanded') === 'true') close.focus();
                }));
            } else {
                sidebar.removeAttribute('role'); sidebar.removeAttribute('aria-modal');
                if (restoreFocus) toggle.focus();
            }
        }
        toggle.addEventListener('click', () => setOpen(toggle.getAttribute('aria-expanded') !== 'true'));
        close.addEventListener('click', () => setOpen(false, true));
        scrim.addEventListener('click', () => setOpen(false, true));
        sidebar.addEventListener('click', event => {
            if (event.target.closest('a, #newChatBtn')) setOpen(false);
        });
        document.addEventListener('keydown', event => {
            if (toggle.getAttribute('aria-expanded') !== 'true') return;
            if (event.key === 'Escape') { setOpen(false, true); return; }
            if (event.key !== 'Tab') return;
            const controls = [...sidebar.querySelectorAll('a, button, input, [tabindex="0"]')].filter(el => !el.disabled && el.getClientRects().length);
            const first = controls[0], last = controls[controls.length - 1];
            if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus(); }
            else if (!event.shiftKey && (document.activeElement === last || !sidebar.contains(document.activeElement))) { event.preventDefault(); first.focus(); }
        });
        narrow.addEventListener('change', () => setOpen(false)); setOpen(false);
        return { strip };
    }
    function init() {
        const main = document.querySelector('main.app, main.chat-shell');
        if (!main) return;
        const { strip } = buildShell(main);
        const nextTask = node('button', 'secondary queue-next-task', '新建任务');
        nextTask.type = 'button'; nextTask.hidden = true;
        nextTask.addEventListener('click', () => {
            window.dispatchEvent(new Event('toolbox-new-task'));
            nextTask.hidden = true;
        });
        const heading = main.querySelector('header.top, header.hero');
        if (heading) heading.append(nextTask);
        const advancedNodes = Array.from(main.querySelectorAll('[data-advanced]'));
        if (advancedNodes.length) buildSecondary(main, advancedNodes);
        let timer;
        let lastQueueKey = '';
        async function refresh() {
            try {
                const res = await fetch('/api/queue', { cache: 'no-store' });
                if (!res.ok) throw new Error('读取队列失败');
                const data = await res.json();
                const active = data.tasks.find((t) => t.task_id === data.active_task_id);
                const sessionKey = { '/tts': 'tts', '/singing': 'singing', '/audio-converter': 'audio-converter', '/ncm-converter': 'audio-converter', '/imagegen': 'imagegen', '/videogen': 'videogen' }[location.pathname];
                nextTask.hidden = location.hash.startsWith('#advanced/') || !(sessionKey ? TaskResume.load(sessionKey) : location.pathname === '/generate' && data.tasks.some(t => t.type === 'video' && !terminal.includes(t.status)));
                strip.classList.toggle('is-running', !!active);
                strip.title = active ? `${labels[active.type] || '任务'} · ${active.message || '执行中'}` : '查看任务进度与最近记录';
                strip.querySelector('.queue-strip-copy').textContent = active ? `正在执行${data.waiting_count ? ` · ${data.waiting_count} 项等待` : ''}` : data.waiting_count ? `${data.waiting_count} 项等待执行` : '当前空闲';
                if ($('queueRunning')) {
                    // Preserve focused cancel/result controls when the queue is unchanged.
                    const key = JSON.stringify(data);
                    if (key !== lastQueueKey) { renderQueue(data); lastQueueKey = key; }
                }
                $('queueConnection')?.replaceChildren(document.createTextNode('状态自动更新 · 可切换页面继续操作'));
            } catch (error) {
                strip.querySelector('.queue-strip-copy').textContent = '暂时无法连接，正在重试';
                if ($('queueConnection')) $('queueConnection').textContent = '无法连接本地服务，正在重试';
            } finally { timer = setTimeout(refresh, document.hidden ? 6000 : 1500); }
        }
        refresh();
        window.addEventListener('pagehide', () => clearTimeout(timer), { once: true });
        window.addEventListener('toolbox-task-progress', (event) => {
            const status = $('voiceCreateStatus');
            if (status) status.textContent = event.detail.message || '正在处理…';
        });
        window.addEventListener('toolbox-queue-refresh', () => { clearTimeout(timer); refresh(); });
    }
    function buildSecondary(main, sections) {
        const toolbar = node('nav', 'page-tools'); toolbar.setAttribute('aria-label', '功能设置');
        toolbar.append(node('span', 'page-tools-label', '更多选项'));
        const view = node('section', 'secondary-view'); view.id = 'advancedPage'; view.hidden = true;
        const back = link('← 返回核心操作', '#', 'back-link');
        const heading = node('h1', '', '高级设置'); heading.tabIndex = -1;
        view.append(back, heading, node('p', 'secondary-description', '调整会保留，返回后即可提交任务。'));
        const tabs = node('nav', 'secondary-tabs'); tabs.setAttribute('aria-label', '高级功能'); view.append(tabs);
        const entries = [];
        sections.forEach((section) => {
            const key = section.dataset.advanced;
            const title = section.dataset.advancedTitle;
            const href = '#advanced/' + key;
            toolbar.append(link(title + ' ↗', href, 'settings-link'));
            tabs.append(link(title, href, 'settings-link'));
            const panel = node('div', 'secondary-content'); panel.dataset.view = key; panel.hidden = true;
            if (section.tagName === 'DETAILS') section.open = true;
            panel.append(section); view.append(panel); entries.push({ key, title, panel });
        });
        // Keep optional settings beside the page context, after its title.
        main.querySelector('header.top, header.hero').after(toolbar); main.append(view);
        const primary = Array.from(main.children).filter((el) => el !== view);
        const pageTitle = main.querySelector('header h1');
        if (pageTitle) pageTitle.tabIndex = -1;
        function route(focus) {
            const key = location.hash.startsWith('#advanced/') ? location.hash.slice(10) : '';
            const entry = entries.find((item) => item.key === key);
            primary.forEach((el) => el.classList.toggle('primary-view-hidden', !!entry));
            view.hidden = !entry;
            entries.forEach((item) => { item.panel.hidden = item !== entry; });
            tabs.querySelectorAll('a').forEach((a) => a.setAttribute('aria-current', a.hash === location.hash ? 'page' : 'false'));
            if (entry) { heading.textContent = entry.title; if (focus) heading.focus(); }
            else if (focus) (main.querySelector('header h1') || toolbar).focus?.();
        }
        window.addEventListener('hashchange', () => route(true)); route(false);
    }
    function resultLinks(task, card) {
        const result = task.result || {};
        const actions = node('div', 'queue-card-actions');
        const safeLink = (label, url) => {
            if (typeof url === 'string' && url.startsWith('/api/') && !url.includes('\\')) actions.append(link(label, url, 'settings-link'));
        };
        safeLink('下载音频', result.download_url || result.audio_url);
        safeLink('下载视频', result.video_url);
        safeLink('下载结果', task.download_url || task.zip_url || result.zip_url || result.archive_url);
        if (task.type === 'imagegen') safeLink('查看图片', '/api/imagegen/file/' + encodeURIComponent(task.task_id));
        if (task.type === 'videogen') safeLink('下载视频', '/api/videogen/file/' + encodeURIComponent(task.task_id));
        if (task.type === 'video') safeLink('下载视频', '/api/download/' + encodeURIComponent(task.task_id));
        (result.files || result.items || []).forEach((file) => safeLink(file.filename || '下载音频', file.download_url || file.audio_url));
        if (task.type === 'manuscript') {
            const button = node('button', 'secondary', '应用文稿'); button.type = 'button';
            button.addEventListener('click', () => {
                TaskResume.save('manuscript', { taskId: task.task_id }); location.href = '/manuscript';
            }); actions.append(button);
        }
        if (actions.childElementCount) card.append(actions);
    }
    function taskCard(task) {
        const card = node('article', 'queue-card');
        const top = node('div', 'queue-card-top');
        const copy = node('div', 'queue-card-copy');
        copy.append(node('span', 'queue-kind', labels[task.type] || '任务'), node('h3', '', task.title || '未命名任务'));
        const badge = node('span', 'queue-state state-' + task.status, task.cancel_requested && !terminal.includes(task.status) ? '正在取消' : task.status === 'pending' ? `第 ${task.queue_position} 位` : states[task.status] || task.status);
        top.append(copy, badge); card.append(top, node('p', 'queue-message', task.message || ''));
        if (task.status === 'processing') {
            const progress = node('progress'); progress.max = 100; progress.value = Number(task.progress) || 0; progress.setAttribute('aria-label', '任务进度'); card.append(progress);
        }
        const actions = node('div', 'queue-card-actions'); actions.append(link('打开功能页', task.page, 'settings-link'));
        if (!terminal.includes(task.status)) {
            const button = node('button', 'secondary danger', task.cancel_requested ? '正在取消…' : task.status === 'pending' ? '取消排队' : '取消任务');
            button.type = 'button'; button.disabled = !!task.cancel_requested;
            button.addEventListener('click', async () => {
                button.disabled = true;
                try {
                    const res = await fetch('/api/cancel/' + encodeURIComponent(task.task_id), { method: 'POST' });
                    if (!res.ok) throw new Error((await res.json()).error || '取消失败');
                    window.dispatchEvent(new Event('toolbox-queue-refresh'));
                } catch (error) { button.disabled = false; $('queueConnection').textContent = error.message; }
            }); actions.append(button);
        }
        card.append(actions);
        if (['completed', 'done'].includes(task.status)) resultLinks(task, card);
        return card;
    }
    function renderQueue(data) {
        const tasks = data.tasks || [];
        const active = tasks.filter((t) => t.task_id === data.active_task_id);
        const pending = tasks.filter((t) => t.status === 'pending');
        const history = tasks.filter((t) => terminal.includes(t.status));
        $('runningCount').textContent = active.length;
        $('waitingCount').textContent = pending.length;
        $('finishedCount').textContent = history.length;
        [['queueRunning', active, '当前没有正在执行的任务'], ['queueWaiting', pending, '暂无等待任务'], ['queueHistory', history, '本次运行的任务记录将显示在这里']].forEach(([id, list, empty]) => {
            const focused = document.activeElement;
            const focusId = focused?.closest('[data-task-id]')?.dataset.taskId;
            const focusLabel = focused?.textContent;
            $(id).replaceChildren(...(list.length ? list.map((task) => { const el = taskCard(task); el.dataset.taskId = task.task_id; return el; }) : [node('div', 'queue-empty', empty)]));
            if (focusId && !document.contains(focused)) {
                const card = Array.from($(id).children).find((el) => el.dataset.taskId === focusId);
                Array.from(card?.querySelectorAll('button,a') || []).find((el) => el.textContent === focusLabel)?.focus();
            }
        });
    }
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init); else init();
}());
