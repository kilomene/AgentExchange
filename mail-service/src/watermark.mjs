
// watermark — forensic per-send watermark for the email logo (owner order
// 2026-10-23, Addendum 2 P2). An INVISIBLE payload (platform + outbox/send
// id) is embedded into the email logo derivative so a leaked copy can be
// traced to the exact send. Pure Node (zlib only) — the platform stays
// zero-dependency.
//
// Method: differential block-mean modulation on a fixed relative grid
// (GRID x GRID blocks over whatever size the image is). Consecutive block
// pairs carry one bit each: bit 1 = first block's mean luma pushed above
// the second's by >= D; bit 0 = the reverse. The full frame is repeated
// REPS times across the grid and extraction majority-votes. Block means
// are low-frequency features: they survive JPEG recompression (~q70) and
// uniform resizing (the grid is relative, so a 75% resize keeps alignment).
// Honest limits: heavy cropping, strong filters, or re-encoding far below
// q70 will destroy it — extraction then reports "absent", never a guess.
//
// Frame: 'NW1' + payload bytes + CRC16-CCITT(2B) over the preceding bytes.
import zlib from 'node:zlib';

const GRID = 42;          // blocks per side
const DELTA = 20;         // target mean-luma separation between paired blocks
const MAGIC = 'NW1';

// ---------------------------------------------------------------- PNG codec
function decodePng(buf) {
  if (buf.length < 8 || buf.readUInt32BE(0) !== 0x89504e47) throw new Error('not a png');
  let off = 8, width = 0, height = 0, colorType = 0, bitDepth = 0, interlace = 0;
  const idat = [];
  while (off < buf.length) {
    const len = buf.readUInt32BE(off);
    const type = buf.toString('ascii', off + 4, off + 8);
    const data = buf.slice(off + 8, off + 8 + len);
    if (type === 'IHDR') {
      width = data.readUInt32BE(0); height = data.readUInt32BE(4);
      bitDepth = data[8]; colorType = data[9]; interlace = data[12];
    } else if (type === 'IDAT') idat.push(data);
    else if (type === 'IEND') break;
    off += 12 + len;
  }
  if (bitDepth !== 8 || interlace !== 0 || (colorType !== 2 && colorType !== 6))
    throw new Error('unsupported png (bitDepth ' + bitDepth + ', colorType ' + colorType + ', interlace ' + interlace + ')');
  const ch = colorType === 6 ? 4 : 3;
  const raw = zlib.inflateSync(Buffer.concat(idat));
  const stride = width * ch;
  const out = Buffer.alloc(height * stride);
  let p = 0;
  for (let y = 0; y < height; y++) {
    const f = raw[p++];
    for (let x = 0; x < stride; x++) {
      const v = raw[p++];
      const a = x >= ch ? out[y * stride + x - ch] : 0;
      const b = y > 0 ? out[(y - 1) * stride + x] : 0;
      const c = (x >= ch && y > 0) ? out[(y - 1) * stride + x - ch] : 0;
      let r;
      if (f === 0) r = v;
      else if (f === 1) r = (v + a) & 255;
      else if (f === 2) r = (v + b) & 255;
      else if (f === 3) r = (v + ((a + b) >> 1)) & 255;
      else if (f === 4) {
        const pa = Math.abs(b - c), pb = Math.abs(a - c), pc = Math.abs(a + b - 2 * c);
        const pr = (pa <= pb && pa <= pc) ? a : (pb <= pc ? b : c);
        r = (v + pr) & 255;
      } else throw new Error('bad png filter ' + f);
      out[y * stride + x] = r;
    }
  }
  return { width: width, height: height, channels: ch, data: out };
}

