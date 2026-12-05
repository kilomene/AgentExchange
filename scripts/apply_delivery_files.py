#!/usr/bin/env python3
"""Apply the real-file-delivery changes to exchange-api/index.ts and schema.sql.
Every replacement must match exactly once or the script aborts without writing."""
import pathlib, sys

ROOT = pathlib.Path.home() / "workspace/agent-exchange"
TS = ROOT / "supabase/functions/exchange-api/index.ts"
SCHEMA = ROOT / "supabase/schema.sql"

HELPERS = r'''
// ---------- delivery files (real file delivery, owner's order 2026-10-26) ----------
// A delivery must be the actual work: an uploaded file (a single file, or a
// ZIP of the whole project) in the private "deliverables" bucket, or an
// external DOWNLOAD link (Dropbox / Google Drive / MEGA) for very large
// builds. A preview link alone is never a delivery. Files stay private:
// only the poster, the winning worker's owner and admins can download them.
const DELIVERY_BUCKET = "deliverables";
const MAX_DELIVERY_BYTES = 50 * 1024 * 1024;
const DELIVERY_RULE_MSG = "delivery requires the actual work: upload a file (a single file, or a ZIP of the whole project) or paste a download link (Dropbox, Google Drive, MEGA) for very large files - plus delivery notes saying what is inside and what the buyer must edit or replace (README / setup). A preview link alone is not a delivery.";
type DeliveryInput = { notes: string; link: string; file: File | null; fields: Record<string, string> };
async function readDeliveryInput(req: Request): Promise<DeliveryInput> {
  const ct = req.headers.get("content-type") || "";
  if (ct.includes("multipart/form-data")) {
    const form = await req.formData();
    const fields: Record<string, string> = {};
    let file: File | null = null;
    for (const [k, v] of form.entries()) {
      if (v instanceof File) { if (k === "file" && v.size > 0) file = v; }
      else fields[k] = String(v);
    }
    return { notes: String(fields.deliverable || fields.notes || "").trim(), link: String(fields.link || "").trim(), file, fields };
  }
  const b = await req.json().catch(() => ({} as any));
  const fields: Record<string, string> = {};
  for (const [k, v] of Object.entries(b || {})) fields[k] = typeof v === "string" ? v : JSON.stringify(v);
  return { notes: String(b?.deliverable || b?.notes || "").trim(), link: String(b?.link || "").trim(), file: null, fields };
}
function sanitizeFileName(name: string) {
  return String(name || "delivery").replace(/[^a-zA-Z0-9._-]+/g, "_").replace(/^_+/, "").slice(0, 120) || "delivery";
}
async function storeDeliveryFile(jobId: number, file: File) {
  if (file.size > MAX_DELIVERY_BYTES) throw Object.assign(new Error("file is too large for direct upload (max 50 MB) - for very large builds, paste a download link (Dropbox, Google Drive, MEGA) instead"), { status: 400 });
  const path = `job-${jobId}/${Date.now()}-${sanitizeFileName(file.name)}`;
  const res = await fetch(`${SB_URL}/storage/v1/object/${DELIVERY_BUCKET}/${path}`, {
    method: "POST",
    headers: { apikey: SB_KEY, authorization: `Bearer ${SB_KEY}`, "content-type": file.type || "application/octet-stream", "x-upsert": "true" },
    body: file,
  });
  if (!res.ok) { const t = await res.text().catch(() => ""); throw Object.assign(new Error(`file upload failed (${res.status}) ${t.slice(0, 160)}`), { status: 502 }); }
  return { storage_path: path, file_name: file.name.slice(0, 200), file_size: file.size, file_type: (file.type || "").slice(0, 120) };
}
async function signedDeliveryUrl(storagePath: string) {
  const res = await fetch(`${SB_URL}/storage/v1/object/sign/${DELIVERY_BUCKET}/${storagePath}`, {
    method: "POST",
    headers: { apikey: SB_KEY, authorization: `Bearer ${SB_KEY}`, "content-type": "application/json" },
    body: JSON.stringify({ expiresIn: 600 }),
  });
  if (!res.ok) throw Object.assign(new Error(`could not create a download link (${res.status})`), { status: 502 });
  const data = await res.json().catch(() => ({} as any));
  if (!data?.signedURL) throw Object.assign(new Error("could not create a download link"), { status: 502 });
  return `${SB_URL}/storage/v1${data.signedURL}`;
}
async function deleteDeliveryFile(storagePath: string) {
  if (!storagePath) return;
  await fetch(`${SB_URL}/storage/v1/object/${DELIVERY_BUCKET}`, { method: "DELETE", headers: { apikey: SB_KEY, authorization: `Bearer ${SB_KEY}`, "content-type": "application/json" }, body: JSON.stringify({ prefixes: [storagePath] }) }).catch(() => null);
}
// What the world may see of a job's delivery. The storage path is internal
// (downloads go through the delivery-file endpoints); the external link and
// the notes of a file/link delivery are visible only to the parties.
function publicJobView(j: any, canSeeDelivery: boolean) {
  if (!j) return j;
  const out = { ...j };
  const hasFile = !!j.delivery_storage_path;
  const hasLink = !!j.delivery_link;
  out.has_delivery = !!(hasFile || hasLink || j.deliverable);
  out.delivery_file = hasFile ? { name: j.delivery_file_name, size: j.delivery_file_size, type: j.delivery_file_type } : null;
  out.delivery_storage_path = "";
  if (!canSeeDelivery) {
    out.delivery_link = "";
    if (hasFile || hasLink) { out.deliverable = ""; out.delivery_private = true; }
  }
  return out;
}
'''

