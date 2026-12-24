import type { ReactNode } from 'react';
import { Link } from 'react-router-dom';
import { APP_NAME } from '../config';
import { useTheme } from '../lib/theme';
import { IconMoon, IconPlayBrand, IconSun } from './Icons';

export function AuthLayout({
  title,
  subtitle,
  children,
  footer,
}: {
  title: string;
  subtitle: string;
  children: ReactNode;
  footer?: ReactNode;
}) {
  const { theme, toggleTheme } = useTheme();
  const nextLabel = theme === 'light' ? 'dark' : 'light';

  return (
    <div className="auth-page">
      <div className="auth-topbar">
        <Link to="/login" className="brand">
          <span className="brand-mark">
            <IconPlayBrand />
          </span>
          <span className="brand-text">{APP_NAME}</span>
        </Link>
        <button
          type="button"
          className="btn-icon"
          onClick={toggleTheme}
          aria-label={`Switch to ${nextLabel} mode`}
          id="auth-theme-toggle"
        >
          {theme === 'light' ? <IconMoon /> : <IconSun />}
        </button>
      </div>
      <main className="auth-card">
        <h1>{title}</h1>
        <p className="auth-subtitle">{subtitle}</p>
        {children}
        {footer && <div className="auth-footer">{footer}</div>}
      </main>
    </div>
  );
}