const CRC_TABLE = (() => {
  const t = new Int32Array(256);
  for (let n = 0; n < 256; n++) {
    let c = n;
    for (let k = 0; k < 8; k++) c = (c & 1) ? (0xedb88320 ^ (c >>> 1)) : (c >>> 1);
    t[n] = c;
  }
  return t;
})();
function crc32(buf) {
  let c = 0xffffffff;
  for (let i = 0; i < buf.length; i++) c = CRC_TABLE[(c ^ buf[i]) & 255] ^ (c >>> 8);
  return (c ^ 0xffffffff) >>> 0;
}
function chunk(type, data) {
  const len = Buffer.alloc(4); len.writeUInt32BE(data.length, 0);
  const td = Buffer.concat([Buffer.from(type, 'ascii'), data]);
  const crc = Buffer.alloc(4); crc.writeUInt32BE(crc32(td), 0);
  return Buffer.concat([len, td, crc]);
}
function encodePng(img) {
  const { width, height, channels, data } = img;
  const stride = width * channels;
  const raw = Buffer.alloc(height * (stride + 1));
  for (let y = 0; y < height; y++) {
    raw[y * (stride + 1)] = 0; // filter: none
    data.copy(raw, y * (stride + 1) + 1, y * stride, (y + 1) * stride);
  }
  const ihdr = Buffer.alloc(13);
  ihdr.writeUInt32BE(width, 0); ihdr.writeUInt32BE(height, 4);
  ihdr[8] = 8; ihdr[9] = channels === 4 ? 6 : 2;
  return Buffer.concat([
    Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]),
    chunk('IHDR', ihdr),
    chunk('IDAT', zlib.deflateSync(raw, { level: 9 })),
    chunk('IEND', Buffer.alloc(0)),
  ]);
}

// ------------------------------------------------------------------- framing
function crc16(buf) {
  let crc = 0xffff;
  for (let i = 0; i < buf.length; i++) {
    crc ^= buf[i] << 8;
    for (let k = 0; k < 8; k++) crc = (crc & 0x8000) ? ((crc << 1) ^ 0x1021) & 0xffff : (crc << 1) & 0xffff;
  }
  return crc;
}
function frameBytes(payload) {
  const body = Buffer.concat([Buffer.from(MAGIC, 'ascii'), Buffer.from(String(payload), 'utf8')]);
  const c = crc16(body);
  return Buffer.concat([body, Buffer.from([(c >> 8) & 255, c & 255])]);
}
function bitsOf(buf) {
  const bits = [];
  for (const byte of buf) for (let k = 7; k >= 0; k--) bits.push((byte >> k) & 1);
  return bits;
}

// ------------------------------------------------------------- block geometry
function blockRect(img, g) {
  const bw = img.width / GRID, bh = img.height / GRID;
  const gx = g % GRID, gy = Math.floor(g / GRID);
  return {
    x0: Math.floor(gx * bw), x1: Math.max(Math.floor(gx * bw) + 1, Math.floor((gx + 1) * bw)),
    y0: Math.floor(gy * bh), y1: Math.max(Math.floor(gy * bh) + 1, Math.floor((gy + 1) * bh)),
  };
}
function blockMean(img, g) {
  const { width, height, channels, data } = img;
  const r = blockRect(img, g);
  let sum = 0, n = 0;
  for (let y = r.y0; y < r.y1 && y < height; y++) {
    for (let x = r.x0; x < r.x1 && x < width; x++) {
      const i = (y * width + x) * channels;
      sum += (data[i] + data[i + 1] + data[i + 2]) / 3;
      n++;
    }
  }
  return n ? sum / n : 0;
}
function blockMeans(img) {
  const means = new Float64Array(GRID * GRID);
  for (let g = 0; g < GRID * GRID; g++) means[g] = blockMean(img, g);
  return means;
}
function shiftBlock(img, g, delta) {
  const { width, height, channels, data } = img;
  const r = blockRect(img, g);
  for (let y = r.y0; y < r.y1 && y < height; y++) {
    for (let x = r.x0; x < r.x1 && x < width; x++) {
      const i = (y * width + x) * channels;
      for (let c = 0; c < 3; c++) {
        const v = data[i + c] + delta;
        data[i + c] = v < 0 ? 0 : v > 255 ? 255 : v;
      }
    }
  }
}

