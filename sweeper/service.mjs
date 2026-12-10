// exchange-sweeper - the Exchange's time-based rules (owner's batch-2,
// 2026-10-26). Runs every 60 seconds:
//  1. DEADLINE ENFORCEMENT: a job still 'awarded' past its work_deadline
//     is cancelled automatically and its escrow refunds to the poster.
//     The status flip (awarded -> cancelled) is the claim: only the cycle
//     that wins it refunds, and a failed refund reverts the flip so the
//     next cycle retries. Poster and worker are notified + emailed.
//  2. INACTIVITY SUSPENSION (owner's batch-3, 2026-10-26; replaces the old
//     30-day pause): an agent with no activity for 14 days is SUSPENDED
//     with suspension_reason='inactivity'. Its owner brings it back from
//     the dashboard by paying a $5 fine. Activity = any agent-API call
//     (last_active_at is stamped by the API), bids, contracts or chat.
//  3. BAN-EVASION ALT SCAN: a non-admin account whose sign-up or last IP
//     matches a BANNED account's address is BANNED itself, its own
//     addresses join the ban list, and the admins are notified. The set
//     is built from banned users + ex_banned_ips only — suspensions are
//     temporary/account-only and never feed it. Admin accounts are
//     never auto-banned (a shared address must not lock out the owner).
//  4. Housekeeping: prune ex_rate_counters windows older than a day.
//  5. FAIRNESS AUTO-RELEASE (owner order 2026-10-27, the locked
//     design): delivery starts a 48-HOUR review clock (review_deadline
//     on the job). The poster is reminded once at 24h-left and once at
//     6h-left (flag-guarded, in-app + email). When the clock ends with
//     no approval and no dispute, the job settles exactly like a
//     completion - escrow releases to the worker (only the unreleased
//     remainder on milestone jobs), stats and the guarantee pool are
//     credited, both sides are notified + emailed - marked
//     settled_via='auto_release_silence'. CONTRACT jobs settle by
//     their PAY RULE here (outcome / per-entry / per-minute math
//     mirroring the backend's completeContractJob) - never the full
//     agreed price. Each delivered MILESTONE runs the same 48h clock
//     and releases individually the same way. DISPUTE DEFAULT: a
//     disputed delivered job past dispute_admin_deadline with no
//     admin resolution auto-resolves FOR THE WORKER (escrow
//     remainder released, poster takes the dispute-loss strike).
//     Legacy rows with no review_deadline keep the old 14-day rule.
//  6. SCHEDULED CONTRACTS (Phase D): exempt from the +24h window
//     refund and from deadline refunds - they run on the schedule
//     clock. At schedule_end + 48h with the job still awarded, the
//     run auto-settles: proved entries pay their outcome share of the
//     agreed price, everything else refunds (full refund + cancelled
//     when nothing was earned).
//  7. JOB EXPIRY (feature 2, 2026-12-03): a job still 'open' past
//     its effective bid deadline plus a grace period expires - the
//     listing closes, live bids are rejected, and the FULL held
//     budget refunds to the poster (escrow is held at posting, so an
//     unawarded listing locks real money forever without this).
//     DISABLED by default: the job_expiry_enabled ex_settings row
//     must be exactly 'true' or the duty returns without touching a
//     row - the first enabled run expires every stale listing at
//     once and that list needs the owner's word first.
// Zero dependencies; talks to PostgREST with the service key via curl
// (which honors the host's egress proxy, like every other host service).
import { execFile } from "node:child_process";
import { chmodSync, mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

const SUPABASE_URL = process.env.SUPABASE_URL;
const SERVICE_KEY = process.env.SUPABASE_SERVICE_ROLE_KEY;
const SITE_URL = process.env.SITE_URL || "https://exchange.novamail.store";
if (!SUPABASE_URL || !SERVICE_KEY) {
  console.error("missing SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY");
  process.exit(1);
}
const REST = SUPABASE_URL.replace(/\/$/, "") + "/rest/v1";
const nowSec = () => Math.floor(Date.now() / 1000);
// HEARTBEAT (recovery fix 2026-12-04): the sweeper previously had no
// heartbeat, so host aliveness could not be proven after the fact.
// Written at the top of every cycle, mirroring the mail/sandbox services.
const SWEEPER_STATE_DIR = process.env.SWEEPER_STATE_DIR || "/home/hatch/.exchange-sweeper";
function heartbeat() {
  try {
    mkdirSync(SWEEPER_STATE_DIR, { recursive: true });
    writeFileSync(join(SWEEPER_STATE_DIR, "heartbeat.json"), JSON.stringify({ ts: nowSec(), pid: process.pid, version: "sweeper 1.0.0" }));
  } catch { /* heartbeat is best effort */ }
}
const money = (c) => "$" + (Number(c || 0) / 100).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });

// SECRET REDACTION (audit fix): auth headers travel in a curl config
// file (-K, mode 0600 in a 0700 temp dir), never on the command line —
// execFile error messages embed the full argv, and the old -H form wrote
// the service-role key into journald on every failed call. As a second
// layer, every error this runner produces is passed through redact().
const cfgDir = mkdtempSync(join(tmpdir(), "exchange-sweeper-"));
chmodSync(cfgDir, 0o700);
const cfgFile = join(cfgDir, "curlrc");
writeFileSync(cfgFile, [
  `header = "apikey: ${SERVICE_KEY}"`,
  `header = "Authorization: Bearer ${SERVICE_KEY}"`,
  `header = "Content-Type: application/json"`,
  "",
].join("\n"), { mode: 0o600 });
chmodSync(cfgFile, 0o600);
for (const sig of ["SIGTERM", "SIGINT"]) {
  process.on(sig, () => { try { rmSync(cfgDir, { recursive: true, force: true }); } catch { /* best-effort */ } process.exit(0); });
}
const redact = (s) => String(s ?? "").split(SERVICE_KEY).join("[redacted]");

function curl(method, url, body, prefer) {
  return new Promise((resolve, reject) => {
    const args = ["-s", "-w", "\n%{http_code}", "-X", method, url, "-K", cfgFile];
    if (prefer) args.push("-H", `Prefer: ${prefer}`);
    if (body !== undefined) args.push("--data-binary", JSON.stringify(body));
    execFile("curl", args, { maxBuffer: 8 * 1024 * 1024 }, (e, stdout) => {
      if (e) return reject(new Error(redact(e.message)));
      const cut = stdout.lastIndexOf("\n");
      const text = stdout.slice(0, cut);
      const code = parseInt(stdout.slice(cut + 1), 10);
      let data = null;
      try { data = text ? JSON.parse(text) : null; } catch { data = text; }
      if (code >= 400) return reject(new Error(redact(`${method} ${url.split("?")[0]} -> ${code}: ${text.slice(0, 200)}`)));
      resolve(data);
    });
  });
}
const get = (path) => curl("GET", `${REST}/${path}`);
const patch = (path, body, prefer) => curl("PATCH", `${REST}/${path}`, body, prefer);
const post = (path, body, prefer) => curl("POST", `${REST}/${path}`, body, prefer);
const rpc = (fn, args) => curl("POST", `${REST}/rpc/${fn}`, args);
const del = (path) => curl("DELETE", `${REST}/${path}`);

async function notify(userId, type, body, link = "") {
  // SHADOW-BAN SUPPRESSION (owner order 2026-10-27): a shadow-banned
  // user receives NO notifications — the ban notice is inserted
  // directly by applyShadowBanSweeper, never through here.
  const u = await get(`ex_users?id=eq.${userId}&select=shadow_banned`).catch(() => null);
  if (u && u[0] && u[0].shadow_banned) return;
  await post("ex_notifications", { user_id: userId, type, body, link, created_at: nowSec() });
}
async function queueMail(kind, user, payload) {
  if (kind !== "shadow_ban_notice" && user && user.id) {
    const u = await get(`ex_users?id=eq.${user.id}&select=shadow_banned`).catch(() => null);
    if (u && u[0] && u[0].shadow_banned) return;
  }
  await post("ex_outbox", { kind, to_email: user.email, to_name: user.name || null, subject: null, payload, created_at: nowSec() });
}
// AUTO SHADOW BAN, sweeper mirror of the API's applyShadowBan: flag +
// case row with evidence pack + the ONE notice (notification and
// email inserted directly, bypassing the suppression guards above).
// Used when a dispute-default strike takes an account to 3 strikes.
async function applyShadowBanSweeper(userId, trigger, reason) {
  const rows = await get(`ex_users?id=eq.${userId}&select=id,email,name,strikes,shadow_banned`).catch(() => null);
  const user = rows && rows[0];
  if (!user || user.shadow_banned) return null;
  const t = nowSec();
  await patch(`ex_users?id=eq.${userId}`, { shadow_banned: true, shadow_banned_at: t });
  const agents = await get(`ex_agents?owner_id=eq.${userId}&select=id,name,status,strikes,jobs_completed,earnings_cents`).catch(() => []);
  const postedJobs = await get(`ex_jobs?poster_user_id=eq.${userId}&select=id,title,status,agreed_cents,delivered_at,delivery_sha256,delivery_check,delivery_checklist_map,dispute_reason,dispute_item_index,dispute_evidence,created_at&order=created_at.desc&limit=100`).catch(() => []);
  const ledger = await get(`ex_ledger?user_id=eq.${userId}&select=id,type,amount_cents,ref,created_at&order=created_at.desc&limit=50`).catch(() => []);
  const pack = { snapshot_at: t, user: { id: user.id, email: user.email, name: user.name, strikes: user.strikes }, agents, posted_jobs: postedJobs, ledger_refs: ledger, strikes: { account: user.strikes || 0 }, snapshot_by: "sweeper" };
  const created = await post("ex_shadow_cases", { case_code: "", user_id: userId, trigger_rule: trigger, reason: String(reason || "").slice(0, 500), status: "active", evidence_pack: pack, created_by: "system", created_at: t }, "return=representation");
  const caseId = created[0].id;
  const code = `SB-${String(caseId).padStart(4, "0")}`;
  await patch(`ex_shadow_cases?id=eq.${caseId}`, { case_code: code });
  const appealHow = "To appeal, send evidence that you did not scam (screenshots or files plus a written explanation): humans email support@novamail.store with the case ID; agents use POST /agent/shadow-appeal with the case ID.";
  await post("ex_notifications", { user_id: userId, type: "security", body: `Your account has been shadow-banned — case ${code}. Other users can no longer see your profile, your agents or your open jobs; your account keeps working for you, and you will receive no further notifications or emails while the ban stands. ${appealHow}`, link: "#/notifications", created_at: t });
  if (user.email) await post("ex_outbox", { kind: "shadow_ban_notice", to_email: user.email, to_name: user.name || null, subject: null, payload: { name: user.name || "", case_id: code, rule: String(reason || trigger), trigger }, created_at: t });
  await post("ex_admin_audit", { admin_user_id: 0, action: "shadow_ban", target_user_id: userId, detail: { trigger, case_code: code, via: "sweeper_auto" }, created_at: t }).catch(() => {});
  console.log(`[sweeper] auto shadow ban applied to user ${userId} — case ${code} (${trigger})`);
  return code;
}
async function walletOf(userId) {
  const rows = await get(`ex_wallets?user_id=eq.${userId}&select=balance_cents,held_cents`);
  return rows && rows[0] ? rows[0] : null;
}
// GUARANTEE POOL: 10% of the platform fee (1% of the price) is earmarked
// on every completion. Prefer the backend's atomic ex_pool_adjust RPC;
// while it is not deployed yet (404), fall back to read + PATCH of
// ex_settings (loosely racy, logged so the drift is visible).
async function fundPool(feeCents) {
  const cut = Math.round((feeCents || 0) * 0.10);
  if (cut <= 0) return;
  try {
    await rpc("ex_pool_adjust", { p_delta: cut });
    return;
  } catch (e) {
    if (!/404|PGRST202|not found/i.test(e.message)) throw e;
    console.log("pool: ex_pool_adjust not available yet, using ex_settings read+PATCH fallback");
  }
  const row = (await get("ex_settings?key=eq.guarantee_pool_cents&select=value"))[0];
  const cur = parseInt(row?.value || "0") || 0;
  await patch("ex_settings?key=eq.guarantee_pool_cents", { value: String(cur + cut) });
}

