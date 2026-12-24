import { useCallback, useEffect, useState } from 'react';
import { listAgentSettings, saveAgentSetting } from '../lib/api';
import { useAuth } from '../lib/auth';
import { formatDataError } from '../lib/authErrors';
import {
  AGENT_OPTIONS,
  PROVIDER_OPTIONS,
  getProviderPlaceholder,
  type AgentMeta,
} from '../lib/providers';
import type { AgentKey, AgentSetting, ProviderChoice } from '../lib/types';
import { ErrorBanner, LoadingState, SuccessBanner } from '../components/StateBlocks';

interface DraftSetting {
  provider: ProviderChoice;
  model: string;
  backup_provider: ProviderChoice | '';
  backup_model: string;
}

function defaultDraft(agent: AgentMeta): DraftSetting {
  return {
    provider: agent.defaultProvider,
    model: '',
    backup_provider: '',
    backup_model: '',
  };
}

function AgentSettingCard({
  meta,
  initial,
  onSave,
}: {
  meta: AgentMeta;
  initial: DraftSetting;
  onSave: (draft: DraftSetting) => Promise<void>;
}) {
  const [draft, setDraft] = useState<DraftSetting>(initial);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');
  const [saved, setSaved] = useState('');

  useEffect(() => {
    setDraft(initial);
  }, [initial]);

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

  return (
    <section className="card" aria-labelledby={`agent-heading-${meta.key}`}>
      <div className="agent-header">
        <div>
          <h2 id={`agent-heading-${meta.key}`}>{meta.label}</h2>
          <p>{meta.description}</p>
        </div>
      </div>

      {error && (
        <div className="stack">
          <ErrorBanner message={error} />
        </div>
      )}
      {saved && (
        <div className="stack">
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
            <label className="field-label" htmlFor={`${meta.key}-model`}>
              Model
            </label>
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

        <div className="api-key-note">
          <span>API keys</span>
          <span className="api-key-tag">Coming next</span>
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
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');

  const load = useCallback(async () => {
    if (!user) return;
    setLoading(true);
    setError('');
    try {
      const rows = await listAgentSettings(user.id);
      const next: Partial<Record<AgentKey, DraftSetting>> = {};
      for (const row of rows as AgentSetting[]) {
        next[row.agent] = {
          provider: row.provider,
          model: row.model ?? '',
          backup_provider: row.backup_provider ?? '',
          backup_model: row.backup_model ?? '',
        };
      }
      setSettingsMap(next);
    } catch (err) {
      setError(formatDataError(err));
    } finally {
      setLoading(false);
    }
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
    });
    setSettingsMap((prev) => ({
      ...prev,
      [agent]: {
        provider: saved.provider,
        model: saved.model ?? '',
        backup_provider: saved.backup_provider ?? '',
        backup_model: saved.backup_model ?? '',
      },
    }));
  };

  return (
    <div className="stack-lg">
      <div className="page-header">
        <div>
          <h1>AI Settings</h1>
          <p className="page-desc">
            Choose a provider, model, and backup for each stage. API keys are not stored here yet.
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

      {!loading && !error && (
        <div className="stack">
          {AGENT_OPTIONS.map((meta) => (
            <AgentSettingCard
              key={meta.key}
              meta={meta}
              initial={settingsMap[meta.key] ?? defaultDraft(meta)}
              onSave={(draft) => handleSaveAgent(meta.key, draft)}
            />
          ))}
        </div>
      )}
    </div>
  );
}
