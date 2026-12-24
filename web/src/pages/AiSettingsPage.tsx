import { useCallback, useEffect, useState } from 'react';
import { listAgentSettings, saveAgentSetting } from '../lib/api';
import { useAuth } from '../lib/auth';
import { formatDataError } from '../lib/authErrors';
import {
  deleteApiKey,
  getWorkerConfig,
  listApiKeys,
  saveApiKey,
  testApiKey,
} from '../lib/functionsClient';
import {
  AGENT_OPTIONS,
  GEMINI_FREE_TIER_DATA_NOTICE,
  GOOGLE_VIDEO_FREE_TIER_NOTICE,
  PROVIDER_OPTIONS,
  getProviderMeta,
  getProviderPlaceholder,
  type AgentMeta,
  type ProviderOption,
} from '../lib/providers';
import type {
  AgentKey,
  AgentSetting,
  ApiKeyMeta,
  ProviderChoice,
  WorkerConfig,
} from '../lib/types';
import {
  ErrorBanner,
  InfoBanner,
  LoadingState,
  SuccessBanner,
  WarnBanner,
} from '../components/StateBlocks';

interface DraftSetting {
  provider: ProviderChoice;
  model: string;
  backup_provider: ProviderChoice | '';
  backup_model: string;
  base_url: string;
}

function defaultDraft(agent: AgentMeta): DraftSetting {
  return {
    provider: agent.defaultProvider,
    model: '',
    backup_provider: '',
    backup_model: '',
    base_url: '',
  };
}