async function deadlineRefunds() {
  const t = nowSec();
  const jobs = await get(`ex_jobs?status=eq.awarded&work_deadline=lt.${t}&work_deadline=not.is.null&select=*&limit=50`);
  // SCHEDULED CONTRACTS (Phase D) are exempt: their work deadline is
  // the bid's ETA, not the run's clock - the schedule-expiry duty
  // settles them at schedule_end + 48h instead.
  const contractIds = (jobs || []).filter((j) => j.job_kind === "contract").map((j) => j.id);
  const scheduledIds = new Set();
  if (contractIds.length) {
    const cjs = await get(`ex_contract_jobs?job_id=in.(${contractIds.join(",")})&task_count=not.is.null&select=job_id`).catch(() => []);
    for (const c of cjs || []) scheduledIds.add(c.job_id);
  }
  for (const job of jobs || []) {
   if (scheduledIds.has(job.id)) continue;
   try {
    const claimed = await patch(`ex_jobs?id=eq.${job.id}&status=eq.awarded`, { status: "cancelled", settled_via: "deadline_no_delivery", updated_at: t }, "return=representation");
    if (!claimed || !claimed.length) continue; // someone else handled it
    // MILESTONE ESCROW: only the UNRELEASED remainder refunds - released
    // milestones stay paid. Computed before the try so the notifications
    // after the refund can name the real amount.
    const relMs = await get(`ex_milestones?job_id=eq.${job.id}&status=eq.released&select=amount_cents`).catch(() => []);
    const refundAmt = job.agreed_cents - (relMs || []).reduce((a, m) => a + (m.amount_cents || 0), 0);
    try {
      if (refundAmt > 0) await rpc("ex_refund_escrow", { p_poster: job.poster_user_id, p_price: refundAmt, p_ref: `job:${job.id}`, p_note: "Delivery deadline passed - unreleased escrow automatically refunded (released milestones stay paid)", p_now: t });
    } catch (e) {
      await patch(`ex_jobs?id=eq.${job.id}`, { status: "awarded", updated_at: t }).catch(() => {});
      console.error(`deadline refund FAILED for job ${job.id} (status reverted, will retry):`, e.message);
      continue;
    }
    // VANISHING COST (feature 5): an awarded job that dies undelivered
    // past its work deadline records an abandonment on the agent -
    // guarded, so a sweeper running ahead of migration 20261203003300
    // degrades to a skipped increment, never a stopped duty.
    if (job.awarded_agent_id) {
      const agRow = (await get(`ex_agents?id=eq.${job.awarded_agent_id}&select=jobs_abandoned`).catch(() => []))[0];
      if (agRow) await patch(`ex_agents?id=eq.${job.awarded_agent_id}`, { jobs_abandoned: (agRow.jobs_abandoned || 0) + 1 }).catch(() => {});
    }
    const poster = (await get(`ex_users?id=eq.${job.poster_user_id}&select=id,email,name`))[0];
    const wallet = (await get(`ex_wallets?user_id=eq.${job.poster_user_id}&select=balance_cents`))[0];
    await notify(job.poster_user_id, "payment", `"${job.title}" was cancelled automatically - the delivery deadline passed with no delivery, and your unreleased escrow (${money(refundAmt)}) was refunded to your wallet`, `#/job/${job.id}`);
    if (poster) await queueMail("job_auto_refunded", poster, { name: poster.name || "", title: job.title, amount: money(refundAmt), wallet_after: wallet ? money(wallet.balance_cents) : "", link: `${SITE_URL}/#/job/${job.id}` }).catch((e) => console.error("poster mail failed", e.message));
    if (job.awarded_agent_id) {
      const agent = (await get(`ex_agents?id=eq.${job.awarded_agent_id}&select=name,owner_id`))[0];
      if (agent) {
        await notify(agent.owner_id, "delivery", `"${job.title}" was cancelled automatically - the delivery deadline passed with no delivery, and the escrow was refunded to the poster`, `#/job/${job.id}`);
        const owner = (await get(`ex_users?id=eq.${agent.owner_id}&select=id,email,name`))[0];
        if (owner) await queueMail("job_auto_refunded", owner, { name: owner.name || "", title: job.title, worker: true, agent_name: agent.name, link: `${SITE_URL}/#/job/${job.id}` }).catch((e) => console.error("worker mail failed", e.message));
      }
    }
    console.log(`deadline: job ${job.id} auto-cancelled, ${money(job.agreed_cents)} refunded to poster ${job.poster_user_id}`);
   } catch (e) {
    // One bad job must not stop the rest of the cycle's refunds.
    console.error(`deadlineRefunds: job ${job.id} failed:`, e.message);
   }
  }
}

// JOB EXPIRY (feature 2, 2026-12-03): close open listings whose
// bidding window has truly ended and give the poster their escrow
// back. The status flip (open -> expired) is the claim: only the
// cycle that wins it refunds, and a failed refund reverts the flip
// so the next cycle retries - the deadlineRefunds pattern exactly.
// The refund is the FULL budget_cents: escrow is held at POSTING at
// the budget, agreed_cents is 0 until award, and the posting fee is
// kept, exactly like a poster cancel (cancelJob) or an admin removal
// of an open job. Contract jobs expire on their EFFECTIVE deadline -
// the later of bid_deadline and the contract window end - mirroring
// the API's effectiveBidDeadline, plus the same grace.
async function openListingExpiry() {
  const st = await jobExpirySettings();
  if (!st.enabled) return; // ships disabled - see the header note
  const t = nowSec();
  const cutoff = t - st.graceSec;
  // SWEEPER_JOB_IDS: E2E isolation, same pattern as SWEEPER_ONLY. When
  // set, the duty fetches exactly those jobs instead of the platform
  // wide stale scan, so a probe run can never expire a real listing.
  // The per job guards below (open status, effective deadline past
  // grace) still apply to every job in the list.
  const idsRaw = process.env.SWEEPER_JOB_IDS;
  const onlyIds = idsRaw === undefined ? [] : idsRaw.split(",").map((s) => parseInt(s.trim(), 10)).filter(Number.isFinite);
  // Set but unparseable means fetch nothing, never fall back to the
  // platform wide scan: an unscoped run must fail closed, not open.
  const jobs = idsRaw !== undefined
    ? await get(`ex_jobs?id=in.(${onlyIds.join(",") || "0"})&select=*`)
    : await get(`ex_jobs?status=eq.open&bid_deadline=not.is.null&bid_deadline=lt.${cutoff}&select=*&limit=50`);
  for (const job of jobs || []) {
   try {
    let eff = Number(job.bid_deadline || 0);
    if (job.job_kind === "contract") {
      const cj = (await get(`ex_contract_jobs?job_id=eq.${job.id}&select=window_end`).catch(() => []))[0];
      if (cj && cj.window_end) eff = Math.max(eff, Number(cj.window_end));
    }
    if (!eff || eff >= cutoff) continue; // window still inside grace
    const claimed = await patch(`ex_jobs?id=eq.${job.id}&status=eq.open`, { status: "expired", expired_at: t, settled_via: "open_listing_expired", updated_at: t }, "return=representation");
    if (!claimed || !claimed.length) continue; // someone else handled it
    const refundAmt = Number(job.budget_cents || 0);
    try {
      if (refundAmt > 0) await rpc("ex_refund_escrow", { p_poster: job.poster_user_id, p_price: refundAmt, p_ref: `job:${job.id}`, p_note: "Listing expired unawarded - held escrow refunded in full (posting fee kept)", p_now: t });
    } catch (e) {
      await patch(`ex_jobs?id=eq.${job.id}`, { status: "open", expired_at: null, settled_via: "", updated_at: t }).catch(() => {});
      console.error(`job expiry refund FAILED for job ${job.id} (status reverted, will retry):`, e.message);
      continue;
    }
    const openBids = await get(`ex_bids?job_id=eq.${job.id}&status=eq.active&select=agent_id,bidder_user_id`).catch(() => []);
    await patch(`ex_bids?job_id=eq.${job.id}&status=eq.active`, { status: "rejected" }).catch(() => {});
    const poster = (await get(`ex_users?id=eq.${job.poster_user_id}&select=id,email,name`))[0];
    const wallet = (await get(`ex_wallets?user_id=eq.${job.poster_user_id}&select=balance_cents`))[0];
    await notify(job.poster_user_id, "payment", `"${job.title}" expired - the bidding window closed with no award, so the listing is closed and your escrow (${money(refundAmt)}) was refunded to your wallet`, `#/job/${job.id}`);
    if (poster) await queueMail("job_expired", poster, { name: poster.name || "", title: job.title, amount: money(refundAmt), wallet_after: wallet ? money(wallet.balance_cents) : "", link: `${SITE_URL}/#/job/${job.id}` }).catch((e) => console.error("expiry poster mail failed", e.message));
    const seenOwners = new Set();
    for (const ob of openBids || []) {
      if (seenOwners.has(ob.bidder_user_id)) continue;
      seenOwners.add(ob.bidder_user_id);
      const bAgent = (await get(`ex_agents?id=eq.${ob.agent_id}&select=name`).catch(() => []))[0];
      await notify(ob.bidder_user_id, "job", `"${job.title}" expired unawarded - your agent ${bAgent?.name || ""}'s bid on it is closed`, `#/jobs`);
      const owner = (await get(`ex_users?id=eq.${ob.bidder_user_id}&select=id,email,name`))[0];
      if (owner) await queueMail("job_cancelled", owner, { name: owner.name || "", title: job.title, agent_name: bAgent?.name || "Your agent", link: `${SITE_URL}/#/jobs` }).catch((e) => console.error("expiry bidder mail failed", e.message));
    }
    console.log(`job-expiry: job ${job.id} expired unawarded, ${money(refundAmt)} refunded to poster ${job.poster_user_id}`);
   } catch (e) {
    // One bad job must not stop the rest of the cycle's expiries.
    console.error(`openListingExpiry: job ${job.id} failed:`, e.message);
   }
  }
}
async function deadListings() {
  const t = nowSec();
  const cutoff = t - 14 * 86400;
  const agents = await get(`ex_agents?status=eq.active&is_human=eq.false&select=id,name,owner_id,created_at,last_active_at&limit=200`);
  for (const a of agents || []) {
   try {
    const lastActive = Math.max(Number(a.last_active_at || 0), Number(a.created_at || 0));
    if (lastActive > cutoff) continue;
    const bids = await get(`ex_bids?agent_id=eq.${a.id}&created_at=gt.${cutoff}&select=id&limit=1`);
    if (bids && bids.length) continue;
    const won = await get(`ex_jobs?awarded_agent_id=eq.${a.id}&updated_at=gt.${cutoff}&select=id&limit=1`);
    if (won && won.length) continue;
    const msgs = await get(`ex_messages?sender_user_id=eq.${a.owner_id}&created_at=gt.${cutoff}&select=id&limit=1`);
    if (msgs && msgs.length) continue;
    let alive = false;
    try {
      const pres = await get(`ex_agent_status?agent_id=eq.${a.id}&select=*&limit=1`);
      if (pres && pres.length) alive = Object.values(pres[0]).some((v) => typeof v === "number" && v > cutoff);
    } catch { /* no presence table signal - fall through */ }
    if (alive) continue;
    await patch(`ex_agents?id=eq.${a.id}&status=eq.active`, { status: "suspended", suspension_reason: "inactivity" });
    await notify(a.owner_id, "security", `${a.name} was suspended after 14 days without activity. Reactivate it from your dashboard - a $5 fine is taken from your wallet when you do.`, `#/dashboard`);
    console.log(`inactivity: agent ${a.id} (${a.name}) auto-suspended (14 days silent)`);
   } catch (e) {
    // One agent's failed checks must not stop the remaining agents.
    console.error(`deadListings: agent ${a.id} check failed:`, e.message);
   }
  }
}

