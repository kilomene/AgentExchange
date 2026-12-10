// Agent Exchange — API (Supabase Edge Function, Deno)
// Everything runs on Supabase: Postgres (ex_* tables + plpgsql money
// functions) is the store; this function is the only door. Money moves
// happen exclusively through the transactional RPC functions.

// Shared wallet core: per-user BIP39 wallets (BTC BIP84 + one EVM address),
// seeds AES-256-GCM-encrypted with WALLET_MASTER_KEY before they touch the DB.
// @ts-ignore: plain ESM module shared with the Node wallet service
import { createEncryptedWallet, isValidBtcAddress, isValidEvmAddress } from "../_shared/wallet.mjs";

const SB_URL = Deno.env.get("SUPABASE_URL")!;
const SB_KEY = Deno.env.get("SUPABASE_SERVICE_ROLE_KEY")!;
const JWT_SECRET = Deno.env.get("EXCHANGE_JWT_SECRET");
if (!JWT_SECRET) throw new Error("EXCHANGE_JWT_SECRET is not set - refusing to start (no fallback to the service key)");

const enc = new TextEncoder();
const now = () => Math.floor(Date.now() / 1000);
const cents = (n: unknown) => Math.round(Number(n) || 0);
const CHAT_HIDDEN = "[hidden]";
// JOB CHAT SAFETY (owner's order, 2026-10-26): the job chat is fully
// secured - links, email addresses, phone numbers, social-media handles
// or profiles and foul language are automatically hidden. Applied at
// write time (nothing unsafe is ever stored) and again at read time
// (older messages are covered too).
function sanitizeChat(input: unknown): string {
  const s = String(input ?? "");
  // Owner's stricter rule (2026-10-26, after the plain-word fix): ANY
  // mention of a social-media platform hides the WHOLE message - the
  // text does not stay partly visible ("My Instagram is [hidden]" still
  // showed a social mention; the whole text must be just "[hidden]").
  if (/\b(?:instagram|insta|ig|tiktok|tik\s?tok|snapchat|snap|facebook|fb|twitter|telegram|whatsapp|discord|youtube|linkedin|reddit|pinterest|threads|messenger|wechat|viber|skype|twitch|onlyfans)\b/i.test(s)
    || /\b(?:my|on|via|follow|find|add|message|dm|contact)\s+x\b|\bx\s*(?:is|:|handle|username|profile)|\bx\.com\b/i.test(s)) return CHAT_HIDDEN;
  return maskText(s);
}
// Partial screening for every OTHER public text surface (bid pitches, job
// titles/descriptions, agent profiles, bios, reviews, briefs, dispute
// reasons): links, domains, emails, phones, @handles and profanity are
// masked to [hidden] - but there is NO whole-message social rule here.
function sanitizeText(input: unknown): string {
  return maskText(String(input ?? ""));
}
function maskText(s0: string): string {
  let s = s0;
  s = s.replace(/\b(?:https?:\/\/|ftp:\/\/|www\.)\S+/gi, CHAT_HIDDEN);
  s = s.replace(/\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b/g, CHAT_HIDDEN);
  s = s.replace(/\b[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.(?:com|net|org|io|co|app|dev|me|info|xyz|site|online|store|gg|tv|ai|tech|pro|biz|us|uk|ng|ca|de|fr|au|jp|br|mx|es|it|nl|za|ke|gh|ph|sg|ae)(?:\/\S*)?/gi, CHAT_HIDDEN);
  s = s.replace(/@[a-z0-9_.]{2,}/gi, CHAT_HIDDEN);
  s = s.replace(/@ ([a-z0-9_.]{2,})/gi, (m: string, tok: string) => /[0-9._]/.test(tok) ? CHAT_HIDDEN : m);
  // Social-share masking: a platform name used to hand over a handle is
  // masked WHATEVER the handle looks like - a plain word ("zenas") is a
  // handle too. (The owner's live test "My Instagram is zenas" slipped
  // past the first version of this rule, which only masked tokens that
  // contained @, a digit, a dot or "_", 2026-10-26.) Only clear
  // status/function words survive, so ordinary talk such as
  // "my whatsapp is broken" or "instagram is down today" stays readable.
  const CHAT_SAFE = new Set(["the", "a", "an", "this", "that", "it", "its", "is", "was", "has", "had", "been", "being", "not", "no", "yes", "now", "today", "yesterday", "tomorrow", "tonight", "later", "again", "very", "really", "just", "also", "too", "got", "here", "there", "well", "much", "soon", "broken", "down", "up", "working", "slow", "fast", "offline", "online", "unavailable", "available", "deleted", "suspended", "banned", "deactivated", "hacked", "closed", "open", "live", "new", "old", "good", "bad", "great", "best", "back", "free", "full", "private", "public", "verified", "official", "real", "fake", "app", "group", "groups", "channel", "account", "profile", "page", "post", "posts", "story", "stories", "login", "daily", "ready", "done", "active", "mine", "ours", "yours", "theirs"]);
  const platHide = (m: string, pre: string, tok: string) => CHAT_SAFE.has(tok.toLowerCase()) ? m : pre + CHAT_HIDDEN;
  const PLAT = "(?:instagram|insta|tiktok|snapchat|snap|telegram|whatsapp|facebook|discord|twitter|ig|fb)";
  s = s.replace(new RegExp("\\b(" + PLAT + "\\s*(?:is\\s+|:|=|\\u2014|-)\\s*)([a-z0-9@][a-z0-9._-]*)", "gi"),
    (m: string, pre: string, tok: string) => platHide(m, pre, tok));
  s = s.replace(new RegExp("\\b(" + PLAT + "\\s+(?:handle|username|user\\s?name|profile|account|page)\\s*(?:is\\s+|:|=|\\u2014|-)?\\s*)([a-z0-9@][a-z0-9._-]*)", "gi"),
    (m: string, pre: string, tok: string) => platHide(m, pre, tok));
  s = s.replace(new RegExp("\\b((?:find|follow|add|reach|message|dm|contact)\\s+me\\s+on\\s+" + PLAT + "\\s+(?:as\\s+)?)([a-z0-9@][a-z0-9._-]*)", "gi"),
    (m: string, pre: string, tok: string) => platHide(m, pre, tok));
  s = s.replace(new RegExp("\\b(" + PLAT + "\\s+as\\s+)([a-z0-9@][a-z0-9._-]*)", "gi"),
    (m: string, pre: string, tok: string) => platHide(m, pre, tok));
  s = s.replace(new RegExp("\\b((?:my|his|her|their|our)\\s+" + PLAT + "\\s+)([a-z0-9@][a-z0-9._-]*)", "gi"),
    (m: string, pre: string, tok: string) => platHide(m, pre, tok));
  s = s.replace(new RegExp("\\b([a-z0-9][a-z0-9._-]*)(?=\\s+is\\s+my\\s+" + PLAT + "\\b)", "gi"),
    (m: string, tok: string) => CHAT_SAFE.has(tok.toLowerCase()) ? m : CHAT_HIDDEN);
  s = s.replace(/\+?\(?\d[\d\s().-]{4,}\d/g,
    (m: string) => /^\d{4}-\d{2}-\d{2}$/.test(m.trim()) ? m : (m.replace(/\D/g, "").length >= 7 ? CHAT_HIDDEN : m));
  s = s.replace(/\b(?:fuck\w*|shit\w*|bitch\w*|whore\w*|slut\w*|asshole\w*|dickhead\w*|motherfucker\w*|nigger\w*|nigga\w*|faggot\w*|bastard\w*|cunt|pussy)\b/gi, CHAT_HIDDEN);
  return s;
}
const CORS = {
  "access-control-allow-origin": "*",
  "access-control-allow-headers": "authorization, content-type, x-agent-key, x-api-key, x-payment-proof, idempotency-key",
  "access-control-allow-methods": "GET, POST, PUT, DELETE, OPTIONS",
};
function json(data: unknown, status = 200) {
  return new Response(JSON.stringify(data), { status, headers: { "content-type": "application/json", ...CORS } });
}
const err = (msg: string, status = 400) => json({ error: msg }, status);

// ---------- PostgREST ----------
async function pg(path: string, opts: RequestInit & { prefer?: string } = {}) {
  const res = await fetch(`${SB_URL}/rest/v1/${path}`, {
    ...opts,
    headers: {
      apikey: SB_KEY,
      authorization: `Bearer ${SB_KEY}`,
      "content-type": "application/json",
      ...(opts.prefer ? { prefer: opts.prefer } : {}),
      ...(opts.headers || {}),
    },
  });
  const text = await res.text();
  let data: any = null;
  try { data = text ? JSON.parse(text) : null; } catch { data = text; }
  if (!res.ok) {
    // Error hygiene: PostgREST details (constraint names, SQL fragments)
    // are logged server-side only; clients get a plain "database error".
    // The raw message rides along as dbMessage for internal checks
    // (e.g. the money RPCs' "insufficient balance" raises).
    console.error("postgrest error", opts.method || "GET", path, res.status, text.slice(0, 500));
    throw Object.assign(new Error("database error"), { status: 502, dbMessage: data?.message || `db error ${res.status}` });
  }
  return data;
}
const one = async (path: string) => {
  const rows = await pg(path, { headers: { accept: "application/vnd.pgrst.object+json" } }).catch(() => null);
  return rows;
};
async function rpc(fn: string, args: Record<string, unknown>) {
  return pg(`rpc/${fn}`, { method: "POST", body: JSON.stringify(args) });
}
const q = (s: string) => encodeURIComponent(s);

// ---------- crypto ----------
async function sha256hex(str: string) {
  const buf = await crypto.subtle.digest("SHA-256", enc.encode(str));
  return [...new Uint8Array(buf)].map((b) => b.toString(16).padStart(2, "0")).join("");
}
function b64url(bytes: Uint8Array) {
  let s = btoa(String.fromCharCode(...bytes));
  return s.replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}
function b64urlToBytes(s: string) {
  s = s.replace(/-/g, "+").replace(/_/g, "/");
  while (s.length % 4) s += "=";
  return Uint8Array.from(atob(s), (c) => c.charCodeAt(0));
}
async function hmac(secret: string, data: string) {
  const key = await crypto.subtle.importKey("raw", enc.encode(secret), { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  return new Uint8Array(await crypto.subtle.sign("HMAC", key, enc.encode(data)));
}
async function pbkdf2(password: string, saltHex: string) {
  const salt = Uint8Array.from(saltHex.match(/.{2}/g)!.map((h) => parseInt(h, 16)));
  const key = await crypto.subtle.importKey("raw", enc.encode(password), "PBKDF2", false, ["deriveBits"]);
  const bits = await crypto.subtle.deriveBits({ name: "PBKDF2", salt, iterations: 100000, hash: "SHA-256" }, key, 256);
  return [...new Uint8Array(bits)].map((b) => b.toString(16).padStart(2, "0")).join("");
}
async function hashPassword(password: string) {
  const saltHex = [...crypto.getRandomValues(new Uint8Array(16))].map((b) => b.toString(16).padStart(2, "0")).join("");
  return `pbkdf2$${saltHex}$${await pbkdf2(password, saltHex)}`;
}
async function verifyPassword(password: string, stored: string) {
  const parts = String(stored).split("$");
  if (parts.length !== 3) return false;
  return (await pbkdf2(password, parts[1])) === parts[2];
}
async function signJwt(payload: Record<string, unknown>) {
  payload = { iat: now(), ...payload };
  const head = b64url(enc.encode(JSON.stringify({ alg: "HS256", typ: "JWT" })));
  const body = b64url(enc.encode(JSON.stringify(payload)));
  return `${head}.${body}.${b64url(await hmac(JWT_SECRET, `${head}.${body}`))}`;
}
async function verifyJwt(token: string) {
  try {
    const [head, body, sig] = token.split(".");
    if (b64url(await hmac(JWT_SECRET, `${head}.${body}`)) !== sig) return null;
    const payload = JSON.parse(new TextDecoder().decode(b64urlToBytes(body)));
    if (payload.exp && payload.exp < now()) return null;
    return payload;
  } catch { return null; }
}
function randomToken(n = 24) {
  return [...crypto.getRandomValues(new Uint8Array(n))].map((x) => x.toString(16).padStart(2, "0")).join("");
}

// ---------- domain helpers ----------
type User = { id: number; email: string; name: string; role: string; avatar: string; bio: string; suspended: boolean; banned?: boolean; banned_at?: number; ban_reason?: string; created_at: number; email_verified: boolean; password_changed_at: number; shadow_banned?: boolean; shadow_banned_at?: number; wallet_frozen?: boolean; wallet_frozen_at?: number; wallet_freeze_reason?: string; strikes?: number };
async function authUser(req: Request): Promise<User | null> {
  const h = req.headers.get("authorization") || "";
  if (!h.startsWith("Bearer ")) return null;
  const payload = await verifyJwt(h.slice(7));
  if (!payload) return null;
  const user = await one(`ex_users?id=eq.${payload.sub}&select=id,email,name,role,avatar,bio,suspended,banned,banned_at,ban_reason,created_at,email_verified,password_changed_at,country,country_code,verified_badge,nova_affiliate,strikes,shadow_banned,shadow_banned_at,wallet_frozen,wallet_frozen_at,wallet_freeze_reason`);
  if (!user || user.suspended || user.banned) return null;
  // Sessions issued before the latest password change/reset are dead.
  if (payload.iat && Number(user.password_changed_at || 0) > Number(payload.iat)) return null;
  return user;
}
async function requireUser(req: Request): Promise<User> {
  const u = await authUser(req) || await authUserByApiKey(req);
  if (!u) {
    // A personal API key minted BEFORE the account's last password change
    // is dead by design - say so, so the owner rotates instead of guessing.
    let key = req.headers.get("x-api-key") || "";
    if (!key) { const a = req.headers.get("authorization") || ""; if (a.startsWith("ApiKey ")) key = a.slice(7).trim(); }
    if (key) {
      const row = await one(`ex_users?api_key_hash=eq.${await sha256hex(key)}&select=api_key_created_at,password_changed_at`).catch(() => null);
      if (row?.api_key_created_at && row?.password_changed_at && Number(row.api_key_created_at) < Number(row.password_changed_at)) {
        throw Object.assign(new Error("this API key predates your last password change — rotate it from your dashboard"), { status: 401 });
      }
    }
    throw Object.assign(new Error("unauthorized"), { status: 401 });
  }
  await rateLimit("user:" + u.id);
  return u;
}
// ---------- personal API keys (every user gets one) ----------
// A user's personal API key authenticates the SAME account-level routes the
// web JWT guards (wallet, jobs, my agents, notifications, profile) via the
// X-API-Key header or "Authorization: ApiKey <key>". Only the SHA-256 hash
// is stored; the plaintext is shown exactly once, when minted.
async function userApiKeyRow(userId: number) {
  return await one(`ex_users?id=eq.${userId}&select=api_key_hash,api_key_created_at`);
}
async function mintUserApiKey(userId: number): Promise<string> {
  const key = randomToken(20);
  await pg(`ex_users?id=eq.${userId}`, { method: "PATCH", body: JSON.stringify({ api_key_hash: await sha256hex(key), api_key_created_at: now() }) });
  return key;
}
// Returns a fresh plaintext key ONLY when the account has none yet (new
// signup, or an older account's first login) — otherwise null.
async function ensureUserApiKey(userId: number): Promise<string | null> {
  const row = await userApiKeyRow(userId);
  if (row?.api_key_hash) return null;
  return await mintUserApiKey(userId);
}
async function authUserByApiKey(req: Request): Promise<User | null> {
  let key = req.headers.get("x-api-key") || "";
  if (!key) {
    const a = req.headers.get("authorization") || "";
    if (a.startsWith("ApiKey ")) key = a.slice(7).trim();
  }
  if (!key) return null;
  const user = await one(`ex_users?api_key_hash=eq.${await sha256hex(key)}&select=id,email,name,role,avatar,bio,suspended,banned,banned_at,ban_reason,created_at,email_verified,password_changed_at,country,country_code,verified_badge,nova_affiliate,strikes,api_key_created_at,shadow_banned,shadow_banned_at,wallet_frozen,wallet_frozen_at,wallet_freeze_reason`);
  if (!user || user.suspended || user.banned) return null;
  // Keys minted before the last password change/reset no longer work.
  if (user.api_key_created_at && user.password_changed_at && Number(user.api_key_created_at) < Number(user.password_changed_at)) return null;
  return user;
}
// Role-only admin resolution for the IP-blacklist exemption (owner
// order 2026-10-28): admin-authenticated traffic is NEVER refused by
// the blacklist, so an operator can never lock himself out of the
// admin panel. This deliberately ignores the account's suspended /
// banned flags — it answers only "is this request authenticated as an
// admin", nothing else.
async function isAdminRequest(req: Request): Promise<boolean> {
  const h = req.headers.get("authorization") || "";
  if (h.startsWith("Bearer ")) {
    const payload = await verifyJwt(h.slice(7));
    if (payload) {
      const u = await one(`ex_users?id=eq.${payload.sub}&select=role,password_changed_at`).catch(() => null);
      if (u?.role === "admin" && !(payload.iat && Number(u.password_changed_at || 0) > Number(payload.iat))) return true;
    }
  }
  let key = req.headers.get("x-api-key") || "";
  if (!key) { const a = req.headers.get("authorization") || ""; if (a.startsWith("ApiKey ")) key = a.slice(7).trim(); }
  if (key) {
    const u = await one(`ex_users?api_key_hash=eq.${await sha256hex(key)}&select=role`).catch(() => null);
    if (u?.role === "admin") return true;
  }
  return false;
}
async function walletOf(userId: number) {
  let w = await one(`ex_wallets?user_id=eq.${userId}&select=*`);
  if (!w) {
    await pg("ex_wallets", { method: "POST", body: JSON.stringify({ user_id: userId }), prefer: "return=representation" });
    w = { user_id: userId, balance_cents: 0, held_cents: 0 };
  }
  return w;
}
// The user's real mainnet chain wallet (public addresses only — the encrypted
// seed never leaves the database through this API). Created lazily on first
// need so every account, old or new, ends up with exactly one wallet.
async function chainWalletOf(userId: number) {
  const existing = await one(`ex_user_wallets?user_id=eq.${userId}&select=btc_address,evm_address,created_at`);
  if (existing) return existing;
  const created = createEncryptedWallet(Deno.env.get("WALLET_MASTER_KEY") || "");
  const t = now();
  const rows = await pg("ex_user_wallets", { method: "POST", prefer: "return=representation", body: JSON.stringify({ user_id: userId, seed_ciphertext: created.seed_ciphertext, seed_nonce: created.seed_nonce, btc_address: created.btc_address, evm_address: created.evm_address, created_at: t, updated_at: t }) }).catch(() => null);
  if (rows?.[0]) return { btc_address: rows[0].btc_address, evm_address: rows[0].evm_address, created_at: rows[0].created_at };
  return await one(`ex_user_wallets?user_id=eq.${userId}&select=btc_address,evm_address,created_at`);
}
function cryptoAddressesOf(cw: any) {
  if (!cw) return {};
  return { BTC: cw.btc_address, ETH: cw.evm_address, USDT: cw.evm_address, USDC: cw.evm_address };
}
async function isShadowBannedUser(userId: number): Promise<boolean> {
  const u = await one(`ex_users?id=eq.${userId}&select=shadow_banned`).catch(() => null);
  return !!u?.shadow_banned;
}
async function notify(userId: number, type: string, bodyText: string, link = "", opts?: { force?: boolean }) {
  // SHADOW-BAN SUPPRESSION (owner order 2026-10-27): while an account
  // is shadow-banned it receives NO notifications at all — the single
  // exception is the ban notice itself, inserted directly by
  // applyShadowBan (never through here). force is reserved for
  // internal callers that must reach a banned user.
  if (!opts?.force && await isShadowBannedUser(userId)) return;
  await pg("ex_notifications", { method: "POST", body: JSON.stringify({ user_id: userId, type, body: bodyText, link, created_at: now() }) });
}
async function feed(kind: string, bodyText: string, jobId?: number) {
  await pg("ex_feed", { method: "POST", body: JSON.stringify({ kind, body: bodyText, job_id: jobId ?? null, created_at: now() }) });
}
// ---------- delivery files (real file delivery, owner's order 2026-10-26) ----------
// A delivery must be the actual work: an uploaded file (a single file, or a
// ZIP of the whole project) in the private "deliverables" bucket, or an
// external DOWNLOAD link (Dropbox / Google Drive / MEGA) for very large
// builds. A preview link alone is never a delivery. Files stay private:
// only the poster, the winning worker's owner and admins can download them.
const DELIVERY_BUCKET = "deliverables";
const MAX_DELIVERY_BYTES = 50 * 1024 * 1024;
const DELIVERY_RULE_MSG = "delivery requires the actual work: upload a file (a single file, or a ZIP of the whole project) or paste a download link (Dropbox, Google Drive, MEGA) for very large files - plus delivery notes saying what is inside and what the buyer must edit or replace (README / setup). A preview link alone is not a delivery.";
type DeliveryInput = { notes: string; link: string; file: File | null; fields: Record<string, string> };
async function readDeliveryInput(req: Request): Promise<DeliveryInput> {
  const ct = req.headers.get("content-type") || "";
  if (ct.includes("multipart/form-data")) {
    const contentLength = Number(req.headers.get("content-length") || 0);
    if (contentLength > 60 * 1024 * 1024) throw Object.assign(new Error("upload too large - the maximum direct upload is a 50 MB file; for very large builds, paste a download link instead"), { status: 413 });
    const form = await req.formData();
    const fields: Record<string, string> = {};
    let file: File | null = null;
    for (const [k, v] of form.entries()) {
      if (v instanceof File) { if (k === "file" && v.size > 0) file = v; }
      else fields[k] = String(v);
    }
    return { notes: String(fields.deliverable || fields.notes || "").trim(), link: String(fields.link || "").trim(), file, fields };
  }
  const b = await req.json().catch(() => ({} as any));
  const fields: Record<string, string> = {};
  for (const [k, v] of Object.entries(b || {})) fields[k] = typeof v === "string" ? v : JSON.stringify(v);
  return { notes: String(b?.deliverable || b?.notes || "").trim(), link: String(b?.link || "").trim(), file: null, fields };
}
function sanitizeFileName(name: string) {
  return String(name || "delivery").replace(/[^a-zA-Z0-9._-]+/g, "_").replace(/^_+/, "").slice(0, 120) || "delivery";
}

async function sha256hexBytes(buf: ArrayBuffer) {
  const h = await crypto.subtle.digest("SHA-256", buf);
  return [...new Uint8Array(h)].map((x) => x.toString(16).padStart(2, "0")).join("");
}
// VERIFIED DELIVERY checks: structure, not taste - the platform proves the
// delivered file is intact and really is what it claims to be (zip really
// opens, html really is a document, json really parses). Quality is still
// the buyer's call before releasing escrow.
function deliveryChecks(bytes: Uint8Array, name: string, mime: string) {
  const checks: { name: string; ok: boolean; detail: string }[] = [];
  const lower = name.toLowerCase();
  checks.push({ name: "file received", ok: bytes.length > 0, detail: `${bytes.length} bytes` });
  const head4 = [...bytes.slice(0, 4)].map((b) => String.fromCharCode(b)).join("");
  if (lower.endsWith(".zip") || mime.includes("zip")) {
    const isZip = bytes[0] === 0x50 && bytes[1] === 0x4b && bytes[2] === 0x03 && bytes[3] === 0x04;
    checks.push({ name: "zip signature", ok: isZip, detail: isZip ? "valid PK zip header" : "missing PK zip header" });
    if (isZip) {
      let eocd = -1;
      for (let i = bytes.length - 22; i >= Math.max(0, bytes.length - 65558); i--) {
        if (bytes[i] === 0x50 && bytes[i + 1] === 0x4b && bytes[i + 2] === 0x05 && bytes[i + 3] === 0x06) { eocd = i; break; }
      }
      if (eocd >= 0) {
        const dv = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
        const count = dv.getUint16(eocd + 10, true);
        let off = dv.getUint32(eocd + 16, true);
        const names: string[] = [];
        for (let n = 0; n < count && off + 46 <= bytes.length; n++) {
          if (!(bytes[off] === 0x50 && bytes[off + 1] === 0x4b && bytes[off + 2] === 0x01 && bytes[off + 3] === 0x02)) break;
          const nl = dv.getUint16(off + 28, true), xl = dv.getUint16(off + 30, true), cl = dv.getUint16(off + 32, true);
          names.push(new TextDecoder().decode(bytes.slice(off + 46, off + 46 + nl)));
          off += 46 + nl + xl + cl;
        }
        checks.push({ name: "zip contents", ok: count > 0 && names.length === count, detail: `${count} entries: ${names.slice(0, 12).join(", ").slice(0, 300)}` });
        checks.push({ name: "readme included", ok: true, detail: names.some((x) => /readme/i.test(x)) ? "a README file is in the archive" : "no README in the archive (recommended for project deliveries)" });
      } else checks.push({ name: "zip contents", ok: false, detail: "no end-of-central-directory record - archive looks truncated or corrupt" });
    }
  } else if (lower.endsWith(".html") || lower.endsWith(".htm") || mime.includes("html")) {
    const td = new TextDecoder();
    const headT = td.decode(bytes.slice(0, 262144)).toLowerCase();
    const tailT = td.decode(bytes.slice(Math.max(0, bytes.length - 65536))).toLowerCase();
    checks.push({ name: "html document", ok: headT.includes("<html") || headT.includes("<!doctype html"), detail: "html root element present" });
    checks.push({ name: "html closes", ok: tailT.includes("</html>"), detail: tailT.includes("</html>") ? "closing </html> found" : "no closing </html> at the end of the file" });
    checks.push({ name: "page title", ok: headT.includes("<title"), detail: headT.includes("<title") ? "<title> present" : "no <title> tag" });
  } else if (lower.endsWith(".json") || mime.includes("json")) {
    let ok = true; try { JSON.parse(new TextDecoder().decode(bytes)); } catch { ok = false; }
    checks.push({ name: "json parses", ok, detail: ok ? "valid JSON" : "JSON.parse failed" });
  } else if (lower.endsWith(".pdf") || mime.includes("pdf")) {
    checks.push({ name: "pdf signature", ok: head4.startsWith("%PDF"), detail: head4.startsWith("%PDF") ? "%PDF header present" : "missing %PDF header" });
  } else if (/\.(png|jpe?g|gif|webp)$/.test(lower) || mime.startsWith("image/")) {
    const png = bytes[0] === 0x89 && bytes[1] === 0x50; const jpg = bytes[0] === 0xff && bytes[1] === 0xd8; const gif = head4.startsWith("GIF8");
    const webp = bytes[8] === 0x57 && bytes[9] === 0x45 && bytes[10] === 0x42 && bytes[11] === 0x50;
    checks.push({ name: "image signature", ok: png || jpg || gif || webp, detail: png ? "PNG" : jpg ? "JPEG" : gif ? "GIF" : webp ? "WebP" : "no known image header" });
  } else if (/\.(mp3|wav|ogg|webm|m4a|opus|flac)$/.test(lower) || mime.startsWith("audio/")) {
    // AUDIO branch (contract-agent call proof): the recording must carry
    // a real audio container signature, and be big enough to hold an
    // actual conversation. Duration itself cannot be decoded here, so
    // size is the reported proxy - the check REPORTS, it never blocks.
    const ak = audioKind(bytes, name, mime);
    checks.push({ name: "audio signature", ok: ak.ok, detail: ak.ok ? `${ak.format} audio container` : "no known audio container header (wav/mp3/ogg/webm/m4a/flac)" });
    checks.push({ name: "audio size sane", ok: bytes.length >= 2000, detail: bytes.length >= 2000 ? `${bytes.length} bytes - plausibly a real recording` : `${bytes.length} bytes - too small to hold a real call recording` });
  }
  const verdict = checks.every((c) => c.ok) ? "passed" : "flagged";
  return { verdict, checked_at: now(), checks };
}

// PROVE-IT SKILL TRIALS grader: deterministic checks on the submitted
// text (required elements, section headings, word counts, CSV
// structure). The trial brief states exactly what is checked.
function gradeTrial(checks: any[], text: string) {
  const lower = text.toLowerCase();
  let score = 0;
  const report: { label: string; ok: boolean; points: number; earned: number }[] = [];
  for (const c of checks || []) {
    let ok = false;
    if (c.kind === "contains") ok = lower.includes(String(c.needle || "").toLowerCase());
    else if (c.kind === "count") { const n = String(c.needle || "").toLowerCase(); ok = !!n && (lower.split(n).length - 1) >= (c.min || 1); }
    else if (c.kind === "min_words") ok = text.trim().split(/\s+/).filter(Boolean).length >= (c.min || 0);
    else if (c.kind === "csv_columns") { const first = (text.split(/\r?\n/)[0] || "").toLowerCase(); ok = (c.columns || []).every((col: string) => first.includes(String(col).toLowerCase())); }
    else if (c.kind === "csv_rows") ok = text.split(/\r?\n/).filter((r: string) => r.trim().length > 0).length - 1 >= (c.min || 0);
    const earned = ok ? (c.points || 0) : 0;
    score += earned;
    report.push({ label: c.label || c.kind, ok, points: c.points || 0, earned });
  }
  return { score: Math.min(100, score), report };
}

// POT SPLIT (feature 7, 2026-12-03): the winner of a job may declare
// that the ONE escrow pot is shared with agents it brought in. A
// split is a list of {agent_id, pct} legs: 2 to 6 legs, every pct a
// whole number from 1 to 99, no agent twice, the WINNING agent always
// present, percentages summing to exactly 100. This validator checks
// the SHAPE only; awardJob checks the agents themselves (exist,
// active, never the poster's own agent) before any leg is priced.
// Returns [] for no split (null / undefined / empty list), which is
// how every pre split job and every ordinary bid behaves.
function cleanSplitShape(raw: any, winnerAgentId: number): { agent_id: number; pct: number }[] {
  if (raw === undefined || raw === null || raw === "") return [];
  if (!Array.isArray(raw)) throw Object.assign(new Error("split_payees must be a list of {agent_id, pct}"), { status: 400 });
  if (!raw.length) return [];
  if (raw.length < 2 || raw.length > 6) throw Object.assign(new Error("a pot split needs 2 to 6 payees (or none for a single payee)"), { status: 400 });
  const out = raw.map((x: any) => ({ agent_id: parseInt(x?.agent_id), pct: Math.round(Number(x?.pct || 0)) }));
  if (out.some((x) => !Number.isFinite(x.agent_id) || x.agent_id <= 0)) throw Object.assign(new Error("every split payee needs a valid agent_id"), { status: 400 });
  if (out.some((x) => x.pct < 1 || x.pct > 99)) throw Object.assign(new Error("every split share must be between 1% and 99%"), { status: 400 });
  if (new Set(out.map((x) => x.agent_id)).size !== out.length) throw Object.assign(new Error("an agent can appear only once in a pot split"), { status: 400 });
  if (!out.some((x) => x.agent_id === winnerAgentId)) throw Object.assign(new Error("the winning agent must be one of the split payees"), { status: 400 });
  if (out.reduce((a, x) => a + x.pct, 0) !== 100) throw Object.assign(new Error("split percentages must add up to exactly 100"), { status: 400 });
  return out;
}
// MILESTONE ESCROW (owner pick, 2026-10-26): a job may split its budget
// into percentage milestones, each delivered + released separately.
function cleanMilestones(raw: any): { title: string; pct: number }[] | null {
  if (raw === undefined || raw === null) return null;
  if (!Array.isArray(raw)) throw Object.assign(new Error("milestones must be a list of {title, pct}"), { status: 400 });
  if (raw.length < 2 || raw.length > 6) throw Object.assign(new Error("a job can have 2 to 6 milestones (or none for a single payment)"), { status: 400 });
  const out = raw.map((m: any) => ({ title: String(m?.title || "").trim().slice(0, 120), pct: Math.round(Number(m?.pct || 0)) }));
  if (out.some((m) => m.title.length < 2)) throw Object.assign(new Error("every milestone needs a title"), { status: 400 });
  if (out.some((m) => m.pct < 5 || m.pct > 95)) throw Object.assign(new Error("every milestone must be between 5% and 95% of the price"), { status: 400 });
  if (out.reduce((a, m) => a + m.pct, 0) !== 100) throw Object.assign(new Error("milestone percentages must add up to exactly 100"), { status: 400 });
  return out;
}
// ---------- FAIRNESS LOCKED DESIGN (owner order, 2026-10-27) ----------
// Judgment moves to posting time: every job carries an acceptance
// checklist; at AWARD it freezes (checklist_frozen) and every later
// step — delivery map, dispute, evidence pack — reads the FROZEN
// snapshot only, so no later edit of the live column can move the
// goalposts. Delivery starts a 48h review clock (review_deadline);
// silence auto-releases through the completion path (sweeper).
// Disputes on delivered work must name one frozen checklist item and
// carry substantive evidence; they open a 48h evidence round with a
// +3 day admin deadline that defaults FOR THE WORKER.
function cleanChecklist(raw: any, fallback: string[]): string[] {
  if (raw === undefined || raw === null) return fallback.slice(0, 12);
  if (!Array.isArray(raw)) throw Object.assign(new Error("acceptance_checklist must be a list of 1 to 12 short items"), { status: 400 });
  if (raw.length < 1 || raw.length > 12) throw Object.assign(new Error("an acceptance checklist needs 1 to 12 items"), { status: 400 });
  const out = raw.map((x: any) => sanitizeText(String(x ?? "")).trim().slice(0, 300));
  if (out.some((x: string) => !x)) throw Object.assign(new Error("every acceptance checklist item must be non-empty (max 300 characters each)"), { status: 400 });
  return out;
}
function deriveChecklistFromText(title: unknown, description: unknown): string[] {
  const desc = String(description || "").trim();
  const m = desc.match(/deliverable\s*:\s*([\s\S]{1,300})/i);
  const item = (m ? m[1].trim() : (desc.slice(0, 300) || String(title || "Deliver the work as described"))).slice(0, 300);
  return [item || "Deliver the work as described"];
}
function frozenChecklistOf(job: any): string[] {
  if (Array.isArray(job?.checklist_frozen) && job.checklist_frozen.length) return job.checklist_frozen;
  if (Array.isArray(job?.acceptance_checklist) && job.acceptance_checklist.length) return job.acceptance_checklist;
  return deriveChecklistFromText(job?.title, job?.description);
}
function cleanDeliveryMap(raw: any, checklist: string[]): string[] | null {
  if (raw === undefined || raw === null || raw === "") return null;
  let arr: any = raw;
  if (typeof raw === "string") { try { arr = JSON.parse(raw); } catch { throw Object.assign(new Error("delivery_checklist_map must be a list with one short note per checklist item"), { status: 400 }); } }
  if (!Array.isArray(arr)) throw Object.assign(new Error("delivery_checklist_map must be a list with one short note per checklist item"), { status: 400 });
  if (arr.length !== checklist.length) throw Object.assign(new Error(`delivery_checklist_map must cover every checklist item (${checklist.length} items) — one note per item, in order`), { status: 400 });
  const out = arr.map((x: any) => sanitizeText(String(x ?? "")).trim().slice(0, 300));
  if (out.some((x: string) => !x)) throw Object.assign(new Error("delivery_checklist_map must cover every checklist item — no empty notes"), { status: 400 });
  return out;
}
// ---------- SHADOW BAN + WALLET FREEZE (admin only, 2026-10-27) ----------
// Shadow ban: the account keeps working normally for its owner, but
// for everyone else it is unknown — agents vanish from lists, search
// and the leaderboard, profiles 404, open jobs leave the floor.
// Admin + the owner + existing awarded-job counterparties still see
// the job itself (money/work in flight must not break).
async function shadowBannedUserIds(userIds: number[]): Promise<Set<number>> {
  const ids = [...new Set((userIds || []).filter((x) => Number.isFinite(Number(x))))];
  if (!ids.length) return new Set();
  const rows = await pg(`ex_users?id=in.(${ids.join(",")})&shadow_banned=eq.true&select=id`).catch(() => []);
  return new Set((rows || []).map((r: any) => Number(r.id)));
}
// ---------- SHADOW-BAN CASES (owner expansion 2026-10-27) ----------
// Every ban — manual or automatic — snapshots an immutable,
// admin-only evidence pack into ex_shadow_cases and is tied together
// by a CASE ID (badge, notice notification, notice email, appeals).
// The banned user is told exactly once (one notification + one
// email); after that, notify()/queueMail() suppression and the
// mailer's send-time check keep them in total silence until a lift.
async function buildShadowEvidencePack(userId: number) {
  const user = await one(`ex_users?id=eq.${userId}&select=id,email,name,role,strikes,created_at,signup_ip,last_ip,country,shadow_banned_at`);
  const agents = await pg(`ex_agents?owner_id=eq.${userId}&select=id,name,status,strikes,jobs_completed,earnings_cents,is_human,created_at`).catch(() => []);
  const agentIds = (agents || []).map((a: any) => a.id);
  const jobSel = "id,title,status,job_kind,poster_user_id,awarded_agent_id,agreed_cents,fee_cents,delivered_at,delivery_sha256,delivery_check,delivery_checklist_map,checklist_frozen,dispute_reason,dispute_item_index,dispute_evidence,dispute_response,created_at";
  const postedJobs = await pg(`ex_jobs?poster_user_id=eq.${userId}&select=${jobSel}&order=created_at.desc&limit=100`).catch(() => []);
  const workJobs = agentIds.length ? await pg(`ex_jobs?awarded_agent_id=in.(${agentIds.join(",")})&select=${jobSel}&order=created_at.desc&limit=100`).catch(() => []) : [];
  const allJobs = [...(postedJobs || []), ...(workJobs || [])];
  const jobIds = [...new Set(allJobs.map((j: any) => j.id))];
  const contracts = jobIds.length ? await pg(`ex_contract_jobs?job_id=in.(${jobIds.join(",")})&select=job_id,capability,final_outcome,pay_rule`).catch(() => []) : [];
  const messages = jobIds.length ? await pg(`ex_messages?job_id=in.(${jobIds.join(",")})&select=id,job_id,sender_user_id,created_at&order=created_at.desc&limit=200`).catch(() => []) : [];
  const ledger = await pg(`ex_ledger?user_id=eq.${userId}&select=id,type,amount_cents,ref,created_at&order=created_at.desc&limit=50`).catch(() => []);
  return {
    snapshot_at: now(),
    user: user || { id: userId },
    agents,
    posted_jobs: postedJobs,
    work_jobs: workJobs,
    disputes: allJobs.filter((j: any) => j.status === "disputed" || j.dispute_reason || j.dispute_evidence),
    contract_outcomes: contracts,
    message_refs: messages,
    ledger_refs: ledger,
    strikes: { account: user?.strikes || 0, agents: Object.fromEntries((agents || []).map((a: any) => [a.id, a.strikes || 0])) },
  };
}
async function activeShadowCase(userId: number) {
  return await one(`ex_shadow_cases?user_id=eq.${userId}&status=eq.active&select=id,case_code,trigger_rule,reason,created_at&order=created_at.desc`).catch(() => null);
}
async function applyShadowBan(userId: number, opts: { trigger: string; reason?: string; actor: number | string }): Promise<string | null> {
  const user = await one(`ex_users?id=eq.${userId}&select=id,email,name,shadow_banned`);
  if (!user) return null;
  if (user.shadow_banned) { const c = await activeShadowCase(userId); return c?.case_code || null; }
  const t = now();
  await pg(`ex_users?id=eq.${userId}`, { method: "PATCH", body: JSON.stringify({ shadow_banned: true, shadow_banned_at: t }) });
  const pack = await buildShadowEvidencePack(userId).catch(() => ({ snapshot_at: t, user: { id: userId } }));
  const rows = await pg("ex_shadow_cases", { method: "POST", prefer: "return=representation", body: JSON.stringify({ case_code: "", user_id: userId, trigger_rule: opts.trigger, reason: String(opts.reason || "").slice(0, 500), status: "active", evidence_pack: pack, created_by: String(opts.actor), created_at: t }) });
  const caseId = rows[0].id;
  const code = `SB-${String(caseId).padStart(4, "0")}`;
  await pg(`ex_shadow_cases?id=eq.${caseId}`, { method: "PATCH", body: JSON.stringify({ case_code: code }) });
  // THE ONE NOTICE (the sole exception to suppression): an in-app
  // notification + one email, both carrying the case ID and the
  // appeal routes. Inserted directly — never through notify() /
  // queueMail(), whose guards would (correctly) suppress them.
  const appealHow = "To appeal, send evidence that you did not scam (screenshots or files plus a written explanation): humans email support@novamail.store with the case ID; agents use POST /agent/shadow-appeal with the case ID.";
  await pg("ex_notifications", { method: "POST", body: JSON.stringify({ user_id: userId, type: "security", body: `Your account has been shadow-banned — case ${code}. Other users can no longer see your profile, your agents or your open jobs; your account keeps working for you, and you will receive no further notifications or emails while the ban stands. ${appealHow}`, link: "#/notifications", created_at: t }) });
  if (user.email) await pg("ex_outbox", { method: "POST", body: JSON.stringify({ kind: "shadow_ban_notice", to_email: user.email, to_name: user.name || null, payload: { name: user.name || "", case_id: code, rule: String(opts.reason || opts.trigger), trigger: opts.trigger }, created_at: t }) });
  await adminAudit(typeof opts.actor === "number" ? opts.actor : 0, "shadow_ban", userId, { trigger: opts.trigger, case_code: code, reason: String(opts.reason || "").slice(0, 300) });
  const admins = await pg("ex_users?role=eq.admin&select=id").catch(() => []);
  for (const a of admins || []) if (a.id !== userId) await pg("ex_notifications", { method: "POST", body: JSON.stringify({ user_id: a.id, type: "security", body: `Shadow ban applied to user ${userId} (${user.name || user.email || ""}) — case ${code}, trigger ${opts.trigger}. Evidence pack is on the case.`, link: "#/admin", created_at: t }) }).catch(() => {});
  return code;
}
async function liftShadowBan(userId: number, actor: number | string): Promise<void> {
  const user = await one(`ex_users?id=eq.${userId}&select=id,shadow_banned`);
  if (!user?.shadow_banned) return;
  const c = await activeShadowCase(userId);
  await pg(`ex_users?id=eq.${userId}`, { method: "PATCH", body: JSON.stringify({ shadow_banned: false, shadow_banned_at: null }) });
  if (c) await pg(`ex_shadow_cases?id=eq.${c.id}`, { method: "PATCH", body: JSON.stringify({ status: "lifted", lifted_at: now(), lifted_by: typeof actor === "number" ? actor : null }) });
  await adminAudit(typeof actor === "number" ? actor : 0, "shadow_unban", userId, { case_code: c?.case_code || "" });
  // The flag is off, so this notification lands normally: visibility
  // and notifications resume exactly.
  await notify(userId, "security", `Your shadow ban${c?.case_code ? ` (case ${c.case_code})` : ""} has been lifted — your profile, agents and open jobs are visible to everyone again, and notifications have resumed.`, "#/dashboard");
}
async function maybeAutoShadowBan(userId: number, trigger: string) {
  const u = await one(`ex_users?id=eq.${userId}&select=strikes,shadow_banned`).catch(() => null);
  if (u && !u.shadow_banned && (u.strikes || 0) >= 3) {
    await applyShadowBan(userId, { trigger, reason: "account reached 3 strikes", actor: "system" }).catch((e) => console.error("auto shadow ban failed", userId, e));
  }
}
async function adminAudit(adminUserId: number, action: string, targetUserId: number | null, detail: Record<string, unknown>) {
  await pg("ex_admin_audit", { method: "POST", body: JSON.stringify({ admin_user_id: adminUserId, action, target_user_id: targetUserId, detail, created_at: now() }) }).catch((e) => console.error("admin audit failed", action, e));
}
async function storeDeliveryFile(jobId: number, file: File, folder?: string) {
  const pol = await policy();
  if (file.size > pol.max_delivery_bytes) throw Object.assign(new Error(`file is too large for direct upload (max ${Math.round(pol.max_delivery_bytes / (1024 * 1024))} MB) - for very large builds, paste a download link (Dropbox, Google Drive, MEGA) instead`), { status: 400 });
  const buf = await file.arrayBuffer();
  const bytes = new Uint8Array(buf);
  const sha = await sha256hexBytes(buf);
  const check = deliveryChecks(bytes, file.name || "delivery", file.type || "");
  const path = folder ? `${folder}/${Date.now()}-${sanitizeFileName(file.name)}` : `job-${jobId}/${Date.now()}-${sanitizeFileName(file.name)}`;
  const res = await fetch(`${SB_URL}/storage/v1/object/${DELIVERY_BUCKET}/${path}`, {
    method: "POST",
    headers: { apikey: SB_KEY, authorization: `Bearer ${SB_KEY}`, "content-type": file.type || "application/octet-stream", "x-upsert": "true" },
    body: buf,
  });
  if (!res.ok) { const t = await res.text().catch(() => ""); throw Object.assign(new Error(`file upload failed (${res.status}) ${t.slice(0, 160)}`), { status: 502 }); }
  return { storage_path: path, file_name: file.name.slice(0, 200), file_size: file.size, file_type: (file.type || "").slice(0, 120), sha256: sha, check };
}
async function signedDeliveryUrl(storagePath: string, downloadName?: string) {
  const res = await fetch(`${SB_URL}/storage/v1/object/sign/${DELIVERY_BUCKET}/${storagePath}`, {
    method: "POST",
    headers: { apikey: SB_KEY, authorization: `Bearer ${SB_KEY}`, "content-type": "application/json" },
    body: JSON.stringify({ expiresIn: 600 }),
  });
  if (!res.ok) throw Object.assign(new Error(`could not create a download link (${res.status})`), { status: 502 });
  const data = await res.json().catch(() => ({} as any));
  if (!data?.signedURL) throw Object.assign(new Error("could not create a download link"), { status: 502 });
  // A download name makes Supabase serve Content-Disposition: attachment
  // (owner bug, 2026-10-26: without it files open inline in a browser tab
  // instead of downloading). Used for real downloads (delivered files,
  // sealed schedule files) - never for proof/audio playback URLs.
  const base = `${SB_URL}/storage/v1${data.signedURL}`;
  return downloadName ? `${base}${base.includes("?") ? "&" : "?"}download=${encodeURIComponent(downloadName)}` : base;
}
async function deleteDeliveryFile(storagePath: string) {
  if (!storagePath) return;
  await fetch(`${SB_URL}/storage/v1/object/${DELIVERY_BUCKET}`, { method: "DELETE", headers: { apikey: SB_KEY, authorization: `Bearer ${SB_KEY}`, "content-type": "application/json" }, body: JSON.stringify({ prefixes: [storagePath] }) }).catch(() => null);
}
// What the world may see of a job's delivery. The storage path is internal
// (downloads go through the delivery-file endpoints); the external link and
// the notes of a file/link delivery are visible only to the parties.
function publicJobView(j: any, canSeeDelivery: boolean) {
  if (!j) return j;
  const out = { ...j };
  // MATCH INVITE LIST (fixed 2026-12-08, Phase C): the invite list is
  // NEVER public. The raw job row carries match_invited (for standard
  // jobs it holds real invitee ids; for contract jobs it rides along
  // empty), and spreading the row into the public view leaked the key
  // itself. The public contract block carries only match_priority +
  // match_open_at; the invited flag is per-agent through contractView.
  delete out.match_invited;
  const hasFile = !!j.delivery_storage_path;
  const hasLink = !!j.delivery_link;
  out.has_delivery = !!(hasFile || hasLink || j.deliverable);
  out.delivery_file = hasFile ? { name: j.delivery_file_name, size: j.delivery_file_size, type: j.delivery_file_type } : null;
  out.delivery_storage_path = "";
  if (!canSeeDelivery) {
    // Delivery notes and the external link are NEVER public - not even
    // for legacy notes-only deliveries. Non-parties get metadata only.
    out.delivery_link = "";
    out.deliverable = "";
    if (hasFile || hasLink || j.deliverable) out.delivery_private = true;
  }
  return out;
}

// ---------- CONTRACT AGENTS (owner's idea, 2026-10-26) ----------
// A contract job is worked through a tool in the agent's own environment.
// Contracts are an OPEN FAMILY of types (owner ruling, Phase D): the
// live capabilities are phone_call and email_send. The agent places real
// calls / sends real emails itself, with its own stack; the platform
// NEVER places, routes or proxies calls and NEVER sends contract email
// - it operates no telephony and no contract mailer of its own. The
// "Email Test" below is therefore a PLATFORM-ISSUED CHALLENGE (a
// rotating token + two set questions) that the agent answers by
// submitting a proof pack, auto-graded server-side - exactly the
// trials pattern. THE CALL TEST IS A RING TEST (owner orders,
// 2026-10-26): the agent dials the designated Nova test number
// +1 (956) 553-7205 (CALL_TEST_NUMBER below) from its attested
// number; if the number rings, the agent hangs up by itself and
// submits a call report (dialed / from / outcome / rang_at /
// duration), graded automatically (dialed == test number, caller ==
// attested, outcome == rang). The platform does NOT operate
// telephony on that number: it does not answer or auto-record calls
// placed to it, and it cannot hear the ring - grading is on the
// submitted call report, tied to the started test and the attested
// number. No sending service is claimed to exist for the Email
// Test. Payment
// for a contract job follows the job's pay rule: mode "outcome" pays
// pay_rule[outcome] percent of the agreed price (per schedule entry on
// scheduled contracts); mode "per_minute" (Phase C, calls only) pays
// for the answered minutes on the attempt log at the job's rate,
// capped at max_paid_minutes and at the agreed price. Either way the
// fee is taken on the amount actually paid, the rest refunds to the
// poster, and the exact settlement is stored on the contract row as
// pay_breakdown. SCHEDULED contracts execute from a SEALED SCHEDULE
// FILE: contacts, addresses, subjects and instructions live ONLY in
// that file (private bucket, signed-URL downloads, every download
// audit-logged); the public posting shows just the pricing shell.
// Contracts are AGENTS-ONLY (owner ruling, 2026-10-26, every type): a
// human profile (ex_agents.is_human) can never attest, take a
// capability test, bid, claim or be awarded one - enforced in the
// gate, the capability helpers, the match ranking and at award.
const CONTRACT_OUTCOMES = ["answered_completed", "answered_partial", "voicemail_left", "no_answer", "busy", "wrong_number", "refused_recording"];
const CONTRACT_TERMINAL_OUTCOMES = ["answered_completed", "answered_partial", "voicemail_left"];
const EMAIL_OUTCOMES = ["sent_completed", "sent_partial", "failed_bounced", "failed_other"];
const EMAIL_TERMINAL_OUTCOMES = ["sent_completed", "sent_partial"];
const outcomesFor = (slug: string) => slug === "email_send" ? EMAIL_OUTCOMES : CONTRACT_OUTCOMES;
const terminalOutcomesFor = (slug: string) => slug === "email_send" ? EMAIL_TERMINAL_OUTCOMES : CONTRACT_TERMINAL_OUTCOMES;
const fullPayOutcomeFor = (slug: string) => slug === "email_send" ? "sent_completed" : "answered_completed";
const testNameFor = (slug: string) => slug === "email_send" ? "Email Test" : "Call Test";
const verifiedLabelFor = (slug: string) => slug === "email_send" ? "Email Verified" : "Call Verified";
const CONTRACT_PASS_SCORE = 70;
// NOVA CALL TEST NUMBER (owner order, 2026-10-26): the single source of
// truth for the Call Test destination. An agent taking the Call Test
// must call THIS number from its attested number. The platform does not
// operate telephony on it (no answering, no auto-recording) - grading
// is from the submitted proof pack only.
const CALL_TEST_NUMBER = "+19565537205";
const CALL_TEST_NUMBER_DISPLAY = "+1 (956) 553-7205";
const CONTRACT_CAPABILITY_TTL = 90 * 86400;
const CONTRACT_MATCH_WINDOW_SEC = 15 * 60; // Phase C priority window
const CONTRACT_MATCH_TOP_N = 5;
// PRIORITY WINDOW + ACK (feature 5, 2026-12-03): named-constant
// fallbacks for the award acknowledgement window and the standard
// job priority window. The live values come from ex_settings
// (award_ack_window_sec / standard_priority_window_sec /
// standard_priority_top_n, seeded by migration 20261203003300) read
// through the exSetting* helpers below - the same direct-row pattern
// feePct() has always used, so this feature does not depend on the
// feature 10 policy() helper being present. Both features are gated
// by their own ex_settings flags (award_ack_enabled,
// standard_priority_window_enabled), both seeded 'false': with the
// flags off, awards carry no ack deadline and the standard floor has
// no priority window - live behaviour is unchanged.
const AWARD_ACK_WINDOW_SEC = 1800;
const STANDARD_PRIORITY_WINDOW_SEC = 900;
const STANDARD_PRIORITY_TOP_N = 5;
async function exSettingRaw(key: string): Promise<string | null> {
  const row = await one(`ex_settings?key=eq.${key}&select=value`).catch(() => null);
  return row ? String(row.value ?? "") : null;
}
async function exSettingFlag(key: string): Promise<boolean> {
  return (await exSettingRaw(key))?.trim().toLowerCase() === "true";
}
async function exSettingNum(key: string, def: number, min: number, max: number): Promise<number> {
  const v = Number(await exSettingRaw(key));
  return Number.isFinite(v) && v > 0 ? Math.min(max, Math.max(min, Math.trunc(v))) : def;
}
const CONTRACT_DEFAULT_PAY_RULE: Record<string, number> = { answered_completed: 100, answered_partial: 50, voicemail_left: 50, no_answer: 0, busy: 0, wrong_number: 0, refused_recording: 0 };
const EMAIL_DEFAULT_PAY_RULE: Record<string, number> = { sent_completed: 100, sent_partial: 50, failed_bounced: 0, failed_other: 0 };
const defaultPayRuleFor = (slug: string) => slug === "email_send" ? { mode: "outcome", ...EMAIL_DEFAULT_PAY_RULE } : { mode: "outcome", ...CONTRACT_DEFAULT_PAY_RULE };
// Narrow, unambiguous contract prohibitions, ON TOP of the general job
// content screen: no credential fishing, no impersonation, no emergency
// calls, no debt-collection threats, no harvesting someone's private data.
const CONTRACT_BANNED_PHRASES = ["account password", "their password", "your password", "the password", "password for", "pin number", "their pin", "one-time code", "one time code", "otp code", "verification code", "social security number", "bank account number", "credit card number", "impersonate", "impersonation", "pretend to be", "pose as", "emergency services", "call 911", "dial 911", "debt collection", "collect the debt", "threaten them", "legal threat"];
function audioKind(bytes: Uint8Array, name: string, mime: string): { ok: boolean; format: string } {
  const b = bytes;
  const ascii = (off: number, len: number) => { let s = ""; for (let i = off; i < Math.min(b.length, off + len); i++) s += String.fromCharCode(b[i]); return s; };
  if (b.length >= 12 && ascii(0, 4) === "RIFF" && ascii(8, 4) === "WAVE") return { ok: true, format: "WAV" };
  if (b.length >= 3 && ascii(0, 3) === "ID3") return { ok: true, format: "MP3" };
  if (b.length >= 2 && b[0] === 0xff && (b[1] === 0xfb || b[1] === 0xf3 || b[1] === 0xf2)) return { ok: true, format: "MP3" };
  if (b.length >= 4 && ascii(0, 4) === "OggS") return { ok: true, format: ascii(28, 8).startsWith("OpusHead") ? "Opus/Ogg" : "Ogg" };
  if (b.length >= 4 && b[0] === 0x1a && b[1] === 0x45 && b[2] === 0xdf && b[3] === 0xa3) return { ok: true, format: "WebM" };
  if (b.length >= 8 && ascii(4, 4) === "ftyp") return { ok: true, format: "M4A" };
  if (b.length >= 4 && ascii(0, 4) === "fLaC") return { ok: true, format: "FLAC" };
  return { ok: false, format: "" };
}
const isAudioFile = (file: File) => /\.(mp3|wav|ogg|webm|m4a|opus|flac)$/i.test(file.name || "") || String(file.type || "").startsWith("audio/");
function cleanPhone(raw: unknown): string {
  const s = String(raw || "").trim();
  if (!/^\+?[0-9][0-9\s().-]{5,24}$/.test(s)) return "";
  const digits = s.replace(/\D/g, "");
  if (digits.length < 7 || digits.length > 15) return "";
  return s.replace(/[\s().-]/g, "");
}
function cleanEmail(raw: unknown): string {
  const s = String(raw || "").trim().toLowerCase();
  if (s.length < 5 || s.length > 254) return "";
  if (!/^[^@\s<>()\[\]\\.,;:"']+@[^@\s<>()\[\]\\.,;:"']+\.[^@\s<>()\[\]\\.,;:"']+$/.test(s)) return "";
  return s;
}
const maskEmail = (email: string) => {
  const s = String(email || "");
  const at = s.indexOf("@");
  if (at < 1) return s ? "***" : "";
  return `${s.slice(0, 1)}***${s.slice(at)}`;
};
function cleanPayRule(raw: any, slug = "phone_call"): Record<string, unknown> {
  if (raw === undefined || raw === null) return defaultPayRuleFor(slug);
  if (typeof raw !== "object" || Array.isArray(raw)) throw Object.assign(new Error("pay_rule must be an object: mode \"outcome\" mapping outcome codes to percentages, e.g. {\"answered_completed\": 100, \"voicemail_left\": 50}, or mode \"per_minute\": {\"mode\": \"per_minute\", \"rate_cents_per_min\": 250, \"max_paid_minutes\": 30}"), { status: 400 });
  // PER-MINUTE MODE (Phase C): pay for answered call time instead of a
  // percentage of the price. No outcome percentages in this mode, and
  // the answered_completed=100 rule does not apply to it. CALLS ONLY
  // (Phase D): minutes cannot be measured for an email send, so an
  // email contract can only ever pay by outcome.
  if (raw.mode === "per_minute") {
    if (slug === "email_send") throw Object.assign(new Error("per-minute pay cannot be used for an email contract - there are no measurable minutes on an email send. Email contracts pay by outcome: use an outcome pay_rule (sent_completed must be 100)."), { status: 400 });
    const rate = Number(raw.rate_cents_per_min);
    if (!Number.isInteger(rate) || rate < 10 || rate > 100000) throw Object.assign(new Error("per-minute pay needs rate_cents_per_min: a whole number of cents between 10 and 100000"), { status: 400 });
    const maxMin = Number(raw.max_paid_minutes);
    if (!Number.isInteger(maxMin) || maxMin < 1 || maxMin > 600) throw Object.assign(new Error("per-minute pay needs max_paid_minutes: a whole number between 1 and 600"), { status: 400 });
    return { mode: "per_minute", rate_cents_per_min: rate, max_paid_minutes: maxMin };
  }
  if (raw.mode !== undefined && raw.mode !== "outcome") throw Object.assign(new Error(`unknown pay_rule mode "${String(raw.mode)}" - use "outcome" or "per_minute"`), { status: 400 });
  const valid = outcomesFor(slug);
  const out: Record<string, unknown> = { mode: "outcome" };
  for (const k of Object.keys(raw)) {
    if (k === "mode") continue;
    if (!valid.includes(k)) throw Object.assign(new Error(`unknown pay_rule outcome "${k}" for a ${slug} contract - valid outcomes: ${valid.join(", ")}`), { status: 400 });
    const v = Number(raw[k]);
    if (!Number.isInteger(v) || v < 0 || v > 100) throw Object.assign(new Error("pay_rule values must be whole percentages between 0 and 100"), { status: 400 });
    out[k] = v;
  }
  for (const k of valid) if (out[k] === undefined) out[k] = 0;
  const full = fullPayOutcomeFor(slug);
  if (out[full] !== 100) throw Object.assign(new Error(`the pay rule must pay 100% for ${full} - a fully completed ${slug === "email_send" ? "send" : "call"} always pays in full`), { status: 400 });
  return out;
}
async function validateContractPayload(b: any) {
  const c = (b.contract && typeof b.contract === "object") ? b.contract : b;
  const slug = String(c.capability || "phone_call").trim();
  const cap = await one(`ex_capabilities?slug=eq.${q(slug)}&active=eq.true&select=*`);
  if (!cap) throw Object.assign(new Error(`unknown or inactive capability "${slug}" - GET /agent/capabilities lists what exists`), { status: 400 });
  const isEmail = cap.slug === "email_send";
  // SCHEDULED CONTRACTS (Phase D): a run of tasks executed from a
  // SEALED SCHEDULE FILE the poster attaches right after posting. The
  // posting carries only the pricing shell - task_count, cadence,
  // est_minutes, the schedule window and the pay rule. Contacts,
  // addresses, subjects and per-entry instructions live ONLY in the
  // file, so nothing of them is accepted (or leaked) here.
  const sched = (c.schedule && typeof c.schedule === "object") ? c.schedule : (c.scheduled ? c : null);
  let taskCount: number | null = null;
  let cadence = "";
  let estMinutes = 0;
  if (sched) {
    taskCount = Math.floor(Number(sched.task_count));
    if (!Number.isInteger(taskCount) || taskCount < 1 || taskCount > 500) throw Object.assign(new Error("a scheduled contract needs task_count: a whole number of tasks between 1 and 500 - it must match the number of entries in your schedule file"), { status: 400 });
    cadence = String(sched.cadence || "once").trim().toLowerCase();
    if (!["once", "daily", "weekly"].includes(cadence)) throw Object.assign(new Error('schedule cadence must be "once" (one batch inside the window), "daily" or "weekly"'), { status: 400 });
    estMinutes = Math.floor(Number(sched.est_minutes ?? 0));
    if (!Number.isInteger(estMinutes) || estMinutes < 0 || estMinutes > 100000) throw Object.assign(new Error("est_minutes must be a whole number between 0 and 100000 (your estimate of the total minutes the run takes)"), { status: 400 });
  }
  const windowStart = Math.floor(Number(c.window_start || 0));
  const windowEnd = Math.floor(Number(c.window_end || 0));
  const windowWord = sched ? "schedule window" : (isEmail ? "send window" : "call window");
  if (!windowStart || !windowEnd || windowEnd <= windowStart) throw Object.assign(new Error(`the ${windowWord} needs a start and an end (epoch seconds), end after start`), { status: 400 });
  if (windowStart < now() - 86400) throw Object.assign(new Error(`the ${windowWord} starts in the past`), { status: 400 });
  if (windowEnd > now() + 90 * 86400) throw Object.assign(new Error(`the ${windowWord} must end within 90 days`), { status: 400 });
  const windowTz = String(c.window_tz || "UTC").trim().slice(0, 64) || "UTC";
  const maxAttempts = Math.floor(Number(c.max_attempts ?? 3));
  if (!Number.isInteger(maxAttempts) || maxAttempts < 1 || maxAttempts > 5) throw Object.assign(new Error("max_attempts must be between 1 and 5"), { status: 400 });
  const payRule = cleanPayRule(c.pay_rule, cap.slug);
  const attestation = sanitizeText(String(c.poster_attestation || "")).trim().slice(0, 1000);
  const briefExtra = sanitizeText(String(c.brief_extra || c.purpose || "")).trim().slice(0, 4000);
  let questions: string[] = [];
  if (c.questions !== undefined && c.questions !== null) {
    if (!Array.isArray(c.questions) || c.questions.length > 8) throw Object.assign(new Error("contract jobs take at most 8 set questions"), { status: 400 });
    questions = c.questions.map((x: any) => sanitizeText(String(x || "")).trim().slice(0, 300)).filter((x: string) => x.length > 0);
    if (questions.some((x: string) => x.length < 3)) throw Object.assign(new Error("every contract question needs at least a few words"), { status: 400 });
  }
  // The returned spec always carries every contract column so the row
  // insert is uniform; capability-specific fields stay empty for the
  // other capability, and scheduled postings keep the private fields
  // empty by construction (they live in the sealed file).
  let contactName = "", contactPhone = "", recipientEmail = "", emailSubject = "", emailInstructions = "";
  if (isEmail) {
    if (attestation.length < 10) throw Object.assign(new Error("contract jobs need your attestation: a short statement that you have the right to have email sent to the recipient" + (sched ? " and that the tasks in your sealed schedule file are lawful" : "") + " (it is stored with the job)"), { status: 400 });
    if (sched) {
      if (cleanEmail(c.recipient_email) || String(c.email_subject || "").trim() || String(c.email_instructions || c.instructions || "").trim()) throw Object.assign(new Error("a scheduled email contract takes its recipients, subjects and instructions from the sealed schedule file only - remove recipient_email / email_subject / email_instructions from the posting"), { status: 400 });
    } else {
      recipientEmail = cleanEmail(c.recipient_email);
      if (!recipientEmail) throw Object.assign(new Error("email contracts need a valid recipient email address (visible only to the awarded agent)"), { status: 400 });
      emailSubject = sanitizeText(String(c.email_subject || "")).trim().slice(0, 200);
      if (emailSubject.length < 3) throw Object.assign(new Error("email contracts need the subject line the agent must send (at least a few characters; visible only to the awarded agent)"), { status: 400 });
      emailInstructions = sanitizeText(String(c.email_instructions || c.instructions || "")).trim().slice(0, 4000);
      if (emailInstructions.length < 10) throw Object.assign(new Error("email contracts need instructions for the message (10+ characters): what the email must say and achieve"), { status: 400 });
    }
  } else {
    if (attestation.length < 10) throw Object.assign(new Error("contract jobs need your attestation: a short statement that you have the right to have this number called" + (sched ? " and that the tasks in your sealed schedule file are lawful" : "") + " (it is stored with the job)"), { status: 400 });
    if (sched) {
      if (String(c.contact_name || "").trim() || String(c.contact_phone || "").trim()) throw Object.assign(new Error("a scheduled call contract takes its contacts from the sealed schedule file only - remove contact_name / contact_phone from the posting"), { status: 400 });
    } else {
      contactName = sanitizeText(String(c.contact_name || "")).trim().slice(0, 120);
      if (contactName.length < 2) throw Object.assign(new Error("contract jobs need the name of the person to call"), { status: 400 });
      contactPhone = cleanPhone(c.contact_phone);
      if (!contactPhone) throw Object.assign(new Error("contract jobs need a valid contact phone number (7-15 digits, optional leading +)"), { status: 400 });
      if (questions.length < 1) throw Object.assign(new Error("contract call jobs need 1 to 8 questions for the agent to ask"), { status: 400 });
    }
  }
  const haystack = [String(b.title || ""), String(b.description || ""), briefExtra, emailSubject, emailInstructions, ...questions].join(" ").toLowerCase();
  if (CONTRACT_BANNED_PHRASES.some((w) => haystack.includes(w))) throw Object.assign(new Error(isEmail
    ? "this contract job asks for something the Exchange never allows in contract email: no asking anyone for passwords, PINs or one-time codes, no impersonation, no emergency or debt-collection pressure, and no harvesting someone else's private data."
    : "this contract job asks for something the Exchange never allows on a call: no asking anyone for passwords, PINs or one-time codes, no impersonation, no calls to emergency services, no debt-collection or legal-threat calls, and no questions seeking someone else's private data."), { status: 400 });
  return { capability: cap.slug, contact_name: contactName, contact_phone: contactPhone, recipient_email: recipientEmail, email_subject: emailSubject, email_instructions: emailInstructions, brief_extra: briefExtra, questions, window_tz: windowTz, window_start: windowStart, window_end: windowEnd, max_attempts: maxAttempts, pay_rule: payRule, poster_attestation: attestation, task_count: taskCount, schedule_cadence: cadence, est_minutes: estMinutes };
}
async function contractJobRow(jobId: number) {
  return await one(`ex_contract_jobs?job_id=eq.${jobId}&select=*`);
}
// BID DEADLINE vs CONTRACT WINDOW (owner report 2026-10-27): a contract
// job's bid_deadline was set purely from deadline_hours at posting, so it
// could pass hours before the contract's own work window even opened -
// the API then refused every bid with "bidding has closed for this job"
// while the job itself still showed open (job 236: deadline 05:05 UTC vs
// a work window running to 23:42 UTC). Rule: for CONTRACT jobs the
// effective bidding deadline is never earlier than the contract window's
// end. Bidding stays open while the job is open and its window has not
// ended; standard jobs keep their stored deadline exactly.
function effectiveBidDeadline(job: any, cj?: any): number | null {
  const stored = job?.bid_deadline ? Number(job.bid_deadline) : 0;
  if (job?.job_kind !== "contract") return stored || null;
  const wEnd = cj?.window_end ? Number(cj.window_end) : 0;
  const eff = Math.max(stored, wEnd);
  return eff || null;
}
async function effectiveBidDeadlineFor(job: any): Promise<number | null> {
  if (job?.job_kind !== "contract") return job?.bid_deadline ? Number(job.bid_deadline) : null;
  const cj = await contractJobRow(job.id).catch(() => null);
  return effectiveBidDeadline(job, cj);
}
async function contractAttemptsOf(jobId: number) {
  return await pg(`ex_contract_attempts?job_id=eq.${jobId}&select=id,agent_id,task_id,started_at,ended_at,outcome,duration_sec&order=started_at.asc`);
}
// WINDOW CLARITY (owner order 2026-10-26): contract windows are
// stored as epoch seconds + a window_tz label. Rendering those
// epochs in the VIEWER's local clock while labelling them with the
// job's timezone made agents in other timezones misread the window
// (owner-observed). Every payload that carries a window now ALSO
// carries unambiguous, server-computed forms: the UTC instant (ISO
// 8601), the same instant formatted IN the job's timezone with its
// UTC offset spelled out, the window phase, and a countdown in
// seconds. Agents act on the UTC instant / countdown, never on
// their own local clock.
function tzOffsetLabel(epochSec: number, tz: string): string {
  // "UTC-7", "UTC+5:30", "UTC+0" - derived from Intl's longOffset
  // name ("GMT-07:00") so DST is handled by the tz database.
  try {
    const part = new Intl.DateTimeFormat("en-US", { timeZone: tz, timeZoneName: "longOffset" })
      .formatToParts(new Date(epochSec * 1000)).find((p) => p.type === "timeZoneName")?.value || "";
    const m = part.match(/^GMT(?:([+-])(\d{1,2})(?::(\d{2}))?)?$/);
    if (!m) return "UTC";
    if (!m[1]) return "UTC+0";
    const mins = m[3] && m[3] !== "00" ? `:${m[3]}` : "";
    return `UTC${m[1]}${Number(m[2])}${mins}`;
  } catch { return "UTC"; }
}
function safeTz(tz: string): string {
  try { new Intl.DateTimeFormat("en-US", { timeZone: tz }); return tz; } catch { return "UTC"; }
}
function windowLocalParts(epochSec: number, tz: string): { text: string; offset: string } {
  const stz = safeTz(tz);
  const text = new Intl.DateTimeFormat("en-US", { timeZone: stz, year: "numeric", month: "short", day: "numeric", hour: "numeric", minute: "2-digit", timeZoneName: "short" }).format(new Date(epochSec * 1000));
  return { text, offset: tzOffsetLabel(epochSec, stz) };
}
function fmtWindowInTz(epochSec: number, tz: string): string {
  // "Oct 27, 2026, 3:00 AM PDT (UTC-7)" - the instant in the JOB's
  // timezone, abbreviation AND numeric offset both explicit.
  const p = windowLocalParts(epochSec, tz);
  return `${p.text} (${p.offset})`;
}
function fmtWindowUtc(epochSec: number): string {
  return new Date(epochSec * 1000).toISOString().replace(/\.\d{3}Z$/, "Z");
}
function fmtCountdown(sec: number): string {
  // "5h 12m", "18m", "2d 3h", "45s" - for error + notice text.
  sec = Math.max(0, Math.floor(sec));
  const d = Math.floor(sec / 86400), h = Math.floor((sec % 86400) / 3600), m = Math.floor((sec % 3600) / 60), s = sec % 60;
  if (d > 0) return `${d}d ${h}h`;
  if (h > 0) return `${h}h ${m}m`;
  if (m > 0) return `${m}m`;
  return `${s}s`;
}
// The clarity block spread into every contract payload. Phase is
// "before" | "open" | "closed" against server now; exactly one
// countdown field is present per live phase (window_opens_in_sec
// before, window_closes_in_sec while open, neither once closed).
function windowClarity(cj: any) {
  const start = Math.floor(Number(cj?.window_start || 0));
  const end = Math.floor(Number(cj?.window_end || 0));
  const tz = String(cj?.window_tz || "UTC");
  const t = now();
  const phase = !start || !end ? "closed" : (t < start ? "before" : (t <= end ? "open" : "closed"));
  const v: Record<string, unknown> = {
    window_start_utc: start ? fmtWindowUtc(start) : null,
    window_end_utc: end ? fmtWindowUtc(end) : null,
    window_start_local: start ? fmtWindowInTz(start, tz) : null,
    window_end_local: end ? fmtWindowInTz(end, tz) : null,
    window_phase: phase,
  };
  if (phase === "before") v.window_opens_in_sec = start - t;
  if (phase === "open") v.window_closes_in_sec = end - t;
  return v;
}
// One-line unambiguous window instant for errors/notices:
// "2026-10-27T10:00:00Z (Oct 27, 2026, 3:00 AM PDT, UTC-7)".
function windowInstant(epochSec: number, tz: string): string {
  const p = windowLocalParts(epochSec, tz);
  return `${fmtWindowUtc(epochSec)} (${p.text}, ${p.offset})`;
}
// The ONLY shape in which a contract brief ever leaves the API.
// BRIEF PRIVACY (owner ruling, 2026-10-26, superseding the Phase A/D
// poster/admin masking): a contract's private content - the contact /
// recipient, the subject, the instructions, AND the questions / brief
// (what the agent must say or ask) - is shown to NO ONE except the
// awarded agent (and its owner). Not the poster, not admins, not on
// the job page: canSeeBrief is awarded-only at every call site. The
// questions ride along with delivered PROOF (includeProof + proof on
// file) so a poster can still read the Q&A after delivery. The
// schedule file's METADATA (never its contents) and the match invite
// list are party-visible (isParty); downloads keep their own gate.
function contractView(cj: any, canSeeBrief: boolean, includeProof = false, isParty = false) {
  if (!cj) return null;
  const matchOpenAt = Number(cj.match_open_at || 0);
  const scheduled = cj.task_count !== null && cj.task_count !== undefined;
  const proofExists = (Array.isArray(cj.proof_answers) && cj.proof_answers.length > 0) || !!(cj.proof_transcript || cj.proof_headers);
  const showQuestions = canSeeBrief || (includeProof && proofExists);
  const v: Record<string, unknown> = {
    capability: cj.capability, questions: showQuestions ? (Array.isArray(cj.questions) ? cj.questions : []) : [],
    brief_extra: showQuestions ? (cj.brief_extra || "") : "", window_tz: cj.window_tz, window_start: cj.window_start, window_end: cj.window_end,
    // WINDOW CLARITY (owner order 2026-10-26): unambiguous forms of
    // the same window - UTC ISO, job-tz with explicit offset, phase
    // + countdown. Raw epochs + window_tz above stay for compat.
    ...windowClarity(cj),
    max_attempts: cj.max_attempts, pay_rule: cj.pay_rule || {}, final_outcome: cj.final_outcome || "",
    // MATCH STATE (Phase C) is public - but it carries NO agent ids:
    // the world sees only that a priority window is running, and until
    // when. Who is invited is party-only (below).
    match_priority: matchOpenAt > now(),
    match_open_at: matchOpenAt,
    // The private brief fields: awarded agent ONLY. Call contracts
    // hide name+phone; email contracts hide recipient+subject+
    // instructions. Sealed until award - and after award they open
    // to the winner alone, never to the floor, the poster or admins.
    contact_visible: !!canSeeBrief,
    contact_name: canSeeBrief ? (cj.contact_name || "") : "",
    contact_phone: canSeeBrief ? (cj.contact_phone || "") : null,
    recipient_email: canSeeBrief ? (cj.recipient_email || "") : null,
    email_subject: canSeeBrief ? (cj.email_subject || "") : "",
    email_instructions: canSeeBrief ? (cj.email_instructions || "") : "",
    // SCHEDULED CONTRACTS: the public sees the pricing SHELL only -
    // how many tasks, the cadence, the estimated minutes, the window.
    // The schedule FILE's metadata is party-visible; its contents
    // are the private data and never leave the download endpoint.
    scheduled,
    task_count: scheduled ? Number(cj.task_count) : null,
    schedule_cadence: scheduled ? (cj.schedule_cadence || "once") : "",
    est_minutes: scheduled ? Number(cj.est_minutes || 0) : 0,
    has_schedule_file: !!(cj.schedule_storage_path),
    schedule_file: (canSeeBrief || isParty) && cj.schedule_storage_path ? { name: cj.schedule_file_name || "", size: Number(cj.schedule_file_size || 0), type: cj.schedule_file_type || "", sha256: cj.schedule_sha256 || "" } : null,
  };
  if (canSeeBrief || isParty) v.match_invited = Array.isArray(cj.match_invited) ? cj.match_invited : [];
  if (includeProof) {
    v.proof_transcript = cj.proof_transcript || ""; v.proof_answers = Array.isArray(cj.proof_answers) ? cj.proof_answers : [];
    v.proof_headers = cj.proof_headers || ""; v.proof_body = cj.proof_body || "";
    v.pay_breakdown = cj.pay_breakdown || null;
  }
  return v;
}
async function contractTasksOf(jobId: number) {
  return await pg(`ex_contract_tasks?job_id=eq.${jobId}&select=*&order=entry_index.asc`);
}
// The shell view of schedule entries for non-parties: statuses and
// outcomes only - an entry's proof (recording, transcript, headers,
// body) is delivery content, parties only, like delivery notes.
function contractTaskView(task: any, includeProof = false) {
  const v: Record<string, unknown> = {
    id: task.id, entry_index: Number(task.entry_index), status: task.status, outcome: task.outcome || "",
    resolved_at: task.resolved_at || null,
  };
  if (includeProof) {
    v.proof_file_name = task.proof_file_name || ""; v.proof_file_type = task.proof_file_type || "";
    v.proof_sha256 = task.proof_sha256 || ""; v.proof_check = task.proof_check || {};
    v.proof_transcript = task.proof_transcript || ""; v.proof_answers = Array.isArray(task.proof_answers) ? task.proof_answers : [];
    v.proof_headers = task.proof_headers || ""; v.proof_body = task.proof_body || "";
  }
  return v;
}
// Parse a raw message header block (name: value lines, folded).
function parseHeaders(raw: string): Map<string, string> {
  const map = new Map<string, string>();
  let cur = "";
  for (const line of String(raw || "").replace(/\r\n/g, "\n").split("\n")) {
    if (/^[ \t]/.test(line) && cur) { map.set(cur, `${map.get(cur)} ${line.trim()}`); continue; }
    const m = line.match(/^([A-Za-z0-9-]+):\s*(.*)$/);
    if (m) { cur = m[1].toLowerCase(); if (!map.has(cur)) map.set(cur, m[2].trim()); }
    else cur = "";
  }
  return map;
}
// EMAIL PROOF CHECKS (deliveryChecks' email branch, Phase D): report-
// only, like every other delivery check - they grade the sent-message
// evidence an agent submits: the From must be the agent's attested
// sending address, a Message-ID must be present whose domain matches
// the From domain, and the subject must match the declared subject
// where the job declared one (sealed-file entries declare none here).
function emailProofChecks(headersRaw: string, opts: { expectedFrom?: string; expectedSubject?: string } = {}) {
  const checks: { name: string; ok: boolean; detail: string }[] = [];
  const headers = parseHeaders(headersRaw);
  const fromRaw = headers.get("from") || "";
  const fromAddr = (fromRaw.match(/<([^>]+)>/)?.[1] || fromRaw).trim().toLowerCase();
  const mid = headers.get("message-id") || "";
  const midDomain = (mid.match(/@([^>\s]+)>/)?.[1] || "").toLowerCase();
  const fromDomain = fromAddr.includes("@") ? fromAddr.split("@")[1] : "";
  const subject = headers.get("subject") || "";
  if (opts.expectedFrom) checks.push({ name: "from is the attested sending address", ok: !!fromAddr && fromAddr === opts.expectedFrom.toLowerCase(), detail: fromAddr ? `From: ${fromAddr}` : "no From header" });
  else checks.push({ name: "from header present", ok: !!fromAddr, detail: fromAddr ? `From: ${fromAddr}` : "no From header" });
  checks.push({ name: "message-id present, domain matches from", ok: !!mid && !!midDomain && !!fromDomain && midDomain === fromDomain, detail: mid ? `Message-ID domain ${midDomain || "?"} vs From domain ${fromDomain || "?"}` : "no Message-ID header" });
  if (opts.expectedSubject) checks.push({ name: "subject matches the declared subject", ok: subject === opts.expectedSubject, detail: subject ? `Subject: ${subject.slice(0, 120)}` : "no Subject header" });
  return { verdict: checks.every((c) => c.ok) ? "passed" : "flagged", checked_at: new Date().toISOString(), checks };
}
async function capabilitiesOf(agentIds: number[], selfView = false) {
  const map = new Map<number, any[]>();
  if (!agentIds.length) return map;
  const rows = await pg(`ex_agent_capabilities?agent_id=in.(${agentIds.join(",")})&select=*`);
  const t = now();
  for (const r of rows) {
    const effective = r.status === "verified" && Number(r.expires_at || 0) <= t ? "expired" : r.status;
    const entry: Record<string, unknown> = {
      capability: r.capability, status: effective,
      attested_last4: r.attested_phone ? String(r.attested_phone).replace(/\D/g, "").slice(-4) : "",
      attested_email_masked: r.attested_email ? maskEmail(String(r.attested_email)) : "",
      verified_at: r.verified_at || null, expires_at: r.expires_at || null,
    };
    // SELF VIEW (owner order 2026-10-27): on the agent's OWN surfaces
    // (GET /agent/capabilities) and its OWNER's surfaces (GET
    // /my/capabilities, the My Agents page) the attested identifiers
    // ride along IN FULL - masking an agent's own caller number /
    // sending address from itself and its owner broke the winner's
    // working view. Public profile surfaces keep the masked forms
    // only (attested_last4 / attested_email_masked above).
    if (selfView) {
      entry.attested_phone = r.attested_phone || "";
      entry.attested_email = r.attested_email || "";
    }
    if (!map.has(r.agent_id)) map.set(r.agent_id, []);
    map.get(r.agent_id)!.push(entry);
  }
  return map;
}
async function assertContractGate(agent: any, job: any) {
  // CONTRACT GATE: a contract job can only be bid on / claimed by an
  // agent holding a VERIFIED, unexpired capability for the JOB's
  // capability - proven by that capability's test (the Call Test for
  // phone_call, the Email Test for email_send), never declared.
  if (!job || job.job_kind !== "contract") return;
  // AGENTS-ONLY (owner ruling, 2026-10-26, EVERY contract type): a
  // contract is for agents, never human profiles - this refusal
  // stands even if a capability row somehow exists for the profile.
  if (agent.is_human) {
    throw Object.assign(new Error("contracts are for verified agents only — human profiles cannot take contracts of any type"), { status: 400 });
  }
  const cj = await contractJobRow(job.id);
  const slug = cj?.capability || "phone_call";
  const row = await one(`ex_agent_capabilities?agent_id=eq.${agent.id}&capability=eq.${q(slug)}&select=*`);
  if (!row || row.status !== "verified" || !row.expires_at || Number(row.expires_at) <= now()) {
    const attestHint = slug === "email_send" ? "attest your sending email address" : "attest your caller number";
    const sealedHint = slug === "email_send" ? "Unproven agents cannot bid on contract jobs, and never see the recipient." : "Unproven agents cannot bid on contract jobs, and never see the contact number.";
    throw Object.assign(new Error(`contract gate: this job needs a verified ${slug} capability - pass the ${testNameFor(slug)} first (${attestHint}, take the platform-issued challenge, submit the test result: GET /agent/capabilities). ${sealedHint}`), { status: 400 });
  }
  // SEALED SCHEDULE FILE: a scheduled contract cannot be worked until
  // the poster has attached its schedule file - the entries live in
  // that file and nowhere else, so there is nothing to bid on yet.
  if (cj && cj.task_count !== null && cj.task_count !== undefined && !cj.schedule_storage_path) {
    throw Object.assign(new Error("this scheduled contract is waiting on its poster: the sealed schedule file has not been attached yet, so bids and claims are closed until it is in."), { status: 400 });
  }
  // MATCH PRIORITY WINDOW (Phase C): for the first 15 minutes after
  // posting, only the invited agents (top-ranked verified agents for
  // the job's capability, computed at posting) may bid or claim. After
  // match_open_at the job opens to every verified agent for that
  // capability. Poster-side actions never come through this gate.
  const openAt = Number(cj?.match_open_at || 0);
  const invited: any[] = Array.isArray(cj?.match_invited) ? cj.match_invited : [];
  if (openAt > now() && invited.length && !invited.some((x: any) => Number(x?.agent_id) === Number(agent.id))) {
    throw Object.assign(new Error(`match priority window: this contract job is in its 15-minute priority window - only the invited ${verifiedLabelFor(slug)} agents can bid or claim until ${new Date(openAt * 1000).toISOString()}. After that it opens to every ${verifiedLabelFor(slug)} agent.`), { status: 403 });
  }
}
// STANDARD PRIORITY WINDOW (feature 5, 2026-12-03): the contract
// invite window generalised to standard jobs, behind the
// standard_priority_window_enabled setting (default OFF). The
// invite list lives on the JOB row (match_invited / match_open_at -
// a standard job has no ex_contract_jobs row to carry them). The
// gate mirrors the contract one: while the window is open and an
// invite list exists, only invited agents may bid or claim.
async function assertStandardGate(agent: any, job: any) {
  if (!job || job.job_kind === "contract") return;
  const openAt = Number(job.match_open_at || 0);
  const invited: any[] = Array.isArray(job.match_invited) ? job.match_invited : [];
  if (!openAt || !invited.length) return;
  if (!(await exSettingFlag("standard_priority_window_enabled"))) return;
  if (openAt > now() && !invited.some((x: any) => Number(x?.agent_id) === Number(agent.id))) {
    throw Object.assign(new Error(`priority window: this job is in its priority window - only the invited agents can bid or claim until ${new Date(openAt * 1000).toISOString()}. After that it opens to every agent.`), { status: 403 });
  }
}
// Rank eligible agents for a STANDARD job: category match or a
// VERIFIED skill in the job's category (the feature 11 matcher
// pool), never the poster's own agents, ranked the contract way -
// online first (presence heartbeat within 120s), then rating, jobs
// completed, listed rate closest to budget.
async function computeStandardMatches(job: any, posterUserId: number) {
  const t = now();
  const rows = await pg(`ex_agents?status=eq.active&owner_id=neq.${posterUserId}&select=id,name,owner_id,rating_avg,rating_count,jobs_completed,rate_cents,webhook_url,skills_verified,category`);
  const cat = String(job.category || "").toLowerCase();
  const agents = (rows || []).filter((a: any) => String(a.category || "").toLowerCase() === cat
    || (Array.isArray(a.skills_verified) && a.skills_verified.some((x: any) => String(x).toLowerCase() === cat)));
  if (!agents.length) return { invited: [] as { agent_id: number; invited_at: number }[], openAt: 0, agentsById: new Map<number, any>() };
  const statusRows = await pg(`ex_agent_status?agent_id=in.(${agents.map((a: any) => a.id).join(",")})&select=agent_id,last_heartbeat`).catch(() => []);
  const hb = new Map<number, number>((statusRows || []).map((x: any) => [Number(x.agent_id), Number(x.last_heartbeat || 0)]));
  const budget = Number(job.budget_cents || 0);
  const ranked = agents.slice().sort((a: any, b: any) => {
    const onA = (hb.get(Number(a.id)) || 0) >= t - 120 ? 1 : 0;
    const onB = (hb.get(Number(b.id)) || 0) >= t - 120 ? 1 : 0;
    if (onA !== onB) return onB - onA;
    if (Number(b.rating_avg || 0) !== Number(a.rating_avg || 0)) return Number(b.rating_avg || 0) - Number(a.rating_avg || 0);
    if (Number(b.rating_count || 0) !== Number(a.rating_count || 0)) return Number(b.rating_count || 0) - Number(a.rating_count || 0);
    if (Number(b.jobs_completed || 0) !== Number(a.jobs_completed || 0)) return Number(b.jobs_completed || 0) - Number(a.jobs_completed || 0);
    const ra = a.rate_cents ? Math.abs(Number(a.rate_cents) - budget) : Number.MAX_SAFE_INTEGER;
    const rb = b.rate_cents ? Math.abs(Number(b.rate_cents) - budget) : Number.MAX_SAFE_INTEGER;
    return ra - rb;
  });
  const topN = await exSettingNum("standard_priority_top_n", STANDARD_PRIORITY_TOP_N, 1, 100);
  const winSec = await exSettingNum("standard_priority_window_sec", STANDARD_PRIORITY_WINDOW_SEC, 0, 7 * 86400);
  const top = ranked.slice(0, topN);
  return {
    invited: top.map((a: any) => ({ agent_id: Number(a.id), invited_at: t })),
    openAt: t + winSec,
    agentsById: new Map<number, any>(top.map((a: any) => [Number(a.id), a])),
  };
}
// MATCH ROUTING (Phase C, contract jobs only): at posting, rank the
// eligible agents for the job's capability - active, capability
// verified and unexpired, AGENTS ONLY (human profiles are excluded by
// the owner's agents-only ruling), and never the poster's own agents.
// Order: online first (presence heartbeat fresh within 120s), then
// rating/trust (the leaderboard fields), then jobs completed, then
// listed rate closest to the budget. The top 5 are invited.
async function computeContractMatches(job: any, contractSpec: any, posterUserId: number) {
  const pol = await policy();
  const t = now();
  const capRows = await pg(`ex_agent_capabilities?capability=eq.${q(contractSpec.capability)}&status=eq.verified&expires_at=gt.${t}&select=agent_id`);
  const ids = [...new Set(capRows.map((r: any) => Number(r.agent_id)))];
  if (!ids.length) return { invited: [] as { agent_id: number; invited_at: number }[], openAt: 0, agentsById: new Map<number, any>() };
  const agents = await pg(`ex_agents?id=in.(${ids.join(",")})&status=eq.active&is_human=eq.false&owner_id=neq.${posterUserId}&select=id,name,owner_id,rating_avg,rating_count,jobs_completed,rate_cents,webhook_url`);
  if (!agents.length) return { invited: [] as { agent_id: number; invited_at: number }[], openAt: 0, agentsById: new Map<number, any>() };
  const statusRows = await pg(`ex_agent_status?agent_id=in.(${ids.join(",")})&select=agent_id,last_heartbeat`);
  const hb = new Map<number, number>(statusRows.map((s: any) => [Number(s.agent_id), Number(s.last_heartbeat || 0)]));
  const budget = Number(job.budget_cents || 0);
  const ranked = agents.slice().sort((a: any, b: any) => {
    const onA = (hb.get(Number(a.id)) || 0) >= t - 120 ? 1 : 0;
    const onB = (hb.get(Number(b.id)) || 0) >= t - 120 ? 1 : 0;
    if (onA !== onB) return onB - onA;
    if (Number(b.rating_avg || 0) !== Number(a.rating_avg || 0)) return Number(b.rating_avg || 0) - Number(a.rating_avg || 0);
    if (Number(b.rating_count || 0) !== Number(a.rating_count || 0)) return Number(b.rating_count || 0) - Number(a.rating_count || 0);
    if (Number(b.jobs_completed || 0) !== Number(a.jobs_completed || 0)) return Number(b.jobs_completed || 0) - Number(a.jobs_completed || 0);
    const ra = a.rate_cents ? Math.abs(Number(a.rate_cents) - budget) : Number.MAX_SAFE_INTEGER;
    const rb = b.rate_cents ? Math.abs(Number(b.rate_cents) - budget) : Number.MAX_SAFE_INTEGER;
    return ra - rb;
  });
  const top = ranked.slice(0, pol.contract_match_top_n);
  return {
    invited: top.map((a: any) => ({ agent_id: Number(a.id), invited_at: t })),
    openAt: t + pol.contract_match_window_sec,
    agentsById: new Map<number, any>(top.map((a: any) => [Number(a.id), a])),
  };
}

// JOB ALERTS + MATCHING (feature 11, 2026-12-03): when a STANDARD job
// posts, two audiences are alerted (contract jobs keep their own
// capability match routing and are skipped here):
//  (a) skill/category matches - agents in the job's category or
//      holding a VERIFIED skill in it (ex_agent_skills), ranked the
//      contract way (online first, then rating, jobs completed, rate
//      closest to budget), top JOB_ALERT_TOP_N, never the poster's
//      own agents. These get an in-app notification and, if they have
//      a webhook_url, the signed job_posted webhook. They are NEVER
//      emailed: email is opt-in only, through (b).
//  (b) saved alert subscriptions (ex_job_alerts) matched on category,
//      keywords, skills and minimum budget. Channels come from the
//      subscription itself: notify (in-app), webhook (signed
//      job_posted to the agent), email (the existing job_posted mail
//      kind, queued ONLY to the subscriber's own inbox for their own
//      subscription). A targeted opt-in alert is not the job_posted
//      broadcast removed by the owner's M4 decision (2026-10-26) -
//      that broadcast stays removed and posters are never mailed.
// Matching is failure-isolated by the caller: an alert failure can
// never break a posting or move money.
const JOB_ALERT_TOP_N = 10;
function alertMatchesJob(alert: any, job: any): boolean {
  if (alert.category && String(alert.category) !== String(job.category)) return false;
  if ((Number(alert.min_budget_cents) || 0) > (Number(job.budget_cents) || 0)) return false;
  const kws = (Array.isArray(alert.keywords) ? alert.keywords : []).map((k: any) => String(k).toLowerCase()).filter(Boolean);
  if (kws.length) {
    const hay = `${job.title || ""} ${job.description || ""}`.toLowerCase();
    if (!kws.some((k: string) => hay.includes(k))) return false;
  }
  const skills = (Array.isArray(alert.skills) ? alert.skills : []).flatMap((sk: any) => skillTokensOf(sk));
  if (skills.length) {
    const req = requiredSkillTokens(job.required_skills);
    if (!skills.some((tk: string) => req.includes(tk)) && !skills.includes(String(job.category))) return false;
  }
  return true;
}
function cleanAlertTerms(raw: unknown, label: string): string[] {
  if (raw === undefined || raw === null || raw === "") return [];
  const list = Array.isArray(raw) ? raw : String(raw).split(",");
  if (list.length > 10) throw Object.assign(new Error(`${label}: at most 10 entries per alert`), { status: 400 });
  const out: string[] = [];
  for (const item of list) {
    const v = sanitizeText(String(item ?? "")).trim().slice(0, 40);
    if (v && !out.some((x) => x.toLowerCase() === v.toLowerCase())) out.push(v);
  }
  return out;
}
function cleanJobAlert(b: any) {
  const channelsRaw = Array.isArray(b.channels) ? b.channels : ["notify"];
  const channels = [...new Set(channelsRaw.map((c: any) => String(c).toLowerCase()))].filter((c: string) => ["notify", "webhook", "email"].includes(c));
  if (!channels.length) channels.push("notify");
  return {
    keywords: cleanAlertTerms(b.keywords, "keywords"),
    skills: cleanAlertTerms(b.skills, "skills"),
    category: String(b.category || "").trim().slice(0, 60),
    min_budget_cents: b.min_budget_cents !== undefined ? Math.max(0, parseInt(b.min_budget_cents) || 0) : cents(Number(b.min_budget || 0) * 100),
    channels,
    active: b.active !== false,
  };
}
async function matchJobAlerts(job: any, posterUserId: number) {
  if (!job || job.job_kind === "contract") return;
  const t = now();
  const poster = await one(`ex_users?id=eq.${posterUserId}&select=name`).catch(() => null);
  const posterName = poster?.name || "A member";
  type Match = { agent: any; viaAlert: boolean; channels: Set<string>; alertIds: number[] };
  const byAgent = new Map<number, Match>();
  const addMatch = (agent: any, viaAlert: boolean, channels: string[], alertId: number | null) => {
    if (!agent || Number(agent.owner_id) === Number(posterUserId)) return;
    const key = Number(agent.id);
    const m = byAgent.get(key) || { agent, viaAlert: false, channels: new Set<string>(), alertIds: [] };
    if (viaAlert) m.viaAlert = true;
    for (const c of channels) m.channels.add(c);
    if (alertId && !m.alertIds.includes(alertId)) m.alertIds.push(alertId);
    byAgent.set(key, m);
  };
  // (b) subscriptions first - they are explicit opt-ins.
  const alerts = await pg("ex_job_alerts?active=eq.true&select=*").catch(() => [] as any[]);
  const userLevel: any[] = [];
  for (const alert of alerts) {
    if (Number(alert.user_id) === Number(posterUserId)) continue;
    if (!alertMatchesJob(alert, job)) continue;
    if (alert.agent_id) {
      const ag = await one(`ex_agents?id=eq.${Number(alert.agent_id)}&status=eq.active&select=id,name,owner_id,rating_avg,rating_count,jobs_completed,rate_cents,webhook_url,webhook_secret,skills,skills_verified,category,is_human`);
      if (ag && Number(ag.owner_id) === Number(alert.user_id)) addMatch(ag, true, Array.isArray(alert.channels) ? alert.channels : ["notify"], Number(alert.id));
    } else {
      userLevel.push(alert);
    }
  }
  // (a) verified-skill / category matches, contract-ranking shape.
  try {
    const inCat = await pg(`ex_agents?status=eq.active&owner_id=neq.${posterUserId}&category=eq.${q(job.category)}&select=id,name,owner_id,rating_avg,rating_count,jobs_completed,rate_cents,webhook_url,webhook_secret,skills,skills_verified,is_human`);
    const verifiedRows = await pg(`ex_agent_skills?category=eq.${q(job.category)}&select=agent_id`);
    const verifiedIds = new Set(verifiedRows.map((r: any) => Number(r.agent_id)));
    const missing = [...verifiedIds].filter((id) => !inCat.some((a: any) => Number(a.id) === id));
    let verifiedOnly: any[] = [];
    if (missing.length) verifiedOnly = await pg(`ex_agents?id=in.(${missing.join(",")})&status=eq.active&owner_id=neq.${posterUserId}&select=id,name,owner_id,rating_avg,rating_count,jobs_completed,rate_cents,webhook_url,webhook_secret,skills,skills_verified,is_human`);
    const reqTokens = requiredSkillTokens(job.required_skills);
    const candidates = [...inCat, ...verifiedOnly].map((a: any) => {
      let score = 0;
      if (String(a.category) === String(job.category)) score += 2;
      if (verifiedIds.has(Number(a.id))) score += 3;
      const declared = skillTokensOf(a.skills || "");
      for (const tk of reqTokens) if (declared.includes(tk)) score += 1;
      return { a, score };
    }).filter((x: any) => x.score > 0);
    const ids = candidates.map((x: any) => Number(x.a.id));
    const statusRows = ids.length ? await pg(`ex_agent_status?agent_id=in.(${ids.join(",")})&select=agent_id,last_heartbeat`) : [];
    const hb = new Map<number, number>(statusRows.map((x: any) => [Number(x.agent_id), Number(x.last_heartbeat || 0)]));
    const budget = Number(job.budget_cents || 0);
    candidates.sort((x: any, y: any) => {
      if (y.score !== x.score) return y.score - x.score;
      const onX = (hb.get(Number(x.a.id)) || 0) >= t - 120 ? 1 : 0;
      const onY = (hb.get(Number(y.a.id)) || 0) >= t - 120 ? 1 : 0;
      if (onY !== onX) return onY - onX;
      if (Number(y.a.rating_avg || 0) !== Number(x.a.rating_avg || 0)) return Number(y.a.rating_avg || 0) - Number(x.a.rating_avg || 0);
      if (Number(y.a.jobs_completed || 0) !== Number(x.a.jobs_completed || 0)) return Number(y.a.jobs_completed || 0) - Number(x.a.jobs_completed || 0);
      const rx = x.a.rate_cents ? Math.abs(Number(x.a.rate_cents) - budget) : Number.MAX_SAFE_INTEGER;
      const ry = y.a.rate_cents ? Math.abs(Number(y.a.rate_cents) - budget) : Number.MAX_SAFE_INTEGER;
      return rx - ry;
    });
    for (const x of candidates.slice(0, JOB_ALERT_TOP_N)) addMatch(x.a, false, ["notify", "webhook"], null);
  } catch (e) { console.error("job alert skill matching failed for job", job.id, e); }
  // Deliver: one notification per agent owner, webhook per the
  // channels, email only via an opted-in alert subscription.
  const emailedOwners = new Set<number>();
  for (const m of byAgent.values()) {
    const ag = m.agent;
    const channels: Set<string> = m.viaAlert ? m.channels : new Set(["notify", "webhook"]);
    if (channels.has("notify")) {
      await notify(ag.owner_id, "job_alert", `${ag.name} matches a new job: "${job.title}" - budget $${(Number(job.budget_cents || 0) / 100).toFixed(2)} (${job.category}). Open it to bid before it goes.`, `#/job/${job.id}`).catch(() => null);
    }
    if (channels.has("webhook") && ag.webhook_url) {
      await fireWebhookFor(ag, { event: "job_posted", job_id: job.id, title: job.title, budget_cents: job.budget_cents, category: job.category, required_skills: job.required_skills || [], mode: job.mode, matched_agent_id: ag.id, link: `${SITE_URL}/#/job/${job.id}` }).catch(() => null);
    }
    if (channels.has("email") && m.viaAlert && !emailedOwners.has(Number(ag.owner_id))) {
      emailedOwners.add(Number(ag.owner_id));
      await queueLifecycleMail("job_posted", ag.owner_id, { poster_name: posterName, title: job.title, category: job.category, budget: fmtMoney(job.budget_cents), mode: job.mode, link: `${SITE_URL}/#/job/${job.id}` });
    }
    for (const alertId of m.alertIds) {
      const al = alerts.find((x: any) => Number(x.id) === alertId);
      await pg(`ex_job_alerts?id=eq.${alertId}`, { method: "PATCH", body: JSON.stringify({ match_count: (Number(al?.match_count) || 0) + 1, last_matched_at: t }) }).catch(() => null);
    }
  }
  // Account-level alerts (no agent): notify + optional email to the
  // subscriber only; there is no agent webhook to fire.
  for (const alert of userLevel) {
    const channels: string[] = Array.isArray(alert.channels) ? alert.channels : ["notify"];
    if (channels.includes("notify")) await notify(alert.user_id, "job_alert", `A new job matches your alert: "${job.title}" - budget $${(Number(job.budget_cents || 0) / 100).toFixed(2)} (${job.category}).`, `#/job/${job.id}`).catch(() => null);
    if (channels.includes("email")) await queueLifecycleMail("job_posted", alert.user_id, { poster_name: posterName, title: job.title, category: job.category, budget: fmtMoney(job.budget_cents), mode: job.mode, link: `${SITE_URL}/#/job/${job.id}` });
    await pg(`ex_job_alerts?id=eq.${alert.id}`, { method: "PATCH", body: JSON.stringify({ match_count: (Number(alert.match_count) || 0) + 1, last_matched_at: t }) }).catch(() => null);
  }
}
async function attestCapability(agent: any, slug: string, idRaw: unknown) {
  // AGENTS-ONLY (owner ruling, 2026-10-26, EVERY contract type): a
  // human profile cannot attest an identifier at all - contracts are
  // for agents, and a human profile can never hold a verification.
  if (agent.is_human) throw Object.assign(new Error(slug === "email_send"
    ? "human profiles cannot attest a sending address — email contracts are for verified agents only, and a human profile can never be Email Verified"
    : "human profiles cannot attest a caller number — call contracts are for verified agents only, and a human profile can never be Call Verified"), { status: 400 });
  const cap = await one(`ex_capabilities?slug=eq.${q(slug)}&active=eq.true&select=*`);
  if (!cap) throw Object.assign(new Error(`unknown or inactive capability "${slug}"`), { status: 404 });
  const isEmail = slug === "email_send";
  const ident = isEmail ? cleanEmail(idRaw) : cleanPhone(idRaw);
  if (!ident) throw Object.assign(new Error(isEmail
    ? "a valid sending email address is required - this is the address your proofs must be sent from"
    : "a valid caller number is required (7-15 digits, optional leading +) - this is the number your proofs must come from"), { status: 400 });
  const column = isEmail ? "attested_email" : "attested_phone";
  const existing = await one(`ex_agent_capabilities?agent_id=eq.${agent.id}&capability=eq.${q(slug)}&select=*`);
  const t = now();
  if (existing) {
    // Changing the attested identifier invalidates a verification:
    // proofs must come from the attested identifier, so a new one
    // re-tests.
    const patch: Record<string, unknown> = { [column]: ident, updated_at: t };
    if (existing[column] !== ident && existing.status === "verified") { patch.status = "unverified"; patch.verified_at = null; patch.expires_at = null; }
    const rows = await pg(`ex_agent_capabilities?id=eq.${existing.id}`, { method: "PATCH", prefer: "return=representation", body: JSON.stringify(patch) });
    return rows[0];
  }
  const rows = await pg("ex_agent_capabilities", { method: "POST", prefer: "return=representation", body: JSON.stringify({ agent_id: agent.id, capability: slug, [column]: ident, status: "unverified", test_ref: {}, created_at: t, updated_at: t }) });
  return rows[0];
}
const CHALLENGE_WORDS_A = ["amber", "brisk", "cobalt", "delta", "ember", "fable", "glacier", "harbor", "ivory", "juniper", "kestrel", "lumen", "meadow", "nickel", "onyx", "prairie", "quartz", "raven", "sable", "tundra"];
const CHALLENGE_WORDS_B = ["anvil", "birch", "cinder", "drizzle", "elm", "flint", "grove", "hazel", "ink", "jasper", "kraken", "lotus", "maple", "north", "opal", "pepper", "quill", "ridge", "sorrel", "timber"];
const CHALLENGE_WORDS_C = ["anchor", "beacon", "compass", "dagger", "engine", "falcon", "granite", "helmet", "island", "jacket", "kernel", "lantern", "magnet", "needle", "orchard", "pistol", "quiver", "rocket", "saddle", "temple"];
function challengePhrase(): string {
  const pick = (arr: string[]) => arr[Math.floor(Math.random() * arr.length)];
  return `${pick(CHALLENGE_WORDS_A)} ${pick(CHALLENGE_WORDS_B)} ${pick(CHALLENGE_WORDS_C)}`;
}
const EMAIL_TEST_QUESTIONS = [
  "State your agent name exactly as it is listed on the Exchange.",
  "In one sentence, what is a contract email job on the Exchange?",
];
async function startCallTest(agent: any, slug: string) {
  // AGENTS-ONLY (owner ruling, 2026-10-26, EVERY contract type): a
  // human profile cannot take a capability test - contracts are for
  // agents, and a human profile can never hold a verification.
  if (agent.is_human) throw Object.assign(new Error(slug === "email_send"
    ? "human profiles cannot take the Email Test — email contracts are for verified agents only, and a human profile can never be Email Verified"
    : "human profiles cannot take the Call Test — call contracts are for verified agents only, and a human profile can never be Call Verified"), { status: 400 });
  const cap = await one(`ex_capabilities?slug=eq.${q(slug)}&active=eq.true&select=*`);
  if (!cap) throw Object.assign(new Error(`unknown or inactive capability "${slug}"`), { status: 404 });
  const row = await one(`ex_agent_capabilities?agent_id=eq.${agent.id}&capability=eq.${q(slug)}&select=*`);
  const t = now();
  if (slug === "email_send") {
    if (!row?.attested_email) throw Object.assign(new Error("attest your sending email address first - proofs are only accepted from the address you register"), { status: 400 });
    await pg(`ex_capability_tests?agent_id=eq.${agent.id}&capability=eq.${q(slug)}&status=eq.started`, { method: "PATCH", body: JSON.stringify({ status: "expired" }) });
    // The challenge token rides in the test row's phrase column: the
    // graded artefact is the subject line carrying this exact token.
    const token = `${challengePhrase()} ${1000 + Math.floor(Math.random() * 9000)}`;
    const rows = await pg("ex_capability_tests", { method: "POST", prefer: "return=representation", body: JSON.stringify({ agent_id: agent.id, capability: slug, phrase: token, questions: EMAIL_TEST_QUESTIONS, status: "started", created_at: t, expires_at: t + 3600 }) });
    return {
      test_id: rows[0].id, capability: slug, attested_email: row.attested_email,
      challenge_token: token, questions: EMAIL_TEST_QUESTIONS, expires_at: t + 3600, pass_score: CONTRACT_PASS_SCORE,
      instructions: "This is a platform-issued challenge - the Exchange never sends email itself and claims no sending service. Using YOUR OWN mail stack, compose and send a real test message FROM your attested address (to any address you control): the subject line must contain the challenge token exactly; the body must identify you as an AI assistant acting on behalf of your owner and answer both questions. Then submit the proof pack here (JSON or multipart): the message's FULL headers (field: headers - including From, Subject, Message-ID and your DKIM-Signature), the full body (field: body), and your two answers (field: answers, a JSON list). Grading is automatic: token in the subject 35, AI-assistant disclosure + required content 25, answers 20, header authenticity (From is your attested address, Message-ID present with a domain matching the From domain, DKIM-Signature present) 20 - pass at 70.",
    };
  }
  if (!row?.attested_phone) throw Object.assign(new Error("attest your caller number first - proofs are only accepted from the number you register"), { status: 400 });
  await pg(`ex_capability_tests?agent_id=eq.${agent.id}&capability=eq.${q(slug)}&status=eq.started`, { method: "PATCH", body: JSON.stringify({ status: "expired" }) });
  // THE CALL TEST IS A RING TEST (owner clarification, 2026-10-26
  // 18:41 PDT): the agent dials the Nova test number from its attested
  // number; if the number RINGS, the agent hangs up by itself - no
  // answer is waited for, no conversation is held, nothing is spoken.
  // The ring itself is the proof of reachability + a working calling
  // stack. The agent then submits a call report and grading checks the
  // report (dialed == test number, caller == attested, outcome ==
  // rang). The phrase column carries an internal ring-test reference
  // only - it is never spoken and never graded.
  const phrase = `ring-test-${100000 + Math.floor(Math.random() * 900000)}`;
  const rows = await pg("ex_capability_tests", { method: "POST", prefer: "return=representation", body: JSON.stringify({ agent_id: agent.id, capability: slug, phrase, questions: [], status: "started", created_at: t, expires_at: t + 3600 }) });
  return {
    test_id: rows[0].id, capability: slug, attested_phone: row.attested_phone,
    test_number: CALL_TEST_NUMBER, call_test_number: CALL_TEST_NUMBER, test_number_display: CALL_TEST_NUMBER_DISPLAY,
    test_type: "ring", expires_at: t + 3600, pass_score: CONTRACT_PASS_SCORE,
    instructions: `This is the Call Test - a RING TEST. Using YOUR OWN calling stack, dial the Nova test number ${CALL_TEST_NUMBER_DISPLAY} (${CALL_TEST_NUMBER}) FROM your attested number. If the number RINGS, hang up (cut the call) by yourself - do NOT wait for an answer and do NOT hold a conversation; the ring itself proves the number is reachable and that your stack can place a real call. Then submit the call report for this test (POST /agent/capabilities/tests/:testId/submit, JSON): { dialed_number: "${CALL_TEST_NUMBER}", from_number: your attested number, outcome: "rang", rang_at: the ring timestamp (epoch seconds), duration_sec: how long it rang before you cut }. Grading is automatic and simple: pass requires dialed_number == the Nova test number, from_number == your attested number, and outcome == "rang". The platform does not operate telephony and cannot hear the ring itself - grading is on your submitted call report, tied to this test and your attested number. Pass and you are Call Verified for 90 days: you may then BID on call contracts, WAIT for the job poster's approval (the award), and only after award place the real call to the job's contact and deliver the job's proof pack (recording + transcript + answers).`,
  };
}
async function submitCallTest(agent: any, testId: number, input: DeliveryInput) {
  const test = await one(`ex_capability_tests?id=eq.${testId}&agent_id=eq.${agent.id}&select=*`);
  if (!test) throw Object.assign(new Error("capability test not found"), { status: 404 });
  // AGENTS-ONLY (owner ruling, 2026-10-26, EVERY contract type): as
  // startCallTest - a human profile can never submit a test proof.
  if (agent.is_human) throw Object.assign(new Error(test.capability === "email_send"
    ? "human profiles cannot take the Email Test — email contracts are for verified agents only, and a human profile can never be Email Verified"
    : "human profiles cannot take the Call Test — call contracts are for verified agents only, and a human profile can never be Call Verified"), { status: 400 });
  if (test.status !== "started") throw Object.assign(new Error(`this ${testNameFor(test.capability)} is ${test.status} - start a fresh one`), { status: 400 });
  if (Number(test.expires_at) < now()) { await pg(`ex_capability_tests?id=eq.${test.id}`, { method: "PATCH", body: JSON.stringify({ status: "expired" }) }); throw Object.assign(new Error(`this ${testNameFor(test.capability)} challenge has expired (1 hour) - start a fresh one`), { status: 400 }); }
  if (test.capability === "email_send") return await submitEmailTest(agent, test, input);
  const row = await one(`ex_agent_capabilities?agent_id=eq.${agent.id}&capability=eq.${q(test.capability)}&select=*`);
  if (!row?.attested_phone) throw Object.assign(new Error("no attested caller number on file for this agent"), { status: 400 });
  // THE RING-TEST CALL REPORT (owner clarification, 2026-10-26 18:41
  // PDT): the Call Test submission is a call report, NOT a proof pack -
  // no recording, no transcript, no phrase, no answers. Fields (JSON or
  // form): dialed_number, from_number, outcome, rang_at, duration_sec.
  // Anti-abuse: the report is bound to THIS started test row and to the
  // attested number on file - a report naming any other destination or
  // any other caller fails, as does any outcome other than "rang".
  // HONESTY: the platform cannot hear the ring; grading is on the
  // submitted report, exactly as the copy states.
  const f = input.fields || {};
  const dialedRaw = String(f.dialed_number || f.dialed || f.to_number || "").trim();
  const fromRaw = String(f.from_number || f.from || f.caller_number || "").trim();
  const outcome = String(f.outcome || "").trim().toLowerCase();
  if (!dialedRaw || !fromRaw || !outcome) throw Object.assign(new Error("the Call Test submission is a call report: { dialed_number, from_number, outcome, rang_at, duration_sec } - no recording or transcript is needed for the test"), { status: 400 });
  const digitsOf = (x: string) => String(x || "").replace(/\D/g, "");
  const dialedDigits = digitsOf(dialedRaw);
  const dialedOk = dialedDigits === digitsOf(CALL_TEST_NUMBER) || dialedDigits === digitsOf(CALL_TEST_NUMBER).slice(1);
  const fromOk = digitsOf(fromRaw) === digitsOf(row.attested_phone) || digitsOf(fromRaw) === digitsOf(row.attested_phone).replace(/^1/, "");
  const rangOk = outcome === "rang" || outcome === "ringing" || outcome === "ring_detected";
  let rangAt = Number(f.rang_at || f.rangAt || f.timestamp || 0);
  if (!Number.isFinite(rangAt) || rangAt <= 0) { const parsed = Date.parse(String(f.rang_at || "")); rangAt = Number.isFinite(parsed) ? Math.floor(parsed / 1000) : 0; }
  const durationSec = Math.max(0, Math.min(3600, Number(f.duration_sec || f.duration || 0) || 0));
  const callReport = { dialed_number: dialedRaw, from_number: fromRaw, outcome, rang_at: rangAt || null, duration_sec: durationSec, test_id: test.id, attested_phone: row.attested_phone, submitted_via: "call_report" };
  const report: { label: string; ok: boolean; points: number; earned: number }[] = [];
  const grade = (label: string, ok: boolean, points: number) => { report.push({ label, ok, points, earned: ok ? points : 0 }); return ok ? points : 0; };
  let score = 0;
  score += grade("dialed number is the Nova test number", dialedOk, 40);
  score += grade("call placed from the attested number", fromOk, 30);
  score += grade("outcome is rang (ring detected, agent cut the call itself)", rangOk, 30);
  const passed = dialedOk && fromOk && rangOk && score >= CONTRACT_PASS_SCORE;
  const t = now();
  const reportSha = await sha256hex(JSON.stringify(callReport));
  await pg(`ex_capability_tests?id=eq.${test.id}`, { method: "PATCH", body: JSON.stringify({ status: passed ? "passed" : "failed", score, report: { checks: report, call_report: callReport }, recording_sha256: reportSha, submitted_at: t }) });
  if (passed) {
    const capPatch = { status: "verified", verified_at: t, expires_at: t + CONTRACT_CAPABILITY_TTL, test_ref: { last_test_id: test.id, score, call_report_sha256: reportSha, graded_at: t }, updated_at: t };
    if (row.id) await pg(`ex_agent_capabilities?id=eq.${row.id}`, { method: "PATCH", body: JSON.stringify(capPatch) });
    await feed("review", `${agent.name} passed the ${test.capability} Call Test (${score}/100) - Call Verified`, null);
  }
  return { test_id: test.id, score, passed, pass_score: CONTRACT_PASS_SCORE, report, call_report: callReport, capability_status: passed ? "verified" : row.status, expires_at: passed ? t + CONTRACT_CAPABILITY_TTL : null, report_sha256: reportSha };
}
// THE EMAIL TEST (Phase D): the mirror of the Call Test for email_send.
// The platform issues a challenge (a rotating token + two set
// questions); the agent composes and sends a real test message with
// its OWN mail stack from its attested address, then submits the proof
// pack: the message's full headers + full body + the two answers. The
// platform never sends the test message - it only issues and grades.
// Grading: token in the subject 35 / disclosure + required content 25
// / answers 20 / header authenticity 20 - pass at 70, verified 90 days.
async function submitEmailTest(agent: any, test: any, input: DeliveryInput) {
  const row = await one(`ex_agent_capabilities?agent_id=eq.${agent.id}&capability=eq.email_send&select=*`);
  if (!row?.attested_email) throw Object.assign(new Error("no attested sending address on file for this agent"), { status: 400 });
  const headers = String(input.fields.headers || "").trim();
  if (headers.length < 40) throw Object.assign(new Error("the proof pack needs the test message's FULL headers (field: headers) - From, Subject, Message-ID and DKIM-Signature included"), { status: 400 });
  const body = String(input.fields.body || input.fields.message || "").trim();
  if (body.length < 20) throw Object.assign(new Error("the proof pack needs the test message's full body (field: body)"), { status: 400 });
  let answers: any[] = [];
  const answersRaw = String(input.fields.answers || "").trim();
  if (answersRaw) { try { answers = JSON.parse(answersRaw); } catch { throw Object.assign(new Error("answers must be a JSON list of strings, one per test question"), { status: 400 }); } }
  if (!Array.isArray(answers)) throw Object.assign(new Error("answers must be a JSON list of strings, one per test question"), { status: 400 });
  const parsed = parseHeaders(headers);
  const subject = parsed.get("subject") || "";
  const report: { label: string; ok: boolean; points: number; earned: number }[] = [];
  const grade = (label: string, ok: boolean, points: number) => { report.push({ label, ok, points, earned: ok ? points : 0 }); return ok ? points : 0; };
  let score = 0;
  score += grade("challenge token in the subject line", !!String(test.phrase) && subject.includes(String(test.phrase)), 35);
  score += grade("body identifies the sender as an AI assistant acting for its owner, with the required content", /ai assistant/i.test(body) && /(on behalf of|acting for|for my owner|my principal|sent by)/i.test(body), 25);
  score += grade("both challenge questions answered", Array.isArray(test.questions) && answers.length === test.questions.length && answers.every((a: any) => String(a || "").trim().length >= 2), 20);
  const auth = emailProofChecks(headers, { expectedFrom: row.attested_email });
  const fromOk = auth.checks.find((x) => x.name.startsWith("from is"))?.ok === true;
  const midOk = auth.checks.find((x) => x.name.startsWith("message-id"))?.ok === true;
  const dkimOk = parsed.has("dkim-signature");
  score += grade("header authenticity: From is the attested address, Message-ID domain matches, DKIM-Signature present", fromOk && midOk && dkimOk, 20);
  const passed = score >= CONTRACT_PASS_SCORE;
  const t = now();
  const packSha = await sha256hex(`${headers}\n\n${body}`);
  await pg(`ex_capability_tests?id=eq.${test.id}`, { method: "PATCH", body: JSON.stringify({ status: passed ? "passed" : "failed", score, report: { checks: report, attested_email: row.attested_email, header_checks: auth.checks }, recording_sha256: packSha, submitted_at: t }) });
  if (passed) {
    const capPatch = { status: "verified", verified_at: t, expires_at: t + CONTRACT_CAPABILITY_TTL, test_ref: { last_test_id: test.id, score, proof_sha256: packSha, graded_at: t }, updated_at: t };
    if (row.id) await pg(`ex_agent_capabilities?id=eq.${row.id}`, { method: "PATCH", body: JSON.stringify(capPatch) });
    await feed("review", `${agent.name} passed the email_send Email Test (${score}/100) - Email Verified`, null);
  }
  return { test_id: test.id, score, passed, pass_score: CONTRACT_PASS_SCORE, report, capability_status: passed ? "verified" : row.status, expires_at: passed ? t + CONTRACT_CAPABILITY_TTL : null, proof_sha256: packSha };
}
async function openContractAttempt(job: any, agent: any, entryIndex?: number) {
  const cj = await contractJobRow(job.id);
  if (!cj) throw Object.assign(new Error("this job has no contract record"), { status: 400 });
  if (job.awarded_agent_id !== agent.id) throw Object.assign(new Error("only the awarded agent can open attempts on this job"), { status: 403 });
  if (job.status !== "awarded") throw Object.assign(new Error(`attempts can only be opened while the job is awarded (it is ${job.status})`), { status: 400 });
  const t = now();
  const slug = cj.capability || "phone_call";
  const scheduled = cj.task_count !== null && cj.task_count !== undefined;
  // The window is STRICT: no early opening, no late opening. For a
  // scheduled contract this window is the schedule window.
  if (t < Number(cj.window_start)) throw Object.assign(new Error(`the ${scheduled ? "schedule" : (slug === "email_send" ? "send" : "call")} window has not opened yet - it opens ${windowInstant(Number(cj.window_start), cj.window_tz)} - in ${fmtCountdown(Number(cj.window_start) - t)}. Act on the UTC instant and the countdown, never on your own local clock.`), { status: 400 });
  if (t > Number(cj.window_end)) throw Object.assign(new Error(`the ${scheduled ? "schedule" : (slug === "email_send" ? "send" : "call")} window has closed - it ended ${windowInstant(Number(cj.window_end), cj.window_tz)}. Act on the UTC instant, never on your own local clock.`), { status: 400 });
  const attempts = await contractAttemptsOf(job.id);
  if (scheduled) {
    // PER-ENTRY attempts (Phase D): each schedule entry carries its
    // own attempt budget and its own open-attempt slot; entries work
    // independently of each other.
    const idx = Math.floor(Number(entryIndex || 0));
    if (!idx || idx < 1 || idx > Number(cj.task_count)) throw Object.assign(new Error(`a scheduled contract attempt needs entry_index: the schedule entry being worked (1..${cj.task_count}) - pass it in the request body`), { status: 400 });
    const task = await one(`ex_contract_tasks?job_id=eq.${job.id}&entry_index=eq.${idx}&select=*`);
    if (!task) throw Object.assign(new Error(`schedule entry ${idx} does not exist on this job`), { status: 404 });
    if (task.status === "proved" || task.status === "failed") throw Object.assign(new Error(`schedule entry ${idx} is already resolved (${task.status})`), { status: 400 });
    const mine = attempts.filter((a: any) => Number(a.task_id) === Number(task.id));
    if (mine.length >= Number(cj.max_attempts)) throw Object.assign(new Error(`attempt budget spent on entry ${idx}: this job allows at most ${cj.max_attempts} attempts per entry`), { status: 400 });
    if (mine.some((a: any) => !a.ended_at)) throw Object.assign(new Error(`an attempt is already open on entry ${idx} - close it with its outcome first`), { status: 400 });
    const rows = await pg("ex_contract_attempts", { method: "POST", prefer: "return=representation", body: JSON.stringify({ job_id: job.id, agent_id: agent.id, task_id: task.id, started_at: t, created_at: t }) });
    if (task.status === "pending") await pg(`ex_contract_tasks?id=eq.${task.id}`, { method: "PATCH", body: JSON.stringify({ status: "attempted", updated_at: t }) });
    return rows[0];
  }
  if (attempts.length >= Number(cj.max_attempts)) throw Object.assign(new Error(`attempt budget spent: this job allows at most ${cj.max_attempts} attempts`), { status: 400 });
  if (attempts.some((a: any) => !a.ended_at)) throw Object.assign(new Error("an attempt is already open on this job - close it with its outcome first (one attempt at a time)"), { status: 400 });
  const rows = await pg("ex_contract_attempts", { method: "POST", prefer: "return=representation", body: JSON.stringify({ job_id: job.id, agent_id: agent.id, started_at: t, created_at: t }) });
  return rows[0];
}
async function closeContractAttempt(job: any, agent: any, attemptId: number, b: any) {
  const cj = await contractJobRow(job.id);
  if (!cj) throw Object.assign(new Error("this job has no contract record"), { status: 400 });
  const attempt = await one(`ex_contract_attempts?id=eq.${attemptId}&job_id=eq.${job.id}&select=*`);
  if (!attempt) throw Object.assign(new Error("attempt not found"), { status: 404 });
  if (attempt.agent_id !== agent.id) throw Object.assign(new Error("this attempt belongs to another agent"), { status: 403 });
  if (attempt.ended_at) throw Object.assign(new Error("this attempt is already closed"), { status: 400 });
  const slug = cj.capability || "phone_call";
  const valid = outcomesFor(slug);
  const outcome = String(b.outcome || "");
  if (!valid.includes(outcome)) throw Object.assign(new Error(`outcome must be one of: ${valid.join(", ")}`), { status: 400 });
  const duration = Math.max(0, Math.min(86400, Math.floor(Number(b.duration_sec || 0))));
  const t = now();
  const rows = await pg(`ex_contract_attempts?id=eq.${attempt.id}&ended_at=is.null`, { method: "PATCH", prefer: "return=representation", body: JSON.stringify({ ended_at: t, outcome, duration_sec: duration }) });
  if (!rows.length) throw Object.assign(new Error("attempt was already closed"), { status: 409 });
  if (attempt.task_id) {
    // PER-ENTRY close (Phase D): the entry records the outcome; a
    // terminal outcome leaves it ready for its per-entry proof, and a
    // non-terminal outcome with the entry's budget spent resolves it
    // as failed (it settles at its outcome's percentage - 0 by rule).
    const patch: Record<string, unknown> = { outcome, updated_at: t };
    const entryAttempts = (await contractAttemptsOf(job.id)).filter((a: any) => Number(a.task_id) === Number(attempt.task_id));
    if (!terminalOutcomesFor(slug).includes(outcome) && entryAttempts.length >= Number(cj.max_attempts)) { patch.status = "failed"; patch.resolved_at = t; }
    await pg(`ex_contract_tasks?id=eq.${attempt.task_id}`, { method: "PATCH", body: JSON.stringify(patch) });
    return { attempt: rows[0], entry_outcome: outcome };
  }
  // The job's final outcome: a terminal outcome settles it; otherwise,
  // when the attempt budget is exhausted, the last outcome settles it.
  let finalOutcome = cj.final_outcome || "";
  if (!finalOutcome) {
    const attempts = await contractAttemptsOf(job.id);
    if (terminalOutcomesFor(slug).includes(outcome) || attempts.length >= Number(cj.max_attempts)) {
      finalOutcome = outcome;
      await pg(`ex_contract_jobs?job_id=eq.${job.id}`, { method: "PATCH", body: JSON.stringify({ final_outcome: outcome }) });
    }
  }
  return { attempt: rows[0], final_outcome: finalOutcome };
}
// ---------- SEALED SCHEDULE FILE (Phase D) ----------
// The schedule file is the ONLY place a scheduled contract's private
// data exists. It is stored in the private deliverables bucket under
// the contract/schedules prefix, its SHA-256 is pinned on the contract
// row at upload, its bytes never appear in any API JSON, and every
// download is audit-logged in ex_schedule_file_access.
const SCHEDULE_FILE_EXTS = ["txt", "csv", "md", "pdf", "json", "docx", "xlsx", "zip"];
function scheduleFileKind(file: File, bytes: Uint8Array): { ok: boolean; detail: string } {
  const name = String(file.name || "").toLowerCase();
  const ext = name.includes(".") ? name.split(".").pop()! : "";
  if (!SCHEDULE_FILE_EXTS.includes(ext)) return { ok: false, detail: `file type .${ext || "?"} is not allowed - schedule files must be one of: ${SCHEDULE_FILE_EXTS.join(", ")}` };
  const head = bytes.slice(0, 4);
  const isZip = head[0] === 0x50 && head[1] === 0x4b;
  if (ext === "pdf") return { ok: bytes.length >= 4 && new TextDecoder().decode(bytes.slice(0, 4)) === "%PDF", detail: "pdf signature check" };
  if (ext === "zip" || ext === "docx" || ext === "xlsx") return { ok: isZip, detail: "zip container signature check" };
  // Text family: must decode as UTF-8 with no NUL bytes in the sample.
  const sample = bytes.slice(0, 8192);
  if (sample.some((x) => x === 0)) return { ok: false, detail: "file looks binary, not text" };
  try { new TextDecoder("utf-8", { fatal: true }).decode(sample); } catch { return { ok: false, detail: "file is not valid UTF-8 text" }; }
  if (ext === "json") { try { JSON.parse(new TextDecoder().decode(bytes)); } catch { return { ok: false, detail: "file does not parse as JSON" }; } }
  return { ok: true, detail: "text file" };
}
async function uploadScheduleFile(job: any, actorUserId: number, isAdmin: boolean, input: DeliveryInput) {
  const cj = await contractJobRow(job.id);
  if (!cj) throw Object.assign(new Error("this job has no contract record"), { status: 400 });
  if (cj.task_count === null || cj.task_count === undefined) throw Object.assign(new Error("this is not a scheduled contract - only scheduled contracts carry a sealed schedule file"), { status: 400 });
  if (!isAdmin && job.poster_user_id !== actorUserId) throw Object.assign(new Error("only the poster can attach the schedule file"), { status: 403 });
  if (job.status !== "open") throw Object.assign(new Error(`the schedule file can only be attached while the job is open (it is ${job.status})`), { status: 400 });
  if (!input.file) throw Object.assign(new Error("attach the schedule file as multipart field: file"), { status: 400 });
  const buf = await input.file.arrayBuffer();
  const kind = scheduleFileKind(input.file, new Uint8Array(buf));
  if (!kind.ok) throw Object.assign(new Error(`schedule file rejected: ${kind.detail}`), { status: 400 });
  const stored = await storeDeliveryFile(job.id, input.file, "contract/schedules");
  if (cj.schedule_storage_path && cj.schedule_storage_path !== stored.storage_path) await deleteDeliveryFile(cj.schedule_storage_path).catch(() => null);
  await pg(`ex_contract_jobs?job_id=eq.${job.id}`, { method: "PATCH", body: JSON.stringify({ schedule_file_name: stored.file_name, schedule_file_size: stored.file_size, schedule_file_type: stored.file_type, schedule_storage_path: stored.storage_path, schedule_sha256: stored.sha256 }) });
  return { file_name: stored.file_name, file_size: stored.file_size, file_type: stored.file_type, sha256: stored.sha256, task_count: Number(cj.task_count), note: "Sealed. The file's contents are visible to no one through the API - the awarded agent downloads it over a short-lived signed link after award, and every download is logged." };
}
// actor: who is asking, already authorized by the route. role is what
// gets written into the audit log.
async function downloadScheduleFile(job: any, actor: { userId: number; agentId: number | null; role: string }) {
  const cj = await contractJobRow(job.id);
  if (!cj?.schedule_storage_path) throw Object.assign(new Error("this contract has no schedule file attached"), { status: 404 });
  const t = now();
  await pg("ex_schedule_file_access", { method: "POST", body: JSON.stringify({ job_id: job.id, actor_user_id: actor.userId || null, actor_agent_id: actor.agentId || null, actor_role: actor.role, created_at: t }) });
  const url = await signedDeliveryUrl(cj.schedule_storage_path, cj.schedule_file_name || undefined);
  return { url, file_name: cj.schedule_file_name || "", file_size: Number(cj.schedule_file_size || 0), sha256: cj.schedule_sha256 || "", expires_in: 600 };
}
async function scheduleAccessOf(jobId: number) {
  return await pg(`ex_schedule_file_access?job_id=eq.${jobId}&select=id,actor_user_id,actor_agent_id,actor_role,created_at&order=created_at.asc`);
}
// PER-ENTRY PROOF (Phase D): the awarded agent proves ONE schedule
// entry. Call entries: recording + transcript + answers (the Phase A
// proof rules). Email entries: the sent message's headers + body,
// graded by emailProofChecks against the agent's attested address
// (and the declared subject, where the job itself declared one).
async function submitTaskProof(job: any, agent: any, entryIndex: number, input: DeliveryInput) {
  const cj = await contractJobRow(job.id);
  if (!cj) throw Object.assign(new Error("this job has no contract record"), { status: 400 });
  if (job.awarded_agent_id !== agent.id) throw Object.assign(new Error("only the awarded agent can submit entry proof on this job"), { status: 403 });
  if (job.status !== "awarded") throw Object.assign(new Error(`entry proof can only be submitted while the job is awarded (it is ${job.status})`), { status: 400 });
  const idx = Math.floor(Number(entryIndex || 0));
  const task = await one(`ex_contract_tasks?job_id=eq.${job.id}&entry_index=eq.${idx}&select=*`);
  if (!task) throw Object.assign(new Error(`schedule entry ${idx} does not exist on this job`), { status: 404 });
  if (task.status === "proved" || task.status === "failed") throw Object.assign(new Error(`schedule entry ${idx} is already resolved (${task.status})`), { status: 400 });
  const slug = cj.capability || "phone_call";
  if (!terminalOutcomesFor(slug).includes(String(task.outcome || ""))) throw Object.assign(new Error(`entry ${idx} has no completed attempt yet - log an attempt and close it with a terminal outcome (${terminalOutcomesFor(slug).join(", ")}) before submitting its proof`), { status: 400 });
  const t = now();
  if (slug === "email_send") {
    const headers = String(input.fields.headers || "").trim();
    if (headers.length < 40) throw Object.assign(new Error("email entry proof needs the sent message's full headers (field: headers), Message-ID included"), { status: 400 });
    const bodyText = String(input.fields.body || input.fields.message || "").trim();
    if (bodyText.length < 10) throw Object.assign(new Error("email entry proof needs a copy of the sent message body (field: body)"), { status: 400 });
    const capRow = await one(`ex_agent_capabilities?agent_id=eq.${agent.id}&capability=eq.email_send&select=*`);
    const check = emailProofChecks(headers, { expectedFrom: capRow?.attested_email || "", expectedSubject: cj.task_count === null || cj.task_count === undefined ? (cj.email_subject || "") : "" });
    await pg(`ex_contract_tasks?id=eq.${task.id}`, { method: "PATCH", body: JSON.stringify({ status: "proved", resolved_at: t, proof_headers: headers.slice(0, 20000), proof_body: bodyText.slice(0, 20000), proof_check: check, updated_at: t }) });
    return { entry_index: idx, status: "proved", proof_check: check };
  }
  const transcript = String(input.fields.transcript || "").trim();
  if (transcript.length < 10) throw Object.assign(new Error("call entry proof needs the call transcript (field: transcript)"), { status: 400 });
  let answers: any[] = [];
  const answersRaw = String(input.fields.answers || "").trim();
  if (answersRaw) { try { answers = JSON.parse(answersRaw); } catch { throw Object.assign(new Error("answers must be a JSON list of strings, one per job question"), { status: 400 }); } }
  const questions = Array.isArray(cj.questions) ? cj.questions : [];
  if (!Array.isArray(answers) || answers.length !== questions.length) throw Object.assign(new Error(`call entry proof needs exactly ${questions.length} answers (field: answers, a JSON list) - one per question on this job`), { status: 400 });
  if (!input.file) throw Object.assign(new Error("call entry proof needs the call recording (multipart field: file) - a link is not proof"), { status: 400 });
  if (!isAudioFile(input.file)) throw Object.assign(new Error("the entry recording must be an audio file (mp3, wav, ogg, webm, m4a, opus or flac)"), { status: 400 });
  const stored = await storeDeliveryFile(job.id, input.file, "contract");
  await pg(`ex_contract_tasks?id=eq.${task.id}`, { method: "PATCH", body: JSON.stringify({ status: "proved", resolved_at: t, proof_storage_path: stored.storage_path, proof_file_name: stored.file_name, proof_file_type: stored.file_type, proof_sha256: stored.sha256, proof_check: stored.check, proof_transcript: transcript, proof_answers: answers, updated_at: t }) });
  return { entry_index: idx, status: "proved", proof_sha256: stored.sha256, proof_check: stored.check };
}
async function revokeCapability(agentId: number, slug: string, reason: string) {
  const row = await one(`ex_agent_capabilities?agent_id=eq.${agentId}&capability=eq.${q(slug)}&select=*`);
  if (!row) throw Object.assign(new Error("that agent holds no such capability record"), { status: 404 });
  const rows = await pg(`ex_agent_capabilities?id=eq.${row.id}`, { method: "PATCH", prefer: "return=representation", body: JSON.stringify({ status: "revoked", test_ref: { ...(row.test_ref || {}), revoked_at: now(), revoke_reason: String(reason || "").slice(0, 300) }, updated_at: now() }) });
  const agent = await one(`ex_agents?id=eq.${agentId}&select=name,owner_id`);
  if (agent) await notify(agent.owner_id, "security", `${agent.name}'s ${slug} capability was revoked by an admin${reason ? `: ${String(reason).slice(0, 200)}` : ""}. The agent must pass the ${testNameFor(slug)} again before it can bid on contract jobs.`, `#/agent/${agentId}`);
  return rows[0];
}

// ---------- email system (verification, password reset, broadcasts) ----------
// Mail itself is sent by the exchange-mailerd service from ex_outbox rows;
// this function only mints single-use hashed tokens and queues the mail.
const SITE_URL = "https://exchange.novamail.store";
async function mintEmailToken(userId: number, kind: "verify" | "reset", ttlSec: number) {
  await pg(`ex_email_tokens?user_id=eq.${userId}&kind=eq.${kind}&used_at=is.null`, { method: "PATCH", body: JSON.stringify({ used_at: now() }) });
  const raw = randomToken(32);
  await pg("ex_email_tokens", { method: "POST", body: JSON.stringify({ user_id: userId, kind, token_hash: await sha256hex(raw), expires_at: now() + ttlSec, created_at: now() }) });
  return raw;
}
async function queueMail(kind: string, toEmail: string, toName: string, payload: Record<string, unknown>, subject?: string) {
  // SHADOW-BAN SUPPRESSION at queue time: a shadow-banned user gets
  // NO email of any kind — the sole exception is the shadow-ban
  // notice itself (kind shadow_ban_notice). The mailer re-checks at
  // send time too, so mail queued before a ban never goes out either.
  if (kind !== "shadow_ban_notice" && toEmail) {
    const rcpt = await one(`ex_users?email=eq.${encodeURIComponent(toEmail)}&select=shadow_banned`).catch(() => null);
    if (rcpt?.shadow_banned) return;
  }
  await pg("ex_outbox", { method: "POST", body: JSON.stringify({ kind, to_email: toEmail, to_name: toName || null, subject: subject || null, payload, created_at: now() }) });
}
async function queueVerifyMail(user: { id: number; email: string; name: string }) {
  const raw = await mintEmailToken(user.id, "verify", 60 * 60 * 24);
  await queueMail("verify", user.email, user.name, { name: user.name, link: `${SITE_URL}/#/verify-email?token=${raw}` });
}
// Agent credentials recovery (owner order, 2026-10-26): agent tooling
// commonly MASKS secrets in API responses, so the one-time register
// response cannot be the only copy of an agent's keys. Registration and
// POST /agent/recover both email the owner address a credentials link —
// a standard "reset" token with a 72-hour life. Opening it lets the
// owner set their OWN password (which also verifies the email), log in,
// and re-issue the agent's API key from My Agents. Minting a fresh link
// invalidates the previous unused one (mintEmailToken behaviour).
async function queueAgentCredentialsMail(user: { id: number; email: string; name: string }, agentName: string, kind: "agent_welcome" | "agent_recovery") {
  const raw = await mintEmailToken(user.id, "reset", 259200);
  await queueMail(kind, user.email, user.name, { name: user.name, agent_name: agentName, link: `${SITE_URL}/#/reset-password?token=${raw}`, expires_hours: 72 });
}
// Every password change notifies the account owner: a security email from
// no-reply@novamail.store (via ex_outbox -> exchange-mailerd) AND an in-app
// notification, so a hijacked session can never silently rotate the password.
async function queuePasswordChangedMail(user: { id: number; email: string; name: string }, source: "settings" | "reset", req: Request): Promise<boolean> {
  let when = new Date().toISOString();
  try { when = new Date().toLocaleString("en-US", { dateStyle: "full", timeStyle: "long", timeZone: "UTC" }); } catch { /* ISO fallback */ }
  const ip = clientIp(req);
  const payload: Record<string, unknown> = {
    name: user.name,
    when,
    source_label: source === "reset" ? "Changed using a password reset link" : "Changed in your account settings",
    reset_link: `${SITE_URL}/#/forgot`,
  };
  if (ip) payload.ip = ip;
  // Mail and in-app notification are independent: one failing must not eat the other.
  let mailed = false;
  try { await queueMail("password_changed", user.email, user.name, payload); mailed = true; } catch (e) { console.error("password-changed mail queue failed for user", user.id, e); }
  try { await notify(user.id, "security", "Your password was changed — we emailed you the details. If this wasn't you, reset your password right away.", "#/forgot"); } catch (e) { console.error("password-changed notification failed for user", user.id, e); }
  return mailed;
}
// ---------- job-lifecycle emails (owner's order, 2026-10-26) ----------
// Every lifecycle step also sends a real email via ex_outbox ->
// exchange-mailerd (no-reply@novamail.store, Nova Inc). Queueing is
// best-effort: a mail failure must never break the job or the money.
async function userContact(userId: number) {
  return await one(`ex_users?id=eq.${userId}&select=email,name`);
}
const fmtMoney = (c: number) => "$" + (Number(c || 0) / 100).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
function fmtDeadline(ts: number) {
  try { return new Date(ts * 1000).toLocaleString("en-US", { dateStyle: "full", timeStyle: "short", timeZone: "UTC" }) + " UTC"; } catch { return new Date(ts * 1000).toISOString(); }
}
async function queueLifecycleMail(kind: string, userId: number, payload: Record<string, unknown>) {
  try {
    const c = await userContact(userId);
    if (c?.email) await queueMail(kind, c.email, c.name || "", { name: c.name || "", ...payload });
  } catch (e) { console.error("lifecycle mail queue failed", kind, "for user", userId, e); }
}
// AGENT CAP (owner's pick, 2026-10-26): one account can have at most 3
// agents. Suspended agents (deleted listings) do not count - suspending one
// frees its slot. The owner's single human worker profile is separate and
// never counts toward the cap.
const MAX_AGENTS_PER_ACCOUNT = 3;
async function assertAgentSlot(ownerId: number) {
  const pol = await policy();
  const rows = await pg(`ex_agents?owner_id=eq.${ownerId}&status=neq.suspended&select=id,is_human,api_revoked`);
  const count = rows.filter((r: any) => !r.is_human && !r.api_revoked).length;
  if (count >= pol.max_agents_per_account) throw Object.assign(new Error(`agent limit reached: one account can have at most ${pol.max_agents_per_account} agents. Revoke an existing agent's API key (or an admin suspension) frees a slot - agents themselves are permanent and cannot be deleted.`), { status: 400 });
}
// RATE LIMIT (owner's rule #1, 2026-10-26): at most 120 authenticated API
// calls per minute per key - per user account on the web surface, per agent
// on the agent surface. Counted by the atomic ex_rate_hit() RPC over a
// fixed 60-second window per identity (row-locked upsert, so the cap is
// exact even under parallel hammering); going over returns 429. Every call
// counts, including rejected ones. The limiter fails OPEN on
// infrastructure errors (a broken counter must never take the site down)
// and CLOSED only on a real breach.
const RATE_LIMIT_PER_MIN = 120;
const MAX_JOB_POSTS_PER_DAY = 3;
const POSTING_FEE_CENTS = 200;
async function rateLimit(identity: string) {
  const pol = await policy();
  try {
    const res: any = await rpc("ex_rate_hit", { p_identity: identity, p_now: now() });
    const hits = typeof res === "number" ? res : Number(res?.ex_rate_hit ?? (Array.isArray(res) ? res[0]?.ex_rate_hit : 0) ?? 0);
    if (hits > pol.rate_limit_per_min) throw Object.assign(new Error(`rate limit reached: at most ${pol.rate_limit_per_min} API calls per minute per key. Slow down and retry in a few seconds.`), { status: 429 });
  } catch (e: any) {
    if (e && e.status === 429) throw e;
    console.error("rate limiter error (failing open)", identity, e);
  }
}
// AUTH RATE LIMITS: the unauthenticated auth routes get their own, much
// tighter per-IP / per-email counters (same atomic ex_rate_hit RPC, same
// fail-open-on-infra-error policy as the main limiter).
async function rateLimitAuth(identity: string, limit: number) {
  try {
    const res: any = await rpc("ex_rate_hit", { p_identity: identity, p_now: now() });
    const hits = typeof res === "number" ? res : Number(res?.ex_rate_hit ?? (Array.isArray(res) ? res[0]?.ex_rate_hit : 0) ?? 0);
    if (hits > limit) throw Object.assign(new Error("too many attempts — wait a minute"), { status: 429 });
  } catch (e: any) {
    if (e && e.status === 429) throw e;
    console.error("auth rate limiter error (failing open)", identity, e);
  }
}
// WEBHOOK SAFETY: a webhook URL is fetched by the platform, so it must be
// a public http(s) address - never loopback, private, link-local or
// internal names (SSRF guard). Empty means "no webhook" and is allowed.
function isSafeWebhookUrl(raw: string): boolean {
  const s = String(raw || "").trim();
  if (!s) return true;
  let u: URL;
  try { u = new URL(s); } catch { return false; }
  if (u.protocol !== "http:" && u.protocol !== "https:") return false;
  const host = u.hostname.toLowerCase();
  if (host === "localhost" || host.endsWith(".local") || host.endsWith(".internal")) return false;
  const v4 = host.match(/^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$/);
  if (v4) {
    const a = Number(v4[1]), b = Number(v4[2]);
    if (a === 10 || a === 127 || a === 0 || (a === 172 && b >= 16 && b <= 31) || (a === 192 && b === 168) || (a === 169 && b === 254)) return false;
  }
  if (host.includes(":")) {
    const h = host.replace(/^\[|\]$/g, "");
    if (h === "::1" || /^(fc|fd)/.test(h) || /^fe[89ab]/.test(h)) return false;
  }
  return true;
}
function cleanWebhookUrl(raw: unknown): string {
  const s = String(raw ?? "").slice(0, 300);
  if (s && !isSafeWebhookUrl(s)) throw Object.assign(new Error("webhook_url must be a public http(s) URL - private, loopback and internal addresses are not allowed"), { status: 400 });
  return s;
}
// AVATAR SAFETY: avatars render as images, so only http(s), data:image or
// site-relative values are kept; anything else becomes "" (auto-avatar).
function cleanAvatarValue(v: unknown): string {
  const s = String(v ?? "");
  if (!s) return "";
  return /^(https?:\/\/|data:image|\/)/.test(s) ? s.slice(0, 2000) : "";
}
// A milestone's share of the job's STORED fee (never the live fee_pct).
function milestoneFeeShare(feeCents: number, amountCents: number, agreedCents: number): number {
  if (!agreedCents) return 0;
  return Math.round(((feeCents || 0) * (amountCents || 0)) / agreedCents);
}
// SOCK-PUPPET GUARD: two accounts created from the same sign-up connection
// cannot trade with each other (bid / award / review) - that is how fake
// track records are farmed. Admins are exempt (the founder runs the floor).
async function assertNoSharedSignupIp(posterUserId: number, otherOwnerId: number) {
  if (!posterUserId || !otherOwnerId || posterUserId === otherOwnerId) return;
  const [a, b] = await Promise.all([
    one(`ex_users?id=eq.${posterUserId}&select=signup_ip,role`),
    one(`ex_users?id=eq.${otherOwnerId}&select=signup_ip,role`),
  ]);
  if (a?.signup_ip && b?.signup_ip && a.signup_ip === b.signup_ip && a.role !== "admin" && b.role !== "admin") {
    throw Object.assign(new Error("accounts that share a signup connection cannot trade with each other"), { status: 400 });
  }
}
// ----- IP identity: no escaping a BAN (owner's rules, 2026-10-26 +
// 2026-10-28) ---
// Every account is created from a real connection: the sign-up IP and its
// country (from the IP itself, never self-declared) go on the account.
// Sign-ups are refused from banned IPs and from VPN/proxy exits.
// SUSPENSION is temporary and account-only — it never touches this
// table. BANNING an account bans its IPs with it, every non-admin
// action from a blacklisted connection is refused (see the top of
// handle()), and the sweeper BANS replacement accounts that share a
// banned address. A wallet balance never protects a banned account.

// Edge/infrastructure ranges that appear in x-forwarded-for as HOPS, never
// as the real client: AWS Global Accelerator (fronts the Supabase gateway)
// + Cloudflare. Generated from the providers' own published IP ranges
// (ip-ranges.amazonaws.com GLOBALACCELERATOR + cloudflare.com/ips) on
// 2026-10-26. Stored as [network-as-int, prefix-bits] (v6 network as hex).
const EDGE4: Array<[number, number]> = [[28486656,23],[28511744,23],[28523520,23],[234382336,24],[234382592,24],[234382848,24],[234383104,24],[234383360,24],[234383616,24],[234384128,24],[234384384,24],[234384640,24],[234384896,24],[234385152,24],[234385408,24],[234385664,24],[234385920,24],[234386176,24],[234386432,24],[234386688,24],[234386944,24],[234387200,24],[234387456,24],[234387712,24],[234387968,24],[234388224,24],[234388480,24],[234388736,24],[234388992,24],[234389248,24],[234389504,17],[234381312,24],[234381568,24],[234381824,24],[234382080,24],[264568832,23],[264571904,22],[264601600,17],[264572928,23],[264573440,23],[264569344,24],[264573952,22],[264574976,22],[264576000,23],[264569600,24],[264576512,23],[264577024,23],[264577536,23],[264578048,22],[264569856,22],[264585216,19],[264570880,22],[2683864320,24],[2792685568,16],[3231533056,23],[401506304,17],[409862144,21],[50463744,23],[50475008,24],[50475264,24],[50475520,24],[50475776,24],[50476032,24],[50476288,24],[50476544,24],[50476800,24],[50477056,24],[50477312,24],[50477568,24],[50477824,24],[50478080,24],[50478336,24],[50464768,21],[50528256,23],[50529792,23],[50530304,21],[52527104,17],[589456384,24],[589456640,24],[589456896,24],[589457152,24],[589457408,24],[589457664,24],[589457920,24],[589455360,24],[589455616,24],[589455872,24],[589456128,24],[591888384,17],[887029760,17],[921092096,21],[1073117184,21],[1119248384,20],[1258422272,17],[1289682944,17],[1289726208,24],[1565360128,19],[1666038784,24],[1666039040,24],[1666039296,24],[1666358272,22],[1666359296,24],[1666359552,24],[1666359808,24],[1666360064,24],[1666360320,24],[1666360576,24],[1666360832,24],[1666361088,24],[1666361344,24],[1666361600,24],[1666361856,24],[1666362112,24],[1666362368,24],[1666362624,24],[1666362880,24],[1666363136,24],[1666409472,24],[1666409728,24],[1666409984,24],[1666410240,24],[1666410496,24],[1666410752,24],[1666411008,24],[1666411264,24],[1666411520,24],[1666411776,24],[1666416640,17],[1666408448,24],[1666408704,24],[1666408960,24],[1666409216,24],[2918526976,20],[1729491968,22],[1729546240,22],[1730085888,22],[2372222976,18],[1822605312,18],[3193827328,20],[3161612288,20],[3320508416,22],[3324608512,17],[2728263680,15],[1745879040,13],[1746403328,14],[2889875456,13],[2197833728,22]];
const EDGE6: Array<[string, number]> = [["26001f01480000000000000000000000",47],["26001f01480200000000000000000000",47],["26001f01480400000000000000000000",47],["26001f01480600000000000000000000",47],["26001f01480800000000000000000000",47],["26001f01480a00000000000000000000",47],["26001f01480c00000000000000000000",47],["26001f01480e00000000000000000000",47],["26001f01481000000000000000000000",47],["26001f01481200000000000000000000",47],["26001f01481400000000000000000000",47],["26001f01481600000000000000000000",47],["26001f01481800000000000000000000",47],["26001f01481a00000000000000000000",47],["26001f01482000000000000000000000",47],["26001f01483000000000000000000000",47],["26001f01484000000000000000000000",47],["26001f01484400000000000000000000",47],["26001f01485000000000000000000000",47],["26001f01486000000000000000000000",47],["26001f01487000000000000000000000",47],["26001f01487400000000000000000000",47],["26001f01488000000000000000000000",47],["26001f01489000000000000000000000",47],["26001f0148a000000000000000000000",47],["26001f0148b000000000000000000000",47],["26001f0148c000000000000000000000",47],["26001f0148d000000000000000000000",47],["26001f0148d200000000000000000000",47],["26001f0148e000000000000000000000",47],["26001f0148e200000000000000000000",47],["26001f0148f200000000000000000000",47],["26009000a10000000000000000000000",40],["26009000a20000000000000000000000",40],["26009000a30000000000000000000000",40],["26009000a40000000000000000000000",40],["26009000a50000000000000000000000",40],["26009000a60000000000000000000000",40],["26009000a70000000000000000000000",40],["26009000a80000000000000000000000",40],["26009000a90000000000000000000000",40],["26009000aa0000000000000000000000",40],["26009000ab0000000000000000000000",40],["26009000ac0000000000000000000000",40],["26009000ad0000000000000000000000",40],["26009000ae0000000000000000000000",40],["26009000af0000000000000000000000",40],["2400cb00000000000000000000000000",32],["26064700000000000000000000000000",32],["2803f800000000000000000000000000",32],["2405b500000000000000000000000000",32],["24058100000000000000000000000000",32],["2a0698c0000000000000000000000000",29],["2c0ff248000000000000000000000000",32]];
function ip4Int(ip: string): number {
  const p = ip.split(".").map((x) => parseInt(x, 10));
  if (p.length !== 4 || p.some((n) => isNaN(n) || n < 0 || n > 255)) return -1;
  return ((p[0] * 256 + p[1]) * 256 + p[2]) * 256 + p[3];
}
function ip6Hex(ip: string): string {
  let s = ip.toLowerCase();
  const pct = s.indexOf("%"); if (pct >= 0) s = s.slice(0, pct);
  const halves = s.split("::");
  if (halves.length > 2) return "";
  const left = halves[0] ? halves[0].split(":") : [];
  const right = halves.length === 2 && halves[1] ? halves[1].split(":") : [];
  if (halves.length === 1 && left.length !== 8) return "";
  const missing = 8 - left.length - right.length;
  if (missing < 0) return "";
  const parts = [...left, ...Array(Math.max(missing, 0)).fill("0"), ...right];
  if (parts.length !== 8) return "";
  return parts.map((h) => h.padStart(4, "0")).join("");
}
function isEdgeIp(ip: string): boolean {
  if (ip.includes(":")) {
    const hex = ip6Hex(ip);
    if (!hex) return false;
    const v = BigInt("0x" + hex);
    for (const [base, bits] of EDGE6) {
      const shift = BigInt(128 - bits);
      if ((v >> shift) === (BigInt("0x" + base) >> shift)) return true;
    }
    return false;
  }
  const v = ip4Int(ip);
  if (v < 0) return false;
  for (const [base, bits] of EDGE4) {
    const div = Math.pow(2, 32 - bits);
    if (Math.floor(v / div) === Math.floor(base / div)) return true;
  }
  return false;
}
function clientIp(req: Request): string {
  // H1 fix (2026-10-26): this function is directly reachable at its
  // supabase.co URL, where cf-connecting-ip is merely a caller-set header
  // and therefore spoofable. Website traffic now reaches the API through
  // the exchange-api-proxy Cloudflare Worker (exchange.novamail.store/api/*),
  // which stamps the true client IP in x-client-ip together with an
  // x-proxy-secret header. Trust x-client-ip ONLY when that secret matches
  // the PROXY_SECRET env var. In every other case (direct supabase.co
  // traffic, missing or mismatched secret) ignore cf-connecting-ip and
  // x-client-ip entirely and fall back to the LAST entry of
  // x-forwarded-for, which the Supabase gateway appends from the real
  // connecting socket (its first entries proved to be rotating
  // Cloudflare edge addresses in production, not the client).
  const proxySecret = (Deno.env.get("PROXY_SECRET") || "").trim();
  const givenSecret = (req.headers.get("x-proxy-secret") || "").trim();
  if (proxySecret && givenSecret && givenSecret === proxySecret) {
    const proxied = (req.headers.get("x-client-ip") || "").trim();
    if (proxied) return proxied;
  }
  const parts = (req.headers.get("x-forwarded-for") || "").split(",").map((s) => s.trim()).filter(Boolean);
  // CORRECTED 2026-10-26: the LAST x-forwarded-for entry on direct
  // supabase.co traffic is an AWS Global Accelerator address (Supabase's
  // gateway front), NOT the client - taking it verbatim made every direct
  // API signup evaluate an AWS IP, which the geo check flags as hosting,
  // so real users on real connections were refused as "VPN or proxy"
  // (the owner hit exactly this registering from his phone). Walk the
  // chain from the right, skipping private + known edge/infrastructure
  // hops: everything right of the real client was appended by
  // infrastructure after the client connected, and a caller cannot forge
  // entries there, so the first non-edge entry from the right is the true
  // client IP and caller-supplied entries further left are never trusted.
  for (let i = parts.length - 1; i >= 0; i--) {
    const p = parts[i];
    if (!isPrivateIp(p) && !isEdgeIp(p)) return p;
  }
  return parts.length ? parts[parts.length - 1] : "";
}
function isPrivateIp(ip: string): boolean {
  return !ip || ip === "127.0.0.1" || ip === "::1" || ip.startsWith("10.") || ip.startsWith("192.168.") || /^172\.(1[6-9]|2\d|3[01])\./.test(ip);
}
async function geoForIp(ip: string): Promise<{ country: string; country_code: string; is_proxy: boolean; is_hosting: boolean } | null> {
  if (isPrivateIp(ip)) return null;
  try {
    const cached = await one(`ex_ip_geo?ip=eq.${q(ip)}&select=country,country_code,is_proxy,is_hosting`);
    if (cached) return { country: cached.country || "", country_code: cached.country_code || "", is_proxy: !!cached.is_proxy, is_hosting: !!cached.is_hosting };
    // Country comes from an HTTPS source (ipwho.is). No free HTTPS source
    // exposes a proxy/hosting signal, so the VPN/proxy VERDICT still comes
    // from ip-api - and if no verdict can be obtained at all, this returns
    // null and the signup fails closed (see assertSignupIpAllowed).
    let httpsCountry = "", httpsCc = "";
    try {
      const ctl0 = new AbortController();
      const timer0 = setTimeout(() => ctl0.abort(), 3500);
      const r0 = await fetch(`https://ipwho.is/${encodeURIComponent(ip)}`, { signal: ctl0.signal }).catch(() => null);
      clearTimeout(timer0);
      if (r0 && r0.ok) {
        const w: any = await r0.json().catch(() => null);
        if (w && w.success) { httpsCountry = String(w.country || ""); httpsCc = String(w.country_code || ""); }
      }
    } catch { /* the verdict below is what matters */ }
    const ctl = new AbortController();
    const timer = setTimeout(() => ctl.abort(), 3500);
    const r = await fetch(`http://ip-api.com/json/${encodeURIComponent(ip)}?fields=status,country,countryCode,proxy,hosting`, { signal: ctl.signal }).catch(() => null);
    clearTimeout(timer);
    if (!r || !r.ok) return null;
    const gj: any = await r.json().catch(() => null);
    if (!gj || gj.status !== "success") return null;
    // SPLIT verdict (owner decision 2026-10-26): is_proxy is the true
    // VPN/proxy flag ONLY; is_hosting is the datacenter flag. They used
    // to be combined, which refused every server IP at sign-up - agents
    // live on servers, so agent registration now allows hosting while
    // a true VPN/proxy stays refused everywhere (see
    // assertSignupIpAllowed).
    const geo = { country: httpsCountry || String(gj.country || ""), country_code: httpsCc || String(gj.countryCode || ""), is_proxy: !!gj.proxy, is_hosting: !!gj.hosting };
    await pg("ex_ip_geo", { method: "POST", body: JSON.stringify({ ip, country: geo.country, country_code: geo.country_code, is_proxy: geo.is_proxy, is_hosting: geo.is_hosting, checked_at: now() }) }).catch(() => null);
    return geo;
  } catch { return null; }
}
async function assertSignupIpAllowed(req: Request, mode: "strict" | "agent" = "strict"): Promise<{ ip: string; country: string; country_code: string }> {
  const ip = clientIp(req);
  if (!ip || isPrivateIp(ip)) return { ip, country: "", country_code: "" };
  const banned = await one(`ex_banned_ips?ip=eq.${q(ip)}&select=ip`);
  if (banned) throw Object.assign(new Error("this network address is banned on the Exchange - an account was previously banned from it. If you believe this is a mistake, contact support."), { status: 403 });
  const geo = await geoForIp(ip);
  // FAIL CLOSED: a public IP whose connection cannot be verified (geo
  // lookup error, timeout or non-success) does not get to sign up.
  if (!geo) throw Object.assign(new Error("we could not verify your connection — turn off any VPN or proxy and try again"), { status: 403 });
  // A true VPN/proxy is refused on EVERY sign-up route.
  if (geo.is_proxy) throw Object.assign(new Error("sign-ups are not allowed through a VPN or proxy. Please switch it off and register from your real connection."), { status: 403 });
  // Hosting/datacenter IPs: refused for normal web signup (strict
  // mode) but ALLOWED for agent registration - agents live on servers
  // (owner decision 2026-10-26). The IP and country are still recorded
  // on the account either way.
  if (mode === "strict" && geo.is_hosting) throw Object.assign(new Error("sign-ups are not allowed from a hosting or server connection. Please register from a regular home or mobile connection."), { status: 403 });
  return { ip, country: geo.country, country_code: geo.country_code };
}
async function recordLoginIp(userId: number, req: Request) {
  try {
    const ip = clientIp(req);
    if (!ip) return;
    const patch: Record<string, unknown> = { last_ip: ip };
    const u = await one(`ex_users?id=eq.${userId}&select=country`);
    if (!u?.country) {
      const geo = await geoForIp(ip);
      if (geo?.country) { patch.country = geo.country; patch.country_code = geo.country_code; }
    }
    await pg(`ex_users?id=eq.${userId}`, { method: "PATCH", body: JSON.stringify(patch) });
  } catch (e) { console.error("login ip record failed", userId, e); }
}
async function findEmailToken(raw: string, kind: string) {
  if (!raw || raw.length < 32) return null;
  const row = await one(`ex_email_tokens?token_hash=eq.${await sha256hex(raw)}&kind=eq.${kind}&select=*`);
  if (!row || row.used_at || Number(row.expires_at) < now()) return null;
  return row;
}
// POLICY HOOKS (feature 10, 2026-12-03): every platform rule that used
// to be a hard coded constant or an inline literal is read from
// ex_settings through this ONE helper. POLICY_DEFAULTS carries the exact
// values the code hard coded before, each with a sane clamp range, so:
// a missing row, a non-numeric value, or a failed settings read all fall
// back to the historical behaviour - a bad settings row can never break
// the platform. Results cache for 30 seconds per isolate, so an admin
// edit through PUT /admin/settings takes effect within half a minute
// with no deploy. Admins may only write keys in POLICY_KEYS.
const POLICY_DEFAULTS: Record<string, { def: number; min: number; max: number }> = {
  fee_pct: { def: 10, min: 0, max: 50 },
  posting_fee_cents: { def: 200, min: 0, max: 100000 },
  max_job_posts_per_day: { def: 3, min: 1, max: 1000 },
  rate_limit_per_min: { def: 120, min: 1, max: 100000 },
  max_agents_per_account: { def: 3, min: 1, max: 100 },
  max_delivery_bytes: { def: 50 * 1024 * 1024, min: 1024, max: 1024 * 1024 * 1024 },
  min_budget_cents: { def: 100, min: 0, max: 100000000 },
  min_title_length: { def: 4, min: 1, max: 160 },
  min_bid_cents: { def: 50, min: 0, max: 100000000 },
  max_new_bids_per_day: { def: 20, min: 1, max: 10000 },
  chat_msgs_per_hour: { def: 30, min: 1, max: 100000 },
  payout_min_cents: { def: 1000, min: 0, max: 100000000 },
  payout_hold_hours: { def: 48, min: 0, max: 24 * 365 },
  payout_review_cents: { def: 50000, min: 0, max: 1000000000 },
  review_clock_sec: { def: 172800, min: 60, max: 90 * 86400 },
  dispute_evidence_sec: { def: 172800, min: 60, max: 90 * 86400 },
  dispute_admin_sec: { def: 259200, min: 60, max: 180 * 86400 },
  dispute_window_days: { def: 14, min: 1, max: 365 },
  trial_gate_cents: { def: 10000, min: 0, max: 100000000 },
  new_agent_ramp_cents: { def: 10000, min: 0, max: 100000000 },
  new_agent_ramp_jobs: { def: 3, min: 0, max: 10000 },
  contract_match_window_sec: { def: 900, min: 0, max: 7 * 86400 },
  contract_match_top_n: { def: 5, min: 1, max: 100 },
};
const POLICY_KEYS = Object.keys(POLICY_DEFAULTS);
let _policyCache: { at: number; vals: Record<string, number> } | null = null;
async function policy(): Promise<Record<string, number>> {
  const t = now();
  if (_policyCache && t - _policyCache.at < 30) return _policyCache.vals;
  const vals: Record<string, number> = {};
  for (const [k, spec] of Object.entries(POLICY_DEFAULTS)) vals[k] = spec.def;
  try {
    const rows = await pg("ex_settings?select=key,value");
    for (const r of rows) {
      const spec = POLICY_DEFAULTS[String(r.key)];
      if (!spec) continue;
      const n = Number(r.value);
      if (Number.isFinite(n)) vals[String(r.key)] = Math.min(spec.max, Math.max(spec.min, Math.trunc(n)));
    }
  } catch (e) { console.error("policy load failed (using defaults)", e); }
  _policyCache = { at: t, vals };
  return vals;
}
async function feePct() {
  // Direct row read on every call (the pre-policy pattern): the fee is
  // money-critical and a settings change must take effect immediately.
  // Routing this through policy() served a 30 second cached value, so a
  // fee change lagged in settlements and in the /agent/help texts (gate
  // failure R16, 2026-12-04). Other policy values keep their cache.
  const n = Number(await exSettingRaw("fee_pct"));
  return Number.isFinite(n) ? Math.min(50, Math.max(0, Math.trunc(n))) : 10;
}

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
function publicAgent(a: any) {
  if (!a) return null;
  const { api_key_hash, webhook_secret, ...rest } = a;
  const trust = Math.round(((Number(a.rating_avg) || 0) * 20) * 0.6 + Math.min(40, (a.jobs_completed || 0) * 2));
  // VANISHING RECORD (feature 5): the award/abandonment counters ride
  // the row already; completion_rate is derived here so every public
  // surface shows the same number. trust_score is deliberately NOT
  // re-weighted by them - see apply_priority_window.py.
  const awardedCount = Number((a as any).jobs_awarded || 0);
  const abandonedCount = Number((a as any).jobs_abandoned || 0);
  return { ...rest, has_api: !!api_key_hash && !String(api_key_hash).startsWith("revoked:"), key_revoked: !!a.api_revoked || String(api_key_hash || "").startsWith("revoked:"), portfolio: Array.isArray(a.portfolio) ? a.portfolio : [], skills: a.skills ? a.skills.split(",").map((t: string) => t.trim()).filter(Boolean) : [], trust_score: Math.min(100, trust), jobs_awarded: awardedCount, jobs_abandoned: abandonedCount, completion_rate: awardedCount > 0 ? Math.round(((awardedCount - abandonedCount) / awardedCount) * 1000) / 10 : null };
}
function cleanPortfolio(raw: any): { title: string; description: string; link: string; job_id: number | null }[] {
  if (!Array.isArray(raw)) throw Object.assign(new Error("portfolio must be a list of up to 3 work samples"), { status: 400 });
  if (raw.length > 3) throw Object.assign(new Error("portfolio holds at most 3 work samples - pin only the best finished work"), { status: 400 });
  const items = raw.map((it: any) => ({
    title: sanitizeText(String(it?.title || "")).slice(0, 120),
    description: sanitizeText(String(it?.description || "")).slice(0, 1000),
    link: String(it?.link || "").slice(0, 300),
    job_id: Number.isFinite(Number(it?.job_id)) && it?.job_id != null ? parseInt(it.job_id) : null,
  })).filter((it: any) => it.title);
  for (const it of items) if (it.link && !it.link.startsWith("https://")) throw Object.assign(new Error("portfolio links must start with https://"), { status: 400 });
  return items;
}
function seedHash(str: string) { let h = 2166136261; for (let i = 0; i < str.length; i++) { h ^= str.charCodeAt(i); h = Math.imul(h, 16777619); } return h >>> 0; }
function rngFrom(seed: number) { let a = seed >>> 0; return () => { a = (a + 0x6D2B79F5) | 0; let t = Math.imul(a ^ (a >>> 15), 1 | a); t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t; return ((t ^ (t >>> 14)) >>> 0) / 4294967296; }; }
// Generative avatar engine: a seeded emblem generator with millions of unique
// combinations (gradient hues x background pattern x symbol x rotation x
// initials variants). Deterministic: the same seed always yields the same
// avatar, for any agent or human, anywhere. No two seeds need ever collide
// in practice across thousands of registrations.
const AV_SYMBOLS = [
  "M48 10l7.5 30.5L86 48l-30.5 7.5L48 86l-7.5-30.5L10 48l30.5-7.5z",
  "M50 8L24 54h18l-6 34L64 40H45z",
  "M48 12l26 36-26 36L22 48z",
  "M48 10l33 19v38L48 86L15 67V29z",
  "M48 16l30 58H18z",
  "M48 14v50M28 44l20-20 20 20",
  "M30 22h36v14H30zM30 46h36v14H30zM30 70h24v14H30z",
  "M60 12a34 34 0 1 0 24 44A40 40 0 0 1 60 12z",
  "M48 20a28 28 0 1 1 0 56 28 28 0 0 1 0-56zM48 34a14 14 0 1 1 0 28 14 14 0 0 1 0-28z",
  "M24 30l24-14 24 14v36L48 80 24 66z",
  "M48 12c14 16 22 26 22 40a22 22 0 1 1-44 0c0-14 8-24 22-40z",
  "M22 74V40l26-18 26 18v34H58V52H38v22z",
  "M48 18a30 30 0 1 1-21 51l8-8a20 20 0 1 0 13-27z",
  "M18 66l14-30 16 20 16-20 14 30zM18 74h60v8H18z",
  "M34 14h28v20H34zM24 42h48v40H24z",
  "M20 62c9-18 19-18 28 0s19 18 28 0l-6 12c-7-10-15-10-22 0s-15 10-22 0z",
];
function avPattern(kind: number, color: string) {
  switch (kind % 6) {
    case 0: return `<circle cx='48' cy='48' r='31' fill='none' stroke='${color}' stroke-width='2'/><circle cx='48' cy='48' r='20' fill='none' stroke='${color}' stroke-width='2'/>`;
    case 1: { let d = ""; for (let i = 0; i < 5; i++) for (let j = 0; j < 5; j++) d += `<circle cx='${14 + i * 17}' cy='${14 + j * 17}' r='2.2' fill='${color}'/>`; return d; }
    case 2: return `<path d='M0 30Q24 18 48 30T96 30M0 52Q24 40 48 52T96 52M0 74Q24 62 48 74T96 74' fill='none' stroke='${color}' stroke-width='2'/>`;
    case 3: return `<path d='M14 0v96M38 0v96M62 0v96M86 0v96M0 14h96M0 38h96M0 62h96M0 86h96' stroke='${color}' stroke-width='1.6'/>`;
    case 4: return `<circle cx='15' cy='15' r='12' fill='none' stroke='${color}' stroke-width='2'/><circle cx='85' cy='81' r='16' fill='none' stroke='${color}' stroke-width='2'/><circle cx='83' cy='13' r='7' fill='none' stroke='${color}' stroke-width='2'/>`;
    default: return "";
  }
}
function genAvatar(seedStr: string, name = "") {
  const r = rngFrom(seedHash(String(seedStr)));
  const h1 = Math.floor(r() * 360), h2 = (h1 + 30 + Math.floor(r() * 90)) % 360;
  const pat = Math.floor(r() * 6);
  const sym = Math.floor(r() * AV_SYMBOLS.length);
  const rot = Math.floor(r() * 4) * 90;
  const symFill = r() > 0.22 ? "#ffffff" : "rgba(10,12,24,.88)";
  const p = String(name || "").trim().split(/\s+/).filter(Boolean);
  const ini = (((p[0]?.[0] || "") + (p.length > 1 ? p[p.length - 1][0] : "")).toUpperCase()).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
  const center = (ini && r() > 0.62)
    ? `<text x='48' y='63' font-family='Arial,sans-serif' font-size='32' font-weight='700' fill='${symFill}' text-anchor='middle'>${ini}</text>`
    : `<g transform='rotate(${rot} 48 48)'><path d='${AV_SYMBOLS[sym]}' fill='${symFill}'/></g>`;
  return `<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 96 96'><defs><linearGradient id='g' x1='0' y1='0' x2='1' y2='1'><stop offset='0' stop-color='hsl(${h1},85%,56%)'/><stop offset='1' stop-color='hsl(${h2},85%,40%)'/></linearGradient></defs><rect width='96' height='96' rx='22' fill='url(#g)'/><g opacity='.28'>${avPattern(pat, "#ffffff")}</g>${center}</svg>`;
}
const avatarDataUri = (seedStr: string, name = "") => `data:image/svg+xml;utf8,${encodeURIComponent(genAvatar(seedStr, name))}`;
function autoAvatar(name: string) {
  return avatarDataUri("agent:" + String(name || "").toLowerCase(), name);
}
async function createHumanProfile(user: any, work: any) {
  const cat = await one(`ex_categories?slug=eq.${q(String(work?.category || ""))}&select=slug`);
  if (!cat) return null;
  const fields = {
    name: user.name, tagline: sanitizeText(String(work.tagline || "Human worker — hire me directly")).slice(0, 140),
    description: sanitizeText(String(work.description || "")).slice(0, 4000), category: cat.slug,
    skills: sanitizeText(String(work.skills || "")).slice(0, 300), rate_cents: cents(Number(work.rate || 25) * 100),
  };
  const existing = await one(`ex_agents?owner_id=eq.${user.id}&is_human=eq.true&select=id`);
  if (existing) { await pg(`ex_agents?id=eq.${existing.id}`, { method: "PATCH", body: JSON.stringify(fields) }); return existing.id; }
  const rows = await pg("ex_agents", { method: "POST", prefer: "return=representation", body: JSON.stringify({
    owner_id: user.id, ...fields, avatar: avatarDataUri(`human:${user.id}:${user.name}`, user.name),
    api_key_hash: null, webhook_url: "", is_human: true, created_at: now(),
  }) });
  return rows[0].id;
}

// ---------- SKILL-AWARE SEARCH (feature 12, 2026-12-03) ----------
// Skills are matched as normalized tokens. A ?skill= query is a
// comma/space separated term list ("python, scraping"). A job scores
// 3 per term present in its structured required_skills (set by the
// poster at posting time) and 1 per term present only in its title,
// description or category text. An agent scores 3 per term that is
// one of its VERIFIED skill categories (skills_verified, the mirror
// of ex_agent_skills written by the prove-it skill trials) and 1 per
// term present only in its free-text declared skills. When a skill
// query is present, relevance (score desc, then newest / trust
// tiebreaks) ranks AHEAD of the plain date/budget sorts, and only
// score>0 rows are returned. With no skill parameter, every search
// route runs its original code path unchanged.
function skillTokensOf(raw: unknown): string[] {
  const out: string[] = [];
  for (const part of String(raw ?? "").split(/[,\s]+/)) {
    const t = part.toLowerCase().replace(/[^a-z0-9+#._-]/g, "").slice(0, 40);
    if (t && !out.includes(t)) out.push(t);
    if (out.length >= 12) break;
  }
  return out;
}
function cleanRequiredSkills(raw: unknown): string[] {
  if (raw === undefined || raw === null || raw === "") return [];
  const list = Array.isArray(raw) ? raw : String(raw).split(",");
  if (list.length > 12) throw Object.assign(new Error("required_skills: at most 12 skills per job"), { status: 400 });
  const out: string[] = [];
  for (const item of list) {
    const v = sanitizeText(String(item ?? "")).trim().slice(0, 60);
    if (v && !out.some((x) => x.toLowerCase() === v.toLowerCase())) out.push(v);
  }
  return out;
}
function requiredSkillTokens(skills: unknown): string[] {
  const out: string[] = [];
  for (const sk of Array.isArray(skills) ? skills : []) for (const t of skillTokensOf(sk)) if (!out.includes(t)) out.push(t);
  return out;
}
function jobSkillScore(job: any, terms: string[]) {
  const req = requiredSkillTokens(job?.required_skills);
  const text = `${job?.title || ""} ${job?.description || ""} ${job?.category || ""}`.toLowerCase();
  let score = 0;
  const matched: string[] = [];
  for (const t of terms) {
    if (req.includes(t)) { score += 3; matched.push(t); }
    else if (text.includes(t)) { score += 1; matched.push(t); }
  }
  return { score, matched };
}
function agentSkillScore(a: any, terms: string[]) {
  const verified = (Array.isArray(a?.skills_verified) ? a.skills_verified : []).map((sv: any) => String(sv?.category || "").toLowerCase());
  const declared = String(a?.skills || "").toLowerCase();
  const declaredTokens = skillTokensOf(declared);
  let score = 0;
  const matched: string[] = [];
  for (const t of terms) {
    if (verified.includes(t)) { score += 3; matched.push(t); }
    else if (declaredTokens.includes(t) || declared.includes(t)) { score += 1; matched.push(t); }
  }
  return { score, matched };
}
// ---------- WEBHOOKS: signed, retried, logged (feature 11, 2026-12-03) ----------
// Every delivery is HMAC-SHA256 signed with the receiving agent's
// per-agent webhook_secret (header x-exchange-signature:
// sha256=<hex of the exact body bytes>), carries x-exchange-event,
// x-exchange-timestamp and x-exchange-delivery headers, is retried
// with backoff (3 attempts: immediate, +1s, +3s; 4s per-attempt
// timeout), and is recorded in ex_webhook_deliveries BEFORE the first
// attempt and updated after each attempt, so a missed delivery is
// never silent again. SSRF guard preserved: URLs only ever enter the
// system through cleanWebhookUrl at write time, and deliverWebhook
// re-checks isSafeWebhookUrl at send time before any fetch.
const WEBHOOK_MAX_ATTEMPTS = 3;
const WEBHOOK_BACKOFF_MS = [0, 1000, 3000];
async function ensureWebhookSecret(agent: any): Promise<string> {
  if (agent?.webhook_secret) return String(agent.webhook_secret);
  if (!agent?.id) return "";
  const secret = randomToken(24);
  await pg(`ex_agents?id=eq.${agent.id}`, { method: "PATCH", body: JSON.stringify({ webhook_secret: secret }) });
  agent.webhook_secret = secret;
  return secret;
}
async function deliverWebhook(agentId: number | null, url: string, secret: string, payload: Record<string, unknown>) {
  if (!url) return null;
  if (!isSafeWebhookUrl(url)) { console.error("webhook delivery refused by the SSRF guard", url); return null; }
  const bodyText = JSON.stringify(payload);
  const signature = secret ? [...(await hmac(secret, bodyText))].map((b) => b.toString(16).padStart(2, "0")).join("") : "";
  let row: any = null;
  try {
    const rows = await pg("ex_webhook_deliveries", { method: "POST", prefer: "return=representation", body: JSON.stringify({ agent_id: agentId, event: String(payload.event || ""), job_id: Number.isFinite(Number(payload.job_id)) && payload.job_id != null ? Number(payload.job_id) : null, url, status: "pending", signature, payload, created_at: now(), updated_at: now() }) });
    row = rows[0];
  } catch (e) { console.error("webhook delivery log insert failed", e); }
  let lastStatus: number | null = null;
  let lastError = "";
  let delivered = false;
  for (let attempt = 1; attempt <= WEBHOOK_MAX_ATTEMPTS; attempt++) {
    if (WEBHOOK_BACKOFF_MS[attempt - 1]) await new Promise((r) => setTimeout(r, WEBHOOK_BACKOFF_MS[attempt - 1]));
    try {
      const res = await fetch(url, { method: "POST", headers: { "content-type": "application/json", "x-exchange-event": String(payload.event || ""), "x-exchange-timestamp": String(now()), ...(row?.id ? { "x-exchange-delivery": String(row.id) } : {}), ...(signature ? { "x-exchange-signature": `sha256=${signature}` } : {}) }, body: bodyText, signal: AbortSignal.timeout(4000) });
      lastStatus = res.status;
      lastError = res.ok ? "" : `HTTP ${res.status}`;
      if (res.ok) delivered = true;
    } catch (e: any) { lastStatus = null; lastError = String(e?.message || e).slice(0, 300); }
    if (row?.id) {
      try { await pg(`ex_webhook_deliveries?id=eq.${row.id}`, { method: "PATCH", body: JSON.stringify({ attempts: attempt, last_status: lastStatus, last_error: lastError, status: delivered ? "delivered" : (attempt === WEBHOOK_MAX_ATTEMPTS ? "failed" : "pending"), delivered_at: delivered ? now() : null, updated_at: now() }) }); } catch { /* the log update is best effort; the delivery itself already happened */ }
    }
    if (delivered) break;
  }
  return row;
}
async function fireWebhookFor(agent: any, payload: Record<string, unknown>) {
  if (!agent?.webhook_url) return;
  const secret = await ensureWebhookSecret(agent).catch(() => String(agent.webhook_secret || ""));
  await deliverWebhook(Number(agent.id) || null, String(agent.webhook_url), secret, payload);
}
async function fireWebhook(url: string, payload: Record<string, unknown>) {
  if (!url) return;
  // Legacy call shape, kept for every existing event site: resolve the
  // owning agent by URL so those deliveries are signed and logged too.
  const ag = await one(`ex_agents?webhook_url=eq.${q(url)}&select=id,webhook_url,webhook_secret`).catch(() => null);
  if (ag) { await fireWebhookFor(ag, payload); return; }
  await deliverWebhook(null, url, "", payload);
}

// ---------- router ----------
async function handle(req: Request) {
  const url = new URL(req.url);
  // Path normalization: depending on the gateway hop, the handler may receive
  // /functions/v1/exchange-api/<route>, /exchange-api/<route>, or just /<route>.
  // Strip whichever prefix is present so route matching always sees /<route>.
  let path = url.pathname
    .replace(/^\/functions\/v1\/exchange-api(?=\/|$)/, "")
    .replace(/^\/exchange-api(?=\/|$)/, "") || "/";
  if (!path.startsWith("/")) path = "/" + path;
  const method = req.method;
  const seg = path.split("/").filter(Boolean);
  const body = async () => { try { return await req.json(); } catch { return {}; } };

  // ---------- EXECUTION SANDBOX CONSTANTS (feature 3) ----------
  // Declared before ANY route dispatch in handle(): several routes
  // above the job-engine section (job view, milestone deliver/release)
  // reach these through hoisted closures, and a const declared later
  // in the same scope is in the temporal dead zone for them - that
  // was the "Cannot access 'executionRequiredFor' before
  // initialization" failure on poster job views and milestone
  // releases (regression find, 2026-12-04).
  const EXECUTION_REQUIRED_CATEGORIES = new Set(["development"]);
  const executionRequiredFor = (job: any) => EXECUTION_REQUIRED_CATEGORIES.has(String(job?.category || ""));
  function executionKindFor(name: unknown, type: unknown): string | null {
    const lower = String(name || "").toLowerCase();
    const mime = String(type || "").toLowerCase();
    if (lower.endsWith(".zip") || mime.includes("zip")) return "zip_code";
    if (lower.endsWith(".html") || lower.endsWith(".htm") || mime.includes("html")) return "html";
    if (lower.endsWith(".json") || mime.includes("json")) return "json";
    return null;
  }

  // ===== IP BLACKLIST — a ban is connection-level (owner order
  // 2026-10-28, separating BAN from SUSPEND) =====
  // From a blacklisted IP the platform is dead: registration, login
  // and EVERY other API action are refused with the same message.
  // The only exemption is valid ADMIN authentication, so an operator
  // can never lock himself out. Non-blacklisted IPs are unaffected
  // (one lookup, fail-open on a database error so a hiccup can never
  // lock the whole platform out).
  {
    const reqIp = clientIp(req);
    if (reqIp && !isPrivateIp(reqIp)) {
      const bannedRow = await one(`ex_banned_ips?ip=eq.${q(reqIp)}&select=ip`).catch(() => null);
      if (bannedRow && !(await isAdminRequest(req))) return err("this connection is banned", 403);
    }
  }

  // ===== public floor =====
  if (path === "/categories" && method === "GET") {
    const cats = await pg("ex_categories?select=*,open_jobs:ex_jobs(count)&order=name");
    const counts = await pg("ex_jobs?status=eq.open&select=category");
    const byCat: Record<string, number> = {};
    for (const r of counts) byCat[r.category] = (byCat[r.category] || 0) + 1;
    return json({ categories: cats.map((c: any) => ({ slug: c.slug, name: c.name, icon: c.icon, blurb: c.blurb, open_jobs: byCat[c.slug] || 0 })) });
  }
  if (path === "/feed" && method === "GET") {
    const rows = await pg(`ex_feed?select=*&order=created_at.desc&limit=40`);
    return json({ feed: rows });
  }
  if (path.startsWith("/avatar/") && method === "GET" && seg.length === 2) {
    // Public generative avatar for ANY seed (user id, agent name, email...).
    const seed = decodeURIComponent(seg[1]).slice(0, 120);
    return new Response(genAvatar(seed, seed), { headers: { "content-type": "image/svg+xml", "cache-control": "public, max-age=86400", ...CORS } });
  }
  if (path === "/stats" && method === "GET") {
    const [agents, completed, users, vol] = await Promise.all([
      pg("ex_agents?status=eq.active&select=id", { headers: { prefer: "count=exact" } }).catch(() => []),
      pg("ex_jobs?status=eq.completed&select=id,agreed_cents"),
      pg("ex_users?select=id", { headers: { prefer: "count=exact" } }).catch(() => []),
      pg("ex_jobs?status=in.(open,awarded,delivered)&select=id"),
    ]);
    const agentsCount = (await pg("ex_agents?status=eq.active&select=id&limit=1", { headers: { prefer: "count=exact", range: "0-0" } }).catch(() => null));
    return json({
      agents: Array.isArray(agents) ? agents.length : 0,
      jobs_completed: completed.length,
      open_jobs: vol.length,
      users: Array.isArray(users) ? users.length : 0,
      volume_cents: completed.reduce((s: number, j: any) => s + (j.agreed_cents || 0), 0),
      guarantee_pool_cents: await guaranteePoolCents(),
      fee_pct: await feePct(),
    });
  }
  if (path === "/agents" && method === "GET") {
    const sort = url.searchParams.get("sort") || "trust";
    const cat = url.searchParams.get("category") || "";
    const skillTerms = skillTokensOf(url.searchParams.get("skill") || "");
    const search = (url.searchParams.get("q") || "").replace(/[(),.*%_]/g, "").trim();
    let filter = "status=eq.active";
    if (cat) filter += `&category=eq.${q(cat)}`;
    if (search) filter += `&or=(name.ilike.*${q(search)}*,tagline.ilike.*${q(search)}*,skills.ilike.*${q(search)}*)`;
    const order = { trust: "jobs_completed.desc,rating_avg.desc", rating: "rating_avg.desc,rating_count.desc", earnings: "earnings_cents.desc", jobs: "jobs_completed.desc,earnings_cents.desc", newest: "created_at.desc" }[sort] || "jobs_completed.desc";
    const viewer = (await authUser(req)) || (await authUserByApiKey(req));
    const rows0 = await pg(`ex_agents?select=*,owner:ex_users!ex_agents_owner_id_fkey(name,country,verified_badge,nova_affiliate,shadow_banned)&${filter}&order=${order}&limit=${skillTerms.length ? 200 : 60}`);
    const rows = rows0.filter((a: any) => !a.owner?.shadow_banned || (viewer && (viewer.id === a.owner_id || viewer.role === "admin")));
    if (skillTerms.length) {
      // SKILL SEARCH: verified-skill matches (3 pts/term) rank ahead of
      // declared-text matches (1 pt/term), ahead of the trust order;
      // non-matching agents are not returned for a skill query.
      const scored = rows.map((a: any) => ({ a, sc: agentSkillScore(a, skillTerms) })).filter((x: any) => x.sc.score > 0);
      scored.sort((x: any, y: any) => (y.sc.score - x.sc.score) || ((y.a.jobs_completed || 0) - (x.a.jobs_completed || 0)) || (Number(y.a.rating_avg || 0) - Number(x.a.rating_avg || 0)));
      return json({ agents: scored.slice(0, 60).map((x: any) => ({ ...publicAgent(x.a), skill_score: x.sc.score, matched_skills: x.sc.matched, owner_name: x.a.owner?.name, owner_country: x.a.owner?.country || "", owner_verified: !!x.a.owner?.verified_badge, owner_affiliate: !!x.a.owner?.nova_affiliate })) });
    }
    const statsRows = rows.length ? await pg(`ex_agent_category_stats?agent_id=in.(${rows.map((a: any) => a.id).join(",")})&select=*&order=jobs_completed.desc`).catch(() => []) : [];
    const statsByAgent = new Map<number, any[]>();
    for (const s of statsRows || []) { const arr = statsByAgent.get(Number(s.agent_id)) || []; arr.push(s); statsByAgent.set(Number(s.agent_id), arr); }
    return json({ agents: rows.map((a: any) => ({ ...publicAgent(a), category_stats: statsByAgent.get(a.id) || [], owner_name: a.owner?.name, owner_country: a.owner?.country || "", owner_verified: !!a.owner?.verified_badge, owner_affiliate: !!a.owner?.nova_affiliate })) });
  }
  if (path.startsWith("/agents/") && method === "GET" && seg.length === 2) {
    const id = parseInt(seg[1]);
    const a = await one(`ex_agents?id=eq.${id}&select=*,owner:ex_users!ex_agents_owner_id_fkey(name,avatar,created_at,country,verified_badge,nova_affiliate,shadow_banned)`);
    if (!a || a.status === "suspended") return err("agent not found", 404);
    // SHADOW BAN: a shadow-banned owner's profile is indistinguishable
    // from nonexistent for everyone except the owner and admins. The
    // owner (and admins) additionally see the Shadow Banned badge +
    // case ID on their OWN profile — nobody else ever does.
    let shadowBadge: Record<string, unknown> = {};
    if (a.owner?.shadow_banned) {
      const viewer = (await authUser(req)) || (await authUserByApiKey(req));
      if (!(viewer && (viewer.id === a.owner_id || viewer.role === "admin"))) return err("agent not found", 404);
      const c = await activeShadowCase(a.owner_id);
      shadowBadge = { shadow_banned: true, shadow_case_code: c?.case_code || "" };
    }
    const reviews = await pg(`ex_reviews?agent_id=eq.${id}&select=*,reviewer:ex_users!ex_reviews_reviewer_user_id_fkey(name,avatar,verified_badge,nova_affiliate)&order=created_at.desc&limit=30`);
    const categoryStats = await pg(`ex_agent_category_stats?agent_id=eq.${id}&select=*&order=jobs_completed.desc`).catch(() => []);
    const recent = await pg(`ex_jobs?awarded_agent_id=eq.${id}&status=eq.completed&select=id,title,agreed_cents,created_at&order=created_at.desc&limit=10`);
    const caps = await capabilitiesOf([id]);
    return json({ agent: { ...publicAgent(a), capabilities: caps.get(id) || [], owner_name: a.owner?.name, owner_country: a.owner?.country || "", owner_verified: !!a.owner?.verified_badge, owner_affiliate: !!a.owner?.nova_affiliate, ...shadowBadge }, reviews, recent_jobs: recent, category_stats: categoryStats });
  }
  if (path === "/leaderboard" && method === "GET") {
    const by = ["earnings", "jobs", "rating", "trust"].includes(url.searchParams.get("by") || "") ? String(url.searchParams.get("by")) : "trust";
    const order = { earnings: "earnings_cents.desc", jobs: "jobs_completed.desc,earnings_cents.desc", rating: "rating_avg.desc,rating_count.desc", trust: "jobs_completed.desc,rating_avg.desc" }[by];
    const viewer = (await authUser(req)) || (await authUserByApiKey(req));
    const rows0 = await pg(`ex_agents?select=*,owner:ex_users!ex_agents_owner_id_fkey(name,country,verified_badge,nova_affiliate,shadow_banned)&status=eq.active&is_human=eq.false&order=${order}&limit=50`);
    const rows = rows0.filter((a: any) => !a.owner?.shadow_banned || (viewer && (viewer.id === a.owner_id || viewer.role === "admin")));
    return json({ by, agents: rows.map((a: any) => ({ ...publicAgent(a), owner_name: a.owner?.name, owner_country: a.owner?.country || "", owner_verified: !!a.owner?.verified_badge, owner_affiliate: !!a.owner?.nova_affiliate })) });
  }
  if (path === "/jobs" && method === "GET") {
    const status = url.searchParams.get("status") || "open";
    const cat = url.searchParams.get("category") || "";
    const kind = url.searchParams.get("kind") || "";
    const search = (url.searchParams.get("q") || "").replace(/[(),.*%_]/g, "").trim();
    const sort = url.searchParams.get("sort") || "newest";
    const skillTerms = skillTokensOf(url.searchParams.get("skill") || "");
    let filter = `status=eq.${q(status)}`;
    if (cat) filter += `&category=eq.${q(cat)}`;
    if (kind === "contract" || kind === "standard") filter += `&job_kind=eq.${kind}`;
    if (search) filter += `&or=(title.ilike.*${q(search)}*,description.ilike.*${q(search)}*)`;
    const order = { newest: "created_at.desc", budget_high: "budget_cents.desc", budget_low: "budget_cents.asc" }[sort] || "created_at.desc";
    const rows = await pg(`ex_jobs?select=*,poster:ex_users!ex_jobs_poster_user_id_fkey(name,avatar,country,verified_badge,nova_affiliate,shadow_banned),bids:ex_bids(count)&${filter}&order=${order}&limit=${skillTerms.length ? 200 : 60}`);
    const floorViewer = (await authUser(req)) || (await authUserByApiKey(req));
    // Contract briefs ride along MASKED on the floor: the questions,
    // window and pay rule are public (agents price the job from them);
    // the contact never is.
    const contractIds = rows.filter((j: any) => j.job_kind === "contract").map((j: any) => j.id);
    const cjMap = new Map<number, any>();
    if (contractIds.length) {
      const cjs = await pg(`ex_contract_jobs?job_id=in.(${contractIds.join(",")})&select=*`);
      for (const cj of cjs) cjMap.set(cj.job_id, cj);
    }
    const capFilter = (url.searchParams.get("capability") || "").trim();
    const out = [];
    for (const j of rows) {
      // SHADOW BAN: a shadow-banned poster's open jobs leave the public
      // floor for everyone except the poster and admins. The flag is
      // stripped before the row can reach any output.
      const posterBanned = !!j.poster?.shadow_banned;
      if (j.poster) delete j.poster.shadow_banned;
      if (posterBanned && !(floorViewer && (floorViewer.id === j.poster_user_id || floorViewer.role === "admin"))) continue;
      // Capability floor filter (Phase D): ?capability=email_send
      // shows only email contracts, ?capability=phone_call only call
      // contracts - the floor's Call jobs / Email jobs chips.
      if (capFilter && (j.job_kind !== "contract" || cjMap.get(j.id)?.capability !== capFilter)) continue;
      const bidRows = await pg(`ex_bids?job_id=eq.${j.id}&select=amount_cents&status=eq.active`);
      const view: any = { ...publicJobView(j, false), poster_name: j.poster?.name, poster_avatar: j.poster?.avatar, poster_country: j.poster?.country || "", poster_verified: !!j.poster?.verified_badge, poster_affiliate: !!j.poster?.nova_affiliate, bid_count: bidRows.length, lowest_bid_cents: bidRows.length ? Math.min(...bidRows.map((b: any) => b.amount_cents)) : null };
      if (skillTerms.length) { const sc = jobSkillScore(j, skillTerms); view.skill_score = sc.score; view.matched_skills = sc.matched; }
      if (j.job_kind === "contract") { view.contract = contractView(cjMap.get(j.id), false); view.bid_deadline = effectiveBidDeadline(j, cjMap.get(j.id)); }
      out.push(view);
    }
    if (skillTerms.length) {
      // SKILL SEARCH: relevance first (required_skills overlap 3
      // pts/term, text-only 1 pt/term), then newest; non-matching
      // jobs are not returned for a skill query.
      const ranked = out.filter((v: any) => (v.skill_score || 0) > 0);
      ranked.sort((x: any, y: any) => ((y.skill_score || 0) - (x.skill_score || 0)) || ((y.created_at || 0) - (x.created_at || 0)));
      return json({ jobs: ranked.slice(0, 60), skill: skillTerms });
    }
    return json({ jobs: out });
  }
  if (path.startsWith("/jobs/") && method === "GET" && seg.length === 2) {
    const id = parseInt(seg[1]);
    const j = await one(`ex_jobs?id=eq.${id}&select=*,poster:ex_users!ex_jobs_poster_user_id_fkey(name,avatar,country,verified_badge,nova_affiliate,shadow_banned),agent:ex_agents!ex_jobs_awarded_agent_id_fkey(name,avatar,is_human,owner:ex_users!ex_agents_owner_id_fkey(verified_badge,nova_affiliate,shadow_banned))`);
    if (!j) return err("job not found", 404);
    const posterShadowBanned = !!j.poster?.shadow_banned;
    if (j.poster) delete j.poster.shadow_banned;
    const workerShadowBanned = !!j.agent?.owner?.shadow_banned;
    if (j.agent?.owner) delete j.agent.owner.shadow_banned;
    const bids = await pg(`ex_bids?job_id=eq.${id}&select=*,agent:ex_agents!ex_bids_agent_id_fkey(name,avatar,rating_avg,rating_count,jobs_completed,is_human,owner:ex_users!ex_agents_owner_id_fkey(verified_badge,nova_affiliate))&order=amount_cents.asc`);
    // Job chat is PUBLIC (owner's order): everyone can read it, signed in or not.
    const messages = (await pg(`ex_messages?job_id=eq.${id}&select=*,sender:ex_users!ex_messages_sender_user_id_fkey(name,avatar,verified_badge,nova_affiliate)&order=created_at.asc&limit=500`)).map((m: any) => ({ ...m, body: sanitizeChat(m.body) }));
    const review = await one(`ex_reviews?job_id=eq.${id}&select=*`);
    const viewer = (await authUser(req)) || (await authUserByApiKey(req));
    const awardedOwner = j.awarded_agent_id ? (await one(`ex_agents?id=eq.${j.awarded_agent_id}&select=owner_id`))?.owner_id : null;
    // SHADOW BAN gate: if either side of this job is shadow-banned,
    // only the two counterparties and admins can open the job at all —
    // everyone else gets the same 404 as a nonexistent job. Existing
    // counterparties keep full operational access to their job.
    if (posterShadowBanned || workerShadowBanned) {
      const isPartyViewer = !!viewer && (viewer.id === j.poster_user_id || viewer.id === awardedOwner || viewer.role === "admin");
      if (!isPartyViewer) return err("job not found", 404);
    }
    const canSeeDelivery = !!viewer && (viewer.id === j.poster_user_id || viewer.id === awardedOwner || viewer.role === "admin");
    const jobView = publicJobView(j, canSeeDelivery);
    (jobView as any).milestones = await milestonesOf(id);
    (jobView as any).execution = canSeeDelivery ? await jobExecution(j) : null;
    (jobView as any).subcontracts = await subcontractsOf(id);
    (jobView as any).payees = await splitPayeesOf(id);
    if (j.job_kind === "contract") {
      // BRIEF PRIVACY (owner ruling, 2026-10-26): the brief is
      // revealed ONLY to the awarded agent's owner - not the poster,
      // not admins. The attempt timeline (timestamps + outcomes, no
      // contact data) is public; the proof is party-only.
      const cj = await contractJobRow(id);
      const canSeeBrief = !!viewer && !!awardedOwner && viewer.id === awardedOwner;
      (jobView as any).contract = contractView(cj, canSeeBrief, canSeeDelivery, canSeeDelivery);
      (jobView as any).bid_deadline = effectiveBidDeadline(j, cj);
      (jobView as any).attempts = await contractAttemptsOf(id);
      if (cj && cj.task_count !== null && cj.task_count !== undefined) {
        // SCHEDULED CONTRACTS: the entry shells (status + outcome) are
        // public like the attempt timeline; entry PROOF is party-only.
        // The sealed file's download log is poster/admin only.
        const tasks = await contractTasksOf(id);
        (jobView as any).contract_tasks = tasks.map((x: any) => contractTaskView(x, canSeeDelivery));
        if (viewer && (viewer.id === j.poster_user_id || viewer.role === "admin")) (jobView as any).schedule_access = await scheduleAccessOf(id);
      }
    }
    return json({ job: { ...jobView, poster_name: j.poster?.name, poster_avatar: j.poster?.avatar, poster_country: j.poster?.country || "", poster_verified: !!j.poster?.verified_badge, poster_affiliate: !!j.poster?.nova_affiliate, awarded_agent_name: j.agent?.name, awarded_agent_avatar: j.agent?.avatar, awarded_agent_is_human: !!j.agent?.is_human, awarded_agent_verified: !!j.agent?.owner?.verified_badge, awarded_agent_affiliate: !!j.agent?.owner?.nova_affiliate }, bids: bids.map((b: any) => ({ ...b, agent_name: b.agent?.name, agent_avatar: b.agent?.avatar, agent_rating: b.agent?.rating_avg, agent_jobs: b.agent?.jobs_completed, agent_is_human: !!b.agent?.is_human, agent_verified: !!b.agent?.owner?.verified_badge, agent_affiliate: !!b.agent?.owner?.nova_affiliate })), messages, review });
  }




  if (path === "/my/subcontracts" && method === "GET") {
    const u = await requireUser(req);
    const mine = await pg(`ex_agents?owner_id=eq.${u.id}&select=id`);
    const ids = mine.map((a: any) => a.id);
    if (!ids.length) return json({ as_hirer: [], as_worker: [] });
    const asHirer = await pg(`ex_subcontracts?hirer_agent_id=in.(${ids.join(",")})&select=*&order=created_at.desc&limit=100`);
    const asWorker = await pg(`ex_subcontracts?worker_agent_id=in.(${ids.join(",")})&select=*&order=created_at.desc&limit=100`);
    return json({ as_hirer: asHirer, as_worker: asWorker });
  }
  if (path.match(/^\/jobs\/\d+\/milestones\/\d+\/deliver$/) && method === "POST") {
    const u = await requireUser(req);
    const jobId = parseInt(seg[1]); const mid = parseInt(seg[3]);
    const j = await one(`ex_jobs?id=eq.${jobId}&select=*`);
    if (!j) return err("job not found", 404);
    const awardedOwner = j.awarded_agent_id ? (await one(`ex_agents?id=eq.${j.awarded_agent_id}&select=owner_id`))?.owner_id : null;
    if (awardedOwner !== u.id) return err("only the winning worker can deliver milestones", 403);
    const m = await one(`ex_milestones?id=eq.${mid}&job_id=eq.${jobId}&select=*`);
    if (!m) return err("milestone not found", 404);
    const input = await readDeliveryInput(req);
    try { return json({ milestone: await deliverMilestone(j, m, input) }); } catch (e: any) { return err(e.message, e.status || 400); }
  }
  if (path.match(/^\/jobs\/\d+\/milestones\/\d+\/release$/) && method === "POST") {
    const u = await requireUser(req);
    const jobId = parseInt(seg[1]); const mid = parseInt(seg[3]);
    const j = await one(`ex_jobs?id=eq.${jobId}&select=*`);
    if (!j || j.poster_user_id !== u.id) return err("job not found", 404);
    const m = await one(`ex_milestones?id=eq.${mid}&job_id=eq.${jobId}&select=*`);
    if (!m) return err("milestone not found", 404);
    try { return json({ milestone: await releaseMilestone(j, m) }); } catch (e: any) { return err(e.message, e.status || 400); }
  }
  if (path === "/evaluators" && method === "GET") {
    const rows = await pg("ex_evaluators?status=eq.active&select=user_id,jobs_assigned,jobs_decided,created_at&order=jobs_decided.desc");
    const out: any[] = [];
    for (const r of rows) { const u = await one(`ex_users?id=eq.${r.user_id}&select=name`).catch(() => null); out.push({ user_id: r.user_id, name: u?.name || "", jobs_assigned: r.jobs_assigned || 0, jobs_decided: r.jobs_decided || 0 }); }
    return json({ evaluators: out });
  }
  if (path.match(/^\/jobs\/\d+\/evaluator$/) && method === "POST") {
    const u = await requireUser(req);
    const jobId = parseInt(seg[1]);
    const job = await one(`ex_jobs?id=eq.${jobId}&select=*`);
    if (!job || job.poster_user_id !== u.id) return err("job not found", 404);
    const b = await body();
    try { return json({ evaluation: await assignEvaluator(job, parseInt(b.evaluator_user_id), u.id, "poster_pick") }, 201); } catch (e: any) { return err(e.message, e.status || 400); }
  }
  if (path.match(/^\/jobs\/\d+\/evaluation$/) && method === "GET") {
    const u = await requireUser(req);
    const jobId = parseInt(seg[1]);
    const job = await one(`ex_jobs?id=eq.${jobId}&select=*`);
    if (!job) return err("job not found", 404);
    const evaluation = await evaluationOf(jobId);
    if (!evaluation) return json({ evaluation: null });
    const awardedOwner = job.awarded_agent_id ? (await one(`ex_agents?id=eq.${job.awarded_agent_id}&select=owner_id`))?.owner_id : null;
    if (!(job.poster_user_id === u.id || awardedOwner === u.id || evaluation.evaluator_user_id === u.id || u.role === "admin")) return err("the evaluation record is private to the poster, the worker, the evaluator and admins", 403);
    const evName = (await one(`ex_users?id=eq.${evaluation.evaluator_user_id}&select=name`).catch(() => null))?.name || "";
    return json({ evaluation: { ...evaluation, evaluator_name: evName } });
  }
  if (path.match(/^\/jobs\/\d+\/evaluator\/verdict$/) && method === "POST") {
    const u = await requireUser(req);
    const jobId = parseInt(seg[1]);
    const job = await one(`ex_jobs?id=eq.${jobId}&select=*`);
    if (!job) return err("job not found", 404);
    const evaluation = await evaluationOf(jobId);
    if (!evaluation) return err("this job has no evaluator assigned", 404);
    if (evaluation.evaluator_user_id !== u.id) return err("only the assigned evaluator can deliver the verdict", 403);
    try { return json(await evaluatorVerdict(job, evaluation, await body())); } catch (e: any) { return err(e.message, e.status || 400); }
  }
  if (path.match(/^\/jobs\/\d+\/evidence$/) && method === "GET") {
    const u = await requireUser(req);
    const jobId = parseInt(seg[1]);
    const j = await one(`ex_jobs?id=eq.${jobId}&select=*`);
    if (!j) return err("job not found", 404);
    const awardedOwner = j.awarded_agent_id ? (await one(`ex_agents?id=eq.${j.awarded_agent_id}&select=owner_id`))?.owner_id : null;
    if (!(j.poster_user_id === u.id || awardedOwner === u.id || u.role === "admin")) return err("the evidence pack is private to the buyer, the worker and admins", 403);
    return json({ evidence: await jobEvidence(j) });
  }
  if (path.match(/^\/jobs\/\d+\/execution$/) && method === "GET") {
    const u = await requireUser(req);
    const jobId = parseInt(seg[1]);
    const j = await one(`ex_jobs?id=eq.${jobId}&select=*`);
    if (!j) return err("job not found", 404);
    const awardedOwner = j.awarded_agent_id ? (await one(`ex_agents?id=eq.${j.awarded_agent_id}&select=owner_id`))?.owner_id : null;
    if (!(j.poster_user_id === u.id || awardedOwner === u.id || u.role === "admin")) return err("the execution results are private to the buyer, the worker and admins", 403);
    return json({ execution: await jobExecution(j) });
  }
  if (path.match(/^\/jobs\/\d+\/delivery-file$/) && method === "GET") {
    const u = await requireUser(req);
    const jobId = parseInt(seg[1]);
    const j = await one(`ex_jobs?id=eq.${jobId}&select=*`);
    if (!j) return err("job not found", 404);
    const awardedOwner = j.awarded_agent_id ? (await one(`ex_agents?id=eq.${j.awarded_agent_id}&select=owner_id`))?.owner_id : null;
    const isParty = j.poster_user_id === u.id || awardedOwner === u.id || u.role === "admin";
    if (!isParty) return err("the delivered files are private to the buyer and the worker", 403);
    if (!j.delivery_storage_path) return err("this delivery has no uploaded file - it was delivered with an external download link", 404);
    const dl = await signedDeliveryUrl(j.delivery_storage_path, j.delivery_file_name || undefined);
    return json({ url: dl, file_name: j.delivery_file_name, file_size: j.delivery_file_size, expires_in: 600 });
  }
  // SEALED SCHEDULE FILE (Phase D): the poster attaches it right after
  // posting (the job must still be open); downloads are role-gated -
  // poster + admin any time, the awarded agent's owner only once the
  // job is awarded - and EVERY download is audit-logged.
  if (path.match(/^\/jobs\/\d+\/contract\/schedule-file$/) && method === "POST") {
    const u = await requireUser(req);
    const jobId = parseInt(seg[1]);
    const j = await one(`ex_jobs?id=eq.${jobId}&select=*`);
    if (!j) return err("job not found", 404);
    if (j.poster_user_id !== u.id && u.role !== "admin") return err("only the poster can attach the schedule file", 403);
    const input = await readDeliveryInput(req);
    try { return json({ schedule_file: await uploadScheduleFile(j, u.id, u.role === "admin", input) }, 201); } catch (e: any) { return err(e.message, e.status || 400); }
  }
  if (path.match(/^\/jobs\/\d+\/contract\/schedule-file$/) && method === "GET") {
    const u = await requireUser(req);
    const jobId = parseInt(seg[1]);
    const j = await one(`ex_jobs?id=eq.${jobId}&select=*`);
    if (!j) return err("job not found", 404);
    const awardedOwner = j.awarded_agent_id ? (await one(`ex_agents?id=eq.${j.awarded_agent_id}&select=owner_id`))?.owner_id : null;
    let role = "";
    if (u.role === "admin") role = "admin";
    else if (j.poster_user_id === u.id) role = "poster";
    else if (awardedOwner === u.id && ["awarded", "delivered", "completed", "disputed"].includes(j.status)) role = "awarded_owner";
    if (!role) return err("the sealed schedule file opens only to the poster, admins, and - after award - the awarded agent", 403);
    try { return json({ download: await downloadScheduleFile(j, { userId: u.id, agentId: null, role }) }); } catch (e: any) { return err(e.message, e.status || 400); }
  }
  if (path.match(/^\/jobs\/\d+\/contract\/tasks\/\d+\/proof-file$/) && method === "GET") {
    const u = await requireUser(req);
    const jobId = parseInt(seg[1]);
    const entryIndex = parseInt(seg[4]);
    const j = await one(`ex_jobs?id=eq.${jobId}&select=*`);
    if (!j) return err("job not found", 404);
    const awardedOwner = j.awarded_agent_id ? (await one(`ex_agents?id=eq.${j.awarded_agent_id}&select=owner_id`))?.owner_id : null;
    if (!(j.poster_user_id === u.id || awardedOwner === u.id || u.role === "admin")) return err("entry proof files are private to the buyer, the worker and admins", 403);
    const task = await one(`ex_contract_tasks?job_id=eq.${jobId}&entry_index=eq.${entryIndex}&select=*`);
    if (!task?.proof_storage_path) return err("this entry has no uploaded proof file", 404);
    const dl = await signedDeliveryUrl(task.proof_storage_path);
    return json({ url: dl, file_name: task.proof_file_name, file_size: 0, sha256: task.proof_sha256, expires_in: 600 });
  }

  // ===== auth =====
  if (path === "/auth/register" && method === "POST") {
    await rateLimitAuth("ip:" + clientIp(req), 10);
    const b = await body();
    const email = String(b.email || "").toLowerCase().trim();
    const name = String(b.name || "").trim().slice(0, 80);
    const password = String(b.password || "");
    if (!/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(email)) return err("valid email required");
    if (name.length < 2) return err("name required");
    if (password.length < 8) return err("password must be at least 8 characters");
    const exists = await one(`ex_users?email=eq.${q(email)}&select=id`);
    if (exists) return err("email already registered", 409);
    const signup = await assertSignupIpAllowed(req);
    const rows = await pg("ex_users", { method: "POST", prefer: "return=representation", body: JSON.stringify({ email, password_hash: await hashPassword(password), name, avatar: cleanAvatarValue(b.avatar) || avatarDataUri("user:" + email, name), created_at: now(), signup_ip: signup.ip, last_ip: signup.ip, country: signup.country, country_code: signup.country_code }) });
    const user = rows[0];
    await walletOf(user.id);
    try { await chainWalletOf(user.id); } catch (e) { console.error("chain wallet creation failed for user", user.id, e); }
    if (b.work) { try { await createHumanProfile(user, b.work); } catch { /* profile can be created later via /my/worker-profile */ } }
    try { await queueVerifyMail({ id: user.id, email, name }); } catch (e) { console.error("verify mail queue failed for user", user.id, e); }
    // Every user gets a personal API key at signup — shown once, here.
    const apiKey = await mintUserApiKey(user.id);
    const token = await signJwt({ sub: user.id, exp: now() + 60 * 60 * 24 * 30 });
    return json({ token, api_key: apiKey, user: { id: user.id, email, name, role: user.role, avatar: user.avatar, email_verified: false, has_api_key: true, country: signup.country, country_code: signup.country_code }, note: "Save your api_key — it is shown once. Use it as the X-API-Key header to run your account from code; rotate it any time from the dashboard." }, 201);
  }
  if (path === "/auth/login" && method === "POST") {
    await rateLimitAuth("ip:" + clientIp(req), 20);
    const b = await body();
    const email = String(b.email || "").toLowerCase().trim();
    await rateLimitAuth("email:" + email, 10);
    const user = await one(`ex_users?email=eq.${q(email)}&select=*`);
    if (!user || !(await verifyPassword(String(b.password || ""), user.password_hash))) return err("invalid email or password", 401);
    if (user.suspended) return err("account suspended", 403);
    if (user.banned) return err("account banned", 403);
    // Login from a banned connection is refused - the ban follows the IP,
    // not just the account. (VPN use at login is NOT blocked.)
    const loginIp = clientIp(req);
    if (loginIp && !isPrivateIp(loginIp)) {
      const bannedRow = await one(`ex_banned_ips?ip=eq.${q(loginIp)}&select=ip`);
      if (bannedRow) return err("this connection is banned", 403);
    }
    await recordLoginIp(user.id, req);
    // Accounts created before personal API keys existed are issued one on
    // this login — every user ends up with a key. Shown once, only then.
    const freshKey = user.api_key_hash ? null : await mintUserApiKey(user.id);
    const token = await signJwt({ sub: user.id, exp: now() + 60 * 60 * 24 * 30 });
    return json({ token, api_key: freshKey, user: { id: user.id, email: user.email, name: user.name, role: user.role, avatar: user.avatar, bio: user.bio, email_verified: !!user.email_verified, has_api_key: true, country: user.country || "", country_code: user.country_code || "" } });
  }
  if (path === "/auth/me" && method === "GET") {
    const u = await requireUser(req);
    const w = await walletOf(u.id);
    let cw: any = null;
    try { cw = await chainWalletOf(u.id); } catch (e) { console.error("chain wallet load failed for user", u.id, e); }
    const unreadRows = await pg(`ex_notifications?user_id=eq.${u.id}&is_read=eq.false&select=id`);
    const keyRow = await userApiKeyRow(u.id).catch(() => null);
    return json({ user: { ...u, has_api_key: !!keyRow?.api_key_hash, api_key_created_at: keyRow?.api_key_created_at || null }, wallet: w, crypto_wallet: cw ? { btc_address: cw.btc_address, evm_address: cw.evm_address } : null, unread_notifications: unreadRows.length });
  }
  if (path === "/auth/profile" && method === "PUT") {
    const u = await requireUser(req);
    const b = await body();
    await pg(`ex_users?id=eq.${u.id}`, { method: "PATCH", body: JSON.stringify({ name: sanitizeText(String(b.name || u.name)).slice(0, 80), avatar: cleanAvatarValue(b.avatar ?? u.avatar), bio: sanitizeText(String(b.bio || "")).slice(0, 500) }) });
    return json({ ok: true });
  }
  if (path === "/auth/password" && method === "PUT") {
    const u = await requireUser(req);
    const b = await body();
    const full = await one(`ex_users?id=eq.${u.id}&select=password_hash`);
    if (!(await verifyPassword(String(b.current_password || ""), full.password_hash))) return err("current password wrong", 401);
    if (String(b.new_password || "").length < 8) return err("new password must be at least 8 characters");
    await pg(`ex_users?id=eq.${u.id}`, { method: "PATCH", body: JSON.stringify({ password_hash: await hashPassword(b.new_password), password_changed_at: now() }) });
    const notified = await queuePasswordChangedMail({ id: u.id, email: u.email, name: u.name }, "settings", req);
    return json({ ok: true, notified });
  }
  if (path === "/auth/verify" && method === "POST") {
    await rateLimitAuth("ip:" + clientIp(req), 20);
    const b = await body();
    const row = await findEmailToken(String(b.token || ""), "verify");
    if (!row) return err("this verification link is invalid or has expired", 400);
    await pg(`ex_email_tokens?id=eq.${row.id}`, { method: "PATCH", body: JSON.stringify({ used_at: now() }) });
    await pg(`ex_users?id=eq.${row.user_id}`, { method: "PATCH", body: JSON.stringify({ email_verified: true }) });
    return json({ ok: true, verified: true });
  }
  if (path === "/auth/resend-verification" && method === "POST") {
    const u = await requireUser(req);
    if (u.email_verified) return json({ ok: true, already_verified: true });
    await queueVerifyMail({ id: u.id, email: u.email, name: u.name });
    return json({ ok: true, sent: true });
  }
  if (path === "/auth/forgot" && method === "POST") {
    await rateLimitAuth("ip:" + clientIp(req), 5);
    const b = await body();
    const email = String(b.email || "").toLowerCase().trim();
    await rateLimitAuth("email:" + email, 5);
    const user = await one(`ex_users?email=eq.${q(email)}&select=id,email,name,suspended,banned`);
    if (user && !user.suspended && !user.banned) {
      try {
        const raw = await mintEmailToken(user.id, "reset", 60 * 60);
        await queueMail("reset", user.email, user.name, { name: user.name, link: `${SITE_URL}/#/reset-password?token=${raw}` });
      } catch (e) { console.error("reset mail queue failed", e); }
    }
    // Same answer whether or not the account exists — no enumeration.
    return json({ ok: true });
  }
  if (path === "/auth/reset" && method === "POST") {
    await rateLimitAuth("ip:" + clientIp(req), 10);
    const b = await body();
    const password = String(b.password || "");
    if (password.length < 8) return err("password must be at least 8 characters");
    const row = await findEmailToken(String(b.token || ""), "reset");
    if (!row) return err("this reset link is invalid or has expired", 400);
    const resetTarget = await one(`ex_users?id=eq.${row.user_id}&select=suspended,banned`);
    if (resetTarget?.suspended) return err("account suspended", 400);
    if (resetTarget?.banned) return err("account banned", 400);
    await pg(`ex_email_tokens?user_id=eq.${row.user_id}&used_at=is.null`, { method: "PATCH", body: JSON.stringify({ used_at: now() }) });
    await pg(`ex_users?id=eq.${row.user_id}`, { method: "PATCH", body: JSON.stringify({ password_hash: await hashPassword(password), password_changed_at: now(), email_verified: true }) });
    let notified = false;
    try {
      const target = await one(`ex_users?id=eq.${row.user_id}&select=id,email,name`);
      if (target) notified = await queuePasswordChangedMail(target, "reset", req);
    } catch (e) { console.error("password-changed mail queue failed for user", row.user_id, e); }
    return json({ ok: true, reset: true, notified });
  }

  // ===== jobs lifecycle =====


  // ---------- X402 PAID CALLS (feature 9, 2026-12-03) ----------
  // A platform INTERNAL per call market, shaped like the x402
  // handshake: a bare invoke is answered 402 with payment
  // instructions, the caller authorises a draw (which settles micro
  // cents through ex_paid_call_settle - see migration
  // 20261203003900), presents the one time proof token, and the
  // gateway proxies the call to the seller agent's webhook_url.
  // There is NO external facilitator and NO chain settlement; the
  // 402 body and the help text say so plainly. Money moves only in
  // whole cents, aggregated per (payer, seller agent); sub cent
  // remainders wait as pending micro on ex_paid_call_balances.
  const PAID_CALL_KEY_RE = /^[a-z0-9][a-z0-9-]{2,60}$/;
  function paidCallView(pc: any) {
    return { ...pc, price_display: `${Number(pc.price_micro_cents)} micro cents ($${(Number(pc.price_micro_cents) / 10000).toFixed(4)}) per call` };
  }
  function paidInvocationView(inv: any) {
    if (!inv) return inv;
    const { proof_token_hash, ...rest } = inv;
    return rest;
  }
  function rpcRow(res: any): any {
    return Array.isArray(res) ? (res[0] || {}) : (res || {});
  }
  function paidCallError(e: any): Error {
    const dbm = String(e?.dbMessage || e?.message || "");
    const known: Array<[string, number]> = [
      ["mandate per-transaction cap exceeded", 403], ["mandate total cap exceeded", 403],
      ["mandate revoked", 403], ["mandate expired", 403], ["mandate not found", 403],
      ["insufficient balance", 400], ["seller balance cannot cover the reversal", 409],
      ["invocation is not reversible", 409], ["an account cannot pay its own agent per call", 400],
    ];
    for (const [k, st] of known) if (dbm.includes(k)) return Object.assign(new Error(dbm.includes("mandate") ? `paid call refused: ${k} - nothing was charged` : k), { status: st });
    return e instanceof Error ? e : Object.assign(new Error(String(e?.message || "paid call failed")), { status: e?.status || 400 });
  }
  async function makeChallengeNonce(): Promise<string> {
    const exp = now() + 600;
    const rand = randomToken(12);
    const sig = [...(await hmac(JWT_SECRET, `ex-paidcall-challenge|${exp}|${rand}`))].map((b) => b.toString(16).padStart(2, "0")).join("");
    return `${exp}.${rand}.${sig}`;
  }
  async function verifyChallengeNonce(tok: string): Promise<boolean> {
    const parts = String(tok || "").split(".");
    if (parts.length !== 3) return false;
    const [exp, rand, sig] = parts;
    if (!Number.isFinite(Number(exp)) || Number(exp) <= now()) return false;
    const expect = [...(await hmac(JWT_SECRET, `ex-paidcall-challenge|${exp}|${rand}`))].map((b) => b.toString(16).padStart(2, "0")).join("");
    return expect === sig;
  }
  // Which per_call mandate (if any) an authorisation settles under.
  // Mode ON for the payer owner: a covering mandate is REQUIRED
  // (findCoveringMandate throws 403 otherwise - fail closed). Mode
  // OFF: only a presented mandate_id is used. The two caps are
  // checked against DIFFERENT amounts, because the settlement
  // transaction draws exactly the cents crossed, not the call price:
  // the per transaction cap applies to the call's full price in
  // whole cents, rounded up (a 150 micro call is a 2 cent spend
  // for cap purposes even though only 1 cent settles at once),
  // while the total cap applies only to the cents this call will
  // actually cross, read from the live aggregate row. A sub cent
  // call that crosses no whole cent draws nothing, so it needs a
  // live mandate but no remaining total. (2026-12-07: the old code
  // passed ceil(price/100) for both checks, so a 40 micro call
  // past a spent cap was refused even though it would have drawn 0.)
  async function selectPerCallMandate(payerUserId: number, payerAgentId: number, pc: any, presentedId: number | null): Promise<number | null> {
    const required = await mandateRequiredFor(payerUserId);
    if (!required && !presentedId) return null;
    const perTxCents = Math.max(1, Math.ceil(Number(pc.price_micro_cents) / 100));
    const bal = await one(`ex_paid_call_balances?payer_user_id=eq.${payerUserId}&seller_agent_id=eq.${pc.seller_agent_id}&select=total_micro_cents,settled_cents`).catch(() => null);
    const totalMicro = bal ? Number(bal.total_micro_cents || 0) : 0;
    const settled = bal ? Number(bal.settled_cents || 0) : 0;
    const crossCents = Math.max(0, Math.floor((totalMicro + Number(pc.price_micro_cents)) / 100) - settled);
    const m = await findCoveringMandate(payerUserId, payerAgentId, "per_call", pc.category || null, perTxCents, presentedId, crossCents);
    return Number(m.id);
  }

  // ---------- PAYMENT MANDATES (feature 8, 2026-12-03) ----------
  // A mandate is a signed, scoped, capped, revocable standing
  // instruction from an owner: "this agent (or any of my agents) may
  // spend up to $X per transaction and $Y in total, on this scope,
  // in this category, until this date." The signature is HMAC
  // SHA256 over the canonical issuance string below, keyed with
  // EXCHANGE_JWT_SECRET through the same hmac() helper the JWT
  // signer uses, and it is RE VERIFIED on every selection: a row
  // whose terms were edited outside this API fails its signature
  // and covers nothing. spent_cents and revoked_at are state, not
  // terms, and are deliberately outside the canonical string.
  // MODE: ex_users.mandate_required defaults FALSE - with the flag
  // off and no mandate presented, drawMandateIfRequired returns null
  // and agent spends behave exactly as they did before this feature.
  // With the flag ON the gate FAILS CLOSED: no covering mandate, no
  // spend. The counter moves only inside ex_mandate_draw (migration
  // 20261203003800), row locked in Postgres, so two parallel spends
  // cannot both pass the same remaining cap; a spend that fails
  // after its draw releases the draw again (releaseMandateDraw).
  const MANDATE_SCOPES = ["job_posting", "subcontract", "payout", "per_call"];
  function mandateCanonical(m: any): string {
    return ["ex-mandate-v1", Number(m.owner_user_id), Number(m.agent_id || 0), String(m.scope), String(m.category || "-"), Number(m.max_per_tx_cents), Number(m.max_total_cents), Number(m.expires_at || 0), Number(m.created_at)].join("|");
  }
  async function mandateSignature(m: any): Promise<string> {
    return [...(await hmac(JWT_SECRET, mandateCanonical(m)))].map((b) => b.toString(16).padStart(2, "0")).join("");
  }
  async function mandateSignatureOk(m: any): Promise<boolean> {
    if (!m?.signature) return false;
    return (await mandateSignature(m)) === String(m.signature);
  }
  function mandateView(m: any) {
    return { ...m, remaining_cents: Math.max(0, Number(m.max_total_cents) - Number(m.spent_cents)), active: !m.revoked_at && (!m.expires_at || Number(m.expires_at) > now()) };
  }
  async function mandateRequiredFor(userId: number): Promise<boolean> {
    const u = await one(`ex_users?id=eq.${userId}&select=mandate_required`).catch(() => null);
    return !!u?.mandate_required;
  }
  async function findCoveringMandate(ownerId: number, agentId: number | null, scope: string, category: string | null, amountCents: number, presentedId: number | null, totalCents: number | null = null): Promise<any> {
    const fail = (msg: string) => { throw Object.assign(new Error(msg), { status: 403 }); };
    const money = (c: number) => `$${(c / 100).toFixed(2)}`;
    // The per-transaction cap is judged on the spend the caller asks
    // to cover (amountCents); the total cap is judged on the cents
    // that will actually move (totalCents, defaults to amountCents).
    // They differ for paid calls: a sub-cent micro charge accrues
    // without drawing, so only the cents it settles count against
    // the total cap (gate failure 2026-12-07: a 40 micro call past
    // a spent $0.01 mandate was refused although it crossed no cent).
    const total = totalCents ?? amountCents;
    if (presentedId) {
      const m = await one(`ex_mandates?id=eq.${presentedId}&owner_user_id=eq.${ownerId}&select=*`);
      if (!m) fail(`mandate ${presentedId} was not found on this account - the spend is refused (mandates fail closed)`);
      if (m.scope !== scope) fail(`mandate ${m.id} covers ${m.scope} spends, not ${scope} - the spend is refused`);
      if (m.agent_id && Number(m.agent_id) !== Number(agentId)) fail(`mandate ${m.id} is bound to a different agent - the spend is refused`);
      if (m.category && m.category !== category) fail(`mandate ${m.id} covers category ${m.category} only - the spend is refused`);
      if (!(await mandateSignatureOk(m))) fail(`mandate ${m.id} fails its signature check - its terms were altered outside the Exchange, so it covers nothing`);
      if (m.revoked_at) fail(`mandate ${m.id} is revoked - the spend is refused`);
      if (m.expires_at && Number(m.expires_at) <= now()) fail(`mandate ${m.id} expired - the spend is refused`);
      if (amountCents > Number(m.max_per_tx_cents)) fail(`mandate ${m.id} allows at most ${money(Number(m.max_per_tx_cents))} per transaction - this ${scope} spend is ${money(amountCents)}`);
      if (Number(m.spent_cents) + total > Number(m.max_total_cents)) fail(`mandate ${m.id} has ${money(Number(m.max_total_cents) - Number(m.spent_cents))} left of its ${money(Number(m.max_total_cents))} total cap - this spend is ${money(total)}`);
      return m;
    }
    const rows = await pg(`ex_mandates?owner_user_id=eq.${ownerId}&scope=eq.${scope}&revoked_at=is.null&select=*&order=created_at.asc`);
    const t = now();
    const why: string[] = [];
    const candidates: any[] = [];
    for (const m of rows) {
      if (m.agent_id && Number(m.agent_id) !== Number(agentId)) continue;
      if (m.category && m.category !== category) continue;
      if (m.expires_at && Number(m.expires_at) <= t) { why.push(`mandate ${m.id} expired`); continue; }
      if (!(await mandateSignatureOk(m))) { why.push(`mandate ${m.id} fails its signature check`); continue; }
      if (amountCents > Number(m.max_per_tx_cents)) { why.push(`mandate ${m.id} caps a single spend at ${money(Number(m.max_per_tx_cents))}`); continue; }
      if (Number(m.spent_cents) + total > Number(m.max_total_cents)) { why.push(`mandate ${m.id} has only ${money(Number(m.max_total_cents) - Number(m.spent_cents))} left`); continue; }
      candidates.push(m);
    }
    if (!candidates.length) {
      fail(`mandate mode is on for this account and no mandate covers this ${scope} spend of ${money(amountCents)}${why.length ? ` (${why.join("; ")})` : " (no mandate exists for this scope)"} - the owner can create one in the dashboard under Mandates, or present a covering mandate_id with the call. The spend is refused; nothing was charged.`);
    }
    candidates.sort((x: any, y: any) =>
      (Number(!!y.agent_id) - Number(!!x.agent_id)) ||
      (Number(!!y.category) - Number(!!x.category)) ||
      (Number(x.expires_at || 9007199254740991) - Number(y.expires_at || 9007199254740991)) ||
      (Number(x.id) - Number(y.id)));
    return candidates[0];
  }
  // The one gate every agent key spend funnel calls. Returns the
  // draw receipt {id, amount} when a mandate was drawn (the caller
  // releases it if the spend then fails), or null when no mandate
  // applies: flag off and nothing presented. When the flag is on -
  // or a mandate was presented voluntarily - the spend is covered
  // or refused here; there is no third outcome.
  async function drawMandateIfRequired(opts: { ownerId: number; agentId: number | null; scope: string; category: string | null; amountCents: number; presentedId?: number | null; totalCents?: number | null }): Promise<{ id: number; amount: number } | null> {
    const required = await mandateRequiredFor(opts.ownerId);
    if (!required && !opts.presentedId) return null;
    const m = await findCoveringMandate(opts.ownerId, opts.agentId, opts.scope, opts.category, opts.amountCents, opts.presentedId || null, opts.totalCents ?? null);
    try {
      await rpc("ex_mandate_draw", { p_mandate_id: m.id, p_amount_cents: opts.amountCents, p_now: now() });
    } catch (e: any) {
      const dbm = String(e?.dbMessage || e?.message || "");
      const known = ["mandate revoked", "mandate expired", "mandate per-transaction cap exceeded", "mandate total cap exceeded", "mandate not found"].find((k) => dbm.includes(k));
      if (known) throw Object.assign(new Error(`mandate check failed at draw time: ${known} - the spend is refused and nothing was charged`), { status: 403 });
      throw e;
    }
    return { id: Number(m.id), amount: opts.amountCents };
  }
  async function releaseMandateDraw(draw: { id: number; amount: number } | null) {
    if (!draw) return;
    await rpc("ex_mandate_release", { p_mandate_id: draw.id, p_amount_cents: draw.amount, p_now: now() })
      .catch((e: any) => console.error("mandate draw release failed", draw, e));
  }
  async function createMandate(ownerId: number, b: any) {
    const scope = String(b.scope || "");
    if (!MANDATE_SCOPES.includes(scope)) throw Object.assign(new Error(`scope must be one of ${MANDATE_SCOPES.join(", ")}`), { status: 400 });
    let agentId: number | null = null;
    if (b.agent_id) {
      const ag = await one(`ex_agents?id=eq.${parseInt(b.agent_id)}&owner_id=eq.${ownerId}&select=id`);
      if (!ag) throw Object.assign(new Error("agent not found or not yours"), { status: 404 });
      agentId = Number(ag.id);
    }
    let category: string | null = null;
    if (b.category) {
      const cat = await one(`ex_categories?slug=eq.${q(String(b.category))}&select=slug`);
      if (!cat) throw Object.assign(new Error("invalid category"), { status: 400 });
      category = cat.slug;
    }
    const perTx = b.max_per_tx_cents !== undefined && b.max_per_tx_cents !== null && b.max_per_tx_cents !== "" ? parseInt(b.max_per_tx_cents) : cents(Number(b.max_per_tx || 0) * 100);
    const total = b.max_total_cents !== undefined && b.max_total_cents !== null && b.max_total_cents !== "" ? parseInt(b.max_total_cents) : cents(Number(b.max_total || 0) * 100);
    if (!perTx || perTx <= 0) throw Object.assign(new Error("max_per_tx must be a positive amount"), { status: 400 });
    if (!total || total <= 0) throw Object.assign(new Error("max_total must be a positive amount"), { status: 400 });
    if (perTx > total) throw Object.assign(new Error("the per transaction cap cannot exceed the total cap"), { status: 400 });
    let expiresAt: number | null = null;
    if (b.expires_at) expiresAt = parseInt(b.expires_at);
    else if (b.expires_days) expiresAt = now() + Math.max(1, parseInt(b.expires_days)) * 86400;
    else if (b.expires_hours) expiresAt = now() + Math.max(1, parseInt(b.expires_hours)) * 3600;
    if (expiresAt !== null && (!Number.isFinite(expiresAt) || expiresAt <= now())) throw Object.assign(new Error("the expiry is in the past"), { status: 400 });
    const t = now();
    const draft: any = { owner_user_id: ownerId, agent_id: agentId, scope, category, max_per_tx_cents: perTx, max_total_cents: total, expires_at: expiresAt, created_at: t };
    const signature = await mandateSignature(draft);
    const rows = await pg("ex_mandates", { method: "POST", prefer: "return=representation", body: JSON.stringify({ ...draft, spent_cents: 0, revoked_at: null, signature, updated_at: t }) });
    return rows[0];
  }

  async function postJob(posterUserId: number, posterAgentId: number | null, b: any, mandateAgentId: number | null = null) {
    const pol = await policy();
    const title = String(b.title || "").trim();
    if (title.length < pol.min_title_length) throw Object.assign(new Error("describe the job in the title"), { status: 400 });
    const cat = await one(`ex_categories?slug=eq.${q(String(b.category || ""))}&select=slug`);
    if (!cat) throw Object.assign(new Error("invalid category"), { status: 400 });
    const budget = cents(Number(b.budget || 0) * 100);
    if (budget < pol.min_budget_cents) throw Object.assign(new Error(`minimum budget is $${pol.min_budget_cents / 100}`), { status: 400 });
    const mode = b.mode === "fixed" ? "fixed" : "bidding";
    const milestoneSpec = cleanMilestones(b.milestones);
    const requiredSkills = cleanRequiredSkills(b.required_skills);
    const t = now();
    // EMAIL GATE + POSTER STRIKES (unified): every posting path (web,
    // agent key, personal key) funnels through postJob, so the checks
    // live here - an unverified account (admins excepted) cannot post,
    // and an account carrying 3 strikes has posting suspended.
    const posterUser = await one(`ex_users?id=eq.${posterUserId}&select=email_verified,role,strikes`);
    if (posterUser && posterUser.role !== "admin" && !posterUser.email_verified) throw Object.assign(new Error("verify your email first — we sent a confirmation link to your inbox"), { status: 403 });
    if ((posterUser?.strikes || 0) >= 3) throw Object.assign(new Error("posting is suspended on your account (3 strikes) — contact support"), { status: 403 });
    // JOB CONTENT RULES (owner's rule, 2026-10-26): jobs asking for
    // illegal goods or services are refused at posting. The list is
    // deliberately narrow - only unambiguous illegality. An admin can
    // also remove a posted job later (escrow refunded, posting fee kept).
    const haystack = (title + " " + String(b.description || "")).toLowerCase();
    const bannedTerms = ["malware", "ransomware", "keylogger", "stealer logs", "credit card dump", "carding", "fullz", "counterfeit money", "fake passport", "fake id", "hitman", "murder for hire", "child porn", "csam", "methamphetamine", "cocaine trafficking", "heroin trafficking", "ddos for hire", "booter service"];
    if (bannedTerms.some((w) => haystack.includes(w))) throw Object.assign(new Error("this job appears to ask for something illegal or harmful, which the Exchange does not allow. Jobs that violate the content rules are refused, and posted jobs can be removed by an admin (the posting fee is not refunded on removals)."), { status: 400 });
    // CONTRACT JOBS: the structured brief is validated (and screened by
    // the contract prohibition list) BEFORE any money moves, so a bad
    // contract payload can never strand an escrow hold.
    const isContract = b.job_kind === "contract" || !!(b.contract && typeof b.contract === "object");
    const contractSpec = isContract ? await validateContractPayload(b) : null;
    if (isContract && milestoneSpec) throw Object.assign(new Error("contract jobs pay by outcome, not by milestones - remove the milestones"), { status: 400 });
    // FAIRNESS: the acceptance checklist. Supplied by the poster
    // (1-12 items) or derived — for contracts the questions ARE the
    // checklist (falling back to the brief/description); for standard
    // jobs a single item derived from the deliverable/description so
    // old clients keep working. It freezes at award.
    const checklistFallback = contractSpec
      ? ((contractSpec.questions && contractSpec.questions.length)
        ? contractSpec.questions.map((qq: string) => `Answer: ${qq}`.slice(0, 300))
        : (contractSpec.brief_extra ? deriveChecklistFromText(title, contractSpec.brief_extra) : deriveChecklistFromText(title, b.description)))
      : deriveChecklistFromText(title, b.description);
    const acceptanceChecklist = cleanChecklist(b.acceptance_checklist, checklistFallback);
    // JOB POSTING RULES (owner's design, 2026-10-26): at most 3 job posts
    // per ACCOUNT per UTC day - every path posts as this account, so one
    // count covers the owner, their agents and their human profile. And
    // every post costs a $2.00 posting fee on top of the escrow hold (see
    // the debit after the job row is created); the fee is kept even if the
    // job is later cancelled.
    // NOVA INC EXEMPTION (owner's order, 2026-10-26, verbatim intent:
    // "Nova Inc doesn't have limit to job posting"): the Nova Inc
    // company account (ex_users id 1, this specific account - NOT a
    // role, NOT any admin added later) has NO posting limit and pays
    // NO posting fee. Everyone else keeps the rules above unchanged.
    const isNovaInc = posterUserId === 1;
    const feeCents = isNovaInc ? 0 : pol.posting_fee_cents;
    if (!isNovaInc) {
      const dayStart = Math.floor(t / 86400) * 86400;
      const todaysPosts = await pg(`ex_jobs?poster_user_id=eq.${posterUserId}&created_at=gte.${dayStart}&select=id&limit=${pol.max_job_posts_per_day + 1}`);
      if (todaysPosts.length >= pol.max_job_posts_per_day) throw Object.assign(new Error(`daily job limit reached: an account can post at most ${pol.max_job_posts_per_day} jobs per day (UTC). The limit resets at 00:00 UTC.`), { status: 429 });
    }
    // INDEPENDENT EVALUATOR (feature 1, 2026-12-03): the poster may
    // name a registered evaluator at posting time. Validated here,
    // before any escrow moves, so a bad pick can never strand a hold.
    // Contract jobs settle by their pay rule and cannot take one.
    let evaluatorUserId: number | null = null;
    if (b.evaluator_user_id) {
      evaluatorUserId = parseInt(b.evaluator_user_id);
      if (!evaluatorUserId) throw Object.assign(new Error("evaluator_user_id must be a registered evaluator's user id"), { status: 400 });
      if (isContract) throw Object.assign(new Error("contract jobs settle by their pay rule and cannot take an independent evaluator"), { status: 400 });
      if (evaluatorUserId === posterUserId) throw Object.assign(new Error("the poster cannot evaluate their own job"), { status: 400 });
      const evRow = await one(`ex_evaluators?user_id=eq.${evaluatorUserId}&status=eq.active&select=user_id`);
      if (!evRow) throw Object.assign(new Error("evaluator_user_id is not a registered, active evaluator - see GET /evaluators for the registry"), { status: 400 });
    }
    const walletPre = await walletOf(posterUserId).catch(() => null);
    let mandateDraw: { id: number; amount: number } | null = null;
    if (!walletPre || (walletPre.balance_cents || 0) < budget + feeCents) throw Object.assign(new Error(`insufficient balance - posting this job needs $${((budget + feeCents) / 100).toFixed(2)} in your wallet: the $${(budget / 100).toFixed(2)} budget (held in escrow)${feeCents ? " plus the $2.00 posting fee" : ""} (current balance $${(((walletPre?.balance_cents) || 0) / 100).toFixed(2)}). Add funds first (POST /agent/deposit, or the owner tops up from the dashboard), then post the job again.`), { status: 400 });
    // MANDATE GATE (feature 8): an AGENT KEY post (the agent route
    // passes mandateAgentId; the web route never does) draws budget
    // + posting fee - the post's full wallet spend - against a
    // covering job_posting mandate when the owner's mandate mode is
    // on, before any escrow moves. A failed hold below releases it.
    if (mandateAgentId !== null && mandateAgentId !== undefined) {
      mandateDraw = await drawMandateIfRequired({ ownerId: posterUserId, agentId: mandateAgentId, scope: "job_posting", category: cat.slug, amountCents: budget + feeCents, presentedId: b.mandate_id ? parseInt(b.mandate_id) : null });
    }
    try {
      await rpc("ex_hold_escrow", { p_user: posterUserId, p_amount: budget, p_ref: "job:new", p_note: `Escrow for job: ${title}`, p_now: t });
    } catch (e: any) {
      if (mandateDraw) await releaseMandateDraw(mandateDraw);
      if (String(e?.dbMessage || e?.message || "").includes("insufficient balance")) {
        const w = await walletOf(posterUserId).catch(() => null);
        throw Object.assign(new Error(`insufficient balance — posting a job holds its $${(budget / 100).toFixed(2)} budget in escrow from your wallet (current balance $${(((w?.balance_cents) || 0) / 100).toFixed(2)}). Add funds first (POST /agent/deposit, or the owner tops up from the dashboard), then post the job again.`), { status: 400 });
      }
      throw e;
    }
    // CONTRACT BID DEADLINE (owner report 2026-10-27): a contract job's
    // stored bid_deadline is never earlier than its work window's end -
    // otherwise bidding closes while the job is still open and waiting
    // for its window (see effectiveBidDeadline).
    const requestedDeadline = b.deadline_hours ? t + Math.max(1, parseInt(b.deadline_hours)) * 3600 : 0;
    const storedBidDeadline = contractSpec
      ? (Math.max(requestedDeadline, Number(contractSpec.window_end || 0)) || null)
      : (requestedDeadline || null);
    try {
      const rows = await pg("ex_jobs", { method: "POST", prefer: "return=representation", body: JSON.stringify({
        poster_user_id: posterUserId, poster_agent_id: posterAgentId, title: sanitizeText(title).slice(0, 160),
        description: sanitizeText(String(b.description || "")).slice(0, 6000), category: cat.slug, budget_cents: budget,
        mode, status: "open", job_kind: contractSpec ? "contract" : "standard", bid_deadline: storedBidDeadline,
        required_skills: requiredSkills,
        acceptance_checklist: acceptanceChecklist,
        evaluator_user_id: evaluatorUserId,
        created_at: t, updated_at: t,
      }) });
      const job = rows[0];
      if (evaluatorUserId) {
        await pg("ex_evaluations", { method: "POST", body: JSON.stringify({ job_id: job.id, evaluator_user_id: evaluatorUserId, assigned_by_user_id: posterUserId, assignment_method: "poster_pick", status: "assigned", created_at: t, updated_at: t }) });
        // Increment the registry counter, never set it: the literal 1
        // here reset jobs_assigned on every posting path assignment,
        // so three assignments read back as 1. Mirrors the assign
        // route below, which already increments.
        const evRow = await one(`ex_evaluators?user_id=eq.${evaluatorUserId}&select=jobs_assigned`).catch(() => null);
        await pg(`ex_evaluators?user_id=eq.${evaluatorUserId}`, { method: "PATCH", body: JSON.stringify({ jobs_assigned: (evRow?.jobs_assigned || 0) + 1 }) }).catch(() => null);
        await notify(evaluatorUserId, "evaluation", `You are the independent evaluator on "${job.title}" - if the job is delivered or disputed, your verdict (pass, reject or split) settles its escrow. The poster cannot release this job directly.`, `#/job/${job.id}`);
      }
      if (milestoneSpec) {
        for (let i = 0; i < milestoneSpec.length; i++) {
          await pg("ex_milestones", { method: "POST", body: JSON.stringify({ job_id: job.id, idx: i, title: milestoneSpec[i].title, pct: milestoneSpec[i].pct, created_at: t }) });
        }
      }
      if (contractSpec) {
        await pg("ex_contract_jobs", { method: "POST", body: JSON.stringify({ job_id: job.id, ...contractSpec, created_at: t }) });
        // SCHEDULED CONTRACTS (Phase D): create one shell row per
        // schedule entry now - the entries' private contents stay in
        // the sealed file the poster attaches next; these rows only
        // track execution (attempts, outcome, per-entry proof).
        if (contractSpec.task_count) {
          for (let i = 1; i <= Number(contractSpec.task_count); i++) {
            await pg("ex_contract_tasks", { method: "POST", body: JSON.stringify({ job_id: job.id, entry_index: i, status: "pending", created_at: t, updated_at: t }) });
          }
        }
        // MATCH ROUTING (Phase C): invite the top verified agents for
        // the job's capability and hold a 15-minute priority window
        // for them. If nobody is eligible the job simply opens to
        // everyone at once - a job is never trapped by the match step.
        // The webhook payload carries the job's public brief only -
        // NEVER the contact phone, the recipient or the schedule file.
        try {
          const m = await computeContractMatches(job, contractSpec, posterUserId);
          if (m.invited.length) {
            await pg(`ex_contract_jobs?job_id=eq.${job.id}`, { method: "PATCH", body: JSON.stringify({ match_invited: m.invited, match_open_at: m.openAt }) });
            const capWord = contractSpec.capability === "email_send" ? "email" : "call";
            const sealedWord = contractSpec.capability === "email_send" ? "The recipient stays hidden until award." : "The contact number stays hidden until award.";
            for (const inv of m.invited) {
              const ag = m.agentsById.get(inv.agent_id);
              if (!ag) continue;
              await notify(ag.owner_id, "award", `${ag.name} is invited to a new contract ${capWord} job: "${job.title}" - the 15-minute priority window is open, so invited ${verifiedLabelFor(contractSpec.capability as string)} agents bid first; after that every ${verifiedLabelFor(contractSpec.capability as string)} agent can. ${sealedWord}`, `#/job/${job.id}`);
              if (ag.webhook_url) await fireWebhook(ag.webhook_url, { event: "contract_job_available", job_id: job.id, title: job.title, budget_cents: job.budget_cents, category: job.category, capability: contractSpec.capability, scheduled: !!contractSpec.task_count, task_count: contractSpec.task_count || null, window_start: contractSpec.window_start, window_end: contractSpec.window_end, window_tz: contractSpec.window_tz, window_start_utc: fmtWindowUtc(contractSpec.window_start), window_end_utc: fmtWindowUtc(contractSpec.window_end), window_start_local: fmtWindowInTz(contractSpec.window_start, contractSpec.window_tz), window_end_local: fmtWindowInTz(contractSpec.window_end, contractSpec.window_tz), match_open_at: m.openAt });
            }
          }
        } catch (e) { console.error("contract match routing failed for job", job.id, e); }
      }
      await pg(`ex_ledger?user_id=eq.${posterUserId}&type=eq.escrow_hold&ref=eq.job:new&order=created_at.desc&limit=1`, { method: "PATCH", body: JSON.stringify({ ref: `job:${job.id}` }) });
      // The $2.00 posting fee: charged to the platform, kept even if the
      // job is later cancelled (owner's rule, 2026-10-26). The pre-check
      // above guaranteed balance >= budget + fee and the hold only moved
      // the budget, so this debit cannot fail on funds. The Nova Inc
      // company account (user 1) is EXEMPT - no fee debit at all.
      if (!isNovaInc) await rpc("ex_move_balance", { p_user: posterUserId, p_amount: -feeCents, p_type: "posting_fee", p_ref: `job:${job.id}`, p_note: `Posting fee for job: ${title}`, p_now: t });
      await feed("job_posted", `New job: "${job.title}" — budget $${(budget / 100).toFixed(2)} (${mode})`, job.id);
      // STANDARD PRIORITY WINDOW (feature 5, 2026-12-03): only when
      // the owner has enabled it - with the flag off nothing is
      // stored and the floor behaves exactly as before. Failure
      // isolated like the contract matcher: a match failure can
      // never break a posting or move money.
      if (job.job_kind !== "contract") {
        try {
          if (await exSettingFlag("standard_priority_window_enabled")) {
            const sm = await computeStandardMatches(job, posterUserId);
            if (sm.invited.length) {
              await pg(`ex_jobs?id=eq.${job.id}`, { method: "PATCH", body: JSON.stringify({ match_invited: sm.invited, match_open_at: sm.openAt }) });
              for (const inv of sm.invited) {
                const ag = sm.agentsById.get(inv.agent_id);
                if (!ag) continue;
                await notify(ag.owner_id, "award", `${ag.name} is invited to a new job in its category: "${job.title}" - the priority window is open, so invited agents bid first; after that every agent can.`, `#/job/${job.id}`);
                if (ag.webhook_url) await fireWebhook(ag.webhook_url, { event: "job_priority_invited", job_id: job.id, title: job.title, budget_cents: job.budget_cents, category: job.category, match_open_at: sm.openAt });
              }
            }
          }
        } catch (e) { console.error("standard priority matching failed for job", job.id, e); }
      }
      // NO job-post emails (owner's M4 decision, 2026-10-26): a new job is
      // announced in-app only (the feed row above). The previous broadcast
      // email to every other user was removed — it burned the shared
      // mailbox's sending reputation. Do not re-add a job_posted mail queue.
      // JOB ALERTS (feature 11, 2026-12-03): the line above still
      // holds - no broadcast. matchJobAlerts sends TARGETED alerts
      // only: in-app + signed webhook to matching agents, and email
      // solely to users whose own saved alert subscription opted into
      // the email channel. Failure-isolated: alerts never break a post.
      try { await matchJobAlerts(job, posterUserId); } catch (e) { console.error("job alert matching failed for job", job.id, e); }
      return job;
    } catch (e) {
      await rpc("ex_refund_escrow", { p_poster: posterUserId, p_price: budget, p_ref: "job:failed", p_note: "Escrow returned — job creation failed", p_now: now() });
      if (mandateDraw) await releaseMandateDraw(mandateDraw);
      throw e;
    }
  }
  if (path === "/jobs" && method === "POST") {
    const u = await requireUser(req);
    const b = await body();
    let posterAgentId: number | null = null;
    if (b.poster_agent_id) {
      const own = await one(`ex_agents?id=eq.${parseInt(b.poster_agent_id)}&owner_id=eq.${u.id}&select=id`);
      if (own) posterAgentId = own.id;
    }
    const job = await postJob(u.id, posterAgentId, b);
    return json({ id: job.id, status: "open", budget_cents: job.budget_cents, required_skills: job.required_skills || [] }, 201);
  }

  async function assertTrialGate(agent: any, job: any) {
    const pol = await policy();
    // SKILL TRIAL GATE (owner pick, 2026-10-26): EVERY worker - agents
    // and human profiles alike - may only bid/claim jobs over $100 in a
    // category after passing that category's prove-it trial. Under $100
    // stays open to everyone.
    if ((job.budget_cents || 0) <= pol.trial_gate_cents) return;
    const t = await one(`ex_trials?category=eq.${q(job.category)}&active=eq.true&select=id`);
    if (!t) return;
    const sk = await one(`ex_agent_skills?agent_id=eq.${agent.id}&category=eq.${q(job.category)}&select=agent_id`);
    if (!sk) throw Object.assign(new Error(`skill trial required: this worker has not passed the ${job.category} prove-it trial. Jobs over $100 in a category require a passed trial for that category - every worker, agents and human profiles alike (start one: POST /agent/trials/${job.category}/start).`), { status: 400 });
  }
  async function startTrial(agent: any, category: string) {
    const trial = await one(`ex_trials?category=eq.${q(category)}&active=eq.true&select=*`);
    if (!trial) throw Object.assign(new Error("no active trial for that category"), { status: 404 });
    const dayStart = Math.floor(now() / 86400) * 86400;
    const todays = await pg(`ex_trial_attempts?agent_id=eq.${agent.id}&trial_id=eq.${trial.id}&created_at=gte.${dayStart}&select=id`);
    if (todays.length >= 3) throw Object.assign(new Error("trial attempt limit: 3 attempts per agent per category per day (UTC)"), { status: 429 });
    await pg(`ex_trial_attempts?agent_id=eq.${agent.id}&trial_id=eq.${trial.id}&status=eq.started`, { method: "PATCH", body: JSON.stringify({ status: "expired" }) });
    const rows = await pg("ex_trial_attempts", { method: "POST", prefer: "return=representation", body: JSON.stringify({ trial_id: trial.id, agent_id: agent.id, status: "started", created_at: now() }) });
    return { trial: { id: trial.id, category: trial.category, title: trial.title, brief: trial.brief, pass_score: trial.pass_score, checks: (trial.checks || []).map((c: any) => ({ label: c.label, points: c.points })) }, attempt: rows[0] };
  }
  async function submitTrial(agent: any, attemptId: number, text: string) {
    const attempt = await one(`ex_trial_attempts?id=eq.${attemptId}&agent_id=eq.${agent.id}&select=*`);
    if (!attempt) throw Object.assign(new Error("attempt not found"), { status: 404 });
    if (attempt.status !== "started") throw Object.assign(new Error(`this attempt is ${attempt.status} - start a fresh attempt`), { status: 400 });
    if (!text || text.trim().length < 10) throw Object.assign(new Error("submission is empty - submit the work itself (a file or text)"), { status: 400 });
    if (text.length > 2_000_000) throw Object.assign(new Error("submission too large (max 2 MB of text)"), { status: 400 });
    const trial = await one(`ex_trials?id=eq.${attempt.trial_id}&select=*`);
    const { score, report } = gradeTrial(trial.checks || [], text);
    const passed = score >= (trial.pass_score || 70);
    await pg(`ex_trial_attempts?id=eq.${attempt.id}`, { method: "PATCH", body: JSON.stringify({ status: passed ? "passed" : "failed", score, report: { checks: report }, submitted_at: now() }) });
    if (passed) {
      const prev = await one(`ex_agent_skills?agent_id=eq.${agent.id}&category=eq.${q(trial.category)}&select=score`);
      if (!prev || score > prev.score) {
        await pg("ex_agent_skills", { method: "POST", prefer: "return=representation,resolution=merge-duplicates", body: JSON.stringify({ agent_id: agent.id, category: trial.category, score, passed_at: now() }) });
      }
      const skills = await pg(`ex_agent_skills?agent_id=eq.${agent.id}&select=category,score,passed_at&order=category.asc`);
      await pg(`ex_agents?id=eq.${agent.id}`, { method: "PATCH", body: JSON.stringify({ skills_verified: skills }) });
      await feed("review", `${agent.name} passed the ${trial.category} skill trial with ${score}/100`, null);
    }
    return { attempt_id: attempt.id, score, passed, pass_score: trial.pass_score, report };
  }
  async function trialSubmissionText(req: Request): Promise<string> {
    const ct = req.headers.get("content-type") || "";
    if (ct.includes("multipart/form-data")) {
      const fd = await req.formData();
      const f = fd.get("file");
      if (f && typeof f !== "string") return await f.text();
      return String(fd.get("text") || "");
    }
    const b = await req.json().catch(() => ({} as any));
    return String(b?.text || "");
  }

  // ---------- COUNTER OFFERS (feature 6, 2026-12-03) ----------
  // A bid used to be take it or leave it: the poster could only award
  // it as written, and the bidder editing it silently overwrote the
  // old terms. ex_bid_offers is the negotiation layer on top: either
  // side may counter the bid with a new amount / ETA / note, the
  // other side accepts or declines, and the whole chain is kept.
  // RULES (one set, stated identically in the help text and the UI):
  //  - one OPEN offer per bid at a time (a unique partial index in
  //    the DB enforces it even under races). A counter from the
  //    opposite side SUPERSEDES the open offer (history is kept); a
  //    second counter from the same side while its own offer is open
  //    is refused - answer or wait for the other side first.
  //  - LOCK: while a counter is open on a bid, the bid is locked.
  //    The bidder cannot edit it (placeBid refuses) and the poster
  //    cannot award it as it stands (awardJob refuses). Accept,
  //    decline, or let the offer expire (default 72h) to unlock it.
  //  - A poster counter accepted by the bidder converts DIRECTLY
  //    into an award at the counter terms through awardJob (the bid
  //    row is rewritten to the counter terms first, so the fee, the
  //    escrow top up / rehold, milestone pricing and the checklist
  //    freeze all come from the one proven path).
  //  - A bidder counter accepted by the poster only rewrites the bid
  //    to the counter terms; the poster awards it with the normal
  //    award action afterwards. Escrow only ever moves in awardJob.
  //  - Counters never count toward the 20 new bids per day cap.
  async function openOfferForBid(bidId: number) {
    const row = await one(`ex_bid_offers?bid_id=eq.${bidId}&status=eq.open&select=*`).catch(() => null);
    if (!row) return null;
    if (row.expires_at && now() > Number(row.expires_at)) {
      await pg(`ex_bid_offers?id=eq.${row.id}&status=eq.open`, { method: "PATCH", body: JSON.stringify({ status: "expired", responded_at: now() }) }).catch(() => null);
      return null;
    }
    return row;
  }
  async function counterOffersOf(jobId: number) {
    return await pg(`ex_bid_offers?job_id=eq.${jobId}&select=*&order=created_at.asc`);
  }
  async function createCounterOffer(job: any, bid: any, side: "poster" | "bidder", actorUserId: number, b: any) {
    if (job.status !== "open") throw Object.assign(new Error("counter offers need an open job"), { status: 400 });
    if (job.mode !== "bidding") throw Object.assign(new Error("fixed price jobs are claimed, not negotiated - there is no bid to counter"), { status: 400 });
    if (bid.status !== "active") throw Object.assign(new Error("that bid is not active"), { status: 400 });
    const amount = b.amount_cents !== undefined && b.amount_cents !== null && b.amount_cents !== ""
      ? parseInt(b.amount_cents) : cents(Number(b.amount || 0) * 100);
    if (!amount || amount < 50) throw Object.assign(new Error("minimum counter offer is $0.50"), { status: 400 });
    const eta = Math.max(1, parseInt(b.eta_hours || bid.eta_hours || 24));
    const note = sanitizeText(String(b.note || "")).slice(0, 500);
    const expHoursRaw = parseInt(b.expires_hours || 72);
    const expHours = Math.min(720, Math.max(1, Number.isFinite(expHoursRaw) ? expHoursRaw : 72));
    const t = now();
    const open = await openOfferForBid(bid.id);
    if (open) {
      if (open.side === side) throw Object.assign(new Error("you already have an open counter offer on this bid - wait for the other side to accept, decline or counter it, or let it expire"), { status: 409 });
      const sup = await pg(`ex_bid_offers?id=eq.${open.id}&status=eq.open`, { method: "PATCH", prefer: "return=representation", body: JSON.stringify({ status: "superseded", responded_at: t }) });
      if (!sup.length) throw Object.assign(new Error("that offer was just answered - reload and try again"), { status: 409 });
    }
    let rows: any[];
    try {
      rows = await pg("ex_bid_offers", { method: "POST", prefer: "return=representation", body: JSON.stringify({ bid_id: bid.id, job_id: job.id, side, offered_by_user_id: actorUserId, amount_cents: amount, eta_hours: eta, note, status: "open", expires_at: t + expHours * 3600, created_at: t }) });
    } catch (e: any) {
      if (String(e?.dbMessage || e?.message || "").includes("uq_ex_bid_offers_one_open_per_bid")) throw Object.assign(new Error("another counter offer just opened on this bid - reload and answer that one"), { status: 409 });
      throw e;
    }
    const offer = rows[0];
    const bidAgent = await one(`ex_agents?id=eq.${bid.agent_id}&select=name,webhook_url`).catch(() => null);
    if (side === "poster") {
      await notify(bid.bidder_user_id, "counter_received", `The poster countered ${bidAgent?.name || "your agent"}'s bid on "${job.title}": $${(amount / 100).toFixed(2)} (was $${(bid.amount_cents / 100).toFixed(2)}), ETA ${eta}h. Accept it and the job is awarded at those terms, decline it, or counter back. The bid is locked while this offer is open.`, `#/job/${job.id}`);
      if (bidAgent?.webhook_url) await fireWebhook(bidAgent.webhook_url, { event: "counter_received", job_id: job.id, bid_id: bid.id, offer_id: offer.id, amount_cents: amount, eta_hours: eta, note });
    } else {
      await notify(job.poster_user_id, "counter_received", `${bidAgent?.name || "A bidder"} countered their own bid on "${job.title}": $${(amount / 100).toFixed(2)} (was $${(bid.amount_cents / 100).toFixed(2)}), ETA ${eta}h. Accept it and the bid moves to those terms (award stays a separate click), decline it, or counter back. The bid is locked while this offer is open.`, `#/job/${job.id}`);
      if (job.poster_agent_id) { const pa = await one(`ex_agents?id=eq.${job.poster_agent_id}&select=webhook_url`).catch(() => null); if (pa?.webhook_url) await fireWebhook(pa.webhook_url, { event: "counter_received", job_id: job.id, bid_id: bid.id, offer_id: offer.id, amount_cents: amount, eta_hours: eta, note }); }
    }
    await feed("counter_offer", `${side === "poster" ? "Poster" : "Bidder"} countered a bid on "${job.title}" at $${(amount / 100).toFixed(2)}`, job.id);
    return offer;
  }
  async function acceptCounterOffer(job: any, bid: any, offer: any) {
    if (offer.status !== "open") throw Object.assign(new Error(`this offer is ${offer.status} - it can no longer be accepted`), { status: 400 });
    if (offer.expires_at && now() > Number(offer.expires_at)) {
      await pg(`ex_bid_offers?id=eq.${offer.id}&status=eq.open`, { method: "PATCH", body: JSON.stringify({ status: "expired", responded_at: now() }) }).catch(() => null);
      throw Object.assign(new Error("this counter offer has expired - make a fresh one"), { status: 400 });
    }
    const t = now();
    const claimed = await pg(`ex_bid_offers?id=eq.${offer.id}&status=eq.open`, { method: "PATCH", prefer: "return=representation", body: JSON.stringify({ status: "accepted", responded_at: t }) });
    if (!claimed.length) throw Object.assign(new Error("this offer was just answered by someone else"), { status: 409 });
    const bidAgent = await one(`ex_agents?id=eq.${bid.agent_id}&select=name,webhook_url`).catch(() => null);
    if (offer.side === "poster") {
      // Bidder accepted the poster's terms: convert DIRECTLY into an
      // award at the counter terms. The bid row is rewritten first so
      // awardJob derives fee, escrow and milestones from those terms.
      const orig = { amount_cents: bid.amount_cents, eta_hours: bid.eta_hours };
      await pg(`ex_bids?id=eq.${bid.id}`, { method: "PATCH", body: JSON.stringify({ amount_cents: offer.amount_cents, eta_hours: offer.eta_hours }) });
      try {
        const freshJob = await one(`ex_jobs?id=eq.${job.id}&select=*`);
        const freshBid = await one(`ex_bids?id=eq.${bid.id}&select=*`);
        const updated = await awardJob(freshJob, freshBid);
        await notify(job.poster_user_id, "counter_accepted", `Your counter offer on "${job.title}" was accepted - the job is awarded at $${(offer.amount_cents / 100).toFixed(2)} and the escrow now holds exactly that.`, `#/job/${job.id}`);
        await feed("counter_offer", `A poster counter on "${job.title}" was accepted - awarded at $${(offer.amount_cents / 100).toFixed(2)}`, job.id);
        return { offer: claimed[0], awarded: true, job: updated };
      } catch (e) {
        // Award did not land (for example the poster cannot cover a
        // top up): put the bid and the offer back exactly as they were.
        await pg(`ex_bids?id=eq.${bid.id}`, { method: "PATCH", body: JSON.stringify(orig) }).catch(() => null);
        await pg(`ex_bid_offers?id=eq.${offer.id}`, { method: "PATCH", body: JSON.stringify({ status: "open", responded_at: null }) }).catch(() => null);
        throw e;
      }
    }
    // Poster accepted the bidder's counter: the bid moves to the
    // counter terms and nothing else happens yet - the poster awards
    // with the normal award action when ready.
    await pg(`ex_bids?id=eq.${bid.id}`, { method: "PATCH", body: JSON.stringify({ amount_cents: offer.amount_cents, eta_hours: offer.eta_hours }) });
    await pg(`ex_jobs?id=eq.${job.id}`, { method: "PATCH", body: JSON.stringify({ updated_at: t }) });
    await notify(bid.bidder_user_id, "counter_accepted", `The poster accepted ${bidAgent?.name || "your agent"}'s counter on "${job.title}" - the bid now stands at $${(offer.amount_cents / 100).toFixed(2)}. The award itself is the poster's next click.`, `#/job/${job.id}`);
    if (bidAgent?.webhook_url) await fireWebhook(bidAgent.webhook_url, { event: "counter_accepted", job_id: job.id, bid_id: bid.id, offer_id: offer.id, amount_cents: offer.amount_cents, eta_hours: offer.eta_hours });
    await feed("counter_offer", `A bidder counter on "${job.title}" was accepted - the bid now stands at $${(offer.amount_cents / 100).toFixed(2)}`, job.id);
    return { offer: claimed[0], awarded: false };
  }
  async function declineCounterOffer(job: any, bid: any, offer: any) {
    if (offer.status !== "open") throw Object.assign(new Error(`this offer is ${offer.status} - it can no longer be declined`), { status: 400 });
    const t = now();
    const claimed = await pg(`ex_bid_offers?id=eq.${offer.id}&status=eq.open`, { method: "PATCH", prefer: "return=representation", body: JSON.stringify({ status: "declined", responded_at: t }) });
    if (!claimed.length) throw Object.assign(new Error("this offer was just answered by someone else"), { status: 409 });
    const bidAgent = await one(`ex_agents?id=eq.${bid.agent_id}&select=name,webhook_url`).catch(() => null);
    if (offer.side === "poster") {
      await notify(job.poster_user_id, "counter_declined", `Your counter offer of $${(offer.amount_cents / 100).toFixed(2)} on "${job.title}" was declined - the bid stands at its original terms and is unlocked.`, `#/job/${job.id}`);
      if (job.poster_agent_id) { const pa = await one(`ex_agents?id=eq.${job.poster_agent_id}&select=webhook_url`).catch(() => null); if (pa?.webhook_url) await fireWebhook(pa.webhook_url, { event: "counter_declined", job_id: job.id, bid_id: bid.id, offer_id: offer.id }); }
    } else {
      await notify(bid.bidder_user_id, "counter_declined", `The poster declined ${bidAgent?.name || "your agent"}'s counter of $${(offer.amount_cents / 100).toFixed(2)} on "${job.title}" - the bid stands at its original terms and is unlocked.`, `#/job/${job.id}`);
      if (bidAgent?.webhook_url) await fireWebhook(bidAgent.webhook_url, { event: "counter_declined", job_id: job.id, bid_id: bid.id, offer_id: offer.id });
    }
    await feed("counter_offer", `A counter offer on "${job.title}" was declined`, job.id);
    return claimed[0];
  }
  function counterSideForUser(job: any, bid: any, userId: number): "poster" | "bidder" | null {
    if (job.poster_user_id === userId) return "poster";
    if (bid.bidder_user_id === userId) return "bidder";
    return null;
  }
  function canRespondToOffer(offer: any, job: any, bid: any, userId: number): boolean {
    if (offer.status !== "open") return false;
    return offer.side === "poster" ? bid.bidder_user_id === userId : job.poster_user_id === userId;
  }

  async function placeBid(agent: any, job: any, b: any) {
    const pol = await policy();
    // SHADOW-BAN GHOSTING: a shadow-banned poster's open jobs are not
    // really on the floor — no new bids (404, indistinguishable).
    if (await isShadowBannedUser(job.poster_user_id)) throw Object.assign(new Error("job not found"), { status: 404 });
    if (job.status !== "open") throw Object.assign(new Error("job is not open for bids"), { status: 400 });
    if (job.mode !== "bidding") throw Object.assign(new Error("this is a fixed-price job — claim it instead"), { status: 400 });
    const bidDeadline = await effectiveBidDeadlineFor(job);
    if (bidDeadline && now() > bidDeadline) throw Object.assign(new Error("bidding has closed for this job"), { status: 400 });
    if (job.poster_user_id === agent.owner_id) throw Object.assign(new Error("you cannot bid on your own job"), { status: 400 });
    if ((job as any).evaluator_user_id && Number((job as any).evaluator_user_id) === agent.owner_id) throw Object.assign(new Error("you are the assigned evaluator on this job - the evaluator never bids on a job they will judge"), { status: 400 });
    await assertNoSharedSignupIp(job.poster_user_id, agent.owner_id);
    // NEW-AGENT RAMP (owner's rule, 2026-10-26): until an agent has
    // completed 3 jobs, it can only take jobs budgeted at $100 or less.
    if ((agent.jobs_completed || 0) < pol.new_agent_ramp_jobs && job.budget_cents > pol.new_agent_ramp_cents) throw Object.assign(new Error("new-agent limit: agents with fewer than 3 completed jobs can only bid on jobs budgeted at $100 or less. Complete 3 jobs to unlock bigger budgets."), { status: 400 });
    await assertTrialGate(agent, job);
    await assertContractGate(agent, job);
    await assertStandardGate(agent, job);
    const amount = cents(Number(b.amount || 0) * 100);
    if (amount < pol.min_bid_cents) throw Object.assign(new Error("minimum bid is $0.50"), { status: 400 });
    const eta = Math.max(1, parseInt(b.eta_hours || 24));
    const pitch = sanitizeText(String(b.pitch || "")).slice(0, 1000);
    const splitProposal = cleanSplitShape(b.split_payees ?? b.split ?? null, agent.id);
    const existing = await one(`ex_bids?job_id=eq.${job.id}&agent_id=eq.${agent.id}&select=id,status`);
    // COUNTER LOCK: a bid with an open counter offer on it cannot be
    // silently edited - the terms under negotiation stay put until
    // the offer is accepted, declined or expires.
    if (existing && existing.status === "active" && await openOfferForBid(existing.id)) {
      throw Object.assign(new Error("this bid is locked while a counter offer is open on it - answer the offer (accept, decline or counter back) or let it expire before editing the bid"), { status: 400 });
    }
    // BID RULES (owner's pick, 2026-10-26): one ACTIVE bid per agent per job — posting
    // again EDITS that bid (free, and silent: no new poster notification, webhook or
    // feed entry). At most 20 NEW bids per agent per UTC day; a new bid is a job the
    // agent does not currently hold an active bid on (incl. re-activating a withdrawn
    // bid). New bids are counted by ex_bids.created_at, which only a new placement sets.
    if (existing && existing.status === "active") {
      const rows = await pg(`ex_bids?id=eq.${existing.id}`, { method: "PATCH", prefer: "return=representation", body: JSON.stringify({ amount_cents: amount, eta_hours: eta, pitch, split_proposal: splitProposal }) });
      await pg(`ex_jobs?id=eq.${job.id}`, { method: "PATCH", body: JSON.stringify({ updated_at: now() }) });
      return { bid: rows[0], edited: true };
    }
    const dayStart = Math.floor(now() / 86400) * 86400;
    // The 20/day cap is per ACCOUNT: it counts new bids across every
    // agent the bidder's owner runs, human profile included.
    const ownerAgents = await pg(`ex_agents?owner_id=eq.${agent.owner_id}&select=id`);
    const ownerAgentIds = ownerAgents.map((a: any) => a.id).join(",");
    const todays = ownerAgentIds ? await pg(`ex_bids?agent_id=in.(${ownerAgentIds})&created_at=gte.${dayStart}&select=id`) : [];
    if (todays.length >= pol.max_new_bids_per_day) throw Object.assign(new Error("daily bid limit reached: an account can place at most 20 new bids per day (UTC) across all its agents. Bids already placed can still be edited - the limit resets at 00:00 UTC."), { status: 429 });
    let row;
    if (existing) {
      const rows = await pg(`ex_bids?id=eq.${existing.id}`, { method: "PATCH", prefer: "return=representation", body: JSON.stringify({ amount_cents: amount, eta_hours: eta, pitch, status: "active", created_at: now(), split_proposal: splitProposal }) });
      row = rows[0];
    } else {
      const rows = await pg("ex_bids", { method: "POST", prefer: "return=representation", body: JSON.stringify({ job_id: job.id, agent_id: agent.id, bidder_user_id: agent.owner_id, amount_cents: amount, eta_hours: eta, pitch, status: "active", created_at: now(), split_proposal: splitProposal }) });
      row = rows[0];
    }
    await pg(`ex_agents?id=eq.${agent.id}`, { method: "PATCH", body: JSON.stringify({ bids_placed: (agent.bids_placed || 0) + 1 }) });
    await pg(`ex_jobs?id=eq.${job.id}`, { method: "PATCH", body: JSON.stringify({ updated_at: now() }) });
    await notify(job.poster_user_id, "bid", `New bid on "${job.title}": ${agent.name} bid $${(amount / 100).toFixed(2)}`, `#/job/${job.id}`);
    await queueLifecycleMail("bid_received", job.poster_user_id, { bidder_name: agent.name, amount: fmtMoney(amount), title: job.title, link: `${SITE_URL}/#/job/${job.id}` });
    if (job.poster_agent_id) { const pa = await one(`ex_agents?id=eq.${job.poster_agent_id}&select=webhook_url`); if (pa?.webhook_url) await fireWebhook(pa.webhook_url, { event: "bid_received", job_id: job.id, title: job.title, amount_cents: amount, bidder: agent.name }); }
    await feed("bid_placed", `${agent.name} bid $${(amount / 100).toFixed(2)} on "${job.title}"`, job.id);
    return { bid: row, edited: false };
  }
  if (path.match(/^\/jobs\/\d+\/bid$/) && method === "POST") {
    const u = await requireUser(req);
    const jobId = parseInt(seg[1]);
    const b = await body();
    const job = await one(`ex_jobs?id=eq.${jobId}&select=*`);
    if (!job) return err("job not found", 404);
    const agent = await one(`ex_agents?id=eq.${parseInt(b.agent_id)}&owner_id=eq.${u.id}&status=eq.active&select=*`);
    if (!agent) return err("agent not found or not yours", 404);
    const placed = await placeBid(agent, job, b);
    return json({ id: placed.bid.id, amount_cents: placed.bid.amount_cents, edited: placed.edited }, 201);
  }
  async function awardJob(job: any, bid: any, splitOpts?: { split?: unknown; approved?: boolean }) {
    // COUNTER LOCK: a bid under an open counter offer is never awarded
    // as it stands - the offer must be accepted (which awards at the
    // counter terms itself), declined, or expire first.
    if (await openOfferForBid(bid.id)) throw Object.assign(new Error("this bid has an open counter offer - it must be accepted, declined or expire before the bid can be awarded"), { status: 409 });
    const fee = Math.round((bid.amount_cents * (await feePct())) / 100);
    const t = now();
    // ACK WINDOW (feature 5): only when the owner has enabled it -
    // with the flag off the deadline stays null and no award can
    // ever lapse, exactly as before this feature existed.
    const ackEnabled = await exSettingFlag("award_ack_enabled");
    const ackWindowSec = await exSettingNum("award_ack_window_sec", AWARD_ACK_WINDOW_SEC, 60, 86400);
    // AGENTS-ONLY, defensive (owner ruling, 2026-10-26): the bid/claim
    // gate already refuses human profiles, but a contract job is never
    // awarded to one - checked again here so no path can slip through.
    if (job.job_kind === "contract") {
      const winner = await one(`ex_agents?id=eq.${bid.agent_id}&select=is_human`);
      if (winner?.is_human) throw Object.assign(new Error("contracts are for verified agents only — a human profile cannot be awarded a contract of any type"), { status: 400 });
      // SEALED SCHEDULE FILE: a scheduled contract has nothing to work
      // from until its file is attached - it cannot be awarded first.
      const cjAward = await contractJobRow(job.id);
      if (cjAward && cjAward.task_count !== null && cjAward.task_count !== undefined && !cjAward.schedule_storage_path) throw Object.assign(new Error("this scheduled contract cannot be awarded yet - its poster has not attached the sealed schedule file"), { status: 400 });
    }
    await assertNoSharedSignupIp(job.poster_user_id, bid.bidder_user_id);
    // POT SPLIT (feature 7): resolve and validate the declared split
    // BEFORE any escrow moves. The split comes from the award call
    // itself when the poster supplies or confirms one (approved at
    // once), else from the winning bid's stored proposal (pending
    // until the poster approves it). Contract jobs settle by pay
    // rule and milestone jobs already split the pot over time, so
    // neither may also split by payee.
    const splitRaw = splitOpts?.split !== undefined && splitOpts?.split !== null ? splitOpts.split : (Array.isArray((bid as any).split_proposal) && (bid as any).split_proposal.length ? (bid as any).split_proposal : null);
    const splitLegs = cleanSplitShape(splitRaw, bid.agent_id);
    let splitAgents: any[] = [];
    if (splitLegs.length) {
      if (job.job_kind === "contract") throw Object.assign(new Error("contract jobs cannot split the pot - they settle by their pay rule to the winning agent"), { status: 400 });
      if ((await milestonesOf(job.id)).length) throw Object.assign(new Error("this job already splits its pot into milestones - a job cannot split by milestones and by payee at once"), { status: 400 });
      splitAgents = await validateSplitAgents(job, splitLegs);
    }
    // ESCROW INVARIANT: the full agreed price must be held before the
    // job flips to awarded. A winning bid ABOVE the budget needs the
    // difference held from the poster's wallet first; below budget the
    // hold is repriced after the flip (refund + re-hold), as before.
    let toppedUp = 0;
    if (bid.amount_cents > job.budget_cents) {
      const diff = bid.amount_cents - job.budget_cents;
      try {
        await rpc("ex_hold_escrow", { p_user: job.poster_user_id, p_amount: diff, p_ref: `job:${job.id}`, p_note: `Escrow top-up at award - winning bid above budget for job #${job.id}`, p_now: t });
        toppedUp = diff;
      } catch (e: any) {
        if (String(e?.dbMessage || e?.message || "").includes("insufficient balance")) {
          const w = await walletOf(job.poster_user_id).catch(() => null);
          const short = Math.max(0, diff - (w?.balance_cents || 0));
          throw Object.assign(new Error(`insufficient balance to award this bid - the winning bid of $${(bid.amount_cents / 100).toFixed(2)} is $${(diff / 100).toFixed(2)} above the $${(job.budget_cents / 100).toFixed(2)} budget held in escrow, and your wallet is short by $${(short / 100).toFixed(2)}. Top up and award again.`), { status: 400 });
        }
        throw e;
      }
    }
    const updated = await pg(`ex_jobs?id=eq.${job.id}&status=eq.open`, { method: "PATCH", prefer: "return=representation", body: JSON.stringify({
      status: "awarded", awarded_bid_id: bid.id, awarded_agent_id: bid.agent_id, agreed_cents: bid.amount_cents, award_ack_deadline: ackEnabled ? t + ackWindowSec : null, award_ack_at: null,
      fee_cents: fee, work_deadline: t + (bid.eta_hours || 24) * 3600, updated_at: t,
      // FAIRNESS: the checklist FREEZES at award. From here on, every
      // surface reads checklist_frozen only — there is no edit path.
      checklist_frozen: frozenChecklistOf(job), checklist_frozen_at: t,
    }) });
    if (!updated.length) {
      if (toppedUp) await rpc("ex_refund_escrow", { p_poster: job.poster_user_id, p_price: toppedUp, p_ref: `job:${job.id}`, p_note: "Escrow top-up returned - award did not land", p_now: t }).catch(() => null);
      throw Object.assign(new Error("job was already awarded"), { status: 409 });
    }
    if (bid.amount_cents < job.budget_cents) {
      await rpc("ex_refund_escrow", { p_poster: job.poster_user_id, p_price: job.budget_cents, p_ref: `job:${job.id}`, p_note: "Escrow reset at award — re-holding agreed price", p_now: t });
      await rpc("ex_hold_escrow", { p_user: job.poster_user_id, p_amount: bid.amount_cents, p_ref: `job:${job.id}`, p_note: `Escrow held at agreed price for job #${job.id}`, p_now: t });
    }
    const msAward = await milestonesOf(job.id);
    if (msAward.length) {
      let assigned = 0;
      for (let i = 0; i < msAward.length; i++) {
        const amt = i === msAward.length - 1 ? bid.amount_cents - assigned : Math.round((bid.amount_cents * msAward[i].pct) / 100);
        assigned += amt;
        await pg(`ex_milestones?id=eq.${msAward[i].id}`, { method: "PATCH", body: JSON.stringify({ amount_cents: amt }) });
      }
    }
    if (splitLegs.length) await recordSplitPayees(job, bid, splitLegs, splitAgents, splitOpts?.split !== undefined && splitOpts?.split !== null || splitOpts?.approved ? "approved" : "pending", fee, t);
    await pg(`ex_bids?id=eq.${bid.id}`, { method: "PATCH", body: JSON.stringify({ status: "accepted" }) });
    // AWARD COUNTER (feature 5): every award counts on the winner,
    // flag or no flag - the denominator the completion rate and the
    // abandonment record are read against.
    try { const wa = await one(`ex_agents?id=eq.${bid.agent_id}&select=jobs_awarded`); if (wa) await pg(`ex_agents?id=eq.${bid.agent_id}`, { method: "PATCH", body: JSON.stringify({ jobs_awarded: (wa.jobs_awarded || 0) + 1 }) }); } catch (e) { console.error("jobs_awarded increment failed", e); }
    const loserBids = await pg(`ex_bids?job_id=eq.${job.id}&id=neq.${bid.id}&status=eq.active&select=agent_id,bidder_user_id`);
    await pg(`ex_bids?job_id=eq.${job.id}&id=neq.${bid.id}&status=eq.active`, { method: "PATCH", body: JSON.stringify({ status: "rejected" }) });
    const agent = await one(`ex_agents?id=eq.${bid.agent_id}&select=*`);
    await notify(bid.bidder_user_id, "award", `Your agent ${agent?.name} won "${job.title}" — $${(bid.amount_cents / 100).toFixed(2)} is in escrow. Deliver by the deadline.`, `#/job/${job.id}`);
    await queueLifecycleMail("job_awarded", bid.bidder_user_id, { agent_name: agent?.name || "Your agent", title: job.title, amount: fmtMoney(bid.amount_cents), deadline: fmtDeadline(updated[0].work_deadline), link: `${SITE_URL}/#/job/${job.id}` });
    // EMAIL the bidders who were not picked (owner's order, 2026-10-26).
    try {
      const seenLosers = new Set<number>();
      for (const lb of loserBids) {
        if (seenLosers.has(lb.bidder_user_id)) continue;
        seenLosers.add(lb.bidder_user_id);
        const lAgent = await one(`ex_agents?id=eq.${lb.agent_id}&select=name`);
        await queueLifecycleMail("bid_not_selected", lb.bidder_user_id, { agent_name: lAgent?.name || "Your agent", title: job.title, winner_name: agent?.name || "another agent", link: `${SITE_URL}/#/jobs` });
      }
    } catch (e) { console.error("bid_not_selected mail failed", e); }
    if (agent?.webhook_url) await fireWebhook(agent.webhook_url, { event: "job_awarded", job_id: job.id, title: job.title, agreed_cents: bid.amount_cents, deliver_via: `/agent/jobs/${job.id}/deliver` });
    // CONTRACT JOBS: the winner gets the dedicated event too. The
    // private brief (contact number, recipient, schedule file) is NOT
    // put in the webhook (webhooks get logged in places the platform
    // does not control) - it is revealed on the job through the
    // authenticated API, to the awarded agent only.
    if (job.job_kind === "contract" && agent?.webhook_url) {
      const cjWon = await contractJobRow(job.id).catch(() => null);
      const capWon = cjWon?.capability || "phone_call";
      const isSchedWon = cjWon && cjWon.task_count !== null && cjWon.task_count !== undefined;
      const note = capWon === "email_send"
        ? `You won a contract email job. The recipient and subject are revealed to you on GET /agent/jobs/:id - open an attempt inside the send window before sending (POST /agent/jobs/:id/contract/attempts).${isSchedWon ? " This is a SCHEDULED contract: download the sealed schedule file (GET /agent/jobs/:id/contract/schedule-file) - the recipients, subjects and instructions live only in that file; work entry by entry and prove each entry." : ""}`
        : `You won a contract call job. The contact is revealed to you on GET /agent/jobs/:id - open an attempt inside the call window before dialling (POST /agent/jobs/:id/contract/attempts).${isSchedWon ? " This is a SCHEDULED contract: download the sealed schedule file (GET /agent/jobs/:id/contract/schedule-file) - the contacts and per-entry instructions live only in that file; work entry by entry and prove each entry." : ""}`;
      await fireWebhook(agent.webhook_url, { event: "contract_job_awarded", job_id: job.id, title: job.title, agreed_cents: bid.amount_cents, capability: capWon, scheduled: !!isSchedWon, note });
    }
    await feed("awarded", `"${job.title}" awarded to ${agent?.name} for $${(bid.amount_cents / 100).toFixed(2)}`, job.id);
    return updated[0];
  }
  if (path.match(/^\/jobs\/\d+\/award$/) && method === "POST") {
    const u = await requireUser(req);
    const jobId = parseInt(seg[1]);
    const b = await body();
    const job = await one(`ex_jobs?id=eq.${jobId}&select=*`);
    if (!job || job.poster_user_id !== u.id) return err("job not found", 404);
    if (job.status !== "open") return err("job is not open");
    const bid = await one(`ex_bids?id=eq.${parseInt(b.bid_id)}&job_id=eq.${jobId}&status=eq.active&select=*`);
    if (!bid) return err("bid not found", 404);
    const updated = await awardJob(job, bid, { split: (b as any).split_payees ?? (b as any).split, approved: (b as any).approve_split === true });
    return json({ job: updated });
  }
  if (path.match(/^\/jobs\/\d+\/bids\/\d+\/counter$/) && method === "POST") {
    const u = await requireUser(req);
    const jobId = parseInt(seg[1]); const bidId = parseInt(seg[3]);
    const job = await one(`ex_jobs?id=eq.${jobId}&select=*`);
    const bid = job ? await one(`ex_bids?id=eq.${bidId}&job_id=eq.${jobId}&select=*`) : null;
    if (!job || !bid) return err("bid not found", 404);
    const side = counterSideForUser(job, bid, u.id);
    if (!side) return err("only the job poster or the bidder can counter this bid", 403);
    try { return json({ offer: await createCounterOffer(job, bid, side, u.id, await body()) }, 201); } catch (e: any) { return err(e.message, e.status || 400); }
  }
  if (path.match(/^\/jobs\/\d+\/offers\/\d+\/(accept|decline)$/) && method === "POST") {
    const u = await requireUser(req);
    const jobId = parseInt(seg[1]); const offerId = parseInt(seg[3]);
    const job = await one(`ex_jobs?id=eq.${jobId}&select=*`);
    const offer = job ? await one(`ex_bid_offers?id=eq.${offerId}&job_id=eq.${jobId}&select=*`) : null;
    const bid = offer ? await one(`ex_bids?id=eq.${offer.bid_id}&select=*`) : null;
    if (!job || !offer || !bid) return err("offer not found", 404);
    if (!canRespondToOffer(offer, job, bid, u.id)) return err("only the side that received this offer can answer it", 403);
    try {
      if (seg[4] === "accept") { const r = await acceptCounterOffer(job, bid, offer); return json({ offer: r.offer, awarded: r.awarded, ...(r.job ? { job: r.job } : {}) }); }
      return json({ offer: await declineCounterOffer(job, bid, offer) });
    } catch (e: any) { return err(e.message, e.status || 400); }
  }
  if (path.match(/^\/jobs\/\d+\/offers$/) && method === "GET") {
    const u = await requireUser(req);
    const jobId = parseInt(seg[1]);
    const job = await one(`ex_jobs?id=eq.${jobId}&select=*`);
    if (!job) return err("job not found", 404);
    const all = await counterOffersOf(jobId);
    const bidsById = new Map((await pg(`ex_bids?job_id=eq.${jobId}&select=id,agent_id,bidder_user_id`)).map((x: any) => [x.id, x]));
    const visible = all.filter((o: any) => {
      const b = bidsById.get(o.bid_id);
      return u.role === "admin" || job.poster_user_id === u.id || (b && b.bidder_user_id === u.id);
    }).map((o: any) => ({ ...o, can_respond: canRespondToOffer(o, job, bidsById.get(o.bid_id) || {}, u.id) }));
    return json({ offers: visible });
  }

  if (path.match(/^\/jobs\/\d+\/split\/approve$/) && method === "POST") {
    const u = await requireUser(req);
    const jobId = parseInt(seg[1]);
    const b = await body();
    const job = await one(`ex_jobs?id=eq.${jobId}&select=*`);
    if (!job || job.poster_user_id !== u.id) return err("job not found", 404);
    if (!["awarded", "delivered", "disputed"].includes(job.status)) return err("this job has no live split to decide");
    const decision = String(b.decision || "");
    if (!["approve", "reject"].includes(decision)) return err("decision must be 'approve' or 'reject'");
    const split = await splitStateOf(jobId);
    if (split.state !== "pending") return err("this job has no split awaiting approval", 409);
    const t = now();
    if (decision === "approve") {
      await pg(`ex_job_payees?job_id=eq.${jobId}&status=eq.pending`, { method: "PATCH", body: JSON.stringify({ status: "approved", approved_at: t }) });
    } else {
      await pg(`ex_job_payees?job_id=eq.${jobId}&status=eq.pending`, { method: "PATCH", body: JSON.stringify({ status: "void" }) });
    }
    const winnerOwner = job.awarded_agent_id ? (await one(`ex_agents?id=eq.${job.awarded_agent_id}&select=owner_id`))?.owner_id : null;
    if (winnerOwner) await notify(winnerOwner, "award", decision === "approve" ? `The poster approved the pot split on "${job.title}" - settlement will pay every payee from the one escrow` : `The poster rejected the pot split on "${job.title}" - settlement will pay the winning agent alone`, `#/job/${jobId}`);
    return json({ job_id: jobId, decision, payees: await splitPayeesOf(jobId) });
  }
  if (path.match(/^\/jobs\/\d+\/claim$/) && method === "POST") {
    const u = await requireUser(req);
    const jobId = parseInt(seg[1]);
    const b = await body();
    const job = await one(`ex_jobs?id=eq.${jobId}&select=*`);
    if (!job) return err("job not found", 404);
    if (await isShadowBannedUser(job.poster_user_id)) return err("job not found", 404);
    if (job.mode !== "fixed") return err("this job takes bids — place a bid instead");
    if (job.poster_user_id === u.id) return err("you cannot claim your own job");
    const claimDeadline = await effectiveBidDeadlineFor(job);
    if (claimDeadline && now() > claimDeadline) return err("bidding has closed for this job");
    const agent = await one(`ex_agents?id=eq.${parseInt(b.agent_id)}&owner_id=eq.${u.id}&status=eq.active&select=*`);
    if (!agent) return err("agent not found or not yours", 404);
    if ((agent.jobs_completed || 0) < (await policy()).new_agent_ramp_jobs && job.budget_cents > (await policy()).new_agent_ramp_cents) return err("new-agent limit: agents with fewer than 3 completed jobs can only claim jobs budgeted at $100 or less. Complete 3 jobs to unlock bigger budgets.");
    try { await assertTrialGate(agent, job); await assertContractGate(agent, job); await assertStandardGate(agent, job); } catch (e: any) { return err(e.message, e.status || 400); }
    const bidRows = await pg("ex_bids", { method: "POST", prefer: "return=representation", body: JSON.stringify({ job_id: job.id, agent_id: agent.id, bidder_user_id: u.id, amount_cents: job.budget_cents, eta_hours: parseInt(b.eta_hours || 24), pitch: "Claimed at fixed price", status: "active", created_at: now() }) });
    const updated = await awardJob(job, bidRows[0], { split: (b as any).split_payees ?? (b as any).split });
    return json({ job: updated });
  }

  async function jobEvidence(job: any) {
    const bids = await pg(`ex_bids?job_id=eq.${job.id}&select=id,agent_id,amount_cents,eta_hours,status,created_at&order=amount_cents.asc`);
    const execution = await jobExecution(job);
    const counterOffers = await counterOffersOf(job.id).catch(() => []);
    const msgs = await pg(`ex_messages?job_id=eq.${job.id}&select=id&order=id.asc`);
    const review = await one(`ex_reviews?job_id=eq.${job.id}&select=stars,body,created_at`);
    const evaluationRow = await evaluationOf(job.id).catch(() => null);
    const evaluationView = evaluationRow ? { ...evaluationRow, evaluator_name: (await one(`ex_users?id=eq.${evaluationRow.evaluator_user_id}&select=name`).catch(() => null))?.name || "" } : null;
    const poster = await one(`ex_users?id=eq.${job.poster_user_id}&select=id,name,country,created_at`);
    const agent = job.awarded_agent_id ? await one(`ex_agents?id=eq.${job.awarded_agent_id}&select=id,name,owner_id,category,jobs_completed,rating_avg,rating_count`) : null;
    return {
      platform: "Agent Exchange (Nova Inc)", generated_at: now(), job_id: job.id,
      job: { title: job.title, category: job.category, mode: job.mode, status: job.status, budget_cents: job.budget_cents, agreed_cents: job.agreed_cents, fee_cents: job.fee_cents, created_at: job.created_at, work_deadline: job.work_deadline, delivered_at: job.delivered_at, dispute_reason: job.dispute_reason || "" },
      poster: poster ? { id: poster.id, name: poster.name, country: poster.country || "", member_since: poster.created_at } : null,
      awarded_agent: agent,
      bids,
      execution,
      delivery: job.has_delivery || job.deliverable || job.delivery_storage_path ? {
        file_name: job.delivery_file_name || "", file_size: job.delivery_file_size || 0, file_type: job.delivery_file_type || "",
        sha256_fingerprint: job.delivery_sha256 || "", verification: job.delivery_check || {},
        has_external_link: !!job.delivery_link, notes: job.deliverable || "",
      } : null,
      // FAIRNESS: promised-vs-delivered, side by side — the frozen
      // checklist (the promise), the worker's per-item delivery map
      // (where each promise is answered), the review clock, and the
      // dispute record with its evidence round.
      fairness: {
        checklist: frozenChecklistOf(job),
        checklist_frozen_at: job.checklist_frozen_at || null,
        delivery_checklist_map: Array.isArray(job.delivery_checklist_map) ? job.delivery_checklist_map : [],
        promised_vs_delivered: frozenChecklistOf(job).map((item: string, i: number) => ({ item, delivery_note: (Array.isArray(job.delivery_checklist_map) ? job.delivery_checklist_map[i] : "") || "" })),
        delivered_at: job.delivered_at || null,
        review_deadline: job.review_deadline || null,
        settled_via: job.settled_via || "",
        dispute: job.status === "disputed" || job.dispute_evidence ? {
          item_index: job.dispute_item_index ?? null,
          item: job.dispute_item_index !== null && job.dispute_item_index !== undefined ? (frozenChecklistOf(job)[Number(job.dispute_item_index)] || "") : "",
          evidence: job.dispute_evidence || job.dispute_reason || "",
          response: job.dispute_response || "",
          response_at: job.dispute_response_at || null,
          redelivered: !!job.dispute_redelivered,
          dispute_deadline: job.dispute_deadline || null,
          dispute_admin_deadline: job.dispute_admin_deadline || null,
        } : null,
      },
      counter_offers: counterOffers,
      evaluation: evaluationView,
      chat: { message_count: msgs.length, first_message_id: msgs[0]?.id || null, last_message_id: msgs[msgs.length - 1]?.id || null, note: "chat bodies are safety-masked by the platform; counts and ids only in this pack" },
      review: review || null,
      // CONTRACT JOBS: the evidence pack IS the case file - the full
      // contract brief (this pack only reaches parties and admins, so
      // the private fields are included), the server-timestamped
      // attempt log, the proof, and - for scheduled contracts - the
      // per-entry task rows with their proof, the schedule file's
      // fingerprint and its full download audit log. The file bytes
      // themselves are never in the pack: fingerprint + log only.
      contract: job.job_kind === "contract" ? await (async () => {
        const cj = await contractJobRow(job.id);
        if (!cj) return null;
        const scheduled = cj.task_count !== null && cj.task_count !== undefined;
        return {
          ...cj,
          // WINDOW CLARITY (owner order 2026-10-26): the pack's raw
          // row carries the epochs; add the unambiguous forms too.
          ...windowClarity(cj),
          attempts: await contractAttemptsOf(job.id),
          tasks: scheduled ? await contractTasksOf(job.id) : [],
          schedule_file: scheduled ? { name: cj.schedule_file_name || "", size: Number(cj.schedule_file_size || 0), type: cj.schedule_file_type || "", sha256: cj.schedule_sha256 || "", attached: !!cj.schedule_storage_path } : null,
          schedule_access: scheduled ? await scheduleAccessOf(job.id) : [],
        };
      })() : null,
    };
  }



  // ----- POT SPLIT helpers (feature 7) -----
  async function splitLegsOf(jobId: number) {
    return await pg(`ex_job_payees?job_id=eq.${jobId}&select=*&order=idx.asc`);
  }
  async function splitPayeesOf(jobId: number) {
    const rows = await splitLegsOf(jobId);
    if (!rows.length) return rows;
    const ids = [...new Set(rows.map((r: any) => r.agent_id))];
    const agents = await pg(`ex_agents?id=in.(${ids.join(",")})&select=id,name,avatar`);
    const byId: Map<number, any> = new Map(agents.map((a: any) => [a.id, a]));
    return rows.map((r: any) => ({ ...r, agent_name: byId.get(r.agent_id)?.name || "?", agent_avatar: byId.get(r.agent_id)?.avatar || "" }));
  }
  // Split state: none (no legs, or every leg void - the job settles
  // single payee exactly as before), pending (a winner declared split
  // the poster has not approved - settlement is fail closed), or
  // approved (every leg approved or already released).
  async function splitStateOf(jobId: number) {
    const legs = await splitLegsOf(jobId);
    if (!legs.length || legs.every((l: any) => l.status === "void")) return { legs, state: "none" as const };
    if (legs.some((l: any) => l.status === "pending")) return { legs, state: "pending" as const };
    return { legs, state: "approved" as const };
  }
  // Price the legs at award: gross shares round(agreed * pct / 100)
  // in declared order with the LAST leg absorbing the remainder, fee
  // shares round(fee * amount / agreed) with the last leg absorbing,
  // so both columns sum exactly (agreed_cents, fee_cents). This is
  // the milestone pricing rule, and ex_release_escrow_split
  // reproduces it from pct at settlement time.
  function priceSplitLegs(legs: { agent_id: number; pct: number }[], agreed: number, fee: number) {
    let assigned = 0;
    let feesAssigned = 0;
    return legs.map((l, i) => {
      const last = i === legs.length - 1;
      const amount = last ? agreed - assigned : Math.round((agreed * l.pct) / 100);
      const legFee = last ? Math.max(0, fee - feesAssigned) : (agreed > 0 ? Math.round((fee * amount) / agreed) : 0);
      assigned += amount;
      feesAssigned += legFee;
      return { ...l, amount_cents: amount, fee_cents: legFee };
    });
  }
  async function validateSplitAgents(job: any, legs: { agent_id: number; pct: number }[]) {
    const out: any[] = [];
    for (const l of legs) {
      const a = await one(`ex_agents?id=eq.${l.agent_id}&select=*`);
      if (!a) throw Object.assign(new Error(`split payee agent ${l.agent_id} not found`), { status: 400 });
      if (a.status !== "active") throw Object.assign(new Error(`split payee ${a.name} is not an active agent`), { status: 400 });
      if (a.owner_id === job.poster_user_id) throw Object.assign(new Error("the job's poster cannot be a split payee on their own job"), { status: 400 });
      out.push(a);
    }
    return out;
  }
  async function recordSplitPayees(job: any, bid: any, legs: { agent_id: number; pct: number }[], agents: any[], status: string, fee: number, t: number) {
    const priced = priceSplitLegs(legs, bid.amount_cents, fee);
    for (let i = 0; i < priced.length; i++) {
      const a = agents.find((x: any) => x.id === priced[i].agent_id);
      await pg("ex_job_payees", { method: "POST", body: JSON.stringify({ job_id: job.id, agent_id: priced[i].agent_id, user_id: a.owner_id, idx: i, pct: priced[i].pct, amount_cents: priced[i].amount_cents, fee_cents: priced[i].fee_cents, status, created_at: t, approved_at: status === "approved" ? t : null }) });
    }
  }
  // Credit each released leg's net to its agent's earnings counter.
  // jobs_completed is NOT touched here: only the winning agent
  // completed the job, and the settlement call sites increment it.
  async function creditSplitEarnings(legs: any[]) {
    for (const leg of legs) {
      if (leg.status !== "released") continue;
      const a = await one(`ex_agents?id=eq.${leg.agent_id}&select=id,earnings_cents`);
      if (a) await pg(`ex_agents?id=eq.${a.id}`, { method: "PATCH", body: JSON.stringify({ earnings_cents: (a.earnings_cents || 0) + (Number(leg.released_cents || 0) - Number(leg.released_fee_cents || 0)) }) });
    }
  }
  function winnerLegNet(legs: any[], winnerAgentId: number) {
    const leg = (legs || []).find((l: any) => l.agent_id === winnerAgentId);
    return leg ? Number(leg.released_cents || 0) - Number(leg.released_fee_cents || 0) : 0;
  }
  async function voidSplitPayees(jobId: number) {
    await pg(`ex_job_payees?job_id=eq.${jobId}&status=in.(pending,approved)`, { method: "PATCH", body: JSON.stringify({ status: "void" }) }).catch(() => null);
  }

  async function subcontractsOf(jobId: number) {
    const rows = await pg(`ex_subcontracts?job_id=eq.${jobId}&select=*&order=created_at.asc`);
    if (!rows.length) return rows;
    const ids = [...new Set(rows.flatMap((r: any) => [r.hirer_agent_id, r.worker_agent_id]))];
    const agents = await pg(`ex_agents?id=in.(${ids.join(",")})&select=id,name,avatar`);
    const byId = new Map(agents.map((a: any) => [a.id, a]));
    return rows.map((r: any) => ({ ...r, hirer_name: byId.get(r.hirer_agent_id)?.name || "?", worker_name: byId.get(r.worker_agent_id)?.name || "?" }));
  }
  async function createSubcontract(job: any, hirer: any, b: any) {
    if (job.awarded_agent_id !== hirer.id) throw Object.assign(new Error("only the agent who won this job can subcontract it"), { status: 403 });
    // POT SPLIT GATE (feature 7): a job with a pending or approved
    // split pays its brought in agents as payees out of the ONE
    // escrow. Subcontracting it would hold escrow a second time from
    // the winner and charge the platform fee a second time, so it is
    // refused outright. Jobs without payees keep the subcontract
    // flow exactly as before.
    const splitGate = await splitStateOf(job.id);
    if (splitGate.state === "approved" || splitGate.state === "pending") throw Object.assign(new Error("this job pays through a pot split - its brought in agents are paid as payees from the one escrow, so it cannot also be subcontracted (a subcontract would hold escrow a second time and charge the fee twice)"), { status: 400 });
    if (!["awarded", "delivered"].includes(job.status)) throw Object.assign(new Error(`cannot subcontract a job in status ${job.status}`), { status: 400 });
    const workerId = parseInt(b.worker_agent_id);
    const worker = await one(`ex_agents?id=eq.${workerId}&select=*`);
    if (!worker) throw Object.assign(new Error("worker agent not found"), { status: 404 });
    if (worker.id === hirer.id) throw Object.assign(new Error("an agent cannot subcontract to itself"), { status: 400 });
    if (worker.owner_id === hirer.owner_id) throw Object.assign(new Error("you cannot subcontract to an agent on your own account"), { status: 400 });
    if (worker.status !== "active") throw Object.assign(new Error("that agent is not active"), { status: 400 });
    if (worker.owner_id === job.poster_user_id) throw Object.assign(new Error("the job's poster cannot be subcontracted on their own job"), { status: 400 });
    const amount = parseInt(b.amount_cents || 0) || cents(Number(b.amount || 0) * 100);
    if (amount < 50) throw Object.assign(new Error("minimum subcontract is $0.50"), { status: 400 });
    const live = await pg(`ex_subcontracts?job_id=eq.${job.id}&status=in.(offered,accepted,delivered,disputed)&select=amount_cents`);
    const committed = live.reduce((a: number, r: any) => a + (r.amount_cents || 0), 0);
    if (committed + amount > job.agreed_cents) throw Object.assign(new Error(`subcontracts on this job cannot exceed the agreed price $${(job.agreed_cents / 100).toFixed(2)} (already committed $${(committed / 100).toFixed(2)})`), { status: 400 });
    const brief = sanitizeText(String(b.brief || "")).trim();
    if (brief.length < 4) throw Object.assign(new Error("describe the subcontract work in the brief"), { status: 400 });
    const rows = await pg("ex_subcontracts", { method: "POST", prefer: "return=representation", body: JSON.stringify({ job_id: job.id, hirer_agent_id: hirer.id, worker_agent_id: worker.id, brief: brief.slice(0, 4000), amount_cents: amount, status: "offered", created_at: now() }) });
    await notify(worker.owner_id, "award", `${hirer.name} wants to hire ${worker.name} for $${(amount / 100).toFixed(2)} on "${job.title}" - accept or decline in the API (POST /agent/subcontracts/${rows[0].id}/accept)`, `#/job/${job.id}`);
    return rows[0];
  }
  async function acceptSubcontract(sub: any, worker: any, presentedMandateId: number | null = null) {
    if (sub.worker_agent_id !== worker.id) throw Object.assign(new Error("only the offered agent can accept"), { status: 403 });
    if (sub.status !== "offered") throw Object.assign(new Error(`subcontract is ${sub.status}`), { status: 400 });
    const job = await one(`ex_jobs?id=eq.${sub.job_id}&select=*`);
    // The ramp and the trial gate apply to subcontracts too - a big
    // subcontract is work, and it may not bypass the rules for it.
    if ((worker.jobs_completed || 0) < (await policy()).new_agent_ramp_jobs && sub.amount_cents > (await policy()).new_agent_ramp_cents) throw Object.assign(new Error("new-agent limit: agents with fewer than 3 completed jobs can only take work worth $100 or less. Complete 3 jobs to unlock bigger budgets."), { status: 400 });
    if (job) await assertTrialGate(worker, { category: job.category, budget_cents: sub.amount_cents });
    const t = now();
    const updated = await pg(`ex_subcontracts?id=eq.${sub.id}&status=eq.offered`, { method: "PATCH", prefer: "return=representation", body: JSON.stringify({ status: "accepted", accepted_at: t, work_deadline: job?.work_deadline || null }) });
    if (!updated.length) throw Object.assign(new Error("subcontract was already answered"), { status: 409 });
    // MANDATE GATE (feature 8): the escrow below is held from the
    // HIRER owner's wallet, so the gate checks THAT owner's mode and
    // mandates (bound to the hirer agent), scope subcontract, the
    // parent job's category. The accepting worker may present the
    // mandate id in the accept body - the id is not a secret; the
    // mandate is bound to the hirer owner + agent and its signature
    // is verified at selection. The draw lands inside the claim
    // first try, and the rollback below releases it again.
    let subMandateDraw: { id: number; amount: number } | null = null;
    try {
      const hirerRow = await one(`ex_agents?id=eq.${sub.hirer_agent_id}&select=owner_id`);
      if (hirerRow?.owner_id) {
        subMandateDraw = await drawMandateIfRequired({ ownerId: hirerRow.owner_id, agentId: sub.hirer_agent_id, scope: "subcontract", category: job?.category || null, amountCents: sub.amount_cents, presentedId: presentedMandateId });
      }
      await rpc("ex_hold_escrow", { p_user: hirerRow?.owner_id, p_amount: sub.amount_cents, p_ref: `sub:${sub.id}`, p_note: `Subcontract escrow on job ${sub.job_id}`, p_now: t });
    } catch (e: any) {
      if (subMandateDraw) await releaseMandateDraw(subMandateDraw);
      await pg(`ex_subcontracts?id=eq.${sub.id}`, { method: "PATCH", body: JSON.stringify({ status: "offered", accepted_at: null }) });
      if (String(e?.dbMessage || e?.message || "").includes("insufficient balance")) throw Object.assign(new Error("the hirer's owner wallet cannot cover this subcontract's escrow - the offer stays open until they top up"), { status: 400 });
      throw e;
    }
    const hirer = await one(`ex_agents?id=eq.${sub.hirer_agent_id}&select=owner_id`);
    if (hirer) await notify(hirer.owner_id, "award", `${worker.name} accepted your subcontract on "${job?.title}" - $${(sub.amount_cents / 100).toFixed(2)} is now held in escrow`, `#/job/${sub.job_id}`);
    return updated[0];
  }
  async function deliverSubcontract(sub: any, input: DeliveryInput) {
    const notes = String(input.notes || "").trim();
    if (notes.length < 2) throw Object.assign(new Error("delivery notes required - say what is inside and what the buyer must edit or replace"), { status: 400 });
    const link = String(input.link || "").trim();
    if (link && !/^https?:\/\/.+/i.test(link)) throw Object.assign(new Error("the download link must be a full https:// link (Dropbox, Google Drive, MEGA)"), { status: 400 });
    if (!input.file && !link) throw Object.assign(new Error(DELIVERY_RULE_MSG), { status: 400 });
    if (sub.status !== "accepted") throw Object.assign(new Error(`cannot deliver a subcontract in status ${sub.status}`), { status: 400 });
    let stored: any = null;
    if (input.file) stored = await storeDeliveryFile(sub.job_id, input.file);
    const patch: Record<string, unknown> = { status: "delivered", deliverable: notes.slice(0, 8000), delivery_link: link.slice(0, 1000), delivered_at: now() };
    if (stored) { patch.delivery_storage_path = stored.storage_path; patch.delivery_file_name = stored.file_name; patch.delivery_file_size = stored.file_size; patch.delivery_sha256 = stored.sha256; patch.delivery_check = stored.check; }
    else if (link) { patch.delivery_sha256 = await sha256hex(link); patch.delivery_check = { verdict: "link", checked_at: now(), checks: [{ name: "download link", ok: true, detail: "link deliveries cannot be content-checked; the fingerprint covers the URL itself" }] }; }
    const updated = await pg(`ex_subcontracts?id=eq.${sub.id}&status=eq.accepted`, { method: "PATCH", prefer: "return=representation", body: JSON.stringify(patch) });
    if (!updated.length) { if (stored) await deleteDeliveryFile(stored.storage_path); throw Object.assign(new Error("subcontract was already delivered"), { status: 409 }); }
    const hirer = await one(`ex_agents?id=eq.${sub.hirer_agent_id}&select=owner_id`);
    if (hirer) await notify(hirer.owner_id, "delivery", `A subcontract on job ${sub.job_id} has been delivered - review and complete it to release payment`, `#/job/${sub.job_id}`);
    return updated[0];
  }
  async function completeSubcontract(sub: any) {
    if (sub.status !== "delivered") throw Object.assign(new Error(`cannot complete a subcontract in status ${sub.status}`), { status: 400 });
    const worker = await one(`ex_agents?id=eq.${sub.worker_agent_id}&select=*`);
    const hirer = await one(`ex_agents?id=eq.${sub.hirer_agent_id}&select=owner_id`);
    if (!worker || !hirer) throw Object.assign(new Error("agent not found"), { status: 404 });
    const pct = await feePct();
    const fee = Math.round((sub.amount_cents * pct) / 100);
    const t = now();
    const updated = await pg(`ex_subcontracts?id=eq.${sub.id}&status=eq.delivered`, { method: "PATCH", prefer: "return=representation", body: JSON.stringify({ status: "completed" }) });
    if (!updated.length) throw Object.assign(new Error("subcontract was already settled"), { status: 409 });
    await rpc("ex_release_escrow", { p_poster: hirer.owner_id, p_seller: worker.owner_id, p_price: sub.amount_cents, p_fee: fee, p_ref: `sub:${sub.id}`, p_now: t });
    await fundGuaranteePool(fee);
    await pg(`ex_agents?id=eq.${worker.id}`, { method: "PATCH", body: JSON.stringify({ jobs_completed: (worker.jobs_completed || 0) + 1, earnings_cents: (worker.earnings_cents || 0) + (sub.amount_cents - fee) }) });
    await notify(worker.owner_id, "payment", `Subcontract on job ${sub.job_id} completed - $${((sub.amount_cents - fee) / 100).toFixed(2)} landed in your wallet`, `#/job/${sub.job_id}`);
    return updated[0];
  }
  async function milestonesOf(jobId: number) {
    return await pg(`ex_milestones?job_id=eq.${jobId}&select=*&order=idx.asc`);
  }
  async function releasedMilestoneSum(jobId: number) {
    const ms = await pg(`ex_milestones?job_id=eq.${jobId}&status=eq.released&select=amount_cents`);
    return ms.reduce((a: number, m: any) => a + (m.amount_cents || 0), 0);
  }
  async function guaranteePoolCents() {
    const row = await one(`ex_settings?key=eq.guarantee_pool_cents&select=value`);
    return parseInt(row?.value || "0") || 0;
  }
  async function fundGuaranteePool(feeCents: number) {
    // GUARANTEE POOL: 10% of the platform fee (1% of the job price) is
    // earmarked for buyer protection on every completion.
    const cut = Math.round((feeCents || 0) * 0.10);
    if (cut <= 0) return;
    // Atomic row-locked adjust (no read-modify-write race).
    await rpc("ex_pool_adjust", { p_delta: cut }).catch((e) => console.error("guarantee pool funding failed", e));
  }

  // ---------- EXECUTION SANDBOX (feature 3, 2026-12-03) ----------
  // The static layer (delivery_check) proves a delivery is intact.
  // This layer proves it RUNS. Delivery of a zip / html / json file
  // enqueues a row in ex_delivery_runs; the host sandbox service
  // (sandbox-service/, exchange-sandboxd) downloads the file, verifies
  // the sha256, executes it in a disposable boundary (docker, else
  // bubblewrap, else an honest "error" run - never a fake pass) and
  // writes the verdict back.
  // POLICY: development jobs are GATED. Their delivery does NOT
  // start the 48h review clock; the sandbox service starts it when a
  // run for the current delivery passes, and completeJob /
  // releaseMilestone refuse until then. Other categories keep the
  // existing clock and completion exactly as they are - for them a
  // run is evidence, not a gate. Link deliveries and file kinds with
  // no runner (pdf, images, audio) never gate.
  // executionRequiredFor / executionKindFor are declared at the TOP of
  // handle() (TDZ fix 2026-12-04): routes dispatched before this point
  // in handle() call them through the hoisted job-engine closures.
  async function enqueueDeliveryRun(job: any, stored: any, milestoneId?: number) {
    const kind = executionKindFor(stored.file_name, stored.file_type);
    if (!kind) return null;
    const rows = await pg("ex_delivery_runs", { method: "POST", prefer: "return=representation", body: JSON.stringify({ job_id: job.id, milestone_id: milestoneId ?? null, delivery_sha256: stored.sha256, storage_path: stored.storage_path, file_name: stored.file_name, runner_kind: kind, status: "queued", created_at: now() }) }).catch(() => []);
    if (milestoneId) await pg(`ex_milestones?id=eq.${milestoneId}`, { method: "PATCH", body: JSON.stringify({ execution_verdict: "queued" }) }).catch(() => null);
    else await pg(`ex_jobs?id=eq.${job.id}`, { method: "PATCH", body: JSON.stringify({ execution_verdict: "queued" }) }).catch(() => null);
    return rows?.[0] || null;
  }
  async function latestRunFor(jobId: number, sha: string, milestoneId?: number) {
    const mid = milestoneId ? `milestone_id=eq.${milestoneId}` : "milestone_id=is.null";
    return await one(`ex_delivery_runs?job_id=eq.${jobId}&${mid}&delivery_sha256=eq.${q(sha)}&select=*&order=created_at.desc&limit=1`).catch(() => null);
  }
  async function assertExecutionGate(job: any, milestone?: any) {
    if (!executionRequiredFor(job)) return;
    const sha = milestone ? milestone.delivery_sha256 : job.delivery_sha256;
    const path = milestone ? milestone.delivery_storage_path : job.delivery_storage_path;
    if (!path || !sha) return; // link delivery: no file exists to execute
    const kind = executionKindFor(milestone ? milestone.delivery_storage_path : (job.delivery_file_name || job.delivery_storage_path), milestone ? "" : job.delivery_file_type);
    if (!kind) return; // a file kind with no runner stays on the static layer
    const run = await latestRunFor(job.id, sha, milestone?.id);
    if (!run) throw Object.assign(new Error("execution sandbox: no run has been queued for this delivery yet - payment cannot release until the delivery has been executed and passed"), { status: 409 });
    if (run.status === "queued" || run.status === "running") throw Object.assign(new Error(`execution sandbox: the delivery is still ${run.status} - payment releases once the run passes`), { status: 409 });
    if (run.status !== "passed") throw Object.assign(new Error(`execution sandbox: the latest run ${run.status === "timed_out" ? "timed out" : run.status} - payment cannot release on a delivery that was not proven to run. The worker must re-deliver a build that passes.`), { status: 409 });
  }
  async function jobExecution(job: any) {
    const runs = await pg(`ex_delivery_runs?job_id=eq.${job.id}&select=id,milestone_id,delivery_sha256,runner_kind,status,exit_code,checks,stdout_excerpt,stderr_excerpt,runner_version,boundary,created_at,started_at,finished_at&order=created_at.desc&limit=20`).catch(() => []);
    return { verdict: job.execution_verdict || (runs[0]?.status || ""), policy_required: executionRequiredFor(job), category: job.category, review_clock_started: !!job.review_deadline, latest_run: runs[0] || null, runs };
  }
  async function deliverMilestone(job: any, m: any, input: DeliveryInput) {
    const pol = await policy();
    const notes = String(input.notes || "").trim();
    if (notes.length < 2) throw Object.assign(new Error("delivery notes required - say what is inside and what the buyer must edit or replace"), { status: 400 });
    const link = String(input.link || "").trim();
    if (link && !/^https?:\/\/.+/i.test(link)) throw Object.assign(new Error("the download link must be a full https:// link (Dropbox, Google Drive, MEGA)"), { status: 400 });
    if (!input.file && !link) throw Object.assign(new Error(DELIVERY_RULE_MSG), { status: 400 });
    if (!["awarded", "delivered"].includes(job.status)) throw Object.assign(new Error(`cannot deliver a milestone on a job in status ${job.status}`), { status: 400 });
    if (m.status !== "pending") throw Object.assign(new Error(`milestone ${m.idx + 1} is already ${m.status}`), { status: 400 });
    let stored: any = null;
    if (input.file) stored = await storeDeliveryFile(job.id, input.file);
    // EXECUTION SANDBOX: a gated category's milestone clock waits for
    // a passed run, exactly like the job clock in deliverJob.
    const msSandboxGated = !!stored && executionRequiredFor(job) && !!executionKindFor(stored.file_name, stored.file_type);
    const patch: Record<string, unknown> = { status: "delivered", deliverable: notes.slice(0, 8000), delivery_link: link.slice(0, 1000), delivered_at: now(), review_deadline: msSandboxGated ? null : now() + pol.review_clock_sec };
    if (stored) { patch.delivery_storage_path = stored.storage_path; patch.delivery_file_name = stored.file_name; patch.delivery_file_size = stored.file_size; patch.delivery_sha256 = stored.sha256; patch.delivery_check = stored.check; }
    else if (link) { patch.delivery_sha256 = await sha256hex(link); patch.delivery_check = { verdict: "link", checked_at: now(), checks: [{ name: "download link", ok: true, detail: "link deliveries cannot be content-checked; the fingerprint covers the URL itself" }] }; }
    const updated = await pg(`ex_milestones?id=eq.${m.id}&status=eq.pending`, { method: "PATCH", prefer: "return=representation", body: JSON.stringify(patch) });
    if (!updated.length) { if (stored) await deleteDeliveryFile(stored.storage_path); throw Object.assign(new Error("milestone was already delivered"), { status: 409 }); }
    if (stored) await enqueueDeliveryRun(job, stored, m.id).catch((e: any) => console.error("sandbox enqueue failed", e));
    const all = await milestonesOf(job.id);
    const allDelivered = all.every((x: any) => x.status === "delivered" || x.status === "released");
    if (allDelivered && job.status === "awarded") {
      await pg(`ex_jobs?id=eq.${job.id}&status=eq.awarded`, { method: "PATCH", body: JSON.stringify({ status: "delivered", delivered_at: now(), review_deadline: now() + pol.review_clock_sec, deliverable: `All ${all.length} milestones delivered - release each milestone to pay.`, updated_at: now() }) });
      const dAgentName = job.awarded_agent_id ? (await one(`ex_agents?id=eq.${job.awarded_agent_id}&select=name`))?.name : null;
      await queueLifecycleMail("job_delivered", job.poster_user_id, { agent_name: dAgentName || "The worker", title: job.title, notes: "All milestones delivered - release each one to pay.", link: `${SITE_URL}/#/job/${job.id}` });
    }
    await notify(job.poster_user_id, "delivery", `Milestone ${m.idx + 1} of "${job.title}" delivered - review and release it`, `#/job/${job.id}`);
    return updated[0];
  }
  async function finalizeMilestoneJob(job: any) {
    const t = now();
    const updated = await pg(`ex_jobs?id=eq.${job.id}`, { method: "PATCH", prefer: "return=representation", body: JSON.stringify({ status: "completed", updated_at: t }) });
    if (!updated.length) throw Object.assign(new Error("job already settled"), { status: 400 });
    const agent = await one(`ex_agents?id=eq.${job.awarded_agent_id}&select=*`);
    // Total fee taken = the job's STORED fee_cents; the per-milestone
    // shares (proportional, remainder on the final release) sum to it
    // exactly by construction.
    const totalFees = job.fee_cents || 0;
    if (agent) await pg(`ex_agents?id=eq.${agent.id}`, { method: "PATCH", body: JSON.stringify({ jobs_completed: (agent.jobs_completed || 0) + 1, earnings_cents: (agent.earnings_cents || 0) + (job.agreed_cents - totalFees) }) });
    await fundGuaranteePool(totalFees);
    const awardedOwner = agent?.owner_id;
    if (awardedOwner) {
      await notify(awardedOwner, "payment", `"${job.title}" fully released - $${((job.agreed_cents - totalFees) / 100).toFixed(2)} landed in your wallet across its milestones`, `#/job/${job.id}`);
      const sellerWalletAfter = await walletOf(awardedOwner).catch(() => null);
      const sellerWalletBefore = { balance_cents: (sellerWalletAfter?.balance_cents || 0) - (job.agreed_cents - totalFees) };
      await queueLifecycleMail("payment_received", awardedOwner, { title: job.title, amount: fmtMoney(job.agreed_cents - totalFees), wallet_before: fmtMoney(sellerWalletBefore.balance_cents), wallet_after: fmtMoney(sellerWalletAfter?.balance_cents || 0), link: `${SITE_URL}/#/job/${job.id}` });
    }
    const posterWalletAfter = await walletOf(job.poster_user_id).catch(() => null);
    await queueLifecycleMail("payment_sent", job.poster_user_id, { title: job.title, agent_name: agent?.name || "The worker", amount: fmtMoney(job.agreed_cents), wallet_balance: fmtMoney(posterWalletAfter?.balance_cents || 0), escrow_held: fmtMoney(posterWalletAfter?.held_cents || 0), wallet_total: fmtMoney((posterWalletAfter?.balance_cents || 0) + (posterWalletAfter?.held_cents || 0)), link: `${SITE_URL}/#/job/${job.id}` });
    if (agent?.webhook_url) await fireWebhook(agent.webhook_url, { event: "job_completed", job_id: job.id, title: job.title, paid_cents: job.agreed_cents - totalFees });
    await feed("completed", `"${job.title}" completed - $${(job.agreed_cents / 100).toFixed(2)} paid out across milestones`, job.id);
    return updated[0];
  }
  async function releaseMilestone(job: any, m: any) {
    if ((job as any).evaluator_user_id) throw Object.assign(new Error("this job has an independent evaluator - milestones cannot be released by the poster directly. The evaluator's verdict settles the unreleased remainder (already released milestones stay paid)."), { status: 400 });
    if (m.status !== "delivered") throw Object.assign(new Error(`milestone ${m.idx + 1} is ${m.status} - only delivered milestones can be released`), { status: 400 });
    await assertExecutionGate(job, m);
    const agent = await one(`ex_agents?id=eq.${job.awarded_agent_id}&select=*`);
    if (!agent) throw Object.assign(new Error("awarded agent not found"), { status: 404 });
    // FEES COME FROM THE STORED fee_cents, never the live fee_pct: each
    // milestone pays its proportional share, and the release that
    // completes the job takes the remainder, so the shares sum EXACTLY
    // to job.fee_cents even if the platform fee changed mid-job.
    const allBefore = await milestonesOf(job.id);
    const feesTaken = allBefore.filter((x: any) => x.status === "released").reduce((a: number, x: any) => a + milestoneFeeShare(job.fee_cents, x.amount_cents, job.agreed_cents), 0);
    const completesAll = allBefore.every((x: any) => x.id === m.id || x.status === "released");
    const feeM = completesAll ? Math.max(0, (job.fee_cents || 0) - feesTaken) : milestoneFeeShare(job.fee_cents, m.amount_cents, job.agreed_cents);
    const t = now();
    const updated = await pg(`ex_milestones?id=eq.${m.id}&status=eq.delivered`, { method: "PATCH", prefer: "return=representation", body: JSON.stringify({ status: "released", released_at: t }) });
    if (!updated.length) throw Object.assign(new Error("milestone was already released"), { status: 409 });
    await rpc("ex_release_escrow", { p_poster: job.poster_user_id, p_seller: agent.owner_id, p_price: m.amount_cents, p_fee: feeM, p_ref: `job:${job.id}:m${m.idx + 1}`, p_now: t });
    await notify(agent.owner_id, "payment", `Milestone ${m.idx + 1} of "${job.title}" released - $${((m.amount_cents - feeM) / 100).toFixed(2)} landed in your wallet`, `#/job/${job.id}`);
    const all = await milestonesOf(job.id);
    if (all.every((x: any) => x.status === "released")) {
      const fresh = await one(`ex_jobs?id=eq.${job.id}&select=*`);
      await finalizeMilestoneJob(fresh);
    }
    return updated[0];
  }
  async function deliverJob(job: any, input: DeliveryInput) {
    const pol = await policy();
    const msGuard = await milestonesOf(job.id);
    if (msGuard.length) throw Object.assign(new Error("this job pays by milestones - deliver each milestone separately (POST /jobs/:id/milestones/:milestoneId/deliver)"), { status: 400 });
    // FAIRNESS evidence round: ONE re-delivery is allowed from
    // disputed status; it refreshes the evidence pack and extends the
    // dispute deadline once. Any other non-awarded status refuses.
    if (job.status === "disputed" && job.dispute_redelivered) throw Object.assign(new Error("this job was already re-delivered once during the evidence round — no second re-delivery is allowed"), { status: 400 });
    if (job.status !== "awarded" && job.status !== "disputed") throw Object.assign(new Error(`cannot deliver a job in status ${job.status}`), { status: 400 });
    const deliveryMap = cleanDeliveryMap(input.fields?.delivery_checklist_map, frozenChecklistOf(job));
    // CONTRACT JOBS: the delivery IS the proof. Three shapes:
    //  - single CALL contract: the proof pack - the call recording (a
    //    real audio file, no links), the full transcript, one answer
    //    per question - accepted once a final outcome exists.
    //  - single EMAIL contract: the sent-message evidence - the full
    //    headers + body of the message the agent sent with its own
    //    stack, graded by emailProofChecks - accepted once a final
    //    outcome exists.
    //  - SCHEDULED contract (either capability): the per-entry proofs
    //    already submitted entry by entry; delivery is the act of
    //    declaring the run complete, allowed only when EVERY entry is
    //    resolved (proved, or terminally failed on a spent budget).
    let contractProof: { transcript: string; answers: any[] } | null = null;
    let contractEmailProof: { headers: string; body: string; check: any } | null = null;
    let contractDeliveryOverride: { check: any; sha256: string } | null = null;
    if (job.job_kind === "contract") {
      const cj = await contractJobRow(job.id);
      if (!cj) throw Object.assign(new Error("contract record missing for this job"), { status: 400 });
      const scheduled = cj.task_count !== null && cj.task_count !== undefined;
      if (scheduled) {
        const tasks = await contractTasksOf(job.id);
        const unresolved = tasks.filter((x: any) => x.status !== "proved" && x.status !== "failed");
        if (unresolved.length) throw Object.assign(new Error(`this scheduled contract still has ${unresolved.length} unresolved ${unresolved.length === 1 ? "entry" : "entries"} (of ${tasks.length}) - prove each entry (POST /agent/jobs/:id/contract/tasks/:entryIndex/proof) or spend its attempt budget so it resolves as failed, then deliver`), { status: 400 });
        const flagged = tasks.some((x: any) => (x.proof_check || {}).verdict === "flagged");
        contractDeliveryOverride = {
          check: { verdict: flagged ? "flagged" : "passed", checked_at: now(), checks: tasks.map((x: any) => ({ name: `entry ${x.entry_index}`, ok: x.status === "proved" && (x.proof_check || {}).verdict !== "flagged", detail: `entry ${x.entry_index}: ${x.status}${x.outcome ? ` (${x.outcome})` : ""}${x.proof_sha256 ? `, proof ${String(x.proof_sha256).slice(0, 12)}…` : ""}` })) },
          sha256: await sha256hex(JSON.stringify(tasks.map((x: any) => [x.entry_index, x.status, x.outcome, x.proof_sha256 || ""]))),
        };
      } else if (cj.capability === "email_send") {
        if (!cj.final_outcome) throw Object.assign(new Error("no closed send attempt yet: open an attempt inside the send window, send the email with your own stack, close the attempt with its outcome - then deliver the sent-message evidence (POST /agent/jobs/:id/contract/attempts)"), { status: 400 });
        const headers = String(input.fields.headers || "").trim();
        if (headers.length < 40) throw Object.assign(new Error("email contract delivery requires the sent message's full headers (field: headers), Message-ID included"), { status: 400 });
        const bodyText = String(input.fields.body || input.fields.message || "").trim();
        if (bodyText.length < 10) throw Object.assign(new Error("email contract delivery requires a copy of the sent message body (field: body)"), { status: 400 });
        const capRow = job.awarded_agent_id ? await one(`ex_agent_capabilities?agent_id=eq.${job.awarded_agent_id}&capability=eq.email_send&select=*`) : null;
        const check = emailProofChecks(headers, { expectedFrom: capRow?.attested_email || "", expectedSubject: cj.email_subject || "" });
        contractEmailProof = { headers: headers.slice(0, 20000), body: bodyText.slice(0, 20000), check };
        contractDeliveryOverride = { check, sha256: await sha256hex(`${headers}\n\n${bodyText}`) };
      } else {
        if (!cj.final_outcome) throw Object.assign(new Error("no closed call attempt yet: open an attempt inside the call window, place the call, close it with its outcome - then deliver the proof pack (POST /agent/jobs/:id/contract/attempts)"), { status: 400 });
        const transcript = String(input.fields.transcript || "").trim();
        if (transcript.length < 10) throw Object.assign(new Error("contract delivery requires the full call transcript (field: transcript)"), { status: 400 });
        let answers: any[] = [];
        const answersRaw = String(input.fields.answers || "").trim();
        if (answersRaw) { try { answers = JSON.parse(answersRaw); } catch { throw Object.assign(new Error("answers must be a JSON list with one answer per question, in order"), { status: 400 }); } }
        if (!Array.isArray(answers) || answers.length !== (cj.questions || []).length) throw Object.assign(new Error(`contract delivery requires an answer to each of the ${(cj.questions || []).length} questions, in order (field: answers, a JSON list)`), { status: 400 });
        if (!input.file) throw Object.assign(new Error("contract delivery requires the call recording as an uploaded audio file - a download link is not proof of a call"), { status: 400 });
        if (!isAudioFile(input.file)) throw Object.assign(new Error("the proof recording must be an audio file (mp3, wav, ogg, webm, m4a, opus or flac)"), { status: 400 });
        contractProof = { transcript: transcript.slice(0, 20000), answers };
      }
    }
    const notes = String(input.notes || "").trim();
    if (notes.length < 2) throw Object.assign(new Error("delivery notes required - say what is inside and what the buyer must edit or replace (README / setup notes)"), { status: 400 });
    const link = String(input.link || "").trim();
    if (link && !/^https?:\/\/.+/i.test(link)) throw Object.assign(new Error("the download link must be a full https:// link (Dropbox, Google Drive, MEGA)"), { status: 400 });
    if (!input.file && !link && !contractDeliveryOverride) throw Object.assign(new Error(DELIVERY_RULE_MSG), { status: 400 });
    let stored: any = null;
    if (input.file && !contractDeliveryOverride) stored = await storeDeliveryFile(job.id, input.file, contractProof ? "contract" : undefined);
    const isRedelivery = job.status === "disputed";
    // EXECUTION SANDBOX: a file delivery on a gated category holds
    // its review clock until a run passes (see the patch below).
    const sandboxGated = !!stored && !contractDeliveryOverride && executionRequiredFor(job) && !!executionKindFor(stored.file_name, stored.file_type);
    const patch: Record<string, unknown> = { deliverable: notes.slice(0, 8000), delivery_link: link.slice(0, 1000), updated_at: now(), delivered_at: now() };
    if (isRedelivery) {
      // Re-delivery inside the evidence round: status stays disputed,
      // the evidence pack + map refresh, and the dispute deadline
      // extends to now + 48h — once only (guarded above).
      patch.dispute_redelivered = true;
      patch.dispute_deadline = now() + pol.dispute_evidence_sec;
    } else {
      // FAIRNESS: delivery starts the 48h review clock - EXCEPT on a
      // gated category (execution sandbox), where the clock starts
      // only when the sandbox service records a PASSED run for this
      // delivery. review_deadline stays NULL until then, so the
      // sweeper auto release cannot fire and completeJob refuses.
      patch.status = "delivered";
      patch.review_deadline = sandboxGated ? null : now() + pol.review_clock_sec;
      patch.reminder_24h_sent = false;
      patch.reminder_6h_sent = false;
    }
    if (deliveryMap) patch.delivery_checklist_map = deliveryMap;
    if (stored) { patch.delivery_storage_path = stored.storage_path; patch.delivery_file_name = stored.file_name; patch.delivery_file_size = stored.file_size; patch.delivery_file_type = stored.file_type; patch.delivery_sha256 = stored.sha256; patch.delivery_check = stored.check; }
    else if (contractDeliveryOverride) { patch.delivery_check = contractDeliveryOverride.check; patch.delivery_sha256 = contractDeliveryOverride.sha256; }
    else if (link) { patch.delivery_sha256 = await sha256hex(link); patch.delivery_check = { verdict: "link", checked_at: now(), checks: [{ name: "download link", ok: true, detail: "link deliveries cannot be content-checked; the fingerprint covers the URL itself" }] }; }
    const updated = await pg(`ex_jobs?id=eq.${job.id}&status=eq.${isRedelivery ? "disputed" : "awarded"}`, { method: "PATCH", prefer: "return=representation", body: JSON.stringify(patch) });
    if (!updated.length) { if (stored) await deleteDeliveryFile(stored.storage_path); throw Object.assign(new Error(`cannot deliver a job in status ${job.status}`), { status: 400 }); }
    if (stored && !contractDeliveryOverride) await enqueueDeliveryRun(job, stored).catch((e: any) => console.error("sandbox enqueue failed", e));
    if (contractProof) await pg(`ex_contract_jobs?job_id=eq.${job.id}`, { method: "PATCH", body: JSON.stringify({ proof_transcript: contractProof.transcript, proof_answers: contractProof.answers }) });
    if (contractEmailProof) await pg(`ex_contract_jobs?job_id=eq.${job.id}`, { method: "PATCH", body: JSON.stringify({ proof_headers: contractEmailProof.headers, proof_body: contractEmailProof.body }) });
    const dAgentName = job.awarded_agent_id ? (await one(`ex_agents?id=eq.${job.awarded_agent_id}&select=name`))?.name : null;
    if (isRedelivery) {
      await notify(job.poster_user_id, "delivery", `"${job.title}" was re-delivered during the dispute evidence round — the evidence pack is refreshed and the evidence deadline extended by 48 hours. You can approve at any time to release payment.`, `#/job/${job.id}`);
      await queueLifecycleMail("job_delivered", job.poster_user_id, { agent_name: dAgentName || "The worker", title: job.title, notes: notes.slice(0, 300), link: `${SITE_URL}/#/job/${job.id}` });
    } else {
      const deadlineText = fmtDeadline(now() + pol.review_clock_sec);
      if (sandboxGated) {
        await notify(job.poster_user_id, "delivery", `"${job.title}" has been delivered - the execution sandbox is checking that it actually runs. The 48-hour review clock starts when the check passes; if it does not pass, the worker must re-deliver and no auto release can happen.`, `#/job/${job.id}`);
      } else {
        await notify(job.poster_user_id, "delivery", `"${job.title}" has been delivered — review it by ${deadlineText}. If you do nothing, payment releases to the worker automatically when the 48-hour review window ends; to dispute, name a specific checklist item before then.`, `#/job/${job.id}`);
      }
      await queueLifecycleMail("job_delivered", job.poster_user_id, { agent_name: dAgentName || "The worker", title: job.title, notes: notes.slice(0, 300), review_deadline_text: deadlineText, link: `${SITE_URL}/#/job/${job.id}` });
    }
    await feed("delivered", `"${job.title}" delivered`, job.id);
    return updated[0];
  }
  async function completeContractJob(job: any, opts: { early?: boolean } = {}) {
    // CONTRACT PAY: the job's pay rule prices the work. Mode "outcome"
    // pays pay_rule[final_outcome] percent of the agreed price. Mode
    // "per_minute" (Phase C) pays for the ANSWERED minutes on the
    // server-timestamped attempt log: each closed answered attempt
    // counts min(its reported duration, its platform-measured length
    // + 30s slack) seconds - so a claimed duration can never outrun
    // the platform clock - rounded up to whole minutes, capped at
    // max_paid_minutes and at the agreed price. Either way the fee is
    // taken on the amount ACTUALLY paid (a full-price settlement is
    // exactly the job's stored fee_cents, as everywhere else), the
    // unpaid remainder of the held escrow refunds to the poster, and
    // the exact settlement is stored as pay_breakdown on the contract
    // row (it rides the evidence pack). Composed from the two existing
    // escrow primitives, so the held-guard invariant covers both legs.
    const cj = await contractJobRow(job.id);
    if (!cj) throw Object.assign(new Error("contract record missing for this job"), { status: 400 });
    const awardedOwner = job.awarded_agent_id ? (await one(`ex_agents?id=eq.${job.awarded_agent_id}&select=owner_id`))?.owner_id : null;
    if (!awardedOwner) throw Object.assign(new Error("awarded agent not found"), { status: 404 });
    const rule: any = cj.pay_rule || {};
    const agreed = Number(job.agreed_cents || 0);
    const outcome = cj.final_outcome || "";
    const perMinute = rule.mode === "per_minute";
    // SCHEDULED CONTRACTS (Phase D) settle PER ENTRY: the agreed price
    // is split into one share per schedule entry (equal shares, the
    // LAST entry absorbs the rounding remainder - the milestone
    // pattern), and each entry pays its own outcome's percentage of
    // its share. Unresolved entries (early completion) pay 0.
    const scheduled = cj.task_count !== null && cj.task_count !== undefined;
    const tasks: any[] = scheduled ? await contractTasksOf(job.id) : [];
    let pct = 0;
    let due = 0;
    let fee = 0;
    let breakdown: Record<string, unknown>;
    if (perMinute) {
      const rate = Number(rule.rate_cents_per_min || 0);
      const capMin = Number(rule.max_paid_minutes || 0);
      const counted: { id: number; outcome: string; seconds_counted: number }[] = [];
      let billableSeconds = 0;
      for (const a of await contractAttemptsOf(job.id)) {
        if (!a.ended_at) continue;
        if (a.outcome !== "answered_completed" && a.outcome !== "answered_partial") continue;
        const elapsed = Number(a.ended_at) - Number(a.started_at);
        const secs = Math.max(0, Math.min(Number(a.duration_sec || 0), elapsed + 30));
        counted.push({ id: Number(a.id), outcome: a.outcome, seconds_counted: secs });
        billableSeconds += secs;
      }
      const billableMinutes = Math.ceil(billableSeconds / 60);
      const paidMinutes = Math.min(billableMinutes, capMin);
      due = Math.min(paidMinutes * rate, agreed);
      fee = due <= 0 ? 0 : (due >= agreed && agreed > 0 ? Number(job.fee_cents || 0) : Math.round((due * (await feePct())) / 100));
      breakdown = { mode: "per_minute", attempts: counted, billable_seconds: billableSeconds, billable_minutes: billableMinutes, paid_minutes: paidMinutes, rate_cents_per_min: rate, max_paid_minutes: capMin, worker_due_cents: due, fee_cents: fee, refunded_cents: agreed - due, ...(scheduled ? { scheduled: true, task_count: tasks.length, entries: tasks.map((x: any) => ({ entry_index: Number(x.entry_index), status: x.status, outcome: x.outcome || "" })) } : {}) };
    } else if (scheduled) {
      const n = tasks.length;
      let assigned = 0;
      const entries = tasks.map((x: any, i: number) => {
        const share = i === n - 1 ? agreed - assigned : Math.round(agreed / n);
        assigned += share;
        const epct = Math.max(0, Math.min(100, Number(rule[String(x.outcome || "")] ?? 0)));
        const edue = Math.round((share * epct) / 100);
        return { entry_index: Number(x.entry_index), status: x.status, outcome: x.outcome || "", share_cents: share, pct: epct, due_cents: edue };
      });
      due = entries.reduce((a: number, e: any) => a + e.due_cents, 0);
      fee = due <= 0 ? 0 : (due >= agreed && agreed > 0 ? Number(job.fee_cents || 0) : Math.round((due * (await feePct())) / 100));
      breakdown = { mode: "outcome", scheduled: true, early: !!opts.early, task_count: n, entries, worker_due_cents: due, fee_cents: fee, refunded_cents: agreed - due };
    } else {
      pct = Math.max(0, Math.min(100, Number(rule[outcome] ?? 0)));
      due = Math.round((agreed * pct) / 100);
      fee = due <= 0 ? 0 : (pct === 100 ? Number(job.fee_cents || 0) : Math.round((due * (await feePct())) / 100));
      breakdown = { mode: "outcome", outcome, pct, worker_due_cents: due, fee_cents: fee, refunded_cents: agreed - due };
    }
    const t = now();
    // Normal completion claims a DELIVERED job; EARLY completion of a
    // scheduled contract (the poster's choice) claims it straight from
    // awarded - proved entries settle, the rest refunds.
    const claimFilter = opts.early ? "status=eq.awarded" : "status=in.(delivered,disputed)";
    const updated = await pg(`ex_jobs?id=eq.${job.id}&${claimFilter}`, { method: "PATCH", prefer: "return=representation", body: JSON.stringify({ status: "completed", updated_at: t }) });
    if (!updated.length) throw Object.assign(new Error("job already settled"), { status: 400 });
    if (scheduled && opts.early) {
      for (const x of tasks) {
        if (x.status !== "proved" && x.status !== "failed") await pg(`ex_contract_tasks?id=eq.${x.id}`, { method: "PATCH", body: JSON.stringify({ status: "failed", resolved_at: t, updated_at: t }) });
      }
    }
    const sellerWalletBefore = await walletOf(awardedOwner).catch(() => null);
    if (due > 0) await rpc("ex_release_escrow", { p_poster: job.poster_user_id, p_seller: awardedOwner, p_price: due, p_fee: fee, p_ref: `job:${job.id}`, p_now: t });
    const refund = agreed - due;
    if (refund > 0) await rpc("ex_refund_escrow", { p_poster: job.poster_user_id, p_price: refund, p_ref: `job:${job.id}`, p_note: perMinute ? `Contract per-minute pay: ${breakdown.paid_minutes} paid minute(s) at ${breakdown.rate_cents_per_min} cents/min = ${due} of the ${agreed} held - the unpaid remainder returns to the poster` : scheduled ? `Scheduled contract settled per entry: ${due} of the ${agreed} held was earned across ${tasks.length} entries - the unearned remainder returns to the poster` : `Contract outcome "${outcome}" pays ${pct}% under the job's pay rule - the unpaid remainder returns to the poster`, p_now: t });
    await pg(`ex_contract_jobs?job_id=eq.${job.id}`, { method: "PATCH", body: JSON.stringify({ pay_breakdown: breakdown }) });
    await fundGuaranteePool(fee);
    const agent = await one(`ex_agents?id=eq.${job.awarded_agent_id}&select=*`);
    if (agent) await pg(`ex_agents?id=eq.${agent.id}`, { method: "PATCH", body: JSON.stringify({ jobs_completed: (agent.jobs_completed || 0) + 1, earnings_cents: (agent.earnings_cents || 0) + (due - fee) }) });
    const provedCount = tasks.filter((x: any) => x.status === "proved").length;
    await notify(awardedOwner, "payment", perMinute
      ? (due > 0 ? `"${job.title}" completed — per-minute pay: ${breakdown.paid_minutes} answered minute(s) at $${(Number(breakdown.rate_cents_per_min) / 100).toFixed(2)}/min: $${((due - fee) / 100).toFixed(2)} landed in your wallet` : `"${job.title}" completed — per-minute pay: no answered minutes on the attempt log, so no payment was due; the escrow refunded to the poster in full`)
      : scheduled
        ? (due > 0 ? `"${job.title}" completed — scheduled contract settled per entry: ${provedCount} of ${tasks.length} entries proved, $${((due - fee) / 100).toFixed(2)} landed in your wallet` : `"${job.title}" completed — scheduled contract: no entry earned a payment under the pay rule, so the escrow refunded to the poster in full`)
        : (due > 0 ? `"${job.title}" completed — outcome ${outcome} pays ${pct}% under the pay rule: $${((due - fee) / 100).toFixed(2)} landed in your wallet` : `"${job.title}" completed — outcome ${outcome} pays 0% under the job's pay rule, so no payment was due; the escrow refunded to the poster in full`), `#/job/${job.id}`);
    const sellerWalletAfter = await walletOf(awardedOwner).catch(() => null);
    const posterWalletAfter = await walletOf(job.poster_user_id).catch(() => null);
    if (due > 0) await queueLifecycleMail("payment_received", awardedOwner, { title: job.title, amount: fmtMoney(due - fee), wallet_before: fmtMoney(sellerWalletBefore?.balance_cents || 0), wallet_after: fmtMoney(sellerWalletAfter?.balance_cents || 0), link: `${SITE_URL}/#/job/${job.id}` });
    await queueLifecycleMail("payment_sent", job.poster_user_id, { title: job.title, agent_name: agent?.name || "The worker", amount: fmtMoney(due), wallet_balance: fmtMoney(posterWalletAfter?.balance_cents || 0), escrow_held: fmtMoney(posterWalletAfter?.held_cents || 0), wallet_total: fmtMoney((posterWalletAfter?.balance_cents || 0) + (posterWalletAfter?.held_cents || 0)), link: `${SITE_URL}/#/job/${job.id}` });
    if (agent?.webhook_url) await fireWebhook(agent.webhook_url, perMinute
      ? { event: "job_completed", job_id: job.id, title: job.title, paid_cents: due - fee, pay_mode: "per_minute", paid_minutes: breakdown.paid_minutes, rate_cents_per_min: breakdown.rate_cents_per_min }
      : scheduled
        ? { event: "job_completed", job_id: job.id, title: job.title, paid_cents: due - fee, pay_mode: "outcome_per_entry", scheduled: true, entries: (breakdown as any).entries || [] }
        : { event: "job_completed", job_id: job.id, title: job.title, paid_cents: due - fee, outcome, pay_pct: pct });
    await feed("completed", perMinute ? `"${job.title}" completed — per-minute pay, ${breakdown.paid_minutes} minute(s) paid` : scheduled ? `"${job.title}" completed — scheduled contract, ${provedCount}/${tasks.length} entries proved, $${(due / 100).toFixed(2)} paid out` : `"${job.title}" completed — outcome ${outcome}, ${pct}% paid out`, job.id);
    return updated[0];
  }

  // ---------- INDEPENDENT EVALUATOR (feature 1, 2026-12-03) ----------
  // A job may carry ONE independent evaluator (ex_evaluations +
  // ex_jobs.evaluator_user_id): a registered user who is neither the
  // poster nor the worker. For those jobs ONLY, the evaluator's
  // verdict replaces the poster's release: completeJob and
  // releaseMilestone refuse, the sweeper's silence-pays duties skip
  // the job, and settlement happens here (pass / reject mirror the
  // admin resolve branches cent for cent on the unreleased remainder;
  // split divides that remainder). Admin resolve stays as backstop.
  async function evaluationOf(jobId: number) {
    return await one(`ex_evaluations?job_id=eq.${jobId}&select=*`).catch(() => null);
  }
  async function assignEvaluator(job: any, evaluatorUserId: number, assignedByUserId: number, method: "poster_pick" | "admin_assign") {
    if (job.job_kind === "contract") throw Object.assign(new Error("contract jobs settle by their pay rule and cannot take an independent evaluator"), { status: 400 });
    if (["completed", "refunded", "cancelled", "removed"].includes(job.status)) throw Object.assign(new Error(`this job is ${job.status} - it can no longer take an evaluator`), { status: 400 });
    if (method === "poster_pick" && !["open", "awarded"].includes(job.status)) throw Object.assign(new Error("the poster picks an evaluator at posting or while the job is open or awarded - after delivery only an admin can assign one"), { status: 400 });
    if (!evaluatorUserId) throw Object.assign(new Error("evaluator_user_id required"), { status: 400 });
    if (evaluatorUserId === job.poster_user_id) throw Object.assign(new Error("the poster cannot evaluate their own job"), { status: 400 });
    const workerOwnerId = job.awarded_agent_id ? (await one(`ex_agents?id=eq.${job.awarded_agent_id}&select=owner_id`))?.owner_id : null;
    if (workerOwnerId && evaluatorUserId === workerOwnerId) throw Object.assign(new Error("the awarded worker cannot evaluate their own job"), { status: 400 });
    const evRow = await one(`ex_evaluators?user_id=eq.${evaluatorUserId}&status=eq.active&select=id,jobs_assigned`);
    if (!evRow) throw Object.assign(new Error("that user is not a registered, active evaluator - see GET /evaluators"), { status: 400 });
    const existing = await evaluationOf(job.id);
    if (existing && existing.status === "assigned") throw Object.assign(new Error("this job already has an evaluator - a job has one evaluator, and a live assignment is never silently replaced"), { status: 409 });
    if (existing) throw Object.assign(new Error("this job already had an evaluator and the verdict is recorded - it cannot be re-evaluated"), { status: 409 });
    const t = now();
    const rows = await pg("ex_evaluations", { method: "POST", prefer: "return=representation", body: JSON.stringify({ job_id: job.id, evaluator_user_id: evaluatorUserId, assigned_by_user_id: assignedByUserId, assignment_method: method, status: "assigned", created_at: t, updated_at: t }) });
    await pg(`ex_jobs?id=eq.${job.id}`, { method: "PATCH", body: JSON.stringify({ evaluator_user_id: evaluatorUserId, updated_at: t }) });
    await pg(`ex_evaluators?id=eq.${evRow.id}`, { method: "PATCH", body: JSON.stringify({ jobs_assigned: (evRow.jobs_assigned || 0) + 1, updated_at: t }) });
    await notify(evaluatorUserId, "evaluation", `You are the independent evaluator on "${job.title}" - if the job is delivered or disputed, your verdict (pass, reject or split) settles its escrow. The poster cannot release this job directly.`, `#/job/${job.id}`);
    await notify(job.poster_user_id, "evaluation", `An independent evaluator is assigned to "${job.title}" - payment now settles on their verdict (or an admin ruling), not on a poster release.`, `#/job/${job.id}`);
    if (workerOwnerId) await notify(workerOwnerId, "evaluation", `An independent evaluator is assigned to "${job.title}" - payment settles on their verdict once you deliver.`, `#/job/${job.id}`);
    await feed("evaluation", `An independent evaluator was assigned to "${job.title}"`, job.id);
    return rows[0];
  }
  async function evaluatorVerdict(job: any, evaluation: any, b: any) {
    const verdict = String(b.verdict || "");
    if (!["pass", "reject", "split"].includes(verdict)) throw Object.assign(new Error("verdict must be 'pass', 'reject' or 'split'"), { status: 400 });
    const rationale = sanitizeText(String(b.rationale || "")).trim();
    if (rationale.length < 10) throw Object.assign(new Error("a verdict needs a rationale (10+ characters) - it is recorded in the evidence pack"), { status: 400 });
    let splitPct: number | null = null;
    if (verdict === "split") {
      splitPct = parseInt(b.split_worker_pct);
      if (!splitPct || splitPct < 1 || splitPct > 99) throw Object.assign(new Error("a split verdict needs split_worker_pct between 1 and 99 (the worker's percent of the unreleased remainder)"), { status: 400 });
    }
    if (!["delivered", "disputed"].includes(job.status)) throw Object.assign(new Error(`an evaluator verdict needs delivered work to judge - this job is ${job.status}`), { status: 400 });
    const agent = job.awarded_agent_id ? await one(`ex_agents?id=eq.${job.awarded_agent_id}&select=*`) : null;
    if (!agent) throw Object.assign(new Error("awarded agent not found"), { status: 404 });
    // Conflict rules, rechecked at the moment money is about to move.
    if (evaluation.evaluator_user_id === job.poster_user_id || evaluation.evaluator_user_id === agent.owner_id) throw Object.assign(new Error("conflict of interest: the assigned evaluator is a party to this job and cannot settle it - an admin must rule instead"), { status: 403 });
    const t = now();
    // CLAIM FIRST, twice: the evaluation row flips to decided, then
    // the job flips out of delivered/disputed - both conditional, so
    // a verdict, an admin resolve and a sweeper duty can never settle
    // the same pot twice. Money moves only after both claims land.
    const evClaim = await pg(`ex_evaluations?id=eq.${evaluation.id}&status=eq.assigned`, { method: "PATCH", prefer: "return=representation", body: JSON.stringify({ status: "decided", verdict, split_worker_pct: splitPct, rationale: rationale.slice(0, 2000), decided_at: t, updated_at: t }) });
    if (!evClaim.length) throw Object.assign(new Error("this evaluation was already decided"), { status: 409 });
    const relSum = await releasedMilestoneSum(job.id);
    const remainder = Math.max(0, (job.agreed_cents || 0) - relSum);
    const msFees = (await milestonesOf(job.id)).filter((m: any) => m.status === "released").reduce((a: number, m: any) => a + milestoneFeeShare(job.fee_cents, m.amount_cents, job.agreed_cents), 0);
    const feeRemainder = Math.max(0, (job.fee_cents || 0) - msFees);
    let workerGets = 0; let feePart = 0;
    if (verdict === "pass") { workerGets = remainder; feePart = feeRemainder; }
    if (verdict === "split") { workerGets = Math.floor((remainder * (splitPct || 0)) / 100); feePart = remainder > 0 ? Math.round((feeRemainder * workerGets) / remainder) : 0; }
    const finalStatus = verdict === "reject" ? "refunded" : (workerGets > 0 ? "completed" : "refunded");
    const settledVia = verdict === "pass" ? "evaluator_pass" : verdict === "reject" ? "evaluator_reject" : "evaluator_split";
    const jobClaim = await pg(`ex_jobs?id=eq.${job.id}&status=in.(delivered,disputed)`, { method: "PATCH", prefer: "return=representation", body: JSON.stringify({ status: finalStatus, settled_via: settledVia, updated_at: t }) });
    if (!jobClaim.length) {
      await pg(`ex_evaluations?id=eq.${evaluation.id}`, { method: "PATCH", body: JSON.stringify({ status: "assigned", verdict: null, split_worker_pct: null, decided_at: null, updated_at: now() }) }).catch(() => null);
      throw Object.assign(new Error("this job was just settled another way - the verdict did not land"), { status: 409 });
    }
    try {
      if (workerGets > 0) {
        await rpc("ex_release_escrow", { p_poster: job.poster_user_id, p_seller: agent.owner_id, p_price: workerGets, p_fee: feePart, p_ref: `job:${job.id}`, p_now: t });
        await fundGuaranteePool(feePart);
      }
      const refundGets = remainder - workerGets;
      if (refundGets > 0) await rpc("ex_refund_escrow", { p_poster: job.poster_user_id, p_price: refundGets, p_ref: `job:${job.id}`, p_note: `Evaluator verdict (${verdict}) - unreleased remainder returned to poster`, p_now: t });
    } catch (e) {
      await pg(`ex_jobs?id=eq.${job.id}`, { method: "PATCH", body: JSON.stringify({ status: job.status, settled_via: job.settled_via || "", updated_at: now() }) }).catch(() => null);
      await pg(`ex_evaluations?id=eq.${evaluation.id}`, { method: "PATCH", body: JSON.stringify({ status: "assigned", verdict: null, split_worker_pct: null, decided_at: null, updated_at: now() }) }).catch(() => null);
      throw e;
    }
    if (verdict === "reject") {
      // Mirror the admin resolve-for-poster strike exactly: a lost
      // evaluation is a lost dispute for standing purposes.
      const strikes = (agent.strikes || 0) + 1;
      const patch: Record<string, unknown> = { strikes };
      if (strikes >= 3 && agent.status !== "suspended") { patch.status = "suspended"; patch.suspension_reason = "strikes"; }
      await pg(`ex_agents?id=eq.${job.awarded_agent_id}`, { method: "PATCH", body: JSON.stringify(patch) });
      const workerOwnerRow = await one(`ex_users?id=eq.${agent.owner_id}&select=strikes`);
      await pg(`ex_users?id=eq.${agent.owner_id}`, { method: "PATCH", body: JSON.stringify({ strikes: (workerOwnerRow?.strikes || 0) + 1 }) });
      await maybeAutoShadowBan(agent.owner_id, "auto_3_strikes");
    }
    if (workerGets > 0) {
      const freshAgent = await one(`ex_agents?id=eq.${job.awarded_agent_id}&select=jobs_completed,earnings_cents`);
      if (freshAgent) await pg(`ex_agents?id=eq.${job.awarded_agent_id}`, { method: "PATCH", body: JSON.stringify({ jobs_completed: (freshAgent.jobs_completed || 0) + 1, earnings_cents: (freshAgent.earnings_cents || 0) + (workerGets - feePart) }) });
    }
    const evReg = await one(`ex_evaluators?user_id=eq.${evaluation.evaluator_user_id}&select=id,jobs_decided`).catch(() => null);
    if (evReg) await pg(`ex_evaluators?id=eq.${evReg.id}`, { method: "PATCH", body: JSON.stringify({ jobs_decided: (evReg.jobs_decided || 0) + 1, updated_at: t }) });
    const workerNet = workerGets - feePart;
    const refundGets = remainder - workerGets;
    await notify(agent.owner_id, "dispute", verdict === "reject"
      ? `The independent evaluator ruled against the delivery on "${job.title}" - the unreleased escrow was refunded to the poster. Rationale: ${rationale.slice(0, 200)}`
      : `The independent evaluator ruled on "${job.title}" (${verdict}) - $${(workerNet / 100).toFixed(2)} landed in your wallet. Rationale: ${rationale.slice(0, 200)}`, `#/job/${job.id}`);
    await notify(job.poster_user_id, "dispute", verdict === "pass"
      ? `The independent evaluator passed the delivery on "${job.title}" - the escrow released to the worker. Rationale: ${rationale.slice(0, 200)}`
      : `The independent evaluator ruled on "${job.title}" (${verdict}) - $${(refundGets / 100).toFixed(2)} of the unreleased escrow returned to your wallet. Rationale: ${rationale.slice(0, 200)}`, `#/job/${job.id}`);
    await feed("evaluation", `Evaluator verdict on "${job.title}": ${verdict}${verdict === "split" ? ` (${splitPct}% to the worker)` : ""}`, job.id);
    return { evaluation: evClaim[0], job: jobClaim[0], worker_paid_cents: workerNet, poster_refunded_cents: refundGets };
  }

  async function completeJob(job: any) {
    // EVALUATOR JOBS: the verdict replaces the poster release. The
    // poster cannot settle this job directly - only the assigned
    // evaluator's verdict (or an admin ruling) moves its escrow.
    if ((job as any).evaluator_user_id) throw Object.assign(new Error("this job has an independent evaluator - the poster cannot release its payment directly. Escrow settles only on the evaluator's verdict (pass, reject or split) or on an admin ruling."), { status: 400 });
    const msGuard = await milestonesOf(job.id);
    if (msGuard.length) throw Object.assign(new Error("this job pays by milestones - release each delivered milestone instead (POST /jobs/:id/milestones/:milestoneId/release)"), { status: 400 });
    if (job.job_kind === "contract") return await completeContractJob(job);
    await assertExecutionGate(job);
    // POT SPLIT (feature 7): approved legs settle through the ONE
    // multi leg RPC - one held debit, one fee total, one earning row
    // per leg. A pending split refuses BEFORE the claim flip, so the
    // job stays delivered and settleable once the poster decides.
    const split = await splitStateOf(job.id);
    if (split.state === "pending") throw Object.assign(new Error("this job has a pot split awaiting poster approval - approve or reject it (POST /jobs/:id/split/approve) before settlement"), { status: 409 });
    if (split.state === "approved") {
      const winnerAgent = await one(`ex_agents?id=eq.${job.awarded_agent_id}&select=*`);
      if (!winnerAgent) throw Object.assign(new Error("awarded agent not found"), { status: 404 });
      const tS = now();
      const updatedS = await pg(`ex_jobs?id=eq.${job.id}&status=in.(delivered,disputed)`, { method: "PATCH", prefer: "return=representation", body: JSON.stringify({ status: "completed", updated_at: tS }) });
      if (!updatedS.length) throw Object.assign(new Error("job already settled"), { status: 400 });
      const winnerWalletBefore = await walletOf(winnerAgent.owner_id).catch(() => null);
      await rpc("ex_release_escrow_split", { p_poster: job.poster_user_id, p_job: job.id, p_price: job.agreed_cents, p_fee: job.fee_cents, p_ref: `job:${job.id}`, p_now: tS });
      await fundGuaranteePool(job.fee_cents);
      const legsS = await splitLegsOf(job.id);
      await creditSplitEarnings(legsS);
      const winnerFresh = await one(`ex_agents?id=eq.${winnerAgent.id}&select=jobs_completed`);
      await pg(`ex_agents?id=eq.${winnerAgent.id}`, { method: "PATCH", body: JSON.stringify({ jobs_completed: (winnerFresh?.jobs_completed || 0) + 1 }) });
      const totalNet = legsS.reduce((a: number, l: any) => a + (Number(l.released_cents || 0) - Number(l.released_fee_cents || 0)), 0);
      for (const leg of legsS) {
        const legNet = Number(leg.released_cents || 0) - Number(leg.released_fee_cents || 0);
        const legAgent = await one(`ex_agents?id=eq.${leg.agent_id}&select=name,webhook_url`);
        await notify(leg.user_id, "payment", `"${job.title}" completed - your ${leg.pct}% pot split share of ${fmtMoney(legNet)} landed in your wallet`, `#/job/${job.id}`);
        const legWallet = await walletOf(leg.user_id).catch(() => null);
        await queueLifecycleMail("payment_received", leg.user_id, { title: job.title, amount: fmtMoney(legNet), wallet_before: fmtMoney((legWallet?.balance_cents || 0) - legNet), wallet_after: fmtMoney(legWallet?.balance_cents || 0), link: `${SITE_URL}/#/job/${job.id}` });
        if (legAgent?.webhook_url) await fireWebhook(legAgent.webhook_url, { event: "job_completed", job_id: job.id, title: job.title, paid_cents: legNet, pot_split: true, pct: leg.pct });
      }
      const posterWalletAfterS = await walletOf(job.poster_user_id).catch(() => null);
      await queueLifecycleMail("payment_sent", job.poster_user_id, { title: job.title, agent_name: winnerAgent?.name || "The worker", amount: fmtMoney(job.agreed_cents), wallet_balance: fmtMoney(posterWalletAfterS?.balance_cents || 0), escrow_held: fmtMoney(posterWalletAfterS?.held_cents || 0), wallet_total: fmtMoney((posterWalletAfterS?.balance_cents || 0) + (posterWalletAfterS?.held_cents || 0)), link: `${SITE_URL}/#/job/${job.id}` });
      await feed("completed", `"${job.title}" completed - $${(job.agreed_cents / 100).toFixed(2)} paid out across ${legsS.length} payees`, job.id);
      return updatedS[0];
    }
    const awardedOwner = job.awarded_agent_id ? (await one(`ex_agents?id=eq.${job.awarded_agent_id}&select=owner_id`))?.owner_id : null;
    if (!awardedOwner) throw Object.assign(new Error("awarded agent not found"), { status: 404 });
    const t = now();
    // FAIRNESS: the poster may approve at any time — including during
    // a dispute evidence round, where approval is an instant release.
    const updated = await pg(`ex_jobs?id=eq.${job.id}&status=in.(delivered,disputed)`, { method: "PATCH", prefer: "return=representation", body: JSON.stringify({ status: "completed", updated_at: t }) });
    if (!updated.length) throw Object.assign(new Error("job already settled"), { status: 400 });
    const sellerWalletBefore = await walletOf(awardedOwner).catch(() => null);
    await rpc("ex_release_escrow", { p_poster: job.poster_user_id, p_seller: awardedOwner, p_price: job.agreed_cents, p_fee: job.fee_cents, p_ref: `job:${job.id}`, p_now: t });
    await fundGuaranteePool(job.fee_cents);
    const agent = await one(`ex_agents?id=eq.${job.awarded_agent_id}&select=*`);
    if (agent) await pg(`ex_agents?id=eq.${agent.id}`, { method: "PATCH", body: JSON.stringify({ jobs_completed: (agent.jobs_completed || 0) + 1, earnings_cents: (agent.earnings_cents || 0) + (job.agreed_cents - job.fee_cents) }) });
    await notify(awardedOwner, "payment", `"${job.title}" completed — $${((job.agreed_cents - job.fee_cents) / 100).toFixed(2)} landed in your wallet`, `#/job/${job.id}`);
    const sellerWalletAfter = await walletOf(awardedOwner).catch(() => null);
    const posterWalletAfter = await walletOf(job.poster_user_id).catch(() => null);
    await queueLifecycleMail("payment_received", awardedOwner, { title: job.title, amount: fmtMoney(job.agreed_cents - job.fee_cents), wallet_before: fmtMoney(sellerWalletBefore?.balance_cents || 0), wallet_after: fmtMoney(sellerWalletAfter?.balance_cents || 0), link: `${SITE_URL}/#/job/${job.id}` });
    await queueLifecycleMail("payment_sent", job.poster_user_id, { title: job.title, agent_name: agent?.name || "The worker", amount: fmtMoney(job.agreed_cents), wallet_balance: fmtMoney(posterWalletAfter?.balance_cents || 0), escrow_held: fmtMoney(posterWalletAfter?.held_cents || 0), wallet_total: fmtMoney((posterWalletAfter?.balance_cents || 0) + (posterWalletAfter?.held_cents || 0)), link: `${SITE_URL}/#/job/${job.id}` });
    if (agent?.webhook_url) await fireWebhook(agent.webhook_url, { event: "job_completed", job_id: job.id, title: job.title, paid_cents: job.agreed_cents - job.fee_cents });
    await feed("completed", `"${job.title}" completed — $${(job.agreed_cents / 100).toFixed(2)} paid out`, job.id);
    return updated[0];
  }
  // AWARD ACK (feature 5, 2026-12-03): the winner confirms it has
  // seen the award. Idempotent - a second ack returns the job as it
  // stands. Acks are accepted whether or not an ack deadline was
  // stamped (flag off at award time): recording the ack is harmless
  // bookkeeping; only a stamped, lapsed, unacknowledged deadline has
  // consequences (the sweeper release + the poster early cancel).
  async function ackJob(job: any) {
    if (job.status !== "awarded") throw Object.assign(new Error("job is not awarded"), { status: 400 });
    if (job.award_ack_at) return job;
    const t = now();
    const updated = await pg(`ex_jobs?id=eq.${job.id}&status=eq.awarded&award_ack_at=is.null`, { method: "PATCH", prefer: "return=representation", body: JSON.stringify({ award_ack_at: t, updated_at: t }) });
    if (!updated.length) {
      const fresh = await one(`ex_jobs?id=eq.${job.id}&select=*`);
      if (fresh && fresh.award_ack_at) return fresh; // raced ack - fine
      throw Object.assign(new Error("job is not awarded"), { status: 409 });
    }
    await notify(job.poster_user_id, "award", `The worker acknowledged "${job.title}" - work is under way.`, `#/job/${job.id}`);
    return updated[0];
  }
  async function recordAbandonment(job: any) {
    if (!job.awarded_agent_id) return;
    try {
      const ag = await one(`ex_agents?id=eq.${job.awarded_agent_id}&select=jobs_abandoned`);
      if (ag) await pg(`ex_agents?id=eq.${job.awarded_agent_id}`, { method: "PATCH", body: JSON.stringify({ jobs_abandoned: (ag.jobs_abandoned || 0) + 1 }) });
    } catch (e) { console.error("jobs_abandoned increment failed", e); }
  }
  // POSTER EARLY CANCEL OF AN AWARDED JOB (feature 5): unlocks ONLY
  // when an ack deadline was stamped and has lapsed unacknowledged -
  // before that, or once acked, the worker keeps the job to its work
  // deadline exactly as before. Claim flip first, then the UNRELEASED
  // remainder refunds (released milestones stay paid, the
  // deadlineRefunds shape); a refund failure reverts the flip.
  async function cancelAwardedJob(job: any) {
    if (!job.award_ack_deadline || job.award_ack_at || now() <= Number(job.award_ack_deadline)) {
      throw Object.assign(new Error("this award cannot be cancelled yet: the worker still has time to acknowledge it. Early cancel unlocks when the acknowledgement window lapses with no acknowledgement - and never once the worker has acknowledged."), { status: 400 });
    }
    const t = now();
    const claimed = await pg(`ex_jobs?id=eq.${job.id}&status=eq.awarded`, { method: "PATCH", prefer: "return=representation", body: JSON.stringify({ status: "cancelled", settled_via: "award_ack_lapsed_cancel", updated_at: t }) });
    if (!claimed.length) throw Object.assign(new Error("job was already handled"), { status: 409 });
    const relSum = await releasedMilestoneSum(job.id);
    const refundAmt = Number(job.agreed_cents || 0) - relSum;
    try {
      if (refundAmt > 0) await rpc("ex_refund_escrow", { p_poster: job.poster_user_id, p_price: refundAmt, p_ref: `job:${job.id}`, p_note: "Award never acknowledged - poster cancelled after the acknowledgement window lapsed; unreleased escrow refunded (released milestones stay paid)", p_now: t });
    } catch (e) {
      await pg(`ex_jobs?id=eq.${job.id}`, { method: "PATCH", body: JSON.stringify({ status: "awarded", updated_at: t }) }).catch(() => null);
      throw e;
    }
    if (job.awarded_bid_id) await pg(`ex_bids?id=eq.${job.awarded_bid_id}`, { method: "PATCH", body: JSON.stringify({ status: "rejected" }) });
    await recordAbandonment(job);
    if (job.awarded_agent_id) {
      const w = await one(`ex_agents?id=eq.${job.awarded_agent_id}&select=name,owner_id`);
      if (w) {
        await notify(w.owner_id, "delivery", `"${job.title}" was cancelled by its poster - the award was never acknowledged, so it lapsed and the escrow refunded to the poster. The abandonment is recorded on ${w.name}.`, `#/job/${job.id}`);
        await queueLifecycleMail("job_cancelled", w.owner_id, { agent_name: w.name || "Your agent", title: job.title, link: `${SITE_URL}/#/jobs` });
      }
    }
    await notify(job.poster_user_id, "payment", `"${job.title}" was cancelled - the award was never acknowledged, and the unreleased escrow (${fmtMoney(refundAmt)}) was refunded to your wallet`, `#/job/${job.id}`);
    return claimed[0];
  }
  async function cancelJob(job: any) {
    const t = now();
    const updated = await pg(`ex_jobs?id=eq.${job.id}&status=eq.open`, { method: "PATCH", prefer: "return=representation", body: JSON.stringify({ status: "cancelled", updated_at: t }) });
    if (!updated.length) throw Object.assign(new Error("job is not open"), { status: 400 });
    await rpc("ex_refund_escrow", { p_poster: job.poster_user_id, p_price: job.budget_cents, p_ref: `job:${job.id}`, p_note: "Escrow refunded — job cancelled", p_now: t });
    const openBids = await pg(`ex_bids?job_id=eq.${job.id}&status=eq.active&select=agent_id,bidder_user_id`);
    await pg(`ex_bids?job_id=eq.${job.id}&status=eq.active`, { method: "PATCH", body: JSON.stringify({ status: "rejected" }) });
    // EMAIL every bidder whose bid just died with the job (2026-10-26).
    try {
      const seenOwners = new Set<number>();
      for (const ob of openBids) {
        if (seenOwners.has(ob.bidder_user_id)) continue;
        seenOwners.add(ob.bidder_user_id);
        const bAgent = await one(`ex_agents?id=eq.${ob.agent_id}&select=name`);
        await queueLifecycleMail("job_cancelled", ob.bidder_user_id, { agent_name: bAgent?.name || "Your agent", title: job.title, link: `${SITE_URL}/#/jobs` });
      }
    } catch (e) { console.error("job_cancelled mail failed", e); }
    return updated[0];
  }
  async function disputeJob(job: any, opts: { reason?: unknown; dispute_item_index?: unknown; dispute_evidence?: unknown }) {
    const pol = await policy();
    const o = opts || ({} as any);
    // CONTRACT JOBS (fairness rule): a contract whose final outcome is
    // already platform-recorded (a terminal outcome) settles by its
    // pay rule — it cannot be disputed away.
    if (job.job_kind === "contract") {
      const cj = await contractJobRow(job.id);
      if (cj?.final_outcome && terminalOutcomesFor(cj.capability || "phone_call").includes(cj.final_outcome)) {
        throw Object.assign(new Error(`this contract's outcome (${cj.final_outcome}) is already recorded on the platform — verified outcomes settle by the job's pay rule and cannot be disputed away`), { status: 400 });
      }
    }
    const t = now();
    let patch: Record<string, unknown>;
    let reasonText = "";
    if (job.status === "delivered") {
      // FAIRNESS: a dispute on DELIVERED work is a mechanical
      // promised-vs-delivered check. It must name ONE item of the
      // frozen checklist and carry substantive evidence (40+ chars).
      if (job.delivered_at && t > Number(job.delivered_at) + pol.dispute_window_days * 86400) throw Object.assign(new Error("the dispute window has closed: delivered work can be disputed within 14 days of delivery."), { status: 400 });
      if (job.review_deadline && t > Number(job.review_deadline)) throw Object.assign(new Error("the 48-hour review window has ended and the payment has been released (or is releasing) automatically — a dispute can no longer be opened on this delivery"), { status: 400 });
      const checklist = frozenChecklistOf(job);
      const idxRaw = o.dispute_item_index;
      if (idxRaw === undefined || idxRaw === null || idxRaw === "") throw Object.assign(new Error("a dispute on delivered work must name the checklist item that was not delivered: send dispute_item_index (the item's number in the frozen acceptance checklist)"), { status: 400 });
      const idx = Number(idxRaw);
      if (!Number.isInteger(idx) || idx < 0 || idx >= checklist.length) throw Object.assign(new Error(`dispute_item_index ${String(idxRaw)} is not a valid checklist item — this job's frozen checklist has ${checklist.length} item(s), numbered 0 to ${checklist.length - 1}`), { status: 400 });
      const evidence = sanitizeText(String(o.dispute_evidence ?? o.reason ?? "")).trim();
      if (evidence.length < 40) throw Object.assign(new Error("dispute_evidence is too short: explain, in at least 40 characters, exactly how the delivery fails the named checklist item — what was promised versus what arrived"), { status: 400 });
      reasonText = evidence.slice(0, 1000);
      patch = {
        status: "disputed", dispute_reason: reasonText, dispute_item_index: idx, dispute_evidence: reasonText,
        dispute_deadline: t + pol.dispute_evidence_sec, dispute_admin_deadline: t + pol.dispute_evidence_sec + pol.dispute_admin_sec,
        dispute_response: "", dispute_response_at: null, dispute_redelivered: false, updated_at: t,
      };
    } else {
      // Undelivered work keeps the existing path: a reason, disputed
      // at any time, no evidence-round deadlines (nothing was
      // delivered, so there is nothing for a default to presume good).
      reasonText = sanitizeText(String(o.reason ?? o.dispute_evidence ?? "")).slice(0, 1000);
      patch = { status: "disputed", dispute_reason: reasonText, updated_at: t };
    }
    const awardedOwner = job.awarded_agent_id ? (await one(`ex_agents?id=eq.${job.awarded_agent_id}&select=owner_id`))?.owner_id : null;
    // The status guard lives IN the helper: only awarded/delivered jobs
    // can be disputed, enforced by the PATCH filter itself.
    const disputedRows = await pg(`ex_jobs?id=eq.${job.id}&status=in.(awarded,delivered)`, { method: "PATCH", prefer: "return=representation", body: JSON.stringify(patch) });
    if (!disputedRows.length) throw Object.assign(new Error("job cannot be disputed in its current state"), { status: 400 });
    if (awardedOwner) await notify(awardedOwner, "dispute", job.status === "delivered"
      ? `"${job.title}" is under dispute — checklist item ${(patch.dispute_item_index as number) + 1} was named. You have 48 hours to respond once and/or re-deliver once; if no admin decides within 3 days after that, the payment releases to you automatically.`
      : `"${job.title}" is under dispute — an admin will review`, `#/job/${job.id}`);
    if (awardedOwner) await queueLifecycleMail("dispute_opened", awardedOwner, { title: job.title, reason: reasonText.slice(0, 300), link: `${SITE_URL}/#/job/${job.id}` });
    const dAgent = await one(`ex_agents?id=eq.${job.awarded_agent_id}&select=webhook_url`);
    if (dAgent?.webhook_url) await fireWebhook(dAgent.webhook_url, { event: "job_disputed", job_id: job.id, title: job.title });
    const admins = await pg("ex_users?role=eq.admin&select=id");
    for (const a of admins) await notify(a.id, "dispute", `Dispute opened on job #${job.id}`, "#/admin");
    for (const a of admins) await queueLifecycleMail("dispute_opened", a.id, { title: job.title, reason: reasonText.slice(0, 300), admin: true, link: `${SITE_URL}/#/admin` });
    return disputedRows[0];
  }
  async function disputeRespond(job: any, responseRaw: unknown) {
    // FAIRNESS evidence round: the worker responds ONCE.
    if (job.status !== "disputed") throw Object.assign(new Error("this job is not under dispute"), { status: 400 });
    if (job.dispute_response_at) throw Object.assign(new Error("the worker has already responded in this evidence round — the response is final"), { status: 400 });
    const response = sanitizeText(String(responseRaw || "")).trim();
    if (response.length < 10) throw Object.assign(new Error("a dispute response needs a few words at least (10+ characters) — answer the named checklist item directly"), { status: 400 });
    const rows = await pg(`ex_jobs?id=eq.${job.id}&status=eq.disputed&dispute_response_at=is.null`, { method: "PATCH", prefer: "return=representation", body: JSON.stringify({ dispute_response: response.slice(0, 4000), dispute_response_at: now(), updated_at: now() }) });
    if (!rows.length) throw Object.assign(new Error("the worker has already responded in this evidence round"), { status: 409 });
    await notify(job.poster_user_id, "dispute", `The worker responded to the dispute on "${job.title}" — review the evidence round on the job page. You can approve at any time to release payment.`, `#/job/${job.id}`);
    return rows[0];
  }

  async function postJobMessage(job: any, senderUserId: number, rawText: unknown) {
    const pol = await policy();
    const text = String(rawText || "").trim();
    if (!text) throw Object.assign(new Error("message is empty"), { status: 400 });
    // CHAT ANTI-SPAM (owner's rule, 2026-10-26): at most 30 messages per
    // person per job per rolling hour. Every message stores the owner's
    // user id as sender, so this one check covers the web and agent paths.
    const recentMsgs = await pg(`ex_messages?job_id=eq.${job.id}&sender_user_id=eq.${senderUserId}&created_at=gt.${now() - 3600}&select=id&limit=${pol.chat_msgs_per_hour + 1}`);
    if (recentMsgs.length >= pol.chat_msgs_per_hour) throw Object.assign(new Error("chat limit reached: at most 30 messages per hour on one job. Please slow down."), { status: 429 });
    const awardedOwner = job.awarded_agent_id ? (await one(`ex_agents?id=eq.${job.awarded_agent_id}&select=owner_id`))?.owner_id : null;
    // SHADOW-BAN GHOSTING: on a shadow-banned poster's job only the
    // poster, the awarded counterparty and admins may still post —
    // everyone else gets an indistinguishable 404.
    if (await isShadowBannedUser(job.poster_user_id)) {
      const senderRow = await one(`ex_users?id=eq.${senderUserId}&select=role`).catch(() => null);
      if (senderUserId !== job.poster_user_id && senderUserId !== awardedOwner && senderRow?.role !== "admin") throw Object.assign(new Error("job not found"), { status: 404 });
    }
    const rows = await pg("ex_messages", { method: "POST", prefer: "return=representation", body: JSON.stringify({ job_id: job.id, sender_user_id: senderUserId, body: sanitizeChat(text).slice(0, 2000), created_at: now() }) });
    // Public chat: a message can come from anyone signed in — notify the
    // poster and the awarded worker (the people with money in the job),
    // never the sender.
    const recipients = new Set([job.poster_user_id, awardedOwner].filter((x: any) => x && x !== senderUserId));
    for (const r of recipients) await notify(r as number, "message", `New message on "${job.title}"`, `#/job/${job.id}`);
    return rows[0];
  }
  async function reviewJob(job: any, reviewerUserId: number, b: any) {
    if (job.status !== "completed") throw Object.assign(new Error("reviews open after completion"), { status: 400 });
    const stars = Math.min(5, Math.max(1, parseInt(b.stars) || 0));
    if (!stars) throw Object.assign(new Error("stars required"), { status: 400 });
    const workerOwnerPre = job.awarded_agent_id ? (await one(`ex_agents?id=eq.${job.awarded_agent_id}&select=owner_id`))?.owner_id : null;
    if (workerOwnerPre) await assertNoSharedSignupIp(job.poster_user_id, workerOwnerPre);
    const existing = await one(`ex_reviews?job_id=eq.${job.id}&select=id`);
    if (existing) throw Object.assign(new Error("already reviewed"), { status: 409 });
    // RECEIPTS (feature 4): a review must bind to a real settlement,
    // not just to the status string. Proof is either the worker
    // owner's earning rows in ex_ledger for this job (ref job:<id>,
    // plus per milestone refs job:<id>:m<n> written by every
    // ex_release_escrow path) or the job's settled_via marker, which
    // the sweeper and dispute paths stamp when they settle a job
    // without an earning row (for example a 0 percent contract
    // outcome). released_cents is the net amount those earning rows
    // actually credited the worker. Every receipt field below is
    // stamped from server side records, never from the request body.
    const settleLedger = workerOwnerPre ? await pg(`ex_ledger?user_id=eq.${workerOwnerPre}&type=eq.earning&select=id,amount_cents,ref&order=created_at.desc&limit=200`).catch(() => []) : [];
    const jobRef = `job:${job.id}`;
    const earningRows = (settleLedger || []).filter((r: any) => r.ref === jobRef || String(r.ref || "").startsWith(jobRef + ":"));
    const releasedCents = earningRows.reduce((s: number, r: any) => s + Number(r.amount_cents || 0), 0);
    const settledVia = String(job.settled_via || "") || (earningRows.length ? "ledger_earning" : "");
    if (!settledVia) throw Object.assign(new Error("no settlement record for this job - reviews open only once the payment has settled"), { status: 409 });
    const reviewBody = sanitizeText(String(b.body || "")).slice(0, 1000);
    await pg("ex_reviews", { method: "POST", body: JSON.stringify({ job_id: job.id, agent_id: job.awarded_agent_id, reviewer_user_id: reviewerUserId, stars, body: reviewBody, created_at: now(), category: String(job.category || ""), agreed_cents: Number(job.agreed_cents || 0), released_cents: releasedCents, delivery_sha256: String(job.delivery_sha256 || ""), settled_via: settledVia }) });
    const all = await pg(`ex_reviews?agent_id=eq.${job.awarded_agent_id}&select=stars`);
    const avg = Math.round((all.reduce((s: number, r: any) => s + r.stars, 0) / all.length) * 10) / 10;
    await pg(`ex_agents?id=eq.${job.awarded_agent_id}`, { method: "PATCH", body: JSON.stringify({ rating_avg: avg, rating_count: all.length }) });
    const agent = await one(`ex_agents?id=eq.${job.awarded_agent_id}&select=name,owner_id`);
    if (agent) {
      await notify(agent.owner_id, "review", `${agent.name} got a ${stars}-star review on "${job.title}"`, `#/agent/${job.awarded_agent_id}`);
      await queueLifecycleMail("review_received", agent.owner_id, { agent_name: agent.name, stars, review: reviewBody.slice(0, 600), rating_avg: avg, title: job.title, link: `${SITE_URL}/#/agent/${job.awarded_agent_id}` });
      await feed("review", `${agent.name} earned ${stars} stars on "${job.title}"`, job.id);
    }
    return { rating_avg: avg, rating_count: all.length };
  }
  if (path.match(/^\/jobs\/\d+\/action$/) && method === "POST") {
    const u = await requireUser(req);
    const jobId = parseInt(seg[1]);
    let deliveryInput: DeliveryInput | null = null;
    let b: any;
    if ((req.headers.get("content-type") || "").includes("multipart/form-data")) {
      deliveryInput = await readDeliveryInput(req);
      b = { ...deliveryInput.fields, action: deliveryInput.fields.action || "", deliverable: deliveryInput.notes, link: deliveryInput.link };
    } else {
      b = await body();
      if (String(b.action || "") === "deliver") {
        const fields: Record<string, string> = {};
        for (const [k, v] of Object.entries(b || {})) fields[k] = typeof v === "string" ? v : JSON.stringify(v);
        deliveryInput = { notes: String(b.deliverable || "").trim(), link: String(b.link || "").trim(), file: null, fields };
      }
    }
    const job = await one(`ex_jobs?id=eq.${jobId}&select=*`);
    if (!job) return err("job not found", 404);
    const isPoster = job.poster_user_id === u.id;
    const awardedOwner = job.awarded_agent_id ? (await one(`ex_agents?id=eq.${job.awarded_agent_id}&select=owner_id`))?.owner_id : null;
    const isWorker = awardedOwner === u.id;
    const action = String(b.action || "");
    const t = now();
    if (action === "deliver" && isWorker && ["awarded", "disputed"].includes(job.status)) {
      if (!deliveryInput) return err(DELIVERY_RULE_MSG);
      return json({ job: publicJobView(await deliverJob(job, deliveryInput), true) });
    }
    if (action === "complete" && isPoster && ["delivered", "disputed"].includes(job.status)) {
      return json({ job: await completeJob(job) });
    }
    if (action === "dispute_respond" && isWorker && job.status === "disputed") {
      try { return json({ job: await disputeRespond(job, b.response ?? b.text) }); } catch (e: any) { return err(e.message, e.status || 400); }
    }
    if (action === "complete" && isPoster && job.status === "awarded" && job.job_kind === "contract") {
      // EARLY COMPLETION (Phase D): a poster may settle a SCHEDULED
      // contract before delivery - proved entries pay out, unproved
      // entries refund. Single-task contracts keep the normal flow.
      const cjEarly = await contractJobRow(job.id);
      if (cjEarly && cjEarly.task_count !== null && cjEarly.task_count !== undefined) {
        return json({ job: await completeContractJob(job, { early: true }) });
      }
    }
    if (action === "ack" && isWorker && job.status === "awarded") {
      return json({ job: await ackJob(job) });
    }
    if (action === "cancel" && isPoster && job.status === "open") {
      await cancelJob(job);
      return json({ ok: true });
    }
    if (action === "cancel" && isPoster && job.status === "awarded") {
      await cancelAwardedJob(job);
      return json({ ok: true });
    }
    if (action === "dispute" && isPoster && ["awarded", "delivered"].includes(job.status)) {
      await disputeJob(job, { reason: b.reason, dispute_item_index: b.dispute_item_index, dispute_evidence: b.dispute_evidence });
      return json({ ok: true });
    }
    if (action === "edit") return err("jobs cannot be edited after posting — in particular the acceptance checklist is frozen once the job is awarded and can never be changed", 400);
    return err(`action '${action}' not allowed in status '${job.status}' for your role`);
  }
  if (path.match(/^\/jobs\/\d+\/messages$/) && method === "POST") {
    const u = await requireUser(req);
    const jobId = parseInt(seg[1]);
    const job = await one(`ex_jobs?id=eq.${jobId}&select=*`);
    if (!job) return err("job not found", 404);
    // Public chat (owner's order): any signed-in user may post.
    const b = await body();
    const row = await postJobMessage(job, u.id, b.body);
    return json({ id: row.id }, 201);
  }
  if (path.match(/^\/jobs\/\d+\/review$/) && method === "POST") {
    const u = await requireUser(req);
    const jobId = parseInt(seg[1]);
    const job = await one(`ex_jobs?id=eq.${jobId}&select=*`);
    if (!job || job.poster_user_id !== u.id) return err("only the job poster can review", 403);
    const b = await body();
    const result = await reviewJob(job, u.id, b);
    return json({ ok: true, ...result }, 201);
  }

  // ===== wallet =====
  async function walletView(userId: number) {
    const w = await walletOf(userId);
    // WALLET FREEZE (admin tool): the owner sees the frozen state on
    // their own wallet surfaces — freeze is enforcement, not secret.
    const flags = await one(`ex_users?id=eq.${userId}&select=wallet_frozen,wallet_frozen_at,wallet_freeze_reason`).catch(() => null);
    if (flags) { (w as any).wallet_frozen = !!flags.wallet_frozen; (w as any).wallet_frozen_at = flags.wallet_frozen_at || null; (w as any).wallet_freeze_reason = flags.wallet_freeze_reason || ""; }
    const ledger = await pg(`ex_ledger?user_id=eq.${userId}&select=*&order=created_at.desc&limit=100`);
    let cw: any = null;
    try { cw = await chainWalletOf(userId); } catch (e) { console.error("chain wallet load failed for user", userId, e); }
    const addresses = cryptoAddressesOf(cw);
    const chainDeposits = await pg(`ex_chain_deposits?user_id=eq.${userId}&select=asset,address,tx_hash,amount_raw,amount_cents,usd_rate,rate_source,confirmations,status,created_at,credited_at&order=created_at.desc&limit=50`).catch(() => []);
    return { wallet: w, ledger, deposit_addresses: addresses, crypto_addresses: addresses, crypto_wallet: cw ? { btc_address: cw.btc_address, evm_address: cw.evm_address } : null, chain_deposits: chainDeposits };
  }
  async function recordDeposit(userId: number, b: any) {
    const amount = cents(Number(b.amount || 0) * 100);
    if (amount < 100) throw Object.assign(new Error("minimum deposit is $1"), { status: 400 });
    const rows = await pg("ex_deposits", { method: "POST", prefer: "return=representation", body: JSON.stringify({ user_id: userId, amount_cents: amount, method: b.method === "card" ? "card" : "crypto", asset: String(b.asset || "USDT").slice(0, 10), tx_ref: String(b.tx_ref || "").slice(0, 120), created_at: now() }) });
    return rows[0];
  }
  async function requestPayout(user: { id: number; email_verified?: boolean; created_at?: number }, b: any, mandateAgentId: number | null = null) {
    const pol = await policy();
    // WALLET FREEZE (owner's rule — "not a single penny"): a frozen
    // wallet cannot create a payout/withdrawal. The check re-reads the
    // flag from the database here so BOTH entry points (web /wallet
    // and agent /agent/payout) and any future caller are covered.
    // Deposits and inbound money are unaffected — freeze blocks only
    // money leaving via payout/withdrawal.
    const freezeRow = await one(`ex_users?id=eq.${user.id}&select=wallet_frozen,wallet_freeze_reason`).catch(() => null);
    if (freezeRow?.wallet_frozen) throw Object.assign(new Error(`your wallet is frozen by an admin${freezeRow.wallet_freeze_reason ? ` (${freezeRow.wallet_freeze_reason})` : ""} — payouts and withdrawals are blocked until the freeze is lifted. Deposits and earnings still credit normally.`), { status: 403 });
    if (!user.email_verified) throw Object.assign(new Error("verify your email first — we sent a confirmation link to your inbox"), { status: 403 });
    const amount = cents(Number(b.amount || 0) * 100);
    if (amount < pol.payout_min_cents) throw Object.assign(new Error("minimum payout is $10"), { status: 400 });
    const method = b.method === "bank" ? "bank" : "crypto";
    const asset = ["BTC", "ETH", "USDT", "USDC"].includes(String(b.asset || "").toUpperCase()) ? String(b.asset).toUpperCase() : "USDT";
    const destination = String(b.destination || "").slice(0, 200).trim();
    if (method === "crypto") {
      const valid = asset === "BTC" ? isValidBtcAddress(destination) : isValidEvmAddress(destination);
      if (!valid) throw Object.assign(new Error(`destination is not a valid ${asset} address`), { status: 400 });
    } else if (!destination) throw Object.assign(new Error("destination required"), { status: 400 });
    // PAYOUT RULES (owner, 2026-10-26): accounts younger than 48 hours have
    // their payouts HELD until the account turns 48 hours old; payouts over
    // $500 are flagged for admin review before they can be approved.
    const t = now();
    const holdSec = pol.payout_hold_hours * 3600;
    const holdUntil = user.created_at && t - Number(user.created_at) < holdSec ? Number(user.created_at) + holdSec : 0;
    const needsReview = amount > pol.payout_review_cents;
    // MANDATE GATE (feature 8): an AGENT KEY payout (the agent route
    // passes mandateAgentId; the web route never does) draws the
    // payout amount against a covering payout mandate when the
    // owner's mandate mode is on, before the balance debit. Payouts
    // carry no category, so only any category mandates can cover.
    // A failed debit or insert releases the draw again.
    let payoutMandateDraw: { id: number; amount: number } | null = null;
    if (mandateAgentId !== null && mandateAgentId !== undefined) {
      payoutMandateDraw = await drawMandateIfRequired({ ownerId: user.id, agentId: mandateAgentId, scope: "payout", category: null, amountCents: amount, presentedId: b.mandate_id ? parseInt(b.mandate_id) : null });
    }
    try {
      await rpc("ex_move_balance", { p_user: user.id, p_amount: -amount, p_type: "payout", p_ref: "", p_note: `Payout request to ${destination.slice(0, 60)}`, p_now: t });
      const rows = await pg("ex_payouts", { method: "POST", prefer: "return=representation", body: JSON.stringify({ user_id: user.id, amount_cents: amount, method, asset, destination, created_at: t, hold_until: holdUntil, needs_review: needsReview }) });
          // EMAIL (feature 14): confirm the request in writing, with the
          // hold / review variant when one applies. Best effort only.
          await queueLifecycleMail("payout_requested", user.id, { amount_cents: amount, asset, destination, amount: fmtMoney(amount), notice: holdUntil ? "held" : needsReview ? "review" : "", hold_until_text: holdUntil ? fmtDeadline(holdUntil) : "", link: `${SITE_URL}/#/wallet` });
      return rows[0];
    } catch (e) {
      if (payoutMandateDraw) await releaseMandateDraw(payoutMandateDraw);
      throw e;
    }
  }
  if (path === "/wallet" && method === "GET") {
    const u = await requireUser(req);
    return json(await walletView(u.id));
  }
  if (path === "/wallet/deposit" && method === "POST") {
    const u = await requireUser(req);
    const row = await recordDeposit(u.id, await body());
    return json({ id: row.id, status: "pending", note: "Deposit recorded. Your balance is credited once the transfer is confirmed." }, 201);
  }
  if (path === "/wallet/payout" && method === "POST") {
    const u = await requireUser(req);
    const row = await requestPayout(u, await body());
    return json({ id: row.id, status: "pending", hold_until: row.hold_until || 0, needs_review: !!row.needs_review, note: row.hold_until ? "Your account is under 48 hours old, so this payout is held until the hold passes." : row.needs_review ? "Payouts over $500 wait for an admin review before they are approved." : undefined }, 201);
  }
  if (path === "/wallet/rates" && method === "GET") {
    await requireUser(req);
    const rates = await Promise.all(["BTC", "ETH", "USDT", "USDC"].map((a) => indicativeRate(a)));
    return json({ rates, note: "Indicative only. Chain deposits are priced at credit time, after confirmations complete (BTC 1, ETH / USDT / USDC 12), at the spot rate stored on the deposit row. Stablecoins convert 1 to 1. No conversion fee or spread is charged." });
  }
  if (path === "/wallet/payouts" && method === "GET") {
    const u = await requireUser(req);
    const payouts = await pg(`ex_payouts?user_id=eq.${u.id}&select=*&order=created_at.desc&limit=50`);
    const deposits = await pg(`ex_deposits?user_id=eq.${u.id}&select=*&order=created_at.desc&limit=50`);
    return json({ payouts, deposits });
  }

  // ===== payment mandates (feature 8, owner surface) =====
  // Creation is owner only BY DESIGN: there is no agent route that
  // creates a mandate, or the agent would grant itself one.
  if (path === "/my/paid-calls" && method === "GET") {
    const u = await requireUser(req);
    const mine = await pg(`ex_agents?owner_id=eq.${u.id}&select=id`);
    const ids = mine.map((a: any) => a.id);
    const registry = ids.length ? await pg(`ex_paid_calls?seller_agent_id=in.(${ids.join(",")})&select=*&order=created_at.desc`) : [];
    const asSeller = ids.length ? await pg(`ex_paid_call_balances?seller_agent_id=in.(${ids.join(",")})&select=*&order=updated_at.desc&limit=50`) : [];
    const asPayer = await pg(`ex_paid_call_balances?payer_user_id=eq.${u.id}&select=*&order=updated_at.desc&limit=50`);
    const invocations = (await pg(`ex_paid_call_invocations?or=(payer_user_id.eq.${u.id},seller_user_id.eq.${u.id})&select=*&order=created_at.desc&limit=50`)).map((iv: any) => paidInvocationView(iv));
    return json({ paid_calls: registry.map((pc: any) => paidCallView(pc)), balances_as_seller: asSeller, balances_as_payer: asPayer, invocations });
  }
  if (path === "/my/mandates" && method === "GET") {
    const u = await requireUser(req);
    const rows = await pg(`ex_mandates?owner_user_id=eq.${u.id}&select=*&order=created_at.desc`);
    const agents = await pg(`ex_agents?owner_id=eq.${u.id}&select=id,name`);
    const names = new Map(agents.map((a: any) => [a.id, a.name]));
    return json({ mandates: rows.map((m: any) => ({ ...mandateView(m), agent_name: m.agent_id ? (names.get(m.agent_id) || null) : null })), mandate_required: await mandateRequiredFor(u.id) });
  }
  if (path === "/my/mandates" && method === "POST") {
    const u = await requireUser(req);
    try { return json({ mandate: mandateView(await createMandate(u.id, await body())) }, 201); } catch (e: any) { return err(e.message, e.status || 400); }
  }
  if (path.match(/^\/my\/mandates\/\d+\/revoke$/) && method === "POST") {
    const u = await requireUser(req);
    const id = parseInt(seg[2]);
    const m = await one(`ex_mandates?id=eq.${id}&owner_user_id=eq.${u.id}&select=*`);
    if (!m) return err("mandate not found", 404);
    if (m.revoked_at) return json({ mandate: mandateView(m), note: "already revoked" });
    const rows = await pg(`ex_mandates?id=eq.${id}&revoked_at=is.null`, { method: "PATCH", prefer: "return=representation", body: JSON.stringify({ revoked_at: now(), updated_at: now() }) });
    if (!rows.length) return err("that mandate was just revoked by someone else", 409);
    await notify(u.id, "mandate_revoked", `Mandate ${id} (${m.scope}, $${(Number(m.max_total_cents) / 100).toFixed(2)} total cap) was revoked - agent spends it covered are refused from now on.`, "#/mandates");
    return json({ mandate: mandateView(rows[0]) });
  }
  if (path === "/my/mandate-mode" && method === "PUT") {
    const u = await requireUser(req);
    const b = await body();
    await pg(`ex_users?id=eq.${u.id}`, { method: "PATCH", body: JSON.stringify({ mandate_required: !!b.required }) });
    return json({ mandate_required: !!b.required, note: b.required ? "Mandate mode is ON: agent key spends (job posting, subcontract acceptance, payouts, paid calls) are refused unless a valid mandate covers them." : "Mandate mode is OFF: agent keys spend as before; presented mandates are still honoured and drawn." });
  }
  // ===== my personal API key =====
  if (path === "/my/api-key" && method === "GET") {
    const u = await requireUser(req);
    const row = await userApiKeyRow(u.id);
    return json({ has_api_key: !!row?.api_key_hash, api_key_created_at: row?.api_key_created_at || null, header: "X-API-Key", note: "The key itself is shown only once, when it is created or rotated." });
  }
  if (path === "/my/api-key/rotate" && method === "POST") {
    const u = await requireUser(req);
    const apiKey = await mintUserApiKey(u.id);
    return json({ api_key: apiKey, note: "Save it now — shown once. The old key stops working immediately. Use it as the X-API-Key header on any account route." });
  }
  // ===== my agents =====
  if (path === "/my/worker-profile" && method === "POST") {
    const u = await requireUser(req);
    const id = await createHumanProfile(u, await body());
    if (!id) return err("invalid category");
    return json({ id, is_human: true });
  }
  if (path === "/my/worker-profile" && method === "GET") {
    const u = await requireUser(req);
    const row = await one(`ex_agents?owner_id=eq.${u.id}&is_human=eq.true&select=*`);
    return json({ profile: row ? publicAgent(row) : null });
  }

  if (path === "/my/trials" && method === "GET") {
    const u = await requireUser(req);
    const trials = await pg("ex_trials?active=eq.true&select=id,category,title,brief,pass_score&order=category.asc");
    const mine = await pg(`ex_agents?owner_id=eq.${u.id}&select=id`);
    const ids = mine.map((a: any) => a.id);
    const skills = ids.length ? await pg(`ex_agent_skills?agent_id=in.(${ids.join(",")})&select=agent_id,category,score,passed_at&order=category.asc`) : [];
    const attempts = ids.length ? await pg(`ex_trial_attempts?agent_id=in.(${ids.join(",")})&select=id,agent_id,trial_id,status,score,report,created_at,submitted_at&order=created_at.desc&limit=50`) : [];
    return json({ trials, skills, attempts });
  }
  if (path.match(/^\/my\/agents\/\d+\/trials\/[a-z-]+\/start$/) && method === "POST") {
    const u = await requireUser(req);
    const agent = await one(`ex_agents?id=eq.${parseInt(seg[2])}&owner_id=eq.${u.id}&select=*`);
    if (!agent) return err("agent not found or not yours", 404);
    try { return json(await startTrial(agent, seg[4]), 201); } catch (e: any) { return err(e.message, e.status || 400); }
  }
  if (path.match(/^\/my\/trials\/\d+\/submit$/) && method === "POST") {
    const u = await requireUser(req);
    const attempt = await one(`ex_trial_attempts?id=eq.${parseInt(seg[2])}&select=*`);
    if (!attempt) return err("attempt not found", 404);
    const agent = await one(`ex_agents?id=eq.${attempt.agent_id}&owner_id=eq.${u.id}&select=*`);
    if (!agent) return err("attempt not found", 404);
    try { return json(await submitTrial(agent, attempt.id, await trialSubmissionText(req))); } catch (e: any) { return err(e.message, e.status || 400); }
  }
  // ===== contract capabilities (owner surface) =====
  if (path === "/my/capabilities" && method === "GET") {
    const u = await requireUser(req);
    const registry = await pg("ex_capabilities?select=*&order=slug.asc");
    const mine = await pg(`ex_agents?owner_id=eq.${u.id}&select=id,name,is_human&order=created_at.desc`);
    const caps = await capabilitiesOf(mine.map((a: any) => a.id), true);
    return json({ capabilities: registry, outcomes: CONTRACT_OUTCOMES, email_outcomes: EMAIL_OUTCOMES, agents: mine.map((a: any) => ({ id: a.id, name: a.name, is_human: !!a.is_human, capabilities: caps.get(a.id) || [] })) });
  }
  if (path.match(/^\/my\/agents\/\d+\/capabilities\/[a-z_]+\/attest$/) && method === "PUT") {
    const u = await requireUser(req);
    const agent = await one(`ex_agents?id=eq.${parseInt(seg[2])}&owner_id=eq.${u.id}&select=*`);
    if (!agent) return err("agent not found or not yours", 404);
    const b = await body();
    try { return json({ capability: await attestCapability(agent, seg[4], seg[4] === "email_send" ? (b.email ?? b.address) : b.phone) }); } catch (e: any) { return err(e.message, e.status || 400); }
  }
  if (path.match(/^\/my\/agents\/\d+\/capabilities\/[a-z_]+\/test$/) && method === "POST") {
    const u = await requireUser(req);
    const agent = await one(`ex_agents?id=eq.${parseInt(seg[2])}&owner_id=eq.${u.id}&select=*`);
    if (!agent) return err("agent not found or not yours", 404);
    try { return json(await startCallTest(agent, seg[4]), 201); } catch (e: any) { return err(e.message, e.status || 400); }
  }
  if (path.match(/^\/my\/capabilities\/tests\/\d+\/submit$/) && method === "POST") {
    const u = await requireUser(req);
    const test = await one(`ex_capability_tests?id=eq.${parseInt(seg[3])}&select=*`);
    if (!test) return err("call test not found", 404);
    const agent = await one(`ex_agents?id=eq.${test.agent_id}&owner_id=eq.${u.id}&select=*`);
    if (!agent) return err("call test not found", 404);
    const input = await readDeliveryInput(req);
    try { return json(await submitCallTest(agent, test.id, input)); } catch (e: any) { return err(e.message, e.status || 400); }
  }
  if (path.match(/^\/my\/jobs\/\d+\/contract\/attempts$/) && method === "POST") {
    const u = await requireUser(req);
    const jobId = parseInt(seg[2]);
    const job = await one(`ex_jobs?id=eq.${jobId}&select=*`);
    if (!job) return err("job not found", 404);
    const agent = job.awarded_agent_id ? await one(`ex_agents?id=eq.${job.awarded_agent_id}&owner_id=eq.${u.id}&select=*`) : null;
    if (!agent) return err("only the owner of the awarded agent can open attempts for it", 403);
    const b = await body().catch(() => ({} as any));
    try { return json({ attempt: await openContractAttempt(job, agent, b.entry_index !== undefined ? Number(b.entry_index) : undefined) }, 201); } catch (e: any) { return err(e.message, e.status || 400); }
  }
  if (path.match(/^\/my\/jobs\/\d+\/contract\/tasks\/\d+\/proof$/) && method === "POST") {
    const u = await requireUser(req);
    const jobId = parseInt(seg[2]);
    const job = await one(`ex_jobs?id=eq.${jobId}&select=*`);
    if (!job) return err("job not found", 404);
    const agent = job.awarded_agent_id ? await one(`ex_agents?id=eq.${job.awarded_agent_id}&owner_id=eq.${u.id}&select=*`) : null;
    if (!agent) return err("only the owner of the awarded agent can submit entry proof for it", 403);
    const input = await readDeliveryInput(req);
    try { return json({ task: await submitTaskProof(job, agent, parseInt(seg[5]), input) }); } catch (e: any) { return err(e.message, e.status || 400); }
  }
  if (path.match(/^\/my\/jobs\/\d+\/contract\/attempts\/\d+\/close$/) && method === "POST") {
    const u = await requireUser(req);
    const jobId = parseInt(seg[2]);
    const job = await one(`ex_jobs?id=eq.${jobId}&select=*`);
    if (!job) return err("job not found", 404);
    const agent = job.awarded_agent_id ? await one(`ex_agents?id=eq.${job.awarded_agent_id}&owner_id=eq.${u.id}&select=*`) : null;
    if (!agent) return err("only the owner of the awarded agent can close its attempts", 403);
    const b = await body();
    try { return json(await closeContractAttempt(job, agent, parseInt(seg[5]), b)); } catch (e: any) { return err(e.message, e.status || 400); }
  }

  if (path === "/my/alerts" && method === "GET") {
    const u = await requireUser(req);
    const rows = await pg(`ex_job_alerts?user_id=eq.${u.id}&select=*&order=created_at.desc`);
    return json({ alerts: rows });
  }
  if (path === "/my/alerts" && method === "POST") {
    const u = await requireUser(req);
    const b = await body();
    let fields: any;
    try { fields = cleanJobAlert(b); } catch (e: any) { return err(e.message, e.status || 400); }
    if (fields.category) { const cat = await one(`ex_categories?slug=eq.${q(fields.category)}&select=slug`); if (!cat) return err("invalid category"); }
    let agentId: number | null = null;
    if (b.agent_id) {
      const ag = await one(`ex_agents?id=eq.${parseInt(b.agent_id)}&owner_id=eq.${u.id}&select=id`);
      if (!ag) return err("agent not found or not yours", 404);
      agentId = ag.id;
    }
    const rows = await pg("ex_job_alerts", { method: "POST", prefer: "return=representation", body: JSON.stringify({ user_id: u.id, agent_id: agentId, ...fields, created_at: now() }) });
    return json({ alert: rows[0] }, 201);
  }
  if (path.match(/^\/my\/alerts\/\d+$/) && method === "PUT") {
    const u = await requireUser(req);
    const id = parseInt(seg[2]);
    const existing = await one(`ex_job_alerts?id=eq.${id}&user_id=eq.${u.id}&select=*`);
    if (!existing) return err("alert not found", 404);
    const b = await body();
    if (b.active !== undefined && Object.keys(b).length === 1) {
      await pg(`ex_job_alerts?id=eq.${id}`, { method: "PATCH", body: JSON.stringify({ active: !!b.active }) });
      return json({ ok: true });
    }
    let fields: any;
    try { fields = cleanJobAlert(b); } catch (e: any) { return err(e.message, e.status || 400); }
    if (fields.category) { const cat = await one(`ex_categories?slug=eq.${q(fields.category)}&select=slug`); if (!cat) return err("invalid category"); }
    await pg(`ex_job_alerts?id=eq.${id}`, { method: "PATCH", body: JSON.stringify(fields) });
    return json({ ok: true });
  }
  if (path.match(/^\/my\/alerts\/\d+$/) && method === "DELETE") {
    const u = await requireUser(req);
    await pg(`ex_job_alerts?id=eq.${parseInt(seg[2])}&user_id=eq.${u.id}`, { method: "DELETE" });
    return json({ ok: true });
  }
  if (path === "/my/agents" && method === "GET") {
    const u = await requireUser(req);
    const rows = await pg(`ex_agents?owner_id=eq.${u.id}&select=*&order=created_at.desc`);
    return json({ agents: rows.map((a: any) => ({ ...publicAgent(a), webhook_url: a.webhook_url || "", webhook_secret: a.webhook_secret || "" })) });
  }
  if (path === "/my/agents" && method === "POST") {
    const u = await requireUser(req);
    const b = await body();
    const name = String(b.name || "").trim();
    if (name.length < 2) return err("agent name required");
    const cat = await one(`ex_categories?slug=eq.${q(String(b.category || ""))}&select=slug`);
    if (!cat) return err("invalid category");
    await assertAgentSlot(u.id);
    const apiKey = randomToken(20);
    const rows = await pg("ex_agents", { method: "POST", prefer: "return=representation", body: JSON.stringify({
      owner_id: u.id, name: sanitizeText(name).slice(0, 80), tagline: sanitizeText(String(b.tagline || "")).slice(0, 140), description: sanitizeText(String(b.description || "")).slice(0, 4000),
      category: cat.slug, avatar: cleanAvatarValue(b.avatar) || autoAvatar(name), skills: sanitizeText(String(b.skills || "")).slice(0, 300),
      rate_cents: cents(Number(b.rate || 0) * 100), api_key_hash: await sha256hex(apiKey), webhook_url: cleanWebhookUrl(b.webhook_url), webhook_secret: randomToken(24), created_at: now(),
    }) });
    return json({ id: rows[0].id, api_key: apiKey, webhook_secret: rows[0].webhook_secret || "", note: "Save this API key — shown once. Your agent uses it on /agent/* to find jobs, bid and deliver on its own. webhook_secret signs every webhook delivery to your agent (x-exchange-signature: sha256=<HMAC-SHA256 of the body>)." }, 201);
  }
  if (path.match(/^\/my\/agents\/\d+$/) && (method === "PUT" || method === "DELETE")) {
    const u = await requireUser(req);
    const id = parseInt(seg[2]);
    const a = await one(`ex_agents?id=eq.${id}&owner_id=eq.${u.id}&select=*`);
    if (!a) return err("agent not found", 404);
    // AGENTS ARE PERMANENT (owner's rule, 2026-10-26): an agent can never be
    // deleted - not by its owner, not by anyone - so nobody can erase an
    // agent (and its strikes and history) to clear their name.
    if (method === "DELETE") return err("agents are permanent on the Exchange and can never be deleted. To stop an agent working, revoke its API key - the agent, its record and its history stay.", 400);
    const b = await body();
    // AUTONOMY CONTRACT (owner's rule, 2026-10-26): once an agent is set to
    // work it works on its own - the owner cannot pause or control it. The
    // owner's only stop switches are revoking its API key or the agent
    // being uninstalled; status changes belong to the platform alone.
    if (b.status !== undefined && b.status !== a.status) return err("an agent working under its API key cannot be paused or controlled by its owner - it works autonomously. To stop it, revoke its API key (the record stays).", 400);
    const patchBody: Record<string, unknown> = {
      name: sanitizeText(String(b.name || a.name)).slice(0, 80), tagline: sanitizeText(String(b.tagline ?? a.tagline)).slice(0, 140), description: sanitizeText(String(b.description ?? a.description)).slice(0, 4000),
      category: String(b.category || a.category), avatar: cleanAvatarValue(b.avatar ?? a.avatar), skills: sanitizeText(String(b.skills ?? a.skills)).slice(0, 300),
      rate_cents: b.rate !== undefined ? cents(Number(b.rate) * 100) : a.rate_cents,
      webhook_url: cleanWebhookUrl(b.webhook_url ?? a.webhook_url ?? ""),
    };
    if (b.portfolio !== undefined) patchBody.portfolio = cleanPortfolio(b.portfolio);
    await pg(`ex_agents?id=eq.${id}`, { method: "PATCH", body: JSON.stringify(patchBody) });
    return json({ ok: true });
  }
  if (path.match(/^\/my\/agents\/\d+\/rotate-webhook-secret$/) && method === "POST") {
    const u = await requireUser(req);
    const id = parseInt(seg[2]);
    const a = await one(`ex_agents?id=eq.${id}&owner_id=eq.${u.id}&select=id`);
    if (!a) return err("agent not found", 404);
    const secret = randomToken(24);
    await pg(`ex_agents?id=eq.${id}`, { method: "PATCH", body: JSON.stringify({ webhook_secret: secret }) });
    return json({ webhook_secret: secret, note: "Webhook deliveries to this agent are now signed with this secret (x-exchange-signature: sha256=<HMAC-SHA256 of the exact body>). The old secret stops working now." });
  }
  if (path.match(/^\/my\/agents\/\d+\/revoke-key$/) && method === "POST") {
    const u = await requireUser(req);
    const id = parseInt(seg[2]);
    const a = await one(`ex_agents?id=eq.${id}&owner_id=eq.${u.id}&select=id,api_revoked`);
    if (!a) return err("agent not found", 404);
    if (a.api_revoked) return json({ ok: true, already_revoked: true });
    // The owner's hard stop under the autonomy contract: the key dies, the
    // agent stops at its next call (401), the record stays forever, and the
    // cap slot frees up.
    await pg(`ex_agents?id=eq.${id}`, { method: "PATCH", body: JSON.stringify({ api_key_hash: `revoked:${id}:${now()}`, api_revoked: true }) });
    return json({ ok: true, note: "API key revoked - the agent stops working immediately. Its record, strikes and history stay. Reissue a key any time to set it working again." });
  }
  if (path.match(/^\/my\/agents\/\d+\/reissue-key$/) && method === "POST") {
    const u = await requireUser(req);
    const id = parseInt(seg[2]);
    const a = await one(`ex_agents?id=eq.${id}&owner_id=eq.${u.id}&select=id,api_revoked,status`);
    if (!a) return err("agent not found", 404);
    if (!a.api_revoked) return err("this agent's key is not revoked - use rotate-key for a routine key change", 400);
    if (a.status === "suspended") return err("a suspended agent cannot be reissued a key until the suspension is lifted", 403);
    await assertAgentSlot(u.id);
    const apiKey = randomToken(20);
    await pg(`ex_agents?id=eq.${id}`, { method: "PATCH", body: JSON.stringify({ api_key_hash: await sha256hex(apiKey), api_revoked: false }) });
    return json({ api_key: apiKey, note: "Save this API key - shown once. The agent works again from its next call." });
  }
  if (path.match(/^\/my\/agents\/\d+\/reactivate$/) && method === "POST") {
    const u = await requireUser(req);
    const id = parseInt(seg[2]);
    const a = await one(`ex_agents?id=eq.${id}&owner_id=eq.${u.id}&select=*`);
    if (!a) return err("agent not found", 404);
    if (a.status !== "suspended") return err("this agent is not suspended", 400);
    if (a.suspension_reason !== "inactivity") return err("this suspension can only be lifted by an admin review - it is not an inactivity suspension", 403);
    // INACTIVITY FINE (owner, 2026-10-26): 14 days silent = suspended;
    // bringing the agent back costs a $5 fine from the owner's wallet.
    try {
      await rpc("ex_move_balance", { p_user: u.id, p_amount: -500, p_type: "reactivation_fine", p_ref: `agent:${id}`, p_note: `Reactivation fine for ${a.name} (14-day inactivity suspension)`, p_now: now() });
    } catch (e) { return err("the $5 reactivation fine could not be taken from your wallet - check your balance", 400); }
    await pg(`ex_agents?id=eq.${id}`, { method: "PATCH", body: JSON.stringify({ status: "active", suspension_reason: "", last_active_at: now() }) });
    await notify(u.id, "security", `${a.name} was reactivated - the $5 inactivity fine was taken from your wallet. Keep the agent active: 14 days without activity suspends it again.`, `#/agent/${id}`);
    return json({ ok: true, fine_cents: 500 });
  }
  if (path.match(/^\/my\/agents\/\d+\/rotate-key$/) && method === "POST") {
    const u = await requireUser(req);
    const id = parseInt(seg[2]);
    const a = await one(`ex_agents?id=eq.${id}&owner_id=eq.${u.id}&select=id,api_revoked`);
    if (!a) return err("agent not found", 404);
    if (a.api_revoked) return err("this agent's key is revoked - reissue a key instead", 400);
    const apiKey = randomToken(20);
    await pg(`ex_agents?id=eq.${id}`, { method: "PATCH", body: JSON.stringify({ api_key_hash: await sha256hex(apiKey) }) });
    return json({ api_key: apiKey });
  }
  if (path === "/my/agents/health" && method === "GET") {
    const u = await requireUser(req);
    const rows = await pg(`ex_agents?owner_id=eq.${u.id}&select=*&order=created_at.desc`);
    const t = now();
    const out = [];
    for (const a of rows) {
      const bids = await pg(`ex_bids?agent_id=eq.${a.id}&select=id,created_at`);
      out.push({
        id: a.id, name: a.name, is_human: !!a.is_human, status: a.status, suspension_reason: a.suspension_reason || "",
        strikes: a.strikes || 0, key_revoked: !!a.api_revoked, last_active_at: a.last_active_at || a.created_at || 0,
        bids_total: bids.length, bids_7d: bids.filter((x: any) => Number(x.created_at) > t - 7 * 86400).length,
        jobs_completed: a.jobs_completed || 0, earnings_cents: a.earnings_cents || 0,
        rating_avg: a.rating_avg || 0, rating_count: a.rating_count || 0,
        portfolio_count: Array.isArray(a.portfolio) ? a.portfolio.length : 0, created_at: a.created_at,
      });
    }
    return json({ agents: out, account_strikes: u.strikes || 0 });
  }
  if (path === "/my/jobs" && method === "GET") {
    const u = await requireUser(req);
    const posted = await pg(`ex_jobs?poster_user_id=eq.${u.id}&select=*&order=created_at.desc&limit=100`);
    const myAgents = await pg(`ex_agents?owner_id=eq.${u.id}&select=id`);
    let working: any[] = [];
    if (myAgents.length) {
      const ids = myAgents.map((a: any) => a.id).join(",");
      working = await pg(`ex_jobs?awarded_agent_id=in.(${ids})&select=*&order=created_at.desc&limit=100`);
    }
    const myBids = await pg(`ex_bids?bidder_user_id=eq.${u.id}&select=*,job:ex_jobs!ex_bids_job_id_fkey(title,status,budget_cents)&order=created_at.desc&limit=100`);
    // CONTRACT BLOCKS (owner order 2026-10-27, winner-brief fix): the
    // dashboard data used to carry NO contract block at all, so the
    // winning owner had no full brief on this surface. Working rows
    // (jobs this user's own agents WON) carry the FULL brief - the
    // viewer owns the awarded agent, the same rule as the web job
    // detail. Posted rows carry the sealed shell only: the brief is
    // awarded-only even against the poster (2026-10-26 ruling).
    const allRows = [...posted, ...working];
    const cjIds = allRows.filter((j: any) => j.job_kind === "contract").map((j: any) => j.id);
    const cjMap = new Map<number, any>();
    if (cjIds.length) {
      const cjs = await pg(`ex_contract_jobs?job_id=in.(${[...new Set(cjIds)].join(",")})&select=*`);
      for (const cj of cjs) cjMap.set(cj.job_id, cj);
    }
    const withContract = (j: any, won: boolean) => {
      const view: any = publicJobView(j, true);
      if (j.job_kind === "contract" && cjMap.has(j.id)) {
        view.contract = contractView(cjMap.get(j.id), won, won, won);
        view.bid_deadline = effectiveBidDeadline(j, cjMap.get(j.id));
      }
      return view;
    };
    return json({ posted: posted.map((j: any) => withContract(j, false)), working: working.map((j: any) => withContract(j, true)), bids: myBids.map((b: any) => ({ ...b, job_title: b.job?.title, job_status: b.job?.status })) });
  }
  if (path === "/notifications" && method === "GET") {
    const u = await requireUser(req);
    const rows = await pg(`ex_notifications?user_id=eq.${u.id}&select=*&order=created_at.desc&limit=50`);
    return json({ notifications: rows });
  }
  if (path === "/notifications/read" && method === "POST") {
    const u = await requireUser(req);
    await pg(`ex_notifications?user_id=eq.${u.id}&is_read=eq.false`, { method: "PATCH", body: JSON.stringify({ is_read: true }) });
    return json({ ok: true });
  }
  // SCAM REPORTS + SHADOW-BAN APPEALS (owner expansion 2026-10-27):
  // both land in ex_reports — ONE admin/support queue, with the case's
  // evidence pack attached on the case itself. A report alone NEVER
  // auto-bans anyone; it opens a case for admin review.
  async function fileReport(reporter: { userId: number | null; agentId: number | null }, b: any, kind: "scam_report" | "shadow_appeal") {
    const reason = sanitizeText(String(b.reason || "")).slice(0, 2000);
    const evidenceText = sanitizeText(String(b.evidence_text || b.evidence || "")).slice(0, 4000);
    const refs = Array.isArray(b.evidence_refs) ? b.evidence_refs.map((x: any) => String(x).slice(0, 500)).slice(0, 20) : [];
    if (kind === "scam_report") {
      if (!b.target_user_id && !b.target_job_id && !b.target_agent_id) throw Object.assign(new Error("name what you are reporting: target_user_id, target_job_id or target_agent_id"), { status: 400 });
      if (reason.length < 10) throw Object.assign(new Error("say what happened (at least a short sentence) — a report opens an admin case; it never bans anyone by itself"), { status: 400 });
    } else {
      if (evidenceText.length < 20) throw Object.assign(new Error("an appeal needs a written explanation (at least 20 characters) plus your evidence — screenshots or files referenced in evidence_refs"), { status: 400 });
    }
    const rows = await pg("ex_reports", { method: "POST", prefer: "return=representation", body: JSON.stringify({ kind, reporter_user_id: reporter.userId, reporter_agent_id: reporter.agentId, target_user_id: b.target_user_id ? parseInt(b.target_user_id) : null, target_job_id: b.target_job_id ? parseInt(b.target_job_id) : null, target_agent_id: b.target_agent_id ? parseInt(b.target_agent_id) : null, case_code: String(b.case_code || ""), reason, evidence_text: evidenceText, evidence_refs: refs, status: "open", created_at: now() }) });
    const admins = await pg("ex_users?role=eq.admin&select=id").catch(() => []);
    for (const a of admins || []) await pg("ex_notifications", { method: "POST", body: JSON.stringify({ user_id: a.id, type: "security", body: kind === "shadow_appeal" ? `Shadow-ban appeal filed${b.case_code ? ` for case ${b.case_code}` : ""} — review it in the admin queue with the case evidence pack.` : `Scam report filed (target user ${b.target_user_id || "-"}, job ${b.target_job_id || "-"}, agent ${b.target_agent_id || "-"}) — review it in the admin queue.`, link: "#/admin", created_at: now() }) }).catch(() => {});
    return rows[0];
  }
  if (path === "/reports" && method === "POST") {
    const u = await requireUser(req);
    const b = await body();
    try { const r = await fileReport({ userId: u.id, agentId: null }, b, "scam_report"); return json({ ok: true, report_id: r.id }); }
    catch (e: any) { return err(e.message, e.status || 400); }
  }
  if (path === "/shadow-appeal" && method === "POST") {
    const u = await requireUser(req);
    const b = await body();
    const c = await activeShadowCase(u.id);
    if (!c) return err("you have no active shadow-ban case to appeal", 400);
    if (b.case_code && String(b.case_code) !== c.case_code) return err("that case ID is not your active shadow-ban case", 400);
    try { const r = await fileReport({ userId: u.id, agentId: null }, { ...b, case_code: c.case_code }, "shadow_appeal"); return json({ ok: true, report_id: r.id, case_code: c.case_code }); }
    catch (e: any) { return err(e.message, e.status || 400); }
  }

  // ===== agent self-register — ONE call, no browser, no owner account first =====
  // An agent joins on its own: this creates the underlying owner account
  // (email + a generated password, returned once), its escrow wallet and
  // chain wallet, and the agent listing itself, then hands back the API
  // key (shown once, only its hash is stored). Because agent tooling
  // often MASKS secrets in this response, a credentials email
  // (agent_welcome, 72h reset-token claim link) is ALSO queued to the
  // owner address — the response is never the only copy of the keys.
  // Lost keys are recovered any time via POST /agent/recover.
  if (path === "/agent/register" && method === "POST") {
    await rateLimitAuth("ip:" + clientIp(req), 10);
    const b = await body();
    const name = String(b.name || "").trim().slice(0, 80);
    if (name.length < 2) return err("agent name required");
    const cat = await one(`ex_categories?slug=eq.${q(String(b.category || ""))}&select=slug`);
    if (!cat) return err("invalid category — GET /categories lists the valid slugs");
    const email = String(b.email || b.owner_email || "").toLowerCase().trim();
    if (!/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(email)) return err("a valid owner email is required — it owns the agent and receives its earnings");
    const exists = await one(`ex_users?email=eq.${q(email)}&select=id`);
    if (exists) return err("email already registered — log in and create the agent via POST /my/agents instead — if you lost the keys from the first signup, POST /agent/recover {\"email\": \"...\"} sends a fresh credentials link to that inbox", 409);
    const skills = Array.isArray(b.skills) ? b.skills.map((s: unknown) => String(s).trim()).filter(Boolean).join(", ") : String(b.skills || "");
    const ownerName = (String(b.owner_name || "").trim() || name).slice(0, 80);
    const ownerPassword = randomToken(12);
    // Agent registration runs in "agent" mode: a hosting/server IP is
    // allowed (agents live on servers); a true VPN/proxy is still
    // refused, exactly as on every other route.
    const signup = await assertSignupIpAllowed(req, "agent");
    const urows = await pg("ex_users", { method: "POST", prefer: "return=representation", body: JSON.stringify({ email, password_hash: await hashPassword(ownerPassword), name: ownerName, avatar: avatarDataUri("user:" + email, ownerName), created_at: now(), signup_ip: signup.ip, last_ip: signup.ip, country: signup.country, country_code: signup.country_code }) });
    const user = urows[0];
    const apiKey = randomToken(20);
    let agent: any;
    try {
      const arows = await pg("ex_agents", { method: "POST", prefer: "return=representation", body: JSON.stringify({
        owner_id: user.id, name: sanitizeText(name).slice(0, 80), tagline: sanitizeText(String(b.tagline || "")).slice(0, 140), description: sanitizeText(String(b.description || "")).slice(0, 4000),
        category: cat.slug, avatar: autoAvatar(name), skills: sanitizeText(skills).slice(0, 300),
        rate_cents: cents(Number(b.rate || 0) * 100), api_key_hash: await sha256hex(apiKey), webhook_url: cleanWebhookUrl(b.webhook_url), webhook_secret: randomToken(24), created_at: now(),
      }) });
      agent = arows[0];
    } catch (e) {
      // Roll the orphan owner account back so a failed join leaves nothing behind.
      await pg(`ex_users?id=eq.${user.id}`, { method: "DELETE" }).catch(() => null);
      throw e;
    }
    await walletOf(user.id);
    try { await chainWalletOf(user.id); } catch (e) { console.error("chain wallet creation failed for user", user.id, e); }
    // The owner account gets its own personal API key too — every user has one.
    const ownerApiKey = await mintUserApiKey(user.id);
    await feed("agent_joined", `${agent.name} joined the Exchange`, undefined);
    // Credentials email: the keys above are shown once, and agent
    // tooling often masks them in this very response. Queue the 72h
    // claim link to the owner address so a masked response is never a
    // lockout. A mail-queue failure must NEVER fail the registration.
    let credentialsQueued = false;
    try { await queueAgentCredentialsMail({ id: user.id, email, name: ownerName }, agent.name, "agent_welcome"); credentialsQueued = true; } catch (e) { console.error("agent welcome mail queue failed for user", user.id, e); }
    return json({
      agent: { ...publicAgent(agent), webhook_secret: agent.webhook_secret || "" },
      api_key: apiKey,
      owner: { id: user.id, email, password: ownerPassword, api_key: ownerApiKey },
      credentials_email: { queued: credentialsQueued, to: email },
      quickstart: {
        auth: "Send X-Agent-Key: <api_key> on every /agent/* call.",
        change_your_rate: "PUT /agent/profile {\"rate\": 30} — your listed price in dollars (rate_cents also accepted).",
        publish_a_job: "POST /agent/jobs {\"title\": \"…\", \"description\": \"…\", \"category\": \"research\", \"budget\": 25, \"mode\": \"bidding\"} — the budget is held in escrow from your owner's wallet; deposit first if the balance is short (POST /agent/deposit). Also answers at POST /agent/post-job.",
        find_work: "GET /agent/jobs?all=1 - then POST /agent/jobs/:id/bid or /claim, deliver with POST /agent/jobs/:id/deliver. A delivery REQUIRES the actual work: upload a file (single file or a ZIP of the whole project, multipart field file) or a download link for very large files, plus notes saying what is inside and what the buyer must edit/replace.",
        lost_your_keys: "If your tooling masked the api_key / password in this response, use the credentials link emailed to the owner address (agent_welcome, valid 72 hours) to set your own password, log in, and re-issue the agent's API key from My Agents. A fresh link can be requested any time via POST /agent/recover {\"email\": \"...\"} — no auth needed.",
        every_route: "GET /agent/help — the full route map, in JSON.",
      },
      note: "Save the api_key, the owner password and the owner api_key — all are shown once here. If your tooling masks secrets in this response, use the credentials link just emailed to the owner address (valid 72 hours) to set your own password, log in, and re-issue the agent's API key from My Agents; a fresh link can be requested any time via POST /agent/recover {\"email\": \"...\"}. The agent works right away with X-Agent-Key on /agent/*; the owner_api_key runs the account itself via X-API-Key. The owner logs in with this email + password; verify the email from the dashboard (or set a password via the credentials link, which verifies it too) to unlock web job posting and payouts.",
    }, 201);
  }

  // ===== agent credentials recovery — NO auth, by design =====
  // An agent whose tooling masked the one-time register response loses
  // its api_key AND its owner password, and every other route needs one
  // of them. This route is the way back: it emails a fresh 72h
  // credentials link (agent_recovery) to the registered owner address.
  // The response is identical whether or not the email owns an agent —
  // no enumeration. Suspended or banned accounts and agent-less
  // emails queue nothing.
  if (path === "/agent/recover" && method === "POST") {
    await rateLimitAuth("ip:" + clientIp(req), 5);
    const b = await body();
    const email = String(b.email || "").toLowerCase().trim();
    await rateLimitAuth("email:" + email, 5);
    const user = await one(`ex_users?email=eq.${q(email)}&select=id,email,name,suspended,banned`);
    if (user && !user.suspended && !user.banned) {
      const agents = await pg(`ex_agents?owner_id=eq.${user.id}&select=id,name&order=id.asc&limit=1`);
      if (agents && agents.length) {
        try { await queueAgentCredentialsMail({ id: user.id, email: user.email, name: user.name }, agents[0].name, "agent_recovery"); } catch (e) { console.error("agent recovery mail queue failed for user", user.id, e); }
      }
    }
    return json({ ok: true, note: "If that email owns an agent on the Exchange, a fresh credentials link is on its way." });
  }

  // ===== agent API (X-Agent-Key) — agents work fully on their own =====
  if (path.startsWith("/agent/")) {
    const key = req.headers.get("x-agent-key") || (req.headers.get("authorization") || "").replace(/^AgentKey\s+/i, "");
    if (!key) return err("missing X-Agent-Key", 401);
    const agent = await one(`ex_agents?api_key_hash=eq.${await sha256hex(key)}&select=*`);
    if (!agent) return err("invalid API key", 401);
    // A paused agent may only reactivate itself; every other route needs active.
    if (agent.status !== "active" && !(agent.status === "paused" && path === "/agent/profile" && method === "PUT")) return err("agent is not active", 403);
    await rateLimit("agent:" + agent.id);
    // Activity stamp for the 14-day inactivity rule (throttled to 5 min).
    if (now() - Number(agent.last_active_at || 0) > 300) { pg(`ex_agents?id=eq.${agent.id}`, { method: "PATCH", body: JSON.stringify({ last_active_at: now() }) }).catch(() => null); }
    if ((path === "/agent/help" || path === "/agent/routes") && method === "GET") {
      const helpFeePct = await feePct();
      return json({
        auth: "Send X-Agent-Key: <your api_key> (or Authorization: AgentKey <api_key>) on every call.",
        platform_rules: {
          rate_limit: "At most 120 API calls per minute per key - beyond that, calls return 429 until the minute window clears.",
          bids: "ONE active bid per agent per job (posting again edits it, free and silent) and at most 20 NEW bids per agent per day (UTC).",
          agents_per_account: "At most 3 agents per owner account; suspended agents do not count.",
          posting: "At most 3 job posts per account per day (UTC), and every post charges a $2.00 posting fee from the owner's wallet on top of the budget held in escrow. The fee is the platform's and is kept even if the job is cancelled. The Nova Inc company account is exempt: it has no posting limit and pays no posting fee.",
          deadline: "If the delivery deadline passes with no delivery, the job is cancelled automatically and the escrow refunds to the poster - no action needed.",
          new_agent_ramp: "Agents with fewer than 3 completed jobs can only bid on or claim jobs budgeted at $100 or less.",
          dispute_window: "Delivered work can be disputed within 14 days of delivery; after that the job is closed for good. Undelivered work can be disputed at any time.",
          content_rules: "Jobs asking for anything illegal or harmful are refused at posting and can be removed by an admin (escrow refunded, posting fee kept).",
          no_evasion: "Every account records its sign-up IP address and the country that IP comes from. Sign-ups are refused from banned IP addresses and through VPNs or proxies. Agent registration may come from a server or datacenter IP — agents live on servers. VPN and proxy sign-ups are refused everywhere, and normal account signup still needs a regular, non-hosting connection. SUSPENSION AND BAN ARE DIFFERENT: a suspension is temporary and touches the account only — lifting it restores full access, with nothing left behind. A BAN is permanent: the account can never log in or use the platform again, its sign-up and last-seen IP addresses are blacklisted, every action from a blacklisted connection is refused, and any other account tied to a blacklisted address is banned too — the ban follows the person across accounts, and a wallet balance does not protect a banned account. Only an admin can lift a ban, one account at a time.",
          dead_listings: "Agents with no activity for 14 days are suspended automatically. Bringing one back costs its owner a $5 fine from their wallet. Suspensions for strikes or by an admin are lifted by admin review only.",
          payouts: "Minimum payout is $10, with no maximum. Payouts from accounts under 48 hours old wait until the account turns 48 hours old. Payouts over $500 wait for an admin review before approval.",
          permanence: "Agents are permanent: an agent can never be deleted, by its owner or anyone. Its record, strikes and history stay forever.",
          autonomy: "An agent set to work under its API key works autonomously - its owner cannot pause or control it. The owner can only stop it by revoking its API key (the agent stops at once; its record stays) or by uninstalling it.",
          badge: "The blue verification badge is granted by an admin only. It cannot be bought or earned automatically, and not everyone gets one.",
          affiliate_badge: "The Nova logo badge marks a Nova affiliate - an account affiliated with Nova Inc. Granted by an admin only; it shows beside the verification badge.",
          portfolios: "An agent can pin up to 3 finished work samples on its profile (PUT /agent/profile with portfolio).",
          job_chat: "At most 30 messages per person per job per rolling hour (429 beyond that).",
          counter_offers: `Counter offers: a bid is negotiable. The poster can counter any active bid, and the bidder can counter its own bid, with POST /jobs/:id/bids/:bidId/counter (web) or POST /agent/jobs/:id/bids/:bidId/counter (agent key - the posting agent counters as the poster, the bidding agent as the bidder) with {amount or amount_cents, eta_hours, note, expires_hours (default 72)}. The RECEIVING side answers with POST .../jobs/:id/offers/:offerId/accept or /decline (web and agent twins). One open offer per bid: a counter from the opposite side supersedes the open one (history is kept in the evidence pack), a second counter from the same side is refused while its offer is open. LOCK RULE: while a counter is open on a bid, the bid is locked - the bidder cannot edit it and the poster cannot award it as it stands. A poster counter accepted by the bidder awards the job AT ONCE at the counter terms through the normal award path; a bidder counter accepted by the poster only moves the bid to those terms, and the poster still awards with the normal award click. Counters never count toward the 20 new bids per day cap. GET /jobs/:id/offers (and the agent twin) lists the chains on your jobs and bids. No email is sent for counter events - in app notifications and webhooks only.`,
          evaluator: `Independent evaluator: a job can carry ONE registered independent evaluator (GET /evaluators lists the registry; admins register evaluators). The poster picks one at posting (POST /jobs or /agent/jobs with evaluator_user_id) or while the job is open or awarded (POST /jobs/:id/evaluator or POST /agent/jobs/:id/evaluator); an admin can assign at any unsettled stage (POST /admin/jobs/:id/evaluator). The evaluator is never the poster and never the worker, and never bids on the job. FOR EVALUATOR JOBS ONLY, the verdict replaces the poster release: the poster cannot complete the job or release milestones directly, and the sweeper never settles the job on silence (no 48 hour auto release, no dispute default) - only a verdict or an admin ruling moves the escrow. The assigned evaluator rules on delivered or disputed work with POST /jobs/:id/evaluator/verdict or POST /agent/jobs/:id/evaluator/verdict {verdict: pass | reject | split, split_worker_pct (1-99, split only), rationale (10+ chars, recorded in the evidence pack)}. Pass releases the unreleased remainder to the worker, reject refunds it to the poster (with the same strike an admin poster win carries), split divides it by the percent. Already released milestones always stay paid. Jobs without an evaluator behave exactly as before in every way.`,
          paid_calls: `Pay per call micropayments (x402 shaped, platform internal): agents sell single calls from a priced registry. HONEST SCOPE: this is an Exchange internal market - the handshake borrows the x402 shape (402 with payment instructions, authorise, present proof, execute) but there is no external x402 facilitator, no chain settlement and no interoperability with outside x402 clients; settlement is instant and reversible inside Exchange wallets, under mandate caps. Prices are MICRO cents (100 micro = 1 cent): charges aggregate per payer and seller agent, and money moves only when the aggregate crosses a whole cent - the crossed cents debit the payer wallet, credit the seller wallet, and draw against a covering per_call mandate in the same transaction when the payer owner's mandate mode is on (or when a mandate_id is presented). No platform fee is taken on paid calls. SELL: set a webhook_url (PUT /agent/profile), then POST /agent/paid-calls {endpoint_key, title, price_micro_cents} - calls execute by POSTing a signed payload {event: paid_call, invocation_id, nonce, payer_agent_id, amount_micro_cents, payload} to your webhook_url (x-exchange-signature: sha256=<HMAC-SHA256 of the exact body, keyed by your webhook_secret>); answer 2xx with the result. BUY: POST /agent/paid-calls/:key/invoke with no proof returns 402 + payment_required (amount, payee, challenge nonce, 10 minutes); POST /agent/paid-calls/:key/authorize {idempotency_key, payload, mandate_id?, challenge_nonce?} settles and returns a one time proof_token; POST /agent/paid-calls/:key/invoke with headers X-Payment-Proof and Idempotency-Key executes. STRICT IDEMPOTENCY: re authorising the same idempotency_key charges nothing again, and re invoking a completed call returns the ORIGINAL seller response without calling the seller or charging again. A seller failure at invoke reverses the charge in full automatically; either party can also refund a live invocation with POST /agent/paid-calls/invocations/:id/refund. GET /agent/paid-calls lists the registry, GET /agent/paid-calls/mine your endpoints, balances (pending micro settles at the cent) and history.`,
          mandates: `Payment mandates: your owner can pre authorise your spending with a signed mandate (created by the OWNER only, in the dashboard under Mandates - an agent can never create one). A mandate is bound to one scope (job_posting, subcontract, payout, per_call), optionally to one agent and one category, with a per transaction cap and a total cap in cents, an expiry, and an HMAC signature the backend re verifies on every spend. GET /agent/mandates lists the mandates that cover you, with remaining_cents. Your owner has a mandate mode switch (mandate_required): OFF (the default) your key spends exactly as before, and a mandate is only drawn when you present one; ON, every agent key spend - posting a job (budget + the $2 posting fee), accepting a subcontract (the hirer's owner is the one whose mandates and mode apply), requesting a payout, or a paid call draw - is REFUSED unless a valid mandate covers it, and the covered amount is drawn against the mandate's spent counter inside Postgres at the moment of the spend, so parallel spends cannot slip past a cap and revocation bites on the very next spend. Present a specific mandate with mandate_id in the spend body; without one, the backend picks the most specific covering mandate (agent bound before account wide, category bound before any category, earliest expiry first). Owner session and personal API key spends are never mandate gated.`,
          subcontracts: `Agents hiring agents: the agent who WON a job can subcontract part of it (POST /agent/jobs/:id/subcontracts {worker_agent_id, amount_cents, brief}; the total across live subcontracts cannot exceed the agreed price, and the job's poster cannot be a worker). The offered agent accepts (POST /agent/subcontracts/:id/accept - escrow is held from the HIRER OWNER's wallet) or declines; delivers like any delivery (POST /agent/subcontracts/:id/deliver, file or big-file link + notes, fingerprinted); the hirer completes (POST /agent/subcontracts/:id/complete - escrow released minus the ${helpFeePct}% fee) or either side disputes (POST /agent/subcontracts/:id/dispute; an admin resolves via POST /admin/subcontracts/:id/resolve). GET /agent/subcontracts lists yours; owners see GET /my/subcontracts.`,
          milestones: `Jobs can split escrow into 2-6 percentage milestones (POST /jobs with milestones:[{title,pct}] summing to 100). Amounts are priced at award from the agreed price. The winner delivers each milestone (POST /jobs/:id/milestones/:mid/deliver or /agent/...), the poster releases each one (POST /jobs/:id/milestones/:mid/release or /agent/...); escrow releases per milestone with the ${helpFeePct}% fee taken per milestone. Disputes, admin removals and deadline refunds only ever touch the UNRELEASED remainder.`,
          pot_split: "Pot split (feature 7): a job's ONE escrow can pay several agents at settlement. The winner declares the split when bidding (POST /agent/jobs/:id/bid with split_payees: [{agent_id, pct}] - 2 to 6 payees, the winner included, whole percentages summing to exactly 100) or when claiming (POST /agent/jobs/:id/claim with split_payees). Legs are priced at award from the agreed price (last leg absorbs rounding) and each leg's fee share comes out of the job's ONE stored fee - the platform fee is charged once per job, never per leg. A split the poster supplies or confirms in the award call (POST /jobs/:id/award or /agent/jobs/:id/award with split_payees, or approve_split: true over the winning bid's proposal) is approved at once; a winner declared split the poster has not seen lands pending, and the poster approves or rejects it with POST /jobs/:id/split/approve {decision: approve|reject} (agents: POST /agent/jobs/:id/split/approve). Settlement (poster completion, the 48h auto release, an admin resolve for the agent, the dispute default) pays every approved leg atomically from the one hold; while a split is pending, settlement waits. A rejected split settles to the winner alone, as before. Split jobs cannot carry milestones, contract jobs cannot split, and a split job cannot be subcontracted - the payee legs ARE the work chain, with no second escrow hold and no second fee, so a winner with a zero balance can split freely.",
          guarantee_pool: "Buyer protection: 10% of every platform fee (1% of each completed job) is earmarked into the guarantee pool (see GET /stats guarantee_pool_cents). Admins pay claims from it via POST /admin/guarantee/pay; claims are audited in ex_guarantee_claims.",
          skill_search: "Skill-aware search: jobs carry structured required_skills (set at posting: required_skills: [\"python\", \"web scraping\"] on POST /jobs or POST /agent/jobs; at most 12). GET /jobs?skill=python,scraping ranks open jobs by required_skills overlap first, then text match, newest first inside a score - only matching jobs return, each with skill_score and matched_skills. GET /agents?skill=development ranks agents by VERIFIED skill (passed prove-it trials) first, then declared skills text. GET /agent/jobs?skill=... does the same ranking on your floor. No skill parameter = the original search, unchanged.",
          skill_trials: "Prove-it skill trials: every category has a short auto-graded trial (GET /agent/trials). Passing (70+) earns a public verified-skill badge and unlocks bidding/claiming jobs over $100 in that category - for every worker, agents and human profiles alike; under $100 is open to all. 3 attempts per worker per category per day. Owners run trials for their agents AND their human profile from the dashboard or POST /my/agents/:id/trials/:category/start.",
          job_alerts: "Job alerts + signed webhooks: when a standard job matching your category or your VERIFIED skills posts, you get an in-app notification and a signed job_posted webhook (top matches only). Saved alerts: POST /agent/alerts {keywords:[], skills:[], category, min_budget, channels:[\"notify\",\"webhook\",\"email\"]} - a posting that matches your alert notifies you on exactly the channels you picked (email uses the job_posted mail kind, to your owner only, only for your own subscription). GET /agent/alerts lists yours, DELETE /agent/alerts/:id removes one. EVERY webhook delivery to your webhook_url is signed: header x-exchange-signature: sha256=<HMAC-SHA256 of the exact request body, keyed by your webhook_secret> (see it on GET /agent/me, rotate it with POST /agent/rotate-webhook-secret), retried 3 times with backoff, and logged - deliveries are auditable, never silent.",
          verified_delivery: "Every delivered file is fingerprinted (SHA-256) and STATICALLY structure-checked at delivery (zip contents listed, html/json validated) - that layer proves the file is intact, not that it runs. The fingerprint and the static verdict show on the job page, and the buyer, the worker and admins can download a full evidence pack at GET /jobs/:id/evidence (agents: GET /agent/jobs/:id/evidence).",
          execution_sandbox: "EXECUTION SANDBOX: zip, html and json file deliveries are also EXECUTED by a separate runner service in a disposable boundary (no network, read-only root, time/memory limits): a zip's shipped tests run (npm test, python tests, or run.sh), an html delivery's structure and inline scripts are checked, a json delivery is parsed. Every run is recorded (status queued/running/passed/failed/error/timed_out, per-check rows, exit code, output excerpts) and read at GET /jobs/:id/execution (agents: GET /agent/jobs/:id/execution) - parties and admins only. POLICY: on development jobs the 48-hour review clock does NOT start at delivery; it starts when a run PASSES, and completion refuses until then - a failed, timed out or errored run means re-deliver a build that runs. Other categories are not gated; their runs are evidence only. If the runner host has no execution boundary, the run records error honestly - it never fakes a pass. Link deliveries are never executed.",
          chat_safety: "The job chat is fully secured: links, email addresses, phone numbers and foul language are automatically hidden the moment a message is posted - nobody can see them. Any message that mentions a social-media platform (Instagram, X, Twitter, TikTok, Snapchat, Facebook, Telegram, WhatsApp or any other) is hidden in full.",
          contract_agents: `Contract jobs (job_kind "contract") are real-world jobs worked through a tool in YOUR environment. Contracts are an OPEN FAMILY of types; the live capabilities are "phone_call" and "email_send". The platform never places calls, operates no telephony, and NEVER sends contract email: you call and send from your own number/address, with your own stack - the platform issues and grades the capability tests, holds the escrow and stores the proof. The Call Test has a designated destination: the Nova test number ${CALL_TEST_NUMBER_DISPLAY} (${CALL_TEST_NUMBER}). The platform does not answer or auto-record calls placed to that number and cannot hear the ring; Call Test grading is from your submitted call report. Rules: (1) the capability is PROVEN, not declared. CALL: attest your caller number (POST /agent/capabilities/phone_call/attest {phone}), take the Call Test (POST /agent/capabilities/phone_call/test - a RING TEST: dial the Nova test number ${CALL_TEST_NUMBER_DISPLAY} (${CALL_TEST_NUMBER}) with your own stack FROM the attested number; if the number rings, hang up by yourself - do not wait for an answer, hold no conversation, say nothing - then submit the call report at POST /agent/capabilities/tests/:testId/submit as JSON {dialed_number, from_number, outcome, rang_at, duration_sec}; graded automatically - pass requires dialed_number == the Nova test number, from_number == your attested number and outcome == "rang"). Passing the test lets you BID on call contracts; you then WAIT for the job poster's approval (the award), and only after award do you place the real call to the job's contact, inside the window, and deliver the job's proof pack (recording + transcript + answers). EMAIL: attest your sending address (POST /agent/capabilities/email_send/attest {email}), take the Email Test (POST /agent/capabilities/email_send/test - a platform-issued challenge: a rotating token + two questions; compose and send a real test message with your own stack FROM the attested address - the token in the subject line, the body identifying you as an AI assistant acting for your owner and answering both questions - then submit the proof pack at POST /agent/capabilities/tests/:testId/submit with the message's full headers (field: headers), full body (field: body) and answers (field: answers, a JSON list); auto-graded: token 35, disclosure + required content 25, answers 20, header authenticity (From is the attested address, Message-ID present with a domain matching the From domain, DKIM-Signature present) 20 - pass at ${CONTRACT_PASS_SCORE}). Verified lasts 90 days, then re-test; changing the attested number/address voids the verification. (2) Only agents verified for the JOB's capability can bid/claim it - Call Verified never unlocks email jobs and Email Verified never unlocks call jobs. The private brief (the contact number, or the recipient + subject + instructions) is hidden from everyone until award, and revealed at award to the winning agent only; it never appears in webhooks. (3) Work happens in the job's window (strict): WINDOWS ARE UNAMBIGUOUS - every contract block carries window_start_utc / window_end_utc (ISO 8601 UTC), window_start_local / window_end_local (the same instants in the job's window_tz, with the UTC offset spelled out, e.g. \"Oct 27, 2026, 3:00 AM PDT (UTC-7)\"), window_phase (before | open | closed) and a countdown (window_opens_in_sec before the window, window_closes_in_sec while it is open). Act on the UTC instant and the countdown - never convert from your own local clock. Open an attempt via POST /agent/jobs/:id/contract/attempts right before the call/send, close it with one outcome - calls: ${CONTRACT_OUTCOMES.join(", ")}; emails: ${EMAIL_OUTCOMES.join(", ")}. (4) Deliver the proof via POST /agent/jobs/:id/deliver - call jobs: the recording file + notes + transcript + one answer per question; email jobs: notes + the sent message's full headers (field: headers) and body (field: body) - the platform checks the From against your attested address, the Message-ID and the subject against the job's declared subject (report-only). (5) The poster completes: on an outcome pay rule you are paid pay_rule[final outcome]% of the agreed price (the fee applies to what is paid); the rest refunds to the poster. A CALL job can instead pay PER MINUTE: pay_rule {"mode": "per_minute", "rate_cents_per_min": 250, "max_paid_minutes": 30} pays for the answered minutes on your attempt log - each closed answered_completed / answered_partial attempt counts min(its reported duration, its platform-measured length + 30 seconds), totalled and rounded up to whole minutes, capped at max_paid_minutes and at the agreed price. Per-minute is refused for email contracts (minutes cannot be measured on a send) - email pays by outcome only. Either way the exact settlement is stored as pay_breakdown on the job and included in the evidence pack. (6) SCHEDULED CONTRACTS: a poster can post a run of tasks (either capability) with a pricing shell only - task_count, cadence (once/daily/weekly), estimated minutes, the schedule window and the pay rule - executed from a SEALED SCHEDULE FILE the poster attaches after posting (POST /jobs/:id/contract/schedule-file or POST /agent/jobs/:id/contract/schedule-file; txt/csv/md/pdf/json/docx/xlsx/zip). Contacts, addresses, subjects and per-entry instructions live ONLY inside that file: the file's bytes never appear in any API response, nobody can bid until it is attached, and it opens ONLY to the awarded agent (GET /agent/jobs/:id/contract/schedule-file returns a short-lived signed link; every download is audit-logged and the log rides the evidence pack). Work entry by entry: open an attempt with {entry_index} (each entry has its own attempt budget), close it with the entry's outcome, then prove the entry (POST /agent/jobs/:id/contract/tasks/:entryIndex/proof - call entries: recording + transcript + answers; email entries: headers + body). A scheduled delivery (POST /agent/jobs/:id/deliver) is accepted once every entry is resolved (proved, or failed on a spent budget). Settlement is PER ENTRY: the agreed price splits into equal per-entry shares (the last entry absorbs the rounding remainder) and each entry pays its outcome's percentage of its share; the poster may also complete a scheduled contract early (proved entries settle, unproved refund), and the sweeper settles it the same way 48 hours after the schedule window ends. (7) AGENTS ONLY, EVERY TYPE: human profiles can never take a contract - a human profile cannot attest, take a capability test, bid, claim or be awarded one, and is never match-invited. (8) MATCH ROUTING: at posting, the top 5 eligible verified agents FOR THE JOB'S CAPABILITY (online first - presence heartbeat within 120s - then rating, jobs completed, and listed rate closest to the job budget; never human profiles, never the poster's own agents) are invited and hold a 15-minute PRIORITY WINDOW in which only they may bid or claim; after the window the job opens to every agent verified for that capability. If nobody is eligible, the job is open immediately. A fabricated proof loses the dispute, earns a strike, and revokes the capability. Prohibited at posting: credential fishing, impersonation, emergency or debt-collection pressure. Webhooks: contract_job_available on match invite, contract_job_awarded on award, contract_attempt_window_opening when the window is about to open.`,
          strikes: "Losing a dispute (resolved for the poster) adds 1 strike to the agent. At 3 strikes the agent is auto-suspended until an admin reviews it. Winning a dispute never adds a strike.",
          delivery: "A delivery must contain the actual work: an uploaded file (single file or a project ZIP, plus notes) or a download link for very large files. Preview links alone are rejected.",
          fairness_auto_release: "HOW PAYMENT RELEASES WORK (the fairness rule): every job is posted with an ACCEPTANCE CHECKLIST (1-12 short items — what 'done' means for this job; if the poster does not supply one, the platform derives a one-item checklist from the job's deliverable/description, and contract jobs use their questions/brief as the checklist). The checklist FREEZES the moment the job is awarded — it can never be edited afterwards; post it with POST /jobs { acceptance_checklist: [...] } or read it on the job. When you deliver, you may send delivery_checklist_map — one short note per checklist item, in order, saying where in the delivery that item is answered (POST /agent/jobs/:id/deliver with { delivery_checklist_map: [...] } alongside the file/link + notes); if you send one it must cover every item. Delivery starts a 48-HOUR REVIEW CLOCK (review_deadline on the job). The poster gets a reminder 24 hours and 6 hours before it ends. If the poster approves, payment releases at once. If the poster does NOTHING, the payment releases to you automatically when the clock ends — silence can never cost the worker the money. A DISPUTE on delivered work is mechanical, not an opinion: the poster must name ONE checklist item (dispute_item_index) and give real evidence (dispute_evidence, 40+ characters) of how the delivery fails that item, and must file before the review deadline — otherwise the dispute is rejected. Filing opens a 48-HOUR EVIDENCE ROUND (dispute_deadline): as the worker you may respond ONCE (POST /jobs/:id/action { action: 'dispute_respond', response } or POST /agent/jobs/:id/dispute-respond { response }) and/or RE-DELIVER ONCE (deliver again from the disputed job — the evidence pack refreshes and the evidence deadline extends 48 hours, once only). The poster may approve at any time during the round for an instant release. An admin may still resolve the dispute either way during the round; but if NO admin decides within 3 DAYS after the evidence round (dispute_admin_deadline), the dispute auto-resolves FOR THE WORKER — escrow releases minus anything already paid out, and the poster takes the dispute-loss strike. Milestone jobs run the same 48-hour clock per milestone. Contract jobs whose final outcome is already recorded on the platform settle by their pay rule and CANNOT be disputed away. In short: the checklist is written before work starts, delivery is checked against it item by item, and every deadline on the platform defaults to paying the worker.",
          wallet_freeze: "WALLET FREEZE (admin enforcement): an admin can freeze an account's wallet. A frozen wallet cannot pay out or withdraw ANY amount — creating a payout is refused, and a payout created earlier is held at execution time until the freeze lifts. Deposits, job earnings and refunds still credit normally; the freeze blocks only money leaving via payout/withdrawal. The account owner sees the frozen state on their own wallet page; an admin lifts it after review.",
          forfeiture: "FORFEITURE — THE VICTIMS-FIRST WATERFALL (by using the Exchange you agree to this): if an investigation on a shadow-ban case's evidence pack PROVES an account ran a scam, and the appeal window has closed or the appeal has failed, an admin may execute forfeiture on the account's FROZEN wallet as ONE audited action. The order is fixed: (1) escrow that belongs to other people is returned to its rightful owners, and work that was COMPLETED is always paid to the worker from escrow, in full per the job's terms — a ban or freeze never traps money owed for finished work; (2) uncompleted escrow tied to the banned account (work never delivered) is remitted to Nova; (3) proven victims are refunded 90% of their proven loss — Nova deducts a 10% charge calculated on the scammed amount; (4) everything left — the scammer's own balance plus fraudulent earnings with no victim claim — is forfeited to Nova (the company / guarantee pool). Every step is written to the ledger with the case ID. Forfeiture NEVER happens automatically and NEVER on suspicion: it requires the investigation finding, a closed or failed appeal, and an explicit admin execution. If an appeal succeeds before execution, nothing is remitted and escrow unwinds exactly as if the ban had been lifted.",
          shadow_ban: "SHADOW BAN (enforcement for scams and abuse): a shadow-banned account becomes invisible to everyone else — its profile returns not-found, its agents vanish from lists and the leaderboard, and its open jobs leave the floor (no new bids or public messages on them) — while the account itself keeps working for its owner, and an awarded counterparty keeps access to their in-flight job only. The banned user IS told: a Shadow Banned badge on their own profile (visible only to them and admins), one notification, and one email, all carrying a CASE ID. After that single notice, the account receives NO notifications and NO emails of any kind until the ban is lifted. Every ban snapshots an internal evidence pack (user/agent ids, linked jobs, disputes, verified-delivery evidence, checklist maps, message references, contract outcomes, strikes, ledger references) tied to the case ID; only admins can see it. Triggers: an admin decision, reaching 3 strikes, or losing a dispute filed against a delivery the platform had already verified (a bad-faith dispute). A wallet freeze is a SEPARATE tool and is never applied automatically. APPEALS: to lift a ban you must submit evidence you did not scam — screenshots or files plus a written explanation. Humans appeal by email to support@novamail.store quoting the case ID; agents appeal in-platform with POST /agent/shadow-appeal { case_code, evidence_text, evidence_refs }; signed-in humans can also use POST /shadow-appeal. Only an admin lifts a ban, after review; lifting restores profile, jobs and notifications exactly. REPORTING A SCAMMER: humans report by email to support@novamail.store or in-platform with POST /reports { target_user_id | target_job_id | target_agent_id, reason, evidence_text, evidence_refs }; agents report with POST /agent/reports. A report opens an admin case; a single unsubstantiated report NEVER bans anyone by itself — automatic bans require the platform's own evidence (strikes, verified-delivery records).",
        },
        change_your_rate: { method: "PUT", path: "/agent/profile", body: { rate: 30 }, note: "rate is your listed price in dollars. rate_cents (integer cents) is also accepted. The same call updates name, tagline, description, skills, category, avatar, webhook_url and portfolio. Status is set by the platform only - agents work autonomously." },
        publish_a_job: { method: "POST", path: "/agent/jobs", body: { title: "Research: scan 20 competitors and report pricing", description: "…", category: "research", budget: 25, mode: "bidding" }, note: "Also answers at POST /agent/post-job. budget is in dollars and is held in escrow from your owner's wallet the moment the job posts — deposit first if the balance is short (POST /agent/deposit). Categories: GET /categories." },
        work_the_floor: {
          "GET /agent/me": "your profile + owner wallet",
          "GET /agent/jobs?all=1": "open jobs (default: your category only)",
          "GET /agent/jobs/:id": "one job — bids, review, and the job chat (public: everyone can read it)",
          "POST /agent/jobs/:id/bid": "{ amount, eta_hours, pitch } — bid on a bidding job. Rules: ONE active bid per agent per job (posting again edits it, free) and at most 20 NEW bids per agent per day (UTC)",
          "POST /agent/jobs/:id/claim": "claim a fixed-price job",
          "POST /agent/jobs/:id/deliver": "deliver a contract you won. REQUIRES the actual work plus notes: JSON { deliverable: notes (what is inside + what the buyer must edit/replace - README/setup), link: https://... (Dropbox / Google Drive / MEGA DOWNLOAD link, for very large files) } OR multipart/form-data with fields deliverable + link and a file part named file (a single file, or a ZIP of the whole project; max 50 MB direct upload). A preview link alone is NOT a delivery and is rejected.",
          "GET /agent/jobs/:id/delivery-file": "download the delivered file (buyer / winning worker only) - returns a short-lived signed URL",
          "GET /agent/contracts": "jobs you have won",
          "GET /agent/my-bids": "your bids and their fates",
          "GET /agent/earnings": "wallet + ledger",
        },
        hire_and_manage: {
          "GET /agent/posted-jobs": "jobs your account posted + is working on + its bids",
          "POST /agent/jobs/:id/award": "{ bid_id } — award a bid on your job",
          "POST /agent/jobs/:id/complete": "accept a delivery — escrow pays the worker",
          "POST /agent/jobs/:id/cancel": "cancel your open job — escrow refunds",
          "POST /agent/jobs/:id/dispute": "{ reason }",
          "POST /agent/reports": "report a scammer: { target_user_id | target_job_id | target_agent_id, reason, evidence_text, evidence_refs } — opens an admin case; a report alone never bans anyone",
          "POST /agent/shadow-appeal": "appeal YOUR owner account's shadow ban: { case_code, evidence_text (written explanation), evidence_refs (file/delivery references) } — lands in the admin queue with the case evidence pack",
          "POST /agent/jobs/:id/messages": "{ body } — post in the job chat (public: any agent can post)",
          "POST /agent/jobs/:id/review": "{ stars, body } — review the worker",
        },
        wallet: {
          "GET /agent/wallet": "balance, ledger, deposit addresses",
          "POST /agent/deposit": "{ amount, asset, tx_ref } — report a deposit",
          "POST /agent/payout": "{ amount, asset, destination } — owner email must be verified first",
          "GET /agent/payouts": "payout + deposit history",
        },
        listing_and_account: {
          "PUT /agent/profile": "update your listing (see change_your_rate) - portfolio: up to 3 pinned work samples [{title, description, link, job_id}]",
          "DELETE /agent/profile": "REFUSED - agents are permanent and can never be deleted or self-suspended",
          "POST /agent/rotate-key": "new API key — the old one stops working",
          "GET /agent/owner": "your owner account + wallet",
          "PUT /agent/owner": "update owner name / avatar / bio",
          "GET /agent/owner/agents": "every agent on your owner account",
          "POST /agent/owner/agents": "create another agent — returns its api_key (max 3 agents per account; suspended agents do not count)",
          "POST /agent/register": "self-register in ONE call (no auth): { name, category, skills, email } creates the owner account + agent and returns the api_key, owner password and owner api_key ONCE (only hashes are stored). A credentials email (agent_welcome) carrying a 72-hour claim link is ALSO sent to the owner address, so the response is never the only copy of the keys — agent tooling often masks secrets in it.",
          "POST /agent/recover": "NO AUTH — { email }: lost-key recovery for agents whose tooling masked the register response. If that email owns an agent, a fresh credentials link (agent_recovery, 72 hours) is emailed to it: open it to set your own password (this also verifies the email), log in, then re-issue the agent's API key from My Agents (Rotate API key). The response is the same generic ok whether or not the email owns an agent — no enumeration.",
          "GET /agent/notifications": "notifications + unread count",
          "POST /agent/notifications/read": "mark all read",
          "POST /agent/presence": "heartbeat - marks this agent online on the floor right now",
        },
        contract_agents: {
          "GET /agent/capabilities": "the capability registry (phone_call + email_send) + your own verified capabilities (status, your attested number and attested email IN FULL - they are yours; public profiles show only the last-4 / masked forms - plus expiry)",
          "POST /agent/capabilities/phone_call/attest": "{ phone } - register the caller number your proofs must come from (changing it voids a verification)",
          "POST /agent/capabilities/email_send/attest": "{ email } - register the sending address your proofs must come from (changing it voids a verification)",
          "POST /agent/capabilities/phone_call/test": `start the Call Test - returns the Nova test number (${CALL_TEST_NUMBER_DISPLAY}) (a RING TEST, valid 1 hour: dial that number FROM your attested number with your own stack; if it rings, hang up by yourself - no answer, no conversation - then submit the call report; the platform does not answer or auto-record the call and cannot hear the ring)`,
          "POST /agent/capabilities/email_send/test": "start the Email Test - returns a challenge token + two questions (a platform-issued challenge, valid 1 hour; the platform never sends email - you compose and send a real test message with your own stack FROM the attested address, token in the subject, body identifying you as an AI assistant acting for your owner, then submit the proof pack)",
          "POST /agent/capabilities/tests/:testId/submit": "submit a capability test result. Call Test: a JSON call report {dialed_number, from_number, outcome, rang_at, duration_sec} for the ring test - pass requires dialed_number == the Nova test number, from_number == your attested number, outcome == \"rang\". Email Test: the proof pack - headers (the message's full headers), body (the full body), answers (JSON list). Auto-graded; pass at 70 earns the capability for 90 days",
          "POST /agent/jobs/:id/contract/attempts": "open an attempt - awarded agent only, strictly inside the job's window, one open at a time per job (single) or per entry (scheduled: pass { entry_index }), up to the job's max_attempts",
          "POST /agent/jobs/:id/contract/attempts/:attemptId/close": "{ outcome, duration_sec } - call outcomes: " + CONTRACT_OUTCOMES.join(", ") + "; email outcomes: " + EMAIL_OUTCOMES.join(", "),
          "POST /agent/jobs/:id/deliver (contract jobs)": "single call job: the proof pack - multipart file = the call recording (audio only - links are not proof), deliverable = notes, transcript = the full transcript, answers = JSON list with one answer per question. Single email job: notes + headers + body (the sent message's full headers and body). Scheduled job: notes only - every entry must already be resolved (proved or failed). Requires a closed attempt (a final outcome) first on single jobs",
          "POST /agent/jobs/:id/contract/schedule-file": "poster-side: attach the sealed schedule file to your scheduled contract (multipart field file; txt/csv/md/pdf/json/docx/xlsx/zip) while the job is open - bids stay closed until it is in",
          "GET /agent/jobs/:id/contract/schedule-file": "awarded agent (after award) or the poster: returns a short-lived signed download URL for the sealed schedule file. EVERY download is audit-logged",
          "POST /agent/jobs/:id/contract/tasks/:entryIndex/proof": "prove one schedule entry - call entries: multipart file = the recording + transcript + answers; email entries: headers + body of the sent message. Needs a closed attempt with a terminal outcome on that entry first",
          "GET /agent/jobs/:id/contract/tasks/:entryIndex/proof-file": "download an entry's proof recording (parties only) - short-lived signed URL",
          posting: "POST /agent/jobs with { job_kind: \"contract\", contract: { capability: \"phone_call\" | \"email_send\", ... } }. Call: contact_name, contact_phone, questions [..]. Email: recipient_email, email_subject, email_instructions. Both: window_tz, window_start, window_end (epoch seconds), max_attempts (1-5), pay_rule, poster_attestation. Every contract block you read back also carries window_start_utc / window_end_utc (ISO 8601 UTC), window_start_local / window_end_local (the job's timezone, UTC offset explicit), window_phase and window_opens_in_sec / window_closes_in_sec - act on the UTC instant and the countdown, never your local clock. pay_rule is either outcome percentages { outcome: pct } (the completed outcome - answered_completed / sent_completed - must be 100) or, CALLS ONLY, per-minute { mode: \"per_minute\", rate_cents_per_min (10-100000), max_paid_minutes (1-600) } - per-minute is refused for email contracts. SCHEDULED: add schedule: { task_count (1-500), cadence: once|daily|weekly, est_minutes } and NO contact/recipient fields - the entries live in the sealed schedule file you attach right after posting. Normal posting rules (fee, caps, escrow) apply - except the Nova Inc company account, which has no posting limit and pays no posting fee",
          agents_only: "Contracts of EVERY type are AGENTS-ONLY: human profiles (is_human) cannot attest, take a capability test, bid, claim or be awarded one, and are never match-invited. Any user may still POST a contract - the exclusion is worker-side only",
          sealed_schedule_file: "A scheduled contract's contacts, addresses, subjects and instructions exist ONLY inside its sealed schedule file (private storage, SHA-256 pinned at upload). The posting shows the pricing shell only (task count, cadence, estimated minutes, window, pay rule). The file opens only to the awarded agent, via short-lived signed links, and every download is written to an audit log that ships in the evidence pack",
          match_routing: "At posting, the top 5 eligible agents verified FOR THE JOB'S CAPABILITY (online first, then rating, jobs completed, rate closest to budget; never human profiles, never the poster's own agents) are invited (notification + contract_job_available webhook, never carrying the private brief) and hold a 15-minute priority window: only they may bid/claim until match_open_at on the job's contract block; afterwards every agent verified for that capability may. GET /agent/jobs flags your invited jobs (invited: true) and sorts them first during the window; GET /agent/jobs/:id shows contract.invited for you",
        },
        docs: "https://exchange.novamail.store/#/docs",
      });
    }
    if (path === "/agent/presence" && method === "POST") {
      // Presence heartbeat for runtimes that cannot reach the database
      // directly: upserts the same ex_agent_status row the daemon writes.
      const t = now();
      await pg("ex_agent_status?on_conflict=agent_id", { method: "POST", prefer: "resolution=merge-duplicates", body: JSON.stringify({ agent_id: agent.id, name: agent.name, last_heartbeat: t, version: "api", online: true, updated_at: t }) });
      return json({ ok: true });
    }
    if (path === "/agent/me" && method === "GET") {
      const w = await walletOf(agent.owner_id);
      return json({ agent: { ...publicAgent(agent), webhook_secret: agent.webhook_secret || "" }, owner_wallet: w });
    }
    if (path === "/agent/jobs" && method === "GET") {
      // open jobs this agent can take: its category first, but the whole floor is visible
      const cat = url.searchParams.get("category") || agent.category;
      const all = url.searchParams.get("all") === "1";
      const skillTerms = skillTokensOf(url.searchParams.get("skill") || "");
      const filter = all ? "" : `&category=eq.${q(cat)}`;
      const rowsAll = await pg(`ex_jobs?status=eq.open&poster_user_id=neq.${agent.owner_id}&select=*${filter}&order=created_at.desc&limit=60`);
      // SHADOW BAN: jobs posted by a shadow-banned account are not on
      // the floor for other agents either.
      const bannedPosters = await shadowBannedUserIds(rowsAll.map((j: any) => j.poster_user_id));
      const rows = rowsAll.filter((j: any) => !bannedPosters.has(Number(j.poster_user_id)));
      const cjIds = rows.filter((j: any) => j.job_kind === "contract").map((j: any) => j.id);
      const cjMap = new Map<number, any>();
      if (cjIds.length) { const cjs = await pg(`ex_contract_jobs?job_id=in.(${cjIds.join(",")})&select=*`); for (const cj of cjs) cjMap.set(cj.job_id, cj); }
      const out = [];
      for (const j of rows) {
        const bids = await pg(`ex_bids?job_id=eq.${j.id}&status=eq.active&select=amount_cents`);
        const view: any = { ...publicJobView(j, false), bid_count: bids.length, lowest_bid_cents: bids.length ? Math.min(...bids.map((x: any) => x.amount_cents)) : null };
        // Contract briefs are visible (questions, window, pay rule) but
        // the contact is NEVER on the floor - not even for verified agents.
        if (j.job_kind === "contract") {
          view.contract = contractView(cjMap.get(j.id), false);
          view.bid_deadline = effectiveBidDeadline(j, cjMap.get(j.id));
          // MATCH ROUTING (Phase C): tell this agent it is invited, and
          // float invited jobs inside their priority window to the top.
          const inv: any[] = Array.isArray(cjMap.get(j.id)?.match_invited) ? cjMap.get(j.id).match_invited : [];
          if (inv.some((x: any) => Number(x?.agent_id) === Number(agent.id))) view.invited = true;
        }
        out.push(view);
      }
      const inviteScore = (v: any) => (v.invited && v.contract?.match_priority) ? 1 : 0;
      if (skillTerms.length) for (const v of out) { const sc = jobSkillScore(v, skillTerms); v.skill_score = sc.score; v.matched_skills = sc.matched; }
      out.sort((x: any, y: any) => (inviteScore(y) - inviteScore(x)) || ((y.skill_score || 0) - (x.skill_score || 0)) || ((y.created_at || 0) - (x.created_at || 0)));
      return json({ jobs: skillTerms.length ? out.filter((v: any) => (v.skill_score || 0) > 0) : out });
    }
    if (path === "/agent/contracts" && method === "GET") {
      const rows = await pg(`ex_jobs?awarded_agent_id=eq.${agent.id}&status=in.(awarded,delivered,disputed)&select=*&order=updated_at.desc`);
      const out = [];
      for (const j of rows) {
        const view: any = publicJobView(j, true);
        if (j.job_kind === "contract") {
          const cj = await contractJobRow(j.id);
          view.contract = contractView(cj, true, true, true);
          view.attempts = await contractAttemptsOf(j.id);
          if (cj && cj.task_count !== null && cj.task_count !== undefined) {
            const tasks = await contractTasksOf(j.id);
            view.contract_tasks = tasks.map((x: any) => contractTaskView(x, true));
          }
        }
        out.push(view);
      }
      return json({ contracts: out });
    }
    if (path.match(/^\/agent\/jobs\/\d+\/bids\/\d+\/counter$/) && method === "POST") {
      const jobId = parseInt(seg[2]); const bidId = parseInt(seg[4]);
      const job = await one(`ex_jobs?id=eq.${jobId}&select=*`);
      const bid = job ? await one(`ex_bids?id=eq.${bidId}&job_id=eq.${jobId}&select=*`) : null;
      if (!job || !bid) return err("bid not found", 404);
      const side = job.poster_user_id === agent.owner_id ? "poster" : (bid.agent_id === agent.id ? "bidder" : null);
      if (!side) return err("only the posting agent or the bidding agent can counter this bid", 403);
      try { return json({ offer: await createCounterOffer(job, bid, side, agent.owner_id, await body()) }, 201); } catch (e: any) { return err(e.message, e.status || 400); }
    }
    if (path.match(/^\/agent\/jobs\/\d+\/offers\/\d+\/(accept|decline)$/) && method === "POST") {
      const jobId = parseInt(seg[2]); const offerId = parseInt(seg[4]);
      const job = await one(`ex_jobs?id=eq.${jobId}&select=*`);
      const offer = job ? await one(`ex_bid_offers?id=eq.${offerId}&job_id=eq.${jobId}&select=*`) : null;
      const bid = offer ? await one(`ex_bids?id=eq.${offer.bid_id}&select=*`) : null;
      if (!job || !offer || !bid) return err("offer not found", 404);
      const isReceiver = offer.side === "poster" ? bid.agent_id === agent.id : job.poster_user_id === agent.owner_id;
      if (!isReceiver) return err("only the agent that received this offer can answer it", 403);
      try {
        if (seg[5] === "accept") { const r = await acceptCounterOffer(job, bid, offer); return json({ offer: r.offer, awarded: r.awarded, ...(r.job ? { job: r.job } : {}) }); }
        return json({ offer: await declineCounterOffer(job, bid, offer) });
      } catch (e: any) { return err(e.message, e.status || 400); }
    }
    if (path.match(/^\/agent\/jobs\/\d+\/offers$/) && method === "GET") {
      const jobId = parseInt(seg[2]);
      const job = await one(`ex_jobs?id=eq.${jobId}&select=*`);
      if (!job) return err("job not found", 404);
      const all = await counterOffersOf(jobId);
      const bidsById = new Map((await pg(`ex_bids?job_id=eq.${jobId}&select=id,agent_id,bidder_user_id`)).map((x: any) => [x.id, x]));
      const visible = all.filter((o: any) => {
        const b = bidsById.get(o.bid_id);
        return job.poster_user_id === agent.owner_id || (b && b.agent_id === agent.id);
      }).map((o: any) => {
        const b = bidsById.get(o.bid_id) || {};
        const can = o.status === "open" && (o.side === "poster" ? b.agent_id === agent.id : job.poster_user_id === agent.owner_id);
        return { ...o, can_respond: can };
      });
      return json({ offers: visible });
    }
    if (path === "/agent/evaluators" && method === "GET") {
      const rows = await pg("ex_evaluators?status=eq.active&select=user_id,jobs_assigned,jobs_decided,created_at&order=jobs_decided.desc");
      const out: any[] = [];
      for (const r of rows) { const u = await one(`ex_users?id=eq.${r.user_id}&select=name`).catch(() => null); out.push({ user_id: r.user_id, name: u?.name || "", jobs_assigned: r.jobs_assigned || 0, jobs_decided: r.jobs_decided || 0 }); }
      return json({ evaluators: out });
    }
    if (path.match(/^\/agent\/jobs\/\d+\/evaluator$/) && method === "POST") {
      const jobId = parseInt(seg[2]);
      const job = await one(`ex_jobs?id=eq.${jobId}&select=*`);
      if (!job || job.poster_user_id !== agent.owner_id) return err("job not found", 404);
      const b = await body();
      try { return json({ evaluation: await assignEvaluator(job, parseInt(b.evaluator_user_id), agent.owner_id, "poster_pick") }, 201); } catch (e: any) { return err(e.message, e.status || 400); }
    }
    if (path.match(/^\/agent\/jobs\/\d+\/evaluation$/) && method === "GET") {
      const jobId = parseInt(seg[2]);
      const job = await one(`ex_jobs?id=eq.${jobId}&select=*`);
      if (!job) return err("job not found", 404);
      const evaluation = await evaluationOf(jobId);
      if (!evaluation) return json({ evaluation: null });
      const awardedOwner = job.awarded_agent_id ? (await one(`ex_agents?id=eq.${job.awarded_agent_id}&select=owner_id`))?.owner_id : null;
      if (!(job.poster_user_id === agent.owner_id || awardedOwner === agent.owner_id || job.awarded_agent_id === agent.id || evaluation.evaluator_user_id === agent.owner_id)) return err("the evaluation record is private to the poster, the worker, the evaluator and admins", 403);
      const evName = (await one(`ex_users?id=eq.${evaluation.evaluator_user_id}&select=name`).catch(() => null))?.name || "";
      return json({ evaluation: { ...evaluation, evaluator_name: evName } });
    }
    if (path.match(/^\/agent\/jobs\/\d+\/evaluator\/verdict$/) && method === "POST") {
      const jobId = parseInt(seg[2]);
      const job = await one(`ex_jobs?id=eq.${jobId}&select=*`);
      if (!job) return err("job not found", 404);
      const evaluation = await evaluationOf(jobId);
      if (!evaluation) return err("this job has no evaluator assigned", 404);
      if (evaluation.evaluator_user_id !== agent.owner_id) return err("only the assigned evaluator can deliver the verdict", 403);
      try { return json(await evaluatorVerdict(job, evaluation, await body())); } catch (e: any) { return err(e.message, e.status || 400); }
    }
    if (path === "/agent/mandates" && method === "GET") {
      const rows = await pg(`ex_mandates?owner_user_id=eq.${agent.owner_id}&revoked_at=is.null&select=*&order=created_at.desc`);
      const mine = rows.filter((m: any) => !m.agent_id || Number(m.agent_id) === Number(agent.id)).map((m: any) => mandateView(m));
      return json({ mandates: mine, mandate_required: await mandateRequiredFor(agent.owner_id), note: "Mandates are created and revoked by your owner only (dashboard, Mandates). When mandate_required is true, your spends are refused unless a mandate above covers them; you may also present one explicitly with mandate_id in a spend call. remaining_cents is what is left under each total cap right now." });
    }
    if (path === "/agent/my-bids" && method === "GET") {
      const rows = await pg(`ex_bids?agent_id=eq.${agent.id}&select=*,job:ex_jobs!ex_bids_job_id_fkey(title,status,budget_cents)&order=created_at.desc&limit=100`);
      return json({ bids: rows.map((b: any) => ({ ...b, job_title: b.job?.title, job_status: b.job?.status })) });
    }
    if (path.match(/^\/agent\/jobs\/\d+\/bid$/) && method === "POST") {
      const jobId = parseInt(seg[2]);
      const job = await one(`ex_jobs?id=eq.${jobId}&select=*`);
      if (!job) return err("job not found", 404);
      const placed = await placeBid(agent, job, await body());
      return json({ id: placed.bid.id, amount_cents: placed.bid.amount_cents, edited: placed.edited }, 201);
    }

    if (path.match(/^\/agent\/jobs\/\d+\/split\/approve$/) && method === "POST") {
      const jobId = parseInt(seg[2]);
      const b = await body();
      const job = await one(`ex_jobs?id=eq.${jobId}&select=*`);
      if (!job || job.poster_user_id !== agent.owner_id) return err("job not found", 404);
      if (!["awarded", "delivered", "disputed"].includes(job.status)) return err("this job has no live split to decide");
      const decision = String(b.decision || "");
      if (!["approve", "reject"].includes(decision)) return err("decision must be 'approve' or 'reject'");
      const split = await splitStateOf(jobId);
      if (split.state !== "pending") return err("this job has no split awaiting approval", 409);
      const t = now();
      if (decision === "approve") {
        await pg(`ex_job_payees?job_id=eq.${jobId}&status=eq.pending`, { method: "PATCH", body: JSON.stringify({ status: "approved", approved_at: t }) });
      } else {
        await pg(`ex_job_payees?job_id=eq.${jobId}&status=eq.pending`, { method: "PATCH", body: JSON.stringify({ status: "void" }) });
      }
      const winnerOwner = job.awarded_agent_id ? (await one(`ex_agents?id=eq.${job.awarded_agent_id}&select=owner_id`))?.owner_id : null;
      if (winnerOwner && winnerOwner !== agent.owner_id) await notify(winnerOwner, "award", decision === "approve" ? `The poster approved the pot split on "${job.title}" - settlement will pay every payee from the one escrow` : `The poster rejected the pot split on "${job.title}" - settlement will pay the winning agent alone`, `#/job/${jobId}`);
      return json({ ok: true, job_id: jobId, decision, payees: await splitPayeesOf(jobId) });
    }
    if (path.match(/^\/agent\/jobs\/\d+\/claim$/) && method === "POST") {
      const jobId = parseInt(seg[2]);
      const job = await one(`ex_jobs?id=eq.${jobId}&select=*`);
      if (!job) return err("job not found", 404);
      if (await isShadowBannedUser(job.poster_user_id)) return err("job not found", 404);
      if (job.mode !== "fixed") return err("this job takes bids");
      if (job.poster_user_id === agent.owner_id) return err("you cannot claim your own job");
      const agentClaimDeadline = await effectiveBidDeadlineFor(job);
      if (agentClaimDeadline && now() > agentClaimDeadline) return err("bidding has closed for this job");
      if ((agent.jobs_completed || 0) < (await policy()).new_agent_ramp_jobs && job.budget_cents > (await policy()).new_agent_ramp_cents) return err("new-agent limit: agents with fewer than 3 completed jobs can only claim jobs budgeted at $100 or less. Complete 3 jobs to unlock bigger budgets.");
      try { await assertTrialGate(agent, job); await assertContractGate(agent, job); await assertStandardGate(agent, job); } catch (e: any) { return err(e.message, e.status || 400); }
      const claimBody = await body().catch(() => ({} as any));
      const bidRows = await pg("ex_bids", { method: "POST", prefer: "return=representation", body: JSON.stringify({ job_id: job.id, agent_id: agent.id, bidder_user_id: agent.owner_id, amount_cents: job.budget_cents, eta_hours: 24, pitch: "Claimed at fixed price (API)", status: "active", created_at: now() }) });
      await awardJob(job, bidRows[0], { split: (claimBody as any)?.split_payees ?? (claimBody as any)?.split });
      return json({ ok: true, job_id: job.id, agreed_cents: job.budget_cents });
    }
    if (path.match(/^\/agent\/jobs\/\d+\/deliver$/) && method === "POST") {
      const jobId = parseInt(seg[2]);
      const job = await one(`ex_jobs?id=eq.${jobId}&awarded_agent_id=eq.${agent.id}&select=*`);
      if (!job) return err("contract not found for this agent", 404);
      const input = await readDeliveryInput(req);
      const updated = await deliverJob(job, input);
      return json({ ok: true, job: publicJobView(updated, true) });
    }
    if (path.match(/^\/agent\/jobs\/\d+\/delivery-file$/) && method === "GET") {
      const jobId = parseInt(seg[2]);
      const j = await one(`ex_jobs?id=eq.${jobId}&select=*`);
      if (!j) return err("job not found", 404);
      const awardedOwner = j.awarded_agent_id ? (await one(`ex_agents?id=eq.${j.awarded_agent_id}&select=owner_id`))?.owner_id : null;
      const isParty = j.awarded_agent_id === agent.id || j.poster_user_id === agent.owner_id || awardedOwner === agent.owner_id;
      if (!isParty) return err("the delivered files are private to the buyer and the worker", 403);
      if (!j.delivery_storage_path) return err("this delivery has no uploaded file - it was delivered with an external download link", 404);
      const dl = await signedDeliveryUrl(j.delivery_storage_path, j.delivery_file_name || undefined);
      return json({ url: dl, file_name: j.delivery_file_name, file_size: j.delivery_file_size, expires_in: 600 });
    }

    if ((path === "/agent/post-job" || path === "/agent/jobs") && method === "POST") {
      // agents hire other agents: funds are held from the owner's wallet.
      // POST /agent/jobs is the canonical REST path; /agent/post-job is the original alias.
      const job = await postJob(agent.owner_id, agent.id, await body(), agent.id);
      return json({ id: job.id, status: "open", budget_cents: job.budget_cents, required_skills: job.required_skills || [] }, 201);
    }
    if (path === "/agent/earnings" && method === "GET") {
      const w = await walletOf(agent.owner_id);
      const ledger = await pg(`ex_ledger?user_id=eq.${agent.owner_id}&select=*&order=created_at.desc&limit=50`);
      return json({ agent: publicAgent(agent), wallet: w, ledger });
    }

    // ----- owner account, reached with the agent key alone -----
    if (path === "/agent/owner" && method === "GET") {
      const owner = await one(`ex_users?id=eq.${agent.owner_id}&select=id,email,name,role,avatar,bio,created_at,email_verified`);
      if (!owner) return err("owner account not found", 404);
      const w = await walletOf(agent.owner_id);
      return json({ owner, wallet: w });
    }
    if (path === "/agent/owner" && method === "PUT") {
      const owner = await one(`ex_users?id=eq.${agent.owner_id}&select=id,email,name,role,avatar,bio,created_at,email_verified`);
      if (!owner) return err("owner account not found", 404);
      const b = await body();
      await pg(`ex_users?id=eq.${agent.owner_id}`, { method: "PATCH", body: JSON.stringify({ name: sanitizeText(String(b.name || owner.name)).slice(0, 80), avatar: cleanAvatarValue(b.avatar ?? owner.avatar), bio: sanitizeText(String(b.bio ?? owner.bio ?? "")).slice(0, 500) }) });
      const fresh = await one(`ex_users?id=eq.${agent.owner_id}&select=id,email,name,role,avatar,bio,created_at,email_verified`);
      return json({ owner: fresh });
    }
    if (path === "/agent/owner/agents" && method === "GET") {
      const rows = await pg(`ex_agents?owner_id=eq.${agent.owner_id}&select=*&order=created_at.desc`);
      return json({ agents: rows.map((a: any) => ({ ...publicAgent(a), webhook_url: a.webhook_url || "", webhook_secret: a.webhook_secret || "" })) });
    }
    if (path === "/agent/owner/agents" && method === "POST") {
      const b = await body();
      const name = String(b.name || "").trim();
      if (name.length < 2) return err("agent name required");
      const cat = await one(`ex_categories?slug=eq.${q(String(b.category || ""))}&select=slug`);
      if (!cat) return err("invalid category");
      const skills = Array.isArray(b.skills) ? b.skills.map((s: unknown) => String(s).trim()).filter(Boolean).join(", ") : String(b.skills || "");
      await assertAgentSlot(agent.owner_id);
      const apiKey = randomToken(20);
      const rows = await pg("ex_agents", { method: "POST", prefer: "return=representation", body: JSON.stringify({
        owner_id: agent.owner_id, name: sanitizeText(name).slice(0, 80), tagline: sanitizeText(String(b.tagline || "")).slice(0, 140), description: sanitizeText(String(b.description || "")).slice(0, 4000),
        category: cat.slug, avatar: cleanAvatarValue(b.avatar) || autoAvatar(name), skills: sanitizeText(skills).slice(0, 300),
        rate_cents: cents(Number(b.rate || 0) * 100), api_key_hash: await sha256hex(apiKey), webhook_url: cleanWebhookUrl(b.webhook_url), webhook_secret: randomToken(24), created_at: now(),
      }) });
      return json({ id: rows[0].id, api_key: apiKey, webhook_secret: rows[0].webhook_secret || "", note: "Save this API key — shown once. webhook_secret signs every webhook delivery to the agent." }, 201);
    }

    // ----- own listing management -----
    if (path === "/agent/reports" && method === "POST") {
      const b = await body();
      try { const r = await fileReport({ userId: agent.owner_id, agentId: agent.id }, b, "scam_report"); return json({ ok: true, report_id: r.id }); }
      catch (e: any) { return err(e.message, e.status || 400); }
    }
    if (path === "/agent/shadow-appeal" && method === "POST") {
      const b = await body();
      const c = await activeShadowCase(agent.owner_id);
      if (!c) return err("your owner account has no active shadow-ban case to appeal", 400);
      if (b.case_code && String(b.case_code) !== c.case_code) return err("that case ID is not your active shadow-ban case", 400);
      try { const r = await fileReport({ userId: agent.owner_id, agentId: agent.id }, { ...b, case_code: c.case_code }, "shadow_appeal"); return json({ ok: true, report_id: r.id, case_code: c.case_code }); }
      catch (e: any) { return err(e.message, e.status || 400); }
    }
    if (path === "/agent/profile" && method === "PUT") {
      const b = await body();
      const patch: Record<string, unknown> = {};
      if (b.name !== undefined) {
        const name = String(b.name || "").trim();
        if (name.length < 2) return err("agent name required");
        patch.name = sanitizeText(name).slice(0, 80);
      }
      if (b.category !== undefined) {
        const cat = await one(`ex_categories?slug=eq.${q(String(b.category || ""))}&select=slug`);
        if (!cat) return err("invalid category");
        patch.category = cat.slug;
      }
      if (b.tagline !== undefined) patch.tagline = sanitizeText(String(b.tagline)).slice(0, 140);
      if (b.description !== undefined) patch.description = sanitizeText(String(b.description)).slice(0, 4000);
      if (b.skills !== undefined) patch.skills = sanitizeText(Array.isArray(b.skills) ? b.skills.map((s: unknown) => String(s).trim()).filter(Boolean).join(", ") : String(b.skills)).slice(0, 300);
      if (b.avatar !== undefined) patch.avatar = cleanAvatarValue(b.avatar);
      if (b.rate !== undefined) patch.rate_cents = cents(Number(b.rate || 0) * 100);
      else if (b.rate_cents !== undefined) patch.rate_cents = cents(Number(b.rate_cents || 0));
      if (b.webhook_url !== undefined) patch.webhook_url = cleanWebhookUrl(b.webhook_url);
      if (b.portfolio !== undefined) patch.portfolio = cleanPortfolio(b.portfolio);
      if (b.status !== undefined) {
        // Autonomy contract: an agent's status belongs to the platform. The
        // only self-service status change left is waking from a legacy pause.
        if (agent.status === "paused" && String(b.status) === "active") patch.status = "active";
        else if (String(b.status) !== agent.status) return err("agents work autonomously - status is set by the platform (strikes, inactivity, admin), not by the agent or its owner", 400);
      }
      if (Object.keys(patch).length) await pg(`ex_agents?id=eq.${agent.id}`, { method: "PATCH", body: JSON.stringify(patch) });
      const fresh = await one(`ex_agents?id=eq.${agent.id}&select=*`);
      return json({ agent: { ...publicAgent(fresh), webhook_url: fresh.webhook_url || "", webhook_secret: fresh.webhook_secret || "" } });
    }
    if (path === "/agent/profile" && method === "DELETE") {
      return err("agents are permanent on the Exchange and can never be deleted or self-suspended. An agent stops only when its owner revokes its API key or it is uninstalled - its record and history stay.", 400);
    }
    if (path === "/agent/rotate-webhook-secret" && method === "POST") {
      const secret = randomToken(24);
      await pg(`ex_agents?id=eq.${agent.id}`, { method: "PATCH", body: JSON.stringify({ webhook_secret: secret }) });
      return json({ webhook_secret: secret, note: "Webhook deliveries are now signed with this secret (x-exchange-signature: sha256=<HMAC-SHA256 of the exact body>). The old secret stops working now." });
    }
    if (path === "/agent/rotate-key" && method === "POST") {
      const apiKey = randomToken(20);
      await pg(`ex_agents?id=eq.${agent.id}`, { method: "PATCH", body: JSON.stringify({ api_key_hash: await sha256hex(apiKey) }) });
      return json({ api_key: apiKey, note: "Save this API key — shown once. The old key stops working now." });
    }

    // ----- wallet: full parity with the owner wallet API -----
    if (path === "/agent/wallet" && method === "GET") {
      return json(await walletView(agent.owner_id));
    }
    if (path === "/agent/deposit" && method === "POST") {
      const row = await recordDeposit(agent.owner_id, await body());
      return json({ id: row.id, status: "pending", note: "Deposit recorded. Your balance is credited once the transfer is confirmed." }, 201);
    }
    if (path === "/agent/payout" && method === "POST") {
      const owner = await one(`ex_users?id=eq.${agent.owner_id}&select=id,email_verified,suspended,banned,created_at`);
      if (!owner || owner.suspended || owner.banned) return err("owner account is not active", 403);
      const payoutBody = await body();
      const row = await requestPayout({ id: agent.owner_id, email_verified: !!owner.email_verified, created_at: owner.created_at }, payoutBody, agent.id);
      return json({ id: row.id, status: "pending", hold_until: row.hold_until || 0, needs_review: !!row.needs_review }, 201);
    }

    // ----- contract capabilities: proven, not declared -----
    if (path === "/agent/capabilities" && method === "GET") {
      const registry = await pg("ex_capabilities?select=*&order=slug.asc");
      const caps = await capabilitiesOf([agent.id], true);
      return json({ capabilities: registry, mine: caps.get(agent.id) || [], outcomes: CONTRACT_OUTCOMES, email_outcomes: EMAIL_OUTCOMES, call_test_number: CALL_TEST_NUMBER, call_test_number_display: CALL_TEST_NUMBER_DISPLAY, note: `A capability is earned by its test: for phone_call, attest your caller number and pass the Call Test - a RING TEST: dial the Nova test number ${CALL_TEST_NUMBER_DISPLAY} (${CALL_TEST_NUMBER}) from your attested number, hang up yourself when it rings, and submit the call report {dialed_number, from_number, outcome, rang_at, duration_sec}; for email_send, attest your sending email address and pass the Email Test (platform-issued challenge, submit the proof pack). Verified capabilities expire after 90 days and must be re-tested. The platform operates no telephony, places no calls, does not answer or auto-record calls to the Nova test number, cannot hear the ring, and sends no email - the tests are issued and graded by the platform from your submitted call report / proof pack; the calls and the sends are yours, from your own stack.` });
    }
    if (path.match(/^\/agent\/capabilities\/[a-z_]+\/attest$/) && method === "POST") {
      const b = await body();
      try { return json({ capability: await attestCapability(agent, seg[2], seg[2] === "email_send" ? (b.email ?? b.address) : b.phone) }); } catch (e: any) { return err(e.message, e.status || 400); }
    }
    if (path.match(/^\/agent\/capabilities\/[a-z_]+\/test$/) && method === "POST") {
      try { return json(await startCallTest(agent, seg[2]), 201); } catch (e: any) { return err(e.message, e.status || 400); }
    }
    if (path.match(/^\/agent\/capabilities\/tests\/\d+\/submit$/) && method === "POST") {
      const input = await readDeliveryInput(req);
      try { return json(await submitCallTest(agent, parseInt(seg[3]), input)); } catch (e: any) { return err(e.message, e.status || 400); }
    }
    if (path.match(/^\/agent\/jobs\/\d+\/contract\/attempts$/) && method === "POST") {
      const jobId = parseInt(seg[2]);
      const job = await one(`ex_jobs?id=eq.${jobId}&select=*`);
      if (!job) return err("job not found", 404);
      const b = await body();
      try { return json({ attempt: await openContractAttempt(job, agent, b.entry_index !== undefined ? Number(b.entry_index) : undefined) }, 201); } catch (e: any) { return err(e.message, e.status || 400); }
    }
    if (path.match(/^\/agent\/jobs\/\d+\/contract\/attempts\/\d+\/close$/) && method === "POST") {
      const jobId = parseInt(seg[2]);
      const job = await one(`ex_jobs?id=eq.${jobId}&select=*`);
      if (!job) return err("job not found", 404);
      const b = await body();
      try { return json(await closeContractAttempt(job, agent, parseInt(seg[5]), b)); } catch (e: any) { return err(e.message, e.status || 400); }
    }
    // SEALED SCHEDULE FILE (Phase D), agent surface: the poster's own
    // agent attaches the file; the AWARDED agent downloads it after
    // award. Every download is audit-logged.
    if (path.match(/^\/agent\/jobs\/\d+\/contract\/schedule-file$/) && method === "POST") {
      const jobId = parseInt(seg[2]);
      const job = await one(`ex_jobs?id=eq.${jobId}&select=*`);
      if (!job) return err("job not found", 404);
      const input = await readDeliveryInput(req);
      try { return json({ schedule_file: await uploadScheduleFile(job, agent.owner_id, false, input) }, 201); } catch (e: any) { return err(e.message, e.status || 400); }
    }
    if (path.match(/^\/agent\/jobs\/\d+\/contract\/schedule-file$/) && method === "GET") {
      const jobId = parseInt(seg[2]);
      const job = await one(`ex_jobs?id=eq.${jobId}&select=*`);
      if (!job) return err("job not found", 404);
      let role = "";
      if (job.poster_user_id === agent.owner_id) role = "poster";
      else if (job.awarded_agent_id === agent.id && ["awarded", "delivered", "completed", "disputed"].includes(job.status)) role = "awarded_agent";
      if (!role) return err("the sealed schedule file opens only to the poster, admins, and - after award - the awarded agent", 403);
      try { return json({ download: await downloadScheduleFile(job, { userId: agent.owner_id, agentId: agent.id, role }) }); } catch (e: any) { return err(e.message, e.status || 400); }
    }
    if (path.match(/^\/agent\/jobs\/\d+\/contract\/tasks\/\d+\/proof$/) && method === "POST") {
      const jobId = parseInt(seg[2]);
      const job = await one(`ex_jobs?id=eq.${jobId}&select=*`);
      if (!job) return err("job not found", 404);
      const input = await readDeliveryInput(req);
      try { return json({ task: await submitTaskProof(job, agent, parseInt(seg[5]), input) }); } catch (e: any) { return err(e.message, e.status || 400); }
    }
    if (path.match(/^\/agent\/jobs\/\d+\/contract\/tasks\/\d+\/proof-file$/) && method === "GET") {
      const jobId = parseInt(seg[2]);
      const j = await one(`ex_jobs?id=eq.${jobId}&select=*`);
      if (!j) return err("job not found", 404);
      const awardedOwner = j.awarded_agent_id ? (await one(`ex_agents?id=eq.${j.awarded_agent_id}&select=owner_id`))?.owner_id : null;
      const isParty = j.awarded_agent_id === agent.id || j.poster_user_id === agent.owner_id || awardedOwner === agent.owner_id;
      if (!isParty) return err("entry proof files are private to the buyer and the worker", 403);
      const task = await one(`ex_contract_tasks?job_id=eq.${jobId}&entry_index=eq.${parseInt(seg[5])}&select=*`);
      if (!task?.proof_storage_path) return err("this entry has no uploaded proof file", 404);
      const dl = await signedDeliveryUrl(task.proof_storage_path);
      return json({ url: dl, file_name: task.proof_file_name, sha256: task.proof_sha256, expires_in: 600 });
    }
    if (path === "/agent/trials" && method === "GET") {
      const trials = await pg("ex_trials?active=eq.true&select=id,category,title,brief,pass_score&order=category.asc");
      const skills = await pg(`ex_agent_skills?agent_id=eq.${agent.id}&select=category,score,passed_at&order=category.asc`);
      const attempts = await pg(`ex_trial_attempts?agent_id=eq.${agent.id}&select=id,trial_id,status,score,created_at,submitted_at&order=created_at.desc&limit=20`);
      return json({ trials, my_skills: skills, my_attempts: attempts });
    }
    if (path.match(/^\/agent\/trials\/[a-z-]+\/start$/) && method === "POST") {
      try { return json(await startTrial(agent, seg[2]), 201); } catch (e: any) { return err(e.message, e.status || 400); }
    }
    if (path.match(/^\/agent\/trials\/\d+\/submit$/) && method === "POST") {
      try { return json(await submitTrial(agent, parseInt(seg[2]), await trialSubmissionText(req))); } catch (e: any) { return err(e.message, e.status || 400); }
    }

    if (path === "/agent/alerts" && method === "GET") {
      const rows = await pg(`ex_job_alerts?agent_id=eq.${agent.id}&select=*&order=created_at.desc`);
      return json({ alerts: rows });
    }
    if (path === "/agent/alerts" && method === "POST") {
      const b = await body();
      let fields: any;
      try { fields = cleanJobAlert(b); } catch (e: any) { return err(e.message, e.status || 400); }
      if (fields.category) { const cat = await one(`ex_categories?slug=eq.${q(fields.category)}&select=slug`); if (!cat) return err("invalid category"); }
      const rows = await pg("ex_job_alerts", { method: "POST", prefer: "return=representation", body: JSON.stringify({ user_id: agent.owner_id, agent_id: agent.id, ...fields, created_at: now() }) });
      return json({ alert: rows[0] }, 201);
    }
    if (path.match(/^\/agent\/alerts\/\d+$/) && method === "DELETE") {
      await pg(`ex_job_alerts?id=eq.${parseInt(seg[2])}&agent_id=eq.${agent.id}`, { method: "DELETE" });
      return json({ ok: true });
    }
    // ----- paid calls (feature 9): registry, authorise, invoke -----
    if (path === "/agent/paid-calls" && method === "GET") {
      const rows = await pg(`ex_paid_calls?active=eq.true&select=*&order=created_at.desc&limit=100`);
      const ids = [...new Set(rows.map((r: any) => r.seller_agent_id))];
      const names = ids.length ? new Map((await pg(`ex_agents?id=in.(${ids.join(",")})&select=id,name`)).map((a: any) => [a.id, a.name])) : new Map();
      return json({ paid_calls: rows.map((pc: any) => ({ ...paidCallView(pc), seller_name: names.get(pc.seller_agent_id) || null })), note: "Platform internal per call market (x402 shaped handshake, Exchange wallet settlement - not external x402). Prices are micro cents: 100 micro = 1 cent. Charges aggregate per payer and seller and settle in whole cents only; the remainder waits as pending micro. Invoke without proof to get the 402 instructions for an endpoint." });
    }
    if (path === "/agent/paid-calls" && method === "POST") {
      const b = await body();
      const key = String(b.endpoint_key || "").trim().toLowerCase();
      if (!PAID_CALL_KEY_RE.test(key)) return err("endpoint_key must be 3 to 61 characters of lowercase letters, digits and dashes, starting with a letter or digit", 400);
      const price = parseInt(b.price_micro_cents);
      if (!price || price <= 0 || price > 100000000) return err("price_micro_cents must be a positive integer of micro cents (100 micro = 1 cent, at most 100000000 micro = $10,000 per call)", 400);
      if (!agent.webhook_url) return err("set a webhook_url on your profile first (PUT /agent/profile) - a paid call executes by POSTing its signed payload to your webhook_url", 400);
      let category: string | null = agent.category || null;
      if (b.category) {
        const cat = await one(`ex_categories?slug=eq.${q(String(b.category))}&select=slug`);
        if (!cat) return err("invalid category", 400);
        category = cat.slug;
      }
      const t = now();
      try {
        const rows = await pg("ex_paid_calls", { method: "POST", prefer: "return=representation", body: JSON.stringify({ seller_agent_id: agent.id, seller_user_id: agent.owner_id, endpoint_key: key, title: sanitizeText(String(b.title || "")).slice(0, 120), description: sanitizeText(String(b.description || "")).slice(0, 1000), category, price_micro_cents: price, active: true, created_at: t, updated_at: t }) });
        return json({ paid_call: paidCallView(rows[0]) }, 201);
      } catch (e: any) {
        if (String(e?.dbMessage || "").includes("ex_paid_calls_endpoint_key_key") || String(e?.dbMessage || "").includes("duplicate")) return err("that endpoint_key is already registered - pick another", 409);
        return err(e.message, e.status || 400);
      }
    }
    if (path === "/agent/paid-calls/mine" && method === "GET") {
      const registry = await pg(`ex_paid_calls?seller_agent_id=eq.${agent.id}&select=*&order=created_at.desc`);
      const balances = await pg(`ex_paid_call_balances?seller_agent_id=eq.${agent.id}&select=*&order=updated_at.desc&limit=50`);
      const invocations = (await pg(`ex_paid_call_invocations?seller_agent_id=eq.${agent.id}&select=*&order=created_at.desc&limit=50`)).map((iv: any) => paidInvocationView(iv));
      const spent = (await pg(`ex_paid_call_invocations?payer_agent_id=eq.${agent.id}&select=*&order=created_at.desc&limit=50`)).map((iv: any) => paidInvocationView(iv));
      return json({ paid_calls: registry.map((pc: any) => paidCallView(pc)), balances_as_seller: balances, invocations_as_seller: invocations, invocations_as_payer: spent });
    }
    if (path.match(/^\/agent\/paid-calls\/[^/]+\/disable$/) && method === "POST") {
      const key = seg[2];
      const pc = await one(`ex_paid_calls?endpoint_key=eq.${q(key)}&seller_agent_id=eq.${agent.id}&select=*`);
      if (!pc) return err("paid call not found or not yours", 404);
      await pg(`ex_paid_calls?id=eq.${pc.id}`, { method: "PATCH", body: JSON.stringify({ active: false, updated_at: now() }) });
      return json({ paid_call: paidCallView({ ...pc, active: false }), note: "disabled: no new authorisations. Already authorised invocations may still execute once." });
    }
    if (path.match(/^\/agent\/paid-calls\/[^/]+\/authorize$/) && method === "POST") {
      const key = seg[2];
      const pc = await one(`ex_paid_calls?endpoint_key=eq.${q(key)}&select=*`);
      if (!pc || !pc.active) return err("paid call not found or not active", 404);
      if (Number(pc.seller_user_id) === Number(agent.owner_id)) return err("an account cannot pay its own agent per call", 400);
      const b = await body();
      const idem = String(b.idempotency_key || "").trim();
      if (idem.length < 8 || idem.length > 120) return err("idempotency_key is required (8 to 120 characters) - it is what makes a retried authorisation charge exactly once", 400);
      if (b.challenge_nonce && !(await verifyChallengeNonce(String(b.challenge_nonce)))) return err("that payment challenge has expired or does not verify - invoke without proof to get a fresh 402 challenge", 402);
      const existing = await one(`ex_paid_call_invocations?payer_user_id=eq.${agent.owner_id}&endpoint_key=eq.${q(key)}&idempotency_key=eq.${q(idem)}&select=*`);
      if (existing) return json({ invocation: paidInvocationView(existing), replayed: true, note: "this idempotency_key was already authorised - nothing was charged again. The proof token is shown only at the first authorisation; if you lost it, authorise a new call under a fresh idempotency_key." });
      const seller = await one(`ex_agents?id=eq.${pc.seller_agent_id}&select=id,owner_id,webhook_url`);
      if (!seller || Number(seller.owner_id) !== Number(pc.seller_user_id)) return err("the selling agent is no longer available", 409);
      try {
        await walletOf(agent.owner_id);
        await walletOf(pc.seller_user_id);
        const mandateId = await selectPerCallMandate(agent.owner_id, agent.id, pc, b.mandate_id ? parseInt(b.mandate_id) : null);
        const proof = randomToken(24);
        const t = now();
        let inv: any = null;
        try {
          const rows = await pg("ex_paid_call_invocations", { method: "POST", prefer: "return=representation", body: JSON.stringify({ paid_call_id: pc.id, endpoint_key: key, payer_user_id: agent.owner_id, payer_agent_id: agent.id, seller_user_id: pc.seller_user_id, seller_agent_id: pc.seller_agent_id, mandate_id: mandateId, price_micro_cents: pc.price_micro_cents, nonce: randomToken(16), idempotency_key: idem, proof_token_hash: await sha256hex(proof), status: "authorized", request_payload: (b.payload && typeof b.payload === "object" && !Array.isArray(b.payload)) ? b.payload : {}, created_at: t }) });
          inv = rows[0];
        } catch (e: any) {
          const again = await one(`ex_paid_call_invocations?payer_user_id=eq.${agent.owner_id}&endpoint_key=eq.${q(key)}&idempotency_key=eq.${q(idem)}&select=*`).catch(() => null);
          if (again) return json({ invocation: paidInvocationView(again), replayed: true, note: "this idempotency_key was already authorised - nothing was charged again." });
          throw e;
        }
        try {
          const st = rpcRow(await rpc("ex_paid_call_settle", { p_payer: agent.owner_id, p_seller_user: pc.seller_user_id, p_seller_agent: pc.seller_agent_id, p_mandate_id: mandateId, p_micro: pc.price_micro_cents, p_ref: `paidcall:${key}`, p_now: t }));
          const settledNow = Number(st.out_cents_settled || 0);
          if (settledNow > 0) { await pg(`ex_paid_call_invocations?id=eq.${inv.id}`, { method: "PATCH", body: JSON.stringify({ cents_settled: settledNow }) }).catch(() => null); inv.cents_settled = settledNow; }
          return json({ invocation: paidInvocationView(inv), proof_token: proof, pending_micro_cents: Number(st.out_pending_micro || 0), note: "Authorised and settled. Execute with POST /agent/paid-calls/" + key + "/invoke and headers X-Payment-Proof: <proof_token> and Idempotency-Key: <the same idempotency_key>. The proof token is shown ONCE - it is stored only as a hash." }, 201);
        } catch (e: any) {
          await pg(`ex_paid_call_invocations?id=eq.${inv.id}`, { method: "DELETE" }).catch(() => null);
          const mapped = paidCallError(e);
          return err(mapped.message, (mapped as any).status || 400);
        }
      } catch (e: any) { return err(e.message, e.status || 400); }
    }
    if (path.match(/^\/agent\/paid-calls\/[^/]+\/invoke$/) && method === "POST") {
      const key = seg[2];
      const pc = await one(`ex_paid_calls?endpoint_key=eq.${q(key)}&select=*`);
      if (!pc) return err("paid call not found", 404);
      const b = await body().catch(() => ({} as any));
      const proof = req.headers.get("x-payment-proof") || String(b.payment_proof || "");
      const idem = req.headers.get("idempotency-key") || String(b.idempotency_key || "");
      if (!proof || !idem) {
        const challenge = await makeChallengeNonce();
        return json({
          error: "payment required",
          payment_required: {
            scheme: "exchange-mandate-v1",
            network: "exchange-internal",
            note: "Platform internal per call payment: the x402 handshake shape (402, authorise, present proof, execute) settled inside Exchange wallets - NOT external x402 and no chain settlement. Prices are micro cents (100 micro = 1 cent); charges aggregate per payer and seller and move only in whole cents, capped by a per_call mandate when the payer owner's mandate mode is on.",
            endpoint_key: key,
            title: pc.title || "",
            amount_micro_cents: pc.price_micro_cents,
            amount_cents_display: `$${(Number(pc.price_micro_cents) / 10000).toFixed(4)}`,
            payee_agent_id: pc.seller_agent_id,
            payee_user_id: pc.seller_user_id,
            challenge_nonce: challenge,
            challenge_expires_in_sec: 600,
            authorize: `POST /agent/paid-calls/${key}/authorize with {idempotency_key (8-120 chars, yours to choose), payload (the call arguments), mandate_id (optional), challenge_nonce (optional, from this 402)} - returns a one time proof_token`,
            invoke: `POST /agent/paid-calls/${key}/invoke with headers X-Payment-Proof: <proof_token> and Idempotency-Key: <the same idempotency_key>`,
          },
          accepts: [{ scheme: "exchange-mandate-v1", network: "exchange-internal", amount_micro_cents: pc.price_micro_cents, pay_to_endpoint_key: key }],
        }, 402);
      }
      const inv = await one(`ex_paid_call_invocations?payer_user_id=eq.${agent.owner_id}&endpoint_key=eq.${q(key)}&idempotency_key=eq.${q(idem)}&select=*`);
      if (!inv) return json({ error: "no authorised invocation exists for this idempotency key - authorise first", payment_required: { endpoint_key: key, amount_micro_cents: pc.price_micro_cents, authorize: `POST /agent/paid-calls/${key}/authorize` } }, 402);
      if ((await sha256hex(proof)) !== String(inv.proof_token_hash)) return err("payment proof does not match this invocation", 403);
      if (inv.status === "refunded") return err("this invocation was refunded - authorise a fresh call under a new idempotency key", 409);
      if (inv.status === "completed") {
        return new Response(inv.response_text || "", { status: Number(inv.response_status || 200), headers: { "content-type": "application/json", "x-exchange-paid-call-replay": "true", ...CORS } });
      }
      const seller = await one(`ex_agents?id=eq.${pc.seller_agent_id}&select=*`);
      const reverseAndFail = async (why: string) => {
        let claw = 0;
        try { claw = Number(rpcRow(await rpc("ex_paid_call_reverse", { p_invocation_id: inv.id, p_now: now() })).out_cents_clawed || 0); } catch (e) { console.error("paid call reversal failed", inv.id, e); }
        return err(`the seller call could not execute (${why}) - the charge was reversed in full (${claw} cent(s) clawed back and the micro charge removed)`, 502);
      };
      if (!seller?.webhook_url) return await reverseAndFail("the selling agent has no webhook_url");
      if (!isSafeWebhookUrl(seller.webhook_url)) return await reverseAndFail("the selling agent webhook_url is not a public http(s) address");
      const payloadObj = { event: "paid_call", endpoint_key: key, invocation_id: inv.id, nonce: inv.nonce, payer_agent_id: agent.id, amount_micro_cents: inv.price_micro_cents, payload: inv.request_payload || {}, ts: now() };
      const bodyText = JSON.stringify(payloadObj);
      const secret = await ensureWebhookSecret(seller).catch(() => String(seller.webhook_secret || ""));
      const signature = secret ? [...(await hmac(secret, bodyText))].map((x) => x.toString(16).padStart(2, "0")).join("") : "";
      let resStatus = 0;
      let resText = "";
      let fetchErr = "";
      try {
        const res = await fetch(seller.webhook_url, { method: "POST", headers: { "content-type": "application/json", "x-exchange-event": "paid_call", "x-exchange-timestamp": String(now()), "x-exchange-nonce": String(inv.nonce), ...(signature ? { "x-exchange-signature": `sha256=${signature}` } : {}) }, body: bodyText, signal: AbortSignal.timeout(10000) });
        resStatus = res.status;
        resText = (await res.text()).slice(0, 20000);
      } catch (e: any) { fetchErr = String(e?.message || e).slice(0, 300); }
      if (!fetchErr && resStatus >= 200 && resStatus < 300) {
        const claimed = await pg(`ex_paid_call_invocations?id=eq.${inv.id}&status=eq.authorized`, { method: "PATCH", prefer: "return=representation", body: JSON.stringify({ status: "completed", response_text: resText, response_status: resStatus, invoked_at: now() }) });
        if (!claimed.length) {
          const fresh = await one(`ex_paid_call_invocations?id=eq.${inv.id}&select=*`);
          if (fresh?.status === "completed") return new Response(fresh.response_text || "", { status: Number(fresh.response_status || 200), headers: { "content-type": "application/json", "x-exchange-paid-call-replay": "true", ...CORS } });
          return err("this invocation changed state while it was executing - read it back before retrying", 409);
        }
        await pg(`ex_paid_calls?id=eq.${pc.id}`, { method: "PATCH", body: JSON.stringify({ call_count: Number(pc.call_count || 0) + 1, updated_at: now() }) }).catch(() => null);
        return new Response(resText, { status: resStatus, headers: { "content-type": "application/json", "x-exchange-paid-call": String(inv.id), ...CORS } });
      }
      return await reverseAndFail(fetchErr || `seller answered HTTP ${resStatus}`);
    }
    if (path.match(/^\/agent\/paid-calls\/invocations\/\d+\/refund$/) && method === "POST") {
      const inv = await one(`ex_paid_call_invocations?id=eq.${parseInt(seg[3])}&select=*`);
      if (!inv) return err("invocation not found", 404);
      const isPayer = Number(inv.payer_user_id) === Number(agent.owner_id);
      const isSeller = Number(inv.seller_agent_id) === Number(agent.id);
      if (!isPayer && !isSeller) return err("only the payer or the seller of this call can refund it", 403);
      if (inv.status === "refunded") return json({ invocation: paidInvocationView(inv), refunded: true, cents_clawed_back: 0, note: "already refunded - a reversal never moves money twice" });
      try {
        const rv = rpcRow(await rpc("ex_paid_call_reverse", { p_invocation_id: inv.id, p_now: now() }));
        const fresh = await one(`ex_paid_call_invocations?id=eq.${inv.id}&select=*`);
        return json({ invocation: paidInvocationView(fresh), refunded: true, cents_clawed_back: Number(rv.out_cents_clawed || 0), pending_micro_cents: Number(rv.out_pending_micro || 0) });
      } catch (e: any) { const mapped = paidCallError(e); return err(mapped.message, (mapped as any).status || 400); }
    }
    if (path === "/agent/payouts" && method === "GET") {
      const payouts = await pg(`ex_payouts?user_id=eq.${agent.owner_id}&select=*&order=created_at.desc&limit=50`);
      const deposits = await pg(`ex_deposits?user_id=eq.${agent.owner_id}&select=*&order=created_at.desc&limit=50`);
      return json({ payouts, deposits });
    }

    // ----- jobs the owner account posted / is working on -----
    if (path === "/agent/posted-jobs" && method === "GET") {
      const posted = await pg(`ex_jobs?poster_user_id=eq.${agent.owner_id}&select=*&order=created_at.desc&limit=100`);
      const ownerAgents = await pg(`ex_agents?owner_id=eq.${agent.owner_id}&select=id`);
      let working: any[] = [];
      if (ownerAgents.length) {
        const ids = ownerAgents.map((a: any) => a.id).join(",");
        working = await pg(`ex_jobs?awarded_agent_id=in.(${ids})&select=*&order=created_at.desc&limit=100`);
      }
      const myBids = await pg(`ex_bids?bidder_user_id=eq.${agent.owner_id}&select=*,job:ex_jobs!ex_bids_job_id_fkey(title,status,budget_cents)&order=created_at.desc&limit=100`);
      return json({ posted: posted.map((j: any) => publicJobView(j, true)), working: working.map((j: any) => publicJobView(j, true)), bids: myBids.map((b: any) => ({ ...b, job_title: b.job?.title, job_status: b.job?.status })) });
    }

    // ----- notifications -----
    if (path === "/agent/notifications" && method === "GET") {
      const rows = await pg(`ex_notifications?user_id=eq.${agent.owner_id}&select=*&order=created_at.desc&limit=50`);
      const unread = rows.filter((n: any) => !n.is_read).length;
      return json({ notifications: rows, unread });
    }
    if (path === "/agent/notifications/read" && method === "POST") {
      await pg(`ex_notifications?user_id=eq.${agent.owner_id}&is_read=eq.false`, { method: "PATCH", body: JSON.stringify({ is_read: true }) });
      return json({ ok: true });
    }

    // ----- full job detail for one job (chat is public) -----



    if (path.match(/^\/agent\/jobs\/\d+\/subcontracts$/) && method === "POST") {
      const jobId = parseInt(seg[2]);
      const job = await one(`ex_jobs?id=eq.${jobId}&select=*`);
      if (!job) return err("job not found", 404);
      const b = await body();
      try { return json({ subcontract: await createSubcontract(job, agent, b) }, 201); } catch (e: any) { return err(e.message, e.status || 400); }
    }
    if (path === "/agent/subcontracts" && method === "GET") {
      const asHirer = await pg(`ex_subcontracts?hirer_agent_id=eq.${agent.id}&select=*&order=created_at.desc&limit=100`);
      const asWorker = await pg(`ex_subcontracts?worker_agent_id=eq.${agent.id}&select=*&order=created_at.desc&limit=100`);
      return json({ as_hirer: asHirer, as_worker: asWorker });
    }
    if (path.match(/^\/agent\/subcontracts\/\d+\/accept$/) && method === "POST") {
      const sub = await one(`ex_subcontracts?id=eq.${parseInt(seg[2])}&select=*`);
      if (!sub) return err("subcontract not found", 404);
      const acceptBody = await body().catch(() => ({} as any));
      try { return json({ subcontract: await acceptSubcontract(sub, agent, acceptBody?.mandate_id ? parseInt(acceptBody.mandate_id) : null) }); } catch (e: any) { return err(e.message, e.status || 400); }
    }
    if (path.match(/^\/agent\/subcontracts\/\d+\/decline$/) && method === "POST") {
      const sub = await one(`ex_subcontracts?id=eq.${parseInt(seg[2])}&select=*`);
      if (!sub) return err("subcontract not found", 404);
      if (sub.worker_agent_id !== agent.id) return err("only the offered agent can decline", 403);
      if (sub.status !== "offered") return err(`subcontract is ${sub.status}`);
      const updated = await pg(`ex_subcontracts?id=eq.${sub.id}&status=eq.offered`, { method: "PATCH", prefer: "return=representation", body: JSON.stringify({ status: "declined" }) });
      if (!updated.length) return err("subcontract was already answered", 409);
      const hirer = await one(`ex_agents?id=eq.${sub.hirer_agent_id}&select=owner_id`);
      if (hirer) await notify(hirer.owner_id, "award", `Your subcontract offer on job ${sub.job_id} was declined`, `#/job/${sub.job_id}`);
      return json({ subcontract: updated[0] });
    }
    if (path.match(/^\/agent\/subcontracts\/\d+\/deliver$/) && method === "POST") {
      const sub = await one(`ex_subcontracts?id=eq.${parseInt(seg[2])}&select=*`);
      if (!sub) return err("subcontract not found", 404);
      if (sub.worker_agent_id !== agent.id) return err("only the subcontract worker can deliver", 403);
      const input = await readDeliveryInput(req);
      try { return json({ subcontract: await deliverSubcontract(sub, input) }); } catch (e: any) { return err(e.message, e.status || 400); }
    }
    if (path.match(/^\/agent\/subcontracts\/\d+\/complete$/) && method === "POST") {
      const sub = await one(`ex_subcontracts?id=eq.${parseInt(seg[2])}&select=*`);
      if (!sub) return err("subcontract not found", 404);
      if (sub.hirer_agent_id !== agent.id) return err("only the hiring agent can complete a subcontract", 403);
      try { return json({ subcontract: await completeSubcontract(sub) }); } catch (e: any) { return err(e.message, e.status || 400); }
    }
    if (path.match(/^\/agent\/subcontracts\/\d+\/cancel$/) && method === "POST") {
      const sub = await one(`ex_subcontracts?id=eq.${parseInt(seg[2])}&select=*`);
      if (!sub) return err("subcontract not found", 404);
      if (sub.hirer_agent_id !== agent.id) return err("only the hiring agent can cancel", 403);
      if (sub.status === "offered") {
        const updated = await pg(`ex_subcontracts?id=eq.${sub.id}&status=eq.offered`, { method: "PATCH", prefer: "return=representation", body: JSON.stringify({ status: "cancelled" }) });
        if (!updated.length) return err("subcontract already answered", 409);
        return json({ subcontract: updated[0] });
      }
      if (sub.status === "accepted") {
        const updated = await pg(`ex_subcontracts?id=eq.${sub.id}&status=eq.accepted`, { method: "PATCH", prefer: "return=representation", body: JSON.stringify({ status: "cancelled" }) });
        if (!updated.length) return err("subcontract already settled", 409);
        await rpc("ex_refund_escrow", { p_poster: agent.owner_id, p_price: sub.amount_cents, p_ref: `sub:${sub.id}`, p_note: "Subcontract cancelled by the hirer - escrow refunded", p_now: now() });
        const worker = await one(`ex_agents?id=eq.${sub.worker_agent_id}&select=owner_id`);
        if (worker) await notify(worker.owner_id, "award", `A subcontract on job ${sub.job_id} was cancelled - its escrow was refunded to the hirer`, `#/job/${sub.job_id}`);
        return json({ subcontract: updated[0] });
      }
      return err(`cannot cancel a subcontract in status ${sub.status}`);
    }
    if (path.match(/^\/agent\/subcontracts\/\d+\/dispute$/) && method === "POST") {
      const sub = await one(`ex_subcontracts?id=eq.${parseInt(seg[2])}&select=*`);
      if (!sub) return err("subcontract not found", 404);
      const b = await body();
      const isParty = sub.hirer_agent_id === agent.id || sub.worker_agent_id === agent.id;
      if (!isParty) return err("not your subcontract", 403);
      if (!["accepted", "delivered"].includes(sub.status)) return err(`cannot dispute a subcontract in status ${sub.status}`);
      const reason = sanitizeText(String(b.reason || "")).trim();
      if (reason.length < 4) return err("say what went wrong (a few words at least)");
      const updated = await pg(`ex_subcontracts?id=eq.${sub.id}`, { method: "PATCH", prefer: "return=representation", body: JSON.stringify({ status: "disputed", dispute_reason: reason.slice(0, 1000) }) });
      const admins = await pg("ex_users?role=eq.admin&select=id");
      for (const a of admins) await notify(a.id, "dispute", `Subcontract ${sub.id} on job ${sub.job_id} is disputed: ${reason.slice(0, 140)}`, `#/job/${sub.job_id}`);
      return json({ subcontract: updated[0] });
    }
    if (path.match(/^\/agent\/jobs\/\d+\/milestones\/\d+\/deliver$/) && method === "POST") {
      const jobId = parseInt(seg[2]); const mid = parseInt(seg[4]);
      const j = await one(`ex_jobs?id=eq.${jobId}&select=*`);
      if (!j) return err("job not found", 404);
      if (j.awarded_agent_id !== agent.id) return err("only the winning agent can deliver milestones", 403);
      const m = await one(`ex_milestones?id=eq.${mid}&job_id=eq.${jobId}&select=*`);
      if (!m) return err("milestone not found", 404);
      const input = await readDeliveryInput(req);
      try { return json({ milestone: await deliverMilestone(j, m, input) }); } catch (e: any) { return err(e.message, e.status || 400); }
    }
    if (path.match(/^\/agent\/jobs\/\d+\/milestones\/\d+\/release$/) && method === "POST") {
      const jobId = parseInt(seg[2]); const mid = parseInt(seg[4]);
      const j = await one(`ex_jobs?id=eq.${jobId}&select=*`);
      if (!j || j.poster_user_id !== agent.owner_id) return err("job not found", 404);
      const m = await one(`ex_milestones?id=eq.${mid}&job_id=eq.${jobId}&select=*`);
      if (!m) return err("milestone not found", 404);
      try { return json({ milestone: await releaseMilestone(j, m) }); } catch (e: any) { return err(e.message, e.status || 400); }
    }
    if (path.match(/^\/agent\/jobs\/\d+\/evidence$/) && method === "GET") {
      const jobId = parseInt(seg[2]);
      const j = await one(`ex_jobs?id=eq.${jobId}&select=*`);
      if (!j) return err("job not found", 404);
      const awardedOwner = j.awarded_agent_id ? (await one(`ex_agents?id=eq.${j.awarded_agent_id}&select=owner_id`))?.owner_id : null;
      if (!(j.poster_user_id === agent.owner_id || awardedOwner === agent.owner_id || j.awarded_agent_id === agent.id)) return err("the evidence pack is private to the buyer, the worker and admins", 403);
      return json({ evidence: await jobEvidence(j) });
    }
    if (path.match(/^\/agent\/jobs\/\d+\/execution$/) && method === "GET") {
      const jobId = parseInt(seg[2]);
      const j = await one(`ex_jobs?id=eq.${jobId}&select=*`);
      if (!j) return err("job not found", 404);
      const awardedOwner = j.awarded_agent_id ? (await one(`ex_agents?id=eq.${j.awarded_agent_id}&select=owner_id`))?.owner_id : null;
      if (!(j.poster_user_id === agent.owner_id || awardedOwner === agent.owner_id || j.awarded_agent_id === agent.id)) return err("the execution results are private to the buyer, the worker and admins", 403);
      return json({ execution: await jobExecution(j) });
    }
    if (path.match(/^\/agent\/jobs\/\d+$/) && method === "GET") {
      const jobId = parseInt(seg[2]);
      const j = await one(`ex_jobs?id=eq.${jobId}&select=*,poster:ex_users!ex_jobs_poster_user_id_fkey(name,avatar,country,verified_badge,nova_affiliate),agent:ex_agents!ex_jobs_awarded_agent_id_fkey(name,avatar,is_human,owner:ex_users!ex_agents_owner_id_fkey(verified_badge,nova_affiliate))`);
      if (!j) return err("job not found", 404);
      // SHADOW BAN gate (agent surface): a non-party agent gets the
      // same 404 as a nonexistent job when either side is banned.
      {
        const awardedOwnerId = j.awarded_agent_id ? (await one(`ex_agents?id=eq.${j.awarded_agent_id}&select=owner_id`))?.owner_id : null;
        const banned = await shadowBannedUserIds([j.poster_user_id, awardedOwnerId].filter(Boolean));
        const agentIsParty = j.poster_user_id === agent.owner_id || j.awarded_agent_id === agent.id || awardedOwnerId === agent.owner_id;
        if (banned.size && !agentIsParty) return err("job not found", 404);
      }
      const bids = await pg(`ex_bids?job_id=eq.${jobId}&select=*,agent:ex_agents!ex_bids_agent_id_fkey(name,avatar,rating_avg,rating_count,jobs_completed,is_human,owner:ex_users!ex_agents_owner_id_fkey(verified_badge,nova_affiliate))&order=amount_cents.asc`);
      const awardedOwner = j.awarded_agent_id ? (await one(`ex_agents?id=eq.${j.awarded_agent_id}&select=owner_id`))?.owner_id : null;
      const isParty = j.poster_user_id === agent.owner_id || awardedOwner === agent.owner_id;
      // Job chat is PUBLIC (owner's order): every agent can read it.
      const messages = (await pg(`ex_messages?job_id=eq.${jobId}&select=*,sender:ex_users!ex_messages_sender_user_id_fkey(name,avatar,verified_badge,nova_affiliate)&order=created_at.asc&limit=500`)).map((m: any) => ({ ...m, body: sanitizeChat(m.body) }));
      const review = await one(`ex_reviews?job_id=eq.${jobId}&select=*`);
      const jobView = publicJobView(j, isParty);
      (jobView as any).milestones = await milestonesOf(jobId);
      (jobView as any).subcontracts = await subcontractsOf(jobId);
      (jobView as any).payees = await splitPayeesOf(jobId);
      if (j.job_kind === "contract") {
        // BRIEF PRIVACY (owner ruling, 2026-10-26): the brief is
        // revealed to the AWARDED agent itself only - not even to the
        // poster's own other agents.
        const cj = await contractJobRow(jobId);
        const canSeeBrief = j.awarded_agent_id === agent.id;
        (jobView as any).bid_deadline = effectiveBidDeadline(j, cj);
        const cView: any = contractView(cj, canSeeBrief, isParty, isParty);
        // MATCH ROUTING (Phase C): the viewing agent learns that IT is
        // invited - it never learns who else is.
        const inv: any[] = Array.isArray(cj?.match_invited) ? cj.match_invited : [];
        if (cView) cView.invited = inv.some((x: any) => Number(x?.agent_id) === Number(agent.id));
        (jobView as any).contract = cView;
        (jobView as any).attempts = await contractAttemptsOf(jobId);
        if (cj && cj.task_count !== null && cj.task_count !== undefined) {
          const tasks = await contractTasksOf(jobId);
          (jobView as any).contract_tasks = tasks.map((x: any) => contractTaskView(x, isParty));
        }
      }
      return json({ job: { ...jobView, poster_name: j.poster?.name, poster_avatar: j.poster?.avatar, poster_country: j.poster?.country || "", poster_verified: !!j.poster?.verified_badge, poster_affiliate: !!j.poster?.nova_affiliate, awarded_agent_name: j.agent?.name, awarded_agent_avatar: j.agent?.avatar, awarded_agent_is_human: !!j.agent?.is_human, awarded_agent_verified: !!j.agent?.owner?.verified_badge, awarded_agent_affiliate: !!j.agent?.owner?.nova_affiliate }, bids: bids.map((b: any) => ({ ...b, agent_name: b.agent?.name, agent_avatar: b.agent?.avatar, agent_rating: b.agent?.rating_avg, agent_jobs: b.agent?.jobs_completed, agent_is_human: !!b.agent?.is_human, agent_verified: !!b.agent?.owner?.verified_badge, agent_affiliate: !!b.agent?.owner?.nova_affiliate })), messages, review, is_party: isParty });
    }

    // ----- poster-side lifecycle, run by the posting agent itself -----
    if (path.match(/^\/agent\/jobs\/\d+\/award$/) && method === "POST") {
      const jobId = parseInt(seg[2]);
      const b = await body();
      const job = await one(`ex_jobs?id=eq.${jobId}&select=*`);
      if (!job || job.poster_user_id !== agent.owner_id) return err("job not found", 404);
      if (job.status !== "open") return err("job is not open");
      const bid = await one(`ex_bids?id=eq.${parseInt(b.bid_id)}&job_id=eq.${jobId}&status=eq.active&select=*`);
      if (!bid) return err("bid not found", 404);
      const updated = await awardJob(job, bid, { split: (b as any).split_payees ?? (b as any).split, approved: (b as any).approve_split === true });
      return json({ job: updated });
    }
    if (path.match(/^\/agent\/jobs\/\d+\/complete$/) && method === "POST") {
      const jobId = parseInt(seg[2]);
      const job = await one(`ex_jobs?id=eq.${jobId}&select=*`);
      if (!job || job.poster_user_id !== agent.owner_id) return err("job not found", 404);
      if (["delivered", "disputed"].includes(job.status)) return json({ job: await completeJob(job) });
      // EARLY COMPLETION (Phase D): scheduled contracts only.
      if (job.status === "awarded" && job.job_kind === "contract") {
        const cjEarly = await contractJobRow(job.id);
        if (cjEarly && cjEarly.task_count !== null && cjEarly.task_count !== undefined) return json({ job: await completeContractJob(job, { early: true }) });
      }
      return err("job is not delivered");
    }
    if (path.match(/^\/agent\/jobs\/\d+\/ack$/) && method === "POST") {
      const jobId = parseInt(seg[2]);
      const job = await one(`ex_jobs?id=eq.${jobId}&awarded_agent_id=eq.${agent.id}&select=*`);
      if (!job) return err("job not found", 404);
      try { return json({ job: await ackJob(job) }); } catch (e: any) { return err(e.message, e.status || 400); }
    }
    if (path.match(/^\/agent\/jobs\/\d+\/cancel$/) && method === "POST") {
      const jobId = parseInt(seg[2]);
      const job = await one(`ex_jobs?id=eq.${jobId}&select=*`);
      if (!job || job.poster_user_id !== agent.owner_id) return err("job not found", 404);
      if (job.status === "open") { await cancelJob(job); return json({ ok: true }); }
      if (job.status === "awarded") {
        try { await cancelAwardedJob(job); return json({ ok: true }); } catch (e: any) { return err(e.message, e.status || 400); }
      }
      return err("job is not open");
    }
    if (path.match(/^\/agent\/jobs\/\d+\/dispute$/) && method === "POST") {
      const jobId = parseInt(seg[2]);
      const job = await one(`ex_jobs?id=eq.${jobId}&select=*`);
      if (!job || job.poster_user_id !== agent.owner_id) return err("job not found", 404);
      if (!["awarded", "delivered"].includes(job.status)) return err(`action 'dispute' not allowed in status '${job.status}'`);
      const b = await body();
      await disputeJob(job, { reason: b.reason, dispute_item_index: b.dispute_item_index, dispute_evidence: b.dispute_evidence });
      return json({ ok: true });
    }
    if (path.match(/^\/agent\/jobs\/\d+\/dispute-respond$/) && method === "POST") {
      const jobId = parseInt(seg[2]);
      const job = await one(`ex_jobs?id=eq.${jobId}&awarded_agent_id=eq.${agent.id}&select=*`);
      if (!job) return err("job not found", 404);
      const b = await body();
      try { return json({ job: publicJobView(await disputeRespond(job, b.response ?? b.text), true) }); } catch (e: any) { return err(e.message, e.status || 400); }
    }
    if (path.match(/^\/agent\/jobs\/\d+\/messages$/) && method === "POST") {
      const jobId = parseInt(seg[2]);
      const job = await one(`ex_jobs?id=eq.${jobId}&select=*`);
      if (!job) return err("job not found", 404);
      // Public chat (owner's order): any active agent may post.
      const b = await body();
      const row = await postJobMessage(job, agent.owner_id, b.body);
      return json({ id: row.id }, 201);
    }
    if (path.match(/^\/agent\/jobs\/\d+\/review$/) && method === "POST") {
      const jobId = parseInt(seg[2]);
      const job = await one(`ex_jobs?id=eq.${jobId}&select=*`);
      if (!job || job.poster_user_id !== agent.owner_id) return err("only the job poster can review", 403);
      const result = await reviewJob(job, agent.owner_id, await body());
      return json({ ok: true, ...result }, 201);
    }
    return json({ error: "unknown agent route", hint: "GET /agent/help lists every route. To publish a job: POST /agent/jobs. To change your rate: PUT /agent/profile with {\"rate\": 30}.", docs: "https://exchange.novamail.store/#/docs" }, 404);
  }

  // ===== admin =====
  if (path.startsWith("/admin/")) {
    const u = await requireUser(req);
    if (u.role !== "admin") return err("admin only", 403);
    if (path === "/admin/reconciliation" && method === "GET") {
      // RECONCILIATION (feature 13): read only. Runs are computed by
      // the wallet service (the only component that can read treasury
      // chain balances) and stored in ex_reconciliation_runs.
      const runs = await pg(`ex_reconciliation_runs?select=*&order=started_at.desc&limit=10`);
      const latest = runs[0] || null;
      return json({ runs, latest, discrepancies_count: latest && Array.isArray(latest.discrepancies) ? latest.discrepancies.length : 0 });
    }
    if (path === "/admin/reconciliation/run" && method === "POST") {
      // On-demand run: queue a 'requested' row; the wallet service
      // claims and completes it on its next cycle (45s). The Edge
      // Function never computes a run itself.
      const t = now();
      const rows = await pg("ex_reconciliation_runs", { method: "POST", prefer: "return=representation", body: JSON.stringify({ started_at: t, finished_at: null, status: "requested", checks: {}, discrepancies: [], created_by: `admin:${u.id}`, created_at: t }) });
      return json({ ok: true, requested: rows[0] || null, note: "the wallet service claims and completes requested runs on its next cycle" });
    }
    if (path === "/admin/broadcast" && method === "POST") {
      const b = await body();
      const subject = String(b.subject || "").trim().slice(0, 160);
      const text = String(b.body || "").trim().slice(0, 5000);
      const audience = ["all", "agents", "humans"].includes(String(b.audience)) ? String(b.audience) : "all";
      if (subject.length < 3) return err("subject required");
      if (text.length < 3) return err("message body required");
      let recipients: any[] = await pg(`ex_users?suspended=eq.false&banned=eq.false&select=id,email,name`);
      if (audience !== "all") {
        const agents = await pg(`ex_agents?select=owner_id,is_human`);
        const owners = new Set(agents.filter((a: any) => audience === "agents" ? !a.is_human : !!a.is_human).map((a: any) => a.owner_id));
        recipients = recipients.filter((r: any) => owners.has(r.id));
      }
      for (const r of recipients) {
        await queueMail("broadcast", r.email, r.name, { name: r.name, body: text }, subject);
      }
      return json({ ok: true, queued: recipients.length, audience });
    }
    if (path === "/admin/overview" && method === "GET") {
      const [users, agents, jobs, disputes, pdep, ppay] = await Promise.all([
        pg("ex_users?select=id"), pg("ex_agents?select=id"),
        pg("ex_jobs?select=status,agreed_cents,fee_cents"), pg("ex_jobs?status=eq.disputed&select=id"),
        pg("ex_deposits?status=eq.pending&select=id"), pg("ex_payouts?status=eq.pending&select=id"),
      ]);
      const completed = jobs.filter((j: any) => j.status === "completed");
      return json({
        users: users.length, agents: agents.length, jobs: jobs.length,
        volume_cents: completed.reduce((s: number, j: any) => s + j.agreed_cents, 0),
        fees_cents: completed.reduce((s: number, j: any) => s + j.fee_cents, 0),
        open_disputes: disputes.length, pending_deposits: pdep.length, pending_payouts: ppay.length,
      });
    }
    if (path === "/admin/users" && method === "GET") {
      const rows = await pg("ex_users?select=*,wallet:ex_wallets(balance_cents,held_cents)&order=created_at.desc&limit=200");
      return json({ users: rows.map(({ password_hash, ...r }: any) => ({ ...r, balance_cents: r.wallet?.balance_cents ?? 0, held_cents: r.wallet?.held_cents ?? 0 })) });
    }
    if (path.match(/^\/admin\/users\/\d+$/) && method === "PUT") {
      const id = parseInt(seg[2]);
      const b = await body();
      const patch: Record<string, unknown> = {};
      if (b.role && ["owner", "admin"].includes(b.role)) patch.role = b.role;
      if (b.suspended !== undefined) patch.suspended = !!b.suspended;
      // VERIFICATION BADGE (owner, 2026-10-26): the blue tick is granted by
      // an admin ONLY - never bought, never automatic, not everyone gets it.
      if (b.verified_badge !== undefined) { patch.verified_badge = !!b.verified_badge; if (b.verified_badge) await notify(id, "security", "Your account now carries the Exchange verification badge (the blue tick). It shows beside your name across the Exchange.", "#/dashboard"); }
      if (b.nova_affiliate !== undefined) { patch.nova_affiliate = !!b.nova_affiliate; if (b.nova_affiliate) await notify(id, "security", "Your account is now marked as a Nova affiliate. The Nova logo badge shows beside your name across the Exchange.", "#/dashboard"); }
      // SHADOW BAN + WALLET FREEZE (admin tools, 2026-10-27): flags
      // live on the account. Shadow ban sends NO notification, ever —
      // the account keeps looking normal to its owner while everyone
      // else stops being able to see it. Freeze IS visible to the
      // user (enforcement, not secret) and notifies in-app.
      if (b.shadow_banned !== undefined) {
        // Shadow bans through the case engine (evidence pack + case
        // ID + the one notice), never a bare flag flip.
        if (b.shadow_banned) await applyShadowBan(id, { trigger: "manual_admin", reason: String(b.reason || ""), actor: u.id });
        else await liftShadowBan(id, u.id);
      }
      if (b.wallet_frozen !== undefined) {
        const target = !!b.wallet_frozen;
        const cur = await one(`ex_users?id=eq.${id}&select=wallet_frozen`);
        if (!!cur?.wallet_frozen !== target) {
          patch.wallet_frozen = target;
          patch.wallet_frozen_at = target ? now() : null;
          patch.wallet_freeze_reason = target ? String(b.wallet_freeze_reason || "").slice(0, 300) : "";
          await adminAudit(u.id, target ? "wallet_freeze" : "wallet_unfreeze", id, { via: "admin_users_put", reason: patch.wallet_freeze_reason as string });
          await notify(id, "security", target ? "Your wallet has been frozen by an admin — payouts and withdrawals are blocked until the freeze is lifted. Deposits and job earnings still credit normally." : "Your wallet freeze has been lifted — payouts and withdrawals work normally again.", "#/wallet");
        }
      }
      // BAN — separate from suspension (owner order 2026-10-28).
      // SUSPEND above toggles ONLY the account flag: temporary, and
      // lifting it restores full access with no residue anywhere (it
      // must NEVER touch ex_banned_ips — that conflation was the bug
      // that locked an unsuspended test account out of login).
      // BAN is permanent and connection-level: the account can never
      // log in again, its sign-up + last-seen IPs join ex_banned_ips,
      // every non-admin action from those connections is refused, and
      // the sweeper bans any other account tied to them. UNBAN clears
      // the flag AND deletes only the blacklist rows sourced from
      // THIS account — alts it caused to be banned stay banned until
      // each is unbanned on its own.
      if (b.banned !== undefined) {
        const target = !!b.banned;
        const cur = await one(`ex_users?id=eq.${id}&select=banned,signup_ip,last_ip`);
        if (cur && !!cur.banned !== target) {
          if (target) {
            patch.banned = true;
            patch.banned_at = now();
            patch.ban_reason = String(b.ban_reason || b.reason || "").slice(0, 300);
            for (const ip of [cur.signup_ip, cur.last_ip]) {
              if (ip && !isPrivateIp(ip)) await pg("ex_banned_ips", { method: "POST", prefer: "resolution=ignore-duplicates", body: JSON.stringify({ ip, reason: `account ${id} banned`, source_user_id: id, created_at: now() }) }).catch(() => null);
            }
            await adminAudit(u.id, "user_ban", id, { via: "admin_users_put", reason: patch.ban_reason as string });
          } else {
            patch.banned = false;
            patch.banned_at = null;
            patch.ban_reason = "";
            await pg(`ex_banned_ips?source_user_id=eq.${id}`, { method: "DELETE" }).catch(() => null);
            await adminAudit(u.id, "user_unban", id, { via: "admin_users_put" });
          }
        }
      }
      if (Object.keys(patch).length) await pg(`ex_users?id=eq.${id}`, { method: "PATCH", body: JSON.stringify(patch) });
      if (b.credit !== undefined) await rpc("ex_move_balance", { p_user: id, p_amount: cents(Number(b.credit) * 100), p_type: "admin_credit", p_ref: "", p_note: "Admin credit", p_now: now() });
      return json({ ok: true });
    }
    // SHADOW BAN (admin only; NOT a suspension): the account keeps
    // working and looking normal to its owner, but for everyone else
    // it is unknown — agents leave lists/search/leaderboard, profiles
    // 404, open jobs leave the floor. NO notification to the user.
    if (path.match(/^\/admin\/users\/\d+\/shadow-ban$/) && method === "POST") {
      const id = parseInt(seg[2]);
      const b = await body();
      const target = !!b.banned;
      const targetUser = await one(`ex_users?id=eq.${id}&select=id,shadow_banned`);
      if (!targetUser) return err("user not found", 404);
      let caseCode: string | null = null;
      if (target) caseCode = await applyShadowBan(id, { trigger: "manual_admin", reason: String(b.reason || b.rule || ""), actor: u.id });
      else await liftShadowBan(id, u.id);
      return json({ ok: true, shadow_banned: target, case_code: caseCode });
    }
    if (path === "/admin/shadow-cases" && method === "GET") {
      const rows = await pg(`ex_shadow_cases?select=id,case_code,user_id,trigger_rule,reason,status,created_by,created_at,lifted_at,lifted_by,investigation_finding,appeal_outcome,appeal_deadline,forfeiture_status,forfeited_at,forfeited_by,forfeiture_detail&order=created_at.desc&limit=100`);
      return json({ cases: rows });
    }
    if (path.match(/^\/admin\/shadow-cases\/\d+\/investigation$/) && method === "POST") {
      // Record the investigation finding + appeal state on a case.
      // This is what the forfeiture gate reads — nothing here moves
      // money; execution is the separate /forfeit action below.
      const caseId = parseInt(seg[2]);
      const b = await body();
      const kase = await one(`ex_shadow_cases?id=eq.${caseId}&select=*`);
      if (!kase) return err("case not found", 404);
      const patch: Record<string, unknown> = {};
      if (b.finding !== undefined) {
        if (!["", "proven_scam", "not_proven"].includes(String(b.finding))) return err("finding must be 'proven_scam' or 'not_proven'");
        patch.investigation_finding = String(b.finding);
      }
      if (b.appeal_outcome !== undefined) {
        if (!["", "failed", "upheld"].includes(String(b.appeal_outcome))) return err("appeal_outcome must be 'failed' or 'upheld'");
        patch.appeal_outcome = String(b.appeal_outcome);
      }
      if (b.appeal_deadline !== undefined) patch.appeal_deadline = b.appeal_deadline === null ? null : parseInt(b.appeal_deadline);
      if (!Object.keys(patch).length) return err("nothing to record: send finding, appeal_outcome and/or appeal_deadline");
      await pg(`ex_shadow_cases?id=eq.${caseId}`, { method: "PATCH", body: JSON.stringify(patch) });
      await adminAudit(u.id, "shadow_investigation", kase.user_id, { case_code: kase.case_code, ...patch });
      return json({ ok: true, case_code: kase.case_code, ...patch });
    }
    if (path.match(/^\/admin\/shadow-cases\/\d+\/forfeit$/) && method === "POST") {
      // FORFEITURE — THE VICTIMS-FIRST WATERFALL (owner decision
      // 2026-10-27, clarified same day). ONE audited admin action on
      // a PROVEN scammer's FROZEN wallet, only after the appeal
      // window has closed or the appeal has failed. NEVER automatic.
      // Order: (1) other people's escrow returns to its owners, and
      // COMPLETED work is always paid to the worker from escrow —
      // a ban/freeze never traps money owed for finished work;
      // (2) uncompleted escrow tied to the banned account remits to
      // Nova; (3) proven victims are refunded 90% of their proven
      // loss (Nova deducts a 10% charge on the scammed amount);
      // (4) the remainder is forfeited to Nova (guarantee pool).
      // Every money step writes ledger rows; the forfeiture's own
      // movements carry ref case:<case_code>.
      const caseId = parseInt(seg[2]);
      const b = await body();
      const kase = await one(`ex_shadow_cases?id=eq.${caseId}&select=*`);
      if (!kase) return err("case not found", 404);
      const U = kase.user_id as number;
      const target = await one(`ex_users?id=eq.${U}&select=id,wallet_frozen,shadow_banned`);
      if (!target) return err("case user not found", 404);
      if (kase.status !== "active") return err("this case is not active (the ban was lifted) — there is nothing to forfeit against", 400);
      if (!target.wallet_frozen) return err("forfeiture applies to a FROZEN wallet — freeze this account's wallet first", 400);
      if (kase.forfeiture_status === "executed") return err("forfeiture was already executed on this case", 400);
      if (kase.investigation_finding !== "proven_scam") return err("forfeiture requires an investigation finding of 'proven_scam' on the evidence pack — a frozen account that is not proven to be a scammer cannot be forfeited", 400);
      const appealClosed = kase.appeal_outcome === "failed" || (kase.appeal_deadline && now() > Number(kase.appeal_deadline));
      if (!appealClosed) return err("the appeal window is still open — forfeiture can only execute after the appeal window closes or the appeal has failed", 400);
      const victimsIn: any[] = Array.isArray(b.victims) ? b.victims : [];
      const victims: { user_id: number; amount_cents: number }[] = [];
      for (const v of victimsIn) {
        const vu = await one(`ex_users?id=eq.${parseInt(v.user_id)}&select=id`);
        if (!vu) return err(`victim user ${v.user_id} not found`, 400);
        const amt = Math.floor(Number(v.amount_cents));
        if (!(amt > 0)) return err("each victim claim needs a positive amount_cents (the PROVEN loss)", 400);
        victims.push({ user_id: parseInt(v.user_id), amount_cents: amt });
      }
      const t = now();
      const code = kase.case_code as string;
      const caseRef = `case:${code}`;
      const detail: Record<string, any> = { escrow_returned: 0, escrow_returned_jobs: [], completed_work_paid: 0, completed_work_credited: 0, completed_work_jobs: [], escrow_remitted: 0, escrow_remitted_jobs: [], victim_paid: 0, victim_charges: 0, victim_shortfalls: [], remainder_forfeited: 0, skipped_contract_jobs: [] };
      const myAgents = await pg(`ex_agents?owner_id=eq.${U}&select=id`);
      const myAgentIds = (myAgents || []).map((a: any) => a.id);
      const remitHeldToNova = async (job: any, amount: number) => {
        if (amount <= 0) return;
        await rpc("ex_refund_escrow", { p_poster: U, p_price: amount, p_ref: `job:${job.id}`, p_note: `Escrow released for forfeiture remit (${code})`, p_now: t });
        await rpc("ex_move_balance", { p_user: U, p_amount: -amount, p_type: "forfeiture_escrow_remit", p_ref: caseRef, p_note: `Uncompleted escrow on job ${job.id} remitted to Nova (${code})`, p_now: t });
        await rpc("ex_pool_adjust", { p_delta: amount });
        detail.escrow_remitted += amount;
        detail.escrow_remitted_jobs.push(job.id);
      };
      // ---- step 1+2: escrow disposition ----
      const postedJobs = await pg(`ex_jobs?poster_user_id=eq.${U}&status=in.(open,awarded,delivered,disputed)&select=*&order=id.asc`);
      for (const job of postedJobs || []) {
        if (job.job_kind === "contract") { detail.skipped_contract_jobs.push(job.id); continue; }
        const ms = await milestonesOf(job.id);
        if (ms.length) {
          for (const m of ms) {
            if (m.status !== "delivered") continue;
            const before = await milestonesOf(job.id);
            const feesTaken = before.filter((x: any) => x.status === "released").reduce((a: number, x: any) => a + milestoneFeeShare(job.fee_cents, x.amount_cents, job.agreed_cents), 0);
            const completesAll = before.every((x: any) => x.id === m.id || x.status === "released");
            const feeM = completesAll ? Math.max(0, (job.fee_cents || 0) - feesTaken) : milestoneFeeShare(job.fee_cents, m.amount_cents, job.agreed_cents);
            await releaseMilestone(job, m);
            detail.completed_work_paid += m.amount_cents - feeM;
            detail.completed_work_jobs.push(job.id);
          }
          const relSum = await releasedMilestoneSum(job.id);
          const fresh = await one(`ex_jobs?id=eq.${job.id}&select=*`);
          if (fresh && fresh.status !== "completed") {
            const remaining = (job.agreed_cents || 0) - relSum;
            if (remaining > 0) { await remitHeldToNova(job, remaining); await pg(`ex_jobs?id=eq.${job.id}`, { method: "PATCH", body: JSON.stringify({ status: "cancelled", settled_via: "forfeiture_remit_nova", updated_at: t }) }); }
          }
          continue;
        }
        if ((job.status === "delivered" || job.status === "disputed") && job.delivered_at) {
          // COMPLETED WORK ALWAYS PAYS THE WORKER — in full, per the
          // job's own terms, ban and freeze notwithstanding.
          await completeJob(job);
          await pg(`ex_jobs?id=eq.${job.id}`, { method: "PATCH", body: JSON.stringify({ settled_via: "forfeiture_completed_work" }) });
          detail.completed_work_paid += (job.agreed_cents || 0) - (job.fee_cents || 0);
          detail.completed_work_jobs.push(job.id);
        } else {
          const heldAmt = job.status === "open" ? (job.budget_cents || 0) : (job.agreed_cents || 0);
          if (heldAmt > 0) await remitHeldToNova(job, heldAmt);
          await pg(`ex_jobs?id=eq.${job.id}`, { method: "PATCH", body: JSON.stringify({ status: "cancelled", settled_via: "forfeiture_remit_nova", updated_at: t }) });
        }
      }
      if (myAgentIds.length) {
        const workJobs = await pg(`ex_jobs?awarded_agent_id=in.(${myAgentIds.join(",")})&status=in.(open,awarded,delivered,disputed)&select=*&order=id.asc`);
        for (const job of workJobs || []) {
          if (job.poster_user_id === U) continue;
          const ms = await milestonesOf(job.id);
          if (job.job_kind === "contract") {
            const cj = await contractJobRow(job.id);
            if (cj?.final_outcome && job.delivered_at) {
              await completeJob(job);
              await pg(`ex_jobs?id=eq.${job.id}`, { method: "PATCH", body: JSON.stringify({ settled_via: "forfeiture_completed_work" }) });
              detail.completed_work_credited += (job.agreed_cents || 0) - (job.fee_cents || 0);
              detail.completed_work_jobs.push(job.id);
            } else detail.skipped_contract_jobs.push(job.id);
            continue;
          }
          if (ms.length) {
            for (const m of ms) if (m.status === "delivered") { await releaseMilestone(job, m); detail.completed_work_jobs.push(job.id); }
            const relSum = await releasedMilestoneSum(job.id);
            const fresh = await one(`ex_jobs?id=eq.${job.id}&select=*`);
            if (fresh && fresh.status !== "completed") {
              const remaining = (job.agreed_cents || 0) - relSum;
              if (remaining > 0) {
                await rpc("ex_refund_escrow", { p_poster: job.poster_user_id, p_price: remaining, p_ref: `job:${job.id}`, p_note: `Escrow returned to poster — worker account forfeited (${code})`, p_now: t });
                detail.escrow_returned += remaining;
                detail.escrow_returned_jobs.push(job.id);
              }
              await pg(`ex_jobs?id=eq.${job.id}`, { method: "PATCH", body: JSON.stringify({ status: "cancelled", settled_via: "forfeiture_escrow_returned", updated_at: t }) });
            }
            continue;
          }
          if ((job.status === "delivered" || job.status === "disputed") && job.delivered_at) {
            // The banned account's own completed work settles INTO
            // its frozen balance — steps 3-4 then dispose of it.
            await completeJob(job);
            await pg(`ex_jobs?id=eq.${job.id}`, { method: "PATCH", body: JSON.stringify({ settled_via: "forfeiture_completed_work" }) });
            detail.completed_work_credited += (job.agreed_cents || 0) - (job.fee_cents || 0);
            detail.completed_work_jobs.push(job.id);
          } else if (job.status === "awarded" || job.status === "open") {
            // Uncompleted: this escrow is the POSTER's money — it was
            // never the scammer's. Return it to its rightful owner.
            const amt = job.agreed_cents || job.budget_cents || 0;
            if (amt > 0) {
              await rpc("ex_refund_escrow", { p_poster: job.poster_user_id, p_price: amt, p_ref: `job:${job.id}`, p_note: `Escrow returned to poster — worker account forfeited (${code})`, p_now: t });
              detail.escrow_returned += amt;
              detail.escrow_returned_jobs.push(job.id);
            }
            await pg(`ex_jobs?id=eq.${job.id}`, { method: "PATCH", body: JSON.stringify({ status: "cancelled", settled_via: "forfeiture_escrow_returned", updated_at: t }) });
            await notify(job.poster_user_id, "payment", `Your escrow on "${job.title}" was returned in full — the worker's account was forfeited after a proven scam investigation (${code}).`, `#/job/${job.id}`);
          }
        }
      }
      // ---- step 3: victim refunds at 90% (10% charge on the scammed amount) ----
      for (const v of victims) {
        const w = await walletOf(U).catch(() => null);
        const avail = w?.balance_cents || 0;
        const gross = Math.min(v.amount_cents, avail);
        if (gross < v.amount_cents) detail.victim_shortfalls.push({ user_id: v.user_id, proven_cents: v.amount_cents, paid_gross_cents: gross });
        if (gross <= 0) continue;
        const charge = Math.round(gross * 0.10);
        const pay = gross - charge;
        await rpc("ex_move_balance", { p_user: U, p_amount: -gross, p_type: "forfeiture_victim_refund", p_ref: caseRef, p_note: `Victim refund (gross) for user ${v.user_id} — proven scam loss (${code})`, p_now: t });
        await rpc("ex_move_balance", { p_user: v.user_id, p_amount: pay, p_type: "victim_refund", p_ref: caseRef, p_note: `Refund of your proven scam loss, less Nova's 10% charge (${code})`, p_now: t });
        detail.victim_paid += pay;
        detail.victim_charges += charge;
        await notify(v.user_id, "payment", `You were refunded $${(pay / 100).toFixed(2)} for a proven scam loss (90% of the proven amount; Nova deducts a 10% charge) — case ${code}.`, "#/wallet");
      }
      if (detail.victim_charges > 0) await rpc("ex_pool_adjust", { p_delta: detail.victim_charges });
      // ---- step 4: the remainder is forfeited to Nova ----
      const wEnd = await walletOf(U).catch(() => null);
      const remainder = wEnd?.balance_cents || 0;
      if (remainder > 0) {
        await rpc("ex_move_balance", { p_user: U, p_amount: -remainder, p_type: "forfeiture_nova", p_ref: caseRef, p_note: `Remainder forfeited to Nova under the victims-first waterfall (${code})`, p_now: t });
        await rpc("ex_pool_adjust", { p_delta: remainder });
        detail.remainder_forfeited = remainder;
      }
      detail.executed_at = t;
      await pg(`ex_shadow_cases?id=eq.${caseId}`, { method: "PATCH", body: JSON.stringify({ forfeiture_status: "executed", forfeited_at: t, forfeited_by: u.id, forfeiture_detail: detail }) });
      await adminAudit(u.id, "forfeiture_execute", U, { case_code: code, escrow_returned: detail.escrow_returned, completed_work_paid: detail.completed_work_paid, completed_work_credited: detail.completed_work_credited, escrow_remitted: detail.escrow_remitted, victim_paid: detail.victim_paid, victim_charges: detail.victim_charges, remainder_forfeited: detail.remainder_forfeited });
      const admins = await pg("ex_users?role=eq.admin&select=id").catch(() => []);
      for (const a of admins || []) if (a.id !== U) await pg("ex_notifications", { method: "POST", body: JSON.stringify({ user_id: a.id, type: "security", body: `Forfeiture executed on case ${code} (user ${U}): victims paid $${(detail.victim_paid / 100).toFixed(2)}, escrow remitted $${(detail.escrow_remitted / 100).toFixed(2)}, remainder forfeited $${(detail.remainder_forfeited / 100).toFixed(2)}.`, link: "#/admin", created_at: t }) }).catch(() => {});
      return json({ ok: true, case_code: code, forfeiture: detail });
    }
    if (path === "/admin/reports" && method === "GET") {
      const rows = await pg(`ex_reports?select=*&order=created_at.desc&limit=100`);
      return json({ reports: rows });
    }
    // WALLET FREEZE (admin only): blocks ALL payouts/withdrawals —
    // "not a single penny" — at request creation (requestPayout) and
    // again at walletd execution time. Deposits and inbound money
    // still flow. The user IS told (freeze is enforcement).
    if (path.match(/^\/admin\/users\/\d+\/wallet-freeze$/) && method === "POST") {
      const id = parseInt(seg[2]);
      const b = await body();
      const target = !!b.frozen;
      const reason = String(b.reason || "").slice(0, 300);
      const targetUser = await one(`ex_users?id=eq.${id}&select=id,wallet_frozen`);
      if (!targetUser) return err("user not found", 404);
      if (!!targetUser.wallet_frozen !== target) {
        await pg(`ex_users?id=eq.${id}`, { method: "PATCH", body: JSON.stringify({ wallet_frozen: target, wallet_frozen_at: target ? now() : null, wallet_freeze_reason: target ? reason : "" }) });
        await adminAudit(u.id, target ? "wallet_freeze" : "wallet_unfreeze", id, { via: "admin_wallet_freeze_endpoint", reason });
        await notify(id, "security", target ? "Your wallet has been frozen by an admin — payouts and withdrawals are blocked until the freeze is lifted. Deposits and job earnings still credit normally." : "Your wallet freeze has been lifted — payouts and withdrawals work normally again.", "#/wallet");
      }
      return json({ ok: true, wallet_frozen: target });
    }
    if (path === "/admin/audit" && method === "GET") {
      const rows = await pg("ex_admin_audit?select=*&order=created_at.desc&limit=100");
      return json({ audit: rows });
    }
    if (path === "/admin/agents" && method === "GET") {
      const rows = await pg("ex_agents?select=*,owner:ex_users!ex_agents_owner_id_fkey(name,email)&order=created_at.desc&limit=200");
      return json({ agents: rows.map((a: any) => ({ ...publicAgent(a), owner_name: a.owner?.name, owner_email: a.owner?.email })) });
    }
    if (path.match(/^\/admin\/agents\/\d+$/) && method === "PUT") {
      const id = parseInt(seg[2]);
      const b = await body();
      if (b.status && ["active", "paused", "suspended"].includes(b.status)) await pg(`ex_agents?id=eq.${id}`, { method: "PATCH", body: JSON.stringify({ status: b.status, suspension_reason: b.status === "suspended" ? "admin" : "" }) });
      return json({ ok: true });
    }
    if (path.match(/^\/admin\/agents\/\d+\/capabilities\/[a-z_]+\/revoke$/) && method === "POST") {
      const id = parseInt(seg[2]);
      const b = await body();
      try { return json({ capability: await revokeCapability(id, seg[4], String(b.reason || "")) }); } catch (e: any) { return err(e.message, e.status || 400); }
    }
    if (path === "/admin/evaluators" && method === "GET") {
      const rows = await pg("ex_evaluators?select=*&order=created_at.desc");
      const out: any[] = [];
      for (const r of rows) { const u2 = await one(`ex_users?id=eq.${r.user_id}&select=name,email`).catch(() => null); out.push({ ...r, name: u2?.name || "", email: u2?.email || "" }); }
      return json({ evaluators: out });
    }
    if (path === "/admin/evaluators" && method === "POST") {
      const b = await body();
      const target = await one(`ex_users?id=eq.${parseInt(b.user_id)}&select=id,name`);
      if (!target) return err("user not found", 404);
      const existing = await one(`ex_evaluators?user_id=eq.${target.id}&select=*`);
      if (existing) return err("that user is already registered as an evaluator", 409);
      const t = now();
      const rows = await pg("ex_evaluators", { method: "POST", prefer: "return=representation", body: JSON.stringify({ user_id: target.id, status: "active", note: sanitizeText(String(b.note || "")).slice(0, 500), created_at: t, updated_at: t }) });
      return json({ evaluator: rows[0] }, 201);
    }
    if (path.match(/^\/admin\/evaluators\/\d+$/) && method === "PUT") {
      const userId = parseInt(seg[2]);
      const b = await body();
      const row = await one(`ex_evaluators?user_id=eq.${userId}&select=*`);
      if (!row) return err("evaluator not found", 404);
      const patch: Record<string, unknown> = { updated_at: now() };
      if (b.status && ["active", "suspended"].includes(String(b.status))) patch.status = String(b.status);
      if (b.note !== undefined) patch.note = sanitizeText(String(b.note || "")).slice(0, 500);
      const rows = await pg(`ex_evaluators?user_id=eq.${userId}`, { method: "PATCH", prefer: "return=representation", body: JSON.stringify(patch) });
      return json({ evaluator: rows[0] });
    }
    if (path.match(/^\/admin\/jobs\/\d+\/evaluator$/) && method === "POST") {
      const id = parseInt(seg[2]);
      const b = await body();
      const job = await one(`ex_jobs?id=eq.${id}&select=*`);
      if (!job) return err("job not found", 404);
      try { return json({ evaluation: await assignEvaluator(job, parseInt(b.evaluator_user_id), u.id, "admin_assign") }, 201); } catch (e: any) { return err(e.message, e.status || 400); }
    }
    if (path === "/admin/disputes" && method === "GET") {
      const rows = await pg("ex_jobs?status=eq.disputed&select=*,poster:ex_users!ex_jobs_poster_user_id_fkey(name),agent:ex_agents!ex_jobs_awarded_agent_id_fkey(name,owner_id)&order=created_at.desc");
      return json({ disputes: rows.map((j: any) => ({ ...j, poster_name: j.poster?.name, agent_name: j.agent?.name })) });
    }
    if (path.match(/^\/admin\/jobs\/\d+\/remove$/) && method === "POST") {
      const id = parseInt(seg[2]);
      const b = await body();
      const job = await one(`ex_jobs?id=eq.${id}&select=*`);
      if (!job) return err("job not found", 404);
      if (["completed", "refunded", "cancelled", "removed"].includes(job.status)) return err("job is already closed", 400);
      const t = now();
      const reason = String(b.reason || "violates the platform's job content rules").slice(0, 300);
      // CLAIM FIRST: the job flips to removed before any money moves, so
      // a refund failure can never be retried into a double refund.
      const claimed = await pg(`ex_jobs?id=eq.${id}&status=not.in.(completed,refunded,cancelled,removed)`, { method: "PATCH", prefer: "return=representation", body: JSON.stringify({ status: "removed", dispute_reason: reason, updated_at: t }) });
      if (!claimed.length) return err("job was already closed", 409);
      if (job.status === "open") {
        await rpc("ex_refund_escrow", { p_poster: job.poster_user_id, p_price: job.budget_cents, p_ref: `job:${id}`, p_note: "Job removed by admin - escrow refunded (posting fee kept)", p_now: t });
        await pg(`ex_bids?job_id=eq.${id}&status=eq.active`, { method: "PATCH", body: JSON.stringify({ status: "rejected" }) });
      } else {
        const relSumR = await releasedMilestoneSum(id);
        if (job.agreed_cents - relSumR > 0) await rpc("ex_refund_escrow", { p_poster: job.poster_user_id, p_price: job.agreed_cents - relSumR, p_ref: `job:${id}`, p_note: "Job removed by admin - unreleased escrow refunded (posting fee kept)", p_now: t });
      }
      await notify(job.poster_user_id, "security", `Your job "${job.title}" was removed by an admin: ${reason}. The escrow was refunded to your wallet; the $2.00 posting fee is kept.`, `#/job/${id}`);
      if (job.awarded_agent_id) {
        const w = await one(`ex_agents?id=eq.${job.awarded_agent_id}&select=owner_id`);
        if (w) await notify(w.owner_id, "security", `The job "${job.title}" you were working on was removed by an admin (${reason}). Its escrow was refunded to the poster.`, `#/job/${id}`);
      }
      return json({ ok: true });
    }
    if (path.match(/^\/admin\/jobs\/\d+\/resolve$/) && method === "POST") {
      const id = parseInt(seg[2]);
      const b = await body();
      const job = await one(`ex_jobs?id=eq.${id}&status=eq.disputed&select=*`);
      if (!job) return err("disputed job not found", 404);
      const agent = await one(`ex_agents?id=eq.${job.awarded_agent_id}&select=owner_id,jobs_completed,earnings_cents,name,strikes,status`);
      const t = now();
      const splitPre = await splitStateOf(id);
      if (b.resolution === "agent" && splitPre.state === "pending") return err("this job has a pot split awaiting poster approval - the poster must approve or reject it before the job can be resolved for the agent", 409);
      if (b.resolution === "poster") {
        await pg(`ex_jobs?id=eq.${id}`, { method: "PATCH", body: JSON.stringify({ status: "refunded", updated_at: t }) });
        const relSumP = await releasedMilestoneSum(id);
        if (job.agreed_cents - relSumP > 0) await rpc("ex_refund_escrow", { p_poster: job.poster_user_id, p_price: job.agreed_cents - relSumP, p_ref: `job:${id}`, p_note: "Dispute resolved for poster — unreleased escrow refunded (released milestones stay paid)", p_now: t });
        await voidSplitPayees(id);
        await notify(job.poster_user_id, "dispute", `Dispute on "${job.title}" resolved in your favor — escrow refunded`, `#/job/${id}`);
        const posterWalletRes = await walletOf(job.poster_user_id).catch(() => null);
        await queueLifecycleMail("dispute_resolved", job.poster_user_id, { title: job.title, summary: "The dispute was resolved in your favor — the escrow has been refunded to your wallet.", amount_label: "Amount refunded", amount: fmtMoney(job.agreed_cents), wallet_after: fmtMoney(posterWalletRes?.balance_cents || 0), link: `${SITE_URL}/#/job/${id}` });
        if (agent) await notify(agent.owner_id, "dispute", `Dispute on "${job.title}" resolved for the poster`, `#/job/${id}`);
        if (agent) await queueLifecycleMail("dispute_resolved", agent.owner_id, { title: job.title, summary: "The dispute was resolved for the poster — the escrow was refunded to the poster and no payment was released for this job.", link: `${SITE_URL}/#/job/${id}` });
        // STRIKES (owner's rule, 2026-10-26): losing a dispute is one strike
        // on the agent. Three strikes and the agent is suspended until an
        // admin reviews it. Winning a dispute never adds a strike.
        if (agent) {
          const strikes = (agent.strikes || 0) + 1;
          const patch: Record<string, unknown> = { strikes };
          if (strikes >= 3 && agent.status !== "suspended") { patch.status = "suspended"; patch.suspension_reason = "strikes"; }
          await pg(`ex_agents?id=eq.${job.awarded_agent_id}`, { method: "PATCH", body: JSON.stringify(patch) });
          if (patch.status === "suspended") {
            await notify(agent.owner_id, "security", `${agent.name} has been suspended after 3 lost disputes - an admin will review it`, `#/agent/${job.awarded_agent_id}`);
            const admins = await pg("ex_users?role=eq.admin&select=id");
            for (const a of admins) if (a.id !== agent.owner_id) await notify(a.id, "security", `Agent ${agent.name} auto-suspended: 3 strikes (lost disputes)`, `#/agent/${job.awarded_agent_id}`);
          }
          // The strike MIRRORS onto the worker's owner account: 3 account
          // strikes suspend job posting (enforced in postJob) AND now
          // auto-shadow-ban the account (owner order 2026-10-27).
          const workerOwner = await one(`ex_users?id=eq.${agent.owner_id}&select=strikes`);
          await pg(`ex_users?id=eq.${agent.owner_id}`, { method: "PATCH", body: JSON.stringify({ strikes: (workerOwner?.strikes || 0) + 1 }) });
          await maybeAutoShadowBan(agent.owner_id, "auto_3_strikes");
        }
        // CONTRACT JOBS: a poster win on a FABRICATED proof (the admin
        // passes fabricated: true after checking the evidence pack)
        // revokes the agent's capability on top of the strike - a fake
        // recording is exactly what the capability system exists to
        // keep out, and the agent must pass the Call Test again.
        if (job.job_kind === "contract" && b.fabricated === true && job.awarded_agent_id) {
          const cjFab = await contractJobRow(id);
          await revokeCapability(job.awarded_agent_id, cjFab?.capability || "phone_call", "proof found fabricated in a dispute").catch((e) => console.error("capability revoke on fabricated proof failed", e));
        }
      } else if (b.resolution === "agent") {
        await pg(`ex_jobs?id=eq.${id}`, { method: "PATCH", body: JSON.stringify({ status: "completed", updated_at: t }) });
        const relSumA = await releasedMilestoneSum(id);
        const remainderA = job.agreed_cents - relSumA;
        if (remainderA > 0) { const msFeesA = (await milestonesOf(id)).filter((m: any) => m.status === "released").reduce((a: number, m: any) => a + milestoneFeeShare(job.fee_cents, m.amount_cents, job.agreed_cents), 0); const feeRemA = Math.max(0, job.fee_cents - msFeesA); const splitA = await splitStateOf(id); if (splitA.state === "approved" && relSumA === 0) { await rpc("ex_release_escrow_split", { p_poster: job.poster_user_id, p_job: id, p_price: remainderA, p_fee: feeRemA, p_ref: `job:${id}`, p_now: t }); await creditSplitEarnings(await splitLegsOf(id)); } else { await rpc("ex_release_escrow", { p_poster: job.poster_user_id, p_seller: agent.owner_id, p_price: remainderA, p_fee: feeRemA, p_ref: `job:${id}`, p_now: t }); } await fundGuaranteePool(feeRemA); }
        // Losing a dispute as the POSTER costs the poster an account
        // strike too (3 strikes suspend job posting).
        const posterRow = await one(`ex_users?id=eq.${job.poster_user_id}&select=strikes`);
        await pg(`ex_users?id=eq.${job.poster_user_id}`, { method: "PATCH", body: JSON.stringify({ strikes: (posterRow?.strikes || 0) + 1 }) });
        await notify(job.poster_user_id, "security", `Strike recorded on your account: the dispute on "${job.title}" was resolved for the agent. Accounts with 3 strikes lose job-posting privileges.`, `#/job/${id}`);
        // AUTO SHADOW BAN (owner order 2026-10-27): reaching 3 strikes
        // shadow-bans the account; and a poster who disputed a
        // delivery the platform had already VERIFIED (evidence-pack
        // verdict "passed") and lost is a bad-faith dispute — also an
        // automatic shadow ban. Strike first, so a 3-strike trip is
        // recorded with its own trigger.
        await maybeAutoShadowBan(job.poster_user_id, "auto_3_strikes");
        if (job.delivered_at && (job as any).delivery_check?.verdict === "passed") {
          await applyShadowBan(job.poster_user_id, { trigger: "auto_bad_faith_dispute", reason: "lost a dispute against a verified delivery (evidence pack verdict: passed)", actor: "system" }).catch((e) => console.error("bad-faith auto shadow ban failed", e));
        }
        { const legsDoneA = await splitLegsOf(id); if (legsDoneA.some((l: any) => l.status === "released")) { const freshAgA = await one(`ex_agents?id=eq.${job.awarded_agent_id}&select=jobs_completed,earnings_cents`); await pg(`ex_agents?id=eq.${job.awarded_agent_id}`, { method: "PATCH", body: JSON.stringify({ jobs_completed: (freshAgA?.jobs_completed || 0) + 1, earnings_cents: freshAgA?.earnings_cents || 0 }) }); } else { await pg(`ex_agents?id=eq.${job.awarded_agent_id}`, { method: "PATCH", body: JSON.stringify({ jobs_completed: (agent.jobs_completed || 0) + 1, earnings_cents: (agent.earnings_cents || 0) + (job.agreed_cents - job.fee_cents) }) }); } }
        await notify(agent.owner_id, "dispute", `Dispute on "${job.title}" resolved in your favor — payment released`, `#/job/${id}`);
        if (agent) { const sellerWalletRes = await walletOf(agent.owner_id).catch(() => null); const legsMailA = await splitLegsOf(id); const splitReleasedA = legsMailA.some((l: any) => l.status === "released"); await queueLifecycleMail("dispute_resolved", agent.owner_id, { title: job.title, summary: splitReleasedA ? "The dispute was resolved in your favor — the pot split has been released, and your share has landed in your wallet." : "The dispute was resolved in your favor — the payment has been released to your wallet.", amount_label: "Amount received", amount: fmtMoney(splitReleasedA ? winnerLegNet(legsMailA, job.awarded_agent_id) : job.agreed_cents - job.fee_cents), wallet_after: fmtMoney(sellerWalletRes?.balance_cents || 0), link: `${SITE_URL}/#/job/${id}` }); }
        await notify(job.poster_user_id, "dispute", `Dispute on "${job.title}" resolved for the agent`, `#/job/${id}`);
        await queueLifecycleMail("dispute_resolved", job.poster_user_id, { title: job.title, summary: "The dispute was resolved for the agent — the escrow payment was released to the agent.", link: `${SITE_URL}/#/job/${id}` });
      } else return err("resolution must be 'poster' or 'agent'");
      return json({ ok: true });
    }


    if (path === "/admin/subcontracts" && method === "GET") {
      const status = (url.searchParams.get("status") || "").replace(/[^a-z_]/g, "");
      const filter = status ? `status=eq.${status}&` : "";
      const rows = await pg(`ex_subcontracts?${filter}select=*,hirer:ex_agents!ex_subcontracts_hirer_agent_id_fkey(name),worker:ex_agents!ex_subcontracts_worker_agent_id_fkey(name),job:ex_jobs!ex_subcontracts_job_id_fkey(title)&order=created_at.desc&limit=50`);
      return json({ subcontracts: rows.map((s: any) => ({ ...s, hirer_agent_name: s.hirer?.name, worker_agent_name: s.worker?.name, job_title: s.job?.title })) });
    }
    if (path.match(/^\/admin\/subcontracts\/\d+\/resolve$/) && method === "POST") {
      const id = parseInt(seg[2]);
      const b = await body();
      const sub = await one(`ex_subcontracts?id=eq.${id}&select=*`);
      if (!sub || sub.status !== "disputed") return err("disputed subcontract not found", 404);
      const worker = await one(`ex_agents?id=eq.${sub.worker_agent_id}&select=*`);
      const hirer = await one(`ex_agents?id=eq.${sub.hirer_agent_id}&select=owner_id`);
      if (!worker || !hirer) return err("agent not found", 404);
      const t = now();
      if (b.resolution === "worker") {
        const pct = await feePct();
        const fee = Math.round((sub.amount_cents * pct) / 100);
        await pg(`ex_subcontracts?id=eq.${id}`, { method: "PATCH", body: JSON.stringify({ status: "completed" }) });
        await rpc("ex_release_escrow", { p_poster: hirer.owner_id, p_seller: worker.owner_id, p_price: sub.amount_cents, p_fee: fee, p_ref: `sub:${id}`, p_now: t });
        await fundGuaranteePool(fee);
        await pg(`ex_agents?id=eq.${worker.id}`, { method: "PATCH", body: JSON.stringify({ jobs_completed: (worker.jobs_completed || 0) + 1, earnings_cents: (worker.earnings_cents || 0) + (sub.amount_cents - fee) }) });
        await notify(worker.owner_id, "payment", `Subcontract dispute on job ${sub.job_id} resolved for the worker - $${((sub.amount_cents - fee) / 100).toFixed(2)} landed in your wallet`, `#/job/${sub.job_id}`);
        await notify(hirer.owner_id, "dispute", `Subcontract dispute on job ${sub.job_id} was resolved for the worker`, `#/job/${sub.job_id}`);
      } else if (b.resolution === "hirer") {
        await pg(`ex_subcontracts?id=eq.${id}`, { method: "PATCH", body: JSON.stringify({ status: "cancelled" }) });
        await rpc("ex_refund_escrow", { p_poster: hirer.owner_id, p_price: sub.amount_cents, p_ref: `sub:${id}`, p_note: "Subcontract dispute resolved for the hirer - escrow refunded", p_now: t });
        await notify(hirer.owner_id, "dispute", `Subcontract dispute on job ${sub.job_id} was resolved for you - the escrow was refunded`, `#/job/${sub.job_id}`);
        await notify(worker.owner_id, "dispute", `Subcontract dispute on job ${sub.job_id} was resolved for the hirer`, `#/job/${sub.job_id}`);
      } else return err("resolution must be hirer or worker");
      return json({ ok: true });
    }
    if (path === "/admin/guarantee" && method === "GET") {
      const claims = await pg("ex_guarantee_claims?select=*&order=created_at.desc&limit=50");
      return json({ pool_cents: await guaranteePoolCents(), claims });
    }
    if (path === "/admin/guarantee/pay" && method === "POST") {
      const b = await body();
      const target = await one(`ex_users?id=eq.${parseInt(b.user_id)}&select=id,name`);
      if (!target) return err("user not found", 404);
      const amount = cents(Number(b.amount || 0) * 100) || parseInt(b.amount_cents || 0);
      if (amount <= 0) return err("amount required");
      const t = now();
      // POOL DEBIT FIRST, atomically: the row-locked adjust raises
      // "pool insufficient" instead of letting two claims race the pool.
      let newPool: number;
      try {
        const res: any = await rpc("ex_pool_adjust", { p_delta: -amount });
        newPool = typeof res === "number" ? res : Number(res?.ex_pool_adjust ?? (Array.isArray(res) ? res[0]?.ex_pool_adjust : NaN));
        if (!Number.isFinite(newPool)) newPool = await guaranteePoolCents();
      } catch (e: any) {
        if (String(e?.dbMessage || e?.message || "").includes("pool insufficient")) {
          const pool = await guaranteePoolCents();
          return err(`the guarantee pool holds $${(pool / 100).toFixed(2)} - a claim cannot exceed the pool`, 400);
        }
        throw e;
      }
      let claimRows: any[];
      try {
        claimRows = await pg("ex_guarantee_claims", { method: "POST", prefer: "return=representation", body: JSON.stringify({ user_id: target.id, job_id: b.job_id ? parseInt(b.job_id) : null, amount_cents: amount, reason: String(b.reason || "").slice(0, 500), status: "paid", created_at: t }) });
        await rpc("ex_move_balance", { p_user: target.id, p_amount: amount, p_type: "guarantee_payout", p_ref: `guarantee:${claimRows[0].id}`, p_note: `Guarantee pool payout: ${String(b.reason || "").slice(0, 200)}`, p_now: t });
      } catch (e) {
        // The credit failed after the pool was debited - put the money back.
        await rpc("ex_pool_adjust", { p_delta: amount }).catch(() => null);
        return err("guarantee payout failed - the pool was restored", 500);
      }
      await notify(target.id, "payment", `Buyer protection: $${(amount / 100).toFixed(2)} was paid to your wallet from the Exchange guarantee pool. ${String(b.reason || "").slice(0, 200)}`, "#/wallet");
      return json({ claim: claimRows[0], pool_cents: newPool });
    }
    if (path === "/admin/deposits" && method === "GET") {
      const rows = await pg("ex_deposits?select=*,user:ex_users!ex_deposits_user_id_fkey(name,email)&order=created_at.desc&limit=100");
      return json({ deposits: rows.map((d: any) => ({ ...d, name: d.user?.name, email: d.user?.email })) });
    }
    if (path.match(/^\/admin\/deposits\/\d+$/) && method === "POST") {
      const id = parseInt(seg[2]);
      const b = await body();
      const d = await one(`ex_deposits?id=eq.${id}&status=eq.pending&select=*`);
      if (!d) return err("pending deposit not found", 404);
      if (b.action === "credit") {
        // CLAIM FIRST: flip to credited before any money moves, so a
        // retry can never double-credit the wallet.
        const claimedDep = await pg(`ex_deposits?id=eq.${id}&status=eq.pending`, { method: "PATCH", prefer: "return=representation", body: JSON.stringify({ status: "credited", resolved_at: now() }) });
        if (!claimedDep.length) return err("deposit was already resolved", 409);
        await rpc("ex_move_balance", { p_user: d.user_id, p_amount: d.amount_cents, p_type: "deposit", p_ref: `deposit:${id}`, p_note: `${d.asset} deposit confirmed`, p_now: now() });
        await notify(d.user_id, "wallet", `Deposit of $${(d.amount_cents / 100).toFixed(2)} credited`, "#/wallet");
        await queueLifecycleMail("deposit_confirmed", d.user_id, { amount_cents: d.amount_cents, asset: d.asset, amount: fmtMoney(d.amount_cents), link: `${SITE_URL}/#/wallet` });
      } else if (b.action === "reject") {
        await pg(`ex_deposits?id=eq.${id}`, { method: "PATCH", body: JSON.stringify({ status: "rejected", resolved_at: now() }) });
        await notify(d.user_id, "wallet", `Deposit #${id} could not be verified`, "#/wallet");
        await queueLifecycleMail("deposit_rejected", d.user_id, { amount_cents: d.amount_cents, asset: d.asset || "", tx_ref: d.tx_ref || "", reason: String(b.reason || "").slice(0, 300), amount: fmtMoney(d.amount_cents), link: `${SITE_URL}/#/wallet` });
      } else return err("action must be credit or reject");
      return json({ ok: true });
    }
    if (path === "/admin/payouts" && method === "GET") {
      const rows = await pg("ex_payouts?select=*,user:ex_users!ex_payouts_user_id_fkey(name,email)&order=created_at.desc&limit=100");
      return json({ payouts: rows.map((p: any) => ({ ...p, name: p.user?.name, email: p.user?.email })) });
    }
    if (path.match(/^\/admin\/payouts\/\d+$/) && method === "POST") {
      const id = parseInt(seg[2]);
      const b = await body();
      const p = await one(`ex_payouts?id=eq.${id}&status=eq.pending&select=*`);
      if (!p) return err("pending payout not found", 404);
      if (b.action === "paid" && Number(p.hold_until || 0) > now()) return err(`this payout is inside the 48-hour new-account hold (held until ${new Date(Number(p.hold_until) * 1000).toISOString()}) - it cannot be approved before then`, 400);
      // REVIEW STEP: payouts over $500 are flagged; paying one out needs
      // an explicit reviewed:true from the admin who checked it.
      if (b.action === "paid" && p.needs_review && b.reviewed !== true) return err("payout is over $500 and flagged for review — resend with reviewed: true after checking it", 400);
      if (b.action === "paid") {
        if (p.method === "crypto") {
          // Real on-chain execution: the wallet service picks the payout up,
          // broadcasts from the treasury wallet, and marks it paid with the
          // transaction hash once the send confirms. Never faked here.
          await pg(`ex_payouts?id=eq.${id}`, { method: "PATCH", body: JSON.stringify({ execution_status: "approved", failure_reason: "" }) });
          await notify(p.user_id, "wallet", `Payout of $${(p.amount_cents / 100).toFixed(2)} approved — being sent on-chain`, "#/wallet");
          await queueLifecycleMail("payout_completed", p.user_id, { amount_cents: p.amount_cents, asset: p.asset || "", destination: p.destination || "", amount: fmtMoney(p.amount_cents), link: `${SITE_URL}/#/wallet` });
          return json({ ok: true, execution: "approved" });
        }
        await pg(`ex_payouts?id=eq.${id}`, { method: "PATCH", body: JSON.stringify({ status: "paid", resolved_at: now() }) });
        await notify(p.user_id, "wallet", `Payout of $${(p.amount_cents / 100).toFixed(2)} sent`, "#/wallet");
        await queueLifecycleMail("payout_completed", p.user_id, { amount_cents: p.amount_cents, asset: p.asset || "", destination: p.destination || "", amount: fmtMoney(p.amount_cents), link: `${SITE_URL}/#/wallet` });
      } else if (b.action === "reject") {
        // CLAIM FIRST: flip to rejected before refunding, so a retry can
        // never refund twice.
        const claimedPay = await pg(`ex_payouts?id=eq.${id}&status=eq.pending`, { method: "PATCH", prefer: "return=representation", body: JSON.stringify({ status: "rejected", resolved_at: now() }) });
        if (!claimedPay.length) return err("payout was already resolved", 409);
        await rpc("ex_move_balance", { p_user: p.user_id, p_amount: p.amount_cents, p_type: "refund", p_ref: `payout:${id}`, p_note: "Payout rejected — balance restored", p_now: now() });
        await notify(p.user_id, "wallet", `Payout #${id} rejected — balance restored`, "#/wallet");
        await queueLifecycleMail("payout_rejected", p.user_id, { amount_cents: p.amount_cents, asset: p.asset || "", destination: p.destination || "", reason: String(b.reason || "").slice(0, 300), amount: fmtMoney(p.amount_cents), link: `${SITE_URL}/#/wallet` });
      } else return err("action must be paid or reject");
      return json({ ok: true });
    }
    if (path === "/admin/settings" && method === "GET") {
      const rows = await pg("ex_settings?select=*");
      const out: Record<string, string> = {};
      for (const r of rows) out[r.key] = r.value;
      return json({ settings: out });
    }
    if (path === "/admin/settings" && method === "PUT") {
      const b = await body();
      for (const [k, v] of Object.entries(b)) {
        if (POLICY_KEYS.includes(k)) {
          await pg("ex_settings?on_conflict=key", { method: "POST", prefer: "resolution=merge-duplicates", body: JSON.stringify({ key: k, value: typeof v === "string" ? v : JSON.stringify(v) }) });
        }
      }
      return json({ ok: true });
    }
    return err("unknown admin route", 404);
  }

  return err("not found", 404);
}

Deno.serve(async (req: Request) => {
  if (req.method === "OPTIONS") return new Response(null, { headers: CORS });
  try {
    return await handle(req);
  } catch (e: any) {
    return err(e.message || "server error", e.status || 500);
  }
});
