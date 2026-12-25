import { useCallback, useEffect, useMemo, useState } from 'react';
import { Link, useNavigate, useSearchParams } from 'react-router-dom';
import { createDraftRun, listAgentSettings } from '../lib/api';
import { useAuth } from '../lib/auth';
import { formatDataError } from '../lib/authErrors';
import { getWorkerConfig, listApiKeys, startRun } from '../lib/functionsClient';
import { getProviderLabel } from '../lib/providers';
import type {
  AgentKey,
  AgentSetting,
  ApiKeyMeta,
  DraftRunInput,
  ProviderChoice,
  WorkerConfig,
} from '../lib/types';
import { ReelForm, type ReelFormLiveState } from '../components/ReelForm';
import { IconArrowLeft } from '../components/Icons';
import { ErrorBanner, InfoBanner, WarnBanner } from '../components/StateBlocks';

export function CreateReelPage() {
  const { user } = useAuth();
  const navigate = useNavigate();
  const [searchParams] = useSearchParams();
  const initialTopic = searchParams.get('topic') ?? '';

  const [workerConfig, setWorkerConfig] = useState<WorkerConfig | null>(null);
  const [keys, setKeys] = useState<ApiKeyMeta[] | null>(null);
  const [settings, setSettings] = useState<AgentSetting[]>([]);
  const [precheckError, setPrecheckError] = useState('');
  const [liveState, setLiveState] = useState<ReelFormLiveState>({
    mode: 'topic',
    videoEngine: 'ai_code',
  });

  const loadChecks = useCallback(async () => {
    if (!user) return;
    setPrecheckError('');

    const [cfgRes, keysRes, settingsRes] = await Promise.allSettled([
      getWorkerConfig(),
      listApiKeys(),
      listAgentSettings(user.id),
    ]);

    if (cfgRes.status === 'fulfilled') {
      setWorkerConfig(cfgRes.value);
    } else {
      setWorkerConfig(null);
    }

    if (keysRes.status === 'fulfilled') {
      setKeys(Array.isArray(keysRes.value?.keys) ? keysRes.value.keys : []);
    } else {
      setKeys(null);
      setPrecheckError(
        keysRes.reason instanceof Error
          ? keysRes.reason.message
          : 'Could not check your saved API keys.',
      );
    }

    if (settingsRes.status === 'fulfilled') {
      setSettings(settingsRes.value);
    }
  }, [user]);

  useEffect(() => {
    void loadChecks();
  }, [loadChecks]);

  const missingRequirements = useMemo(() => {
    if (!keys) return [];
    const getProviderForAgent = (agent: AgentKey): ProviderChoice => {
      return settings.find((s) => s.agent === agent)?.provider ?? 'gemini';
    };
    const hasKey = (provider: ProviderChoice, agent: AgentKey): boolean => {
      return keys.some(
        (k) =>
          k.provider === provider &&
          (k.agent === agent || k.agent === null || k.agent === undefined),
      );
    };

    const missing: string[] = [];

    const contentProvider = getProviderForAgent('content');
    if (!hasKey(contentProvider, 'content')) {
      missing.push(`Content (${getProviderLabel(contentProvider)} API key)`);
    }

    const qcProvider = getProviderForAgent('qc');
    if (!hasKey(qcProvider, 'qc')) {
      missing.push(`Quality Check (${getProviderLabel(qcProvider)} API key)`);
    }

    if (liveState.mode !== 'video') {
      if (liveState.videoEngine === 'google_video') {
        if (!hasKey('gemini', 'video_gen')) {
          missing.push('Google Video (Gemini API key)');
        }
      } else {
        const videoProvider = getProviderForAgent('video_gen');
        if (!hasKey(videoProvider, 'video_gen')) {
          missing.push(`Video (${getProviderLabel(videoProvider)} API key)`);
        }
      }
    }

    return missing;
  }, [keys, liveState.mode, liveState.videoEngine, settings]);

  const workerNotConfigured = Boolean(workerConfig && !workerConfig.configured);
  const startBlocked = workerNotConfigured || missingRequirements.length > 0;

  const handleSaveDraft = async (input: DraftRunInput) => {
    if (!user) throw new Error('Please log in to save a draft.');
    try {
      const created = await createDraftRun(user.id, input);
      navigate(`/reels/${created.id}`);
    } catch (err) {
      throw new Error(formatDataError(err));
    }
  };

  const handleStartReel = async (input: DraftRunInput) => {
    if (!user) throw new Error('Please log in to start a Reel.');
    if (workerNotConfigured) {
      throw new Error(
        `Server worker is not configured yet. Missing: ${workerConfig?.missing.join(', ')}.`,
      );
    }
    if (missingRequirements.length > 0) {
      throw new Error(
        `Missing required API keys: ${missingRequirements.join(', ')}. Add them in AI Settings first.`,
      );
    }
    const created = await createDraftRun(user.id, input);
    try {
      await startRun(created.id);
      navigate(`/reels/${created.id}`);
    } catch (err) {
      // Draft exists safely; redirect with error shown on detail page or bubble message.
      const msg = err instanceof Error ? err.message : 'Could not start Reel.';
      throw new Error(`Draft saved, but starting failed: ${msg}`);
    }
  };

  return (
    <div className="stack-lg">
      <div className="page-header">
        <Link to="/" className="back-link">
          <IconArrowLeft />
          <span>My Reels</span>
        </Link>
        <h1>Create Reel</h1>
        <p className="page-desc">
          Start from a topic, your own script, a character, or an existing video clip.
        </p>
      </div>

      {workerNotConfigured && workerConfig && (
        <WarnBanner
          message={
            <div>
              <strong>Worker setup required before starting Reels.</strong> Missing server secrets:{' '}
              <span className="mono-inline">{workerConfig.missing.join(', ')}</span>. You can still
              save drafts right now.
            </div>
          }
        />
      )}

      {missingRequirements.length > 0 && (
        <WarnBanner
          message={
            <div>
              <strong>Add missing API keys before starting:</strong>{' '}
              {missingRequirements.join(', ')}.{' '}
              <Link to="/settings">Open AI Settings</Link>. You can still save as a draft.
            </div>
          }
        />
      )}

      {precheckError && (
        <ErrorBanner message={precheckError} />
      )}

      {!user ? (
        <InfoBanner message="Please log in to create a Reel." />
      ) : (
        <div className="card stack">
          <ReelForm
            userId={user.id}
            initial={initialTopic ? { topic: initialTopic } : undefined}
            submitLabel="Start Reel"
            submittingLabel="Starting Reel…"
            secondarySubmitLabel="Save as Draft"
            secondarySubmittingLabel="Saving draft…"
            startDisabled={startBlocked}
            onSubmit={handleStartReel}
            onSecondarySubmit={handleSaveDraft}
            onLiveStateChange={setLiveState}
          />
        </div>
      )}
    </div>
  );
}
