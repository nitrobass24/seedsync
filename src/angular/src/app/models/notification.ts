export interface Notification {
  level: NotificationLevel;
  /** A translation key, or literal text (e.g. a server error), which is shown as is. */
  text: string;
  /** Parameters for a translation key. */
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
