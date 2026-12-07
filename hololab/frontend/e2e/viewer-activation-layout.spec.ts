import { test, expect } from '@playwright/test';

const FIXTURE_SHELL = (entry: string) =>
  `<!doctype html><html><body style="margin:0"><div id="root"></div><script type="module">import RefreshRuntime from '/@react-refresh';RefreshRuntime.injectIntoGlobalHook(window);window.$RefreshReg$=()=>{};window.$RefreshSig$=()=>type=>type;window.__vite_plugin_react_preamble_installed__=true;</script><script type="module" src="${entry}"></script></body></html>`;

for (const dpr of [1, 2]) {
  test.describe(`viewer activation layout & scrollbar contract (DPR=${dpr})`, () => {
    test.use({ viewport: { width: 1600, height: 900 }, deviceScaleFactor: dpr });

    test('short exact-fit NodeViewerFrame and sibling viewers keep invariant dimensions with zero spurious overflow', async ({ page }) => {
      const shortHtml = `<!doctype html><html><head><style>
        *{box-sizing:border-box}html,body{margin:0;padding:0;background:#101216;color:#eee}
        #app{height:300px;padding:12px;border:1px solid #334;font:12px sans-serif}
      </style></head><body><div id="app">Exact-fit short viewer (300px)</div><script>
        function send(){
          const h = Math.ceil(document.getElementById('app').getBoundingClientRect().height);
          parent.postMessage({type:'hololab-viewer-resize', viewer_id:'custom', height:h}, location.origin);
        }
        window.addEventListener('load', send);
        send();
      </script></body></html>`;

      await page.route('**/pack-assets/**', (route) =>
        route.fulfill({ contentType: 'text/html; charset=utf-8', body: shortHtml }),
      );
      await page.route('**/fixture-square*', (route) =>
        route.fulfill({ contentType: 'text/html; charset=utf-8', body: '<!doctype html><html><body style="margin:0;background:#111"></body></html>' }),
      );
      await page.route('**/colmaputil/index.html*', (route) =>
        route.fulfill({
          contentType: 'text/html; charset=utf-8',
          body: '<!doctype html><html><body style="margin:0;background:#000"><script>parent.postMessage({type:"colmap-ready"},location.origin);</script></body></html>',
        }),
      );
      await page.route('**/lagsplat-viewer.html*', (route) =>
        route.fulfill({ contentType: 'text/html; charset=utf-8', body: '<!doctype html><html><body style="margin:0;background:#000"></body></html>' }),
      );
      await page.route('**/scroll-test?*', (route) =>
        route.fulfill({ contentType: 'text/html', body: FIXTURE_SHELL('/e2e/fixtures/viewer-activation-layout.tsx') }),
      );

      await page.goto('/scroll-test?mode=short');
      const customGate = page.locator('.react-flow__node[data-id="custom"] [data-viewer-interaction]');
      const customIframe = customGate.locator('iframe');
      await expect(customIframe).toHaveCount(1);
      await expect.poll(() => customIframe.evaluate((el) => el.offsetHeight)).toBe(302);

      const measureIframe = (loc: typeof customIframe) =>
        loc.evaluate((el) => {
          const cs = getComputedStyle(el);
          const doc = el.contentDocument;
          const de = doc?.documentElement;
          return {
            offW: el.offsetWidth,
            offH: el.offsetHeight,
            cliW: el.clientWidth,
            cliH: el.clientHeight,
            styleBdr: el.style.border,
            bdrTop: cs.borderTopWidth,
            outline: cs.outlineStyle,
            hasGate: Boolean(doc?.getElementById('hololab-host-scroll-gate')),
            htmlCliW: de?.clientWidth ?? 0,
            htmlScrW: de?.scrollWidth ?? 0,
            htmlCliH: de?.clientHeight ?? 0,
            htmlScrH: de?.scrollHeight ?? 0,
          };
        });

      const before = await measureIframe(customIframe);
      expect(before.offH).toBe(302);
      expect(before.cliH).toBe(300);
      expect(before.bdrTop).toBe('1px');
      expect(before.hasGate).toBe(true);

      await customGate.click();
      await expect(customGate).toHaveAttribute('data-viewer-interaction', 'active');
      const after = await measureIframe(customIframe);
      expect(after.offW).toBe(before.offW);
      expect(after.offH).toBe(before.offH);
      expect(after.cliW).toBe(before.cliW);
      expect(after.cliH).toBe(before.cliH);
      expect(after.bdrTop).toBe('1px');
      expect(after.styleBdr).toContain('1px solid');
      expect(after.outline).toBe('solid');
      expect(after.hasGate).toBe(false);
      expect(after.htmlScrH).toBeLessThanOrEqual(after.htmlCliH);
      expect(after.htmlScrW).toBeLessThanOrEqual(after.htmlCliW);

      for (const fam of ['lagsplat', 'square', 'colmap']) {
        const g = page.locator(`.react-flow__node[data-id="${fam}"] [data-viewer-interaction]`);
        const f = g.locator('iframe');
        await expect(f).toHaveCount(1);
        const b = await measureIframe(f);
        await g.click({ force: true });
        await expect(g).toHaveAttribute('data-viewer-interaction', 'active');
        const a = await measureIframe(f);
        expect(a.offW).toBe(b.offW);
        expect(a.offH).toBe(b.offH);
        expect(a.cliW).toBe(b.cliW);
        expect(a.cliH).toBe(b.cliH);
        expect(a.bdrTop).toBe('1px');
        expect(a.styleBdr).toContain('1px solid');
        expect(a.outline).toBe('solid');
      }
    });

    test('tall NodeViewerFrame and ViewerScrollRegion preserve canvas wheel while inactive and scroll when active', async ({ page }) => {
      const tallHtml = `<!doctype html><html><head><style>
        *{box-sizing:border-box}html,body{margin:0;padding:0;background:#101216;color:#eee}
        #app{height:850px;padding:12px;font:12px sans-serif}
      </style></head><body><div id="app">Tall content viewer (850px)</div><script>
        function send(){
          const h = Math.ceil(document.getElementById('app').getBoundingClientRect().height);
          parent.postMessage({type:'hololab-viewer-resize', viewer_id:'training_diagnostics', height:h}, location.origin);
        }
        window.addEventListener('load', send);
        send();
      </script></body></html>`;

      await page.route('**/pack-assets/**', (route) =>
        route.fulfill({ contentType: 'text/html; charset=utf-8', body: tallHtml }),
      );
      await page.route('**/fixture-text', (route) =>
        route.fulfill({ body: Array.from({ length: 120 }, (_, i) => `Diagnostic line ${i}`).join('\n') }),
      );
      await page.route('**/scroll-test?*', (route) =>
        route.fulfill({ contentType: 'text/html', body: FIXTURE_SHELL('/e2e/fixtures/viewer-activation-layout.tsx') }),
      );

      await page.goto('/scroll-test?mode=tall');
      const viewport = page.locator('.react-flow__viewport');
      const getTransform = () => viewport.evaluate((el) => getComputedStyle(el).transform);

      const customGate = page.locator('.react-flow__node[data-id="custom"] [data-viewer-interaction]');
      const customIframe = customGate.locator('iframe');
      await expect(customIframe).toHaveCount(1);
      await expect.poll(() => customIframe.evaluate((el) => el.offsetHeight)).toBe(520);

      const getFrameScrollTop = () =>
        customIframe.evaluate((el) => el.contentDocument!.scrollingElement!.scrollTop);
      const before = await customIframe.evaluate((el) => ({
        offW: el.offsetWidth,
        offH: el.offsetHeight,
        cliW: el.clientWidth,
        cliH: el.clientHeight,
        bdrTop: getComputedStyle(el).borderTopWidth,
        hasGate: Boolean(el.contentDocument?.getElementById('hololab-host-scroll-gate')),
        scrH: el.contentDocument!.documentElement.scrollHeight,
      }));
      expect(before.scrH).toBeGreaterThan(before.cliH);
      expect(before.hasGate).toBe(true);

      await customGate.hover();
      const tBefore = await getTransform();
      await page.mouse.wheel(0, 120);
      await expect.poll(getTransform).not.toBe(tBefore);
      expect(await getFrameScrollTop()).toBe(0);

      await customGate.click();
      await expect(customGate).toHaveAttribute('data-viewer-interaction', 'active');
      const after = await customIframe.evaluate((el) => ({
        offW: el.offsetWidth,
        offH: el.offsetHeight,
        cliW: el.clientWidth,
        cliH: el.clientHeight,
        bdrTop: getComputedStyle(el).borderTopWidth,
        styleBdr: el.style.border,
        outline: getComputedStyle(el).outlineStyle,
        hasGate: Boolean(el.contentDocument?.getElementById('hololab-host-scroll-gate')),
      }));
      expect(after.offW).toBe(before.offW);
      expect(after.offH).toBe(before.offH);
      expect(after.cliW).toBe(before.cliW);
      expect(after.cliH).toBe(before.cliH);
      expect(after.bdrTop).toBe('1px');
      expect(after.styleBdr).toContain('1px solid');
      expect(after.outline).toBe('solid');
      expect(after.hasGate).toBe(false);

      await customGate.hover();
      const tFocused = await getTransform();
      await page.mouse.wheel(0, 160);
      await expect.poll(getFrameScrollTop).toBeGreaterThan(0);
      expect(await getTransform()).toBe(tFocused);

      const textGate = page.locator('.react-flow__node[data-id="text"] [data-viewer-interaction]');
      await expect(textGate).toHaveCount(1);
      const tTextBefore = await textGate.evaluate((el) => ({
        offW: el.offsetWidth,
        cliW: el.clientWidth,
        bdrTop: getComputedStyle(el).borderTopWidth,
      }));
      await textGate.click();
      await expect(textGate).toHaveAttribute('data-viewer-interaction', 'active');
      const tTextAfter = await textGate.evaluate((el) => ({
        offW: el.offsetWidth,
        cliW: el.clientWidth,
        bdrTop: getComputedStyle(el).borderTopWidth,
        styleBdr: el.style.border,
        outline: getComputedStyle(el).outlineStyle,
      }));
      expect(tTextAfter.offW).toBe(tTextBefore.offW);
      expect(tTextAfter.cliW).toBe(tTextBefore.cliW);
      expect(tTextAfter.bdrTop).toBe('1px');
      expect(tTextAfter.styleBdr).toContain('1px solid');
      expect(tTextAfter.outline).toBe('solid');
    });
  });
}