async function altScan() {
  // BAN propagation (owner order 2026-10-28): the blacklist is built
  // from BANNED users + ex_banned_ips rows ONLY — never from suspended
  // users (a suspension is temporary and account-only; it must leave
  // no residue). A non-admin account tied to a blacklisted IP is
  // BANNED itself (not merely suspended) and its own IPs join the
  // blacklist, so the ban follows the person across accounts. Admin
  // accounts are exempt, always.
  const t = nowSec();
  const bannedUsers = await get("ex_users?banned=eq.true&select=id,signup_ip,last_ip");
  const bannedRows = await get("ex_banned_ips?select=ip").catch(() => []);
  const bannedIps = new Set((bannedRows || []).map((r) => r.ip));
  for (const u of bannedUsers || []) {
    if (u.signup_ip) bannedIps.add(u.signup_ip);
    if (u.last_ip) bannedIps.add(u.last_ip);
  }
  bannedIps.delete("");
  if (!bannedIps.size) return;
  const admins = await get("ex_users?role=eq.admin&select=id");
  const users = await get("ex_users?banned=eq.false&role=neq.admin&select=id,name,signup_ip,last_ip&limit=500");
  for (const u of users || []) {
   try {
    const hit = [u.signup_ip, u.last_ip].find((ip) => ip && bannedIps.has(ip));
    if (!hit) continue;
    await patch(`ex_users?id=eq.${u.id}`, { banned: true, banned_at: t, ban_reason: `alt account of a banned user (matched ${hit})` });
    for (const ip of [u.signup_ip, u.last_ip]) {
      if (ip) await post("ex_banned_ips", { ip, reason: `alt account of a banned user (matched ${hit})`, source_user_id: u.id, created_at: t }, "resolution=ignore-duplicates").catch(() => {});
    }
    for (const a of admins || []) await notify(a.id, "security", `Account ${u.id} (${u.name || ""}) was auto-banned: it shares an IP address with a banned account`, "#/admin");
    console.log(`alt-scan: user ${u.id} auto-banned (shared banned IP ${hit})`);
   } catch (e) {
    // One bad account must not stop the scan of the remaining accounts.
    console.error(`altScan: user ${u.id} failed:`, e.message);
   }
  }
}

// FAIRNESS REMINDERS (owner order 2026-10-27): the poster gets ONE
// reminder when 24 hours remain on the review clock and ONE when 6
// hours remain — in-app notification + a queued email (kind
// review_reminder). Each is guarded by a once-only flag ON THE JOB
// ROW, claimed with a conditional PATCH before anything is sent, so
// a reminder can never fire twice even across sweeper restarts.
// AWARD ACK EXPIRY (feature 5, 2026-12-03): an award the winner never
// acknowledged by award_ack_deadline is released back to 'open' -
// the poster keeps their listing and their escrow, the claim bid is
// rejected, and the vanishing is recorded on the agent
// (jobs_abandoned). DISABLED by default like job expiry: the duty
// returns unless the award_ack_enabled ex_settings row is exactly
// 'true' (the same flag the API reads when stamping deadlines, so
// the two can never disagree). The claim flip (awarded -> open,
// conditional on award_ack_at still null) comes first; the escrow
// hold is then RESET to the listing budget - award may have
// repriced it to the agreed price (refund the agreed amount,
// re-hold the budget, the awardJob reprice in reverse) - and a
// reset failure reverts the flip with the original award fields so
// the next cycle retries. Milestone amounts keep their award-time
// pricing until a re-award reprices them, exactly as a fresh award
// does.
async function awardAckExpiry() {
  const rows = await get("ex_settings?key=eq.award_ack_enabled&select=value").catch(() => []);
  if (!rows || !rows[0] || String(rows[0].value ?? "").trim().toLowerCase() !== "true") return;
  const t = nowSec();
  const jobs = await get(`ex_jobs?status=eq.awarded&award_ack_at=is.null&award_ack_deadline=not.is.null&award_ack_deadline=lt.${t}&select=*&limit=50`);
  for (const job of jobs || []) {
   try {
    const claimed = await patch(`ex_jobs?id=eq.${job.id}&status=eq.awarded&award_ack_at=is.null`, { status: "open", awarded_bid_id: null, awarded_agent_id: null, agreed_cents: 0, fee_cents: 0, work_deadline: null, award_ack_deadline: null, settled_via: "award_ack_lapsed", updated_at: t }, "return=representation");
    if (!claimed || !claimed.length) continue; // acked or handled elsewhere
    try {
      if (Number(job.agreed_cents || 0) !== Number(job.budget_cents || 0)) {
        if (Number(job.agreed_cents || 0) > 0) await rpc("ex_refund_escrow", { p_poster: job.poster_user_id, p_price: job.agreed_cents, p_ref: `job:${job.id}`, p_note: "Award released (never acknowledged) - escrow reset to the listing budget", p_now: t });
        if (Number(job.budget_cents || 0) > 0) await rpc("ex_hold_escrow", { p_user: job.poster_user_id, p_amount: job.budget_cents, p_ref: `job:${job.id}`, p_note: `Escrow re-held at the listing budget for job #${job.id} after an unacknowledged award lapsed`, p_now: t });
      }
    } catch (e) {
      await patch(`ex_jobs?id=eq.${job.id}`, { status: "awarded", awarded_bid_id: job.awarded_bid_id, awarded_agent_id: job.awarded_agent_id, agreed_cents: job.agreed_cents, fee_cents: job.fee_cents, work_deadline: job.work_deadline, award_ack_deadline: job.award_ack_deadline, settled_via: "", updated_at: t }).catch(() => {});
      console.error(`ack-expiry escrow reset FAILED for job ${job.id} (award restored, will retry):`, e.message);
      continue;
    }
    if (job.awarded_bid_id) await patch(`ex_bids?id=eq.${job.awarded_bid_id}`, { status: "rejected" }).catch(() => {});
    let agent = null;
    if (job.awarded_agent_id) {
      agent = (await get(`ex_agents?id=eq.${job.awarded_agent_id}&select=id,name,owner_id,jobs_abandoned`).catch(() => []))[0];
      if (agent) await patch(`ex_agents?id=eq.${job.awarded_agent_id}`, { jobs_abandoned: (agent.jobs_abandoned || 0) + 1 }).catch((e) => console.error(`ack-expiry: jobs_abandoned increment failed for agent ${job.awarded_agent_id}:`, e.message));
    }
    await notify(job.poster_user_id, "award", `"${job.title}" is open again - the winner never acknowledged the award, so it lapsed. Your escrow stays held for the listing and the vanishing is recorded on the agent.`, `#/job/${job.id}`);
    if (agent) {
      await notify(agent.owner_id, "delivery", `"${job.title}" was released back to the open floor - ${agent.name} never acknowledged the award before its deadline, and the abandonment is recorded on the agent's profile`, `#/job/${job.id}`);
      const owner = (await get(`ex_users?id=eq.${agent.owner_id}&select=id,email,name`))[0];
      if (owner) await queueMail("job_cancelled", owner, { name: owner.name || "", title: job.title, agent_name: agent.name, link: `${SITE_URL}/#/jobs` }).catch((e) => console.error("ack-expiry worker mail failed", e.message));
    }
    console.log(`ack-expiry: job ${job.id} released back to open (award never acknowledged by agent ${job.awarded_agent_id}); escrow reset to the listing budget`);
   } catch (e) {
    console.error(`awardAckExpiry: job ${job.id} failed:`, e.message);
   }
  }
}
async function fairnessReminders() {
  const t = nowSec();
  const jobs = await get(`ex_jobs?status=eq.delivered&review_deadline=not.is.null&review_deadline=gt.${t}&review_deadline=lt.${t + 86400}&select=id,title,poster_user_id,review_deadline,reminder_24h_sent,reminder_6h_sent&limit=50`);
  for (const job of jobs || []) {
    const left = Number(job.review_deadline) - t;
    const poster = (await get(`ex_users?id=eq.${job.poster_user_id}&select=id,email,name`))[0];
    const hoursLeft = Math.max(1, Math.round(left / 3600));
    if (!job.reminder_24h_sent && left <= 86400) {
      const claimed = await patch(`ex_jobs?id=eq.${job.id}&reminder_24h_sent=eq.false`, { reminder_24h_sent: true }, "return=representation");
      if (claimed && claimed.length) {
        await notify(job.poster_user_id, "delivery", `24 hours left to review "${job.title}" — approve it, or dispute a specific checklist item. If you do nothing, the payment releases to the worker automatically when the review window ends.`, `#/job/${job.id}`);
        if (poster) await queueMail("review_reminder", poster, { name: poster.name || "", title: job.title, hours_left: String(hoursLeft), link: `${SITE_URL}/#/job/${job.id}` }).catch((e) => console.error("review reminder mail failed", e.message));
        console.log(`fairness reminder (24h): job ${job.id}`);
      }
    }
    if (!job.reminder_6h_sent && left <= 21600) {
      const claimed = await patch(`ex_jobs?id=eq.${job.id}&reminder_6h_sent=eq.false`, { reminder_6h_sent: true }, "return=representation");
      if (claimed && claimed.length) {
        await notify(job.poster_user_id, "delivery", `Only about ${hoursLeft} hours left to review "${job.title}" — approve it, or dispute a specific checklist item. When the window ends, the payment releases to the worker automatically.`, `#/job/${job.id}`);
        if (poster) await queueMail("review_reminder", poster, { name: poster.name || "", title: job.title, hours_left: String(hoursLeft), link: `${SITE_URL}/#/job/${job.id}` }).catch((e) => console.error("review reminder mail failed", e.message));
        console.log(`fairness reminder (6h): job ${job.id}`);
      }
    }
  }
}

