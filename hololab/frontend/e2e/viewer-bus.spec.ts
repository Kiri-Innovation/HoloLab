import { expect, test, type FrameLocator } from "@playwright/test";

const topic = "测量 / selected:📍";
const second = "note: selection";
const values = ["hello", 19.2, false, null, [1, { item: "x" }], { nested: { x: 2 } }];

test("canvas bus supports JSON events, subscriptions, reload and nested viewer boundaries", async ({ page }) => {
  const errors: string[] = [];
  page.on("pageerror", error => errors.push(error.message));
  await page.route("**/bus-fixture/**", route => {
    const url = new URL(route.request().url());
    const name = url.pathname.split("/").at(-1);
    if (name === "wrapper") return route.fulfill({ contentType: "text/html", body: `
      <iframe src="/bus-fixture/inner" title="Inner"></iframe>
      <script type="module">
        import {relayViewerBus} from "/colmaputil/viewerBus.js";
        relayViewerBus(document.querySelector("iframe"));
      </script>` });
    const html = name === "chart" ? "<canvas></canvas>" : name === "inner" ? "<svg></svg>" : "<article></article>";
    return route.fulfill({ contentType: "text/html", body: `
      <h1>${name}</h1>${html}<output id="received">[]</output>
      <script type="module">
        import {connectViewerBus} from "/colmaputil/viewerBus.js";
        const bus = connectViewerBus();
        const output = document.querySelector('output');
        const received = [];
        const off = new Map();
        Object.assign(window, {bus, received, off});
        window.subscribe = (topic, label) => {
          off.set(label, bus.subscribe(topic, value => {
            received.push([label, value]);
            output.value = JSON.stringify(received);
            // These guards also cover subscription callback isolation.
            if (label === "mutator" && value?.nested) value.nested.x = 70;
            if (label === "mutator") bus.publish(topic, "accidental echo");
          }));
        };
        window.addEventListener("message", e => {
          if (e.source === parent && e.data?.op === "init") window.session = e.data.session;
        });
      </script>` });
  });
  await page.goto("/e2e/fixtures/viewer-bus.html");
  const frame = (name: string) => page.frameLocator(`iframe[title="${name}"]`);
  const chart = frame("chart"), note = frame("note"), isolated = frame("other canvas");
  const foreign = frame("foreign"), unregistered = frame("unregistered");
  const inner = frame("wrapper").frameLocator("iframe");
  const get = (view: FrameLocator, code: string) => view.locator("html").evaluate((_, expression) => window.eval(expression), code);
  const received = (view: FrameLocator) => view.locator("output");
  for (const view of [chart, note, inner, isolated]) {
    await expect.poll(() => get(view, "typeof bus !== 'undefined' && bus.connected")).toBe(true);
  }
  for (const view of [foreign, unregistered]) {
    await expect(received(view)).toBeVisible();
    expect(await get(view, "bus.connected")).toBe(false);
  }
  for (const [view, name, label] of [
    [note, topic, "mutator"], [note, topic, "note"], [note, second, "note2"], [inner, topic, "inner"],
    [chart, topic, "own"], [isolated, topic, "isolated"], [foreign, topic, "foreign"],
  ] as const) await get(view, `subscribe(${JSON.stringify(name)},${JSON.stringify(label)})`);

  const publish = (view: FrameLocator, name: string, value: unknown) =>
    get(view, `bus.publish(${JSON.stringify(name)},${JSON.stringify(value)})`);
  await expect.poll(async () => {
    await publish(chart, second, "ready");
    return (await received(note).textContent())?.includes("ready");
  }).toBe(true);
  await get(note, "received.length = 0; document.querySelector('output').value = '[]'");
  for (const value of values) expect(await publish(chart, topic, value)).toBe(true);
  await expect(received(inner)).toHaveText(JSON.stringify(values.map(value => ["inner", value])));
  const observed = await get(note, "received.filter(([label])=>label === 'note')");
  expect(observed).toEqual(values.map(value => ["note", value]));
  await expect(received(chart)).toHaveText("[]");
  await expect(received(isolated)).toHaveText("[]");
  await expect(received(foreign)).toHaveText("[]");

  const labels = (view: FrameLocator) => get(view, "received.map(([label]) => label)");
  await get(note, 'off.get("mutator")(); off.get("note")()');
  expect(await publish(inner, second, "nested outbound")).toBe(true);
  await expect(received(note)).toContainText("nested outbound");

  const before = await labels(inner);
  const stale = await get(note, "session");
  await get(note, "location.reload()");
  await expect.poll(() => get(note, "typeof bus !== 'undefined' && bus.connected && session")).not.toBe(stale);
  await expect.poll(() => get(note, "bus.connected")).toBe(true);
  await publish(chart, topic, "live only");
  await expect(received(inner)).toContainText("live only");
  await expect(received(note)).toHaveText("[]");

  const improper = await get(chart, `(() => {
    const loop = {}; loop.self = loop;
    return [undefined, NaN, Infinity, loop, '界'.repeat(6000), new Date(), {get x(){return 1}}, [,,],
      JSON.parse('{"__proto__":{"p":1}}'), 1n].every(x => !bus.publish(${JSON.stringify(topic)}, x));
  })()`);
  expect(improper).toBe(true);
  expect(await publish(chart, "\u0000bad", true)).toBe(false);
  const raw = (view: FrameLocator, session: string, json: string) => get(view, `parent.postMessage({
    type:"hololab-viewer-bus", version:1, op:"publish", topic:${JSON.stringify(topic)},
    session:${JSON.stringify(session)}, json:${JSON.stringify(json)}}, "*")`);
  const currentSession = String(await get(chart, "session"));
  for (const bad of ["null!", "1e999", '{"constructor":7}', '"' + "z".repeat(16384) + '"']) {
    await raw(chart, currentSession, bad);
  }
  await raw(note, String(stale), '"stale"');
  await raw(unregistered, currentSession, '"unregistered"');
  await raw(foreign, currentSession, '"cross origin"');
  await page.waitForTimeout(160);
  expect(await labels(inner)).toHaveLength((before as string[]).length + 1);

  await get(note, `subscribe(${JSON.stringify(topic)}, 'rejoined')`);
  await expect(received(note)).toHaveText("[]");
  await publish(chart, topic, { final: true });
  await expect(received(note)).toHaveText('[["rejoined",{"final":true}]]');

  // One crowded sender cannot keep the recipient or the other canvas busy indefinitely.
  await get(chart, `for (let i = 0; i < 700; i++) bus.publish(${JSON.stringify(topic)}, "burst")`);
  await expect.poll(() => get(note, "received.filter(([,value])=>value === 'burst').length")).toBeGreaterThan(0);
  await page.waitForTimeout(150);
  expect(await get(note, "received.filter(([,value])=>value === 'burst').length")).toBeLessThan(700);
  await expect(received(isolated)).toHaveText("[]");

  const childSession = await get(inner, "session");
  await get(inner, "location.reload()");
  await expect.poll(() => get(inner, "typeof bus !== 'undefined' && bus.connected && session")).not.toBe(childSession);
  await expect.poll(() => get(inner, "bus.connected")).toBe(true);
  await publish(note, topic, "after nested reload");
  await expect(received(inner)).toHaveText("[]");
  expect(errors).toEqual([]);
  await page.screenshot({path:test.info().outputPath("viewer-bus.png")});
});
