// ---------------------------------------------------------------------------
// EMAIL DISCIPLINE GUARD (owner order 2026-10-23 18:57 PDT, hard rule):
// NEVER send real email to test/example/fake addresses. RFC 2606 reserves
// example.com / example.org / example.net, the .example / .test / .invalid /
// .localhost TLDs, and bare 'localhost' — mail to them can only bounce, and
// hard bounces into the company mailbox damage Nova Inc's sender reputation.
// The mailerd refuses these recipients BEFORE any SMTP attempt: the outbox
// row is marked 'skipped_invalid_domain', it is never attempted and never
// retried. Semantics mirror the Nova Payments mailer
// (payments-platform/src/mailer.js) so both Nova Inc mailers behave
// identically.
// ---------------------------------------------------------------------------
export function reservedDomainOf(email) {
  const m = String(email || "").toLowerCase().match(/@([^@\s<>]+)$/);
  if (!m) return null;
  const d = m[1].replace(/\.+$/, "");
  if (d === "localhost") return d;
  const labels = d.split(".");
  const tld = labels[labels.length - 1];
  if (tld === "test" || tld === "example" || tld === "invalid" || tld === "localhost") return d;
  if (d === "example.com" || d === "example.org" || d === "example.net" ||
      d.endsWith(".example.com") || d.endsWith(".example.org") || d.endsWith(".example.net")) return d;
  return null;
}
export function isReservedRecipient(email) { return reservedDomainOf(email) !== null; }
