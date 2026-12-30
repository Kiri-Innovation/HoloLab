import { test, expect } from "@playwright/test";

test("left workflow and packs sidebar scrolls independently without zooming canvas or covering bottom dock", async ({ page }) => {
  const packs = Array.from({ length: 30 }, (_, i) => ({
    name: `demo/pack-${String(i).padStart(2, "0")}`,
    version: "0.1.0",
    category: i < 15 ? "alpha" : "beta",
    description: `Pack ${i}`,
    manifest_hash: `hash-${i}`,
    node_ids: ["compute-1"],
    inputs: {},
    outputs: {},
    params: {},
  }));

  const variables = Object.fromEntries(
    Array.from({ length: 28 }, (_, i) => {
      const idx = String(i).padStart(2, "0");
      if (i % 4 === 0) return [`var_${idx}_path`, { type: "path", default: `/data/case_${idx}` }];
      if (i % 4 === 1) return [`var_${idx}_float`, { type: "float", default: i * 0.5 }];
      if (i % 4 === 2) return [`var_${idx}_bool`, { type: "bool", default: i % 2 === 0 }];
      return [`var_${idx}_text`, { type: "string", default: `value_${idx}` }];
    }),
  );

  const graph = {
    nodes: [
      {
        id: "n1",
        algorithm_name: packs[0].name,
        algorithm_version: packs[0].version,
        position: { x: 180, y: 120 },
        params: {},
        assigned_node_id: "compute-1",
        arrayed_toggle: false,
      },
    ],
    edges: [],
    variables,
  };

  await page.routeWebSocket("**", () => {});
  await page.route("**/api/**", async (route) => {
    const url = new URL(route.request().url());
    const path = url.pathname;
    let body: unknown = [];
    if (path === "/api/pack-catalog") {
      body = packs;
    } else if (path === "/api/nodes") {
      body = [
        {
          node_id: "compute-1",
          node_name: "Kiri4090",
          workspace_root: "/cloud/cloud-ssd2/hololab",
          packs,
          gpu: { count: 1, name: "NVIDIA GeForce RTX 4090", vram_bytes: 24 * 1024 ** 3 },
          connected_ts: 1,
        },
      ];
    } else if (path === "/api/nodes/metrics/history") {
      body = { sample_interval_s: 3, nodes: {} };
    } else if (path === "/api/workflows/wf-scroll") {
      body = {
        workflow_id: "wf-scroll",
        name: "Sidebar Scroll Regression",
        graph,
        created_ts: 1,
        updated_ts: 1,
      };
    } else if (path === "/api/workflows/wf-scroll/device-bindings") {
      body = { workflow_id: "wf-scroll", revision: 1, bindings: { default: "compute-1" } };
    } else if (path === "/api/workflows/wf-scroll/artifact-roots") {
      body = { workflow_id: "wf-scroll", revision: 1, roots: {} };
    } else if (path === "/api/workflows/wf-scroll/cases") {
      body = { workflow_id: "wf-scroll", active_case_id: null, cases: [], attempts: [] };
    } else if (path === "/api/workflows/wf-scroll/runs") {
      body = [];
    } else if (path === "/api/capabilities/check") {
      body = {
        nodes: {
          n1: {
            status: "missing",
            source: "manifest",
            node_id: "compute-1",
            issues: [
              {
                item: "cuda",
                required: ">=12.0",
                actual: "none",
                remedy: "Check compute node GPU runtime.",
              },
            ],
          },
        },
      };
    } else if (path.endsWith("/analyze")) {
      body = {
        graph,
        environment_params: {},
        diagnostics: [],
      };
    } else if (path === "/api/jobs") {
      body = [];
    }
    await route.fulfill({ json: body });
  });

  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto("/w/wf-scroll");

  const leftSidebar = page.locator(".hl-left-sidebar");
  const leftTabs = page.locator(".hl-left-sidebar [role='tablist']");
  const workflowPanel = page.locator("#hl-left-panel-workflow");
  const scroller = page.locator(".hl-workflow-sidebar");
  const bottomDock = page.locator(".hl-compute-dock");
  const viewport = page.locator(".react-flow__viewport");

  await expect(scroller.locator(".hl-variable-list-row")).toHaveCount(28);
  await expect(bottomDock).toBeVisible();

  // Verify the flex scroll chain on the left dock.
  const layoutStyles = await page.evaluate(() => {
    const aside = document.querySelector(".hl-left-sidebar")!;
    const panel = document.querySelector("#hl-left-panel-workflow")!;
    const scrollEl = document.querySelector(".hl-workflow-sidebar")!;
    return {
      asideDisplay: getComputedStyle(aside).display,
      asideFlexDirection: getComputedStyle(aside).flexDirection,
      asideMinHeight: getComputedStyle(aside).minHeight,
      panelMinHeight: getComputedStyle(panel).minHeight,
      scrollerOverflowY: getComputedStyle(scrollEl).overflowY,
      scrollerOverscrollY: getComputedStyle(scrollEl).overscrollBehaviorY,
    };
  });
  expect(layoutStyles.asideDisplay).toBe("flex");
  expect(layoutStyles.asideFlexDirection).toBe("column");
  expect(layoutStyles.asideMinHeight).toBe("0px");
  expect(layoutStyles.panelMinHeight).toBe("0px");
  expect(layoutStyles.scrollerOverflowY).toBe("auto");
  expect(layoutStyles.scrollerOverscrollY).toBe("contain");

  // Helper to verify geometry + wheel scrolling + canvas isolation at any viewport size.
  const verifyScrollBehavior = async (label: string) => {
    const asideBox = (await leftSidebar.boundingBox())!;
    const tabsBox = (await leftTabs.boundingBox())!;
    const panelBox = (await workflowPanel.boundingBox())!;
    const bottomBox = (await bottomDock.boundingBox())!;

    // Panel stays inside the left sidebar and strictly above Compute Nodes · Pulse.
    expect(panelBox.y + panelBox.height, `${label}: panel bottom within aside`).toBeLessThanOrEqual(asideBox.y + asideBox.height + 1);
    expect(asideBox.y + asideBox.height, `${label}: aside strictly above bottom dock`).toBeLessThanOrEqual(bottomBox.y + 1);
    expect(bottomBox.height, `${label}: bottom dock stays visible`).toBeGreaterThanOrEqual(140);

    const metrics = await scroller.evaluate((el) => ({
      clientHeight: el.clientHeight,
      scrollHeight: el.scrollHeight,
      clientWidth: el.clientWidth,
      scrollWidth: el.scrollWidth,
    }));
    expect(metrics.scrollHeight, `${label}: content overflows vertically`).toBeGreaterThan(metrics.clientHeight + 200);
    expect(metrics.scrollWidth, `${label}: no horizontal overflow`).toBeLessThanOrEqual(metrics.clientWidth + 1);

    // Reset to top, record canvas transform, and wheel down inside the sidebar.
    await scroller.evaluate((el) => { el.scrollTop = 0; });
    const transformBefore = await viewport.evaluate((el) => getComputedStyle(el).transform);
    const scrollerBox = (await scroller.boundingBox())!;
    await page.mouse.move(scrollerBox.x + scrollerBox.width / 2, scrollerBox.y + scrollerBox.height / 2);

    // Scroll all the way to the bottom using real mouse wheel events.
    for (let i = 0; i < 12; i++) {
      await page.mouse.wheel(0, 260);
    }

    const afterScroll = await scroller.evaluate((el) => ({
      scrollTop: el.scrollTop,
      maxScroll: el.scrollHeight - el.clientHeight,
    }));
    expect(afterScroll.scrollTop, `${label}: mouse wheel moved scrollTop`).toBeGreaterThan(0);
    expect(Math.abs(afterScroll.scrollTop - afterScroll.maxScroll), `${label}: reached bottom`).toBeLessThanOrEqual(2);

    // Canvas must NOT have zoomed or panned from sidebar wheel events.
    const transformAfter = await viewport.evaluate((el) => getComputedStyle(el).transform);
    expect(transformAfter, `${label}: canvas transform unchanged`).toBe(transformBefore);

    // Tab header stayed pinned and bottom dock stayed intact.
    const tabsBoxAfter = (await leftTabs.boundingBox())!;
    const bottomBoxAfter = (await bottomDock.boundingBox())!;
    expect(tabsBoxAfter.y, `${label}: tabs stay pinned`).toBeCloseTo(tabsBox.y, 0);
    expect(bottomBoxAfter.y, `${label}: bottom dock unchanged`).toBeCloseTo(bottomBox.y, 0);

    // Last variable and bottom sections are visible inside the scroller viewport.
    const lastVarRow = scroller.locator(".hl-variable-list-row").last();
    const analysisSection = scroller.locator(".hl-workflow-analysis");
    await expect(analysisSection).toBeVisible();
    const analysisBox = (await analysisSection.boundingBox())!;
    expect(analysisBox.y + analysisBox.height, `${label}: analysis section above bottom dock`).toBeLessThanOrEqual(bottomBoxAfter.y + 1);
    await expect(lastVarRow).toBeVisible();
  };

  // 1. Normal desktop screen (dark theme)
  await page.evaluate(() => { document.documentElement.dataset.theme = "dark"; });
  await verifyScrollBehavior("normal-dark-mouse");

  // 2. Trackpad navigation mode enabled — wheel over sidebar still scrolls sidebar, never pans/zooms canvas.
  const trackpadToggle = page.locator(".react-flow__controls button[aria-pressed]").first();
  if (await trackpadToggle.count()) {
    await trackpadToggle.click();
    await verifyScrollBehavior("normal-dark-trackpad");
    await trackpadToggle.click();
  }

  // 3. Light theme check
  await page.evaluate(() => { document.documentElement.dataset.theme = "light"; });
  await verifyScrollBehavior("normal-light");

  // 4. Collapsible panels: collapsing Workflow Variables reduces scrollHeight; expanding Capability Checks stays scrollable.
  await scroller.evaluate((el) => { el.scrollTop = 0; });
  const expandedHeight = await scroller.evaluate((el) => el.scrollHeight);
  const varsSummary = scroller.locator(".hl-workflow-variables > summary");
  await varsSummary.click();
  const collapsedHeight = await scroller.evaluate((el) => el.scrollHeight);
  expect(collapsedHeight).toBeLessThan(expandedHeight - 300);

  // Re-expand Workflow Variables and expand EnvironmentChecks.
  await varsSummary.click();
  const reexpandedHeight = await scroller.evaluate((el) => el.scrollHeight);
  expect(reexpandedHeight).toBeCloseTo(expandedHeight, -1);

  const checksSummary = scroller.locator(".hl-workflow-checks .hl-capability-panel > summary");
  await checksSummary.scrollIntoViewIfNeeded();
  await checksSummary.click();
  const withChecksHeight = await scroller.evaluate((el) => el.scrollHeight);
  expect(withChecksHeight).toBeGreaterThan(reexpandedHeight);
  await scroller.evaluate((el) => { el.scrollTop = el.scrollHeight; });
  await expect(scroller.locator(".hl-workflow-analysis")).toBeVisible();

  // 5. Short viewport — bottom Compute Nodes dock stays visible and left sidebar remains scrollable.
  await page.setViewportSize({ width: 1280, height: 580 });
  await verifyScrollBehavior("short-viewport");

  // 6. Sibling Packs tab also scrolls cleanly above Compute Nodes · Pulse without zooming canvas.
  await page.setViewportSize({ width: 1440, height: 900 });
  await leftTabs.getByRole("tab", { name: "Packs", exact: true }).click();
  const packsPanel = page.locator("#hl-left-panel-packs");
  const packsScroller = packsPanel.locator(".hl-pack-palette > div").last();
  await expect(packsScroller).toBeVisible();
  const packsMetrics = await packsScroller.evaluate((el) => ({
    clientHeight: el.clientHeight,
    scrollHeight: el.scrollHeight,
  }));
  expect(packsMetrics.scrollHeight).toBeGreaterThan(packsMetrics.clientHeight);
  const packsPanelBox = (await packsPanel.boundingBox())!;
  const packsBox = (await packsScroller.boundingBox())!;
  const bottomBoxPacks = (await bottomDock.boundingBox())!;
  expect(packsPanelBox.y + packsPanelBox.height).toBeLessThanOrEqual(bottomBoxPacks.y + 1);
  expect(packsBox.y + packsBox.height).toBeLessThanOrEqual(bottomBoxPacks.y + 1);
  const canvasBeforePacksWheel = await viewport.evaluate((el) => getComputedStyle(el).transform);
  await page.mouse.move(packsBox.x + packsBox.width / 2, packsBox.y + packsBox.height / 2);
  await page.mouse.wheel(0, 400);
  await expect.poll(() => packsScroller.evaluate((el) => el.scrollTop)).toBeGreaterThan(0);
  expect(await viewport.evaluate((el) => getComputedStyle(el).transform)).toBe(canvasBeforePacksWheel);

  // Switch back to Workflow tab and confirm it stays scrollable.
  await leftTabs.getByRole("tab", { name: "Workflow", exact: true }).click();
  await expect(scroller).toBeVisible();
  expect(await scroller.evaluate((el) => el.scrollHeight > el.clientHeight)).toBe(true);
});
