import { useState, type ReactNode } from 'react';
import { Link, NavLink, useNavigate } from 'react-router-dom';
import { APP_NAME } from '../config';
import { useAuth } from '../lib/auth';
import { useTheme } from '../lib/theme';
import { formatAuthError } from '../lib/authErrors';
import {
  IconHome,
  IconLink,
  IconLogOut,
  IconMoon,
  IconPlayBrand,
  IconPlus,
  IconSliders,
  IconSun,
  IconUsers,
} from './Icons';

const NAV_ITEMS = [
  { to: '/', label: 'Home', shortLabel: 'Home', end: true, Icon: IconHome },
  { to: '/create', label: 'Create', shortLabel: 'Create', end: false, Icon: IconPlus },
  { to: '/insights', label: 'Insights', shortLabel: 'Stats', end: false, Icon: IconPlayBrand },
  { to: '/characters', label: 'Characters', shortLabel: 'Cast', end: false, Icon: IconUsers },
  { to: '/settings', label: 'AI Settings', shortLabel: 'AI', end: false, Icon: IconSliders },
  { to: '/accounts', label: 'Accounts', shortLabel: 'Links', end: false, Icon: IconLink },
];

export function AppShell({ children }: { children: ReactNode }) {
  const { user, signOut } = useAuth();
  const { theme, toggleTheme } = useTheme();
  const navigate = useNavigate();
  const [logoutError, setLogoutError] = useState('');
  const [loggingOut, setLoggingOut] = useState(false);

  const handleSignOut = async () => {
    setLogoutError('');
    setLoggingOut(true);
    try {
      await signOut();
      navigate('/login', { replace: true });
    } catch (err) {
      setLogoutError(formatAuthError(err));
    } finally {
      setLoggingOut(false);
    }
  };

  const themeLabel = theme === 'light' ? 'Dark' : 'Light';

  return (
    <div className="app-shell">
      <header className="mobile-header">
        <Link to="/" className="brand">
          <span className="brand-mark">
            <IconPlayBrand />
          </span>
          <span className="brand-text">{APP_NAME}</span>
        </Link>
        <div className="mobile-header-actions">
          <button
            type="button"
            className="btn-icon"
            onClick={toggleTheme}
            aria-label={`Switch to ${themeLabel.toLowerCase()} mode`}
            id="mobile-theme-toggle"
          >
            {theme === 'light' ? <IconMoon /> : <IconSun />}
          </button>
          <button
            type="button"
            className="btn-icon"
            onClick={handleSignOut}
            disabled={loggingOut}
            aria-label="Log out"
            id="mobile-logout-btn"
          >
            <IconLogOut />
          </button>
        </div>
      </header>

      <aside className="desktop-sidebar" aria-label="Main navigation">
        <Link to="/" className="brand">
          <span className="brand-mark">
            <IconPlayBrand />
          </span>
          <span className="brand-text">{APP_NAME}</span>
        </Link>

        <nav className="sidebar-nav">
          {NAV_ITEMS.map(({ to, label, end, Icon }) => (
            <NavLink
              key={to}
              to={to}
              end={end}
              className={({ isActive }) => `sidebar-link${isActive ? ' active' : ''}`}
            >
              <Icon />
              <span>{label}</span>
            </NavLink>
          ))}
        </nav>

        <div className="sidebar-footer">
          {user?.email && <div className="sidebar-user" title={user.email}>{user.email}</div>}
          <button
            type="button"
            className="btn-icon"
            onClick={toggleTheme}
            id="desktop-theme-toggle"
          >
            {theme === 'light' ? <IconMoon /> : <IconSun />}
            <span>{themeLabel} mode</span>
          </button>
          <button
            type="button"
            className="btn-icon"
            onClick={handleSignOut}
            disabled={loggingOut}
            id="desktop-logout-btn"
          >
            <IconLogOut />
            <span>{loggingOut ? 'Logging out…' : 'Log out'}</span>
          </button>
        </div>
      </aside>

      <main className="app-main">
        {logoutError && (
          <div className="banner banner-error" role="alert">
            {logoutError}
          </div>
        )}
        {children}
      </main>

      <nav className="bottom-nav bottom-nav-5" aria-label="Mobile navigation">
        {NAV_ITEMS.map(({ to, label, shortLabel, end, Icon }) => (
          <NavLink
            key={to}
            to={to}
            end={end}
            aria-label={label}
            className={({ isActive }) => `bottom-nav-link${isActive ? ' active' : ''}`}
          >
            <Icon />
            <span>{shortLabel}</span>
          </NavLink>
        ))}
      </nav>
    </div>
  );
}