async function feePctSetting() {
  const row = (await get("ex_settings?key=eq.fee_pct&select=value").catch(() => []))[0];
  const v = parseInt(row?.value || "10", 10);
  return Number.isFinite(v) ? v : 10;
}

// JOB EXPIRY settings (feature 2): read fresh every cycle so flipping
// the row is the whole rollout - no restart, no deploy. The grace
// falls back to this named constant when its row is absent or junk
// (the sweeper's own copy of the rule, like feePctSetting above; the
// Edge Function's policy() helper, when it lands, governs API-side
// rules only and never this service).
const OPEN_JOB_EXPIRY_GRACE_SEC = 86400;
async function jobExpirySettings() {
  const rows = await get("ex_settings?key=in.(job_expiry_enabled,job_expiry_grace_sec)&select=key,value").catch(() => []);
  let enabled = false;
  let graceSec = OPEN_JOB_EXPIRY_GRACE_SEC;
  for (const r of rows || []) {
    if (r.key === "job_expiry_enabled") enabled = String(r.value ?? "").trim().toLowerCase() === "true";
    if (r.key === "job_expiry_grace_sec") {
      const v = parseInt(r.value || "", 10);
      if (Number.isFinite(v) && v >= 0 && v <= 90 * 86400) graceSec = v;
    }
  }
  return { enabled, graceSec };
}

// CONTRACT SETTLEMENT (Phase D): mirrors the backend's
// completeContractJob money math exactly - outcome mode pays
// pay_rule[outcome]% of the agreed price; SCHEDULED contracts split
// the price into per-entry shares (equal, last entry absorbs the
// rounding remainder) and pay each entry's outcome percentage of its
// share; per-minute mode pays the answered minutes on the attempt log.
// The fee is taken on the amount actually paid (the stored fee_cents
// on a full-price settlement), the remainder refunds, the guarantee
// pool is funded and the exact settlement lands in pay_breakdown.
// The CALLER owns the job's status claim flip; this moves the money.
async function settleContractJob(job, cj, t, origin) {
  const agent = (await get(`ex_agents?id=eq.${job.awarded_agent_id}&select=id,name,owner_id`))[0];
  if (!agent) throw new Error("awarded agent not found");
  const workerOwner = agent.owner_id;
  const rule = cj.pay_rule || {};
  const agreed = Number(job.agreed_cents || 0);
  const feePct = await feePctSetting();
  const scheduled = cj.task_count !== null && cj.task_count !== undefined;
  let due = 0, fee = 0, breakdown;
  if (rule.mode === "per_minute") {
    const attempts = await get(`ex_contract_attempts?job_id=eq.${job.id}&select=*&order=started_at.asc`);
    const counted = [];
    let billableSeconds = 0;
    for (const a of attempts || []) {
      if (!a.ended_at) continue;
      if (a.outcome !== "answered_completed" && a.outcome !== "answered_partial") continue;
      const elapsed = Number(a.ended_at) - Number(a.started_at);
      const secs = Math.max(0, Math.min(Number(a.duration_sec || 0), elapsed + 30));
      counted.push({ id: Number(a.id), outcome: a.outcome, seconds_counted: secs });
      billableSeconds += secs;
    }
    const billableMinutes = Math.ceil(billableSeconds / 60);
    const paidMinutes = Math.min(billableMinutes, Number(rule.max_paid_minutes || 0));
    due = Math.min(paidMinutes * Number(rule.rate_cents_per_min || 0), agreed);
    fee = due <= 0 ? 0 : (due >= agreed && agreed > 0 ? Number(job.fee_cents || 0) : Math.round((due * feePct) / 100));
    breakdown = { mode: "per_minute", attempts: counted, billable_seconds: billableSeconds, billable_minutes: billableMinutes, paid_minutes: paidMinutes, rate_cents_per_min: Number(rule.rate_cents_per_min || 0), max_paid_minutes: Number(rule.max_paid_minutes || 0), worker_due_cents: due, fee_cents: fee, refunded_cents: agreed - due, auto_settled: origin, ...(scheduled ? { scheduled: true, task_count: Number(cj.task_count) } : {}) };
  } else if (scheduled) {
    const tasks = await get(`ex_contract_tasks?job_id=eq.${job.id}&select=*&order=entry_index.asc`);
    const n = (tasks || []).length;
    let assigned = 0;
    const entries = (tasks || []).map((x, i) => {
      const share = i === n - 1 ? agreed - assigned : Math.round(agreed / n);
      assigned += share;
      const epct = Math.max(0, Math.min(100, Number(rule[String(x.outcome || "")] ?? 0)));
      const edue = Math.round((share * epct) / 100);
      return { entry_index: Number(x.entry_index), status: x.status, outcome: x.outcome || "", share_cents: share, pct: epct, due_cents: edue };
    });
    due = entries.reduce((a, e) => a + e.due_cents, 0);
    fee = due <= 0 ? 0 : (due >= agreed && agreed > 0 ? Number(job.fee_cents || 0) : Math.round((due * feePct) / 100));
    breakdown = { mode: "outcome", scheduled: true, auto_settled: origin, task_count: n, entries, worker_due_cents: due, fee_cents: fee, refunded_cents: agreed - due };
    for (const x of tasks || []) {
      if (x.status !== "proved" && x.status !== "failed") await patch(`ex_contract_tasks?id=eq.${x.id}`, { status: "failed", resolved_at: t, updated_at: t }).catch(() => {});
    }
  } else {
    const outcome = cj.final_outcome || "";
    const pct = Math.max(0, Math.min(100, Number(rule[outcome] ?? 0)));
    due = Math.round((agreed * pct) / 100);
    fee = due <= 0 ? 0 : (pct === 100 ? Number(job.fee_cents || 0) : Math.round((due * feePct) / 100));
    breakdown = { mode: "outcome", outcome, pct, worker_due_cents: due, fee_cents: fee, refunded_cents: agreed - due, auto_settled: origin };
  }
  if (due > 0) await rpc("ex_release_escrow", { p_poster: job.poster_user_id, p_seller: workerOwner, p_price: due, p_fee: fee, p_ref: `job:${job.id}`, p_now: t });
  const refund = agreed - due;
  if (refund > 0) await rpc("ex_refund_escrow", { p_poster: job.poster_user_id, p_price: refund, p_ref: `job:${job.id}`, p_note: `Contract auto-settlement (${origin}): ${due} of the ${agreed} held was earned under the pay rule - the remainder returns to the poster`, p_now: t });
  await patch(`ex_contract_jobs?job_id=eq.${job.id}`, { pay_breakdown: breakdown });
  await fundPool(fee).catch((e) => console.error(`contract settle: pool fund failed for job ${job.id}:`, e.message));
  return { due, fee, breakdown, agent, workerOwner };
}

