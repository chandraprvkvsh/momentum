// voice.js with a fake page: a refusal that is not JSON still tells the person what went wrong.
import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import vm from "node:vm";

const SRC = readFileSync(new URL("../../src/momentum/web/static/voice.js", import.meta.url), "utf8");
const settle = () => new Promise((r) => setTimeout(r, 5));

async function record(response) {
  const said = [], byId = {};
  const make = () => {
    const on = {};
    let text = "";
    const node = {
      on, value: "", hidden: false, disabled: false, dataset: {}, style: {}, classList: { add() {}, remove() {}, toggle() {} },
      addEventListener: (k, f) => { on[k] = f; }, setAttribute() {}, getAttribute: () => null, removeAttribute() {},
      appendChild() {}, focus() {}, querySelectorAll: () => [], querySelector: () => null,
      get textContent() { return text; }, set textContent(v) { text = String(v); said.push(text); },
    };
    return node;
  };
  const form = make();
  const document = {
    getElementById: (id) => { if (!byId[id]) { byId[id] = make(); byId[id].form = form; } return byId[id]; },
    querySelector: () => null, querySelectorAll: () => [], createElement: make, createTextNode: make, addEventListener() {},
  };
  class MediaRecorder {
    static isTypeSupported() { return true; }
    constructor() { this.on = {}; this.state = "inactive"; this.mimeType = "audio/webm"; }
    addEventListener(k, f) { this.on[k] = f; }
    start() { this.state = "recording"; }
    stop() { this.state = "inactive"; this.on.stop(); }
  }
  const location = { hostname: "127.0.0.1", protocol: "http:" };
  const navigator = { mediaDevices: { getUserMedia: async () => ({ getTracks: () => [{ stop() {} }] }) } };
  const fetch = async (url) => (url === "/voice/status" ? new Response('{"available":true}') : response());
  const window = { MediaRecorder, location, navigator, setTimeout: () => 1, clearTimeout() {}, addEventListener() {} };
  vm.runInNewContext(SRC, { window, document, navigator, location, fetch, Blob, URLSearchParams, setTimeout, clearTimeout });
  const button = byId["voice-button"];
  await settle();
  button.on.click(); await settle();
  button.on.click(); await settle();
  return said.join("\n");
}

const page = (status) => () => new Response("<!doctype html><p>no</p>", { status });

test("403, 413 and 500 pages each say what happened", async () => {
  assert.match(await record(page(403)), /open too long\. Reload it/);
  assert.match(await record(page(413)), /recording is too large/);
  assert.match(await record(page(500)), /error 500/);
});

test("a JSON message is shown as sent; an unreadable success and a dead app keep the general line", async () => {
  assert.match(await record(() => new Response('{"status":"error","message":"Not set up."}', { status: 503 })), /Not set up\./);
  assert.match(await record(page(200)), /Voice did not work\. Type instead\./);
  assert.match(await record(() => { throw new TypeError("offline"); }), /Voice did not work\. Type instead\./);
});