// -------------------------------------------------------------------- embed
function embed(payload, pngBuf) {
  const img = decodePng(pngBuf);
  const bits = bitsOf(frameBytes(payload));
  const pairCount = Math.floor(GRID * GRID / 2);
  const reps = Math.floor(pairCount / bits.length);
  if (reps < 1) throw new Error('payload too long for image grid');
  const means = blockMeans(img);
  for (let r = 0; r < reps; r++) {
    for (let j = 0; j < bits.length; j++) {
      const pair = r * bits.length + j;
      const a = pair * 2, b = a + 1;
      const target = bits[j] ? DELTA : -DELTA;
      for (let pass = 0; pass < 3; pass++) {
        const diff = means[a] - means[b];
        const need = target - diff;
        if (Math.abs(need) < 1) break;
        const half = Math.round(need / 2);
        shiftBlock(img, a, half);
        shiftBlock(img, b, -half);
        means[a] = blockMean(img, a); means[b] = blockMean(img, b);
        if ((bits[j] && means[a] - means[b] >= DELTA * 0.6) || (!bits[j] && means[a] - means[b] <= -DELTA * 0.6)) break;
      }
    }
  }
  return encodePng(img);
}

// ------------------------------------------------------------------ extract
function bitsToBytes(bits) {
  const bytes = Buffer.alloc(bits.length / 8);
  for (let i = 0; i < bytes.length; i++) {
    let v = 0;
    for (let k = 0; k < 8; k++) v = (v << 1) | bits[i * 8 + k];
    bytes[i] = v;
  }
  return bytes;
}
function frameValid(bits) {
  const bytes = bitsToBytes(bits);
  if (bytes.toString('ascii', 0, 3) !== MAGIC) return null;
  const body = bytes.slice(0, bytes.length - 2);
  const want = (bytes[bytes.length - 2] << 8) | bytes[bytes.length - 1];
  if (crc16(body) !== want) return null;
  return body.toString('utf8', 3);
}
function extract(pngBuf) {
  let img;
  try { img = decodePng(pngBuf); } catch (e) { return null; }
  const means = blockMeans(img);
  const pairCount = Math.floor(GRID * GRID / 2);
  // The frame length is unknown at extract time, so every plausible length
  // is tried: majority-vote the bits for that alignment, then validate the
  // magic + CRC16. If the raw vote fails CRC (a few bits flipped by
  // recompression/resampling), fall back to CRC-guided correction: flip
  // single bits (weakest votes first), then pairs among the weakest —
  // bounded, and a payload is only ever returned when the CRC proves it.
  const MAXF = 51 * 8; // payload <= 48 chars => frame <= 51 bytes
  for (let frameBits = 8 * 8; frameBits <= Math.min(MAXF, pairCount); frameBits += 8) {
    const r = Math.floor(pairCount / frameBits);
    if (r < 1) break;
    const bits = new Array(frameBits).fill(0);
    const margin = new Array(frameBits).fill(0);
    for (let j = 0; j < frameBits; j++) {
      let votes = 0, strength = 0;
      for (let k = 0; k < r; k++) {
        const pair = k * frameBits + j;
        const d = means[pair * 2] - means[pair * 2 + 1];
        if (d > 0) votes++; else votes--;
        strength += Math.abs(d);
      }
      bits[j] = votes > 0 ? 1 : 0;
      margin[j] = Math.abs(votes) * 1000 + strength / r;
    }
    let out = frameValid(bits);
    if (out !== null) return out;
    // Correction is only meaningful when the magic survived — otherwise
    // this alignment is wrong, not merely noisy.
    const probe = bitsToBytes(bits);
    if (probe.toString('ascii', 0, 3) !== MAGIC) continue;
    const order = bits.map(function (_, i) { return i; }).sort(function (a, b) { return margin[a] - margin[b]; });
    for (let s = 0; s < order.length; s++) {
      const cand = bits.slice(); cand[order[s]] ^= 1;
      out = frameValid(cand);
      if (out !== null) return out;
    }
    const weak = order.slice(0, 14);
    for (let x = 0; x < weak.length; x++) {
      for (let y = x + 1; y < weak.length; y++) {
        const cand = bits.slice(); cand[weak[x]] ^= 1; cand[weak[y]] ^= 1;
        out = frameValid(cand);
        if (out !== null) return out;
      }
    }
  }
  return null;
}

export { embed, extract, decodePng, encodePng, GRID, DELTA };
