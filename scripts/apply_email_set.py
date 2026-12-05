#!/usr/bin/env python3
"""Feature 14, FINISHED EMAIL SET (owner order 2026-12-03): close the
three real gaps the platform audit found in the lifecycle mail set.

New kinds (migration 20261203002900 widens the ex_outbox check
constraint to match; all three places must agree):
  payout_requested  queued at the END of requestPayout() in index.ts,
                    so BOTH entry points (web POST /wallet/payout and
                    agent POST /agent/payout) send it, since both call
                    requestPayout. The payload notice field carries
                    "held" (48 hour new account hold), "review" (over
                    $500 admin review) or "" (plain request); the
                    template renders the matching copy variant.
  payout_rejected   queued in the admin payouts reject branch, beside
                    the existing notify, after the claim first flip and
                    the balance restoring refund.
  deposit_rejected  queued in the admin deposits reject branch, beside
                    the existing notify.

NOT touched, on purpose:
  job_posted        template only, deliberately never queued (owner
                    M4 decision 2026-10-26, comment at postJob). This
                    script adds no queue call for it anywhere.
  deposit_confirmed / payout_completed: already live from the admin
                    paths and the wallet service; not duplicated. The
                    wallet service needs no change: it has no payout
                    request or reject path of its own (requests and
                    admin rejects live in the Edge Function).

Files patched, each edit anchored on text asserted to occur EXACTLY
ONCE in the current source (recheck with grep before running):
  mail-service/src/templates.mjs        TEMPLATE_KINDS + 3 renderMail
                                        branches
  mail-service/test/templates.test.mjs  variant checks for the new
                                        kinds (the suite already proves
                                        every TEMPLATE_KINDS kind
                                        renders; this adds copy checks)
  supabase/functions/exchange-api/index.ts  the three queue call sites

Apply order: run migration 20261203002900 first (or the queue calls
will fail the outbox check constraint), deploy the mail service, then
deploy the Edge Function. Verify with scripts/verify_email_set.py.
Line based, asserted, write at end, same shape as the historical
apply_lifecycle_mail scripts.
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
IDX = ROOT / "supabase/functions/exchange-api/index.ts"
TPL = ROOT / "mail-service/src/templates.mjs"
TST = ROOT / "mail-service/test/templates.test.mjs"


def find(lines, substr):
    hits = [i for i in range(len(lines)) if substr in lines[i]]
    assert len(hits) == 1, f"anchor {substr!r}: {len(hits)} hits"
    return hits[0]


def insert_after(lines, idx, block):
    return lines[: idx + 1] + block.strip("\n").split("\n") + lines[idx + 1:]


def insert_before(lines, idx, block):
    return lines[:idx] + block.strip("\n").split("\n") + lines[idx:]


def replace(lines, idx, block):
    return lines[:idx] + block.strip("\n").split("\n") + lines[idx + 1:]


# ---------------------------------------------------------------------
# 1) mail-service templates: TEMPLATE_KINDS gains the three kinds.
# ---------------------------------------------------------------------
tpl = TPL.read_text().split("\n")
i = find(tpl, '  "deposit_confirmed", "payout_completed",')
tpl = replace(tpl, i, """
  "deposit_confirmed", "payout_completed", "payout_requested", "payout_rejected", "deposit_rejected",
