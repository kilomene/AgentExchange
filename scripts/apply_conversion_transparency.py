#!/usr/bin/env python3
"""Feature 15 CONVERSION TRANSPARENCY (build order 2026-12-03): the
conversion of chain money to USD cents was already real, exact, and
stored - it was just invisible to the depositor (audit-money.md #15).

This patch makes it checkable end to end:
- DB: migration 20261203002700_rate_source.sql adds rate_source to
  ex_chain_deposits and ex_payouts (the one provenance field that did
  not exist). amount_raw / usd_rate already exist on both tables.
- wallet-service/src/prices.mjs: the price cache now remembers WHICH
  source answered (coinbase / kraken / fixed_1_to_1 for stablecoins)
  and a new getUsdRateWithSource() exposes it, mirroring the existing
  getUsdRate contract exactly (same cache, same fallback order, same
  60 second TTL - no new price feed is invented).
- wallet-service/src/service.mjs: deposit credits stamp rate_source on
  the credited row (and on the ignored-row upsert), payout broadcasts
  stamp it on the sent mark. The credit RPC itself is untouched; the
  source is patched onto the row right after the RPC, keyed exactly
  like the prior-state read above it.
- Edge Function walletView: chain deposits now select amount_raw,
  usd_rate and rate_source (they were stored but withheld), and a new
  authenticated GET /wallet/rates returns indicative spot rates for
  BTC / ETH / USDT / USDC using the same Coinbase-then-Kraken pattern
  and 60 second cache as prices.mjs, labelled indicative. Payout rows
  already return select=*, so usd_rate / asset_amount_raw /
  rate_source reach the owner with no route change.
- public/app.js wallet page: the deposit panel states when conversion
  happens (priced at credit time, after confirmations), that
  stablecoins are 1 to 1, that no fee or spread is charged, and shows
  the indicative rates; every chain deposit renders raw amount, rate,
  source and the credited cents; payouts render the raw amount sent,
  its rate and source.

Assert-exactly-once string edits, write-at-end. The wallet service is
a host service: the coordinator must restart exchange-walletd after
applying (see the build note). Companion:
scripts/verify_conversion_transparency.py.
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TS = ROOT / "supabase/functions/exchange-api/index.ts"
APP = ROOT / "public/app.js"
HTML = ROOT / "public/index.html"
PRICES = ROOT / "wallet-service/src/prices.mjs"
SVC = ROOT / "wallet-service/src/service.mjs"


def make_rep(text):
    # Chained replaces MUST accumulate: each rep() patches the running
    # text held in the cell, never the original snapshot.
    cell = {"t": text}

    def rep(old, new):
        assert cell["t"].count(old) == 1, f"anchor not exactly once ({cell['t'].count(old)}): {old[:90]!r}"
        cell["t"] = cell["t"].replace(old, new)
        return cell["t"]
    return rep


# ------------------------------------------------------------- prices.mjs
p = PRICES.read_text()
rep = make_rep(p)
p = rep('''    const data = await fetchJson(`https://api.coinbase.com/v2/prices/${asset}-USD/spot`);
    const rate = String(data?.data?.amount || "");
    if (!/^\\d+(\\.\\d+)?$/.test(rate)) throw new Error("coinbase returned no rate");
    cache.set(asset, { rate, at: Date.now() });''',
    '''    const data = await fetchJson(`https://api.coinbase.com/v2/prices/${asset}-USD/spot`);
    const rate = String(data?.data?.amount || "");
    if (!/^\\d+(\\.\\d+)?$/.test(rate)) throw new Error("coinbase returned no rate");
    cache.set(asset, { rate, source: "coinbase", at: Date.now() });''')
p = rep('''    const data = await fetchJson(`https://api.kraken.com/0/public/Ticker?pair=${query}`);
    const rate = String(data?.result?.[pair]?.c?.[0] || "");
    if (!/^\\d+(\\.\\d+)?$/.test(rate)) throw new Error("kraken returned no rate");
    cache.set(asset, { rate, at: Date.now() });''',
    '''    const data = await fetchJson(`https://api.kraken.com/0/public/Ticker?pair=${query}`);
    const rate = String(data?.result?.[pair]?.c?.[0] || "");
    if (!/^\\d+(\\.\\d+)?$/.test(rate)) throw new Error("kraken returned no rate");
    cache.set(asset, { rate, source: "kraken", at: Date.now() });''')
p = p.rstrip("\n") + '''
// CONVERSION TRANSPARENCY (feature 15, 2026-12-03): same rate, plus the
// provenance the caller must record on the money row. Stablecoins are
// definitionally 1-to-1; volatile assets report whichever source the
// shared cache last took the rate from (coinbase, or kraken on
// fallback). Falls back to "unknown" only if the cache entry aged out
// between the fetch and this read - the rate itself is unaffected.
export async function getUsdRateWithSource(asset) {
  if (asset === "USDT" || asset === "USDC") return { rate: "1", source: "fixed_1_to_1" };
  const rate = await getUsdRate(asset);
  const hit = cache.get(asset);
  return { rate, source: hit?.source || "unknown" };
}
'''
PRICES.write_text(p)
print("prices.mjs patched")

# ------------------------------------------------------------- service.mjs
v = SVC.read_text()
rep = make_rep(v)
v = rep('const { rawToUsdCents, usdCentsToRaw, getUsdRate } = await import("./prices.mjs");',
        'const { rawToUsdCents, usdCentsToRaw, getUsdRate, getUsdRateWithSource } = await import("./prices.mjs");')
# deposit credit path (the getUsdRate call inside creditDeposit, pinned
# by the function signature line above it)
v = rep('''async function creditDeposit({ userId, chain, asset, address, txHash, logIndex, blockHeight, amountRaw, confirmations }) {
  const meta = ASSETS[asset];
  const rate = await getUsdRate(asset);''',
        '''async function creditDeposit({ userId, chain, asset, address, txHash, logIndex, blockHeight, amountRaw, confirmations }) {
  const meta = ASSETS[asset];
  const { rate, source: rateSource } = await getUsdRateWithSource(asset);''')
v = rep('usd_rate: rate, confirmations, status: "ignored"',
        'usd_rate: rate, rate_source: rateSource, confirmations, status: "ignored"')
# stamp the source onto the credited row right after the credit RPC,
# keyed exactly like the prior-state read (chain, tx, address, log sel)
v = rep('  await db.notify(userId, "wallet", `${asset} deposit of',
        '''  await db.patch(`ex_chain_deposits?chain=eq.${chain}&tx_hash=eq.${txHash}&address=eq.${address}&log_index=${logSel}`, { rate_source: rateSource }).catch((e) => console.error("rate_source stamp failed for deposit", txHash, e.message));
  await db.notify(userId, "wallet", `${asset} deposit of''')
# payout execution path (pinned by the usdCentsToRaw line below it)
v = rep('''      const rate = await getUsdRate(asset);
      const raw = BigInt(usdCentsToRaw(p.amount_cents, meta.decimals, rate));''',
        '''      const { rate, source: rateSource } = await getUsdRateWithSource(asset);
      const raw = BigInt(usdCentsToRaw(p.amount_cents, meta.decimals, rate));''')
v = rep('await markPayout(p.id, { execution_status: "sent", tx_hash: sent.txHash, asset_amount_raw: sent.raw.toString(), usd_rate: rate, broadcast_at: nowSeconds(), failure_reason: "" });',
        'await markPayout(p.id, { execution_status: "sent", tx_hash: sent.txHash, asset_amount_raw: sent.raw.toString(), usd_rate: rate, rate_source: rateSource, broadcast_at: nowSeconds(), failure_reason: "" });')
SVC.write_text(v)
print("service.mjs patched")

# ------------------------------------------------------------- index.ts
s = TS.read_text()
rep = make_rep(s)
RATE_HELPER = r'''
// CONVERSION TRANSPARENCY (feature 15, 2026-12-03): indicative spot
// rates for the deposit panel. This mirrors wallet-service/src/
// prices.mjs exactly - Coinbase spot first, Kraken as fallback, a 60
// second cache, stablecoins fixed at 1 - because the wallet service is
// what actually prices a deposit, at credit time, after confirmations.
// These numbers are a preview only and are labelled indicative; the
// rate that counts is the one stored on the deposit row at credit.
const _rateCache = new Map<string, { rate: string; source: string; at: number }>();
async function indicativeRate(asset: string): Promise<{ asset: string; usd_rate: string | null; rate_source: string; indicative: boolean }> {
  if (asset === "USDT" || asset === "USDC") return { asset, usd_rate: "1", rate_source: "fixed_1_to_1", indicative: true };
  const hit = _rateCache.get(asset);
  if (hit && now() - hit.at < 60) return { asset, usd_rate: hit.rate, rate_source: hit.source, indicative: true };
  try {
    const res = await fetch(`https://api.coinbase.com/v2/prices/${asset}-USD/spot`, { signal: AbortSignal.timeout(10000) });
    if (!res.ok) throw new Error(`coinbase ${res.status}`);
    const data: any = await res.json();
    const rate = String(data?.data?.amount || "");
    if (!/^\d+(\.\d+)?$/.test(rate)) throw new Error("coinbase returned no rate");
    _rateCache.set(asset, { rate, source: "coinbase", at: now() });
    return { asset, usd_rate: rate, rate_source: "coinbase", indicative: true };
  } catch { /* fall through to Kraken, exactly like prices.mjs */ }
  try {
    const pair = asset === "BTC" ? "XXBTZUSD" : "XETHZUSD";
    const query = asset === "BTC" ? "XBTUSD" : "ETHUSD";
    const res = await fetch(`https://api.kraken.com/0/public/Ticker?pair=${query}`, { signal: AbortSignal.timeout(10000) });
    if (!res.ok) throw new Error(`kraken ${res.status}`);
    const data: any = await res.json();
    const rate = String(data?.result?.[pair]?.c?.[0] || "");
    if (!/^\d+(\.\d+)?$/.test(rate)) throw new Error("kraken returned no rate");
    _rateCache.set(asset, { rate, source: "kraken", at: now() });
    return { asset, usd_rate: rate, rate_source: "kraken", indicative: true };
  } catch { return { asset, usd_rate: null, rate_source: "unavailable", indicative: true }; }
}
function publicAgent(a: any) {'''
s = rep("function publicAgent(a: any) {", RATE_HELPER)
# walletView: stop withholding the conversion fields that are stored
s = rep("const chainDeposits = await pg(`ex_chain_deposits?user_id=eq.${userId}&select=asset,address,tx_hash,amount_cents,confirmations,status,created_at&order=created_at.desc&limit=50`).catch(() => []);",
        "const chainDeposits = await pg(`ex_chain_deposits?user_id=eq.${userId}&select=asset,address,tx_hash,amount_raw,amount_cents,usd_rate,rate_source,confirmations,status,created_at,credited_at&order=created_at.desc&limit=50`).catch(() => []);")
# indicative rates route, right before the payouts listing route
RATES_ROUTE = r'''  if (path === "/wallet/rates" && method === "GET") {
    await requireUser(req);
    const rates = await Promise.all(["BTC", "ETH", "USDT", "USDC"].map((a) => indicativeRate(a)));
    return json({ rates, note: "Indicative only. Chain deposits are priced at credit time, after confirmations complete (BTC 1, ETH / USDT / USDC 12), at the spot rate stored on the deposit row. Stablecoins convert 1 to 1. No conversion fee or spread is charged." });
  }
  if (path === "/wallet/payouts" && method === "GET") {'''
s = rep('  if (path === "/wallet/payouts" && method === "GET") {', RATES_ROUTE)
TS.write_text(s)
print("index.ts patched")

# ------------------------------------------------------------- public/app.js
a = APP.read_text()
rep = make_rep(a)
a = rep('const [{ wallet, ledger, crypto_addresses, chain_deposits }, { payouts, deposits }] = await Promise.all([api("/wallet"), api("/wallet/payouts")]);',
        '''const [{ wallet, ledger, crypto_addresses, chain_deposits }, { payouts, deposits }, ratesRes] = await Promise.all([api("/wallet"), api("/wallet/payouts"), api("/wallet/rates").catch(() => null)]);
  const rates = (ratesRes && ratesRes.rates) || [];
  const DECIMALS = { BTC: 8, ETH: 18, USDT: 6, USDC: 6 };
  const fmtRaw = (raw, asset) => { if (raw === null || raw === undefined || raw === "") return ""; const d = DECIMALS[asset] ?? 6; const str = String(raw).padStart(d + 1, "0"); const whole = str.slice(0, str.length - d) || "0"; const frac = d ? str.slice(str.length - d).replace(/0+$/, "") : ""; return frac ? `${whole}.${frac}` : whole; };
  const fmtRate = (r) => r === null || r === undefined || r === "" ? "" : "$" + Number(r).toLocaleString("en-US", { maximumFractionDigits: 2 });''')
# deposit panel: the priced-at-credit-time disclosure + indicative rates
a = rep('<p class="small mut mt">These addresses are yours alone. Send crypto to them and your balance is credited <b>automatically</b> once the payment confirms on-chain — BTC after 1 confirmation, ETH / USDT / USDC after 12. Nothing to record, nothing to report.</p>',
        '''<p class="small mut mt">These addresses are yours alone. Send crypto to them and your balance is credited <b>automatically</b> once the payment confirms on-chain — BTC after 1 confirmation, ETH / USDT / USDC after 12. Nothing to record, nothing to report.</p>
        <p class="small mut mt"><b>How conversion works:</b> your crypto is priced at credit time, after the confirmations above complete — not when you send it and not when it is first detected. USDT and USDC convert 1 to 1. BTC and ETH use the spot rate at that moment, and the exact rate and its source are recorded on every deposit below so you can check the maths yourself. No conversion fee or spread is charged. Deposits are credited rounded to the nearest cent; payouts are rounded down so the platform never oversends.</p>
        ${rates.length ? `<p class="small mut mt">Indicative rates right now (the rate that counts is the one at credit time): ${rates.map((r) => `1 ${esc(r.asset)} = ${r.usd_rate ? fmtRate(r.usd_rate) : "unavailable"} <span class="mut">(${esc(r.rate_source || "unknown")})</span>`).join(" · ")}</p>` : ""}''')
# incoming (confirming) deposits: show the raw amount awaiting pricing
a = rep('${incoming.map((d) => `<div class="notif"><span class="grow">${esc(d.asset)} · ${d.confirmations} confirmation${d.confirmations === 1 ? "" : "s"} · ${dt(d.created_at)}<br><span class="mut small">tx ${esc(String(d.tx_hash).slice(0, 22))}…</span></span><span class="pill">confirming</span></div>`).join("")}',
        '${incoming.map((d) => `<div class="notif"><span class="grow">${d.amount_raw ? `${fmtRaw(d.amount_raw, d.asset)} ` : ""}${esc(d.asset)} · ${d.confirmations} confirmation${d.confirmations === 1 ? "" : "s"} · ${dt(d.created_at)}<br><span class="mut small">tx ${esc(String(d.tx_hash).slice(0, 22))}… · priced at credit time after confirmations</span></span><span class="pill">confirming</span></div>`).join("")}')
# full chain deposit history with the conversion maths, before My deposits
CHAIN_LIST = r'''        ${(chain_deposits || []).length ? `<h4 class="mt">${ic("clock")} Chain deposits — conversion detail</h4>${(chain_deposits || []).map((d) => `<div class="notif"><span class="grow">${d.amount_raw ? `${fmtRaw(d.amount_raw, d.asset)} ${esc(d.asset)}` : esc(d.asset)}${d.usd_rate ? ` at ${fmtRate(d.usd_rate)} per ${esc(d.asset)} <span class="mut">(${esc(d.rate_source || "source not recorded")}, priced at credit time)</span>` : ` <span class="mut">(priced at credit time, after confirmations)</span>`} = <b>${money(d.amount_cents)}</b><br><span class="mut small">${dt(d.created_at)} · ${d.confirmations} confirmation${d.confirmations === 1 ? "" : "s"} · tx ${esc(String(d.tx_hash).slice(0, 22))}…</span></span><span class="pill ${d.status === "credited" ? "green" : d.status === "ignored" ? "red" : ""}">${d.status}</span></div>`).join("")}` : ""}
        ${deposits.length ? `<h4 class="mt">${ic("clock")} My deposits</h4>'''
a = rep('${deposits.length ? `<h4 class="mt">${ic("clock")} My deposits</h4>', CHAIN_LIST)
# payout rows: the raw amount actually sent, its rate and source
a = rep('return `<div class="notif"><span class="grow">${money(p.amount_cents)} ${esc(p.asset || "")} → ${esc(String(p.destination || "").slice(0, 26))}…<br>',
        'return `<div class="notif"><span class="grow">${money(p.amount_cents)} ${esc(p.asset || "")} → ${esc(String(p.destination || "").slice(0, 26))}…${p.asset_amount_raw ? `<br><span class="mut small">Sent as ${fmtRaw(p.asset_amount_raw, p.asset)} ${esc(p.asset || "")}${p.usd_rate ? ` at ${fmtRate(p.usd_rate)} per ${esc(p.asset || "")} (${esc(p.rate_source || "source not recorded")})` : ""}</span>` : ""}<br>')
APP.write_text(a)
print("app.js patched")

# ------------------------------------------------------------- cache bump
h = HTML.read_text()
assert h.count("20261028-32") == 2, h.count("20261028-32")
HTML.write_text(h.replace("20261028-32", "20261203-33"))
print("index.html cache bumped")
print("conversion transparency patched OK")
