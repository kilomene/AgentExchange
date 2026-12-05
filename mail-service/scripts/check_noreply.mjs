// No-send status probe for the blocked no-reply@ mailbox: AUTH + MAIL
// FROM + RCPT, then RSET/QUIT before DATA. Zero messages sent. Prints
// exactly one line: "NOREPLY OK" or "NOREPLY REFUSED: <reason>".
import { readFileSync } from "node:fs";
import { verifySender } from "../src/smtp.mjs";
const pass = readFileSync(new URL("../../.smtp-pass", import.meta.url), "utf8").trim();
try {
  await verifySender({ user: "no-reply@novamail.store", pass, mailFrom: "no-reply@novamail.store", rcpt: "zad112911@gmail.com" });
  console.log("NOREPLY OK");
} catch (e) {
  console.log("NOREPLY REFUSED: " + String(e.message || e).slice(0, 140));
}
