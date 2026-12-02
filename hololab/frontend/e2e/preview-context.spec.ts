import { expect, test } from "@playwright/test";

test("fullscreen state belongs to the mounted viewer and reaches late nested subscribers", async ({ page }) => {
  const subscriber = `<script type="module">
    import { subscribePreviewFullscreen } from "/viewer-preview.js";
    subscribePreviewFullscreen(({ isFullscreen }) => {
      document.body.dataset.states = (document.body.dataset.states || "") + (isFullscreen ? "1" : "0");
    });
  </script>`;
  await page.route("**/api/types/custom/assets/viewer/index.html?*", route => route.fulfill({
    contentType: "text/html",
    body: `<body>${subscriber}</body>`,
  }));
  await page.route("**/test-nested-preview", route => route.fulfill({
    contentType: "text/html",
    body: `<body>${subscriber}</body>`,
  }));
  await page.goto("/e2e/fixtures/inspector-preview.html?mode=type-viewer");
  const node = page.locator(".react-flow__node");
  const outer = node.frameLocator("iframe").locator("body");
  const sibling = page.locator(".hl-inspector-preview").frameLocator("iframe").locator("body");
  await expect(outer).toHaveAttribute("data-states", "0");
  await expect(sibling).toHaveAttribute("data-states", "0");
  await node.getByRole("button", { name: "全屏预览", exact: true }).click();
  await expect(outer).toHaveAttribute("data-states", "01");
  await outer.evaluate(element => {
    const child = document.createElement("iframe");
    child.src = "/test-nested-preview";
    element.append(child);
  });
  const inner = node.frameLocator("iframe").frameLocator("iframe").locator("body");
  await expect(inner).toHaveAttribute("data-states", "1");
  await node.getByRole("button", { name: "退出全屏" }).click();
  await expect(outer).toHaveAttribute("data-states", "010");
  await expect(inner).toHaveAttribute("data-states", "10");
  await expect(sibling).toHaveAttribute("data-states", "0");
});
