export const MAX_CHARACTER_IMAGE_BYTES = 5 * 1024 * 1024; // 5 MB
export const MAX_CHARACTER_IMAGE_DIMENSION = 1536;
export const MAX_VIDEO_UPLOAD_BYTES = 50 * 1024 * 1024; // 50 MB

export type AllowedImageMime = 'image/png' | 'image/jpeg' | 'image/webp';
export type AllowedImageExt = 'png' | 'jpg' | 'webp';
export type AllowedVideoMime = 'video/mp4' | 'video/quicktime' | 'video/webm';
export type AllowedVideoExt = 'mp4' | 'mov' | 'webm';

const ALLOWED_IMAGE_MIME_SET = new Set<string>(['image/png', 'image/jpeg', 'image/webp']);
const ALLOWED_VIDEO_MIME_SET = new Set<string>(['video/mp4', 'video/quicktime', 'video/webm']);

const PNG_MAGIC = [0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a];

export interface ValidatedImageInfo {
  mimeType: AllowedImageMime;
  ext: AllowedImageExt;
}

export interface ProcessedCharacterImage extends ValidatedImageInfo {
  blob: Blob;
  width: number;
  height: number;
  exifStripped: boolean;
}

export interface ValidatedVideoInfo {
  mimeType: AllowedVideoMime;
  ext: AllowedVideoExt;
}

function getFileExtension(name: string): string {
  const idx = name.lastIndexOf('.');
  if (idx < 0) return '';
  return name.slice(idx + 1).toLowerCase();
}

function looksLikeSvg(bytes: Uint8Array): boolean {
  const sampleLen = Math.min(bytes.length, 512);
  if (sampleLen === 0) return false;
  let text = '';
  for (let i = 0; i < sampleLen; i += 1) {
    text += String.fromCharCode(bytes[i]);
  }
  const cleaned = text
    .replace(/^\uFEFF/, '')
    .replace(/^\s+/, '')
    .replace(/^<\?xml[\s\S]*?\?>/i, '')
    .replace(/<!--[\s\S]*?-->/g, '')
    .replace(/^\s+/, '')
    .toLowerCase();
  return cleaned.startsWith('<svg') || cleaned.includes('<svg ') || cleaned.includes('<svg>');
}

export function detectImageTypeFromBytes(
  bytes: Uint8Array,
): AllowedImageMime | 'image/svg+xml' | null {
  if (bytes.length >= 8) {
    let isPng = true;
    for (let i = 0; i < PNG_MAGIC.length; i += 1) {
      if (bytes[i] !== PNG_MAGIC[i]) {
        isPng = false;
        break;
      }
    }
    if (isPng) return 'image/png';
  }

  if (bytes.length >= 3 && bytes[0] === 0xff && bytes[1] === 0xd8 && bytes[2] === 0xff) {
    return 'image/jpeg';
  }

  if (
    bytes.length >= 12 &&
    bytes[0] === 0x52 && // R
    bytes[1] === 0x49 && // I
    bytes[2] === 0x46 && // F
    bytes[3] === 0x46 && // F
    bytes[8] === 0x57 && // W
    bytes[9] === 0x45 && // E
    bytes[10] === 0x42 && // B
    bytes[11] === 0x50 // P
  ) {
    return 'image/webp';
  }

  if (looksLikeSvg(bytes)) {
    return 'image/svg+xml';
  }

  return null;
}

function mimeToExt(mime: AllowedImageMime): AllowedImageExt {
  if (mime === 'image/png') return 'png';
  if (mime === 'image/webp') return 'webp';
  return 'jpg';
}

function extToExpectedMime(ext: string): AllowedImageMime | null {
  if (ext === 'png') return 'image/png';
  if (ext === 'jpg' || ext === 'jpeg') return 'image/jpeg';
  if (ext === 'webp') return 'image/webp';
  return null;
}

async function readHeadBytes(file: File, length = 512): Promise<Uint8Array> {
  const slice = file.slice(0, length);
  if (typeof slice.arrayBuffer === 'function') {
    return new Uint8Array(await slice.arrayBuffer());
  }
  return await new Promise<Uint8Array>((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      if (reader.result instanceof ArrayBuffer) {
        resolve(new Uint8Array(reader.result));
      } else {
        reject(new Error('Could not read image bytes.'));
      }
    };
    reader.onerror = () => reject(new Error('Could not read image bytes.'));
    reader.readAsArrayBuffer(slice);
  });
}

export async function validateCharacterImageFile(file: File): Promise<ValidatedImageInfo> {
  const ext = getFileExtension(file.name);
  const declaredMime = (file.type || '').toLowerCase();

  if (file.size === 0) {
    throw new Error('This image file is empty. Please choose another file.');
  }

  if (file.size > MAX_CHARACTER_IMAGE_BYTES) {
    throw new Error(
      `Image is too large (${formatFileSize(file.size)}). Maximum allowed size is 5 MB.`,
    );
  }

  if (ext === 'svg' || declaredMime === 'image/svg+xml') {
    throw new Error('SVG files are not allowed. Please upload a PNG, JPG, or WebP image.');
  }

  if (declaredMime && !ALLOWED_IMAGE_MIME_SET.has(declaredMime)) {
    throw new Error('Only PNG, JPG, and WebP images are supported.');
  }

  const head = await readHeadBytes(file, 512);
  const detected = detectImageTypeFromBytes(head);

  if (detected === 'image/svg+xml') {
    throw new Error('SVG files are not allowed. Please upload a PNG, JPG, or WebP image.');
  }

  if (!detected) {
    throw new Error(
      'This file does not appear to be a valid PNG, JPG, or WebP image.',
    );
  }

  const expectedByExt = extToExpectedMime(ext);
  if (expectedByExt && expectedByExt !== detected) {
    throw new Error(
      `This file does not match its .${ext} extension. Please upload a genuine PNG, JPG, or WebP image.`,
    );
  }

  if (ext && !expectedByExt) {
    throw new Error('Only .png, .jpg, .jpeg, and .webp files are allowed.');
  }

  return {
    mimeType: detected,
    ext: mimeToExt(detected),
  };
}

