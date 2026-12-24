import { useState, type FormEvent } from 'react';
import {
  DEFAULT_VOICE,
  PLATFORM_OPTIONS,
  VIDEO_ENGINE_OPTIONS,
  VOICE_OPTIONS,
} from '../lib/providers';
import type { DraftRunInput, Platform, RunMode, VideoEngine } from '../lib/types';
import { ErrorBanner } from './StateBlocks';

export function ReelForm({
  initial,
  submitLabel,
  submittingLabel,
  onSubmit,
  onCancel,
}: {
  initial?: Partial<DraftRunInput>;
  submitLabel: string;
  submittingLabel: string;
  onSubmit: (input: DraftRunInput) => Promise<void>;
  onCancel?: () => void;
}) {
  const [mode, setMode] = useState<RunMode>(initial?.mode ?? 'topic');
  const [topic, setTopic] = useState(initial?.topic ?? '');
  const [script, setScript] = useState(initial?.script ?? '');
  const [characterDescription, setCharacterDescription] = useState(
    initial?.character_description ?? '',
  );
  const [platforms, setPlatforms] = useState<Platform[]>(
    initial?.platforms && initial.platforms.length > 0 ? initial.platforms : ['instagram'],
  );
  const [videoEngine, setVideoEngine] = useState<VideoEngine>(
    initial?.video_engine ?? 'ai_code',
  );
  const [voice, setVoice] = useState(initial?.voice ?? DEFAULT_VOICE);
  const [error, setError] = useState('');
  const [submitting, setSubmitting] = useState(false);

  const togglePlatform = (platform: Platform) => {
    setPlatforms((prev) =>
      prev.includes(platform) ? prev.filter((p) => p !== platform) : [...prev, platform],
    );
  };

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault();
    setError('');

    if (mode === 'topic' && !topic.trim()) {
      setError('Enter a topic for your Reel.');
      return;
    }
    if (mode === 'script' && !script.trim()) {
      setError('Paste the script for your Reel.');
      return;
    }
    if (mode === 'character' && !characterDescription.trim()) {
      setError('Describe the character for your Reel.');
      return;
    }
    if (platforms.length === 0) {
      setError('Choose at least one platform.');
      return;
    }

    setSubmitting(true);
    try {
      await onSubmit({
        mode,
        topic: topic.trim(),
        script: script.trim(),
        character_description: characterDescription.trim(),
        platforms,
        video_engine: videoEngine,
        voice,
      });
    } catch (err) {
      setError(
        err instanceof Error && err.message
          ? err.message
          : 'Could not save draft. Please try again.',
      );
    } finally {
      setSubmitting(false);
    }
  };

  const activeEngineHint = VIDEO_ENGINE_OPTIONS.find((opt) => opt.value === videoEngine)?.hint;

  return (
    <form className="form form-compact" onSubmit={handleSubmit} noValidate>
      {error && <ErrorBanner message={error} />}

      <div className="field">
        <span className="field-label">Input mode</span>
        <div className="mode-tabs" role="tablist" aria-label="Reel input mode">
          {(
            [
              { value: 'topic', label: 'Topic' },
              { value: 'script', label: 'Script' },
              { value: 'character', label: 'Character' },
            ] as const
          ).map((tab) => (
            <button
              key={tab.value}
              type="button"
              role="tab"
              aria-selected={mode === tab.value}
              id={`mode-tab-${tab.value}`}
              className={`mode-tab${mode === tab.value ? ' active' : ''}`}
              onClick={() => setMode(tab.value)}
            >
              {tab.label}
            </button>
          ))}
        </div>
      </div>

      {mode === 'topic' && (
        <div className="field">
          <label className="field-label" htmlFor="reel-topic">
            Topic
          </label>
          <input
            id="reel-topic"
            className="input"
            type="text"
            placeholder="What is an AI agent?"
            value={topic}
            onChange={(e) => setTopic(e.target.value)}
          />
          <span className="field-hint">
            A short, clear idea we can turn into scenes and narration.
          </span>
        </div>
      )}

      {mode === 'script' && (
        <>
          <div className="field">
            <label className="field-label" htmlFor="reel-topic">
              Title (optional)
            </label>
            <input
              id="reel-topic"
              className="input"
              type="text"
              placeholder="Give this script a label"
              value={topic}
              onChange={(e) => setTopic(e.target.value)}
            />
          </div>
          <div className="field">
            <label className="field-label" htmlFor="reel-script">
              Script
            </label>
            <textarea
              id="reel-script"
              className="textarea"
              rows={6}
              placeholder="Write or paste the exact narration you want spoken."
              value={script}
              onChange={(e) => setScript(e.target.value)}
            />
          </div>
        </>
      )}

      {mode === 'character' && (
        <>
          <div className="field">
            <label className="field-label" htmlFor="reel-topic">
              Topic (optional)
            </label>
            <input
              id="reel-topic"
              className="input"
              type="text"
              placeholder="What is the Reel about?"
              value={topic}
              onChange={(e) => setTopic(e.target.value)}
            />
          </div>
          <div className="field">
            <label className="field-label" htmlFor="reel-character">
              Character description
            </label>
            <textarea
              id="reel-character"
              className="textarea"
              rows={4}
              placeholder="Describe the character's look, outfit, and style."
              value={characterDescription}
              onChange={(e) => setCharacterDescription(e.target.value)}
            />
          </div>
        </>
      )}

      <div className="field">
        <span className="field-label">Platform</span>
        <div className="check-row">
          {PLATFORM_OPTIONS.map((opt) => {
            const checked = platforms.includes(opt.value);
            return (
              <label
                key={opt.value}
                className={`check-option${checked ? ' selected' : ''}`}
                htmlFor={`platform-${opt.value}`}
              >
                <input
                  id={`platform-${opt.value}`}
                  type="checkbox"
                  checked={checked}
                  onChange={() => togglePlatform(opt.value)}
                />
                <span>{opt.label}</span>
              </label>
            );
          })}
        </div>
      </div>

      <div className="field-grid field-grid-2">
        <div className="field">
          <label className="field-label" htmlFor="reel-engine">
            Video engine
          </label>
          <select
            id="reel-engine"
            className="select"
            value={videoEngine}
            onChange={(e) => setVideoEngine(e.target.value as VideoEngine)}
          >
            {VIDEO_ENGINE_OPTIONS.map((opt) => (
              <option key={opt.value} value={opt.value}>
                {opt.label}
              </option>
            ))}
          </select>
          {activeEngineHint && <span className="field-hint">{activeEngineHint}</span>}
        </div>

        <div className="field">
          <label className="field-label" htmlFor="reel-voice">
            Voice
          </label>
          <select
            id="reel-voice"
            className="select"
            value={voice}
            onChange={(e) => setVoice(e.target.value)}
          >
            {VOICE_OPTIONS.map((opt) => (
              <option key={opt.value} value={opt.value}>
                {opt.label}
              </option>
            ))}
          </select>
        </div>
      </div>

      <div className="btn-row">
        {onCancel && (
          <button
            type="button"
            className="btn btn-secondary"
            onClick={onCancel}
            disabled={submitting}
          >
            Cancel
          </button>
        )}
        <button
          id="reel-form-submit"
          type="submit"
          className="btn btn-primary"
          disabled={submitting}
        >
          {submitting ? submittingLabel : submitLabel}
        </button>
      </div>
    </form>
  );
}
