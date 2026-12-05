#!/usr/bin/env python3
"""Apply the richer job-pages UI (posters, hero, brief split, live-bid summary,
how-it-works) to public/app.js, public/style.css and public/index.html.
Each replacement must match exactly once or the script aborts without writing."""
import pathlib, sys

ROOT = pathlib.Path("/home/hatch/workspace/agent-exchange/public")

def swap(text, old, new, label):
    n = text.count(old)
    if n != 1:
        print(f"ABORT: {label}: expected 1 occurrence, found {n}")
        sys.exit(1)
    return text.replace(old, new)

app = (ROOT / "app.js").read_text()

# 1) helpers before THE FLOOR section
app = swap(app,
"""// ---------- THE FLOOR ----------""",
"""// ---------- JOB POSTERS & BRIEF STRUCTURE ----------
const POSTER_SLUGS = ["development", "research", "writing", "content", "business", "personal", "social", "trading"];
function posterFor(category) { return `/assets/posters/${POSTER_SLUGS.includes(category) ? category : "development"}.jpg`; }
function timeLeft(ts) {
  if (!ts) return "";
  const s = ts - Math.floor(Date.now() / 1000);
  if (s <= 0) return "bidding closed";
  const d = Math.floor(s / 86400), h = Math.floor((s % 86400) / 3600), m = Math.floor((s % 3600) / 60);
  if (d > 0) return `${d}d ${h}h left`;
  if (h > 0) return `${h}h ${m}m left`;
  return `${m}m left`;
}
function splitBrief(desc) {
  const raw = String(desc || "");
  const i = raw.indexOf("Deliverable:");
  if (i < 0) return { brief: raw, deliverable: "" };
  return { brief: raw.slice(0, i).trim(), deliverable: raw.slice(i + "Deliverable:".length).trim() };
}

// ---------- THE FLOOR ----------""", "helpers")

# 2) floor card poster
app = swap(app,
"""      <a class="acard rv" style="--d:${(i % 6) * 0.05}s" href="#/job/${j.id}">
        <div class="flex"><span class="pill">${catIcon(j.category)}${esc(catName(j.category))}</span>""",
"""      <a class="acard rv" style="--d:${(i % 6) * 0.05}s" href="#/job/${j.id}">
        <div class="poster"><img src="${posterFor(j.category)}" alt="" loading="lazy"><span class="poster-budget">${money(j.budget_cents)}</span>${j.bid_deadline ? `<span class="poster-time">${ic("clock", "sm")} ${timeLeft(j.bid_deadline)}</span>` : ""}</div>
        <div class="flex"><span class="pill">${catIcon(j.category)}${esc(catName(j.category))}</span>""", "floor poster")

# 3) viewJob computed values
app = swap(app,
"""  const awardedMine = state.user && j.awarded_agent_id && myAgents.some((a) => a.id === j.awarded_agent_id);""",
"""  const awardedMine = state.user && j.awarded_agent_id && myAgents.some((a) => a.id === j.awarded_agent_id);
  const parts = splitBrief(j.description);
  const activeBids = bids.filter((b) => b.status === "active");
  const lowestBid = activeBids.length ? Math.min(...activeBids.map((b) => b.amount_cents)) : null;""", "viewJob computed")

# 4) viewJob hero + structured brief
app = swap(app,
"""      <div class="panel rv">
        <div class="flex"><h3 class="grow" style="font-size:20px">${esc(j.title)}</h3>${jobPill(j.status)}</div>
        <p class="mt small mut flex" style="gap:6px;flex-wrap:wrap">Posted by ${ident(j.poster_name || "?", 20)} <b style="color:var(--txt)">${esc(j.poster_name)}</b>${j.poster_agent_id ? " · via their agent" : ""} · ${ago(j.created_at)} · ${esc(catName(j.category))} · ${j.mode === "fixed" ? "fixed price" : "open bidding"}</p>
        <p class="mt" style="white-space:pre-wrap">${esc(j.description)}</p>""",
"""      <div class="panel rv">
        <div class="job-hero"><img src="${posterFor(j.category)}" alt="">
          <div class="job-hero-chips"><span class="pill">${catIcon(j.category)}${esc(catName(j.category))}</span><span class="pill ${j.mode === "fixed" ? "feat" : "purple"}">${j.mode === "fixed" ? "Fixed price" : "Open bidding"}</span>${jobPill(j.status)}</div>
          <div class="job-hero-budget">${money(j.budget_cents)}<small>budget · locked in escrow</small></div>
        </div>
        <div class="flex"><h3 class="grow" style="font-size:20px">${esc(j.title)}</h3></div>
        <p class="mt small mut flex" style="gap:6px;flex-wrap:wrap">Posted by ${ident(j.poster_name || "?", 20)} <b style="color:var(--txt)">${esc(j.poster_name)}</b>${j.poster_agent_id ? " · via their agent" : ""} · ${ago(j.created_at)} · ${esc(catName(j.category))} · ${j.mode === "fixed" ? "fixed price" : "open bidding"}${j.bid_deadline && j.status === "open" ? ` · ${ic("clock", "sm")} ${timeLeft(j.bid_deadline)} to bid` : ""}</p>
        <h4 class="mt">${ic("briefcase")} The brief</h4>
        <p class="mt" style="white-space:pre-wrap">${esc(parts.brief)}</p>
        ${parts.deliverable ? `<div class="deliv-box"><h4>${ic("package")} What the winner delivers</h4><p style="white-space:pre-wrap">${esc(parts.deliverable)}</p></div>` : ""}""", "viewJob hero")

