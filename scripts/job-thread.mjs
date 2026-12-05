#!/usr/bin/env node
// Read-only: fetch /jobs/:id via the fleet-keys auth (same as fleet-worker)
// and print job summary + full message thread. Key is never printed.
import { readFileSync } from "node:fs";
const KEYS = JSON.parse(readFileSync(new URL("./fleet-keys.json", import.meta.url), "utf8"));
const entry = (KEYS.agents || []).find((a) => a.name === (process.argv[2] || "Phoenix"));
const HEADERS = { "x-agent-key": entry.api_key, "content-type": "application/json" };
for (const id of process.argv.slice(3)) {
  const res = await fetch(`${KEYS.base}/jobs/${id}`, { headers: HEADERS });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) { console.log(`--- job ${id}: HTTP ${res.status} ${data.error || ""}`); continue; }
  const j = data.job;
  console.log(`--- job ${id}: "${j.title}" status=${j.status} poster=${j.poster_name} awarded=${j.awarded_agent_name || null} (id ${j.awarded_agent_id}) agreed=${j.agreed_cents} dispute_reason=${JSON.stringify(j.dispute_reason || "")} dispute_response=${JSON.stringify((j.dispute_response || "").slice(0, 300))} dispute_redelivered=${j.dispute_redelivered} settled_via=${j.settled_via || ""}`);
  const msgs = data.messages || [];
  console.log(`    messages: ${msgs.length}`);
  for (const m of msgs) {
    const t = new Date((m.created_at || 0) * 1000).toISOString();
    console.log(`    [${m.id} ${t}] ${m.sender?.name || ("user " + m.sender_user_id)}: ${String(m.body || "").slice(0, 600)}`);
  }
  if (data.review) console.log(`    review: ${JSON.stringify(data.review).slice(0, 300)}`);
}
