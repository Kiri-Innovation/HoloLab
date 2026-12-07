import { test, expect } from '@playwright/test';

const FIXTURE_SHELL =
  `<!doctype html><html><body style="margin:0"><div id="root"></div><script type="module">import RefreshRuntime from '/@react-refresh';RefreshRuntime.injectIntoGlobalHook(window);window.$RefreshReg$=()=>{};window.$RefreshSig$=()=>type=>type;window.__vite_plugin_react_preamble_installed__=true;</script><script type="module" src="/e2e/fixtures/preview-load-order.tsx"></script></body></html>`;

const TINY_PNG = Buffer.from(
  'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+X2m0AAAAASUVORK5CYII=',
  'base64',
);

async function setupControlledNetwork(page: import('@playwright/test').Page, delayMs = 60) {
  const handleOrder: string[] = [];
  const proxyOrder: string[] = [];

  await page.route('**/order-test*', (route) =>
    route.fulfill({ contentType: 'text/html', body: FIXTURE_SHELL }),
  );

  await page.route('**/api/handles/*', async (route) => {
    const pathname = new URL(route.request().url()).pathname;
    if (pathname.endsWith('/summary')) {
      const hid = pathname.split('/')[3];
      await new Promise((r) => setTimeout(r, 15));
      return route.fulfill({
        contentType: 'application/json',
        body: JSON.stringify({ handle_id: hid, kind: 'file', fields: {} }),
      });
    }
    const hid = pathname.split('/').pop()!;
    handleOrder.push(hid);
    await new Promise((r) => setTimeout(r, delayMs));
    return route.fulfill({
      contentType: 'application/json',
      body: JSON.stringify({
        handle_id: hid,
        node_id: 'n1',
        proxy_url: `/proxy/n1/img/${hid}.png`,
        storage: 'file',
        absolute_path: `/tmp/${hid}.png`,
        deleted_ts: null,
        tags: ['image'],
        preview: { viewer: 'image', member: null },
        dim_labels: null,
        dim_sizes: null,
      }),
    });
  });

  await page.route('**/proxy/**', async (route) => {
    const pathname = new URL(route.request().url()).pathname;
    const match = /\/(h-[^/.]+)\.png/.exec(pathname);
    if (match) proxyOrder.push(match[1]);
    await new Promise((r) => setTimeout(r, 25));
    return route.fulfill({ contentType: 'image/png', body: TINY_PNG });
  });

  return { handleOrder, proxyOrder };
}

test.describe('downstream-to-upstream preview loading order', () => {
  test('fork + diamond merge + ViewNode loads leaves before intermediate branches and root last', async ({ page }) => {
    const { handleOrder, proxyOrder } = await setupControlledNetwork(page, 60);
    await page.goto('/order-test?scenario=diamond');

    await expect.poll(() => handleOrder.length, { timeout: 10000 }).toBe(5);
    // Downstream leaves (final, side_leaf) MUST start before mid branches (mid_top, mid_bot), and root LAST!
    expect(handleOrder).toEqual([
      'h-final',
      'h-side_leaf',
      'h-mid_top',
      'h-mid_bot',
      'h-root',
    ]);

    await expect.poll(() => proxyOrder.length, { timeout: 10000 }).toBeGreaterThanOrEqual(4);
    expect(proxyOrder.indexOf('h-final')).toBeLessThan(proxyOrder.indexOf('h-root'));
    expect(proxyOrder.indexOf('h-side_leaf')).toBeLessThan(proxyOrder.indexOf('h-root'));
  });

  test('cycles, isolated nodes, self-loops, dangling edges, and dynamic reprioritization stay safe and downstream-first', async ({ page }) => {
    const { handleOrder } = await setupControlledNetwork(page, 50);
    await page.goto('/order-test?scenario=cycle');

    await expect.poll(() => handleOrder.length, { timeout: 10000 }).toBe(5);
    // Connected sink loads first, then isolated node, then upstream src, then pure closed cycle (never stalls!)
    expect(handleOrder[0]).toBe('h-sink');
    expect(handleOrder[1]).toBe('h-solo');
    expect(handleOrder[2]).toBe('h-src');
    expect(handleOrder.slice(3).sort()).toEqual(['h-cyc_a', 'h-cyc_b']);

    // Dynamically enqueue low-priority upstream handles + a newly added high-priority leaf
    const startIdx = handleOrder.length;
    await page.evaluate(() => (window as unknown as { __triggerDynamicLeaf: () => Promise<unknown> }).__triggerDynamicLeaf());
    const dynOrder = handleOrder.slice(startIdx);
    // Concurrency=2 takes first two immediately (h-dyn-root, h-dyn-mid-a), then h-dyn-leaf MUST preempt queued h-dyn-mid-b!
    expect(dynOrder.indexOf('h-dyn-leaf')).toBeLessThan(dynOrder.indexOf('h-dyn-mid-b'));
  });

  test('long 10-stage chain with side branch loads terminal outputs strictly before upstream inputs', async ({ page }) => {
    const { handleOrder } = await setupControlledNetwork(page, 30);
    await page.goto('/order-test?scenario=long');

    await expect.poll(() => handleOrder.length, { timeout: 15000 }).toBe(11);
    // Both terminal leaves (s9 rightmost, branch_leaf) MUST be the very first two requests!
    expect(handleOrder.slice(0, 2)).toEqual(['h-s9', 'h-branch_leaf']);
    // Strictly reverse topological along the 10-stage spine: s9 -> s8 -> ... -> s1 -> s0!
    const spine = handleOrder.filter((id) => /^h-s\d+$/.test(id));
    expect(spine).toEqual([
      'h-s9',
      'h-s8',
      'h-s7',
      'h-s6',
      'h-s5',
      'h-s4',
      'h-s3',
      'h-s2',
      'h-s1',
      'h-s0',
    ]);
  });
});
