import { test, expect } from '@playwright/test';

// fixtures/model-download-server.py --build <isolated vendor build> --fixtures
// <directory containing a.ply, a.ftgs.ply, b.ftgs.ply, a.splatv> --port 8858
// Use disposable fixture copies; the server only changes in-memory generation.
const origin = process.env.MODEL_PROGRESS_ORIGIN || '';
test.skip(!origin, 'Requires the isolated streamed fixture server');
test.use({ viewport: { width: 430, height: 430 } });
const viewer = (asset: string, format = 'ftgsply') => `${origin}/colmaputil/index.html?embed=${format === 'ftgsply' ? 'ftgsply' : 'splatv'}${format === 'ply' ? '&format=ply-3dgs' : ''}&src=${encodeURIComponent(asset)}`;

test.beforeEach(async ({ page }) => {
  await page.addInitScript(() => {
    window.addEventListener('message', e => {
      if (e.data?.type === 'hololab-viewer-ready') window.postMessage({ type: 'set-render-scale', scale: .25 }, location.origin);
    });
    localStorage.setItem('colmaputil.default_view', JSON.stringify({v:2,orbitTarget:[0,0,0],orbitRadius:10,yaw:0,pitch:0,fov:60}));
    localStorage.setItem('colmaputil.ftgsply.playback', JSON.stringify({mode:'manual',time:.5,direction:1}));
  });
});

for (const format of ['ply','ftgsply','splatv']) {
  for (const mode of ['slow','unknown']) {
    test(`${format} real chunked ${mode} download and first frame`, async ({ page }) => {
      const suffix = format === 'ftgsply' ? 'ftgs.ply' : format;
      const asset = `/fixtures/handle-a.${suffix}?mode=${mode}`;
      const requests: string[] = [];
      page.on('request', r => { if (new URL(r.url()).pathname === `/fixtures/handle-a.${suffix}`) requests.push(r.headers()['range'] || r.method()); });
      await page.goto(viewer(asset,format));
      const status = page.locator('.splatv-download'), bar = status.locator('progress');
      await expect(status).toContainText('下载中');
      await page.waitForFunction(() => {
        const p = document.querySelector('progress');
        return p && (!p.hasAttribute('value') || p.value > 0 && p.value < p.max);
      });
      if (mode === 'slow') {
        const values = await status.evaluate(element => {
          const p=element.querySelector('progress')!;
          return {value:p.value,max:p.max,text:element.querySelector('span')!.textContent};
        });
        expect(values.text).toBe(`下载中 ${Math.floor(values.value / values.max * 100)}%`);
        await expect.poll(() => bar.evaluate((p: HTMLProgressElement) => p.value)).toBeGreaterThan(values.value);
      } else {
        await expect(bar).not.toHaveAttribute('value');
        await expect(status).not.toContainText('%');
        await expect(status).toContainText('已接收');
      }
      await page.screenshot({path:test.info().outputPath(`${format}-${mode}-download.png`)});
      await expect(status).toHaveCount(0,{timeout:60_000});
      await expect(page.locator('.splatv-stats')).toContainText(format === 'splatv' ? 'MB' : 'points');
      expect(requests.sort()).toEqual(['GET','bytes=0-0']);
    });
  }
}

for (const mode of ['error','cut']) test(`${mode} never claims ready`,async({page})=>{
  await page.goto(viewer(`/fixtures/handle-a.ftgs.ply?mode=${mode}`));
  await expect(page.locator('.splatv-download')).toHaveText('加载失败',{timeout:30_000});
  await expect(page.locator('.splatv-stats')).toHaveCount(0);
});

test('cached same URL revalidates, and a changed representation replaces the old model',async({page,request})=>{
  await request.post(origin+'/fixture-generation',{data:{generation:1}});
  const asset='/fixtures/mutable.ftgs.ply?mode=cache&test='+Date.now();
  await page.goto(viewer(asset));
  await expect(page.locator('.splatv-stats')).toContainText('3K points');
  await page.reload();
  await expect(page.locator('.splatv-stats')).toContainText('3K points');
  await request.post(origin+'/fixture-generation',{data:{generation:2}});
  await page.reload();
  await expect(page.locator('.splatv-stats')).toContainText('5.1K points');
  const logs=await (await request.get(origin+'/fixture-log')).json();
  const statuses=logs.filter((x:any)=>x.url===asset&&!x.range).map((x:any)=>x.status);
  expect(statuses).toEqual([200,304,200]);
});

test('switching iframe to a different handle cancels old transfer and keeps the new model',async({page,request})=>{
  await page.goto(`${origin}/colmaputil/index.html?embed=ftgsply`);
  await page.evaluate(src=>{const frame=document.createElement('iframe');frame.id='test-viewer';frame.src=src;frame.style.cssText='width:430px;height:430px';document.body.replaceChildren(frame);},viewer('/fixtures/handle-a.ftgs.ply?mode=slow&switch=1'));
  const frame=page.frameLocator('#test-viewer');
  await expect(frame.locator('.splatv-download')).toContainText('下载中');
  await page.locator('#test-viewer').evaluate((f:HTMLIFrameElement,src)=>{f.src=src;},viewer('/fixtures/handle-b.ftgs.ply?mode=cache'));
  await expect(frame.locator('.splatv-stats')).toContainText('5.1K points');
  await expect(frame.locator('.splatv-download')).toHaveCount(0);
  await page.waitForTimeout(200);
  await expect(frame.locator('.splatv-stats')).toContainText('5.1K points');
  const logs=await (await request.get(origin+'/fixture-log')).json();
  const old=logs.find((x:any)=>x.url.includes('switch=1')&&!x.range);
  expect(old.cancelled).toBe(true);
});

test('same-origin session cookies and Vary prevent cross-account fixture reuse',async({page,context})=>{
  await context.addCookies([{name:'fixture-account',value:'a',url:origin}]);
  const url=viewer('/fixtures/account.ftgs.ply?mode=cache');
  await page.goto(url);await expect(page.locator('.splatv-stats')).toContainText('3K points');
  await context.addCookies([{name:'fixture-account',value:'b',url:origin}]);
  await page.reload();await expect(page.locator('.splatv-stats')).toContainText('5.1K points');
});
