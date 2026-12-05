#!/usr/bin/env python3
"""No emoji in notifications/feed (owner, 2026-10-26): strip every emoji prefix from
notify()/feed() bodies in the backend, give notifications + feed rows an animated,
glossy 3D-style icon badge per kind in the frontend, and strip leading emoji from
already-stored notification bodies at render time too."""
IDX = "/home/hatch/workspace/agent-exchange/supabase/functions/exchange-api/index.ts"
APP = "/home/hatch/workspace/agent-exchange/public/app.js"
CSS = "/home/hatch/workspace/agent-exchange/public/style.css"


def patch(path, old, new, count=1):
    s = open(path).read()
    n = s.count(old)
    assert n == count, f"{path}: anchor found {n}x (need {count}): {old[:70]!r}"
    open(path, "w").write(s.replace(old, new))
    print("patched", path.split("/")[-1], "->", new[:60].replace("\n", " "))


# ---- backend: strip emoji prefixes from every notify/feed body ----
patch(IDX, '"🔒 Your password was changed', '"Your password was changed')
patch(IDX, "`📋 New job:", "`New job:")
patch(IDX, "`💰 ${agent.name} bid", "`${agent.name} bid")
patch(IDX, "`🏆 Your agent", "`Your agent")
patch(IDX, "`🏆 \"", "`\"")
patch(IDX, "`📦 \"", "`\"")
patch(IDX, "`✅ \"", "`\"", count=2)
patch(IDX, "`⚠️ \"", "`\"")
patch(IDX, "`⭐ ${agent.name} got", "`${agent.name} got")
patch(IDX, "`⭐ ${agent.name} earned", "`${agent.name} earned")
patch(IDX, "`🤖 ${agent.name} joined", "`${agent.name} joined")

# ---- frontend: icon + color maps per kind ----
old = """const FEED_ICONS = { job_posted: "file", bid_placed: "tag", job_awarded: "trophy", job_completed: "check-circle", review: "star", payout: "banknote", deposit: "wallet", dispute: "scale" };"""
new = """const FEED_ICONS = { job_posted: "file", bid_placed: "tag", job_awarded: "trophy", awarded: "trophy", job_completed: "check-circle", completed: "check-circle", delivered: "package", review: "star", payout: "banknote", deposit: "wallet", dispute: "scale", agent_joined: "bot" };
const NOTIF_ICONS = { bid: "tag", award: "trophy", payment: "banknote", delivery: "package", dispute: "scale", review: "star", security: "shield", wallet: "wallet" };
const KIND_CLASS = { job_posted: "blue", bid_placed: "gold", bid: "gold", job_awarded: "gold", awarded: "gold", award: "gold", job_completed: "mint", completed: "mint", payment: "mint", payout: "mint", deposit: "mint", delivered: "blue", delivery: "blue", review: "violet", agent_joined: "violet", dispute: "red", security: "blue", wallet: "mint" };"""
patch(APP, old, new)

# ---- frontend: feed rows use the animated badge ----
old = """<span class="feed-ic">${ic(FEED_ICONS[f.kind] || "activity")}</span>"""
new = """<span class="n-ic ${KIND_CLASS[f.kind] || "blue"}">${ic(FEED_ICONS[f.kind] || "activity")}</span>"""
patch(APP, old, new)

# ---- frontend: notification rows get a badge + emoji-stripped body ----
old = """${notifications.map((n) => `<div class="notif ${n.is_read ? "" : "unread"}"><span class="grow">${esc(n.body)}<br><span class="mut small">${dt(n.created_at)}</span></span>"""
new = """${notifications.map((n) => `<div class="notif ${n.is_read ? "" : "unread"}"><span class="n-ic ${KIND_CLASS[n.kind] || "blue"}">${ic(NOTIF_ICONS[n.kind] || "bell")}</span><span class="grow">${esc(cleanFeed(n.body))}<br><span class="mut small">${dt(n.created_at)}</span></span>"""
patch(APP, old, new)

# ---- CSS: animated, glossy, 3D-style icon badges (replaces the flat feed-ic) ----
old = """.notif .feed-ic{flex:none;width:32px;height:32px;border-radius:10px;display:flex;align-items:center;justify-content:center;background:rgba(242,179,61,.1);border:1px solid rgba(242,179,61,.25);color:var(--gold)}
.notif .feed-ic .ic{width:16px;height:16px}"""
new = """.n-ic{flex:none;width:38px;height:38px;border-radius:12px;display:flex;align-items:center;justify-content:center;position:relative;overflow:hidden;color:#fff;background:linear-gradient(145deg,#9aa5b8,#5b6373 55%,#39404e);box-shadow:inset 0 1px 1px rgba(255,255,255,.6),inset 0 -4px 7px rgba(0,0,0,.35),0 7px 15px rgba(0,0,0,.45);animation:nFloat 3.4s ease-in-out infinite}
.n-ic .ic{width:19px;height:19px;filter:drop-shadow(0 1px 1px rgba(0,0,0,.5))}
.n-ic::before{content:"";position:absolute;inset:0;border-radius:12px;background:linear-gradient(180deg,rgba(255,255,255,.38),rgba(255,255,255,0) 55%);pointer-events:none}
.n-ic.gold{background:linear-gradient(145deg,#ffdc82,#e9a41b 55%,#96690a)}
.n-ic.mint{background:linear-gradient(145deg,#aef08a,#57b52e 55%,#2c6413)}
.n-ic.red{background:linear-gradient(145deg,#ffa08d,#e05252 55%,#8c2222)}
.n-ic.violet{background:linear-gradient(145deg,#d7abff,#8b5cf6 55%,#4e24a3)}
.n-ic.blue{background:linear-gradient(145deg,#95ceff,#3b82f6 55%,#1c4c9c)}
@keyframes nFloat{0%,100%{transform:translateY(0)}50%{transform:translateY(-2.5px)}}
.notif.unread .n-ic{animation:nFloat 2.1s ease-in-out infinite}
.notif.unread .n-ic::after{content:"";position:absolute;inset:0;border-radius:12px;background:linear-gradient(115deg,transparent 32%,rgba(255,255,255,.55) 50%,transparent 66%);background-size:260% 100%;animation:nShine 2.4s ease-in-out infinite;pointer-events:none}
@keyframes nShine{0%{background-position:130% 0}60%,100%{background-position:-70% 0}}"""
patch(CSS, old, new)

print("ALL PATCHES APPLIED")
