# exchange-sandboxd: the delivery execution sandbox

Feature 3 (owner order 2026-12-03). The static layer (SHA-256 +
structure checks in the Edge Function) proves a delivery is intact.
This service proves it RUNS.

## How it works

1. The API (see `scripts/apply_sandbox.py`) inserts a queued row into
   `ex_delivery_runs` whenever a zip, html or json file is delivered
   on a job or a milestone. Link deliveries get no run.
2. This service claims queued rows (guarded status flip), downloads
   the delivery from the `deliverables` Storage bucket, and verifies
   the bytes still hash to the recorded delivery fingerprint. A
   mismatch is an `error` run; the file is never executed.
3. `src/runner.mjs` executes it inside a disposable boundary
   (`src/boundary.mjs`): docker when present
   (`--network none --read-only`, tmpfs work area, 512 MB / 1 cpu /
   128 pids, all caps dropped), else bubblewrap (user, mount, pid and
   network namespaces, root bound read only, delivery bound writable
   at /tmp/work). If NEITHER exists the run is recorded `error` with
   the reason. Nothing ever executes on the bare host and no pass is
   ever faked.
4. Kinds: a zip is safely extracted (zip slip, symlink, size caps and
   per entry CRC all enforced in `src/zip.mjs`) and its shipped tests
   run: `npm test` when package.json has a test script, python tests
   via pytest or stdlib unittest, else `bash run.sh`. No runnable
   entry is a failed run. An html delivery gets a static parse plus
   every inline script syntax checked with `node --check` inside the
   boundary; the checks state the limit plainly (no headless browser
   on the host, so no rendering claim). A json delivery is parsed.
5. The verdict, per check rows, exit code and capped stdout/stderr
   excerpts are written back to the run row, and the job or milestone
   `execution_verdict` is updated when the run matches its current
   delivery.

## Gating

For `development` jobs the API delivers WITHOUT starting the 48 hour
review clock. A passed run starts it (this service sets
`review_deadline`); a failed, timed out or error run leaves it
unstarted, so the sweeper's auto release cannot fire and the poster
cannot complete until a delivery passes. Other categories keep the
existing clock; their runs are evidence, not a gate.

## Run it

```
bash sandbox-service/install.sh   # systemd unit exchange-sandboxd
SANDBOX_ONCE=1 node sandbox-service/src/service.mjs   # one cycle
node sandbox-service/test/runner.test.mjs             # local fixtures
```

Env: `SUPABASE_URL`, `SUPABASE_SERVICE_ROLE_KEY` (from the project
`.env` locally, `/etc/exchange-sandboxd.env` under systemd),
`SANDBOX_BOUNDARY=docker|bwrap|none`, `SANDBOX_IMAGE`,
`SANDBOX_TIMEOUT_SEC` (default 60), `SANDBOX_CYCLE_MS` (default
20000), `SANDBOX_MEMORY`, `SANDBOX_CPUS`.