function ProviderKeyCard({
  provider,
  savedKey,
  onKeySaved,
  onKeyDeleted,
  onModelsLoaded,
}: {
  provider: ProviderOption;
  savedKey?: ApiKeyMeta;
  onKeySaved: (key: ApiKeyMeta) => void;
  onKeyDeleted: (id: string) => void;
  onModelsLoaded: (provider: ProviderChoice, models: string[]) => void;
}) {
  const [apiKeyInput, setApiKeyInput] = useState('');
  const [baseUrlInput, setBaseUrlInput] = useState(savedKey?.base_url ?? '');
  const [saving, setSaving] = useState(false);
  const [testing, setTesting] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [error, setError] = useState('');
  const [status, setStatus] = useState('');
  const [testModels, setTestModels] = useState<string[]>([]);

  useEffect(() => {
    setBaseUrlInput(savedKey?.base_url ?? '');
  }, [savedKey?.base_url]);

  const handleSave = async () => {
    setError('');
    setStatus('');
    const trimmed = apiKeyInput.trim();
    if (!trimmed) {
      setError(`Enter a ${provider.label} API key before saving.`);
      return;
    }
    if (provider.needsBaseUrl && !baseUrlInput.trim()) {
      setError('Enter the base URL for your custom provider.');
      return;
    }
    setSaving(true);
    try {
      const { key } = await saveApiKey({
        provider: provider.value,
        agent: null,
        api_key: trimmed,
        base_url: provider.needsBaseUrl ? baseUrlInput.trim() : undefined,
      });
      // Immediately clear plaintext key from memory / React state.
      setApiKeyInput('');
      onKeySaved(key);
      setStatus(`${provider.label} key saved (ending in ••••${key.last4}).`);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not save API key.');
    } finally {
      setSaving(false);
    }
  };

  const handleTest = async () => {
    setError('');
    setStatus('');
    if (!apiKeyInput.trim() && !savedKey) {
      setError(`Save or paste a ${provider.label} key to test it.`);
      return;
    }
    setTesting(true);
    try {
      const result = await testApiKey({
        provider: provider.value,
        api_key: apiKeyInput.trim() || undefined,
        base_url: provider.needsBaseUrl ? baseUrlInput.trim() : undefined,
      });
      if (!result.ok) {
        setError(result.error || `${provider.label} key test failed.`);
        return;
      }
      const models = Array.isArray(result.models) ? result.models : [];
      setTestModels(models);
      onModelsLoaded(provider.value, models);
      setStatus(
        models.length > 0
          ? `Key works. Loaded ${models.length} model${models.length === 1 ? '' : 's'}.`
          : 'Key works.',
      );
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not test API key.');
    } finally {
      setTesting(false);
    }
  };

  const handleDelete = async () => {
    if (!savedKey) return;
    setError('');
    setStatus('');
    setDeleting(true);
    try {
      await deleteApiKey(savedKey.id);
      setApiKeyInput('');
      onKeyDeleted(savedKey.id);
      setStatus(`${provider.label} key deleted.`);
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not delete API key.');
    } finally {
      setDeleting(false);
    }
  };

  return (
    <div className="key-card" data-testid={`provider-key-${provider.value}`}>
      <div className="key-card-header">
        <div>
          <h3>{provider.label}</h3>
          <div className="key-card-links">
            {provider.keyUrl ? (
              <a
                href={provider.keyUrl}
                target="_blank"
                rel="noopener noreferrer"
                className="external-key-link"
              >
                {provider.keyUrlLabel}
              </a>
            ) : (
              <span className="muted-small">{provider.keyUrlLabel}</span>
            )}
          </div>
        </div>
        {savedKey ? (
          <span className="status-badge status-ok" data-testid={`masked-${provider.value}`}>
            ••••{savedKey.last4}
          </span>
        ) : (
          <span className="status-badge status-draft">Not set</span>
        )}
      </div>

      {provider.isFreeTierDataNotice && (
        <WarnBanner message={GEMINI_FREE_TIER_DATA_NOTICE} />
      )}

      {error && <ErrorBanner message={error} />}
      {status && <SuccessBanner message={status} />}

      <div className="form form-compact">
        {provider.needsBaseUrl && (
          <div className="field">
            <label className="field-label" htmlFor={`key-base-url-${provider.value}`}>
              Custom base URL
            </label>
            <input
              id={`key-base-url-${provider.value}`}
              className="input"
              type="url"
              placeholder="https://api.example.com/v1"
              value={baseUrlInput}
              onChange={(e) => setBaseUrlInput(e.target.value)}
            />
          </div>
        )}

        <div className="field">
          <label className="field-label" htmlFor={`key-input-${provider.value}`}>
            {savedKey ? `Replace ${provider.label} API key` : `${provider.label} API key`}
          </label>
          <input
            id={`key-input-${provider.value}`}
            className="input"
            type="password"
            autoComplete="off"
            spellCheck={false}
            placeholder={savedKey ? `Saved (••••${savedKey.last4}) — paste new key to replace` : 'Paste API key'}
            value={apiKeyInput}
            onChange={(e) => {
              setStatus('');
              setApiKeyInput(e.target.value);
            }}
          />
        </div>

        <div className="btn-row">
          <button
            type="button"
            id={`key-save-${provider.value}`}
            className="btn btn-primary"
            disabled={saving || deleting}
            onClick={() => void handleSave()}
          >
            {saving ? 'Saving…' : savedKey ? 'Replace key' : 'Save key'}
          </button>
          <button
            type="button"
            id={`key-test-${provider.value}`}
            className="btn btn-secondary"
            disabled={testing || deleting}
            onClick={() => void handleTest()}
          >
            {testing ? 'Testing…' : 'Test'}
          </button>
          {savedKey && (
            <button
              type="button"
              id={`key-delete-${provider.value}`}
              className="btn btn-danger"
              disabled={deleting || saving}
              onClick={() => void handleDelete()}
            >
              {deleting ? 'Deleting…' : 'Delete'}
            </button>
          )}
        </div>

        {testModels.length > 0 && (
          <span className="field-hint">
            Models available: {testModels.slice(0, 6).join(', ')}
            {testModels.length > 6 ? ` (+${testModels.length - 6} more)` : ''}
          </span>
        )}
      </div>
    </div>
  );
}