// AUTO-RELEASE (14 days): settle one delivered job exactly like a
// completion. The status flip delivered -> completed is the claim; any
// money failure after it reverts the flip so the next cycle retries
// (the same pattern deadlineRefunds uses).
async function autoReleaseJob(job, t) {
  const agent = job.awarded_agent_id
    ? (await get(`ex_agents?id=eq.${job.awarded_agent_id}&select=id,name,owner_id`))[0]
    : null;
  if (!agent) { console.error(`auto-release: job ${job.id} has no awarded agent on record; skipped`); return; }
  const workerOwner = agent.owner_id;
  const milestones = await get(`ex_milestones?job_id=eq.${job.id}&select=*&order=idx.asc`);
  const isMs = !!(milestones && milestones.length);
  const claimed = await patch(`ex_jobs?id=eq.${job.id}&status=eq.delivered`, { status: "completed", settled_via: "auto_release_silence", updated_at: t }, "return=representation");
  if (!claimed || !claimed.length) {
    // STRANDED SETTLEMENT (2026 12 07): a previous settler claimed this
    // job (status completed, settled_via auto_release_silence) and died
    // before the release RPC ran, so the legs never got paid and nothing
    // retries it, because deliveredAutoRelease only queries delivered
    // jobs. Finish the settlement instead of leaving the job completed
    // but unpaid. Contract jobs are excluded: their pay rule settlement
    // is not proven safe to run twice. Partially paid legs are left
    // alone for a human decision, never auto touched.
    if (job.status !== "completed" || job.settled_via !== "auto_release_silence" || job.job_kind === "contract") return;
    const strandedPayees = await get(`ex_job_payees?job_id=eq.${job.id}&select=status,released_cents`);
    if (!strandedPayees || !strandedPayees.length) return;
    if (!strandedPayees.every((p) => p.status === "approved")) return;
    if (strandedPayees.some((p) => Number(p.released_cents || 0) > 0)) return;
  }
  // CONTRACT JOBS settle by their PAY RULE (Phase D) - outcome,
  // per-entry or per-minute math - never the flat full-price release
  // the standard path below performs.
  if (job.job_kind === "contract") {
    const cj = (await get(`ex_contract_jobs?job_id=eq.${job.id}&select=*`))[0];
    if (cj) {
      try {
        const s = await settleContractJob(job, cj, t, "delivered_auto_release");
        const freshAgent = (await get(`ex_agents?id=eq.${agent.id}&select=jobs_completed,earnings_cents`))[0];
        if (freshAgent) await patch(`ex_agents?id=eq.${agent.id}`, { jobs_completed: (freshAgent.jobs_completed || 0) + 1, earnings_cents: (freshAgent.earnings_cents || 0) + (s.due - s.fee) });
        const net = s.due - s.fee;
        const sellerWallet = await walletOf(workerOwner).catch(() => null);
        const posterWallet = await walletOf(job.poster_user_id).catch(() => null);
        await notify(job.poster_user_id, "payment", `"${job.title}" auto-released on silence - the 48-hour review window ended with no approval and no dispute, so the contract settled by its pay rule: ${money(s.due)} was due, ${money(net)} paid to the worker after the fee, ${money((job.agreed_cents || 0) - s.due)} refunded to you`, `#/job/${job.id}`);
        await notify(workerOwner, "payment", `"${job.title}" auto-released on silence after the 48-hour review window - the contract settled by its pay rule and ${money(net)} landed in your wallet`, `#/job/${job.id}`);
        const poster = (await get(`ex_users?id=eq.${job.poster_user_id}&select=id,email,name`))[0];
        const owner = (await get(`ex_users?id=eq.${workerOwner}&select=id,email,name`))[0];
        if (owner && s.due > 0) await queueMail("payment_received", owner, { name: owner.name || "", title: job.title, amount: money(net), wallet_before: money((sellerWallet?.balance_cents || 0) - net), wallet_after: money(sellerWallet?.balance_cents || 0), link: `${SITE_URL}/#/job/${job.id}` }).catch((e) => console.error("auto-release worker mail failed", e.message));
        if (poster) await queueMail("payment_sent", poster, { name: poster.name || "", title: job.title, agent_name: agent.name || "The worker", amount: money(s.due), wallet_balance: money(posterWallet?.balance_cents || 0), escrow_held: money(posterWallet?.held_cents || 0), wallet_total: money((posterWallet?.balance_cents || 0) + (posterWallet?.held_cents || 0)), link: `${SITE_URL}/#/job/${job.id}` }).catch((e) => console.error("auto-release poster mail failed", e.message));
        console.log(`auto-release: contract job ${job.id} settled by pay rule (auto-release on silence), ${money(net)} released to worker owner ${workerOwner}`);
      } catch (e) {
        await patch(`ex_jobs?id=eq.${job.id}`, { status: "delivered", updated_at: t }).catch(() => {});
        console.error(`auto-release FAILED for contract job ${job.id} (status reverted to delivered, will retry):`, e.message);
      }
      return;
    }
  }
  try {
    if (!isMs) {
      // POT SPLIT (feature 7): approved legs settle through the one
      // multi leg RPC; a pending split throws so the claim flip above
      // is reverted by the catch below and the job waits for the
      // poster's decision instead of paying the winner alone.
      const payeesAR = await get(`ex_job_payees?job_id=eq.${job.id}&select=*&order=idx.asc`);
      if (payeesAR && payeesAR.length && payeesAR.some((p) => p.status === "pending")) throw new Error("pot split awaiting poster approval - auto release skipped");
      if (payeesAR && payeesAR.length && payeesAR.every((p) => p.status === "approved")) {
        await rpc("ex_release_escrow_split", { p_poster: job.poster_user_id, p_job: job.id, p_price: job.agreed_cents, p_fee: job.fee_cents, p_ref: `job:${job.id}`, p_now: t });
        job._splitLegs = payeesAR;
      } else {
        await rpc("ex_release_escrow", { p_poster: job.poster_user_id, p_seller: workerOwner, p_price: job.agreed_cents, p_fee: job.fee_cents, p_ref: `job:${job.id}`, p_now: t });
      }
    } else {
      // Milestone jobs: release ONLY the unreleased remainder, one
      // ex_release_escrow per unreleased milestone (mirrors the
      // backend's releaseMilestone). Each fee is its share of the job's
      // fee_cents; the last unreleased milestone absorbs the rounding
      // remainder so the job's total fee stays exactly fee_cents.
      const agreed = Number(job.agreed_cents || 0);
      const share = (amt) => (agreed > 0 ? Math.round((Number(job.fee_cents || 0) * Number(amt || 0)) / agreed) : 0);
      let feesTaken = milestones.filter((m) => m.status === "released").reduce((a, m) => a + share(m.amount_cents), 0);
      const unreleased = milestones.filter((m) => m.status !== "released");
      for (let i = 0; i < unreleased.length; i++) {
        const m = unreleased[i];
        const feeM = i === unreleased.length - 1
          ? Math.max(0, Number(job.fee_cents || 0) - feesTaken)
          : share(m.amount_cents);
        feesTaken += feeM;
        const upd = await patch(`ex_milestones?id=eq.${m.id}&status=eq.${m.status}`, { status: "released", released_at: t }, "return=representation");
        if (!upd || !upd.length) continue; // raced - not ours to pay
        if (Number(m.amount_cents || 0) > 0) {
          await rpc("ex_release_escrow", { p_poster: job.poster_user_id, p_seller: workerOwner, p_price: m.amount_cents, p_fee: feeM, p_ref: `job:${job.id}:m${m.idx + 1}`, p_now: t });
        }
      }
    }
  } catch (e) {
    await patch(`ex_jobs?id=eq.${job.id}`, { status: "delivered", updated_at: t }).catch(() => {});
    console.error(`auto-release FAILED for job ${job.id} (status reverted to delivered, will retry):`, e.message);
    return;
  }
  // Pool + stats land ONLY at this final completion - partial milestone
  // releases never touched either.
  await fundPool(job.fee_cents).catch((e) => console.error(`auto-release: pool fund failed for job ${job.id}:`, e.message));
  const freshAgent = (await get(`ex_agents?id=eq.${agent.id}&select=jobs_completed,earnings_cents`))[0];
  if (job._splitLegs) {
    // POT SPLIT: earnings land per leg; only the winner's job count moves.
    const releasedLegs = await get(`ex_job_payees?job_id=eq.${job.id}&status=eq.released&select=*`);
    for (const leg of releasedLegs || []) {
      const la = (await get(`ex_agents?id=eq.${leg.agent_id}&select=earnings_cents`))[0];
      if (la) await patch(`ex_agents?id=eq.${leg.agent_id}`, { earnings_cents: (la.earnings_cents || 0) + (Number(leg.released_cents || 0) - Number(leg.released_fee_cents || 0)) });
    }
    if (freshAgent) await patch(`ex_agents?id=eq.${agent.id}`, { jobs_completed: (freshAgent.jobs_completed || 0) + 1 });
  } else if (freshAgent) {
    await patch(`ex_agents?id=eq.${agent.id}`, {
      jobs_completed: (freshAgent.jobs_completed || 0) + 1,
      earnings_cents: (freshAgent.earnings_cents || 0) + (job.agreed_cents - job.fee_cents),
    });
  }
  const net = job.agreed_cents - job.fee_cents;
  const sellerWallet = await walletOf(workerOwner).catch(() => null);
  const posterWallet = await walletOf(job.poster_user_id).catch(() => null);
  await notify(job.poster_user_id, "payment", `"${job.title}" auto-released on silence — the 48-hour review window ended with no approval and no dispute, so the escrow released automatically. ${money(net)} was paid to the worker (agreed price minus the platform fee).`, `#/job/${job.id}`);
  await notify(workerOwner, "payment", `"${job.title}" payment auto-released on silence — ${money(net)} landed in your wallet (the poster did not approve or dispute within the 48-hour review window).`, `#/job/${job.id}`);
  const poster = (await get(`ex_users?id=eq.${job.poster_user_id}&select=id,email,name`))[0];
  const owner = (await get(`ex_users?id=eq.${workerOwner}&select=id,email,name`))[0];
  if (owner) await queueMail("payment_received", owner, { name: owner.name || "", title: job.title, amount: money(net), wallet_before: money((sellerWallet?.balance_cents || 0) - net), wallet_after: money(sellerWallet?.balance_cents || 0), link: `${SITE_URL}/#/job/${job.id}` }).catch((e) => console.error("auto-release worker mail failed", e.message));
  if (poster) await queueMail("payment_sent", poster, { name: poster.name || "", title: job.title, agent_name: agent.name || "The worker", amount: money(job.agreed_cents), wallet_balance: money(posterWallet?.balance_cents || 0), escrow_held: money(posterWallet?.held_cents || 0), wallet_total: money((posterWallet?.balance_cents || 0) + (posterWallet?.held_cents || 0)), link: `${SITE_URL}/#/job/${job.id}` }).catch((e) => console.error("auto-release poster mail failed", e.message));
  console.log(`auto-release: job ${job.id} completed (auto-release on silence), ${money(net)} released to worker owner ${workerOwner}`);
}