function loadHtmlImage(url: string): Promise<HTMLImageElement> {
  return new Promise((resolve, reject) => {
    const img = new Image();
    img.onload = () => resolve(img);
    img.onerror = () => reject(new Error('Could not decode image.'));
    img.src = url;
  });
}

function canvasToBlob(
  canvas: HTMLCanvasElement,
  mimeType: AllowedImageMime,
  quality?: number,
): Promise<Blob | null> {
  return new Promise((resolve) => {
    if (typeof canvas.toBlob !== 'function') {
      resolve(null);
      return;
    }
    canvas.toBlob((blob) => resolve(blob), mimeType, quality);
  });
}

export async function processCharacterImage(file: File): Promise<ProcessedCharacterImage> {
  const validated = await validateCharacterImageFile(file);

  const canUseCanvas =
    typeof document !== 'undefined' &&
    typeof URL !== 'undefined' &&
    typeof URL.createObjectURL === 'function' &&
    typeof Image !== 'undefined';

  if (!canUseCanvas) {
    return {
      ...validated,
      blob: new Blob([file], { type: validated.mimeType }),
      width: 0,
      height: 0,
      exifStripped: false,
    };
  }

  const objectUrl = URL.createObjectURL(file);
  try {
    const canvas = document.createElement('canvas');
    const ctx = canvas.getContext('2d');
    if (!ctx) {
      return {
        ...validated,
        blob: new Blob([file], { type: validated.mimeType }),
        width: 0,
        height: 0,
        exifStripped: false,
      };
    }

    const img = await loadHtmlImage(objectUrl);
    const srcW = img.naturalWidth || img.width;
    const srcH = img.naturalHeight || img.height;
    if (!srcW || !srcH) {
      return {
        ...validated,
        blob: new Blob([file], { type: validated.mimeType }),
        width: 0,
        height: 0,
        exifStripped: false,
      };
    }

    const maxSide = Math.max(srcW, srcH);
    const scale = maxSide > MAX_CHARACTER_IMAGE_DIMENSION
      ? MAX_CHARACTER_IMAGE_DIMENSION / maxSide
      : 1;
    const targetW = Math.max(1, Math.round(srcW * scale));
    const targetH = Math.max(1, Math.round(srcH * scale));

    canvas.width = targetW;
    canvas.height = targetH;
    // Re-drawing onto canvas drops EXIF / GPS / camera metadata and keeps PNG alpha.
    ctx.clearRect(0, 0, targetW, targetH);
    ctx.drawImage(img, 0, 0, targetW, targetH);

    const quality = validated.mimeType === 'image/png' ? undefined : 0.88;
    const blob = await canvasToBlob(canvas, validated.mimeType, quality);
    if (!blob) {
      return {
        ...validated,
        blob: new Blob([file], { type: validated.mimeType }),
        width: targetW,
        height: targetH,
        exifStripped: false,
      };
    }

    return {
      ...validated,
      blob,
      width: targetW,
      height: targetH,
      exifStripped: true,
    };
  } catch {
    // Graceful fallback in environments where image decoding via canvas is unavailable (e.g., jsdom).
    return {
      ...validated,
      blob: new Blob([file], { type: validated.mimeType }),
      width: 0,
      height: 0,
      exifStripped: false,
    };
  } finally {
    if (typeof URL.revokeObjectURL === 'function') {
      URL.revokeObjectURL(objectUrl);
    }
  }
}

export function validateVideoFile(file: File): ValidatedVideoInfo {
  const ext = getFileExtension(file.name);
  const declaredMime = (file.type || '').toLowerCase();

  if (file.size === 0) {
    throw new Error('This video file is empty. Please choose another file.');
  }

  if (file.size > MAX_VIDEO_UPLOAD_BYTES) {
    throw new Error(
      `Video is too large (${formatFileSize(file.size)}). Maximum allowed size is 50 MB.`,
    );
  }

  if (declaredMime && !ALLOWED_VIDEO_MIME_SET.has(declaredMime)) {
    throw new Error('Only MP4, MOV, and WebM videos are supported.');
  }

  let resolvedExt: AllowedVideoExt | null = null;
  let resolvedMime: AllowedVideoMime | null = null;

  if (ext === 'mp4' || declaredMime === 'video/mp4') {
    resolvedExt = 'mp4';
    resolvedMime = 'video/mp4';
  } else if (ext === 'mov' || declaredMime === 'video/quicktime') {
    resolvedExt = 'mov';
    resolvedMime = 'video/quicktime';
  } else if (ext === 'webm' || declaredMime === 'video/webm') {
    resolvedExt = 'webm';
    resolvedMime = 'video/webm';
  }

  if (!resolvedExt || !resolvedMime) {
    throw new Error('Only MP4, MOV, and WebM videos are supported.');
  }

  return { mimeType: resolvedMime, ext: resolvedExt };
}

export function formatFileSize(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

export function safeUuid(): string {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return crypto.randomUUID();
  }
  return `${Date.now().toString(16)}-${Math.random().toString(16).slice(2, 10)}`;
}
