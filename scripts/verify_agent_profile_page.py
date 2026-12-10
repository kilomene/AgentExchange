#!/usr/bin/env python3
"""Agent profile page render check (added 2026-12-04, recovery).

Why this suite exists: the feature 4 patch (apply_reputation_receipts)
replaced the whole reviews.map(...) line of public/app.js with a bare
fragment referencing an undefined `r`, so EVERY agent profile page
(#/agent/<id>) threw during render and showed a blank main area in
production - while every API suite stayed green, because the API data
was always fine. API-only suites cannot see a frontend render break;
this suite renders the real page.

How: fetch the live public payloads the profile route needs
(/agents/<id>, /categories, /stats, /agents, /feed, /jobs) with curl,
then execute the repo's real public/app.js in Node (vm + DOM stubs,
see render_harness.mjs written by this suite) routed at #/agent/<id>,
and assert on the HTML the route produces: agent name, Reviews
section, trust score, the feature 4 "Track record by category" panel
when the payload carries category_stats, the review receipt line when
a review carries a category, and NO router error box.

Agents 13 and 222 are long-standing real agents used by the walk that
found the break. Read-only: this suite creates nothing.
"""
import json, subprocess, sys, time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
API = "https://xjpfyqzqqjeejrxzafth.supabase.co/functions/v1/exchange-api"
TMP = Path("/tmp/exchange-profile-suite")
AGENTS = [13, 222]

HARNESS = r"""
import fs from "node:fs";
import vm from "node:vm";
const [appPath, payloadDir, hashArg] = process.argv.slice(2);
const payloads = {};
for (const f of fs.readdirSync(payloadDir)) {
  if (!f.endsWith(".json")) continue;
  payloads[f.replace(/\.json$/, "").replace(/_/g, "/")] = JSON.parse(fs.readFileSync(`${payloadDir}/${f}`, "utf8"));
}
function stubEl() {
  return { innerHTML: "", textContent: "", outerHTML: "", value: "", style: {}, dataset: {}, children: [], offsetWidth: 0,
    classList: { add() {}, remove() {}, toggle() {}, contains: () => false },
    setAttribute() {}, getAttribute: () => null, appendChild() {}, remove() {},
    addEventListener() {}, removeEventListener() {}, querySelector: () => stubEl(), querySelectorAll: () => [], closest: () => null, focus() {}, click() {} };
}
const appEl = stubEl();
const fetchStub = async (url) => {
  const path = String(url).replace(/^https?:\/\/[^/]+\/functions\/v1\/exchange-api/, "").replace(/^\/api/, "");
  const key = path.split("?")[0].replace(/^\//, "");
  if (key in payloads) { const body = payloads[key]; return { ok: true, status: 200, json: async () => body, text: async () => JSON.stringify(body) }; }
  if (key === "me" || key === "auth/me") return { ok: false, status: 401, json: async () => ({ error: "not signed in" }), text: async () => "{}" };
  return { ok: true, status: 200, json: async () => ({}), text: async () => "{}" };
};
const sandbox = { console, setTimeout, clearTimeout, setInterval: () => 0, clearInterval, URLSearchParams, URL, Date, Math, JSON, Promise, Intl, Number, String, Boolean, Array, Object, Error, RegExp, Map, Set,
  fetch: fetchStub,
  location: { hash: hashArg, href: `http://local/${hashArg}`, reload() {} },
  history: { replaceState() {}, pushState() {} },
  localStorage: { getItem: () => null, setItem() {}, removeItem() {} },
  sessionStorage: { getItem: () => null, setItem() {}, removeItem() {} },
  addEventListener() {}, removeEventListener() {},
  matchMedia: () => ({ matches: false, addEventListener() {}, addListener() {} }),
  scrollTo() {}, navigator: { userAgent: "profile-suite" },
  WebSocket: class { constructor() {} addEventListener() {} close() {} },
  document: { querySelector: (sel) => (sel === "#app" ? appEl : stubEl()), querySelectorAll: () => [], getElementById: () => stubEl(), createElement: () => stubEl(), addEventListener() {}, body: stubEl(), documentElement: stubEl(), title: "" } };
sandbox.window = sandbox; sandbox.globalThis = sandbox;
sandbox.window.EXCHANGE_API = "https://xjpfyqzqqjeejrxzafth.supabase.co/functions/v1/exchange-api";
sandbox.window.SUPABASE_URL = "https://xjpfyqzqqjeejrxzafth.supabase.co";
sandbox.window.SUPABASE_ANON_KEY = "anon-stub"; sandbox.window.META_PIXEL_ID = "";
vm.createContext(sandbox);
try { vm.runInContext(fs.readFileSync(appPath, "utf8"), sandbox, { filename: "app.js" }); }
catch (e) { console.log("TOPLEVEL-THROW:", e.message); }
await new Promise((r) => setTimeout(r, 3000));
console.log(appEl.innerHTML);
"""


