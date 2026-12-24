import {
  createCipheriv,
  createDecipheriv,
  createHmac,
  randomBytes,
  timingSafeEqual,
} from 'node:crypto';

const FERNET_VERSION = 0x80;
const MIN_TOKEN_BYTES = 1 + 8 + 16 + 16 + 32; // 73 bytes
const MAX_CLOCK_SKEW_SECONDS = 60n;
const URLSAFE_BASE64_RE = /^[A-Za-z0-9_-]+=*$/;

interface FernetKeys {
  signingKey: Buffer;
  encryptionKey: Buffer;
}

function toUrlSafeBase64(buf: Buffer): string {
  return buf.toString('base64').replace(/\+/g, '-').replace(/\//g, '_');
}

function fromUrlSafeBase64(value: string): Buffer {
  const trimmed = value.trim();
  if (!trimmed || !URLSAFE_BASE64_RE.test(trimmed)) {
    throw new Error('Invalid URL-safe base64 encoding');
  }
  if (trimmed.length % 4 !== 0) {
    throw new Error('Invalid base64 padding');
  }
  const standard = trimmed.replace(/-/g, '+').replace(/_/g, '/');
  const decoded = Buffer.from(standard, 'base64');
  // Reject non-canonical base64 strings
  if (toUrlSafeBase64(decoded) !== trimmed) {
    throw new Error('Non-canonical base64 encoding');
  }
  return decoded;
}

function decodeMasterKey(masterKey: string): FernetKeys {
  let raw: Buffer;
  try {
    raw = fromUrlSafeBase64(masterKey);
  } catch {
    throw new Error('Invalid SETTINGS_MASTER_KEY format');
  }
  if (raw.length !== 32) {
    throw new Error('SETTINGS_MASTER_KEY must decode to 32 bytes');
  }
  return {
    signingKey: raw.subarray(0, 16),
    encryptionKey: raw.subarray(16, 32),
  };
}

/**
 * Encrypt plaintext according to the Fernet token specification
 * (compatible byte-for-byte with Python cryptography.fernet.Fernet).
 */
export function encryptFernet(
  plaintext: string,
  masterKey: string,
  nowSeconds?: number,
  iv?: Buffer,
): string {
  const { signingKey, encryptionKey } = decodeMasterKey(masterKey);

  const ts =
    nowSeconds !== undefined
      ? BigInt(Math.floor(nowSeconds))
      : BigInt(Math.floor(Date.now() / 1000));
  if (ts < 0n) {
    throw new Error('Timestamp must be non-negative');
  }

  const ivBytes = iv ?? randomBytes(16);
  if (ivBytes.length !== 16) {
    throw new Error('Fernet IV must be exactly 16 bytes');
  }

  const header = Buffer.alloc(1 + 8 + 16);
  header[0] = FERNET_VERSION;
  header.writeBigUInt64BE(ts, 1);
  ivBytes.copy(header, 9);

  const cipher = createCipheriv('aes-128-cbc', encryptionKey, ivBytes);
  const ciphertext = Buffer.concat([
    cipher.update(Buffer.from(plaintext, 'utf8')),
    cipher.final(),
  ]);

  const payload = Buffer.concat([header, ciphertext]);
  const hmac = createHmac('sha256', signingKey).update(payload).digest();

  return toUrlSafeBase64(Buffer.concat([payload, hmac]));
}

/**
 * Decrypt and authenticate a Fernet token (compatible with Python cryptography.fernet.Fernet).
 */
export function decryptFernet(
  token: string,
  masterKey: string,
  ttlSeconds?: number,
  nowSeconds?: number,
): string {
  const fail = () =>
    new Error('Decryption failed: invalid SETTINGS_MASTER_KEY or corrupted ciphertext');

  let signingKey: Buffer;
  let encryptionKey: Buffer;
  try {
    ({ signingKey, encryptionKey } = decodeMasterKey(masterKey));
  } catch {
    throw fail();
  }

  let data: Buffer;
  try {
    data = fromUrlSafeBase64(token);
  } catch {
    throw fail();
  }

  if (data.length < MIN_TOKEN_BYTES) {
    throw fail();
  }

  if (data[0] !== FERNET_VERSION) {
    throw fail();
  }

  const payload = data.subarray(0, data.length - 32);
  const providedHmac = data.subarray(data.length - 32);
  const expectedHmac = createHmac('sha256', signingKey).update(payload).digest();

  if (
    providedHmac.length !== expectedHmac.length ||
    !timingSafeEqual(providedHmac, expectedHmac)
  ) {
    throw fail();
  }

  if (ttlSeconds !== undefined) {
    const tokenTs = payload.readBigUInt64BE(1);
    const now =
      nowSeconds !== undefined
        ? BigInt(Math.floor(nowSeconds))
        : BigInt(Math.floor(Date.now() / 1000));
    if (tokenTs + BigInt(Math.floor(ttlSeconds)) < now) {
      throw fail();
    }
    if (now + MAX_CLOCK_SKEW_SECONDS < tokenTs) {
      throw fail();
    }
  }

  const iv = payload.subarray(9, 25);
  const ciphertext = payload.subarray(25);
  if (ciphertext.length === 0 || ciphertext.length % 16 !== 0) {
    throw fail();
  }

  try {
    const decipher = createDecipheriv('aes-128-cbc', encryptionKey, iv);
    const plaintext = Buffer.concat([
      decipher.update(ciphertext),
      decipher.final(),
    ]);
    return plaintext.toString('utf8');
  } catch {
    throw fail();
  }
}