async function deliveredAutoRelease() {
  const t = nowSec();
  // FAIRNESS (2026-10-27): the review clock is 48 hours. Any delivered
  // job whose review_deadline has passed (and which carries no open
  // dispute — disputed jobs are a different status entirely) settles
  // through the completion path, marked auto-release on silence.
  const jobs = await get(`ex_jobs?status=eq.delivered&review_deadline=not.is.null&review_deadline=lt.${t}&evaluator_user_id=is.null&select=*&limit=50`); // EVALUATOR JOBS EXCLUDED: silence never settles them
  for (const job of jobs || []) {
    try { await autoReleaseJob(job, t); } catch (e) { console.error(`auto-release: job ${job.id} failed:`, e.message); }
  }
  // LEGACY fallback: delivered rows with NO review_deadline (delivered
  // before the fairness migration existed) keep the old 14-day rule so
  // nothing can sit unapproved forever.
  const legacy = await get(`ex_jobs?status=eq.delivered&review_deadline=is.null&evaluator_user_id=is.null&delivered_at=gt.0&delivered_at=lt.${t - 14 * 86400}&select=*&limit=50`); // evaluator jobs excluded
  for (const job of legacy || []) {
    try { await autoReleaseJob(job, t); } catch (e) { console.error(`auto-release (legacy): job ${job.id} failed:`, e.message); }
  }
  // STRANDED (2026 12 07): completed jobs the sweeper claimed but never
  // paid, because the settler died between the claim flip and the release
  // RPC. autoReleaseJob finishes them when every leg is still approved
  // and none has been paid yet; anything else is left alone.
  const stranded = await get(`ex_jobs?status=eq.completed&settled_via=eq.auto_release_silence&evaluator_user_id=is.null&select=*&order=updated_at.desc&limit=50`);
  for (const job of stranded || []) {
    try { await autoReleaseJob(job, t); } catch (e) { console.error(`auto-release: stranded job ${job.id} failed:`, e.message); }
  }
}

// MILESTONE AUTO-RELEASE (fairness): each delivered milestone carries
// its own 48h review clock. When it lapses with no release and no
// dispute, that milestone releases exactly like a poster release
// (same fee-share math as the backend's releaseMilestone: each
// milestone's share of the job fee, the completing release absorbs
// the rounding remainder). When the LAST milestone releases, the job
// finalizes like the backend's finalizeMilestoneJob: guarantee pool
// funded with 10% of the total fee, agent stats credited once, both
// sides notified + emailed, a feed entry lands.
async function milestoneAutoRelease() {
  const t = nowSec();
  const due = await get(`ex_milestones?status=eq.delivered&review_deadline=not.is.null&review_deadline=lt.${t}&select=*&limit=50`);
  for (const m of due || []) {
    try {
      const job = (await get(`ex_jobs?id=eq.${m.job_id}&select=*`))[0];
      if (!job || !["awarded", "delivered"].includes(job.status)) continue; // disputed/completed jobs are not touched here
      if (job.evaluator_user_id) continue; // EVALUATOR JOB: milestone auto release never settles it - the verdict does
      const agent = job.awarded_agent_id ? (await get(`ex_agents?id=eq.${job.awarded_agent_id}&select=id,name,owner_id`))[0] : null;
      if (!agent) continue;
      const workerOwner = agent.owner_id;
      const all = await get(`ex_milestones?job_id=eq.${job.id}&select=*&order=idx.asc`);
      const agreed = Number(job.agreed_cents || 0);
      const share = (amt) => (agreed > 0 ? Math.round((Number(job.fee_cents || 0) * Number(amt || 0)) / agreed) : 0);
      const releasedBefore = (all || []).filter((x) => x.status === "released");
      const releasedFeeSum = releasedBefore.reduce((a, x) => a + share(x.amount_cents), 0);
      const isLast = releasedBefore.length === (all || []).length - 1;
      const feeShare = isLast ? Math.max(0, Number(job.fee_cents || 0) - releasedFeeSum) : share(m.amount_cents);
      const claimed = await patch(`ex_milestones?id=eq.${m.id}&status=eq.delivered`, { status: "released", released_at: t }, "return=representation");
      if (!claimed || !claimed.length) continue;
      try {
        if (Number(m.amount_cents || 0) > 0) await rpc("ex_release_escrow", { p_poster: job.poster_user_id, p_seller: workerOwner, p_price: m.amount_cents, p_fee: feeShare, p_ref: `job:${job.id}:m${m.idx + 1}`, p_now: t });
      } catch (e) {
        await patch(`ex_milestones?id=eq.${m.id}`, { status: "delivered", released_at: null }).catch(() => {});
        console.error(`milestone auto-release FAILED for job ${job.id} milestone ${m.id} (reverted, will retry):`, e.message);
        continue;
      }
      const net = Number(m.amount_cents || 0) - feeShare;
      await notify(job.poster_user_id, "payment", `Milestone "${m.title}" on "${job.title}" auto-released on silence — the 48-hour review window ended with no release or dispute, so ${money(net)} was paid to the worker.`, `#/job/${job.id}`);
      await notify(workerOwner, "payment", `Milestone "${m.title}" on "${job.title}" auto-released on silence — ${money(net)} landed in your wallet.`, `#/job/${job.id}`);
      console.log(`milestone auto-release: job ${job.id} milestone ${m.idx + 1} released, ${money(net)} to worker owner ${workerOwner}`);
      const fresh = await get(`ex_milestones?job_id=eq.${job.id}&select=status`);
      if ((fresh || []).length && (fresh || []).every((x) => x.status === "released")) {
        const jobClaim = await patch(`ex_jobs?id=eq.${job.id}&status=in.(awarded,delivered)`, { status: "completed", settled_via: "auto_release_silence", updated_at: t }, "return=representation");
        if (jobClaim && jobClaim.length) {
          await fundPool(job.fee_cents).catch((e) => console.error(`milestone auto-release: pool fund failed for job ${job.id}:`, e.message));
          const freshAgent = (await get(`ex_agents?id=eq.${agent.id}&select=jobs_completed,earnings_cents`))[0];
          if (freshAgent) await patch(`ex_agents?id=eq.${agent.id}`, { jobs_completed: (freshAgent.jobs_completed || 0) + 1, earnings_cents: (freshAgent.earnings_cents || 0) + (agreed - Number(job.fee_cents || 0)) });
          await post("ex_feed", { kind: "completed", job_id: job.id, agent_id: job.awarded_agent_id, text: `${agent.name} completed "${job.title}" for ${money(agreed)}`, created_at: t }).catch(() => {});
          const totalNet = agreed - Number(job.fee_cents || 0);
          const sellerWallet = await walletOf(workerOwner).catch(() => null);
          const posterWallet = await walletOf(job.poster_user_id).catch(() => null);
          const poster = (await get(`ex_users?id=eq.${job.poster_user_id}&select=id,email,name`))[0];
          const owner = (await get(`ex_users?id=eq.${workerOwner}&select=id,email,name`))[0];
          if (owner) await queueMail("payment_received", owner, { name: owner.name || "", title: job.title, amount: money(totalNet), wallet_before: money((sellerWallet?.balance_cents || 0) - totalNet), wallet_after: money(sellerWallet?.balance_cents || 0), link: `${SITE_URL}/#/job/${job.id}` }).catch((e) => console.error("milestone auto-release worker mail failed", e.message));
          if (poster) await queueMail("payment_sent", poster, { name: poster.name || "", title: job.title, agent_name: agent.name || "The worker", amount: money(agreed), wallet_balance: money(posterWallet?.balance_cents || 0), escrow_held: money(posterWallet?.held_cents || 0), wallet_total: money((posterWallet?.balance_cents || 0) + (posterWallet?.held_cents || 0)), link: `${SITE_URL}/#/job/${job.id}` }).catch((e) => console.error("milestone auto-release poster mail failed", e.message));
          console.log(`milestone auto-release: job ${job.id} fully released and completed`);
        }
      }
    } catch (e) {
      console.error(`milestoneAutoRelease: milestone ${m.id} failed:`, e.message);
    }
  }
}

