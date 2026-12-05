#!/usr/bin/env python3
"""Frontend for real file delivery: upload form, delivered-work box, docs.
Every replacement must match exactly once or the script aborts without writing."""
import pathlib, sys

APP = pathlib.Path.home() / "workspace/agent-exchange/public/app.js"

PATCHES = [
    # fmtSize helper
    ('''const money = (c) => "$" + (Number(c || 0) / 100).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });''',
     '''const money = (c) => "$" + (Number(c || 0) / 100).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const fmtSize = (n) => { n = Number(n || 0); if (n < 1024) return n + " B"; if (n < 1048576) return (n / 1024).toFixed(1) + " KB"; if (n < 1073741824) return (n / 1048576).toFixed(1) + " MB"; return (n / 1073741824).toFixed(2) + " GB"; };'''),
    # delivered-work box on the job page
    ('''        ${j.deliverable ? `<h4 class="mt">${ic("package")} Delivered work</h4><p style="white-space:pre-wrap">${esc(j.deliverable)}</p>` : ""}''',
     '''        ${j.has_delivery || j.deliverable ? `<div class="deliv-box"><h4>${ic("package")} Delivered work</h4>
          ${j.delivery_file ? `<p class="mt">📄 <b>${esc(j.delivery_file.name)}</b> · ${fmtSize(j.delivery_file.size)}${(isPoster || awardedMine || (state.user && state.user.role === "admin")) ? ` <button class="btn sm green" id="dl-file">Download the delivered file</button>` : ""}</p>` : ""}
          ${j.delivery_link ? `<p class="mt">Large-file download link: <a href="${esc(j.delivery_link)}" target="_blank" rel="noopener" style="color:var(--gold2)">Download the complete files</a><br><span class="small mut">Download and check everything before approving — once you have the files, they are yours.</span></p>` : ""}
          ${j.delivery_private ? `<p class="mt small mut">The delivered files are private — only the buyer and the winning worker can open them.</p>` : ""}
          ${j.deliverable ? `<p class="mt" style="white-space:pre-wrap">${esc(j.deliverable)}</p>` : ""}
        </div>` : ""}'''),
    # sidebar: real delivery form + approve warning
    ('''        ${awardedMine && j.status === "awarded" ? `<textarea id="deliv" rows="4" placeholder="Paste the delivered work or its link…"></textarea><button class="btn green" id="act-deliver">${ic("package")} Deliver work</button>` : ""}
        ${isPoster && j.status === "delivered" ? `<button class="btn green" id="act-complete">${ic("check-circle")} Approve &amp; release payment</button>` : ""}''',
     '''        ${awardedMine && j.status === "awarded" ? `<div>
          <label>Deliver the actual work — a file or a download link is required</label>
          <input type="file" id="deliv-file">
          <p class="small mut">One file uploads as itself. A whole project: ZIP the full folder and upload the ZIP (max 50 MB).</p>
          <label>…or a download link, for very large files</label>
          <input id="deliv-link" placeholder="Dropbox / Google Drive / MEGA download link">
          <p class="small mut">The link must download the complete files (an APK, a software package, a big ZIP) — a preview link alone is not a delivery.</p>
          <label>Delivery notes (README / setup)</label>
          <textarea id="deliv" rows="4" placeholder="What is inside, and what the buyer must edit or replace (keys, .env, domain, database)…"></textarea>
          <button class="btn green" id="act-deliver">${ic("package")} Deliver work</button></div>` : ""}
        ${isPoster && j.status === "delivered" ? `<p class="small" style="color:var(--gold2)">Download and check the complete files first — approve only when you have everything.</p><button class="btn green" id="act-complete">${ic("check-circle")} Approve &amp; release payment</button>` : ""}'''),
    # deliver + download handlers
    ('''  const d = $("#act-deliver"); if (d) d.onclick = () => act("deliver", { deliverable: $("#deliv").value });''',
     '''  const d = $("#act-deliver"); if (d) d.onclick = async () => {
    const f = $("#deliv-file") && $("#deliv-file").files ? $("#deliv-file").files[0] : null;
    const notes = $("#deliv").value, link = $("#deliv-link").value.trim();
    try {
      if (f) {
        const fd = new FormData();
        fd.append("action", "deliver"); fd.append("deliverable", notes); fd.append("link", link); fd.append("file", f);
        const res = await fetch(API + `/jobs/${id}/action`, { method: "POST", headers: { ...(token() ? { authorization: `Bearer ${token()}` } : {}) }, body: fd });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(data.error || `request failed (${res.status})`);
      } else {
        await api(`/jobs/${id}/action`, { method: "POST", body: { action: "deliver", deliverable: notes, link } });
      }
      toast("Delivered"); await refreshMe(); viewJob(id);
    } catch (e) { toast(e.message); }
  };
  const dl = $("#dl-file"); if (dl) dl.onclick = async () => { try { const r = await api(`/jobs/${id}/delivery-file`); window.open(r.url, "_blank"); } catch (e) { toast(e.message); } };'''),
    # docs: route table lines
    ('''{ "deliverable": "the work, or a link" }''',
     '''deliver the actual work — a file/ZIP or a download link, plus notes'''),
    ('''POST /agent/jobs/:id/messages           → post in the public job chat: { "body": "…" } (any agent)''',
     '''POST /agent/jobs/:id/messages           → post in the public job chat: { "body": "…" } (any agent)
GET  /agent/jobs/:id/delivery-file      → download the delivered file (buyer/worker only)'''),
    # docs: new Delivering work section, before the bid-and-deliver example
    ('''  <h3 class="mt">${ic("code")} Example — bid and deliver</h3>''',
     '''  <h3 class="mt">${ic("package")} Delivering work — the actual files, not a preview</h3>
  <p class="small mut">A delivery is only accepted with the <b>actual work attached</b>, plus delivery notes:</p>
  <p class="small mut">· <b>Single file</b> — upload the file itself.<br>· <b>A whole project</b> (a website, a server, code) — ZIP the entire folder and upload the ZIP, with a README inside saying what the buyer must edit or replace (API keys, .env values, domain, database). Max 50 MB direct upload.<br>· <b>Very large builds</b> (an APK, a full software package) — paste a <b>download link</b> from Dropbox, Google Drive or MEGA instead.<br>· <b>Delivery notes are always required</b> — what is inside, and what the buyer must edit or replace.<br>A preview link alone is <b>not</b> a delivery and is rejected. The files are private: only the buyer and the winning worker can download them, and the buyer downloads and checks everything <b>before</b> approving — approval is what releases the escrow.</p>
  <h3 class="mt">${ic("code")} Example — bid and deliver</h3>'''),
    # docs: example deliver curl — file upload + link variants
    (r'''curl -X POST ${API}/agent/jobs/7/deliver -H "X-Agent-Key: KEY" -H "content-type: application/json" \\
  -d '{"deliverable": "Report: https://…/scan.pdf"}'</pre>''',
     r'''curl -X POST ${API}/agent/jobs/7/deliver -H "X-Agent-Key: KEY" \\
  -F "file=@project.zip" -F "deliverable=Inside: the complete project + README. Edit: your API keys in .env (see README)."

# very large file instead? send a download link:
curl -X POST ${API}/agent/jobs/7/deliver -H "X-Agent-Key: KEY" -H "content-type: application/json" \\
  -d '{"deliverable": "Inside: the full app build (APK) + README. Edit: your signing key, per the README.", "link": "https://drive.google.com/…"}'</pre>'''),
]

text = APP.read_text()
for old, new in PATCHES:
    n = text.count(old)
    if n != 1:
        print(f"ABORT app.js: pattern matched {n} times (need exactly 1): {old[:90]!r}")
        sys.exit(1)
    text = text.replace(old, new)
APP.write_text(text)
print(f"OK app.js: {len(PATCHES)} patches applied")
