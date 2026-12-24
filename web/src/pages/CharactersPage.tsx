import { useCallback, useEffect, useState } from 'react';
import {
  createSignedUrlMap,
  deleteCharacter,
  listCharacters,
  removeFromUploadsBucket,
} from '../lib/api';
import { useAuth } from '../lib/auth';
import { formatDataError } from '../lib/authErrors';
import { TRANSPARENT_PNG_TIP } from '../lib/providers';
import type { CharacterRecord } from '../lib/types';
import { CharacterEditorForm } from '../components/CharacterPicker';
import { IconPlus } from '../components/Icons';
import {
  EmptyState,
  ErrorBanner,
  InfoBanner,
  LoadingState,
  SuccessBanner,
} from '../components/StateBlocks';

export function CharactersPage() {
  const { user } = useAuth();
  const [characters, setCharacters] = useState<CharacterRecord[]>([]);
  const [thumbMap, setThumbMap] = useState<Record<string, string>>({});
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');

  const [creating, setCreating] = useState(false);
  const [editing, setEditing] = useState<CharacterRecord | null>(null);
  const [confirmDeleteId, setConfirmDeleteId] = useState<string | null>(null);
  const [deletingId, setDeletingId] = useState<string | null>(null);

  const load = useCallback(async () => {
    if (!user) return;
    setLoading(true);
    setError('');
    try {
      const rows = await listCharacters(user.id);
      setCharacters(rows);

      const allPaths = rows.flatMap((c) => (c.images ?? []).map((img) => img.storage_path));
      if (allPaths.length > 0) {
        const urls = await createSignedUrlMap('uploads', allPaths);
        setThumbMap(urls);
      } else {
        setThumbMap({});
      }
    } catch (err) {
      setError(formatDataError(err));
    } finally {
      setLoading(false);
    }
  }, [user]);

  useEffect(() => {
    void load();
  }, [load]);

  const handleSaved = async (saved: CharacterRecord, isEdit: boolean) => {
    setCreating(false);
    setEditing(null);
    setNotice(isEdit ? `"${saved.name}" updated.` : `"${saved.name}" created.`);
    await load();
  };

  const handleDelete = async (character: CharacterRecord) => {
    if (!user) return;
    setDeletingId(character.id);
    setError('');
    setNotice('');
    try {
      const storagePaths = (character.images ?? []).map((img) => img.storage_path);
      await deleteCharacter(character.id, user.id);
      await removeFromUploadsBucket(storagePaths);
      setCharacters((prev) => prev.filter((c) => c.id !== character.id));
      setConfirmDeleteId(null);
      setNotice(`"${character.name}" deleted.`);
    } catch (err) {
      setError(formatDataError(err));
    } finally {
      setDeletingId(null);
    }
  };

  return (
    <div className="stack-lg">
      <div className="page-header">
        <div className="page-header-row">
          <div>
            <h1>Characters</h1>
            <p className="page-desc">
              Save up to 6 labeled reference images per character to reuse across your Reels.
            </p>
          </div>
          {!creating && !editing && (
            <button
              type="button"
              id="new-character-btn"
              className="btn btn-primary"
              onClick={() => {
                setNotice('');
                setCreating(true);
              }}
            >
              <IconPlus />
              <span>New character</span>
            </button>
          )}
        </div>
      </div>

      {notice && <SuccessBanner message={notice} />}
      {loading && <LoadingState label="Loading your characters…" />}

      {!loading && error && (
        <div className="stack">
          <ErrorBanner message={error} />
          <button type="button" className="btn btn-secondary" onClick={() => void load()}>
            Try again
          </button>
        </div>
      )}

      {!loading && creating && user && (
        <section className="card stack" aria-label="Create character">
          <h2>New character</h2>
          <CharacterEditorForm
            userId={user.id}
            submitLabel="Create character"
            onSaved={(saved) => void handleSaved(saved, false)}
            onCancel={() => setCreating(false)}
          />
        </section>
      )}

      {!loading && editing && user && (
        <section className="card stack" aria-label="Edit character">
          <h2>Edit {editing.name}</h2>
          <CharacterEditorForm
            userId={user.id}
            existing={editing}
            submitLabel="Save changes"
            onSaved={(saved) => void handleSaved(saved, true)}
            onCancel={() => setEditing(null)}
          />
        </section>
      )}

      {!loading && !error && !creating && !editing && characters.length === 0 && (
        <div className="stack">
          <InfoBanner message={TRANSPARENT_PNG_TIP} />
          <EmptyState
            title="No characters yet"
            description="Create a character with up to 6 labeled PNG, JPG, or WebP images to reuse in Topic, Script, or Character Reels."
            action={
              <button
                type="button"
                className="btn btn-primary"
                onClick={() => setCreating(true)}
              >
                <IconPlus />
                <span>Create your first character</span>
              </button>
            }
          />
        </div>
      )}

      {!loading && !error && !creating && !editing && characters.length > 0 && (
        <div className="stack">
          <InfoBanner message={TRANSPARENT_PNG_TIP} />
          {characters.map((character) => {
            const imgs = [...(character.images ?? [])].sort((a, b) => a.sort_order - b.sort_order);
            const isConfirmingDelete = confirmDeleteId === character.id;
            return (
              <article key={character.id} className="card stack">
                <div className="char-card-header">
                  <div>
                    <h2>{character.name}</h2>
                    {character.description && (
                      <p className="field-hint">{character.description}</p>
                    )}
                    <p className="muted-small">
                      {imgs.length} / 6 {imgs.length === 1 ? 'image' : 'images'}
                    </p>
                  </div>
                  <div className="btn-row btn-row-compact">
                    <button
                      type="button"
                      className="btn btn-secondary btn-sm"
                      onClick={() => {
                        setNotice('');
                        setEditing(character);
                      }}
                    >
                      Edit
                    </button>
                    <button
                      type="button"
                      className="btn btn-danger btn-sm"
                      onClick={() => setConfirmDeleteId(character.id)}
                    >
                      Delete
                    </button>
                  </div>
                </div>

                {imgs.length > 0 && (
                  <div className="char-gallery">
                    {imgs.map((img) => {
                      const url = thumbMap[img.storage_path];
                      return (
                        <figure key={img.id} className="char-gallery-item">
                          <div className="char-gallery-frame">
                            {url ? (
                              <img src={url} alt={`${character.name} — ${img.label}`} />
                            ) : (
                              <span className="muted-small">Preview</span>
                            )}
                          </div>
                          <figcaption className="char-gallery-label">{img.label}</figcaption>
                        </figure>
                      );
                    })}
                  </div>
                )}

                {isConfirmingDelete && (
                  <div className="confirm-box" role="alertdialog" aria-label={`Delete ${character.name}`}>
                    <p>Delete &ldquo;{character.name}&rdquo; and its images? Existing started Reels keep their snapshot.</p>
                    <div className="btn-row">
                      <button
                        type="button"
                        className="btn btn-secondary"
                        disabled={deletingId === character.id}
                        onClick={() => setConfirmDeleteId(null)}
                      >
                        Keep character
                      </button>
                      <button
                        type="button"
                        className="btn btn-danger"
                        disabled={deletingId === character.id}
                        onClick={() => void handleDelete(character)}
                      >
                        {deletingId === character.id ? 'Deleting…' : 'Confirm delete'}
                      </button>
                    </div>
                  </div>
                )}
              </article>
            );
          })}
        </div>
      )}
    </div>
  );
}
