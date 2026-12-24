import type { AgentKey, Platform, ProviderChoice, VideoEngine } from './types';

export interface ProviderOption {
  value: ProviderChoice;
  label: string;
  modelPlaceholder: string;
  keyUrl: string;
  keyUrlLabel: string;
  isFreeTierDataNotice?: boolean;
  needsBaseUrl?: boolean;
}

export const GEMINI_FREE_TIER_DATA_NOTICE =
  "Gemini free-tier notice: On Google's free tier, Google may use your content to improve its products. Avoid sending private or sensitive material on the free tier.";

export const GOOGLE_VIDEO_FREE_TIER_NOTICE = "Not available on Google's free tier";

export const TRANSPARENT_PNG_TIP =
  'Tip: A PNG with a transparent background looks best.';

export const CHARACTER_RIGHTS_CONSENT_TEXT =
  'I own these images or have permission to use them, and they do not show a real person without their consent or anyone under 18.';

export const CHARACTER_IMAGE_LABELS = [
  'Front',
  'Side',
  'Happy',
  'Thinking',
  'Pointing',
  'Talking',
] as const;

export const MAX_CHARACTER_IMAGES = 6;
export const MAX_RUN_CHARACTERS = 3;

export const PROVIDER_OPTIONS: readonly ProviderOption[] = [
  {
    value: 'gemini',
    label: 'Gemini',
    modelPlaceholder: 'e.g. gemini-2.5-flash',
    keyUrl: 'https://aistudio.google.com/apikey',
    keyUrlLabel: 'Get key at Google AI Studio',
    isFreeTierDataNotice: true,
  },
  {
    value: 'openai',
    label: 'ChatGPT',
    modelPlaceholder: 'e.g. gpt-4o-mini',
    keyUrl: 'https://platform.openai.com/api-keys',
    keyUrlLabel: 'Get key at OpenAI Platform',
  },
  {
    value: 'deepseek',
    label: 'DeepSeek',
    modelPlaceholder: 'e.g. deepseek-chat',
    keyUrl: 'https://platform.deepseek.com/api_keys',
    keyUrlLabel: 'Get key at DeepSeek Platform',
  },
  {
    value: 'claude',
    label: 'Claude',
    modelPlaceholder: 'e.g. claude-sonnet-4-5',
    keyUrl: 'https://console.anthropic.com/settings/keys',
    keyUrlLabel: 'Get key at Anthropic Console',
  },
  {
    value: 'groq',
    label: 'Groq',
    modelPlaceholder: 'e.g. llama-3.3-70b-versatile',
    keyUrl: 'https://console.groq.com/keys',
    keyUrlLabel: 'Get key at Groq Console',
  },
  {
    value: 'custom',
    label: 'Custom',
    modelPlaceholder: 'Enter model ID',
    keyUrl: '',
    keyUrlLabel: 'Enter your OpenAI-compatible base URL and key',
    needsBaseUrl: true,
  },
];

export interface AgentMeta {
  key: AgentKey;
  label: string;
  description: string;
  defaultProvider: ProviderChoice;
}

export const AGENT_OPTIONS: readonly AgentMeta[] = [
  {
    key: 'content',
    label: 'Content',
    description: 'Scripts, scene plans, hooks, captions, and hashtags.',
    defaultProvider: 'gemini',
  },
  {
    key: 'video_gen',
    label: 'Video',
    description: 'Visual scene generation and animation code.',
    defaultProvider: 'gemini',
  },
  {
    key: 'qc',
    label: 'Quality Check',
    description: 'Checks script, caption, hashtags, and video quality before approval.',
    defaultProvider: 'gemini',
  },
  {
    key: 'insight',
    label: 'Insights',
    description: 'Post tagging, comment analysis, and recommendations.',
    defaultProvider: 'gemini',
  },
];

export const PLATFORM_OPTIONS: readonly { value: Platform; label: string }[] = [
  { value: 'instagram', label: 'Instagram' },
  { value: 'youtube', label: 'YouTube' },
];

export const VIDEO_ENGINE_OPTIONS: readonly {
  value: VideoEngine;
  label: string;
  hint: string;
  freeTierNotice?: string;
}[] = [
  {
    value: 'ai_code',
    label: 'AI-coded animation',
    hint: 'Clean motion graphics rendered locally from code.',
  },
  {
    value: 'google_video',
    label: 'Google Video (Omni)',
    hint: 'Direct video clip generation using your Gemini key.',
    freeTierNotice: GOOGLE_VIDEO_FREE_TIER_NOTICE,
  },
];

export const VOICE_OPTIONS: readonly { value: string; label: string }[] = [
  { value: 'en-IN-PrabhatNeural', label: 'English (India) — Prabhat' },
  { value: 'en-IN-NeerjaNeural', label: 'English (India) — Neerja' },
  { value: 'en-US-AriaNeural', label: 'English (US) — Aria' },
  { value: 'en-US-GuyNeural', label: 'English (US) — Guy' },
  { value: 'en-GB-SoniaNeural', label: 'English (UK) — Sonia' },
];

export const DEFAULT_VOICE = 'en-IN-PrabhatNeural';

export interface PipelineStageMeta {
  key: 'content' | 'video' | 'voice_subtitles' | 'qc';
  label: string;
  description: string;
}

export const PIPELINE_STAGES: readonly PipelineStageMeta[] = [
  {
    key: 'content',
    label: 'Content & Script',
    description: 'Writing the hook, narration, scenes, caption, and hashtags.',
  },
  {
    key: 'video',
    label: 'Generating Video',
    description: 'Building the visual scenes for your Reel.',
  },
  {
    key: 'voice_subtitles',
    label: 'Voice & Subtitles',
    description: 'Recording narration and syncing timed captions.',
  },
  {
    key: 'qc',
    label: 'Quality Check',
    description: 'Checking rules, hook length, hashtags, and video specs.',
  },
];

export const CAPTION_MAX_LEN = 2200;
export const HOOK_RECOMMENDED_MAX_LEN = 125;
export const TITLE_MAX_LEN = 100;
export const HASHTAGS_MIN = 3;
export const HASHTAGS_MAX = 5;

export function getProviderMeta(value: ProviderChoice | null | undefined): ProviderOption | undefined {
  if (!value) return undefined;
  return PROVIDER_OPTIONS.find((p) => p.value === value);
}

export function getProviderLabel(value: ProviderChoice | null | undefined): string {
  if (!value) return 'None';
  return getProviderMeta(value)?.label ?? value;
}

export function getProviderPlaceholder(value: ProviderChoice | null | undefined): string {
  if (!value) return 'Enter model ID';
  return getProviderMeta(value)?.modelPlaceholder ?? 'Enter model ID';
}
