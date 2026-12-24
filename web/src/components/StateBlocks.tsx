import type { ReactNode } from 'react';

export function LoadingState({ label = 'Loading…' }: { label?: string }) {
  return (
    <div className="state-block" role="status" aria-live="polite">
      <div className="spinner" aria-hidden="true" />
      <p>{label}</p>
    </div>
  );
}

export function EmptyState({
  title,
  description,
  action,
}: {
  title: string;
  description: string;
  action?: ReactNode;
}) {
  return (
    <div className="state-block">
      <h2>{title}</h2>
      <p>{description}</p>
      {action}
    </div>
  );
}

export function ErrorBanner({ message }: { message: string }) {
  return (
    <div className="banner banner-error" role="alert">
      {message}
    </div>
  );
}

export function SuccessBanner({ message }: { message: string }) {
  return (
    <div className="banner banner-ok" role="status">
      {message}
    </div>
  );
}

export function WarnBanner({ message }: { message: ReactNode }) {
  return (
    <div className="banner banner-warn" role="status">
      {message}
    </div>
  );
}

export function InfoBanner({ message }: { message: ReactNode }) {
  return (
    <div className="banner banner-info" role="status">
      {message}
    </div>
  );
}

export function StatusBadge({ status }: { status: string }) {
  const normalized = (status || 'DRAFT').toUpperCase();
  let tone = 'status-draft';
  if (normalized === 'COMPLETED' || normalized === 'APPROVED' || normalized === 'SUCCEEDED') {
    tone = 'status-ok';
  } else if (
    normalized === 'QUEUED' ||
    normalized === 'RUNNING' ||
    normalized === 'WAITING_FOR_QUOTA' ||
    normalized === 'PENDING_APPROVAL' ||
    normalized === 'PUBLISH_UNCERTAIN'
  ) {
    tone = 'status-warn';
  } else if (
    normalized === 'FAILED' ||
    normalized === 'REJECTED' ||
    normalized === 'INTERRUPTED' ||
    normalized === 'CANCELLED'
  ) {
    tone = 'status-danger';
  }
  return <span className={`status-badge ${tone}`}>{normalized.replace(/_/g, ' ')}</span>;
}
