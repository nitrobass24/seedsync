/** Translation keys (see src/app/i18n) for messages that are shown as notifications. */
export const Localization = {
  Error: {
    SERVER_DISCONNECTED: 'notification.disconnected',
  },
  Notification: {
    CONFIG_RESTART: 'notification.configRestart',
    AUTOQUEUE_PATTERN_EMPTY: 'notification.patternEmpty',
    STATUS_CONNECTION_WAITING: 'notification.connectionWaiting',
    STATUS_REMOTE_SCAN_WAITING: 'notification.remoteScanWaiting',
    STATUS_REMOTE_SERVER_ERROR: 'notification.remoteServerError',
    STATUS_REMOTE_SERVER_ERROR_DETAILS: 'notification.remoteServerErrorDetails',
    STATUS_LOCAL_SCAN_ERROR: 'notification.localScanError',
    STATUS_DAMAGED_FILES: 'notification.damagedFiles',
    STATUS_NO_ENABLED_PAIRS: 'notification.noEnabledPairs',
    NEW_VERSION_AVAILABLE: (url: string) =>
      `A new version of SeedSync is available! Click <a href="${url}" target="blank">here</a> to grab the latest version.`,
  },
} as const;
