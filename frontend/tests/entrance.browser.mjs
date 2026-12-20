import { chromium } from 'playwright';
import assert from 'node:assert/strict';

const browser = await chromium.launch({ headless: true });
const origin = process.env.TEST_ORIGIN || 'http://127.0.0.1:18922';
try {
  for (const delay of [0, 350, 2200]) {
    const page = await browser.newPage();
    const errors = [];
    let navigations = 0;
    page.on('framenavigated', frame => { if (frame === page.mainFrame()) navigations++; });
    page.on('pageerror', error => errors.push(error.message));
    let before;
    if (delay) await page.route('**/assets/index-*.js', async route => {
      await new Promise(resolve => setTimeout(resolve, delay));
      before = await page.evaluate(() => [...document.querySelectorAll('.service-section,.nav-card')].map(e => {
        const a=e.getAnimations()[0]; return { start: a?.startTime, time:a?.currentTime, opacity:getComputedStyle(e).opacity };
      }));
      await route.continue();
    });
    for (let navigation=0; navigation<2; navigation++) {
      if (navigation) await page.reload();
      else await page.goto(origin);
      await page.waitForSelector('dialog', {state:'attached'});
      const after = await page.evaluate(() => [...document.querySelectorAll('.service-section,.nav-card')].map(e => {
        const a=e.getAnimations()[0]; return {start:a?.startTime,opacity:getComputedStyle(e).opacity};
      }));
      assert.ok(after.length>0);
      if (before) for(let i=0;i<before.length;i++) {
        if(before[i].start!=null && after[i].start!=null) assert.ok(Math.abs(before[i].start-after[i].start)<5, 'Animation timeline restarted');
        if(before[i].start==null) assert.equal(after[i].opacity,'1','Completed entrance replayed');
      }
      await page.waitForTimeout(150);
      assert.equal(navigations, navigation + 1, 'Unexpected SSE-triggered reload');
      assert.deepEqual(errors, []);
      assert.equal(await page.evaluate(()=>performance.getEntriesByType('navigation').length),1);
    }
    console.log(`normal/refresh delay=${delay}: passed`);
    await page.close();
  }
  const nojs=await browser.newPage({javaScriptEnabled:false});
  await nojs.goto(origin); assert.ok(await nojs.locator('.nav-card').count()>0);
  await nojs.waitForTimeout(2500); assert.equal(await nojs.locator('.nav-card').first().evaluate(e=>getComputedStyle(e).opacity),'1');
  console.log('no JavaScript: passed'); await nojs.close();
  const reduced=await browser.newPage({reducedMotion:'reduce'});
  await reduced.goto(origin); await reduced.waitForSelector('dialog',{state:'attached'});
  assert.equal(await reduced.locator('.nav-card').first().evaluate(e=>getComputedStyle(e).opacity),'1');
  console.log('reduced motion: passed'); await reduced.close();
  if (!process.env.TEST_ORIGIN) {
    const page = await browser.newPage();
    await page.addInitScript(() => {
      Object.defineProperty(navigator, 'clipboard', {value: {writeText(value) { window.copied = value; }}});
    });
    await page.goto(origin);
    await page.locator('button.nav-card').first().click();
    await page.locator('.code-block').hover();
    await page.locator('.code-copy').click();
    assert.equal(await page.evaluate(() => window.copied), 'int a;\n\n  int b;\n');
    console.log('multiline copy: passed');
  }
} finally {await browser.close();}
