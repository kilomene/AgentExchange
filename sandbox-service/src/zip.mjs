// Minimal, dependency free ZIP reader with SAFE extraction.
//
// Why hand rolled: the runner must never trust the archive. Every entry
// is validated BEFORE a single byte lands on disk:
//   - no absolute paths, no ".." components (zip slip), no backslash
//     separators smuggling a traversal, no NUL bytes;
//   - no symlinks or other special files (unix mode from external
//     attributes), no device/fifo entries;
//   - hard caps on entry count, per entry size and total size, checked
//     from the central directory AND again while inflating (a lying
//     directory cannot stream past the cap);
//   - CRC32 of every inflated entry must match the directory, so a
//     corrupt entry fails the run instead of passing on a good listing
//     (the exact hole the static layer has today).
// Only stored (0) and deflate (8) entries are supported; anything else
// is an honest extraction failure, never a silent skip.
import { inflateRawSync } from "node:zlib";
import { mkdirSync, writeFileSync } from "node:fs";
import { dirname, join, resolve, sep } from "node:path";

export const MAX_ENTRIES = 2000;
export const MAX_ENTRY_BYTES = 32 * 1024 * 1024;
export const MAX_TOTAL_BYTES = 128 * 1024 * 1024;

const CRC_TABLE = (() => {
  const table = new Int32Array(256);
  for (let n = 0; n < 256; n++) {
    let c = n;
    for (let k = 0; k < 8; k++) c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1;
    table[n] = c;
  }
  return table;
})();

export function crc32(buf) {
  let c = 0xffffffff;
  for (let i = 0; i < buf.length; i++) c = CRC_TABLE[(c ^ buf[i]) & 0xff] ^ (c >>> 8);
  return (c ^ 0xffffffff) >>> 0;
}

export class ZipError extends Error {}

function findEocd(bytes) {
  const min = Math.max(0, bytes.length - 65558);
  for (let i = bytes.length - 22; i >= min; i--) {
    if (bytes[i] === 0x50 && bytes[i + 1] === 0x4b && bytes[i + 2] === 0x05 && bytes[i + 3] === 0x06) return i;
  }
  return -1;
}

// Parse the central directory. Returns [{name, method, crc, size,
// compSize, localOffset, unixMode}] or throws ZipError.
export function listEntries(bytes) {
  if (bytes.length < 22 || bytes[0] !== 0x50 || bytes[1] !== 0x4b) {
    throw new ZipError("not a zip archive (missing PK header)");
  }
  const eocd = findEocd(bytes);
  if (eocd < 0) throw new ZipError("no end-of-central-directory record - archive truncated or corrupt");
  const dv = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  const count = dv.getUint16(eocd + 10, true);
  if (count > MAX_ENTRIES) throw new ZipError(`too many entries (${count} > ${MAX_ENTRIES})`);
  let off = dv.getUint32(eocd + 16, true);
  const entries = [];
  let total = 0;
  for (let n = 0; n < count; n++) {
    if (off + 46 > bytes.length || bytes[off] !== 0x50 || bytes[off + 1] !== 0x4b || bytes[off + 2] !== 0x01 || bytes[off + 3] !== 0x02) {
      throw new ZipError("central directory is corrupt");
    }
    const method = dv.getUint16(off + 10, true);
    const crc = dv.getUint32(off + 16, true);
    const compSize = dv.getUint32(off + 20, true);
    const size = dv.getUint32(off + 24, true);
    const nl = dv.getUint16(off + 28, true);
    const xl = dv.getUint16(off + 30, true);
    const cl = dv.getUint16(off + 32, true);
    const localOffset = dv.getUint32(off + 42, true);
    const unixMode = (dv.getUint32(off + 38, true) >>> 16) & 0xffff;
    const name = new TextDecoder().decode(bytes.slice(off + 46, off + 46 + nl));
    if (size > MAX_ENTRY_BYTES) throw new ZipError(`entry ${name} exceeds the per-entry size cap`);
    total += size;
    if (total > MAX_TOTAL_BYTES) throw new ZipError("archive exceeds the total uncompressed size cap");
    entries.push({ name, method, crc, size, compSize, localOffset, unixMode });
    off += 46 + nl + xl + cl;
  }
  return entries;
}

export function assertSafeName(name) {
  if (!name || name.includes("\0")) throw new ZipError("entry with an empty or NUL-containing name");
  const norm = name.replace(/\\/g, "/");
  if (norm.startsWith("/") || /^[a-zA-Z]:/.test(norm)) throw new ZipError(`absolute entry path refused: ${name}`);
  const parts = norm.split("/").filter((p) => p !== "" && p !== ".");
  if (parts.some((p) => p === "..")) throw new ZipError(`path traversal entry refused: ${name}`);
  return parts.join("/");
}

// Extract every entry under destDir. Directories are created, regular
// files written; anything else throws. Returns the list of relative
// file paths written.
export function extractZip(bytes, destDir) {
  const entries = listEntries(bytes);
  const dv = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  const root = resolve(destDir);
  const written = [];
  for (const e of entries) {
    const rel = assertSafeName(e.name);
    if (e.name.endsWith("/")) continue; // directory entry
    // Unix file type bits: 0o170000. Symlink is 0o120000. Entries made
    // on Windows carry mode 0, which we accept as a regular file.
    const type = e.unixMode & 0o170000;
    if (type !== 0 && type !== 0o100000) {
      throw new ZipError(`entry ${e.name} is not a regular file (mode ${e.unixMode.toString(8)}) - refused`);
    }
    const target = resolve(join(root, rel));
    if (target !== root && !target.startsWith(root + sep)) throw new ZipError(`entry escapes the workdir: ${e.name}`);
    // Walk to the local header to find the data start.
    const lo = e.localOffset;
    if (lo + 30 > bytes.length || bytes[lo] !== 0x50 || bytes[lo + 1] !== 0x4b || bytes[lo + 2] !== 0x03 || bytes[lo + 3] !== 0x04) {
      throw new ZipError(`entry ${e.name} has a corrupt local header`);
    }
    const lnl = dv.getUint16(lo + 26, true);
    const lxl = dv.getUint16(lo + 28, true);
    const dataStart = lo + 30 + lnl + lxl;
    const raw = bytes.slice(dataStart, dataStart + e.compSize);
    if (raw.length !== e.compSize) throw new ZipError(`entry ${e.name} is truncated`);
    let data;
    if (e.method === 0) data = raw;
    else if (e.method === 8) {
      try { data = inflateRawSync(raw, { maxOutputLength: MAX_ENTRY_BYTES }); }
      catch (err) { throw new ZipError(`entry ${e.name} does not inflate (${err.message}) - corrupt entry bytes`); }
    } else {
      throw new ZipError(`entry ${e.name} uses unsupported compression method ${e.method}`);
    }
    if (data.length !== e.size) throw new ZipError(`entry ${e.name} size mismatch (directory says ${e.size}, got ${data.length})`);
    if (crc32(data) !== e.crc) throw new ZipError(`entry ${e.name} CRC mismatch - corrupt entry bytes`);
    mkdirSync(dirname(target), { recursive: true });
    writeFileSync(target, data);
    written.push(rel);
  }
  return written;
}
