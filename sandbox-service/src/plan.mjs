// Delivery kind detection + execution plan.
//
// Kinds (runner_kind on ex_delivery_runs):
//   zip_code  a .zip delivery: safely extracted, then the shipped tests
//             run. Detection order, stated here and in the build note:
//               1. package.json with a "test" script  -> npm test
//               2. python tests (test_*.py / *_test.py / tests/) ->
//                  pytest when the boundary provides it, else the
//                  stdlib unittest discovery (same files, no deps)
//               3. an executable run.sh at the archive root -> bash run.sh
//             No runnable entry at all is a FAILED run, not an error:
//             the delivery claimed to be code and shipped nothing the
//             platform can execute.
//   html      a single .html/.htm delivery (or one shipped inside a zip
//             with no code entry): static parse + inline script syntax
//             scan. LIMIT, stated honestly everywhere it surfaces: this
//             host has no headless browser, so there is NO rendering,
//             no layout and no runtime DOM check - the checks say
//             exactly what they do (document structure + every inline
//             <script> parsed by node's own parser inside the boundary).
//   json      a single .json delivery: JSON.parse. Parsing is the whole
//             contract for a data file; the runner confirms it.
// Everything else (pdf, images, audio, links) gets NO run: the API only
// enqueues zip / html / json file deliveries.
import { existsSync, readFileSync, readdirSync } from "node:fs";
import { join } from "node:path";

export function kindForFile(fileName = "", fileType = "") {
  const lower = String(fileName).toLowerCase();
  if (lower.endsWith(".zip") || String(fileType).includes("zip")) return "zip_code";
  if (lower.endsWith(".html") || lower.endsWith(".htm") || String(fileType).includes("html")) return "html";
  if (lower.endsWith(".json") || String(fileType).includes("json")) return "json";
  return null;
}

function walk(dir, base = "", out = []) {
  for (const name of readdirSync(dir, { withFileTypes: true })) {
    const rel = base ? `${base}/${name.name}` : name.name;
    if (name.isDirectory()) {
      if (name.name === "node_modules" || name.name === ".git") continue;
      walk(join(dir, name.name), rel, out);
    } else out.push(rel);
  }
  return out;
}

// Build the plan for an extracted zip directory.
// Returns { checks: [{name, ok, detail}], command: string|null }
// command null means "no execution possible" and checks explain why.
export function planForExtractedZip(dir) {
  const files = walk(dir);
  const checks = [{ name: "archive contents", ok: true, detail: `${files.length} file(s): ${files.slice(0, 12).join(", ").slice(0, 300)}` }];
  const pkgPath = join(dir, "package.json");
  if (existsSync(pkgPath)) {
    let pkg = null;
    try { pkg = JSON.parse(readFileSync(pkgPath, "utf8")); } catch { /* handled below */ }
    if (!pkg) {
      checks.push({ name: "package.json parses", ok: false, detail: "package.json is not valid JSON" });
      return { checks, command: null };
    }
    if (pkg.scripts && typeof pkg.scripts.test === "string" && pkg.scripts.test.trim()) {
      checks.push({ name: "test entry", ok: true, detail: `npm test (${pkg.scripts.test.slice(0, 120)})` });
      return { checks, command: "npm test --silent" };
    }
    checks.push({ name: "test entry", ok: false, detail: "package.json has no test script" });
    return { checks, command: null };
  }
  const pyTests = files.filter((f) => /(^|\/)(test_[^/]*|[^/]*_test)\.py$/.test(f) || f.startsWith("tests/"));
  if (pyTests.length) {
    checks.push({ name: "test entry", ok: true, detail: `python tests: ${pyTests.slice(0, 6).join(", ").slice(0, 200)}` });
    return {
      checks,
      command: "if command -v pytest >/dev/null 2>&1; then python3 -m pytest -q; else python3 -m unittest discover -s . -p 'test_*.py'; fi",
    };
  }
  if (existsSync(join(dir, "run.sh"))) {
    checks.push({ name: "test entry", ok: true, detail: "run.sh at the archive root" });
    return { checks, command: "bash run.sh" };
  }
  const htmlFiles = files.filter((f) => /\.html?$/i.test(f));
  if (htmlFiles.length && !files.some((f) => /\.(js|mjs|cjs|py|ts)$/i.test(f))) {
    checks.push({ name: "test entry", ok: true, detail: `no code entry; html document(s) checked statically: ${htmlFiles.slice(0, 4).join(", ")}` });
    return { checks, command: null, htmlFiles };
  }
  checks.push({ name: "test entry", ok: false, detail: "no npm test script, no python tests and no run.sh in the archive - nothing executable was shipped" });
  return { checks, command: null };
}

// Static HTML checks. scriptBlocks are syntax-checked separately
// inside the boundary (runner.mjs) because parsing JS honestly means
// using a real JS parser, and node's own is the one at hand.
export function htmlChecks(text) {
  const lower = text.toLowerCase();
  const checks = [
    { name: "html document", ok: lower.includes("<html") || lower.includes("<!doctype html"), detail: "html root element or doctype present" },
    { name: "html closes", ok: lower.includes("</html>"), detail: lower.includes("</html>") ? "closing </html> found" : "no closing </html>" },
    { name: "page title", ok: lower.includes("<title"), detail: lower.includes("<title") ? "<title> present" : "no <title> tag" },
    { name: "render limit", ok: true, detail: "static parse + script syntax scan only - no headless browser on the runner host, so no rendering, layout or DOM runtime check is claimed" },
  ];
  const scripts = [];
  const re = /<script\b([^>]*)>([\s\S]*?)<\/script>/gi;
  let m;
  while ((m = re.exec(text)) !== null) {
    const attrs = m[1] || "";
    if (/\bsrc\s*=/.test(attrs)) {
      checks.push({ name: "external script", ok: false, detail: `script src (${(attrs.match(/\bsrc\s*=\s*["']([^"']+)/) || [])[1] || "?"}) cannot be fetched or verified - the sandbox has no network` });
      continue;
    }
    if (m[2].trim()) scripts.push(m[2]);
  }
  return { checks, scripts };
}
