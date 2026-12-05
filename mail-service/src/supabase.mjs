import { readFileSync } from "node:fs";

export function loadConfig() {
  const url = process.env.SUPABASE_URL;
  const serviceKey = process.env.SUPABASE_SERVICE_ROLE_KEY;
  if (!url || !serviceKey) throw new Error("SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY are required");
  let smtpPass = process.env.ZOHO_SMTP_PASS || "";
  if (!smtpPass && process.env.ZOHO_SMTP_PASS_FILE) {
    smtpPass = readFileSync(process.env.ZOHO_SMTP_PASS_FILE, "utf8").trim();
  }
  const smtpUser = process.env.ZOHO_SMTP_USER || "no-reply@novamail.store";
  if (!smtpPass) throw new Error("ZOHO_SMTP_PASS or ZOHO_SMTP_PASS_FILE is required");

  // SENDER POOL (owner order 2026-10-26): platform mail must never depend
  // on ONE sending address again. MAIL_SENDERS is a comma list of
  //   fromAddress|authUser|passFile[|smtpHost][|flags]
  // entries; several fromAddresses may share one authUser (Zoho aliases —
  // the alias must belong to the authUser or Zoho refuses the envelope).
  // smtpHost defaults to smtp.zoho.com; the ZeptoMail primary entry sets
  // smtp.zeptomail.com plus the flag "providerall" (ANY error from that
  // transport is a provider event — park + fail over — never a message
  // failure, because ZeptoMail's SMTP refusals are account/rate events,
  // not per-message verdicts on our platform-generated content).
  // Without MAIL_SENDERS, the pool is the single legacy sender.
  const senders = [];
  const rawPool = process.env.MAIL_SENDERS || "";
  if (rawPool.trim()) {
    const passCache = new Map();
    for (const entry of rawPool.split(",").map((s) => s.trim()).filter(Boolean)) {
      const [from, authUser, passFile, host, flags] = entry.split("|").map((s) => (s || "").trim());
      if (!from || !authUser || !passFile) continue;
      if (!passCache.has(passFile)) {
        try { passCache.set(passFile, readFileSync(passFile, "utf8").trim()); } catch { passCache.set(passFile, ""); }
      }
      const pass = passCache.get(passFile);
      if (pass) senders.push({ from, authUser, pass, host: host || undefined, flags: flags || "" });
    }
  }
  if (!senders.length) senders.push({ from: smtpUser, authUser: smtpUser, pass: smtpPass });
  return { url: url.replace(/\/$/, ""), serviceKey, smtpUser, smtpPass, senders };
}

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

export class SupabaseAdmin {
  constructor(config) {
    this.url = config.url;
    this.key = config.serviceKey;
  }
  async request(path, { method = "GET", body, prefer } = {}) {
    let lastError;
    for (let attempt = 0; attempt < 4; attempt++) {
      try {
        const res = await fetch(`${this.url}/rest/v1/${path}`, {
          method,
          headers: {
            apikey: this.key,
            authorization: `Bearer ${this.key}`,
            "content-type": "application/json",
            ...(prefer ? { prefer } : {}),
          },
          body: body === undefined ? undefined : JSON.stringify(body),
          signal: AbortSignal.timeout(30000),
        });
        const text = await res.text();
        let data = null;
        try { data = text ? JSON.parse(text) : null; } catch { data = text; }
        if (!res.ok) {
          const error = new Error(data?.message || `Supabase request failed (${res.status})`);
          error.status = res.status;
          throw error;
        }
        return data;
      } catch (error) {
        lastError = error;
        if (error.status && error.status < 500) throw error;
        await sleep(400 * (attempt + 1));
      }
    }
    throw lastError;
  }
  list(path) { return this.request(path); }
  patch(path, body) { return this.request(path, { method: "PATCH", body }); }
}
