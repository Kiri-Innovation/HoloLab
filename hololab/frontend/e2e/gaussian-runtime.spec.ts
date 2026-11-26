import { test, expect } from '@playwright/test';

// Exercise the built renderer, never replace the iframe with stub HTML.
// Set GAUSSIAN_RUNTIME_ORIGIN for an isolated build or the deployed gateway.
const origin = process.env.GAUSSIAN_RUNTIME_ORIGIN || '';
test.use({ viewport: { width: 320, height: 260 } });

for (const embed of ['ftgsply', 'splatv']) {
  test(`${embed} enters the shared Gaussian runtime`, async ({ page }) => {
    await page.goto(`${origin}/colmaputil/index.html?embed=${embed}`);
    await expect(page.locator('.splatv-benchmark')).toBeVisible();
    await expect(page.getByText('COLMAP Util', { exact: true })).toHaveCount(0);
  });
}

test('COLMAP retains its own application entry', async ({ page }) => {
  await page.goto(`${origin}/colmaputil/index.html?embed=1`);
  await expect(page.locator('.splatv-benchmark')).toHaveCount(0);
  await expect(page.locator('canvas')).toBeVisible();
});

for (const [embed, variable, worker] of [
  ['ftgsply', 'FTGS_RUNTIME_ASSET', 'FTGS 4DGS'],
  ['splatv', 'SPLATV_RUNTIME_ASSET', 'Worker'],
] as const) {
  test(`${embed} renders a real artifact and responds to time`, async ({ page }) => {
    const asset = process.env[variable];
    test.skip(!asset, `Set ${variable} to an existing same-origin artifact URL`);
    test.setTimeout(180_000);
    const logs: string[] = [], errors: string[] = [];
    page.on('console', message => logs.push(message.text()));
    page.on('pageerror', error => errors.push(error.message));
    await page.addInitScript(({ embed }) => {
      // Use the real host scale protocol to keep software WebGL checks small.
      window.addEventListener('message', event => {
        if (event.data?.type === 'hololab-viewer-ready') {
          window.postMessage({ type: 'set-render-scale', scale: .25 }, location.origin);
        }
      });
      localStorage.setItem(`colmaputil.${embed}.playback`, JSON.stringify({ mode: 'manual', time: .5, direction: 1 }));
      localStorage.setItem('colmaputil.default_view', JSON.stringify({
        v: 2, orbitTarget: [0, 0, 0], orbitRadius: 10, yaw: 0, pitch: 0, fov: 60,
      }));
    }, { embed });
    await page.goto(`${origin}/colmaputil/index.html?embed=${embed}&hud=1&src=${encodeURIComponent(asset!)}`);
    const canvas = page.locator('canvas');
    await expect(page.getByText('首帧已就绪', { exact: true })).toBeVisible({ timeout: 120_000 });
    if (embed === 'ftgsply') {
      expect(logs.some(line => line.includes(worker) && line.includes('排序完成'))).toBeTruthy();
    }
    expect(errors).toEqual([]);
    const slider = page.getByRole('slider');
    // Wait for real worker results and submitted frames, not merely HUD text.
    const frameCount = () => canvas.evaluate((element: HTMLCanvasElement) =>
      (element as HTMLCanvasElement & { __holoRenderStats: { frames: number } }).__holoRenderStats.frames);
    const sortCount = () => canvas.evaluate((element: HTMLCanvasElement) =>
      (element as HTMLCanvasElement & { __holoRenderStats: { sortResults: number } }).__holoRenderStats.sortResults);
    const initial = await frameCount();
    const initialSort = await sortCount();
    expect(initialSort).toBeGreaterThan(0);
    await slider.press('Home');
    await page.keyboard.press('Escape');
    await expect(slider).toHaveAttribute('aria-valuenow', '0.000');
    await expect.poll(frameCount, { timeout: 30_000 }).toBeGreaterThan(initial);
    await expect.poll(sortCount, { timeout: 30_000 }).toBeGreaterThan(initialSort);
    const sceneOnly = '.splatv-hud,.splatv-time-control,.splatv-build,.splatv-helpers { visibility: hidden !important; }';
    const firstPath = test.info().outputPath(`${embed}-t0.png`);
    const first = await canvas.screenshot({ path: firstPath, style: sceneOnly });
    const changed = await frameCount();
    const changedSort = await sortCount();
    await slider.press('End');
    await page.keyboard.press('Escape');
    await expect(slider).toHaveAttribute('aria-valuenow', '1.000');
    await expect.poll(frameCount, { timeout: 30_000 }).toBeGreaterThan(changed);
    await expect.poll(sortCount, { timeout: 30_000 }).toBeGreaterThan(changedSort);
    const lastPath = test.info().outputPath(`${embed}-t1.png`);
    const last = await canvas.screenshot({ path: lastPath, style: sceneOnly });
    expect(first.equals(last)).toBe(false);
    await test.info().attach(`${embed}-t0`, { path: firstPath, contentType: 'image/png' });
    await test.info().attach(`${embed}-t1`, { path: lastPath, contentType: 'image/png' });
    await slider.press('Enter');
    await expect(slider).toHaveAttribute('data-mode', 'auto');
    await expect.poll(() => slider.getAttribute('aria-valuenow')).not.toBe('1.000');
    await page.keyboard.press('Escape');
  });
}
