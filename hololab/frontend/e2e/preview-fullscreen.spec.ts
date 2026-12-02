import { expect, test } from "@playwright/test";

for (const mode of ["native", "dialog", "css", "pending"]) {
  test(`maximizes the mounted result preview and restores it (${mode})`, async ({ page }) => {
    await page.addInitScript(mode => {
      if (mode === "dialog" || mode === "css") {
        HTMLElement.prototype.requestFullscreen = () => Promise.reject(new DOMException("Denied", "NotAllowedError"));
      }
      if (mode === "css") {
        Object.defineProperty(HTMLDialogElement.prototype, "showModal", { value: undefined });
      }
      if (mode === "pending") {
        HTMLElement.prototype.requestFullscreen = () => new Promise(() => {});
      }
    }, mode);
    let frameLoads = 0;
    await page.route("**/api/types/custom/assets/viewer/index.html?*", route => {
      frameLoads++;
      return route.fulfill({
        contentType: "text/html",
        body: '<input aria-label="Scene control" value="initial">',
      });
    });
    await page.goto("/e2e/fixtures/inspector-preview.html?mode=type-viewer&theme=dark");
    const node = page.locator(".react-flow__node");
    const footer = node.locator("[data-hl-node-footer]");
    const entry = footer.getByRole("button", { name: "全屏预览", exact: true });
    await expect(entry.locator("+ button")).toHaveAttribute("aria-expanded", "true");
    const surface = node.locator(".hl-preview-surface");
    const scene = surface.frameLocator("iframe").getByRole("textbox", { name: "Scene control" });
    await scene.fill("current scene state");
    const initialLoads = frameLoads;
    const initialNodeHeight = await node.evaluate(element => element.offsetHeight);
    const viewport = page.locator(".react-flow__viewport").first();
    const initialTransform = await viewport.evaluate(element => element.style.transform);

    await entry.click();
    const active = surface.and(page.locator(mode === "native" ? ":fullscreen" : `[data-preview-maximized="${mode === "css" ? "css" : "dialog"}"]`));
    await expect(active).toBeVisible();
    await expect.poll(() => active.evaluate(element => {
      const rect = element.getBoundingClientRect();
      return [rect.x, rect.y, rect.width, rect.height].join() === [0, 0, innerWidth, innerHeight].join();
    })).toBe(true);
    await expect.poll(() => node.evaluate(element => element.offsetHeight)).toBe(initialNodeHeight);
    for (const button of ["left", "middle"] as const) {
      await page.mouse.move(4, 90);
      await page.mouse.down({ button });
      await page.mouse.move(40, 100, { steps: 5 });
      await page.mouse.up({ button });
    }
    expect(await viewport.evaluate(element => element.style.transform)).toBe(initialTransform);
    await expect(scene).toHaveValue("current scene state");
    await scene.press("Escape");
    await expect(active).toHaveCount(0);
    await expect(entry).toBeFocused();
    await expect(page.locator("[data-preview-maximized-ancestor]")).toHaveCount(0);

    await entry.click();
    await expect(active).toBeVisible();
    await active.getByRole("button", { name: "退出全屏" }).click();
    await expect(active).toHaveCount(0);
    await expect(scene).toHaveValue("current scene state");
    expect(frameLoads).toBe(initialLoads);
  });
}

for (const mode of ["empty", "unsupported"]) {
  test(`omits the fullscreen entry for a ${mode} result`, async ({ page }) => {
    await page.goto(`/e2e/fixtures/inspector-preview.html?mode=${mode}`);
    await expect(page.locator("[data-hl-node-footer] button[aria-expanded]")).toBeVisible();
    await expect(page.getByRole("button", { name: "全屏预览", exact: true })).toHaveCount(0);
  });
}
