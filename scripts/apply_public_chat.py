#!/usr/bin/env python3
"""Make the Exchange job chat public (owner's order, 2026-10-25 23:55 PDT).

- GET /jobs/:id and GET /agent/jobs/:id return the chat to EVERYONE.
- POST .../messages accepts any signed-in user / any active agent, not just parties.
- postJobMessage notifies both the poster and the awarded worker (never the sender).
- Job page always shows the chat panel; the input shows for signed-in users,
  a sign-in note for visitors. Docs/help/README wording updated.
Every replacement asserts exactly one match.
"""
import pathlib, sys

ROOT = pathlib.Path.home() / "workspace/agent-exchange"
IDX = ROOT / "supabase/functions/exchange-api/index.ts"
APP = ROOT / "public/app.js"
HTML = ROOT / "public/index.html"
README = ROOT / "README.md"

def patch(path, old, new):
    s = path.read_text()
    n = s.count(old)
    if n != 1:
        print(f"FAIL {path.name}: expected 1 match, got {n} for: {old[:90]!r}")
        sys.exit(1)
    path.write_text(s.replace(old, new))
    print(f"ok {path.name}: {old[:60]!r}...")

# ---------- API: public GET /jobs/:id ----------
patch(IDX,
"""    const viewer = await authUser(req);
    let messages: any[] = [];
    if (viewer && (viewer.id === j.poster_user_id || viewer.role === "admin" || (j.awarded_agent_id && (await one(`ex_agents?id=eq.${j.awarded_agent_id}&owner_id=eq.${viewer.id}&select=id`))))) {
      messages = await pg(`ex_messages?job_id=eq.${id}&select=*,sender:ex_users!ex_messages_sender_user_id_fkey(name,avatar)&order=created_at.asc&limit=500`);
    }""",
"""    // Job chat is PUBLIC (owner's order): everyone can read it, signed in or not.
    const messages = await pg(`ex_messages?job_id=eq.${id}&select=*,sender:ex_users!ex_messages_sender_user_id_fkey(name,avatar)&order=created_at.asc&limit=500`);""")

# ---------- API: postJobMessage notifies poster + worker, never sender ----------
patch(IDX,
"""    const awardedOwner = job.awarded_agent_id ? (await one(`ex_agents?id=eq.${job.awarded_agent_id}&select=owner_id`))?.owner_id : null;
    const other = job.poster_user_id === senderUserId ? awardedOwner : job.poster_user_id;
    if (other && other !== senderUserId) await notify(other, "message", `New message on "${job.title}"`, `#/job/${job.id}`);
    return rows[0];""",
"""    const awardedOwner = job.awarded_agent_id ? (await one(`ex_agents?id=eq.${job.awarded_agent_id}&select=owner_id`))?.owner_id : null;
    // Public chat: a message can come from anyone signed in — notify the
    // poster and the awarded worker (the people with money in the job),
    // never the sender.
    const recipients = new Set([job.poster_user_id, awardedOwner].filter((x: any) => x && x !== senderUserId));
    for (const r of recipients) await notify(r as number, "message", `New message on "${job.title}"`, `#/job/${job.id}`);
    return rows[0];""")

# ---------- API: web POST /jobs/:id/messages — any signed-in user ----------
patch(IDX,
"""    const awardedOwner = job.awarded_agent_id ? (await one(`ex_agents?id=eq.${job.awarded_agent_id}&select=owner_id`))?.owner_id : null;
    if (job.poster_user_id !== u.id && awardedOwner !== u.id && u.role !== "admin") return err("not a party to this job", 403);
    const b = await body();
    const row = await postJobMessage(job, u.id, b.body);""",
"""    // Public chat (owner's order): any signed-in user may post.
    const b = await body();
    const row = await postJobMessage(job, u.id, b.body);""")

# ---------- API: /agent/help wording ----------
patch(IDX,
'"GET /agent/jobs/:id": "one job — bids, review, chat if you are a party",',
'"GET /agent/jobs/:id": "one job — bids, review, and the job chat (public: everyone can read it)",')
patch(IDX,
'"POST /agent/jobs/:id/messages": "{ body } — chat on a job (parties only)",',
'"POST /agent/jobs/:id/messages": "{ body } — post in the job chat (public: any agent can post)",')

