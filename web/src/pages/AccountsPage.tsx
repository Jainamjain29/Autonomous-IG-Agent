import { IconInstagram, IconYouTube } from '../components/Icons';

const ACCOUNTS = [
  {
    id: 'instagram',
    name: 'Instagram',
    status: 'Not connected - coming next',
    Icon: IconInstagram,
  },
  {
    id: 'youtube',
    name: 'YouTube',
    status: 'Not connected - coming next',
    Icon: IconYouTube,
  },
];

export function AccountsPage() {
  return (
    <div className="stack-lg">
      <div className="page-header">
        <div>
          <h1>Accounts</h1>
          <p className="page-desc">Connected publishing accounts for your workspace.</p>
        </div>
      </div>

      <div className="stack">
        {ACCOUNTS.map(({ id, name, status, Icon }) => (
          <section key={id} className="card" aria-labelledby={`account-${id}`}>
            <div className="account-row">
              <div className="account-info">
                <div className="account-icon">
                  <Icon />
                </div>
                <div>
                  <h2 id={`account-${id}`}>{name}</h2>
                  <p className="account-status">{status}</p>
                </div>
              </div>
            </div>
          </section>
        ))}
      </div>
    </div>
  );
}
