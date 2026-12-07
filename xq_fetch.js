#!/usr/bin/env node
/**
 * 雪球公开主页采集（无头浏览器）。
 * 背景：user_timeline JSON 接口被 WAF 拦截，改用 Playwright 渲染公开主页读取 article 卡片。
 * 输出：stdout 为 JSON 字符串数组（每张卡片的 innerText）。
 * 依赖：npm i playwright && npx playwright install chromium
 */
const { chromium } = require('playwright');

const PROFILE_URL = 'https://www.xueqiu.com/u/1247347556';
const UA = 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36';

async function dismissOverlays(page) {
  for (let i = 0; i < 4; i++) {
    let clicked = false;
    for (const text of ['跳过', '关闭']) {
      try {
        const loc = page.getByText(text, { exact: true }).first();
        if (await loc.count() && await loc.isVisible({ timeout: 1000 })) {
          await loc.click({ timeout: 3000 });
          clicked = true;
          await page.waitForTimeout(1200);
          break;
        }
      } catch (e) { /* 浮层可能不存在，忽略 */ }
    }
    if (!clicked) break;
  }
}

(async () => {
  const browser = await chromium.launch({ headless: true, args: ['--no-sandbox', '--disable-dev-shm-usage'] });
  try {
    const ctx = await browser.newContext({
      userAgent: UA,
      locale: 'zh-CN',
      viewport: { width: 1440, height: 900 },
    });
    const page = await ctx.newPage();
    await page.goto(PROFILE_URL, { waitUntil: 'domcontentloaded', timeout: 60000 });
    await page.waitForTimeout(6000);
    await dismissOverlays(page);
    // 动态列表是异步渲染的，最多再等几轮直到出现卡片
    let n = await page.locator('article').count();
    for (let i = 0; i < 5 && n === 0; i++) {
      await page.waitForTimeout(1500);
      n = await page.locator('article').count();
    }
    // id 用 a.date-and-source 的 data-id（帖子数字 ID，稳定唯一），
    // 不用文本指纹——相对时间和互动数会变，导致每轮重复推送。
    const cards = await page.locator('article').evaluateAll(els => els.map(a => {
      let id = '';
      const anchor = a.querySelector('a.date-and-source, a.fake-anchor');
      if (anchor) id = anchor.getAttribute('data-id') || '';
      if (!id) {
        const m = (a.innerHTML || '').match(/\/(?:1247347556)\/(\d{6,})/);
        if (m) id = m[1];
      }
      return { id: String(id), text: (a.innerText || '').trim() };
    }).filter(x => x.text));
    if (!cards.length) throw new Error('页面未渲染出 article 卡片（可能被 WAF 拦截或页面改版）');
    process.stdout.write(JSON.stringify(cards));
  } finally {
    await browser.close();
  }
})().catch(e => {
  process.stderr.write('xq_fetch failed: ' + (e && e.message ? e.message : String(e)) + '\n');
  process.exit(1);
});
