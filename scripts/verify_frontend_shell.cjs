/* Read-only shell/interaction regression. Requires an existing local service and Playwright.
 * PLAYWRIGHT_MODULE=... CHROMIUM_EXECUTABLE=... node scripts/verify_frontend_shell.cjs
 * All mutating API calls are intercepted; this never submits a real generation task.
 */
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright');
const base = process.env.TOOLBOX_URL || 'http://127.0.0.1:5000';
const out = process.env.AUDIT_OUTPUT || 'output/verification/frontend-shell-2026-11-17';
const routes = [
    ['chat', '/', '/'], ['chat-alias', '/chat', '/'],
    ['materials', '/materials', '/materials'], ['manuscript', '/manuscript', '/materials'],
    ['generate', '/generate', '/materials'], ['topic', '/topic-video', '/topic-video'],
    ['video', '/videogen', '/videogen'], ['image', '/imagegen', '/imagegen'],
    ['tts', '/tts', '/tts'], ['singing', '/singing', '/singing'],
    ['converter', '/audio-converter', '/audio-converter'], ['converter-alias', '/ncm-converter', '/audio-converter'],
    ['queue', '/queue', '/queue'],
];
fs.mkdirSync(path.join(out, 'after'), { recursive: true });
const errors = [], report = [], posts = [];
let sessionReads = 0, messageWrites = 0;
let releaseMessage;
async function fixtures(context) {
    await context.route('**/api/**', async r => {
        const u = new URL(r.request().url()), method = r.request().method();
        if (u.pathname === '/api/queue') return r.fulfill({ json: { tasks: [], active_task_id: null, waiting_count: 0 } });
        if (u.pathname === '/api/chat/state') return r.fulfill({ json: { ollama: { ok: true }, router_warm: true, vram: { free_gb: 4, total_gb: 8 }, queue: {} } });
        if (u.pathname === '/api/chat/session') {
            sessionReads++;
            const body = r.request().postDataJSON();
            return r.fulfill({ json: { conversation_id: body.conversation_id || 'shell-new', messages: body.conversation_id ? [{ role: 'user', text: '保留的会话' }, { role: 'assistant', text: '会话已恢复' }] : [] } });
        }
        if (u.pathname === '/api/chat/messages') {
            messageWrites++;
            if (releaseMessage) await new Promise(resolve => { releaseMessage.resolve = resolve; });
            return r.fulfill({ json: { conversation_id: 'shell-new', kind: 'reply', text: '收到测试消息' } });
        }
        if (u.pathname === '/api/status/shell-test-pending') return r.fulfill({ json: { status: 'processing', progress: 35, message: '测试中的后台任务' } });
        if (u.pathname.startsWith('/api/status/shell-test')) return r.fulfill({ json: { status: 'completed', progress: 100, result: { audio_url: '/api/tts/file/shell-test.wav', download_url: '/api/tts/file/shell-test.wav' } } });
        if (method !== 'GET') { posts.push(u.pathname); return r.fulfill({ json: { success: true } }); }
        return r.continue();
    });
}
async function goto(page, url) {
    await page.goto(base + url);
    await page.locator('#uiSettingsToggle').waitFor({ state: 'attached' });
    await page.waitForTimeout(100);
}
async function openNav(page) {
    if (await page.locator('#navigationToggle').isVisible()) {
        await page.locator('#navigationToggle').click();
        await page.locator('#appSidebar').waitFor({ state: 'visible' });
        await page.waitForFunction(() => document.activeElement === document.querySelector('.shell-close'));
    }
}
(async () => {
    const browser = await chromium.launch({ headless: true, args: ['--renderer-process-limit=2'], ...(process.env.CHROMIUM_EXECUTABLE ? { executablePath: process.env.CHROMIUM_EXECUTABLE } : {}) });
    try {
        for (const width of process.env.SHELL_INTERACTIONS_ONLY ? [] : [375, 768, 1024, 1440]) for (const theme of ['light', 'dark']) {
            const context = await browser.newContext({ viewport: { width, height: 960 }, reducedMotion: 'reduce' });
            await fixtures(context);
            const page = await context.newPage();
            page.on('pageerror', e => errors.push({ width, theme, url: page.url(), error: e.message }));
            for (const [name, url, active] of routes) {
                await goto(page, url + '?theme=' + theme);
                const metrics = await page.evaluate(() => ({
                    overflow: document.documentElement.scrollWidth > innerWidth,
                    navs: document.querySelectorAll('.app-sidebar').length,
                    oldNavs: document.querySelectorAll('.mainnav,.tool-rail').length,
                    active: document.querySelector('.shell-link[aria-current="page"]')?.getAttribute('href'),
                    duplicateIds: [...document.querySelectorAll('[id]')].map(e => e.id).filter((id, i, ids) => ids.indexOf(id) !== i),
                    mainLeft: document.querySelector('main').getBoundingClientRect().left,
                    composerBottom: document.querySelector('#composer')?.getBoundingClientRect().bottom,
                }));
                assert.equal(metrics.overflow, false, name + ' overflow at ' + width);
                assert.equal(metrics.navs, 1); assert.equal(metrics.oldNavs, 0);
                assert.equal(metrics.active, active, name + ' active link');
                assert.deepEqual(metrics.duplicateIds, [], name + ' duplicate IDs');
                assert.equal(metrics.mainLeft, width <= 760 ? 0 : 224);
                if (metrics.composerBottom) assert(metrics.composerBottom <= 961, 'composer below viewport');
                if (width === 375) {
                    assert.equal(await page.locator('#appSidebar').evaluate(e => e.inert), true);
                    await openNav(page);
                    assert.equal(await page.locator('main').evaluate(e => e.inert), true);
                    await page.keyboard.press('Escape');
                    assert.equal(await page.locator('main').evaluate(e => e.inert), false);
                    assert.equal(await page.locator('#navigationToggle').evaluate(e => e === document.activeElement), true);
                }
                if ([375,1440].includes(width) && !name.includes('alias') && !['manuscript','generate'].includes(name)) {
                    await page.screenshot({ path: path.join(out, 'after', `${name}-${width}-${theme}.png`), fullPage: true });
                }
                report.push({ name, width, theme, ...metrics });
            }
            await context.close();
            console.log('Layout matrix:', width, theme);
        }
        const context = await browser.newContext({ viewport: { width: 1440, height: 960 }, reducedMotion: 'reduce' });
        await fixtures(context);
        const p = await context.newPage(); p.on('pageerror', e => errors.push({ error: e.message }));
        // Follow real links across tool and chat pages; shared navigation remains available.
        await goto(p, '/');
        for (const target of ['/tts','/imagegen','/topic-video','/queue','/']) {
            await p.locator('.shell-link[href="' + target + '"]').click();
            await p.waitForURL(base + target);
            await p.locator('#uiSettingsToggle').waitFor();
        }
        // Theme survives cross-page navigation.
        await p.locator('#uiSettingsToggle').click();
        await p.locator('input[name="themeMode"][value="dark"]').check();
        await p.keyboard.press('Escape');
        await p.locator('.shell-link[href="/tts"]').click();
        await p.waitForURL(base + '/tts');
        await p.locator('#uiSettingsToggle').waitFor();
        assert.equal(await p.locator('html').getAttribute('data-theme'), 'dark');
        await p.locator('#textInput').fill('返回设置后仍保留的配音文本');
        await p.locator('.page-tools a[href="#advanced/audio"]').click();
        await p.locator('#speedRange').fill('1.2'); await p.locator('#speedRange').dispatchEvent('input');
        await p.locator('.back-link').click();
        assert.equal(await p.locator('#speedRange').inputValue(), '1.2');
        assert.equal(await p.locator('#textInput').inputValue(), '返回设置后仍保留的配音文本');
        // Returning to chat restores history before the user sends another message.
        await p.evaluate(() => localStorage.setItem('toolbox.chat.conversation', 'shell-saved'));
        await p.locator('.shell-link[href="/"]').click();
        await p.getByText('会话已恢复', { exact: true }).waitFor();
        assert(sessionReads > 0);
        await p.locator('#chatInput').fill('输入草稿');
        await p.locator('#newChatBtn').click();
        assert.equal(await p.locator('.msg').count(), 0);
        assert.equal(await p.locator('#chatInput').inputValue(), '');
        assert.equal(await p.locator('#chatInput').evaluate(e => e === document.activeElement), true);
        // IME confirmation must not send; starting a session is disabled during a request.
        await p.locator('#chatInput').fill('测试中文输入');
        await p.locator('#chatInput').dispatchEvent('keydown', { key: 'Enter', isComposing: true });
        assert.equal(messageWrites, 0);
        releaseMessage = {};
        await p.locator('#sendBtn').click();
        await p.waitForFunction(() => document.querySelector('#newChatBtn').disabled);
        for (let i = 0; i < 100 && !releaseMessage.resolve; i++) await p.waitForTimeout(20);
        assert(releaseMessage.resolve, 'chat request did not reach the fixture');
        assert.equal(await p.locator('#newChatBtn').isDisabled(), true);
        releaseMessage.resolve(); releaseMessage = null;
        await p.getByText('收到测试消息', { exact: true }).waitFor();
        assert.equal(await p.locator('#newChatBtn').isEnabled(), true);
        await p.locator('#stateToggle').click(); await p.locator('#closeStateBtn').click();
        assert.equal(await p.locator('#chatAside').isVisible(), false);
        // A new-session action from a tool arrives with a fresh conversation.
        await goto(p, '/tts'); await p.locator('.shell-create').click();
        await p.waitForURL(base + '/');
        assert.equal(await p.evaluate(() => localStorage.getItem('toolbox.chat.conversation')), null);
        assert.equal(await p.locator('#chatEmpty').isVisible(), true);
        // Restored tasks remain available, and the contextual action starts a new form.
        await p.evaluate(() => localStorage.setItem('toolbox.task.tts', JSON.stringify({ taskId: 'shell-test-tts', text: '已完成的配音' })));
        await goto(p, '/tts');
        await p.locator('#resultArea.active').waitFor();
        await p.evaluate(() => localStorage.setItem('toolbox.task.tts', JSON.stringify({ taskId: 'shell-test-pending', text: '运行中的配音' })));
        await goto(p, '/tts');
        await p.locator('.queue-next-task').waitFor();
        assert((await p.locator('.queue-next-task').boundingBox()).y < 150);
        await p.locator('.queue-next-task').click();
        assert.equal(await p.evaluate(() => localStorage.getItem('toolbox.task.tts')), null);
        assert.equal(await p.locator('#resultArea').isVisible(), false);
        await goto(p, '/');
        // Mobile navigation: focus wraps, settings fit, click-through routes correctly.
        await p.setViewportSize({ width: 375, height: 812 });
        await openNav(p);
        await p.locator('#uiSettingsToggle').focus(); await p.keyboard.press('Tab');
        assert.equal(await p.locator('.shell-brand').evaluate(e => e === document.activeElement), true);
        await p.locator('#uiSettingsToggle').click();
        const settingsBounds = await p.locator('#uiSettingsPanel').boundingBox();
        assert(settingsBounds.x >= 0 && settingsBounds.x + settingsBounds.width <= 375);
        await p.keyboard.press('Escape');
        await openNav(p);
        await p.locator('.shell-link[href="/topic-video"]').click();
        await p.waitForURL(base + '/topic-video');
        assert.equal(await p.locator('main').evaluate(e => e.inert), false);
        await context.close();
        assert.deepEqual(errors, []);
        fs.writeFileSync(path.join(out, 'report.json'), JSON.stringify({ states: report.length, interactions: 'passed', errors, interceptedMutations: [...new Set(posts)], report }, null, 2));
        console.log(JSON.stringify({ states: report.length, interactions: 'passed', errors: errors.length }));
    } finally { await browser.close(); }
})().catch(e => { console.error(e); process.exitCode = 1; });