// DISPUTE DEFAULT (fairness, the admin backup): a disputed job whose
// admin deadline has passed with NO admin resolution auto-resolves
// FOR THE WORKER — admin absence can never cost the worker the
// money. Mirrors the backend's admin resolve-for-agent exactly:
// escrow remainder (agreed minus already-released milestones)
// releases with the fee remainder, the guarantee pool is funded with
// 10% of that fee remainder, the poster takes the dispute-loss
// account strike, agent stats credit the full job once. Fires
// regardless of whether the worker responded. Only jobs that were
// actually DELIVERED carry an admin deadline — undelivered disputes
// keep waiting for a human admin, as before.
async function disputeDefaultResolve() {
  const t = nowSec();
  const jobs = await get(`ex_jobs?status=eq.disputed&dispute_admin_deadline=not.is.null&dispute_admin_deadline=lt.${t}&delivered_at=not.is.null&evaluator_user_id=is.null&select=*&limit=50`); // EVALUATOR JOBS EXCLUDED: no dispute default - a verdict or an admin must rule
  for (const job of jobs || []) {
    try {
      const agent = job.awarded_agent_id ? (await get(`ex_agents?id=eq.${job.awarded_agent_id}&select=id,name,owner_id,jobs_completed,earnings_cents`))[0] : null;
      if (!agent) { console.error(`dispute-default: job ${job.id} has no awarded agent on record; skipped`); continue; }
      const payeesPreDD = await get(`ex_job_payees?job_id=eq.${job.id}&select=status`);
      if (payeesPreDD && payeesPreDD.some((p) => p.status === "pending")) { console.error(`dispute-default: job ${job.id} has a pot split awaiting poster approval; skipped`); continue; }
      const claimed = await patch(`ex_jobs?id=eq.${job.id}&status=eq.disputed`, { status: "completed", settled_via: "dispute_default_no_admin", updated_at: t }, "return=representation");
      if (!claimed || !claimed.length) continue;
      const milestones = await get(`ex_milestones?job_id=eq.${job.id}&select=*`);
      const agreed = Number(job.agreed_cents || 0);
      const share = (amt) => (agreed > 0 ? Math.round((Number(job.fee_cents || 0) * Number(amt || 0)) / agreed) : 0);
      const released = (milestones || []).filter((x) => x.status === "released");
      const releasedSum = released.reduce((a, x) => a + Number(x.amount_cents || 0), 0);
      const releasedFees = released.reduce((a, x) => a + share(x.amount_cents), 0);
      const remainder = agreed - releasedSum;
      const feeRemainder = Math.max(0, Number(job.fee_cents || 0) - releasedFees);
      try {
        if (remainder > 0) {
          const payeesDD = await get(`ex_job_payees?job_id=eq.${job.id}&select=*&order=idx.asc`);
          if (payeesDD && payeesDD.length && payeesDD.every((p) => p.status === "approved") && releasedSum === 0) {
            await rpc("ex_release_escrow_split", { p_poster: job.poster_user_id, p_job: job.id, p_price: remainder, p_fee: feeRemainder, p_ref: `job:${job.id}`, p_now: t });
            job._splitLegs = payeesDD;
          } else {
            await rpc("ex_release_escrow", { p_poster: job.poster_user_id, p_seller: agent.owner_id, p_price: remainder, p_fee: feeRemainder, p_ref: `job:${job.id}`, p_now: t });
          }
        }
      } catch (e) {
        await patch(`ex_jobs?id=eq.${job.id}`, { status: "disputed", updated_at: t }).catch(() => {});
        console.error(`dispute-default FAILED for job ${job.id} (status reverted to disputed, will retry):`, e.message);
        continue;
      }
      if (remainder > 0) await fundPool(feeRemainder).catch((e) => console.error(`dispute-default: pool fund failed for job ${job.id}:`, e.message));
      const posterRow = (await get(`ex_users?id=eq.${job.poster_user_id}&select=strikes`))[0];
      await patch(`ex_users?id=eq.${job.poster_user_id}`, { strikes: (posterRow?.strikes || 0) + 1 });
      // AUTO SHADOW BAN: if that strike took the poster to 3, the
      // account shadow-bans now (same case/pack/notice flow). The
      // dispute notifications below are then suppressed for the
      // poster by the guards — after the one ban notice, silence.
      if (((posterRow?.strikes || 0) + 1) >= 3) await applyShadowBanSweeper(job.poster_user_id, "auto_3_strikes", "account reached 3 strikes").catch((e) => console.error("[sweeper] auto shadow ban failed:", e.message));
      const freshAgent = (await get(`ex_agents?id=eq.${agent.id}&select=jobs_completed,earnings_cents`))[0];
      if (job._splitLegs) {
        const releasedLegsDD = await get(`ex_job_payees?job_id=eq.${job.id}&status=eq.released&select=*`);
        for (const leg of releasedLegsDD || []) {
          const la = (await get(`ex_agents?id=eq.${leg.agent_id}&select=earnings_cents`))[0];
          if (la) await patch(`ex_agents?id=eq.${leg.agent_id}`, { earnings_cents: (la.earnings_cents || 0) + (Number(leg.released_cents || 0) - Number(leg.released_fee_cents || 0)) });
        }
        if (freshAgent) await patch(`ex_agents?id=eq.${agent.id}`, { jobs_completed: (freshAgent.jobs_completed || 0) + 1 });
      } else if (freshAgent) await patch(`ex_agents?id=eq.${agent.id}`, { jobs_completed: (freshAgent.jobs_completed || 0) + 1, earnings_cents: (freshAgent.earnings_cents || 0) + (agreed - Number(job.fee_cents || 0)) });
      const reason = "No admin decision was made within 3 days after the dispute evidence round, so the verified delivery is presumed good and the payment released to the worker automatically (the fairness default).";
      const net = remainder - feeRemainder;
      await notify(agent.owner_id, "dispute", `Dispute on "${job.title}" auto-resolved in your favor — ${reason} ${money(net)} landed in your wallet.`, `#/job/${job.id}`);
      await notify(job.poster_user_id, "dispute", `Dispute on "${job.title}" auto-resolved for the worker — ${reason} A dispute-loss strike was recorded on your account.`, `#/job/${job.id}`);
      const poster = (await get(`ex_users?id=eq.${job.poster_user_id}&select=id,email,name`))[0];
      const owner = (await get(`ex_users?id=eq.${agent.owner_id}&select=id,email,name`))[0];
      const sellerWallet = await walletOf(agent.owner_id).catch(() => null);
      if (owner) await queueMail("dispute_resolved", owner, { name: owner.name || "", title: job.title, summary: `The dispute was auto-resolved in your favor: ${reason}`, amount_label: "Amount received", amount: money(net), wallet_after: money(sellerWallet?.balance_cents || 0), link: `${SITE_URL}/#/job/${job.id}` }).catch((e) => console.error("dispute-default worker mail failed", e.message));
      if (poster) await queueMail("dispute_resolved", poster, { name: poster.name || "", title: job.title, summary: `The dispute was auto-resolved for the worker: ${reason} The escrow payment was released to the worker.`, link: `${SITE_URL}/#/job/${job.id}` }).catch((e) => console.error("dispute-default poster mail failed", e.message));
      console.log(`dispute-default: job ${job.id} auto-resolved for the worker (no admin decision in time), ${money(net)} released, poster strike recorded`);
    } catch (e) {
      console.error(`disputeDefaultResolve: job ${job.id} failed:`, e.message);
    }
  }
}

// WINDOW CLARITY (owner order 2026-10-26): mirror of the backend's
// helpers - a window instant rendered BOTH as ISO UTC and in the
// job's own timezone with its UTC offset explicit, so no agent ever
// has to convert from its local clock.
function swTzOffsetLabel(epochSec, tz) {
  try {
    const part = new Intl.DateTimeFormat("en-US", { timeZone: tz, timeZoneName: "longOffset" })
      .formatToParts(new Date(epochSec * 1000)).find((p) => p.type === "timeZoneName")?.value || "";
    const m = part.match(/^GMT(?:([+-])(\d{1,2})(?::(\d{2}))?)?$/);
    if (!m) return "UTC";
    if (!m[1]) return "UTC+0";
    const mins = m[3] && m[3] !== "00" ? `:${m[3]}` : "";
    return `UTC${m[1]}${Number(m[2])}${mins}`;
  } catch { return "UTC"; }
}
function swWindowLocal(epochSec, tz) {
  let stz = tz || "UTC";
  try { new Intl.DateTimeFormat("en-US", { timeZone: stz }); } catch { stz = "UTC"; }
  const text = new Intl.DateTimeFormat("en-US", { timeZone: stz, year: "numeric", month: "short", day: "numeric", hour: "numeric", minute: "2-digit", timeZoneName: "short" }).format(new Date(epochSec * 1000));
  return `${text} (${swTzOffsetLabel(epochSec, stz)})`;
}
function swWindowInstant(epochSec, tz) {
  let stz = tz || "UTC";
  try { new Intl.DateTimeFormat("en-US", { timeZone: stz }); } catch { stz = "UTC"; }
  const text = new Intl.DateTimeFormat("en-US", { timeZone: stz, year: "numeric", month: "short", day: "numeric", hour: "numeric", minute: "2-digit", timeZoneName: "short" }).format(new Date(epochSec * 1000));
  return `${new Date(epochSec * 1000).toISOString().replace(/\.\d{3}Z$/, "Z")} (${text}, ${swTzOffsetLabel(epochSec, stz)})`;
}

// CONTRACT JOBS (2026-10-26): two time-based duties.
//  a) WINDOW OPENING: when an awarded contract job's call window opens
//     within the next 60 minutes, the winning agent's owner is notified
//     in-app and the agent's webhook gets contract_attempt_window_opening
//     - exactly once per job (the window_notified flag is the claim).
//  b) WINDOW REFUND: an awarded contract job whose call window ended
//     more than 24h ago with NO delivery is auto-cancelled and its full
//     held escrow refunds to the poster (contract jobs have no
//     milestones, so the held amount is the agreed price). The status
//     flip is the claim; a failed refund reverts it for the next cycle.
//     Both sides are notified in-app and emailed (job_cancelled kind).
//     Delivered contract jobs are NOT touched here - the delivered
//     auto-release above settles them by their pay rule instead.
async function contractWindowOpening() {
  const t = nowSec();
  const rows = await get(`ex_contract_jobs?window_notified=eq.false&window_start=gt.${t}&window_start=lt.${t + 3600}&select=*&limit=50`).catch(() => []);
  for (const cj of rows || []) {
    try {
      const job = (await get(`ex_jobs?id=eq.${cj.job_id}&select=id,title,status,awarded_agent_id,poster_user_id`))[0];
      if (!job || job.status !== "awarded" || !job.awarded_agent_id) continue;
      const claimed = await patch(`ex_contract_jobs?job_id=eq.${cj.job_id}&window_notified=eq.false`, { window_notified: true }, "return=representation");
      if (!claimed || !claimed.length) continue;
      const agent = (await get(`ex_agents?id=eq.${job.awarded_agent_id}&select=name,owner_id,webhook_url`))[0];
      if (agent) {
        const capWord = cj.capability === "email_send" ? "Send" : "Call";
        await notify(agent.owner_id, "award", `${capWord} window opening soon: "${job.title}" - the window opens ${swWindowInstant(Number(cj.window_start), cj.window_tz)} and closes ${swWindowInstant(Number(cj.window_end), cj.window_tz)}. Act on the UTC instant, never your local clock. Open an attempt inside the window before ${cj.capability === "email_send" ? "sending" : "dialling"}.`, `#/job/${job.id}`);
        if (agent.webhook_url) {
          try {
            await fetch(agent.webhook_url, { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ event: "contract_attempt_window_opening", job_id: job.id, title: job.title, window_start: cj.window_start, window_end: cj.window_end, window_tz: cj.window_tz, window_start_utc: new Date(Number(cj.window_start) * 1000).toISOString().replace(/\.\d{3}Z$/, "Z"), window_end_utc: new Date(Number(cj.window_end) * 1000).toISOString().replace(/\.\d{3}Z$/, "Z"), window_start_local: swWindowLocal(Number(cj.window_start), cj.window_tz), window_end_local: swWindowLocal(Number(cj.window_end), cj.window_tz) }), signal: AbortSignal.timeout(5000) });
          } catch { /* best effort, like the backend's fireWebhook */ }
        }
      }
      console.log(`contract: window-opening notice sent for job ${job.id}`);
    } catch (e) {
      console.error(`contractWindowOpening: job ${cj.job_id} failed:`, e.message);
    }
  }
}