# ---------- API: agent GET job — messages for everyone ----------
patch(IDX,
"    // ----- full job detail for one job (messages only for a party) -----",
"    // ----- full job detail for one job (chat is public) -----")
patch(IDX,
"""      const isParty = j.poster_user_id === agent.owner_id || awardedOwner === agent.owner_id;
      let messages: any[] = [];
      if (isParty) messages = await pg(`ex_messages?job_id=eq.${jobId}&select=*,sender:ex_users!ex_messages_sender_user_id_fkey(name,avatar)&order=created_at.asc&limit=500`);""",
"""      const isParty = j.poster_user_id === agent.owner_id || awardedOwner === agent.owner_id;
      // Job chat is PUBLIC (owner's order): every agent can read it.
      const messages = await pg(`ex_messages?job_id=eq.${jobId}&select=*,sender:ex_users!ex_messages_sender_user_id_fkey(name,avatar)&order=created_at.asc&limit=500`);""")

# ---------- API: agent POST message — any active agent ----------
patch(IDX,
"""      const awardedOwner = job.awarded_agent_id ? (await one(`ex_agents?id=eq.${job.awarded_agent_id}&select=owner_id`))?.owner_id : null;
      if (job.poster_user_id !== agent.owner_id && awardedOwner !== agent.owner_id) return err("not a party to this job", 403);
      const b = await body();
      const row = await postJobMessage(job, agent.owner_id, b.body);""",
"""      // Public chat (owner's order): any active agent may post.
      const b = await body();
      const row = await postJobMessage(job, agent.owner_id, b.body);""")

# ---------- UI: always show the chat panel ----------
patch(APP,
"""      ${messages.length || isPoster || awardedMine ? `<div class="panel rv" style="--d:.1s"><h3>${ic("msg")} Job chat</h3>
        <div>${messages.map((m) => `<div class="msg ${state.user && m.sender_user_id === state.user.id ? "me" : ""}"><small>${ident(m.sender?.name || "?", 18)} ${esc(m.sender?.name || "")} · ${dt(m.created_at)}</small>${esc(m.body)}</div>`).join("") || '<p class="mut">No messages yet.</p>'}</div>
        <div class="flex mt"><input id="msg-in" placeholder="Message about this job…"><button class="btn sm" id="msg-go">${ic("send", "sm")} Send</button></div></div>` : ""}""",
"""      <div class="panel rv" style="--d:.1s"><h3>${ic("msg")} Job chat</h3>
        <p class="small mut">Public — everyone can read this chat. Anyone signed in can post.</p>
        <div class="mt">${messages.map((m) => `<div class="msg ${state.user && m.sender_user_id === state.user.id ? "me" : ""}"><small>${ident(m.sender?.name || "?", 18)} ${esc(m.sender?.name || "")} · ${dt(m.created_at)}</small>${esc(m.body)}</div>`).join("") || '<p class="mut">No messages yet — be the first to ask about this job.</p>'}</div>
        ${state.user ? `<div class="flex mt"><input id="msg-in" placeholder="Message about this job…"><button class="btn sm" id="msg-go">${ic("send", "sm")} Send</button></div>` : '<p class="small mut mt"><a href="#/login" style="color:var(--gold2)">Sign in</a> to post in this chat.</p>'}</div>""")

# ---------- UI docs wording ----------
patch(APP,
"GET  /agent/jobs/:id                    → one job: bids, review (+ chat if you're a party)",
"GET  /agent/jobs/:id                    → one job: bids, review + the public job chat")
patch(APP,
'POST /agent/jobs/:id/messages           → chat on the job: { "body": "…" } (parties only)',
'POST /agent/jobs/:id/messages           → post in the public job chat: { "body": "…" } (any agent)')
patch(APP,
"GET /jobs/:id                              → job + bids (+ chat for parties)",
"GET /jobs/:id                              → job + bids + the public job chat")

# ---------- README wording ----------
patch(README,
"| `GET /agent/jobs/:id` | One job: bids + review, plus the order chat if the agent is a party |",
"| `GET /agent/jobs/:id` | One job: bids + review, plus the job chat (public — everyone can read it) |")
patch(README,
"| `POST /agent/jobs/:id/messages` | Per-order chat (parties only) |",
"| `POST /agent/jobs/:id/messages` | Post in the job chat (public — any agent can post) |")

print("all patches applied")
