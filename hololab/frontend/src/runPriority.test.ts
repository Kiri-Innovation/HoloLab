import { describe, expect, test } from "vitest";
import {
  beginRunDispatch,
  isRunDispatchActive,
  onRunDispatchChange,
  waitUntilNoRunDispatch,
} from "./runPriority";

describe("runPriority", () => {
  test("tracks overlapping dispatches and releases waiters only when idle", async () => {
    expect(isRunDispatchActive()).toBe(false);
    let changes = 0;
    const unsubscribe = onRunDispatchChange(() => {
      changes += 1;
    });
    const end1 = beginRunDispatch();
    const end2 = beginRunDispatch();
    expect(isRunDispatchActive()).toBe(true);

    let resumed = false;
    const waiting = waitUntilNoRunDispatch().then(() => {
      resumed = true;
    });
    await Promise.resolve();
    expect(resumed).toBe(false);

    end1();
    end1(); // idempotent
    await Promise.resolve();
    expect(isRunDispatchActive()).toBe(true);
    expect(resumed).toBe(false);

    end2();
    await waiting;
    expect(isRunDispatchActive()).toBe(false);
    expect(resumed).toBe(true);
    expect(changes).toBe(4);
    unsubscribe();
  });
});