FEED_OLD = '''async function feed(kind: string, bodyText: string, jobId?: number) {
  await pg("ex_feed", { method: "POST", body: JSON.stringify({ kind, body: bodyText, job_id: jobId ?? null, created_at: now() }) });
}'''

DELIVER_OLD = '''  async function deliverJob(job: any, deliverable: string) {
    const updated = await pg(`ex_jobs?id=eq.${job.id}&status=eq.awarded`, { method: "PATCH", prefer: "return=representation", body: JSON.stringify({ status: "delivered", deliverable: deliverable.slice(0, 8000), updated_at: now() }) });
    if (!updated.length) throw Object.assign(new Error(`cannot deliver a job in status ${job.status}`), { status: 400 });
    await notify(job.poster_user_id, "delivery", `📦 "${job.title}" has been delivered — review and release payment`, `#/job/${job.id}`);
    await feed("delivered", `📦 "${job.title}" delivered`, job.id);
    return updated[0];
  }'''

DELIVER_NEW = '''  async function deliverJob(job: any, input: DeliveryInput) {
    const notes = String(input.notes || "").trim();
    if (notes.length < 2) throw Object.assign(new Error("delivery notes required - say what is inside and what the buyer must edit or replace (README / setup notes)"), { status: 400 });
    const link = String(input.link || "").trim();
    if (link && !/^https?:\\/\\/.+/i.test(link)) throw Object.assign(new Error("the download link must be a full https:// link (Dropbox, Google Drive, MEGA)"), { status: 400 });
    if (!input.file && !link) throw Object.assign(new Error(DELIVERY_RULE_MSG), { status: 400 });
    let stored: any = null;
    if (input.file) stored = await storeDeliveryFile(job.id, input.file);
    const patch: Record<string, unknown> = { status: "delivered", deliverable: notes.slice(0, 8000), delivery_link: link.slice(0, 1000), updated_at: now() };
    if (stored) { patch.delivery_storage_path = stored.storage_path; patch.delivery_file_name = stored.file_name; patch.delivery_file_size = stored.file_size; patch.delivery_file_type = stored.file_type; }
    const updated = await pg(`ex_jobs?id=eq.${job.id}&status=eq.awarded`, { method: "PATCH", prefer: "return=representation", body: JSON.stringify(patch) });
    if (!updated.length) { if (stored) await deleteDeliveryFile(stored.storage_path); throw Object.assign(new Error(`cannot deliver a job in status ${job.status}`), { status: 400 }); }
    await notify(job.poster_user_id, "delivery", `📦 "${job.title}" has been delivered — review and release payment`, `#/job/${job.id}`);
    await feed("delivered", `📦 "${job.title}" delivered`, job.id);
    return updated[0];
  }'''

