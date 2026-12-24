export const INSTAGRAM_MAX_CAPTION_LENGTH = 2200;
export const INSTAGRAM_MAX_HASHTAGS = 5;
export const INSTAGRAM_MIN_HASHTAGS = 3;
export const INSTAGRAM_MAX_HOOK_LENGTH = 125;
export const YOUTUBE_MAX_TITLE_LENGTH = 100;
export const YOUTUBE_MAX_DESCRIPTION_LENGTH = 5000;

export type QcSeverity = 'blocker' | 'warn';

export interface QcCheck {
  name: string;
  passed: boolean;
  severity: QcSeverity;
  detail: string;
}

export interface QcReport {
  passed: boolean;
  blockers: string[];
  warnings: string[];
  checks: QcCheck[];
  video_sha256?: string;
  ai_review?: unknown;
  [key: string]: unknown;
}

export interface TextQcInput {
  title?: string;
  caption?: string;
  hashtags?: string[];
  platform_text?: {
    instagram?: { caption?: string };
    youtube?: { title?: string; description?: string };
  };
}

/**
 * Normalize and deduplicate a list of hashtags (preserving first-seen order).
 */
export function normalizeHashtags(hashtags: readonly string[] = []): string[] {
  const seen = new Set<string>();
  const out: string[] = [];

  for (const raw of hashtags) {
    if (typeof raw !== 'string') continue;
    let cleaned = raw.trim();
    if (!cleaned) continue;
    if (!cleaned.startsWith('#')) {
      cleaned = `#${cleaned}`;
    }
    const lower = cleaned.toLowerCase();
    if (!seen.has(lower)) {
      seen.add(lower);
      out.push(cleaned);
    }
  }

  return out;
}

/**
 * Mirror of Python agents/qc/checks/text.py extract_deduped_hashtags.
 */
