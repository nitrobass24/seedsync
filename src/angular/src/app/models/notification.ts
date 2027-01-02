export interface Notification {
  level: NotificationLevel;
  /** A translation key, or literal text (e.g. a server error). Rendered as HTML, see escapeHtml. */
  text: string;
  /** Parameters for a translation key. Shown as plain text; a newline is a line break. */
  params?: Record<string, unknown>;
  timestamp: number;
  dismissible: boolean;
}

export enum NotificationLevel {
  SUCCESS = 'success',
  INFO    = 'info',
  WARNING = 'warning',
  DANGER  = 'danger',
}

/** Notifications are rendered as HTML: escape text that isn't ours, such as a file name. */
export function escapeHtml(text: string): string {
  return text.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
}

export function createNotification(
  level: NotificationLevel,
  text: string,
  dismissible = false,
  params?: Record<string, unknown>,
): Notification {
  return {
    level,
    text,
    params,
    timestamp: Date.now(),
    dismissible,
  };
}