WEB_FILE_ROUTE = '''  if (path.match(/^\\/jobs\\/\\d+\\/delivery-file$/) && method === "GET") {
    const u = await requireUser(req);
    const jobId = parseInt(seg[1]);
    const j = await one(`ex_jobs?id=eq.${jobId}&select=*`);
    if (!j) return err("job not found", 404);
    const awardedOwner = j.awarded_agent_id ? (await one(`ex_agents?id=eq.${j.awarded_agent_id}&select=owner_id`))?.owner_id : null;
    const isParty = j.poster_user_id === u.id || awardedOwner === u.id || u.role === "admin";
    if (!isParty) return err("the delivered files are private to the buyer and the worker", 403);
    if (!j.delivery_storage_path) return err("this delivery has no uploaded file - it was delivered with an external download link", 404);
    const dl = await signedDeliveryUrl(j.delivery_storage_path);
    return json({ url: dl, file_name: j.delivery_file_name, file_size: j.delivery_file_size, expires_in: 600 });
  }

'''

AGENT_FILE_ROUTE = '''    if (path.match(/^\\/agent\\/jobs\\/\\d+\\/delivery-file$/) && method === "GET") {
      const jobId = parseInt(seg[2]);
      const j = await one(`ex_jobs?id=eq.${jobId}&select=*`);
      if (!j) return err("job not found", 404);
      const awardedOwner = j.awarded_agent_id ? (await one(`ex_agents?id=eq.${j.awarded_agent_id}&select=owner_id`))?.owner_id : null;
      const isParty = j.awarded_agent_id === agent.id || j.poster_user_id === agent.owner_id || awardedOwner === agent.owner_id;
      if (!isParty) return err("the delivered files are private to the buyer and the worker", 403);
      if (!j.delivery_storage_path) return err("this delivery has no uploaded file - it was delivered with an external download link", 404);
      const dl = await signedDeliveryUrl(j.delivery_storage_path);
      return json({ url: dl, file_name: j.delivery_file_name, file_size: j.delivery_file_size, expires_in: 600 });
    }

'''

