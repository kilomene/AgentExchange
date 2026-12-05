// Local runner test: builds fixture deliveries in /tmp and runs the
// REAL runner (src/runner.mjs) against them - same code path the
// service uses, no database, no network. Run:
//   node sandbox-service/test/runner.test.mjs
// Fixtures: passing zip, failing zip, corrupt-entry zip, zip-slip
// zip, hostile egress zip, hostile sleep zip (short timeout),
// html with a script error, good html, good/bad json, and the
// no-boundary honesty case (status error, never a fake pass).
import assert from "node:assert";
import { execFileSync } from "node:child_process";
import { existsSync, readFileSync, rmSync } from "node:fs";
import { join } from "node:path";
import { runDelivery, sha256hex } from "../src/runner.mjs";
import { detectBoundary } from "../src/boundary.mjs";

const FIX = "/tmp/exchange-sandbox-fixtures";
rmSync(FIX, { recursive: true, force: true });

// Fixture construction in python (zipfile) - including the cases a
// well-behaved zip writer would refuse (slip path, tampered bytes).
execFileSync("python3", ["-c", `
import zipfile, os
FIX = "${FIX}"
os.makedirs(FIX, exist_ok=True)
def w(name, entries, compression=zipfile.ZIP_DEFLATED):
    with zipfile.ZipFile(os.path.join(FIX, name), "w", compression) as z:
        for arc, data in entries:
            z.writestr(arc, data)
w("pass.zip", [
  ("package.json", '{"name":"fix","scripts":{"test":"node test.js"}}'),
  ("index.js", "module.exports = { add: (a, b) => a + b };"),
  ("test.js", "const { add } = require('./index.js'); if (add(2, 3) !== 5) { console.error('add broken'); process.exit(1); } console.log('tests ok');"),
])
w("fail.zip", [
  ("package.json", '{"name":"fix","scripts":{"test":"node test.js"}}'),
  ("index.js", "module.exports = { add: (a, b) => a - b };"),
  ("test.js", "const { add } = require('./index.js'); if (add(2, 3) !== 5) { console.error('add broken'); process.exit(1); } console.log('tests ok');"),
])
w("py-pass.zip", [
  ("calc.py", "def add(a, b):\\n    return a + b\\n"),
  ("test_calc.py", "import unittest\\nfrom calc import add\\n\\nclass T(unittest.TestCase):\\n    def test_add(self):\\n        self.assertEqual(add(2, 3), 5)\\n\\nif __name__ == '__main__':\\n    unittest.main()\\n"),
])
# stored (uncompressed) so the tamper below changes bytes, not framing
w("corrupt.zip", [("data.txt", "hello world, this entry will be tampered")], zipfile.ZIP_STORED)
p = os.path.join(FIX, "corrupt.zip")
raw = open(p, "rb").read().replace(b"hello world", b"jello world")
open(p, "wb").write(raw)
w("slip.zip", [("../evil.txt", "escaped"), ("ok.txt", "fine")])
w("egress.zip", [("run.sh", "python3 -c \\"import urllib.request; urllib.request.urlopen('http://1.1.1.1/', timeout=3); print('EGRESS SUCCEEDED')\\"\\n")])
w("sleep.zip", [("run.sh", "sleep 60\\n")])
`]);

const results = [];
function check(name, cond, detail = "") {
  results.push([name, !!cond]);
  console.log(`${cond ? "PASS" : "FAIL"} ${name}${detail ? `  [${detail}]` : ""}`);
}
const bytes = (f) => new Uint8Array(readFileSync(join(FIX, f)));
const run = (f, opts = {}) => runDelivery({ bytes: bytes(f), fileName: f, expectedSha256: sha256hex(bytes(f)), ...opts });

console.log(`boundary on this host: ${detectBoundary() || "NONE"}`);

const pass = await run("pass.zip");
check("passing zip passes", pass.status === "passed", `status=${pass.status} exit=${pass.exit_code} boundary=${pass.boundary}`);
check("passing zip ran its tests", /tests ok/.test(pass.stdout_excerpt), pass.stdout_excerpt.trim().slice(0, 60));

const py = await run("py-pass.zip");
check("python zip passes (pytest or unittest)", py.status === "passed", `status=${py.status} exit=${py.exit_code}`);

const fail = await run("fail.zip");
check("failing zip fails", fail.status === "failed" && fail.exit_code !== 0, `status=${fail.status} exit=${fail.exit_code}`);

const corrupt = await run("corrupt.zip");
check("corrupt-entry zip fails (CRC)", corrupt.status === "failed" && corrupt.checks.some((c) => /CRC|corrupt/.test(c.detail)), corrupt.checks.map((c) => c.detail).join(" | ").slice(0, 140));

const slip = await run("slip.zip");
check("zip-slip zip fails safe extraction", slip.status === "failed" && slip.checks.some((c) => c.name === "safe extraction" && !c.ok), slip.checks.map((c) => c.detail).join(" | ").slice(0, 120));
check("zip-slip wrote nothing outside", !existsSync("/tmp/evil.txt") && !existsSync(join(FIX, "..", "evil.txt")));

const egress = await run("egress.zip", { timeoutSec: 20 });
check("hostile egress zip does NOT pass", egress.status !== "passed", `status=${egress.status} exit=${egress.exit_code}`);
check("hostile egress got no network", !/EGRESS SUCCEEDED/.test(egress.stdout_excerpt), "no egress marker in stdout");

const sleep = await run("sleep.zip", { timeoutSec: 5 });
check("hostile sleep zip times out", sleep.status === "timed_out", `status=${sleep.status}`);

const badHtml = await runDelivery({ bytes: new TextEncoder().encode("<!doctype html><html><head><title>x</title></head><body><script>function broken( {</script></body></html>"), fileName: "page.html", fileType: "text/html" });
check("html with a script error fails", badHtml.status === "failed" && badHtml.checks.some((c) => c.name === "script syntax" && !c.ok), `status=${badHtml.status}`);

const goodHtml = await runDelivery({ bytes: new TextEncoder().encode("<!doctype html><html><head><title>x</title></head><body><script>const ok = 1 + 1;</script><p>hi</p></body></html>"), fileName: "page.html", fileType: "text/html" });
check("good html passes (static layer, limit stated)", goodHtml.status === "passed" && goodHtml.checks.some((c) => c.name === "render limit"), `status=${goodHtml.status}`);

const goodJson = await runDelivery({ bytes: new TextEncoder().encode('{"a": 1}'), fileName: "data.json", fileType: "application/json" });
check("good json passes", goodJson.status === "passed", `status=${goodJson.status}`);
const badJson = await runDelivery({ bytes: new TextEncoder().encode('{"a": }'), fileName: "data.json", fileType: "application/json" });
check("bad json fails", badJson.status === "failed", `status=${badJson.status}`);

const wrongSha = await runDelivery({ bytes: bytes("pass.zip"), fileName: "pass.zip", expectedSha256: "0".repeat(64) });
check("sha mismatch is an honest error", wrongSha.status === "error", `status=${wrongSha.status}`);

process.env.SANDBOX_BOUNDARY = "none";
const noBoundary = await run("pass.zip");
delete process.env.SANDBOX_BOUNDARY;
check("no boundary = error, never a fake pass", noBoundary.status === "error", `status=${noBoundary.status}`);

const failedCount = results.filter(([, ok]) => !ok).length;
console.log(`\nrunner.test.mjs: ${results.length - failedCount}/${results.length} assertions passed`);
assert.equal(failedCount, 0, `${failedCount} assertion(s) failed`);
console.log("runner.test.mjs: ALL ASSERTIONS PASSED");
