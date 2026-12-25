import { Link } from 'react-router-dom';
import { APP_NAME, CONTACT_EMAIL } from '../config';

function LegalShell({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <main style={{ maxWidth: 720, margin: '0 auto', padding: '2rem 1rem' }} className="stack-lg">
      <div>
        <Link to="/" className="field-hint">← Back to {APP_NAME}</Link>
        <h1>{title}</h1>
        <div className="banner" role="note">
          <strong>Draft for owner review.</strong> Have a qualified person review this page before opening {APP_NAME} to the public. Contact: <a href={`mailto:${CONTACT_EMAIL}`}>{CONTACT_EMAIL}</a>
        </div>
      </div>
      <div className="card stack">{children}</div>
      <footer className="btn-row" style={{ flexWrap: 'wrap', gap: '1rem' }}>
        <Link to="/privacy">Privacy Policy</Link>
        <Link to="/terms">Terms</Link>
        <Link to="/data-deletion">Data Deletion</Link>
        <Link to="/login">Log in</Link>
      </footer>
    </main>
  );
}

export function PrivacyPolicyPage() {
  return (
    <LegalShell title="Privacy Policy">
      <p>
        {APP_NAME} stores your account email, your Reel drafts and generated videos, any character images you upload,
        your AI provider settings, encrypted API keys, and connected Instagram/YouTube OAuth tokens.
      </p>
      <h2>AI providers &amp; free Gemini keys</h2>
      <p>
        When you create a Reel or request Insights suggestions, your prompts and scripts are sent to the AI provider
        you choose (for example Gemini, OpenAI, DeepSeek, Claude, Groq, or a custom HTTPS endpoint) using your own API key.
        <strong> If you use a free Gemini API key, Google may use your submitted content to improve its products.</strong>{' '}
        Check your chosen provider&apos;s own privacy terms.
      </p>
      <h2>Storage &amp; retention</h2>
      <p>
        Work files are automatically removed 7 days after a Reel finishes, and generated videos are removed after 30 days.
        API keys and social tokens are encrypted server-side and are never returned to the browser.
      </p>
      <h2>Your choices</h2>
      <p>
        You can download your data as JSON or delete your account permanently at any time from the Accounts page.
        Questions: <a href={`mailto:${CONTACT_EMAIL}`}>{CONTACT_EMAIL}</a>.
      </p>
    </LegalShell>
  );
}

export function TermsPage() {
  return (
    <LegalShell title="Terms of Service">
      <p>
        By creating an account on {APP_NAME}, you confirm that you are <strong>18 or older</strong> and that you are
        <strong> not located in the EEA, UK, or Switzerland</strong>.
      </p>
      <h2>Your content &amp; permissions</h2>
      <p>
        You must own or have permission to use all scripts, videos, and character images you upload.
        You may not upload images of a real person without their consent or anyone under 18.
      </p>
      <h2>Usage limits</h2>
      <p>
        Free-tier limits apply per account: up to 3 new Reels per 24 hours, 5 publishes per 24 hours, 200 MB of storage,
        and 20 characters. New Reels may be paused temporarily if shared storage reaches 900 MB.
      </p>
      <h2>Publishing &amp; availability</h2>
      <p>
        Publishing to Instagram and YouTube happens only when you approve a Reel and confirm Publish.
        The service is provided as-is without guarantees of uptime or third-party API availability.
        Questions: <a href={`mailto:${CONTACT_EMAIL}`}>{CONTACT_EMAIL}</a>.
      </p>
    </LegalShell>
  );
}

export function DataDeletionPage() {
  return (
    <LegalShell title="Data Deletion">
      <p>
        You can delete your {APP_NAME} account and all associated data yourself in seconds:
      </p>
      <ol style={{ paddingLeft: '1.25rem' }}>
        <li>Log in and open <strong>Accounts</strong>.</li>
        <li>Optionally click <strong>Download my data</strong> to save a JSON copy (without keys or tokens).</li>
        <li>In the Delete Account section, type <code>DELETE MY ACCOUNT</code> and confirm.</li>
      </ol>
      <p>
        Deleting your account disconnects Instagram and YouTube, wipes stored tokens and API keys, deletes all uploaded
        files and generated videos, removes your database rows, and deletes your login.
      </p>
      <p>
        If you cannot log in, email <a href={`mailto:${CONTACT_EMAIL}`}>{CONTACT_EMAIL}</a> from your account email
        and ask for deletion.
      </p>
    </LegalShell>
  );
}