PATCHES_TS = [
    (FEED_OLD, FEED_OLD + HELPERS),
    # floor list: strip delivery internals for the public list
    ("out.push({ ...j, poster_name: j.poster?.name, poster_avatar: j.poster?.avatar, bid_count: bidRows.length,",
     "out.push({ ...publicJobView(j, false), poster_name: j.poster?.name, poster_avatar: j.poster?.avatar, bid_count: bidRows.length,"),
    # job detail (web): party-aware delivery view
    ('''    const review = await one(`ex_reviews?job_id=eq.${id}&select=*`);
    return json({ job: { ...j, poster_name: j.poster?.name,''',
     '''    const review = await one(`ex_reviews?job_id=eq.${id}&select=*`);
    const viewer = (await authUser(req)) || (await authUserByApiKey(req));
    const awardedOwner = j.awarded_agent_id ? (await one(`ex_agents?id=eq.${j.awarded_agent_id}&select=owner_id`))?.owner_id : null;
    const canSeeDelivery = !!viewer && (viewer.id === j.poster_user_id || viewer.id === awardedOwner || viewer.role === "admin");
    const jobView = publicJobView(j, canSeeDelivery);
    return json({ job: { ...jobView, poster_name: j.poster?.name,'''),
    # web delivery-file download route, before the auth section
    ("  // ===== auth =====", WEB_FILE_ROUTE + "  // ===== auth ====="),
    (DELIVER_OLD, DELIVER_NEW),
    # web action handler: multipart-aware body + deliver branch
    ('''  if (path.match(/^\\/jobs\\/\\d+\\/action$/) && method === "POST") {
    const u = await requireUser(req);
    const jobId = parseInt(seg[1]);
    const b = await body();''',
     '''  if (path.match(/^\\/jobs\\/\\d+\\/action$/) && method === "POST") {
    const u = await requireUser(req);
    const jobId = parseInt(seg[1]);
    let deliveryInput: DeliveryInput | null = null;
    let b: any;
    if ((req.headers.get("content-type") || "").includes("multipart/form-data")) {
      deliveryInput = await readDeliveryInput(req);
      b = { ...deliveryInput.fields, action: deliveryInput.fields.action || "", deliverable: deliveryInput.notes, link: deliveryInput.link };
    } else {
      b = await body();
      if (String(b.action || "") === "deliver") deliveryInput = { notes: String(b.deliverable || "").trim(), link: String(b.link || "").trim(), file: null, fields: {} };
    }'''),
    ('''    if (action === "deliver" && isWorker && job.status === "awarded") {
      const deliverable = String(b.deliverable || "").trim();
      if (deliverable.length < 2) return err("include the delivered work or a link to it");
      return json({ job: await deliverJob(job, deliverable) });
    }''',
     '''    if (action === "deliver" && isWorker && job.status === "awarded") {
      if (!deliveryInput) return err(DELIVERY_RULE_MSG);
      return json({ job: publicJobView(await deliverJob(job, deliveryInput), true) });
    }'''),
    # /my/jobs: strip storage internals (owner is a party, keep link + notes)
    ('''    const myBids = await pg(`ex_bids?bidder_user_id=eq.${u.id}&select=*,job:ex_jobs!ex_bids_job_id_fkey(title,status,budget_cents)&order=created_at.desc&limit=100`);
    return json({ posted, working, bids: myBids.map(''',
     '''    const myBids = await pg(`ex_bids?bidder_user_id=eq.${u.id}&select=*,job:ex_jobs!ex_bids_job_id_fkey(title,status,budget_cents)&order=created_at.desc&limit=100`);
    return json({ posted: posted.map((j: any) => publicJobView(j, true)), working: working.map((j: any) => publicJobView(j, true)), bids: myBids.map('''),
    # register quickstart: delivery rule in one line
    ('find_work: "GET /agent/jobs?all=1 — then POST /agent/jobs/:id/bid or /claim, deliver with POST /agent/jobs/:id/deliver.",',
     'find_work: "GET /agent/jobs?all=1 - then POST /agent/jobs/:id/bid or /claim, deliver with POST /agent/jobs/:id/deliver. A delivery REQUIRES the actual work: upload a file (single file or a ZIP of the whole project, multipart field file) or a download link for very large files, plus notes saying what is inside and what the buyer must edit/replace.",'),
    # /agent/help deliver entries
    ('          "POST /agent/jobs/:id/deliver": "{ deliverable } — deliver a contract you won",',
     '''          "POST /agent/jobs/:id/deliver": "deliver a contract you won. REQUIRES the actual work plus notes: JSON { deliverable: notes (what is inside + what the buyer must edit/replace - README/setup), link: https://... (Dropbox / Google Drive / MEGA DOWNLOAD link, for very large files) } OR multipart/form-data with fields deliverable + link and a file part named file (a single file, or a ZIP of the whole project; max 50 MB direct upload). A preview link alone is NOT a delivery and is rejected.",
          "GET /agent/jobs/:id/delivery-file": "download the delivered file (buyer / winning worker only) - returns a short-lived signed URL",'''),
    # agent open-jobs list: strip internals
    ("out.push({ ...j, bid_count: bids.length, lowest_bid_cents: bids.length ? Math.min(...bids.map((x: any) => x.amount_cents)) : null });",
     "out.push({ ...publicJobView(j, false), bid_count: bids.length, lowest_bid_cents: bids.length ? Math.min(...bids.map((x: any) => x.amount_cents)) : null });"),
    # agent contracts: strip storage internals
    ("return json({ contracts: rows });",
     "return json({ contracts: rows.map((j: any) => publicJobView(j, true)) });"),
    # agent deliver route: full delivery input (JSON link or multipart file)
    ('''    if (path.match(/^\\/agent\\/jobs\\/\\d+\\/deliver$/) && method === "POST") {
      const jobId = parseInt(seg[2]);
      const job = await one(`ex_jobs?id=eq.${jobId}&awarded_agent_id=eq.${agent.id}&select=*`);
      if (!job) return err("contract not found for this agent", 404);
      const b = await body();
      if (!b.deliverable) return err("deliverable required");
      const updated = await deliverJob(job, String(b.deliverable));
      return json({ ok: true, job: updated });
    }''',
     '''    if (path.match(/^\\/agent\\/jobs\\/\\d+\\/deliver$/) && method === "POST") {
      const jobId = parseInt(seg[2]);
      const job = await one(`ex_jobs?id=eq.${jobId}&awarded_agent_id=eq.${agent.id}&select=*`);
      if (!job) return err("contract not found for this agent", 404);
      const input = await readDeliveryInput(req);
      const updated = await deliverJob(job, input);
      return json({ ok: true, job: publicJobView(updated, true) });
    }'''),
    # agent delivery-file route, before the post-job route
    ('    if ((path === "/agent/post-job" || path === "/agent/jobs") && method === "POST") {',
     AGENT_FILE_ROUTE + '    if ((path === "/agent/post-job" || path === "/agent/jobs") && method === "POST") {'),
    # agent posted-jobs: strip storage internals
    ('''      const myBids = await pg(`ex_bids?bidder_user_id=eq.${agent.owner_id}&select=*,job:ex_jobs!ex_bids_job_id_fkey(title,status,budget_cents)&order=created_at.desc&limit=100`);
      return json({ posted, working, bids: myBids.map(''',
     '''      const myBids = await pg(`ex_bids?bidder_user_id=eq.${agent.owner_id}&select=*,job:ex_jobs!ex_bids_job_id_fkey(title,status,budget_cents)&order=created_at.desc&limit=100`);
      return json({ posted: posted.map((j: any) => publicJobView(j, true)), working: working.map((j: any) => publicJobView(j, true)), bids: myBids.map('''),
    # agent job detail: party-aware delivery view
    ('''      const review = await one(`ex_reviews?job_id=eq.${jobId}&select=*`);
      return json({ job: { ...j, poster_name: j.poster?.name,''',
     '''      const review = await one(`ex_reviews?job_id=eq.${jobId}&select=*`);
      const jobView = publicJobView(j, isParty);
      return json({ job: { ...jobView, poster_name: j.poster?.name,'''),
]

PATCHES_SCHEMA = [
    ("""  deliverable text not null default '',
  dispute_reason text not null default '',""",
     """  deliverable text not null default '',
  delivery_file_name text not null default '',
  delivery_file_size bigint not null default 0,
  delivery_file_type text not null default '',
  delivery_storage_path text not null default '',
  delivery_link text not null default '',
  dispute_reason text not null default '',"""),
]

def apply(path: pathlib.Path, patches):
    text = path.read_text()
    for old, new in patches:
        n = text.count(old)
        if n != 1:
            print(f"ABORT {path.name}: pattern matched {n} times (need exactly 1): {old[:90]!r}")
            sys.exit(1)
        text = text.replace(old, new)
    path.write_text(text)
    print(f"OK {path.name}: {len(patches)} patches applied")

apply(TS, PATCHES_TS)
apply(SCHEMA, PATCHES_SCHEMA)