function AgentSettingCard({
  meta,
  initial,
  providerModels,
  agentKey,
  onSave,
  onKeySaved,
  onKeyDeleted,
}: {
  meta: AgentMeta;
  initial: DraftSetting;
  providerModels: Partial<Record<ProviderChoice, string[]>>;
  agentKey?: ApiKeyMeta;
  onSave: (draft: DraftSetting) => Promise<void>;
  onKeySaved: (key: ApiKeyMeta) => void;
  onKeyDeleted: (id: string) => void;
}) {
  const [draft, setDraft] = useState<DraftSetting>(initial);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');
  const [saved, setSaved] = useState('');
  const [manualModelMode, setManualModelMode] = useState(false);

  // Separate per-agent key override state
  const [showSeparateKey, setShowSeparateKey] = useState(Boolean(agentKey));
  const [overrideKeyInput, setOverrideKeyInput] = useState('');
  const [overrideBaseUrl, setOverrideBaseUrl] = useState(agentKey?.base_url ?? '');
  const [overrideSaving, setOverrideSaving] = useState(false);
  const [overrideTesting, setOverrideTesting] = useState(false);
  const [overrideDeleting, setOverrideDeleting] = useState(false);
  const [overrideError, setOverrideError] = useState('');
  const [overrideStatus, setOverrideStatus] = useState('');
  const [agentModels, setAgentModels] = useState<string[]>([]);

  useEffect(() => {
    setDraft(initial);
  }, [initial]);

  useEffect(() => {
    if (agentKey) {
      setShowSeparateKey(true);
      setOverrideBaseUrl(agentKey.base_url ?? '');
    }
  }, [agentKey]);

  const availableModels =
    agentModels.length > 0 ? agentModels : providerModels[draft.provider] ?? [];
  const useDropdown = availableModels.length > 0 && !manualModelMode;
  const providerMeta = getProviderMeta(draft.provider);

  const handleSave = async () => {
    setError('');
    setSaved('');
    setSaving(true);
    try {
      await onSave(draft);
      setSaved(`${meta.label} settings saved.`);
    } catch (err) {
      setError(formatDataError(err));
    } finally {
      setSaving(false);
    }
  };

  const handleSaveOverrideKey = async () => {
    setOverrideError('');
    setOverrideStatus('');
    const trimmed = overrideKeyInput.trim();
    if (!trimmed) {
      setOverrideError('Enter an API key for this agent first.');
      return;
    }
    setOverrideSaving(true);
    try {
      const { key } = await saveApiKey({
        provider: draft.provider,
        agent: meta.key,
        api_key: trimmed,
        base_url: providerMeta?.needsBaseUrl ? overrideBaseUrl.trim() : undefined,
      });
      setOverrideKeyInput('');
      onKeySaved(key);
      setOverrideStatus(`Separate key saved for ${meta.label} (••••${key.last4}).`);
    } catch (err) {
      setOverrideError(err instanceof Error ? err.message : 'Could not save separate key.');
    } finally {
      setOverrideSaving(false);
    }
  };

  const handleTestOverrideKey = async () => {
    setOverrideError('');
    setOverrideStatus('');
    if (!overrideKeyInput.trim() && !agentKey) {
      setOverrideError('Save or paste a key for this agent to test it.');
      return;
    }
    setOverrideTesting(true);
    try {
      const result = await testApiKey({
        provider: draft.provider,
        agent: meta.key,
        api_key: overrideKeyInput.trim() || undefined,
        base_url: providerMeta?.needsBaseUrl ? overrideBaseUrl.trim() : undefined,
      });
      if (!result.ok) {
        setOverrideError(result.error || 'Key test failed.');
        return;
      }
      const models = Array.isArray(result.models) ? result.models : [];
      setAgentModels(models);
      if (models.length > 0 && !draft.model) {
        setDraft((prev) => ({ ...prev, model: models[0] }));
      }
      setManualModelMode(false);
      setOverrideStatus(
        models.length > 0
          ? `Key works. Loaded ${models.length} model${models.length === 1 ? '' : 's'}.`
          : 'Key works.',
      );
    } catch (err) {
      setOverrideError(err instanceof Error ? err.message : 'Could not test key.');
    } finally {
      setOverrideTesting(false);
    }
  };

  const handleDeleteOverrideKey = async () => {
    if (!agentKey) return;
    setOverrideError('');
    setOverrideStatus('');
    setOverrideDeleting(true);
    try {
      await deleteApiKey(agentKey.id);
      setOverrideKeyInput('');
      setAgentModels([]);
      onKeyDeleted(agentKey.id);
      setOverrideStatus(`Separate key removed for ${meta.label}.`);
    } catch (err) {
      setOverrideError(err instanceof Error ? err.message : 'Could not delete key.');
    } finally {
      setOverrideDeleting(false);
    }
  };

  return (
    <section className="card" aria-labelledby={`agent-heading-${meta.key}`}>
      <div className="agent-header">
        <div>
          <h2 id={`agent-heading-${meta.key}`}>{meta.label}</h2>
          <p>{meta.description}</p>
        </div>
      </div>

      {meta.key === 'video_gen' && (
        <div className="stack-tight">
          <InfoBanner
            message={
              <span>
                Google Video (Omni): <strong>{GOOGLE_VIDEO_FREE_TIER_NOTICE}</strong>
              </span>
            }
          />
        </div>
      )}

      {error && (
        <div className="stack-tight">
          <ErrorBanner message={error} />
        </div>
      )}
      {saved && (
        <div className="stack-tight">
          <SuccessBanner message={saved} />
        </div>
      )}

      <div className="form form-compact">
        <div className="field-grid field-grid-2">
          <div className="field">
            <label className="field-label" htmlFor={`${meta.key}-provider`}>
              Provider
            </label>
            <select
              id={`${meta.key}-provider`}
              className="select"
              value={draft.provider}
              onChange={(e) => {
                setSaved('');
                setAgentModels([]);
                setManualModelMode(false);
                setDraft((prev) => ({
                  ...prev,
                  provider: e.target.value as ProviderChoice,
                }));
              }}
            >
              {PROVIDER_OPTIONS.map((opt) => (
                <option key={opt.value} value={opt.value}>
                  {opt.label}
                </option>
              ))}
            </select>
          </div>

          <div className="field">
            <div className="field-label-row">
              <label className="field-label" htmlFor={`${meta.key}-model`}>
                Model
              </label>
              {availableModels.length > 0 && (
                <button
                  type="button"
                  className="text-action-btn"
                  onClick={() => setManualModelMode((v) => !v)}
                >
                  {useDropdown ? 'Type manually' : 'Pick from list'}
                </button>
              )}
            </div>
            {useDropdown ? (
              <select
                id={`${meta.key}-model`}
                className="select"
                value={draft.model}
                onChange={(e) => {
                  setSaved('');
                  setDraft((prev) => ({ ...prev, model: e.target.value }));
                }}
              >
                <option value="">Select a model…</option>
                {availableModels.map((m) => (
                  <option key={m} value={m}>
                    {m}
                  </option>
                ))}
              </select>
            ) : (
              <input
                id={`${meta.key}-model`}
                className="input"
                type="text"
                placeholder={getProviderPlaceholder(draft.provider)}
                value={draft.model}
                onChange={(e) => {
                  setSaved('');
                  setDraft((prev) => ({ ...prev, model: e.target.value }));
                }}
              />
            )}
          </div>
        </div>

        <div className="field-grid field-grid-2">
          <div className="field">
            <label className="field-label" htmlFor={`${meta.key}-backup-provider`}>
              Backup provider
            </label>
            <select
              id={`${meta.key}-backup-provider`}
              className="select"
              value={draft.backup_provider}
              onChange={(e) => {
                setSaved('');
                setDraft((prev) => ({
                  ...prev,
                  backup_provider: e.target.value as ProviderChoice | '',
                }));
              }}
            >
              <option value="">None</option>
              {PROVIDER_OPTIONS.map((opt) => (
                <option key={opt.value} value={opt.value}>
                  {opt.label}
                </option>
              ))}
            </select>
          </div>

          <div className="field">
            <label className="field-label" htmlFor={`${meta.key}-backup-model`}>
              Backup model
            </label>
            <input
              id={`${meta.key}-backup-model`}
              className="input"
              type="text"
              placeholder={
                draft.backup_provider
                  ? getProviderPlaceholder(draft.backup_provider)
                  : 'Optional'
              }
              value={draft.backup_model}
              onChange={(e) => {
                setSaved('');
                setDraft((prev) => ({ ...prev, backup_model: e.target.value }));
              }}
            />
          </div>
        </div>

        {providerMeta?.needsBaseUrl && (
          <div className="field">
            <label className="field-label" htmlFor={`${meta.key}-base-url`}>
              Custom base URL (optional override)
            </label>
            <input
              id={`${meta.key}-base-url`}
              className="input"
              type="url"
              placeholder="https://api.example.com/v1"
              value={draft.base_url}
              onChange={(e) => {
                setSaved('');
                setDraft((prev) => ({ ...prev, base_url: e.target.value }));
              }}
            />
          </div>
        )}

        <div className="separate-key-box">
          <button
            type="button"
            className="separate-key-toggle"
            aria-expanded={showSeparateKey}
            id={`${meta.key}-separate-key-toggle`}
            onClick={() => setShowSeparateKey((v) => !v)}
          >
            <span>Use a separate key for this agent</span>
            <span className="api-key-tag">
              {agentKey ? `••••${agentKey.last4}` : showSeparateKey ? 'Hide' : 'Optional'}
            </span>
          </button>

          {showSeparateKey && (
            <div className="separate-key-body">
              {providerMeta?.keyUrl && (
                <a
                  href={providerMeta.keyUrl}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="external-key-link"
                >
                  {providerMeta.keyUrlLabel}
                </a>
              )}
              {providerMeta?.isFreeTierDataNotice && (
                <WarnBanner message={GEMINI_FREE_TIER_DATA_NOTICE} />
              )}
              {overrideError && <ErrorBanner message={overrideError} />}
              {overrideStatus && <SuccessBanner message={overrideStatus} />}

              {providerMeta?.needsBaseUrl && (
                <div className="field">
                  <label className="field-label" htmlFor={`${meta.key}-key-base-url`}>
                    Base URL for separate key
                  </label>
                  <input
                    id={`${meta.key}-key-base-url`}
                    className="input"
                    type="url"
                    placeholder="https://api.example.com/v1"
                    value={overrideBaseUrl}
                    onChange={(e) => setOverrideBaseUrl(e.target.value)}
                  />
                </div>
              )}

              <div className="field">
                <label className="field-label" htmlFor={`${meta.key}-separate-key`}>
                  {meta.label} API key ({providerMeta?.label ?? draft.provider})
                </label>
                <input
                  id={`${meta.key}-separate-key`}
                  className="input"
                  type="password"
                  autoComplete="off"
                  spellCheck={false}
                  placeholder={
                    agentKey
                      ? `Saved (••••${agentKey.last4}) — paste to replace`
                      : `Paste a dedicated ${providerMeta?.label ?? draft.provider} key`
                  }
                  value={overrideKeyInput}
                  onChange={(e) => {
                    setOverrideStatus('');
                    setOverrideKeyInput(e.target.value);
                  }}
                />
              </div>

              <div className="btn-row">
                <button
                  type="button"
                  id={`${meta.key}-override-save-btn`}
                  className="btn btn-secondary"
                  disabled={overrideSaving || overrideDeleting}
                  onClick={() => void handleSaveOverrideKey()}
                >
                  {overrideSaving ? 'Saving…' : agentKey ? 'Replace agent key' : 'Save agent key'}
                </button>
                <button
                  type="button"
                  id={`${meta.key}-override-test-btn`}
                  className="btn btn-secondary"
                  disabled={overrideTesting || overrideDeleting}
                  onClick={() => void handleTestOverrideKey()}
                >
                  {overrideTesting ? 'Testing…' : 'Test agent key'}
                </button>
                {agentKey && (
                  <button
                    type="button"
                    id={`${meta.key}-override-delete-btn`}
                    className="btn btn-danger"
                    disabled={overrideDeleting || overrideSaving}
                    onClick={() => void handleDeleteOverrideKey()}
                  >
                    {overrideDeleting ? 'Deleting…' : 'Delete agent key'}
                  </button>
                )}
              </div>
            </div>
          )}
        </div>

        <button
          id={`${meta.key}-save-btn`}
          type="button"
          className="btn btn-primary"
          onClick={() => void handleSave()}
          disabled={saving}
        >
          {saving ? 'Saving…' : `Save ${meta.label}`}
        </button>
      </div>
    </section>
  );
}