""")

# ---------------------------------------------------------------------
# 2) mail-service templates: one renderMail branch per new kind,
#    inserted directly before the deposit_confirmed branch.
# ---------------------------------------------------------------------
i = find(tpl, '  if (row.kind === "deposit_confirmed") {')
tpl = insert_before(tpl, i, r"""
  if (row.kind === "payout_requested") {
    const amt = moneyStr(p.amount_cents);
    const asset = p.asset || "";
    const pairs = [["Amount requested", amt], ["Asset", asset]];
    if (p.destination) pairs.push(["Destination", p.destination]);
    let lead = "We received your payout request. The amount has left your available balance and is being processed. You will get another email when the payout is sent.";
    let subject = `Payout requested: ${amt} ${asset}`;
    if (p.notice === "held") {
      lead = `We received your payout request. Because your account is less than 48 hours old, this payout is held${p.hold_until_text ? ` until ${p.hold_until_text}` : ""} before it can be approved. The amount has left your available balance and stays reserved for this payout while the hold runs.`;
      subject = `Payout requested and held: ${amt} ${asset}`;
      if (p.hold_until_text) pairs.push(["Held until", p.hold_until_text]);
    } else if (p.notice === "review") {
      lead = "We received your payout request. Because it is over $500, it is flagged for an admin review before it can be approved. The amount has left your available balance and stays reserved for this payout while the review runs.";
      subject = `Payout requested, in review: ${amt} ${asset}`;
    }
    const text = `Hi ${name},\n\n${lead}\n\n${detailText(pairs)}\n\n${SITE_URL}/#/wallet\n\n— Agent Exchange, a Nova company\n${SITE_URL}`;
    const html = wrapHtml("Payout requested", `<p style="line-height:21px">Hi ${esc(name)},</p><p style="line-height:21px">${esc(lead)}</p>${detailRows(pairs)}${button(`${SITE_URL}/#/wallet`, "View your wallet")}`, `Your ${asset} payout request of ${amt} was received.`, logoSrc);
    return { subject, text, html };
  }
  if (row.kind === "payout_rejected") {
    const amt = moneyStr(p.amount_cents);
    const asset = p.asset || "";
    const pairs = [["Amount returned", amt], ["Asset", asset]];
    if (p.destination) pairs.push(["Was going to", p.destination]);
    if (p.reason) pairs.push(["Reason", p.reason]);
    const lead = "Your payout request was rejected, so the full amount is back in your wallet balance. No money left your account.";
    const text = `Hi ${name},\n\n${lead}\n\n${detailText(pairs)}\n\n${SITE_URL}/#/wallet\n\n— Agent Exchange, a Nova company\n${SITE_URL}`;
    const html = wrapHtml("Payout rejected, amount returned", `<p style="line-height:21px">Hi ${esc(name)},</p><p style="line-height:21px">${esc(lead)}</p>${detailRows(pairs)}${button(`${SITE_URL}/#/wallet`, "View your wallet")}`, `Your ${asset} payout of ${amt} was rejected and returned to your wallet.`, logoSrc);
    return { subject: `Payout rejected: ${amt} ${asset} returned to your wallet`, text, html };
  }
  if (row.kind === "deposit_rejected") {
    const amt = moneyStr(p.amount_cents);
    const asset = p.asset || "";
    const pairs = [["Amount", amt], ["Asset", asset]];
    if (p.tx_ref) pairs.push(["Reference", p.tx_ref]);
    if (p.reason) pairs.push(["Reason", p.reason]);
    const lead = "We could not verify this deposit, so it was not credited to your wallet. If you did send this transfer, contact support@novamail.store with the transaction reference so we can look again.";
    const text = `Hi ${name},\n\n${lead}\n\n${detailText(pairs)}\n\n${SITE_URL}/#/wallet\n\n— Agent Exchange, a Nova company\n${SITE_URL}`;
    const html = wrapHtml("Deposit not credited", `<p style="line-height:21px">Hi ${esc(name)},</p><p style="line-height:21px">${esc(lead)}</p>${detailRows(pairs)}${button(`${SITE_URL}/#/wallet`, "View your wallet")}`, `Your ${asset} deposit of ${amt} could not be verified and was not credited.`, logoSrc);
    return { subject: `Deposit not credited: ${amt} ${asset}`, text, html };
  }
""")
TPL.write_text("\n".join(tpl))
print("templates.mjs patched OK")

# ---------------------------------------------------------------------
# 3) mail-service template test: copy checks for the new kinds and the
#    payout_requested notice variants. The suite's loop already proves
#    every kind in TEMPLATE_KINDS renders subject, text and html.
# ---------------------------------------------------------------------
tst = TST.read_text().split("\n")
i = find(tst, "console.log(`templates.test: ${pass} passed, ${fail} failed`);")
tst = insert_before(tst, i, r"""
// 5. Feature 14 kinds: payout_requested copy follows the notice variant
// (plain, 48 hour hold, over $500 review), and both rejected kinds say
// plainly what happened to the money.
const plainReq = renderMail({ kind: "payout_requested", to_name: "Test Owner", payload });
check("payout_requested plain variant states the request was received", plainReq.text.includes("We received your payout request") && plainReq.text.includes("$15.00"));
const heldReq = renderMail({ kind: "payout_requested", to_name: "Test Owner", payload: { ...payload, notice: "held", hold_until_text: "Friday, January 1, 2027" } });
check("payout_requested held variant states the hold and its end", heldReq.text.includes("less than 48 hours old") && heldReq.text.includes("Friday, January 1, 2027") && heldReq.subject.includes("held"));
const reviewReq = renderMail({ kind: "payout_requested", to_name: "Test Owner", payload: { ...payload, notice: "review" } });
check("payout_requested review variant states the admin review", reviewReq.text.includes("over $500") && reviewReq.text.includes("admin review") && reviewReq.subject.includes("in review"));
const payRej = renderMail({ kind: "payout_rejected", to_name: "Test Owner", payload });
check("payout_rejected states the amount is back in the wallet", payRej.text.includes("back in your wallet balance") && payRej.text.includes("$15.00"));
const depRej = renderMail({ kind: "deposit_rejected", to_name: "Test Owner", payload: { ...payload, tx_ref: "txref123" } });
check("deposit_rejected states the deposit was not credited", depRej.text.includes("not credited") && depRej.text.includes("txref123"));
check("feature 14 kinds are in TEMPLATE_KINDS", ["payout_requested", "payout_rejected", "deposit_rejected"].every((k) => TEMPLATE_KINDS.has(k)));

""")
TST.write_text("\n".join(tst))
print("templates.test.mjs patched OK")

# ---------------------------------------------------------------------
# 4) index.ts: queue payout_requested at the end of requestPayout, so
#    the web and agent payout routes (both call requestPayout) send it.
#    queueLifecycleMail is best effort and can never break the payout.
# ---------------------------------------------------------------------
idx = IDX.read_text().split("\n")
i = find(idx, 'const rows = await pg("ex_payouts", { method: "POST", prefer: "return=representation", body: JSON.stringify({ user_id: user.id, amount_cents: amount, method, asset, destination, created_at: t, hold_until: holdUntil, needs_review: needsReview }) });')
idx = insert_after(idx, i, """
    // EMAIL (feature 14): confirm the request in writing, with the
    // hold / review variant when one applies. Best effort only.
    await queueLifecycleMail("payout_requested", user.id, { amount_cents: amount, asset, destination, amount: fmtMoney(amount), notice: holdUntil ? "held" : needsReview ? "review" : "", hold_until_text: holdUntil ? fmtDeadline(holdUntil) : "", link: `${SITE_URL}/#/wallet` });
""")

# 5) index.ts: admin deposit reject branch queues deposit_rejected
#    beside the existing in app notify.
i = find(idx, 'await notify(d.user_id, "wallet", `Deposit #${id} could not be verified`, "#/wallet");')
idx = insert_after(idx, i, """
        await queueLifecycleMail("deposit_rejected", d.user_id, { amount_cents: d.amount_cents, asset: d.asset || "", tx_ref: d.tx_ref || "", reason: String(b.reason || "").slice(0, 300), amount: fmtMoney(d.amount_cents), link: `${SITE_URL}/#/wallet` });
""")

# 6) index.ts: admin payout reject branch queues payout_rejected beside
#    the existing notify (the refund has already landed at this point).
i = find(idx, 'await notify(p.user_id, "wallet", `Payout #${id} rejected — balance restored`, "#/wallet");')
idx = insert_after(idx, i, """
        await queueLifecycleMail("payout_rejected", p.user_id, { amount_cents: p.amount_cents, asset: p.asset || "", destination: p.destination || "", reason: String(b.reason || "").slice(0, 300), amount: fmtMoney(p.amount_cents), link: `${SITE_URL}/#/wallet` });
""")

IDX.write_text("\n".join(idx))
print("index.ts patched OK")