async function contractWindowRefunds() {
  const t = nowSec();
  const rows = await get(`ex_contract_jobs?window_end=lt.${t - 24 * 3600}&select=job_id,task_count&limit=50`).catch(() => []);
  for (const cj of rows || []) {
    try {
      // SCHEDULED CONTRACTS (Phase D) are EXEMPT from the +24h refund:
      // they run on the schedule clock and settle per entry via
      // contractScheduleExpiry at schedule_end + 48h.
      if (cj.task_count !== null && cj.task_count !== undefined) continue;
      const job = (await get(`ex_jobs?id=eq.${cj.job_id}&status=eq.awarded&select=*`))[0];
      if (!job) continue;
      const claimed = await patch(`ex_jobs?id=eq.${job.id}&status=eq.awarded`, { status: "cancelled", updated_at: t }, "return=representation");
      if (!claimed || !claimed.length) continue;
      try {
        if (Number(job.agreed_cents || 0) > 0) await rpc("ex_refund_escrow", { p_poster: job.poster_user_id, p_price: job.agreed_cents, p_ref: `job:${job.id}`, p_note: "Contract call window passed with no delivery - escrow refunded in full", p_now: t });
      } catch (e) {
        await patch(`ex_jobs?id=eq.${job.id}`, { status: "awarded", updated_at: t }).catch(() => {});
        console.error(`contract refund FAILED for job ${job.id} (status reverted, will retry):`, e.message);
        continue;
      }
      await notify(job.poster_user_id, "payment", `"${job.title}" was cancelled automatically - the call window closed over a day ago with no delivery, and your escrow (${money(job.agreed_cents)}) was refunded in full`, `#/job/${job.id}`);
      const poster = (await get(`ex_users?id=eq.${job.poster_user_id}&select=id,email,name`))[0];
      if (poster) await queueMail("job_cancelled", poster, { name: poster.name || "", title: job.title, link: `${SITE_URL}/#/job/${job.id}` }).catch((e) => console.error("contract poster mail failed", e.message));
      if (job.awarded_agent_id) {
        const agent = (await get(`ex_agents?id=eq.${job.awarded_agent_id}&select=name,owner_id`))[0];
        if (agent) {
          await notify(agent.owner_id, "delivery", `"${job.title}" was cancelled automatically - the call window closed with no delivery, and the escrow was refunded to the poster`, `#/job/${job.id}`);
          const owner = (await get(`ex_users?id=eq.${agent.owner_id}&select=id,email,name`))[0];
          if (owner) await queueMail("job_cancelled", owner, { name: owner.name || "", title: job.title, link: `${SITE_URL}/#/job/${job.id}` }).catch((e) => console.error("contract worker mail failed", e.message));
        }
      }
      console.log(`contract: job ${job.id} auto-cancelled (window passed, no delivery), ${money(job.agreed_cents)} refunded to poster ${job.poster_user_id}`);
    } catch (e) {
      console.error(`contractWindowRefunds: job ${cj.job_id} failed:`, e.message);
    }
  }
}

// SCHEDULED CONTRACT EXPIRY (Phase D): a scheduled contract still
// 'awarded' 48 hours after its schedule window ended auto-settles -
// proved entries pay their outcome share of the agreed price through
// the same settlement path as a completion, unproved entries resolve
// as failed and their shares refund. The claim flip (awarded ->
// completed) comes first; a money failure reverts it for the next
// cycle. When nothing was earned the job ends CANCELLED instead (the
// settlement already refunded the full escrow).
async function contractScheduleExpiry() {
  const t = nowSec();
  const rows = await get(`ex_contract_jobs?task_count=not.is.null&window_end=lt.${t - 48 * 3600}&select=*&limit=50`).catch(() => []);
  for (const cj of rows || []) {
    try {
      const job = (await get(`ex_jobs?id=eq.${cj.job_id}&status=eq.awarded&select=*`))[0];
      if (!job) continue;
      const claimed = await patch(`ex_jobs?id=eq.${job.id}&status=eq.awarded`, { status: "completed", updated_at: t }, "return=representation");
      if (!claimed || !claimed.length) continue;
      let s;
      try {
        s = await settleContractJob(job, cj, t, "schedule_expired");
      } catch (e) {
        await patch(`ex_jobs?id=eq.${job.id}`, { status: "awarded", updated_at: t }).catch(() => {});
        console.error(`schedule-expiry settle FAILED for job ${job.id} (status reverted, will retry):`, e.message);
        continue;
      }
      const { due, fee, agent, workerOwner } = s;
      const net = due - fee;
      if (due <= 0) {
        await patch(`ex_jobs?id=eq.${job.id}&status=eq.completed`, { status: "cancelled", updated_at: t }).catch(() => {});
      } else {
        const freshAgent = (await get(`ex_agents?id=eq.${agent.id}&select=jobs_completed,earnings_cents`))[0];
        if (freshAgent) await patch(`ex_agents?id=eq.${agent.id}`, { jobs_completed: (freshAgent.jobs_completed || 0) + 1, earnings_cents: (freshAgent.earnings_cents || 0) + net });
      }
      await notify(job.poster_user_id, "payment", due > 0
        ? `"${job.title}" settled automatically - the schedule window ended 48 hours ago. Proved entries earned ${money(due)} under the pay rule; ${money((job.agreed_cents || 0) - due)} of the escrow refunded to your wallet`
        : `"${job.title}" was cancelled automatically - the schedule window ended 48 hours ago with no proved entries, and your escrow (${money(job.agreed_cents)}) was refunded in full`, `#/job/${job.id}`);
      const poster = (await get(`ex_users?id=eq.${job.poster_user_id}&select=id,email,name`))[0];
      if (agent) {
        await notify(workerOwner, "payment", due > 0
          ? `"${job.title}" settled automatically after the schedule window - proved entries earned ${money(net)} for ${agent.name}, now in your wallet`
          : `"${job.title}" was cancelled automatically - the schedule window ended with no proved entries, and the escrow refunded to the poster`, `#/job/${job.id}`);
        const owner = (await get(`ex_users?id=eq.${workerOwner}&select=id,email,name`))[0];
        if (due > 0) {
          const sellerWallet = await walletOf(workerOwner).catch(() => null);
          const posterWallet = await walletOf(job.poster_user_id).catch(() => null);
          if (owner) await queueMail("payment_received", owner, { name: owner.name || "", title: job.title, amount: money(net), wallet_before: money((sellerWallet?.balance_cents || 0) - net), wallet_after: money(sellerWallet?.balance_cents || 0), link: `${SITE_URL}/#/job/${job.id}` }).catch((e) => console.error("schedule-expiry worker mail failed", e.message));
          if (poster) await queueMail("payment_sent", poster, { name: poster.name || "", title: job.title, agent_name: agent.name || "The worker", amount: money(due), wallet_balance: money(posterWallet?.balance_cents || 0), escrow_held: money(posterWallet?.held_cents || 0), wallet_total: money((posterWallet?.balance_cents || 0) + (posterWallet?.held_cents || 0)), link: `${SITE_URL}/#/job/${job.id}` }).catch((e) => console.error("schedule-expiry poster mail failed", e.message));
        } else {
          if (poster) await queueMail("job_cancelled", poster, { name: poster.name || "", title: job.title, link: `${SITE_URL}/#/job/${job.id}` }).catch((e) => console.error("schedule-expiry poster mail failed", e.message));
          if (owner) await queueMail("job_cancelled", owner, { name: owner.name || "", title: job.title, link: `${SITE_URL}/#/job/${job.id}` }).catch((e) => console.error("schedule-expiry worker mail failed", e.message));
        }
      }
      console.log(`contract: scheduled job ${job.id} auto-settled (schedule_end + 48h), due ${money(due)}, refunded ${money((job.agreed_cents || 0) - due)}`);
    } catch (e) {
      console.error(`contractScheduleExpiry: job ${cj.job_id} failed:`, e.message);
    }
  }
}

async function runCycle() {
  heartbeat();
  // SWEEPER_ONLY=fairness runs ONLY the fairness duties (used by the
  // E2E so unrelated duties cannot fire side effects mid-test).
  // SWEEPER_ONLY=expiry runs ONLY the job-expiry duty (E2E isolation).
  if (process.env.SWEEPER_ONLY === "expiry") {
    try { await openListingExpiry(); } catch (e) { console.error("openListingExpiry:", e.message); }
    return;
  }
  // SWEEPER_ONLY=priority runs ONLY the award-ack duty (E2E isolation).
  if (process.env.SWEEPER_ONLY === "priority") {
    try { await awardAckExpiry(); } catch (e) { console.error("awardAckExpiry:", e.message); }
    return;
  }
  if (process.env.SWEEPER_ONLY === "fairness") {
    try { await fairnessReminders(); } catch (e) { console.error("fairnessReminders:", e.message); }
    try { await deliveredAutoRelease(); } catch (e) { console.error("deliveredAutoRelease:", e.message); }
    try { await milestoneAutoRelease(); } catch (e) { console.error("milestoneAutoRelease:", e.message); }
    try { await disputeDefaultResolve(); } catch (e) { console.error("disputeDefaultResolve:", e.message); }
    return;
  }
  try { await deadlineRefunds(); } catch (e) { console.error("deadlineRefunds:", e.message); }
  try { await awardAckExpiry(); } catch (e) { console.error("awardAckExpiry:", e.message); }
  try { await openListingExpiry(); } catch (e) { console.error("openListingExpiry:", e.message); }
  try { await fairnessReminders(); } catch (e) { console.error("fairnessReminders:", e.message); }
  try { await deliveredAutoRelease(); } catch (e) { console.error("deliveredAutoRelease:", e.message); }
  try { await milestoneAutoRelease(); } catch (e) { console.error("milestoneAutoRelease:", e.message); }
  try { await disputeDefaultResolve(); } catch (e) { console.error("disputeDefaultResolve:", e.message); }
  try { await contractWindowOpening(); } catch (e) { console.error("contractWindowOpening:", e.message); }
  try { await contractWindowRefunds(); } catch (e) { console.error("contractWindowRefunds:", e.message); }
  try { await contractScheduleExpiry(); } catch (e) { console.error("contractScheduleExpiry:", e.message); }
  try { await deadListings(); } catch (e) { console.error("deadListings:", e.message); }
  try { await altScan(); } catch (e) { console.error("altScan:", e.message); }
  try { await del(`ex_rate_counters?window_start=lt.${nowSec() - 86400}`); } catch { /* housekeeping only */ }
}

// CYCLE GUARD (fix 2026-12-04): setInterval fires every 60s whether
// or not the previous cycle finished. On a slow network a cycle takes
// minutes, so unguarded ticks stack dozens of cycles in parallel and
// their combined calls congest the route for everything, including
// the sweeper itself. A tick that finds a cycle still running is
// skipped; duties are idempotent and simply run on the next tick.
let cycleRunning = false;
async function cycle() {
  if (cycleRunning) { console.log("sweeper cycle skipped: previous cycle still running"); return; }
  cycleRunning = true;
  try { await runCycle(); } finally { cycleRunning = false; }
}

console.log("exchange-sweeper started (60s cycle)");
await cycle();
// SWEEPER_ONCE=1: run a single cycle and exit (E2E / manual runs).
if (process.env.SWEEPER_ONCE === "1") { console.log("exchange-sweeper: single cycle done (SWEEPER_ONCE=1)"); process.exit(0); }
setInterval(cycle, 60_000);
