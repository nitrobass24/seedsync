export interface Notification {
  level: NotificationLevel;
  /** A translation key, or literal text (e.g. a server error), which is shown as is. */
  text: string;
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
): Notification {
  return {
    level,
    text,
    timestamp: Date.now(),
    dismissible,
  };
}
