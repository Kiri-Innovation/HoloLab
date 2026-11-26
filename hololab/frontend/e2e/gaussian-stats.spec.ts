import { test, expect } from '@playwright/test';

const origin = process.env.GAUSSIAN_RUNTIME_ORIGIN || '';
test.use({ viewport: { width: 430, height: 430 } });

test.beforeEach(async ({ page }) => {
  await page.addInitScript(() => {
    window.addEventListener('message', event => {
      if (event.data?.type === 'hololab-viewer-ready') {
        window.postMessage({ type: 'set-render-scale', scale: .25 }, location.origin);
      }
    });
    localStorage.setItem('colmaputil.default_view', JSON.stringify({
      v: 2, orbitTarget: [0, 0, 0], orbitRadius: 10, yaw: 0, pitch: 0, fov: 60,
    }));
    localStorage.setItem('colmaputil.ftgsply.playback', JSON.stringify({ mode: 'manual', time: .5, direction: 1 }));
  });
});

// A non-row-aligned static PLY verifies that texture padding is not counted.
function staticPly(count: number) {
  const fields = ['x','y','z','f_dc_0','f_dc_1','f_dc_2','opacity','scale_0','scale_1','scale_2','rot_0','rot_1','rot_2','rot_3'];
  const header = Buffer.from(['ply','format binary_little_endian 1.0',`element vertex ${count}`,
    ...fields.map(name => `property float ${name}`),'end_header',''].join('\n'));
  const data = Buffer.alloc(count * fields.length * 4);
  for (let row = 0; row < count; row++) {
    const values = [row / count - .5,0,0,1,0,0,1,-3,-3,-3,1,0,0,0];
    values.forEach((value, i) => data.writeFloatLE(value, (row * fields.length + i) * 4));
  }
  return Buffer.concat([header, data]);
}

test('static PLY shows exact source count and decimal size with only the existing two requests', async ({ page }) => {
  const bytes = staticPly(257), requests: string[] = [];
  await page.route(url => url.pathname === '/stats-fixture.ply', route => {
    const range = route.request().headers()['range'];
    requests.push(range || 'model');
    return route.fulfill({ status: range ? 206 : 200,
      headers: range ? { 'content-range': `bytes 0-0/${bytes.length}` } : {},
      contentType: 'application/octet-stream', body: range ? bytes.subarray(0,1) : bytes });
  });
  await page.goto(`${origin}/colmaputil/index.html?embed=splatv&format=ply-3dgs&src=/stats-fixture.ply`);
  await expect(page.locator('.splatv-stats')).toHaveText(`${Math.round(bytes.length / 100) / 10}KB · 257 points`);
  expect(requests.sort()).toEqual(['bytes=0-0','model']);
  await expect(page.getByRole('slider')).toHaveCount(0);
  expect(await page.locator('.splatv-stats').evaluate(element => getComputedStyle(element).pointerEvents)).toBe('none');
});

test('failed model and failed stat do not display an error-page size or fabricated zero', async ({ page }) => {
  await page.route(url => url.pathname === '/missing.ftgs.ply', route => route.fulfill({ status: 404, body: 'missing' }));
  await page.goto(`${origin}/colmaputil/index.html?embed=ftgsply&src=/missing.ftgs.ply`);
  await expect(page.getByRole('alert')).toContainText('加载失败');
  await expect(page.locator('.splatv-stats')).toHaveCount(0);
});

test('real FTGS member displays stats below helpers and leaves playback/pointer controls intact', async ({ page }) => {
  const asset = process.env.FTGS_STATS_ASSET, expected = process.env.FTGS_STATS_TEXT;
  test.skip(!asset || !expected, 'Set a real FTGS member URL and expected metadata');
  test.setTimeout(120_000);
  const requests: string[] = [];
  page.on('request', request => {
    if (request.url().includes(asset!)) requests.push(request.headers()['range'] || request.method());
  });
  await page.goto(`${origin}/colmaputil/index.html?embed=ftgsply&src=${encodeURIComponent(asset!)}`);
  const stats = page.locator('.splatv-stats');
  await expect(stats).toHaveText(expected!, { timeout: 60_000 });
  expect(requests.sort()).toEqual(['GET','bytes=0-0']);
  const helpers = page.locator('.splatv-helpers').first();
  const a = (await stats.boundingBox())!, b = (await helpers.boundingBox())!;
  expect(a.y).toBeGreaterThanOrEqual(b.y + b.height);
  await helpers.click();
  await expect(helpers).toHaveAttribute('data-helper-mode', 'axes');
  // Text does not intercept pointer input to the canvas beneath it.
  await page.mouse.click(a.x + 2, a.y + 2);
  await expect(page.locator('main')).toHaveAttribute('data-active-focus','canvas');
  await page.keyboard.press('Escape');
  const slider = page.getByRole('slider');
  await slider.press('Home');
  await expect(slider).toHaveAttribute('aria-valuenow','0.000');
  await slider.press('Enter');
  await expect(slider).toHaveAttribute('data-mode','auto');
  await page.keyboard.press('Escape');
  await page.screenshot({ path: test.info().outputPath('ftgs-stats.png') });
});

test('legacy SplaTV shows size without claiming texture slots are exact points', async ({ page }) => {
  const asset = process.env.LEGACY_STATS_ASSET;
  test.skip(!asset, 'Set an existing legacy SplaTV URL');
  await page.goto(`${origin}/colmaputil/index.html?embed=splatv&hud=1&src=${encodeURIComponent(asset!)}`);
  await expect(page.getByText('首帧已就绪',{exact:true})).toBeVisible({timeout:60_000});
  await expect(page.locator('.splatv-stats')).toHaveText(/^[\d.]+[KMGTPE]?B$/);
});
