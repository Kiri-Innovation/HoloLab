import { afterEach, describe, expect, it, vi } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import { WatchResultButton } from "./WatchResultButton";
import { WatchResultManager } from "./watchResultManager";

vi.mock("./CanvasContext", () => ({
  useCanvasContext: () => ({
    workflow_id: "wf-1",
    workflow_name: "Pipeline",
  }),
}));

const baseProps = {
  graphNodeId: "stg-1",
  displayName: "stg-train",
  algorithmName: "kiri/stg-train",
  algorithmVersion: "0.4.0",
  jobId: "job-real-1",
};

function setFlops(flops: unknown) {
  vi.stubGlobal("window", { flops });
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("WatchResultButton (backend mode)", () => {
  it("hides completely in non-CoBrowser environments or when waitForTask is absent", () => {
    for (const flops of [undefined, { version: 1 }]) {
      setFlops(flops);
      const html = renderToStaticMarkup(
        <WatchResultButton {...baseProps} state="running" />,
      );
      expect(html).toBe("");
    }
  });

  it.each(["pending", "assigned", "running", "orphaned"])(
    "renders icon button with exact Watch for result tooltip for %s when waitForTask is present (no frontend heartbeatTask required)",
    (state) => {
      setFlops({
        version: 1,
        waitForTask: vi.fn(),
      });
      const html = renderToStaticMarkup(
        <WatchResultButton
          {...baseProps}
          state={state}
          manager={new WatchResultManager()}
        />,
      );
      expect(html).toContain('data-hl-watch-result=""');
      expect(html).toContain('data-tooltip="Watch for result"');
      expect(html).toContain('aria-label="Watch for result"');
      expect(html).toContain("<svg");
      expect(html).not.toContain(">Watch for result<");
      expect(html).not.toContain('disabled=""');
    },
  );

  it.each([undefined, "done", "failed", "cancelled", "interrupted"])(
    "does not render for non-running state %s",
    (state) => {
      setFlops({
        version: 1,
        waitForTask: vi.fn(),
      });
      const html = renderToStaticMarkup(
        <WatchResultButton
          {...baseProps}
          state={state}
          manager={new WatchResultManager()}
        />,
      );
      expect(html).toBe("");
    },
  );

  it("disables while jobId is missing or optimistic pending id", () => {
    setFlops({
      version: 1,
      waitForTask: vi.fn(),
    });
    for (const jobId of [undefined, "pending:stg-1:abc"]) {
      const html = renderToStaticMarkup(
        <WatchResultButton
          {...baseProps}
          jobId={jobId}
          state="running"
          manager={new WatchResultManager()}
        />,
      );
      expect(html).toContain('disabled=""');
      expect(html).toContain("Watch for result");
    }
  });
});
