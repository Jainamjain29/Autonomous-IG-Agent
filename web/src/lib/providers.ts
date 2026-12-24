import type { AgentKey, Platform, ProviderChoice, VideoEngine } from './types';

export interface ProviderOption {
  value: ProviderChoice;
  label: string;
  modelPlaceholder: string;
}

export const PROVIDER_OPTIONS: readonly ProviderOption[] = [
  { value: 'gemini', label: 'Gemini', modelPlaceholder: 'e.g. gemini-3-flash-preview' },
  { value: 'openai', label: 'ChatGPT', modelPlaceholder: 'e.g. gpt-4o-mini' },
  { value: 'deepseek', label: 'DeepSeek', modelPlaceholder: 'e.g. deepseek-chat' },
  { value: 'claude', label: 'Claude', modelPlaceholder: 'e.g. claude-sonnet-4-5' },
  { value: 'groq', label: 'Groq', modelPlaceholder: 'e.g. llama-3.3-70b-versatile' },
  { value: 'custom', label: 'Custom', modelPlaceholder: 'Enter model ID' },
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
    description: 'Optional review suggestions before approval.',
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

export function getProviderLabel(value: ProviderChoice | null | undefined): string {
  if (!value) return 'None';
  return PROVIDER_OPTIONS.find((p) => p.value === value)?.label ?? value;
}

export function getProviderPlaceholder(value: ProviderChoice | null | undefined): string {
  if (!value) return 'Enter model ID';
  return PROVIDER_OPTIONS.find((p) => p.value === value)?.modelPlaceholder ?? 'Enter model ID';
}
