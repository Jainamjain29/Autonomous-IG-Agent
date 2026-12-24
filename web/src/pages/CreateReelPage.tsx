import { useState } from 'react';
import { Link } from 'react-router-dom';
import { createDraftRun } from '../lib/api';
import { useAuth } from '../lib/auth';
import { formatDataError } from '../lib/authErrors';
import type { DraftRunInput, RunRecord } from '../lib/types';
import { ReelForm } from '../components/ReelForm';
import { IconArrowLeft } from '../components/Icons';
import { InfoBanner, SuccessBanner } from '../components/StateBlocks';

export function CreateReelPage() {
  const { user } = useAuth();
  const [savedRun, setSavedRun] = useState<RunRecord | null>(null);

  const handleSave = async (input: DraftRunInput) => {
    if (!user) throw new Error('Please log in to save a draft.');
    try {
      const created = await createDraftRun(user.id, input);
      setSavedRun(created);
    } catch (err) {
      throw new Error(formatDataError(err));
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
        <p className="page-desc">Save a Reel draft with your preferred mode, platform, engine, and voice.</p>
      </div>

      {savedRun ? (
        <div className="card stack">
          <SuccessBanner message="Draft saved." />
          <InfoBanner message="Making Reels from the website is coming in the next update" />
          <div className="btn-row">
            <Link to={`/reels/${savedRun.id}`} className="btn btn-primary">
              View draft
            </Link>
            <button
              type="button"
              className="btn btn-secondary"
              onClick={() => setSavedRun(null)}
            >
              Create another draft
            </button>
          </div>
        </div>
      ) : (
        <div className="card stack">
          <InfoBanner message="Making Reels from the website is coming in the next update" />
          <ReelForm
            submitLabel="Save draft"
            submittingLabel="Saving draft…"
            onSubmit={handleSave}
          />
        </div>
      )}
    </div>
  );
}
