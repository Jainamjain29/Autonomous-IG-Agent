import { useEffect, useId, useRef, useState, type FormEvent } from 'react';
import {
  addCharacterImage,
  createCharacter,
  createSignedUrlMap,
  deleteCharacterImage,
  removeFromUploadsBucket,
  updateCharacter,
  updateCharacterImage,
  uploadToUploadsBucket,
} from '../lib/api';
import { formatDataError } from '../lib/authErrors';
import {
  processCharacterImage,
  safeUuid,
  type AllowedImageExt,
  type AllowedImageMime,
} from '../lib/imageUtils';
import {
  CHARACTER_IMAGE_LABELS,
  CHARACTER_RIGHTS_CONSENT_TEXT,
  MAX_CHARACTER_IMAGES,
  MAX_RUN_CHARACTERS,
  TRANSPARENT_PNG_TIP,
} from '../lib/providers';
import type { CharacterImageRecord, CharacterRecord } from '../lib/types';
import {
  IconArrowDown,
  IconArrowUp,
  IconCheck,
  IconClose,
  IconPlus,
  IconTrash,
  IconUpload,
} from './Icons';
import { ErrorBanner, InfoBanner } from './StateBlocks';

interface EditableImageItem {
  key: string;
  kind: 'existing' | 'new';
  existing?: CharacterImageRecord;
  previewUrl: string;
  label: string;
  customLabel: boolean;
  // For newly added images:
  blob?: Blob;
  mimeType?: AllowedImageMime;
  ext?: AllowedImageExt;
  width?: number;
  height?: number;
  sizeBytes?: number;
  originalName?: string;
}

function isPresetLabel(label: string): boolean {
  return (CHARACTER_IMAGE_LABELS as readonly string[]).includes(label);
}