export function extractDedupedHashtags(
  caption: string,
  hashtagsList: readonly string[] = [],
): string[] {
  const seen = new Set<string>();
  const deduped: string[] = [];

  for (const tag of hashtagsList) {
    if (typeof tag !== 'string') continue;
    let cleaned = tag.trim();
    if (!cleaned) continue;
    if (!cleaned.startsWith('#')) {
      cleaned = `#${cleaned}`;
    }
    const lower = cleaned.toLowerCase();
    if (!seen.has(lower)) {
      seen.add(lower);
      deduped.push(cleaned);
    }
  }

  const matches = (caption || '').match(/#[a-zA-Z0-9_]+/g) ?? [];
  for (const tag of matches) {
    const cleaned = tag.trim();
    const lower = cleaned.toLowerCase();
    if (!seen.has(lower)) {
      seen.add(lower);
      deduped.push(cleaned);
    }
  }

  return deduped;
}

/**
 * Mirror of Python agents/qc/checks/text.py check_text_compliance.
 */
export function checkTextCompliance(
  plan: TextQcInput,
  platforms: readonly string[] = ['instagram'],
): QcCheck[] {
  const checks: QcCheck[] = [];

  const igData = plan.platform_text?.instagram;
  const ytData = plan.platform_text?.youtube;

  const igCaption =
    igData && typeof igData.caption === 'string'
      ? igData.caption
      : (plan.caption ?? '');
  const ytTitle =
    ytData && typeof ytData.title === 'string'
      ? ytData.title
      : (plan.title ?? '');
  const ytDescription =
    ytData && typeof ytData.description === 'string'
      ? ytData.description
      : (plan.caption ?? '');

  const rawHashtags = Array.isArray(plan.hashtags) ? plan.hashtags : [];

  // Check 1: Non-empty required fields per platform (blocker)
  for (const p of platforms) {
    if (p === 'instagram') {
      if (igCaption.trim().length > 0) {
        checks.push({
          name: 'text_instagram_caption_present',
          passed: true,
          severity: 'blocker',
          detail: `Instagram caption present (${igCaption.length} characters)`,
        });
      } else {
        checks.push({
          name: 'text_instagram_caption_present',
          passed: false,
          severity: 'blocker',
          detail: 'Instagram caption is empty or missing',
        });
      }
    } else if (p === 'youtube') {
      if (ytTitle.trim().length > 0) {
        checks.push({
          name: 'text_youtube_title_present',
          passed: true,
          severity: 'blocker',
          detail: `YouTube title present (${ytTitle.length} characters)`,
        });
      } else {
        checks.push({
          name: 'text_youtube_title_present',
          passed: false,
          severity: 'blocker',
          detail: 'YouTube title is empty or missing',
        });
      }
    }
  }

  // Instagram rules
  if (platforms.includes('instagram')) {
    const capLen = igCaption.length;
    checks.push(
      capLen <= INSTAGRAM_MAX_CAPTION_LENGTH
        ? {
            name: 'text_instagram_caption_length',
            passed: true,
            severity: 'blocker',
            detail: `Caption length ${capLen} <= ${INSTAGRAM_MAX_CAPTION_LENGTH} characters`,
          }
        : {
            name: 'text_instagram_caption_length',
            passed: false,
            severity: 'blocker',
            detail: `Caption length ${capLen} exceeds ${INSTAGRAM_MAX_CAPTION_LENGTH} characters`,
          },
    );

    const dedupedTags = extractDedupedHashtags(igCaption, rawHashtags);
    const tagCount = dedupedTags.length;

    checks.push(
      tagCount <= INSTAGRAM_MAX_HASHTAGS
        ? {
            name: 'text_instagram_hashtags_max',
            passed: true,
            severity: 'blocker',
            detail: `Hashtag count ${tagCount} <= ${INSTAGRAM_MAX_HASHTAGS} limit`,
          }
        : {
            name: 'text_instagram_hashtags_max',
            passed: false,
            severity: 'blocker',
            detail: `Hashtag count ${tagCount} exceeds ${INSTAGRAM_MAX_HASHTAGS} limit (${dedupedTags.join(', ')})`,
          },
    );

    checks.push(
      tagCount >= INSTAGRAM_MIN_HASHTAGS
        ? {
            name: 'text_instagram_hashtags_min',
            passed: true,
            severity: 'warn',
            detail: `Hashtag count ${tagCount} >= ${INSTAGRAM_MIN_HASHTAGS} recommended minimum`,
          }
        : {
            name: 'text_instagram_hashtags_min',
            passed: false,
            severity: 'warn',
            detail: `Hashtag count ${tagCount} below ${INSTAGRAM_MIN_HASHTAGS} recommended minimum`,
          },
    );

    const firstLine = igCaption ? igCaption.split('\n')[0].trim() : '';
    const hookLen = firstLine.length;
    checks.push(
      hookLen <= INSTAGRAM_MAX_HOOK_LENGTH
        ? {
            name: 'text_instagram_hook_length',
            passed: true,
            severity: 'warn',
            detail: `First line hook length ${hookLen} <= ${INSTAGRAM_MAX_HOOK_LENGTH} characters`,
          }
        : {
            name: 'text_instagram_hook_length',
            passed: false,
            severity: 'warn',
            detail: `First line hook length ${hookLen} exceeds ${INSTAGRAM_MAX_HOOK_LENGTH} characters`,
          },
    );
  }

  // YouTube rules
  if (platforms.includes('youtube')) {
    const titleLen = ytTitle.length;
    if (titleLen > 0 && titleLen <= YOUTUBE_MAX_TITLE_LENGTH) {
      checks.push({
        name: 'text_youtube_title_length',
        passed: true,
        severity: 'blocker',
        detail: `YouTube title length ${titleLen} <= ${YOUTUBE_MAX_TITLE_LENGTH} characters`,
      });
    } else if (titleLen > YOUTUBE_MAX_TITLE_LENGTH) {
      checks.push({
        name: 'text_youtube_title_length',
        passed: false,
        severity: 'blocker',
        detail: `YouTube title length ${titleLen} exceeds ${YOUTUBE_MAX_TITLE_LENGTH} characters`,
      });
    }

    const descLen = ytDescription.length;
    checks.push(
      descLen <= YOUTUBE_MAX_DESCRIPTION_LENGTH
        ? {
            name: 'text_youtube_description_length',
            passed: true,
            severity: 'blocker',
            detail: `YouTube description length ${descLen} <= ${YOUTUBE_MAX_DESCRIPTION_LENGTH} characters`,
          }
        : {
            name: 'text_youtube_description_length',
            passed: false,
            severity: 'blocker',
            detail: `YouTube description length ${descLen} exceeds ${YOUTUBE_MAX_DESCRIPTION_LENGTH} characters`,
          },
    );
  }

  return checks;
}

export function buildQcReport(
  checks: readonly QcCheck[],
  base: Record<string, unknown> = {},
): QcReport {
  const blockers = checks
    .filter((c) => c.severity === 'blocker' && !c.passed)
    .map((c) => c.detail);
  const warnings = checks
    .filter((c) => c.severity === 'warn' && !c.passed)
    .map((c) => c.detail);

  return {
    ...base,
    passed: blockers.length === 0,
    blockers,
    warnings,
    checks: [...checks],
  };
}

export function runTextQc(
  plan: TextQcInput,
  platforms: readonly string[] = ['instagram'],
): QcReport {
  const checks = checkTextCompliance(plan, platforms);
  return buildQcReport(checks);
}

/**
 * Merge newly computed text checks into an existing qc_report,
 * preserving video/audio/subtitle checks and extra fields like video_sha256.
 */
export function mergeTextChecksIntoQcReport(
  existingReport: Record<string, unknown> | null | undefined,
  textChecks: readonly QcCheck[],
): QcReport {
  const base: Record<string, unknown> =
    existingReport && typeof existingReport === 'object'
      ? { ...existingReport }
      : {};

  const existingChecks = Array.isArray(base.checks)
    ? (base.checks as QcCheck[]).filter(
        (c) =>
          c &&
          typeof c === 'object' &&
          typeof c.name === 'string' &&
          !c.name.startsWith('text_'),
      )
    : [];

  return buildQcReport([...existingChecks, ...textChecks], base);
}
