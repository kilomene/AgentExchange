// Guard tests for src/reserved.mjs — mirrors the Nova Payments mailer's
// reserved-domain semantics (payments-platform test suite covers the same
// matrix). Run: node mail-service/test/reserved.test.mjs
import { reservedDomainOf, isReservedRecipient } from "../src/reserved.mjs";

const reserved = [
  "user@example.com", "user@example.org", "user@example.net",
  "user@sub.example.com", "user@deep.sub.example.org", "user@a.b.example.net",
  "user@foo.example", "user@bar.test", "user@baz.invalid", "user@host.localhost",
  "user@localhost", "USER@EXAMPLE.COM", "User@Sub.Example.COM",
  "user@example.com.", "user@foo.test.",
];
const allowed = [
  "ayiijumo@gmail.com", "user@novamail.store", "user@zad112911.gmail.com",
  "user@example.com.evil.com", "user@notexample.com", "user@test.com",
  "user@example.organic.com", "user@testing.com", "user@localhost.com",
  "user@invalid-domain.com", "", "no-at-sign", null, undefined,
  // Parity with payments: outbox recipients are bare addresses in both
  // systems; a display-name form does not parse as an address in either
  // mailer (identical regex), so it is not classified reserved.
  "Name <user@example.net>",
];

let pass = 0, fail = 0;
for (const e of reserved) {
  if (isReservedRecipient(e) && reservedDomainOf(e)) { pass++; }
  else { fail++; console.error(`FAIL expected reserved: ${e}`); }
}
for (const e of allowed) {
  if (!isReservedRecipient(e) && reservedDomainOf(e) === null) { pass++; }
  else { fail++; console.error(`FAIL expected allowed: ${e}`); }
}
console.log(`reserved.test: ${pass} passed, ${fail} failed`);
process.exit(fail ? 1 : 0);