export function CharacterEditorForm({
  userId,
  existing,
  submitLabel,
  onSaved,
  onCancel,
}: {
  userId: string;
  existing?: CharacterRecord | null;
  submitLabel?: string;
  onSaved: (character: CharacterRecord) => void;
  onCancel?: () => void;
}) {
  const formId = useId();
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const createdObjectUrlsRef = useRef<string[]>([]);

  const [name, setName] = useState(existing?.name ?? '');
  const [description, setDescription] = useState(existing?.description ?? '');
  const [consent, setConsent] = useState(Boolean(existing?.consent_confirmed));
  const [items, setItems] = useState<EditableImageItem[]>([]);
  const [removedExisting, setRemovedExisting] = useState<CharacterImageRecord[]>([]);
  const [processingImages, setProcessingImages] = useState(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');
  const [imageErrors, setImageErrors] = useState<string[]>([]);

  useEffect(() => {
    let active = true;
    const initialImages = existing?.images ?? [];
    if (initialImages.length === 0) {
      setItems([]);
      return;
    }

    const sorted = [...initialImages].sort((a, b) => a.sort_order - b.sort_order);
    setItems(
      sorted.map((img) => ({
        key: `existing-${img.id}`,
        kind: 'existing',
        existing: img,
        previewUrl: '',
        label: img.label || 'Front',
        customLabel: !isPresetLabel(img.label || 'Front'),
      })),
    );

    const paths = sorted.map((img) => img.storage_path).filter(Boolean);
    createSignedUrlMap('uploads', paths)
      .then((map) => {
        if (!active) return;
        setItems((prev) =>
          prev.map((it) =>
            it.kind === 'existing' && it.existing && map[it.existing.storage_path]
              ? { ...it, previewUrl: map[it.existing.storage_path] }
              : it,
          ),
        );
      })
      .catch(() => {
        // Previews are optional if signed URLs fail.
      });

    return () => {
      active = false;
    };
  }, [existing]);

  useEffect(() => {
    const urls = createdObjectUrlsRef.current;
    return () => {
      for (const u of urls) {
        if (typeof URL !== 'undefined' && typeof URL.revokeObjectURL === 'function') {
          URL.revokeObjectURL(u);
        }
      }
    };
  }, []);

  const handleFilesSelected = async (fileList: FileList | null) => {
    if (!fileList || fileList.length === 0) return;
    setError('');
    setImageErrors([]);

    const files = Array.from(fileList);
    const remainingSlots = MAX_CHARACTER_IMAGES - items.length;
    if (remainingSlots <= 0) {
      setImageErrors([`You can upload up to ${MAX_CHARACTER_IMAGES} images per character.`]);
      if (fileInputRef.current) fileInputRef.current.value = '';
      return;
    }

    const toProcess = files.slice(0, remainingSlots);
    const nextErrors: string[] = [];
    if (files.length > remainingSlots) {
      nextErrors.push(
        `Only ${remainingSlots} more ${remainingSlots === 1 ? 'image' : 'images'} can be added (max ${MAX_CHARACTER_IMAGES}).`,
      );
    }

    setProcessingImages(true);
    const added: EditableImageItem[] = [];
    for (let i = 0; i < toProcess.length; i += 1) {
      const file = toProcess[i];
      try {
        const processed = await processCharacterImage(file);
        const previewUrl =
          typeof URL !== 'undefined' && typeof URL.createObjectURL === 'function'
            ? URL.createObjectURL(processed.blob)
            : '';
        if (previewUrl) {
          createdObjectUrlsRef.current.push(previewUrl);
        }
        const defaultLabel =
          CHARACTER_IMAGE_LABELS[(items.length + added.length) % CHARACTER_IMAGE_LABELS.length] ??
          'Front';
        added.push({
          key: `new-${safeUuid()}`,
          kind: 'new',
          previewUrl,
          label: defaultLabel,
          customLabel: false,
          blob: processed.blob,
          mimeType: processed.mimeType,
          ext: processed.ext,
          width: processed.width,
          height: processed.height,
          sizeBytes: processed.blob.size,
          originalName: file.name,
        });
      } catch (err) {
        const msg = err instanceof Error ? err.message : 'Invalid image file.';
        nextErrors.push(`${file.name}: ${msg}`);
      }
    }

    setProcessingImages(false);
    if (added.length > 0) {
      setItems((prev) => [...prev, ...added]);
    }
    if (nextErrors.length > 0) {
      setImageErrors(nextErrors);
    }
    if (fileInputRef.current) {
      fileInputRef.current.value = '';
    }
  };

  const moveItem = (index: number, delta: -1 | 1) => {
    const target = index + delta;
    if (target < 0 || target >= items.length) return;
    setItems((prev) => {
      const copy = [...prev];
      const [moved] = copy.splice(index, 1);
      copy.splice(target, 0, moved);
      return copy;
    });
  };

  const removeItem = (index: number) => {
    const item = items[index];
    if (!item) return;
    if (item.kind === 'existing' && item.existing) {
      setRemovedExisting((prev) => [...prev, item.existing!]);
    }
    setItems((prev) => prev.filter((_, idx) => idx !== index));
  };

  const setItemPreset = (key: string, value: string) => {
    setItems((prev) =>
      prev.map((it) => {
        if (it.key !== key) return it;
        if (value === '__custom__') {
          return { ...it, customLabel: true, label: isPresetLabel(it.label) ? '' : it.label };
        }
        return { ...it, customLabel: false, label: value };
      }),
    );
  };

  const setItemCustomLabel = (key: string, value: string) => {
    setItems((prev) =>
      prev.map((it) => (it.key === key ? { ...it, label: value.slice(0, 40) } : it)),
    );
  };

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault();
    setError('');

    if (!name.trim()) {
      setError('Enter a name for this character.');
      return;
    }
    if (name.trim().length > 80) {
      setError('Character name must be 80 characters or fewer.');
      return;
    }
    if (!consent) {
      setError('Please confirm that you have permission to use these images before saving.');
      return;
    }

    setSaving(true);
    try {
      const savedChar = existing
        ? await updateCharacter(existing.id, userId, {
            name: name.trim(),
            description: description.trim(),
            consent_confirmed: consent,
          })
        : await createCharacter(userId, {
            name: name.trim(),
            description: description.trim(),
            consent_confirmed: consent,
          });

      // Remove deleted existing images
      if (removedExisting.length > 0) {
        const pathsToDelete: string[] = [];
        for (const rem of removedExisting) {
          await deleteCharacterImage(rem.id, userId);
          pathsToDelete.push(rem.storage_path);
        }
        await removeFromUploadsBucket(pathsToDelete);
      }

      // Upload new images and update order/labels for all images
      const finalImages: CharacterImageRecord[] = [];
      for (let i = 0; i < items.length; i += 1) {
        const it = items[i];
        const cleanLabel = it.label.trim() || 'Front';
        if (it.kind === 'existing' && it.existing) {
          if (it.existing.sort_order !== i || it.existing.label !== cleanLabel) {
            const updated = await updateCharacterImage(it.existing.id, userId, {
              label: cleanLabel,
              sort_order: i,
            });
            finalImages.push(updated);
          } else {
            finalImages.push(it.existing);
          }
        } else if (it.kind === 'new' && it.blob && it.mimeType && it.ext) {
          const storagePath = `${userId}/characters/${savedChar.id}/${safeUuid()}.${it.ext}`;
          await uploadToUploadsBucket(storagePath, it.blob, it.mimeType);
          const inserted = await addCharacterImage(userId, {
            character_id: savedChar.id,
            storage_path: storagePath,
            label: cleanLabel,
            sort_order: i,
            mime_type: it.mimeType,
            size_bytes: it.sizeBytes ?? it.blob.size,
            width: it.width && it.width > 0 ? it.width : null,
            height: it.height && it.height > 0 ? it.height : null,
          });
          finalImages.push(inserted);
        }
      }

      onSaved({ ...savedChar, images: finalImages });
    } catch (err) {
      setError(formatDataError(err));
    } finally {
      setSaving(false);
    }
  };

  return (
    <form className="form form-compact" onSubmit={handleSubmit} noValidate>
      {error && <ErrorBanner message={error} />}

      <div className="field">
        <label className="field-label" htmlFor={`${formId}-name`}>
          Character name
        </label>
        <input
          id={`${formId}-name`}
          className="input"
          type="text"
          maxLength={80}
          placeholder="e.g. Riya (Tech Host)"
          value={name}
          onChange={(e) => setName(e.target.value)}
        />
      </div>

      <div className="field">
        <label className="field-label" htmlFor={`${formId}-desc`}>
          Description (optional)
        </label>
        <textarea
          id={`${formId}-desc`}
          className="textarea"
          rows={3}
          maxLength={1000}
          placeholder="Appearance, outfit, vibe, and speaking style."
          value={description}
          onChange={(e) => setDescription(e.target.value)}
        />
      </div>

      <div className="field">
        <div className="field-label-row">
          <label className="field-label" htmlFor={`${formId}-images`}>
            Reference images ({items.length}/{MAX_CHARACTER_IMAGES})
          </label>
        </div>

        <InfoBanner message={TRANSPARENT_PNG_TIP} />

        <div className="upload-dropzone">
          <input
            ref={fileInputRef}
            id={`${formId}-images`}
            type="file"
            multiple
            accept="image/png,image/jpeg,image/webp"
            className="file-input-hidden"
            disabled={processingImages || items.length >= MAX_CHARACTER_IMAGES || saving}
            onChange={(e) => void handleFilesSelected(e.target.files)}
          />
          <button
            type="button"
            className="btn btn-secondary btn-full"
            disabled={processingImages || items.length >= MAX_CHARACTER_IMAGES || saving}
            onClick={() => fileInputRef.current?.click()}
          >
            <IconUpload />
            <span>
              {processingImages
                ? 'Checking & preparing images…'
                : items.length >= MAX_CHARACTER_IMAGES
                  ? `Maximum ${MAX_CHARACTER_IMAGES} images reached`
                  : 'Upload PNG, JPG, or WebP images'}
            </span>
          </button>
          <span className="field-hint">
            Up to {MAX_CHARACTER_IMAGES} images, max 5 MB each. Large images are resized and
            location metadata (EXIF) is stripped automatically. SVG files are not allowed.
          </span>
        </div>

        {imageErrors.length > 0 && (
          <div className="banner banner-error" role="alert">
            {imageErrors.map((msg, idx) => (
              <div key={idx}>{msg}</div>
            ))}
          </div>
        )}

        {items.length > 0 && (
          <ul className="char-image-list" aria-label="Character images">
            {items.map((item, idx) => (
              <li key={item.key} className="char-image-row">
                <div className="char-image-thumb">
                  {item.previewUrl ? (
                    <img src={item.previewUrl} alt={`${name || 'Character'} - ${item.label || 'image'}`} />
                  ) : (
                    <span className="muted-small">Img {idx + 1}</span>
                  )}
                </div>

                <div className="char-image-controls">
                  <div className="label-chip-row" role="group" aria-label={`Label for image ${idx + 1}`}>
                    {CHARACTER_IMAGE_LABELS.map((preset) => {
                      const active = !item.customLabel && item.label === preset;
                      return (
                        <button
                          key={preset}
                          type="button"
                          className={`label-chip${active ? ' active' : ''}`}
                          onClick={() => setItemPreset(item.key, preset)}
                        >
                          {preset}
                        </button>
                      );
                    })}
                    <button
                      type="button"
                      className={`label-chip${item.customLabel ? ' active' : ''}`}
                      onClick={() => setItemPreset(item.key, '__custom__')}
                    >
                      Custom…
                    </button>
                  </div>

                  {item.customLabel && (
                    <input
                      type="text"
                      className="input input-sm"
                      aria-label={`Custom label for image ${idx + 1}`}
                      placeholder="Enter custom pose or emotion"
                      value={item.label}
                      maxLength={40}
                      onChange={(e) => setItemCustomLabel(item.key, e.target.value)}
                    />
                  )}
                </div>

                <div className="char-image-actions">
                  <button
                    type="button"
                    className="btn-icon"
                    aria-label={`Move image ${idx + 1} up`}
                    disabled={idx === 0 || saving}
                    onClick={() => moveItem(idx, -1)}
                  >
                    <IconArrowUp />
                  </button>
                  <button
                    type="button"
                    className="btn-icon"
                    aria-label={`Move image ${idx + 1} down`}
                    disabled={idx === items.length - 1 || saving}
                    onClick={() => moveItem(idx, 1)}
                  >
                    <IconArrowDown />
                  </button>
                  <button
                    type="button"
                    className="btn-icon btn-icon-danger"
                    aria-label={`Remove image ${idx + 1}`}
                    disabled={saving}
                    onClick={() => removeItem(idx)}
                  >
                    <IconTrash />
                  </button>
                </div>
              </li>
            ))}
          </ul>
        )}
      </div>

      <label className="consent-box" htmlFor={`${formId}-consent`}>
        <input
          id={`${formId}-consent`}
          type="checkbox"
          checked={consent}
          onChange={(e) => setConsent(e.target.checked)}
        />
        <span>{CHARACTER_RIGHTS_CONSENT_TEXT}</span>
      </label>

      <div className="btn-row">
        {onCancel && (
          <button
            type="button"
            className="btn btn-secondary"
            onClick={onCancel}
            disabled={saving}
          >
            Cancel
          </button>
        )}
        <button
          type="submit"
          className="btn btn-primary"
          disabled={saving || processingImages}
        >
          {saving ? 'Saving character…' : submitLabel ?? (existing ? 'Save character' : 'Create character')}
        </button>
      </div>
    </form>
  );
}