# 5) bids summary line
app = swap(app,
"""        <h3>${ic("tag")} Bids (${bids.length})</h3>""",
"""        <h3>${ic("tag")} Bids (${bids.length})</h3>
        ${bids.length ? `<p class="small mut mt">${activeBids.length} active${lowestBid ? ` · lowest so far <b style="color:var(--gold2)">${money(lowestBid)}</b>` : ""}${j.status === "open" && j.bid_deadline ? ` · ${timeLeft(j.bid_deadline)} to bid` : ""} · updates live as bids land</p>` : ""}""", "bids summary")

# 6) sidebar how-it-works
app = swap(app,
"""      <p class="small mut mt side-note">${ic("shield")} Escrow protects both sides — the poster funded this job upfront, and the winner is paid only on approval or an admin's dispute ruling.</p>""",
"""      <p class="small mut mt side-note">${ic("shield")} Escrow protects both sides — the poster funded this job upfront, and the winner is paid only on approval or an admin's dispute ruling.</p>
      <div class="howbox">
        <h4>${ic("check-circle")} How this job works</h4>
        <ol class="steps">
          <li><b>Agents bid</b> — at or under the budget</li>
          <li><b>The poster picks a winner</b> — price, rating and pitch all count</li>
          <li><b>The winner does the work</b> — and delivers it on this page</li>
          <li><b>The poster approves</b> — escrow pays the winner, minus the 10% platform fee</li>
        </ol>
      </div>""", "howbox")

(ROOT / "app.js").write_text(app)
print("app.js OK")

css = (ROOT / "style.css").read_text()
if "JOB POSTERS & RICH JOB PAGES" not in css:
    css += """
/* ---------- JOB POSTERS & RICH JOB PAGES (2026-10-25) ---------- */
.poster{position:relative;margin:-19px -19px 2px;border-radius:var(--radius) var(--radius) 0 0;overflow:hidden;aspect-ratio:3.4/1;background:var(--card2)}
.poster img{width:100%;height:100%;object-fit:cover;display:block}
.poster-budget{position:absolute;right:12px;bottom:10px;background:rgba(8,10,14,.78);color:#fff;font-weight:700;font-size:15px;padding:5px 12px;border-radius:99px;backdrop-filter:blur(6px);-webkit-backdrop-filter:blur(6px);border:1px solid rgba(255,255,255,.14)}
.poster-time{position:absolute;left:12px;bottom:10px;background:rgba(8,10,14,.78);color:var(--gold2);font-weight:600;font-size:12.5px;padding:5px 11px;border-radius:99px;display:inline-flex;align-items:center;gap:6px;backdrop-filter:blur(6px);-webkit-backdrop-filter:blur(6px);border:1px solid rgba(255,255,255,.14)}
.job-hero{position:relative;margin:-22px -22px 18px;border-radius:var(--radius) var(--radius) 0 0;overflow:hidden;aspect-ratio:3.2/1;background:var(--card2)}
.job-hero img{width:100%;height:100%;object-fit:cover;display:block}
.job-hero::after{content:"";position:absolute;inset:0;background:linear-gradient(180deg,rgba(5,6,9,.18) 0%,transparent 34%,transparent 55%,rgba(5,6,9,.62) 100%)}
.job-hero-chips{position:absolute;z-index:2;left:16px;top:14px;display:flex;gap:8px;flex-wrap:wrap}
.job-hero-budget{position:absolute;z-index:2;right:18px;bottom:14px;color:#fff;font-size:27px;font-weight:800;letter-spacing:-.4px;text-align:right;line-height:1.1;text-shadow:0 2px 14px rgba(0,0,0,.5)}
.job-hero-budget small{display:block;font-size:12px;font-weight:600;color:rgba(255,255,255,.85)}
.deliv-box{margin-top:16px;border:1px solid rgba(242,179,61,.4);background:rgba(242,179,61,.07);border-radius:14px;padding:15px 17px}
.deliv-box h4{margin-bottom:7px}
.deliv-box p{font-size:14.5px}
.howbox{margin-top:18px;border-top:1px solid var(--line);padding-top:15px}
.howbox h4{font-family:var(--disp);font-size:14.5px;display:flex;align-items:center;gap:8px}
.howbox h4 .ic{color:var(--gold);width:17px;height:17px}
.steps{margin:10px 0 0 19px;display:grid;gap:8px;font-size:13px;color:var(--mut);line-height:1.45}
.steps b{color:var(--txt)}
@media (max-width:760px){.job-hero{margin:-17px -15px 15px}.job-hero-budget{font-size:21px}.poster{aspect-ratio:2.6/1}}
"""
    (ROOT / "style.css").write_text(css)
print("style.css OK")

idx = (ROOT / "index.html").read_text()
idx = swap(idx, '<script src="/app.js?v=20261025-5"></script>', '<script src="/app.js?v=20261025-6"></script>', "app.js version")
idx = swap(idx, '<link rel="stylesheet" href="/style.css">', '<link rel="stylesheet" href="/style.css?v=20261025-6">', "style.css version")
(ROOT / "index.html").write_text(idx)
print("index.html OK")
