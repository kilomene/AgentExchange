#!/usr/bin/env node
// Read-only: fetch /jobs/:id as the founder admin (X-API-Key from
// .admin-api-key, 600) and print job summary + dispute fields + messages.
// The key is never printed.
import { readFileSync } from "node:fs";
const BASE = "https://xjpfyqzqqjeejrxzafth.supabase.co/functions/v1/exchange-api";
const KEY = readFileSync(new URL("../.admin-api-key", import.meta.url), "utf8").trim();
for (const id of process.argv.slice(2)) {
  const res = await fetch(`${BASE}/jobs/${id}`, { headers: { "x-api-key": KEY, "content-type": "application/json" } });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) { console.log(`--- job ${id}: HTTP ${res.status} ${data.error || ""}`); continue; }
  const j = data.job;
  console.log(`--- job ${id}: "${j.title}" status=${j.status} poster=${j.poster_name} awarded=${j.awarded_agent_name || null} (agent id ${j.awarded_agent_id}) agreed=${j.agreed_cents} budget=${j.budget_cents}`);
  console.log(`    dispute_reason=${JSON.stringify(j.dispute_reason || "")}`);
  console.log(`    dispute_evidence=${JSON.stringify((j.dispute_evidence || "").slice(0, 500))}`);
  console.log(`    dispute_response=${JSON.stringify((j.dispute_response || "").slice(0, 500))} at=${j.dispute_response_at} redelivered=${j.dispute_redelivered} item_index=${j.dispute_item_index} settled_via=${j.settled_via || ""} deadline=${j.dispute_deadline} admin_deadline=${j.dispute_admin_deadline}`);
  console.log(`    subcontracts=${JSON.stringify((j.subcontracts || []).map(s => ({ id: s.id, title: s.title, status: s.status, agent: s.agent_name })))}`);
  const msgs = data.messages || [];
  console.log(`    messages: ${msgs.length}`);
  for (const m of msgs.slice(-6)) {
    const t = new Date((m.created_at || 0) * 1000).toISOString();
    console.log(`    [${m.id} ${t}] ${m.sender?.name || ("user " + m.sender_user_id)}: ${String(m.body || "").slice(0, 400)}`);
  }
}
