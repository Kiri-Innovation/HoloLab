import { expect, test } from "@playwright/test";

test.describe("Watch for result CoBrowser backend-mode icon button", () => {
  test("stays completely hidden outside CoBrowser and keeps original 2 top-right buttons", async ({
    page,
  }) => {
    await page.setViewportSize({ width: 1400, height: 1050 });
    await page.goto("/e2e/fixtures/node-run.html?theme=light");
    const runningCard = page.locator('.react-flow__node[data-id="running"]');
    await expect(runningCard).toBeVisible();
    await expect(runningCard.locator("[data-hl-watch-result]")).toHaveCount(0);
    await expect(
      runningCard.getByRole("button", { name: "停止运行", exact: true }),
    ).toBeVisible();
  });

  test("authorizes backend mode, hands claim to /api/flops-waits/register, prevents duplicates across reload, and handles failures", async ({
    page,
  }) => {
    await page.setViewportSize({ width: 1400, height: 1050 });

    await page.addInitScript(() => {
      const calls: { waitForTask: unknown[] } = { waitForTask: [] };
      let seq = 0;
      (window as unknown as Record<string, unknown>).__flopsCalls = calls;
      (window as unknown as Record<string, unknown>).__flopsNextDecline = false;
      (window as unknown as Record<string, unknown>).flops = {
        version: 1,
        waitNotificationVersion: 1,
        waitBackendSealedNotificationVersion: 1,
        async waitForTask(params: unknown) {
          calls.waitForTask.push(params);
          if ((window as unknown as Record<string, unknown>).__flopsNextDecline) {
            (window as unknown as Record<string, unknown>).__flopsNextDecline = false;
            return { success: false, reason: "declined" };
          }
          seq += 1;
          return {
            success: true,
            mode: "backend",
            waitId: `xw_e2e_${seq}`,
            claimCode: `fxc_claim_${seq}`,
            claimExpiresAt: "2026-12-07T10:15:00Z",
            endpoint: "https://flops.xenotech.studio/api/external-waits",
            notificationSealPubkey:
              "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
          };
        },
      };
    });

    const backendRegisters: Array<Record<string, unknown>> = [];
    const activeByJob = new Map<string, Record<string, unknown>>();

    await page.route("**/api/flops-waits/register", async (route) => {
      const body = route.request().postDataJSON() as Record<string, unknown>;
      backendRegisters.push(body);
      const jobId = String(body.job_id);
      if (activeByJob.has(jobId)) {
        await route.fulfill({
          status: 409,
          contentType: "application/json",
          body: JSON.stringify({
            detail: {
              message: "an active Flops wait already exists for this job",
              wait: activeByJob.get(jobId),
            },
          }),
        });
        return;
      }
      const summary = {
        local_id: `hlbw_${backendRegisters.length}`,
        job_id: jobId,
        wait_id: body.wait_id ?? `xw_srv_${backendRegisters.length}`,
        state: "active",
        lease_expires_at: "2026-12-07T10:15:00Z",
        max_deadline: "2026-12-08T10:00:00Z",
        terminal_outcome: null,
        seal_mode: "sealed",
      };
      activeByJob.set(jobId, summary);
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({ wait: summary }),
      });
    });

    await page.route("**/api/flops-waits?*", async (route) => {
      const url = new URL(route.request().url());
      const jobId = url.searchParams.get("job_id") ?? "";
      const hit = activeByJob.get(jobId);
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({ waits: hit ? [hit] : [] }),
      });
    });

    await page.goto("/e2e/fixtures/node-run.html?theme=light");

    const card = (id: string) =>
      page.locator(`.react-flow__node[data-id="${id}"]`);

    for (const id of ["running", "pending", "assigned", "orphaned"]) {
      await expect(card(id).locator("[data-hl-watch-result]")).toHaveCount(1);
    }
    for (const id of ["done", "interrupted", "snapshot"]) {
      await expect(card(id).locator("[data-hl-watch-result]")).toHaveCount(0);
    }

    const watchBtn = card("running").locator("[data-hl-watch-result]");
    const stopBtn = card("running").locator(".hl-node-run-control");
    const copyBtn = card("running").locator('[data-tooltip="复制引用给 AI"]');
    await expect(watchBtn).toHaveCSS("width", "24px");
    await expect(watchBtn).toHaveCSS("height", "24px");
    await expect(watchBtn).toHaveText("");
    await expect(watchBtn.locator("svg")).toHaveAttribute("width", "12");
    const [copyBox, watchBox, stopBox] = await Promise.all([
      copyBtn.boundingBox(),
      watchBtn.boundingBox(),
      stopBtn.boundingBox(),
    ]);
    expect(copyBox && watchBox && stopBox).toBeTruthy();
    expect(Math.abs(copyBox!.y - watchBox!.y)).toBeLessThanOrEqual(2);
    expect(Math.abs(watchBox!.y - stopBox!.y)).toBeLessThanOrEqual(2);
    expect(copyBox!.x + copyBox!.width).toBeLessThanOrEqual(watchBox!.x + 1);
    expect(watchBox!.x + watchBox!.width).toBeLessThanOrEqual(stopBox!.x + 1);

    await watchBtn.hover();
    await expect(page.getByRole("tooltip")).toHaveText("Watch for result");

    // 1. Declined authorization does not call backend register and resets to idle.
    await page.evaluate(() => {
      (window as unknown as Record<string, unknown>).__flopsNextDecline = true;
    });
    await watchBtn.click();
    await expect(watchBtn).toHaveAttribute("data-watch-state", "idle");
    expect(backendRegisters).toHaveLength(0);

    // 2. Approved wait requests mode="backend" and hands claim to backend.
    await watchBtn.click();
    await expect(watchBtn).toHaveAttribute("data-watch-state", "watching");
    await expect(watchBtn).toHaveAttribute("aria-disabled", "true");
    await watchBtn.click({ force: true }); // duplicate click ignored

    expect(backendRegisters).toHaveLength(1);
    expect(backendRegisters[0]).toMatchObject({
      job_id: "running-parent",
      endpoint: "https://flops.xenotech.studio/api/external-waits",
      claim_code: "fxc_claim_1",
      allow_notification: true,
    });

    const waitCalls = await page.evaluate(
      () =>
        (
          window as unknown as {
            __flopsCalls: {
              waitForTask: Array<{ mode: string; schemaVersion: number }>;
            };
          }
        ).__flopsCalls.waitForTask,
    );
    expect(waitCalls).toHaveLength(2);
    expect(waitCalls[1].schemaVersion).toBe(1);
    expect(waitCalls[1].mode).toBe("backend");

    // 3. Reloading page hydrates active backend wait and prevents duplicate authorization!
    await page.reload();
    const watchBtnAfterReload = card("running").locator("[data-hl-watch-result]");
    await expect(watchBtnAfterReload).toHaveAttribute(
      "data-watch-state",
      "watching",
    );
    await watchBtnAfterReload.click({ force: true });
    expect(backendRegisters).toHaveLength(1);
  });
});