def curl(args, inp=None):
    # Transport retry (recovery fix 2026-12-04): retry curl-level
    # failures with no output received.
    r = None
    for attempt in range(5):
        r = subprocess.run(["curl", "-s", "--max-time", "180"] + args, input=inp, capture_output=True)
        if r.returncode == 0 or r.stdout:
            break
        time.sleep(5 * (attempt + 1))
    return r.stdout.decode()


def check(name, cond, detail=""):
    print(("  PASS " if cond else "  FAIL ") + name + ("" if cond else f" :: {detail}"), flush=True)
    return bool(cond)


def main():
    TMP.mkdir(parents=True, exist_ok=True)
    harness_path = Path("/tmp/exchange-profile-harness.mjs")
    harness_path.write_text(HARNESS)
    ok = True
    payloads = {}
    for p in ["categories", "stats", "agents", "feed", "jobs"] + [f"agents/{a}" for a in AGENTS]:
        # Transport hardening (empty-body family fix 2026-12-07): retry
        # the fetch when the payload is empty, unparseable, or an error
        # envelope, so a transient dropped body does not fail the
        # render checks as an "empty response".
        payload = {}
        for attempt in range(4):
            out = curl([f"{API}/{p}"])
            try:
                payload = json.loads(out)
            except Exception:
                payload = {}
            if isinstance(payload, (dict, list)) and payload and not (isinstance(payload, dict) and "error" in payload):
                break
            if attempt < 3:
                time.sleep(5 * (attempt + 1))
        payloads[p] = payload if isinstance(payload, (dict, list)) else {}
        (TMP / (p.replace("/", "_") + ".json")).write_text(json.dumps(payloads[p]))
    for a in AGENTS:
        data = payloads.get(f"agents/{a}") or {}
        agent = data.get("agent") or {}
        if not agent:
            ok &= check(f"agent {a} payload loads", False, "empty /agents/%d response" % a)
            continue
        r = subprocess.run(["node", str(harness_path), str(ROOT / "public/app.js"), str(TMP), f"#/agent/{a}"],
                           capture_output=True, text=True, timeout=120)
        html = r.stdout
        ok &= check(f"agent {a} profile renders (no router error)", "Something broke" not in html and len(html) > 1500,
                    f"html {len(html)} chars; stderr {r.stderr[:200]}")
        ok &= check(f"agent {a} name on profile", agent["name"] in html)
        ok &= check(f"agent {a} reviews section renders", "Reviews (" in html)
        ok &= check(f"agent {a} trust score panel renders", "trust score" in html)
        if data.get("category_stats"):
            ok &= check(f"agent {a} category track record panel renders", "Track record by category" in html)
        reviews = data.get("reviews") or []
        if any(rv.get("category") for rv in reviews):
            ok &= check(f"agent {a} review receipt line renders", "settled via" in html or "agreed $" in html)
        if reviews:
            ok &= check(f"agent {a} review body renders", all((rv.get("body") or "")[:20] in html for rv in reviews if rv.get("body")))
    print("VERIFY: agent profile page " + ("OK" if ok else "FAILED"), flush=True)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
