// The disposable execution boundary.
//
// Preference order (SANDBOX_BOUNDARY=docker|bwrap|none forces one):
//   1. docker - `docker run --rm --network none --read-only`, the
//      delivery mounted at /work, tmpfs /tmp, hard memory / cpu /
//      pids limits, all capabilities dropped, no-new-privileges.
//      Image: SANDBOX_IMAGE (default exchange-sandbox-runner:latest,
//      built from sandbox-service/Dockerfile: node + python + pytest).
//   2. bwrap (bubblewrap) - a real user+mount+network namespace
//      sandbox: root bound READ ONLY, the delivery bound at /work,
//      tmpfs /tmp, network namespace unshared (no egress at all),
//      die-with-parent. Used when docker is absent but bwrap exists.
//   3. NEITHER available -> the caller records status "error" with
//      the reason. A run is NEVER executed on the bare host and a
//      pass is NEVER recorded without a boundary. That is the whole
//      honesty rule of this service.
//
// The command runs under a wall clock cap: on timeout the whole
// process group is SIGKILLed and the result is timedOut, so a sleeper
// or a fork bomb dies with its boundary.
import { spawn, execFileSync } from "node:child_process";
import { existsSync } from "node:fs";

export const RUNNER_VERSION = "sandbox-runner 1.0.0";
const DEFAULT_IMAGE = "exchange-sandbox-runner:latest";

// npm lives only in /opt/hatch-image/bin on this host, and the
// systemd service runs under a minimal PATH that lacks it (the
// 2026-12-06 gate run failed every npm test with exit 127,
// "npm: not found", because the boundary inherited that PATH).
// Guarantee the toolchain dirs are on the boundary PATH whatever
// the parent process was started with; the host PATH stays first.
const TOOLCHAIN_DIRS = ["/opt/hatch-image/bin", "/usr/local/bin", "/usr/bin", "/bin"];
function boundaryPath() {
  const parts = String(process.env.PATH || "").split(":").filter(Boolean);
  for (const d of TOOLCHAIN_DIRS) if (!parts.includes(d) && existsSync(d)) parts.push(d);
  return parts.join(":") || "/usr/local/bin:/usr/bin:/bin";
}

function has(bin) {
  try { execFileSync("which", [bin], { stdio: "pipe" }); return true; } catch { return false; }
}

export function detectBoundary() {
  const forced = String(process.env.SANDBOX_BOUNDARY || "").toLowerCase();
  if (forced === "none") return null;
  if (forced === "docker") return has("docker") ? "docker" : null;
  if (forced === "bwrap") return has("bwrap") ? "bwrap" : null;
  if (has("docker")) return "docker";
  if (has("bwrap")) return "bwrap";
  return null;
}

const shellQuote = (s) => `'${String(s).replace(/'/g, `'\\''`)}'`;

export function boundaryArgv(boundary, workDir, command) {
  if (boundary === "docker") {
    const image = process.env.SANDBOX_IMAGE || DEFAULT_IMAGE;
    return {
      bin: "docker",
      args: [
        "run", "--rm", "--network", "none", "--read-only",
        "--tmpfs", "/tmp:rw,size=64m",
        "--memory", process.env.SANDBOX_MEMORY || "512m",
        "--cpus", process.env.SANDBOX_CPUS || "1",
        "--pids-limit", "128",
        "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        "-v", `${workDir}:/work`, "-w", "/work",
        "-e", "CI=1", "-e", "HOME=/work",
        "-e", "npm_config_audit=false", "-e", "npm_config_fund=false",
        image, "sh", "-c", command,
      ],
    };
  }
  // bwrap: --unshare-all covers user, ipc, pid, uts, cgroup and NET.
  // The workdir rides at /tmp/work: the root is bound READ ONLY, so a
  // fresh mount point cannot be created at /work, but /tmp is a tmpfs
  // mounted first and the delivery binds inside it. HOME goes there
  // too (npm needs a writable home for its cache). No fresh /proc is
  // mounted: nested containers refuse it, and the host /proc arrives
  // read only with the root bind - the delivery can read process
  // listings but can write nothing outside its workdir.
  return {
    bin: "bwrap",
    args: [
      "--unshare-all", "--die-with-parent", "--new-session",
      "--ro-bind", "/", "/",
      "--dev", "/dev",
      "--tmpfs", "/tmp",
      "--bind", workDir, "/tmp/work", "--chdir", "/tmp/work",
      "--clearenv",
      // The root is bound identically inside, so the host PATH stays
      // valid - plus the toolchain dirs, which the parent PATH may
      // lack (see boundaryPath above).
      "--setenv", "PATH", boundaryPath(),
      "--setenv", "HOME", "/tmp/work", "--setenv", "CI", "1",
      "--setenv", "npm_config_audit", "false", "--setenv", "npm_config_fund", "false",
      "--", "sh", "-c", command,
    ],
  };
}

// Run command inside the boundary. Resolves (never rejects for a
// non-zero exit) with { exitCode, stdout, stderr, timedOut }.
// Output is capped as it streams so a noisy delivery cannot fill the
// host's memory or the run row.
export function runInBoundary(boundary, workDir, command, timeoutSec) {
  const { bin, args } = boundaryArgv(boundary, workDir, command);
  const cap = 64 * 1024;
  return new Promise((resolve) => {
    const child = spawn(bin, args, { detached: true, stdio: ["ignore", "pipe", "pipe"] });
    let stdout = "";
    let stderr = "";
    let timedOut = false;
    const timer = setTimeout(() => {
      timedOut = true;
      try { process.kill(-child.pid, "SIGKILL"); } catch { try { child.kill("SIGKILL"); } catch { /* gone */ } }
    }, timeoutSec * 1000);
    child.stdout.on("data", (d) => { if (stdout.length < cap) stdout += d.toString("utf8", 0, Math.min(d.length, cap - stdout.length)); });
    child.stderr.on("data", (d) => { if (stderr.length < cap) stderr += d.toString("utf8", 0, Math.min(d.length, cap - stderr.length)); });
    child.on("error", (e) => { clearTimeout(timer); resolve({ exitCode: null, stdout, stderr: stderr + String(e.message || e), timedOut }); });
    child.on("close", (code) => { clearTimeout(timer); resolve({ exitCode: code, stdout, stderr, timedOut }); });
  });
}

export { shellQuote };