export function AiSettingsPage() {
  const { user } = useAuth();
  const [settingsMap, setSettingsMap] = useState<Partial<Record<AgentKey, DraftSetting>>>({});
  const [keys, setKeys] = useState<ApiKeyMeta[]>([]);
  const [workerConfig, setWorkerConfig] = useState<WorkerConfig | null>(null);
  const [keysError, setKeysError] = useState('');
  const [workerError, setWorkerError] = useState('');
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [providerModels, setProviderModels] = useState<Partial<Record<ProviderChoice, string[]>>>({});

  const load = useCallback(async () => {
    if (!user) return;
    setLoading(true);
    setError('');
    setKeysError('');
    setWorkerError('');

    const [settingsRes, keysRes, configRes] = await Promise.allSettled([
      listAgentSettings(user.id),
      listApiKeys(),
      getWorkerConfig(),
    ]);

    if (settingsRes.status === 'fulfilled') {
      const next: Partial<Record<AgentKey, DraftSetting>> = {};
      for (const row of settingsRes.value as AgentSetting[]) {
        next[row.agent] = {
          provider: row.provider,
          model: row.model ?? '',
          backup_provider: row.backup_provider ?? '',
          backup_model: row.backup_model ?? '',
          base_url: row.base_url ?? '',
        };
      }
      setSettingsMap(next);
    } else {
      setError(formatDataError(settingsRes.reason));
    }

    if (keysRes.status === 'fulfilled') {
      setKeys(Array.isArray(keysRes.value?.keys) ? keysRes.value.keys : []);
    } else {
      setKeysError(
        keysRes.reason instanceof Error
          ? keysRes.reason.message
          : 'Could not load saved API keys.',
      );
    }

    if (configRes.status === 'fulfilled') {
      setWorkerConfig(configRes.value);
    } else {
      setWorkerError(
        configRes.reason instanceof Error
          ? configRes.reason.message
          : 'Could not check server configuration.',
      );
    }

    setLoading(false);
  }, [user]);

  useEffect(() => {
    void load();
  }, [load]);

  const handleSaveAgent = async (agent: AgentKey, draft: DraftSetting) => {
    if (!user) throw new Error('Please log in to save settings.');
    const saved = await saveAgentSetting(user.id, {
      agent,
      provider: draft.provider,
      model: draft.model,
      backup_provider: draft.backup_provider || null,
      backup_model: draft.backup_model,
      base_url: draft.base_url,
    });
    setSettingsMap((prev) => ({
      ...prev,
      [agent]: {
        provider: saved.provider,
        model: saved.model ?? '',
        backup_provider: saved.backup_provider ?? '',
        backup_model: saved.backup_model ?? '',
        base_url: saved.base_url ?? '',
      },
    }));
  };

  const handleKeySaved = (savedKey: ApiKeyMeta) => {
    setKeys((prev) => {
      const filtered = prev.filter((k) => k.id !== savedKey.id && !(k.provider === savedKey.provider && (k.agent ?? null) === (savedKey.agent ?? null)));
      return [savedKey, ...filtered];
    });
  };

  const handleKeyDeleted = (deletedId: string) => {
    setKeys((prev) => prev.filter((k) => k.id !== deletedId));
  };

  const handleModelsLoaded = (provider: ProviderChoice, models: string[]) => {
    setProviderModels((prev) => ({ ...prev, [provider]: models }));
  };

  return (
    <div className="stack-lg">
      <div className="page-header">
        <div>
          <h1>AI Settings</h1>
          <p className="page-desc">
            Add your encrypted API keys, test connections, and choose a provider and model for each stage.
          </p>
        </div>
      </div>

      {loading && <LoadingState label="Loading your AI settings…" />}

      {!loading && error && (
        <div className="stack">
          <ErrorBanner message={error} />
          <button type="button" className="btn btn-secondary" onClick={() => void load()}>
            Try again
          </button>
        </div>
      )}

      {!loading && workerConfig && !workerConfig.configured && (
        <WarnBanner
          message={
            <div>
              <strong>Server setup needed.</strong> The following environment secrets are not
              configured yet:{' '}
              <span className="mono-inline">{workerConfig.missing.join(', ')}</span>
            </div>
          }
        />
      )}

      {!loading && workerError && (
        <InfoBanner message={`Worker config check unavailable: ${workerError}`} />
      )}

      {!loading && !error && (
        <>
          <section className="stack" aria-labelledby="provider-keys-heading">
            <div className="section-heading-block">
              <h2 id="provider-keys-heading">API Keys</h2>
              <p className="field-hint">
                Keys are encrypted on the server and never stored in your browser.
              </p>
            </div>
            {keysError && <ErrorBanner message={keysError} />}
            <div className="stack">
              {PROVIDER_OPTIONS.map((provider) => {
                const savedKey = keys.find(
                  (k) => k.provider === provider.value && !k.agent,
                );
                return (
                  <ProviderKeyCard
                    key={provider.value}
                    provider={provider}
                    savedKey={savedKey}
                    onKeySaved={handleKeySaved}
                    onKeyDeleted={handleKeyDeleted}
                    onModelsLoaded={handleModelsLoaded}
                  />
                );
              })}
            </div>
          </section>

          <section className="stack" aria-labelledby="agent-stages-heading">
            <div className="section-heading-block">
              <h2 id="agent-stages-heading">Stage Providers &amp; Models</h2>
              <p className="field-hint">
                Pick a provider, model, and optional backup for each stage of Reel production.
              </p>
            </div>
            <div className="stack">
              {AGENT_OPTIONS.map((meta) => {
                const currentProvider = settingsMap[meta.key]?.provider ?? meta.defaultProvider;
                const agentKey = keys.find(
                  (k) => k.agent === meta.key && k.provider === currentProvider,
                );
                return (
                  <AgentSettingCard
                    key={meta.key}
                    meta={meta}
                    initial={settingsMap[meta.key] ?? defaultDraft(meta)}
                    providerModels={providerModels}
                    agentKey={agentKey}
                    onSave={(draft) => handleSaveAgent(meta.key, draft)}
                    onKeySaved={handleKeySaved}
                    onKeyDeleted={handleKeyDeleted}
                  />
                );
              })}
            </div>
          </section>
        </>
      )}
    </div>
  );
}
