import { useEffect, useRef, useState, type FormEvent } from 'react';
import { listCharacters, uploadToUploadsBucket } from '../lib/api';
import { formatDataError } from '../lib/authErrors';
import { formatFileSize, safeUuid, validateVideoFile } from '../lib/imageUtils';
import {
  DEFAULT_VOICE,
  PLATFORM_OPTIONS,
  VIDEO_ENGINE_OPTIONS,
  VOICE_OPTIONS,
} from '../lib/providers';
import type {
  CharacterRecord,
  DraftRunInput,
  Platform,
  RunMode,
  VideoEngine,
} from '../lib/types';
import { CharacterPicker } from './CharacterPicker';
import { IconUpload } from './Icons';
import { ErrorBanner } from './StateBlocks';

export interface ReelFormLiveState {
  mode: RunMode;
  videoEngine: VideoEngine;
}

export function ReelForm({
  userId,
  initial,
  initialCharacterIds,
  submitLabel,
  submittingLabel,
  secondarySubmitLabel,
  secondarySubmittingLabel,
  startDisabled,
  onSubmit,
  onSecondarySubmit,
  onCancel,
  onLiveStateChange,
}: {
  userId: string;
  initial?: Partial<DraftRunInput>;
  initialCharacterIds?: string[];
  submitLabel: string;
  submittingLabel: string;
  secondarySubmitLabel?: string;
  secondarySubmittingLabel?: string;
  startDisabled?: boolean;
  onSubmit: (input: DraftRunInput) => Promise<void>;
  onSecondarySubmit?: (input: DraftRunInput) => Promise<void>;
  onCancel?: () => void;
  onLiveStateChange?: (state: ReelFormLiveState) => void;
}) {
  const videoInputRef = useRef<HTMLInputElement | null>(null);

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

  // Existing video upload state
  const [existingVideoPath, setExistingVideoPath] = useState(initial?.input_video_path ?? '');
  const [selectedVideoFile, setSelectedVideoFile] = useState<File | null>(null);
  const [videoFileError, setVideoFileError] = useState('');

  // Multi-character picker state
  const [characters, setCharacters] = useState<CharacterRecord[]>([]);
  const [charsLoading, setCharsLoading] = useState(true);
  const [charsError, setCharsError] = useState('');
  const [selectedCharacterIds, setSelectedCharacterIds] = useState<string[]>(
    initialCharacterIds ?? initial?.character_ids ?? [],
  );

  const [error, setError] = useState('');
  const [submittingAction, setSubmittingAction] = useState<'primary' | 'secondary' | null>(null);

  useEffect(() => {
    onLiveStateChange?.({ mode, videoEngine });
  }, [mode, videoEngine, onLiveStateChange]);

  useEffect(() => {
    let active = true;
    setCharsLoading(true);
    setCharsError('');
    listCharacters(userId)
      .then((rows) => {
        if (!active) return;
        setCharacters(rows);
      })
      .catch((err) => {
        if (!active) return;
        setCharsError(formatDataError(err));
      })
      .finally(() => {
        if (!active) return;
        setCharsLoading(false);
      });

    return () => {
      active = false;
    };
  }, [userId]);

  const togglePlatform = (platform: Platform) => {
    setPlatforms((prev) =>
      prev.includes(platform) ? prev.filter((p) => p !== platform) : [...prev, platform],
    );
  };

  const handleVideoFileSelected = (fileList: FileList | null) => {
    setVideoFileError('');
    setError('');
    const file = fileList?.[0];
    if (!file) return;
    try {
      validateVideoFile(file);
      setSelectedVideoFile(file);
    } catch (err) {
      setSelectedVideoFile(null);
      setVideoFileError(err instanceof Error ? err.message : 'Unsupported video file.');
      if (videoInputRef.current) videoInputRef.current.value = '';
    }
  };

  const validateAndBuildInput = async (): Promise<DraftRunInput | null> => {
    setError('');

    if (mode === 'topic' && !topic.trim()) {
      setError('Enter a topic for your Reel.');
      return null;
    }
    if (mode === 'script' && !script.trim()) {
      setError('Paste the script for your Reel.');
      return null;
    }
    if (mode === 'character' && !characterDescription.trim() && selectedCharacterIds.length === 0) {
      setError('Describe the character or pick at least one character for your Reel.');
      return null;
    }
    if (mode === 'video' && !selectedVideoFile && !existingVideoPath) {
      setError('Upload an MP4, MOV, or WebM video file (max 50 MB).');
      return null;
    }
    if (platforms.length === 0) {
      setError('Choose at least one platform.');
      return null;
    }

    let uploadedVideoPath = existingVideoPath;
    if (mode === 'video' && selectedVideoFile) {
      const info = validateVideoFile(selectedVideoFile);
      const path = `${userId}/videos/${safeUuid()}.${info.ext}`;
      await uploadToUploadsBucket(path, selectedVideoFile, info.mimeType);
      uploadedVideoPath = path;
      setExistingVideoPath(path);
    }

    return {
      mode,
      topic: topic.trim(),
      script: script.trim(),
      character_description: characterDescription.trim(),
      platforms,
      video_engine: videoEngine,
      voice,
      input_video_path: mode === 'video' ? uploadedVideoPath : '',
      character_ids: mode === 'video' ? [] : selectedCharacterIds,
    };
  };

  const runAction = async (kind: 'primary' | 'secondary') => {
    const handler = kind === 'primary' ? onSubmit : onSecondarySubmit;
    if (!handler) return;
    setSubmittingAction(kind);
    try {
      const input = await validateAndBuildInput();
      if (!input) {
        setSubmittingAction(null);
        return;
      }
      await handler(input);
    } catch (err) {
      setError(
        err instanceof Error && err.message
          ? err.message
          : 'Could not save Reel. Please try again.',
      );
    } finally {
      setSubmittingAction(null);
    }
  };

  const handleSubmit = (e: FormEvent) => {
    e.preventDefault();
    void runAction('primary');
  };

  const isBusy = submittingAction !== null;

  return (
    <form className="form form-compact" onSubmit={handleSubmit} noValidate>
      {error && <ErrorBanner message={error} />}

      <div className="field">
        <span className="field-label">Input mode</span>
        <div className="mode-tabs mode-tabs-4" role="tablist" aria-label="Reel input mode">
          {(
            [
              { value: 'topic', label: 'Topic' },
              { value: 'script', label: 'Script' },
              { value: 'character', label: 'Character' },
              { value: 'video', label: 'Video' },
            ] as const
          ).map((tab) => (
            <button
              key={tab.value}
              type="button"
              role="tab"
              aria-selected={mode === tab.value}
              id={`mode-tab-${tab.value}`}
              className={`mode-tab${mode === tab.value ? ' active' : ''}`}
              onClick={() => {
                setMode(tab.value);
                setError('');
              }}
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

      {mode === 'video' && (
        <>
          <div className="field">
            <label className="field-label" htmlFor="reel-topic">
              Title (optional)
            </label>
            <input
              id="reel-topic"
              className="input"
              type="text"
              placeholder="Give this video a label"
              value={topic}
              onChange={(e) => setTopic(e.target.value)}
            />
          </div>
          <div className="field">
            <label className="field-label" htmlFor="reel-video-file">
              Existing video (MP4, MOV, or WebM, max 50 MB)
            </label>
            <div className="upload-dropzone">
              <input
                ref={videoInputRef}
                id="reel-video-file"
                type="file"
                accept="video/mp4,video/quicktime,video/webm,.mp4,.mov,.webm"
                className="file-input-hidden"
                disabled={isBusy}
                onChange={(e) => handleVideoFileSelected(e.target.files)}
              />
              <button
                type="button"
                className="btn btn-secondary btn-full"
                disabled={isBusy}
                onClick={() => videoInputRef.current?.click()}
              >
                <IconUpload />
                <span>
                  {selectedVideoFile
                    ? `Replace video (${selectedVideoFile.name})`
                    : existingVideoPath
                      ? 'Replace uploaded video'
                      : 'Choose video file'}
                </span>
              </button>
              {selectedVideoFile && (
                <span className="field-hint">
                  Ready to upload: {selectedVideoFile.name} ({formatFileSize(selectedVideoFile.size)})
                </span>
              )}
              {!selectedVideoFile && existingVideoPath && (
                <span className="field-hint">
                  Video attached: {existingVideoPath.split('/').pop()}
                </span>
              )}
              {videoFileError && <ErrorBanner message={videoFileError} />}
              <span className="field-hint">
                We will generate subtitles, caption, hashtags, and run quality checks on your clip.
              </span>
            </div>
          </div>
        </>
      )}

      {mode !== 'video' && (
        <CharacterPicker
          userId={userId}
          characters={characters}
          selectedIds={selectedCharacterIds}
          loading={charsLoading}
          error={charsError}
          onChangeSelectedIds={setSelectedCharacterIds}
          onCharacterCreated={(created) => {
            setCharacters((prev) => [created, ...prev]);
          }}
        />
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

      {mode !== 'video' && (
        <div className="field">
          <span className="field-label">Video engine</span>
          <div className="engine-radio-list" role="radiogroup" aria-label="Video engine">
            {VIDEO_ENGINE_OPTIONS.map((opt) => {
              const selected = videoEngine === opt.value;
              return (
                <label
                  key={opt.value}
                  htmlFor={`engine-${opt.value}`}
                  className={`engine-option${selected ? ' selected' : ''}`}
                >
                  <input
                    id={`engine-${opt.value}`}
                    type="radio"
                    name="video_engine"
                    value={opt.value}
                    checked={selected}
                    onChange={() => setVideoEngine(opt.value)}
                  />
                  <div className="engine-option-body">
                    <div className="engine-option-title-row">
                      <span className="engine-option-title">{opt.label}</span>
                      {opt.freeTierNotice && (
                        <span className="free-tier-pill">{opt.freeTierNotice}</span>
                      )}
                    </div>
                    <span className="field-hint">{opt.hint}</span>
                  </div>
                </label>
              );
            })}
          </div>
        </div>
      )}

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

      <div className="btn-row">
        {onCancel && (
          <button
            type="button"
            className="btn btn-secondary"
            onClick={onCancel}
            disabled={isBusy}
          >
            Cancel
          </button>
        )}
        {secondarySubmitLabel && onSecondarySubmit && (
          <button
            id="reel-form-secondary"
            type="button"
            className="btn btn-secondary"
            disabled={isBusy}
            onClick={() => void runAction('secondary')}
          >
            {submittingAction === 'secondary'
              ? secondarySubmittingLabel ?? 'Saving…'
              : secondarySubmitLabel}
          </button>
        )}
        <button
          id="reel-form-submit"
          type="submit"
          className="btn btn-primary"
          disabled={isBusy || Boolean(startDisabled)}
        >
          {submittingAction === 'primary' ? submittingLabel : submitLabel}
        </button>
      </div>
    </form>
  );
}