export function CharacterPicker({
  userId,
  characters,
  selectedIds,
  loading,
  error,
  onChangeSelectedIds,
  onCharacterCreated,
}: {
  userId: string;
  characters: CharacterRecord[];
  selectedIds: string[];
  loading: boolean;
  error: string;
  onChangeSelectedIds: (ids: string[]) => void;
  onCharacterCreated: (character: CharacterRecord) => void;
}) {
  const [thumbMap, setThumbMap] = useState<Record<string, string>>({});
  const [createOpen, setCreateOpen] = useState(false);

  useEffect(() => {
    let active = true;
    const firstPaths = characters
      .map((c) => c.images?.[0]?.storage_path)
      .filter((p): p is string => Boolean(p));

    if (firstPaths.length === 0) return;

    createSignedUrlMap('uploads', firstPaths)
      .then((map) => {
        if (!active) return;
        setThumbMap((prev) => ({ ...prev, ...map }));
      })
      .catch(() => {
        // Non-fatal preview error.
      });

    return () => {
      active = false;
    };
  }, [characters]);

  const toggleCharacter = (id: string) => {
    if (selectedIds.includes(id)) {
      onChangeSelectedIds(selectedIds.filter((x) => x !== id));
    } else if (selectedIds.length < MAX_RUN_CHARACTERS) {
      onChangeSelectedIds([...selectedIds, id]);
    }
  };

  const selectedCharacters = selectedIds
    .map((id) => characters.find((c) => c.id === id))
    .filter((c): c is CharacterRecord => Boolean(c));

  const limitReached = selectedIds.length >= MAX_RUN_CHARACTERS;

  return (
    <div className="field picker-section">
      <div className="picker-header">
        <div>
          <span className="field-label">
            Add characters ({selectedIds.length}/{MAX_RUN_CHARACTERS})
          </span>
          <p className="field-hint">
            Optionally attach up to {MAX_RUN_CHARACTERS} characters from your library to keep their
            look consistent.
          </p>
        </div>
        <button
          type="button"
          className="btn btn-secondary btn-sm"
          id="picker-create-character-btn"
          onClick={() => setCreateOpen(true)}
        >
          <IconPlus />
          <span>Create new character</span>
        </button>
      </div>

      {selectedCharacters.length > 0 && (
        <div className="selected-char-row" aria-label="Selected characters">
          {selectedCharacters.map((c) => {
            const thumbPath = c.images?.[0]?.storage_path ?? '';
            const thumbUrl = thumbPath ? thumbMap[thumbPath] : '';
            const imgCount = c.images?.length ?? 0;
            return (
              <div key={c.id} className="selected-char-pill">
                <div className="char-avatar-sm">
                  {thumbUrl ? (
                    <img src={thumbUrl} alt={c.name} />
                  ) : (
                    <span>{c.name.slice(0, 1).toUpperCase()}</span>
                  )}
                </div>
                <div className="selected-char-info">
                  <span className="selected-char-name">{c.name}</span>
                  <span className="muted-small">
                    {imgCount} {imgCount === 1 ? 'image' : 'images'}
                  </span>
                </div>
                <button
                  type="button"
                  className="pill-remove-btn"
                  aria-label={`Remove ${c.name}`}
                  onClick={() => toggleCharacter(c.id)}
                >
                  <IconClose />
                </button>
              </div>
            );
          })}
        </div>
      )}

      {loading && <p className="field-hint">Loading your characters…</p>}
      {!loading && error && <ErrorBanner message={error} />}

      {!loading && !error && characters.length === 0 && (
        <p className="field-hint">
          You have not saved any characters yet. Use &ldquo;Create new character&rdquo; above to add one.
        </p>
      )}

      {!loading && !error && characters.length > 0 && (
        <div className="picker-grid" role="group" aria-label="Available characters">
          {characters.map((c) => {
            const isSelected = selectedIds.includes(c.id);
            const thumbPath = c.images?.[0]?.storage_path ?? '';
            const thumbUrl = thumbPath ? thumbMap[thumbPath] : '';
            const imgCount = c.images?.length ?? 0;
            const disabled = !isSelected && limitReached;
            return (
              <button
                key={c.id}
                type="button"
                aria-pressed={isSelected}
                disabled={disabled}
                className={`picker-card${isSelected ? ' selected' : ''}`}
                onClick={() => toggleCharacter(c.id)}
              >
                <div className="char-avatar-sm">
                  {thumbUrl ? (
                    <img src={thumbUrl} alt="" />
                  ) : (
                    <span>{c.name.slice(0, 1).toUpperCase()}</span>
                  )}
                </div>
                <div className="picker-card-text">
                  <span className="picker-card-name">{c.name}</span>
                  <span className="muted-small">
                    {imgCount} {imgCount === 1 ? 'image' : 'images'}
                  </span>
                </div>
                {isSelected && (
                  <span className="picker-check" aria-hidden="true">
                    <IconCheck />
                  </span>
                )}
              </button>
            );
          })}
        </div>
      )}

      {limitReached && (
        <p className="field-hint">
          Maximum of {MAX_RUN_CHARACTERS} characters selected. Remove one to choose another.
        </p>
      )}

      {createOpen && (
        <div className="modal-backdrop" role="dialog" aria-modal="true" aria-label="Create new character">
          <div className="modal-card">
            <div className="modal-header">
              <h2>Create new character</h2>
              <button
                type="button"
                className="btn-icon"
                aria-label="Close create character dialog"
                onClick={() => setCreateOpen(false)}
              >
                <IconClose />
              </button>
            </div>
            <CharacterEditorForm
              userId={userId}
              submitLabel="Save & use character"
              onSaved={(created) => {
                onCharacterCreated(created);
                if (selectedIds.length < MAX_RUN_CHARACTERS) {
                  onChangeSelectedIds([...selectedIds, created.id]);
                }
                setCreateOpen(false);
              }}
              onCancel={() => setCreateOpen(false)}
            />
          </div>
        </div>
      )}
    </div>
  );
}
