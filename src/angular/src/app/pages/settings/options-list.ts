import { Config, ConfigSection } from '../../models/config';
import { OptionType, OptionValue } from './option.component';

/**
 * A [section, option] path into the Config model. The union over Config's
 * sections keeps each tuple's second element constrained to keys of that
 * section, so a typo or a renamed field is a compile error rather than a
 * silently-broken magic string.
 */
export type ConfigValuePath = {
  [S in keyof Config]: [S, keyof Config[S]];
}[keyof Config];

/**
 * Conditions under which an option is rendered disabled. The component maps
 * each flag to a runtime predicate; co-locating the condition with the option
 * definition keeps the disable rules next to the options they affect.
 */
export type OptionDisabledWhen = 'pairsEnabled' | 'validateDisabled' | 'protocolSftp';

/** `label`, `description`, `overrideNote` and context `header` are translation keys (see src/app/i18n). */
export interface IOption {
  type: OptionType;
  label: string;
  valuePath: ConfigValuePath;
  description: string | null;
  disabled?: boolean;
  choices?: string[];
  requiresRestart?: boolean;
  /** When set, the option is disabled while the named condition holds. */
  disabledWhen?: OptionDisabledWhen;
  /** Description shown in place of the default while disabledWhen is active. */
  overrideNote?: string;
}

/** Note shown on options that Path Pairs overrides once any pair is enabled. */
export const OVERRIDE_NOTE = 'settings.overriddenByPairs';

/** Note shown on FTPS-only options while the transfer protocol is SFTP. */
export const FTPS_ONLY_NOTE = 'settings.ftpsOnly';

/** Read a config value by its typed [section, option] path. */
export function getConfigValue(config: Config, path: ConfigValuePath): OptionValue {
  const [section, option] = path;
  // path is a typo-checked ConfigValuePath; the read itself is dynamic, so the
  // string-indexed section access is localized here through ConfigSection.
  const sectionObj = config[section] as unknown as ConfigSection;
  if (!sectionObj) return null;
  return sectionObj[option as string] ?? null;
}

/** Flags that can currently disable an option (see OptionDisabledWhen). */
export type ActiveDisableFlags = Record<OptionDisabledWhen, boolean>;

/**
 * Apply each option's disabledWhen/overrideNote rule: an option is disabled
 * when its flag is active, and its description is swapped for overrideNote
 * when one is provided.
 */
export function applyDisableRules(context: IOptionsContext, active: ActiveDisableFlags): IOptionsContext {
  return {
    ...context,
    options: context.options.map((option) => {
      if (option.disabledWhen && active[option.disabledWhen]) {
        return option.overrideNote !== undefined
          ? { ...option, disabled: true, description: option.overrideNote }
          : { ...option, disabled: true };
      }
      return option;
    }),
  };
}

export interface IOptionsContext {
  header: string;
  id: string;
  options: IOption[];
}

export const OPTIONS_CONTEXT_SERVER: IOptionsContext = {
  header: 'section.server',
  id: 'server',
  options: [
    {
      type: OptionType.Text,
      label: 'setting.lftp.remote_address.label',
      valuePath: ['lftp', 'remote_address'],
      description: null,
      requiresRestart: true,
    },
    {
      type: OptionType.Text,
      label: 'setting.lftp.remote_username.label',
      valuePath: ['lftp', 'remote_username'],
      description: null,
      requiresRestart: true,
    },
    {
      type: OptionType.Password,
      label: 'setting.lftp.remote_password.label',
      valuePath: ['lftp', 'remote_password'],
      description: 'setting.lftp.remote_password.description',
      requiresRestart: true,
    },
    {
      type: OptionType.Checkbox,
      label: 'setting.lftp.use_ssh_key.label',
      valuePath: ['lftp', 'use_ssh_key'],
      description: null,
      requiresRestart: true,
    },
    {
      type: OptionType.Text,
      label: 'setting.lftp.remote_port.label',
      valuePath: ['lftp', 'remote_port'],
      description: null,
      requiresRestart: true,
    },
    {
      type: OptionType.Directory,
      label: 'setting.lftp.remote_path.label',
      valuePath: ['lftp', 'remote_path'],
      description: 'setting.lftp.remote_path.description',
      requiresRestart: true,
      disabledWhen: 'pairsEnabled',
      overrideNote: OVERRIDE_NOTE,
    },
    {
      type: OptionType.Directory,
      label: 'setting.lftp.local_path.label',
      valuePath: ['lftp', 'local_path'],
      description: 'setting.lftp.local_path.description',
      requiresRestart: true,
      disabledWhen: 'pairsEnabled',
      overrideNote: OVERRIDE_NOTE,
    },
    {
      type: OptionType.Text,
      label: 'setting.lftp.remote_path_to_scan_script.label',
      valuePath: ['lftp', 'remote_path_to_scan_script'],
      description: 'setting.lftp.remote_path_to_scan_script.description',
      requiresRestart: true,
    },
    {
      type: OptionType.Text,
      label: 'setting.lftp.remote_python_path.label',
      valuePath: ['lftp', 'remote_python_path'],
      description: 'setting.lftp.remote_python_path.description',
      requiresRestart: true,
    },
  ],
};

/**
 * Dedicated Transfer Protocol section (rendered top-right, above Connections)
 * so the transfer-protocol choice and its FTPS-only options are discoverable
 * instead of being buried among the SSH server fields.
 */
export const OPTIONS_CONTEXT_FTPS: IOptionsContext = {
  header: 'section.ftps',
  id: 'ftps',
  options: [
    {
      type: OptionType.Select,
      label: 'setting.lftp.protocol.label',
      valuePath: ['lftp', 'protocol'],
      description: 'setting.lftp.protocol.description',
      choices: ['sftp', 'ftps'],
      requiresRestart: true,
    },
    {
      type: OptionType.Text,
      label: 'setting.lftp.remote_ftp_port.label',
      valuePath: ['lftp', 'remote_ftp_port'],
      description: 'setting.lftp.remote_ftp_port.description',
      requiresRestart: true,
      disabledWhen: 'protocolSftp',
      overrideNote: FTPS_ONLY_NOTE,
    },
    {
      type: OptionType.Checkbox,
      label: 'setting.lftp.ftp_ssl_verify_certificate.label',
      valuePath: ['lftp', 'ftp_ssl_verify_certificate'],
      description: 'setting.lftp.ftp_ssl_verify_certificate.description',
      requiresRestart: true,
      disabledWhen: 'protocolSftp',
      overrideNote: FTPS_ONLY_NOTE,
    },
  ],
};

export const OPTIONS_CONTEXT_DISCOVERY: IOptionsContext = {
  header: 'section.file-discovery',
  id: 'file-discovery',
  options: [
    {
      type: OptionType.Text,
      label: 'setting.general.exclude_patterns.label',
      valuePath: ['general', 'exclude_patterns'],
      description: 'setting.general.exclude_patterns.description',
    },
    {
      type: OptionType.Text,
      label: 'setting.controller.interval_ms_remote_scan.label',
      valuePath: ['controller', 'interval_ms_remote_scan'],
      description: 'setting.controller.interval_ms_remote_scan.description',
      requiresRestart: true,
    },
    {
      type: OptionType.Text,
      label: 'setting.controller.interval_ms_local_scan.label',
      valuePath: ['controller', 'interval_ms_local_scan'],
      description: 'setting.controller.interval_ms_local_scan.description',
      requiresRestart: true,
    },
    {
      type: OptionType.Text,
      label: 'setting.controller.interval_ms_downloading_scan.label',
      valuePath: ['controller', 'interval_ms_downloading_scan'],
      description: 'setting.controller.interval_ms_downloading_scan.description',
      requiresRestart: true,
    },
  ],
};

export const OPTIONS_CONTEXT_CONNECTIONS: IOptionsContext = {
  header: 'section.connections',
  id: 'connections',
  options: [
    {
      type: OptionType.Text,
      label: 'setting.lftp.num_max_parallel_downloads.label',
      valuePath: ['lftp', 'num_max_parallel_downloads'],
      description: 'setting.lftp.num_max_parallel_downloads.description',
    },
    {
      type: OptionType.Text,
      label: 'setting.lftp.num_max_total_connections.label',
      valuePath: ['lftp', 'num_max_total_connections'],
      description: 'setting.lftp.num_max_total_connections.description',
    },
    {
      type: OptionType.Text,
      label: 'setting.lftp.num_max_connections_per_root_file.label',
      valuePath: ['lftp', 'num_max_connections_per_root_file'],
      description: 'setting.lftp.num_max_connections_per_root_file.description',
    },
    {
      type: OptionType.Text,
      label: 'setting.lftp.num_max_connections_per_dir_file.label',
      valuePath: ['lftp', 'num_max_connections_per_dir_file'],
      description: 'setting.lftp.num_max_connections_per_dir_file.description',
    },
    {
      type: OptionType.Text,
      label: 'setting.lftp.num_max_parallel_files_per_download.label',
      valuePath: ['lftp', 'num_max_parallel_files_per_download'],
      description: 'setting.lftp.num_max_parallel_files_per_download.description',
    },
    {
      type: OptionType.Checkbox,
      label: 'setting.lftp.use_temp_file.label',
      valuePath: ['lftp', 'use_temp_file'],
      description: 'setting.lftp.use_temp_file.description',
    },
    {
      type: OptionType.Text,
      label: 'setting.lftp.net_limit_rate.label',
      valuePath: ['lftp', 'net_limit_rate'],
      description: 'setting.lftp.net_limit_rate.description',
    },
  ],
};

export const OPTIONS_CONTEXT_OTHER: IOptionsContext = {
  header: 'section.other-settings',
  id: 'other-settings',
  options: [
    {
      type: OptionType.Text,
      label: 'setting.web.port.label',
      valuePath: ['web', 'port'],
      description: null,
      requiresRestart: true,
    },
    {
      type: OptionType.Password,
      label: 'setting.web.api_key.label',
      valuePath: ['web', 'api_key'],
      description: 'setting.web.api_key.description',
      requiresRestart: true,
    },
    {
      type: OptionType.Checkbox,
      label: 'setting.controller.enable_nested_navigation.label',
      valuePath: ['controller', 'enable_nested_navigation'],
      description: 'setting.controller.enable_nested_navigation.description',
    },
  ],
};

export const OPTIONS_CONTEXT_AUTOQUEUE: IOptionsContext = {
  header: 'section.autoqueue',
  id: 'autoqueue',
  options: [
    {
      type: OptionType.Checkbox,
      label: 'setting.autoqueue.enabled.label',
      valuePath: ['autoqueue', 'enabled'],
      description: null,
      requiresRestart: true,
      disabledWhen: 'pairsEnabled',
      overrideNote: OVERRIDE_NOTE,
    },
    {
      type: OptionType.Checkbox,
      label: 'setting.autoqueue.patterns_only.label',
      valuePath: ['autoqueue', 'patterns_only'],
      description: 'setting.autoqueue.patterns_only.description',
      requiresRestart: true,
    },
    {
      type: OptionType.Checkbox,
      label: 'setting.autoqueue.auto_extract.label',
      valuePath: ['autoqueue', 'auto_extract'],
      description: 'setting.autoqueue.auto_extract.description',
      requiresRestart: true,
    },
    {
      type: OptionType.Checkbox,
      label: 'setting.autoqueue.auto_delete_remote.label',
      valuePath: ['autoqueue', 'auto_delete_remote'],
      description: 'setting.autoqueue.auto_delete_remote.description',
    },
  ],
};

export const OPTIONS_CONTEXT_STAGING: IOptionsContext = {
  header: 'section.staging',
  id: 'staging',
  options: [
    {
      type: OptionType.Checkbox,
      label: 'setting.controller.use_staging.label',
      valuePath: ['controller', 'use_staging'],
      description: 'setting.controller.use_staging.description',
      requiresRestart: true,
    },
    {
      type: OptionType.Text,
      label: 'setting.controller.staging_path.label',
      valuePath: ['controller', 'staging_path'],
      description: 'setting.controller.staging_path.description',
      requiresRestart: true,
    },
  ],
};

export const OPTIONS_CONTEXT_ADVANCED_LFTP: IOptionsContext = {
  header: 'section.advanced-lftp',
  id: 'advanced-lftp',
  options: [
    {
      type: OptionType.Text,
      label: 'setting.lftp.net_socket_buffer.label',
      valuePath: ['lftp', 'net_socket_buffer'],
      description: 'setting.lftp.net_socket_buffer.description',
    },
    {
      type: OptionType.Text,
      label: 'setting.lftp.sftp_max_packets_in_flight.label',
      valuePath: ['lftp', 'sftp_max_packets_in_flight'],
      description: 'setting.lftp.sftp_max_packets_in_flight.description',
    },
    {
      type: OptionType.Text,
      label: 'setting.lftp.sftp_size_read.label',
      valuePath: ['lftp', 'sftp_size_read'],
      description: 'setting.lftp.sftp_size_read.description',
    },
    {
      type: OptionType.Text,
      label: 'setting.lftp.pget_min_chunk_size.label',
      valuePath: ['lftp', 'pget_min_chunk_size'],
      description: 'setting.lftp.pget_min_chunk_size.description',
    },
    {
      type: OptionType.Checkbox,
      label: 'setting.lftp.mirror_parallel_directories.label',
      valuePath: ['lftp', 'mirror_parallel_directories'],
      description: 'setting.lftp.mirror_parallel_directories.description',
    },
    {
      type: OptionType.Text,
      label: 'setting.lftp.net_timeout.label',
      valuePath: ['lftp', 'net_timeout'],
      description: 'setting.lftp.net_timeout.description',
    },
    {
      type: OptionType.Text,
      label: 'setting.lftp.net_max_retries.label',
      valuePath: ['lftp', 'net_max_retries'],
      description: 'setting.lftp.net_max_retries.description',
    },
    {
      type: OptionType.Text,
      label: 'setting.lftp.net_reconnect_interval_base.label',
      valuePath: ['lftp', 'net_reconnect_interval_base'],
      description: 'setting.lftp.net_reconnect_interval_base.description',
    },
    {
      type: OptionType.Text,
      label: 'setting.lftp.net_reconnect_interval_multiplier.label',
      valuePath: ['lftp', 'net_reconnect_interval_multiplier'],
      description: 'setting.lftp.net_reconnect_interval_multiplier.description',
    },
  ],
};

export const OPTIONS_CONTEXT_LOGGING: IOptionsContext = {
  header: 'section.logging',
  id: 'logging',
  options: [
    {
      type: OptionType.Select,
      label: 'setting.general.log_level.label',
      valuePath: ['general', 'log_level'],
      description: 'setting.general.log_level.description',
      choices: ['DEBUG', 'INFO', 'WARNING', 'ERROR', 'CRITICAL'],
      requiresRestart: true,
    },
    {
      type: OptionType.Checkbox,
      label: 'setting.general.verbose.label',
      valuePath: ['general', 'verbose'],
      description: 'setting.general.verbose.description',
    },
    {
      type: OptionType.Select,
      label: 'setting.logging.log_format.label',
      valuePath: ['logging', 'log_format'],
      description: 'setting.logging.log_format.description',
      choices: ['standard', 'json'],
      requiresRestart: true,
    },
  ],
};

export const OPTIONS_CONTEXT_NOTIFICATIONS: IOptionsContext = {
  header: 'section.notifications',
  id: 'notifications',
  options: [
    {
      type: OptionType.Text,
      label: 'setting.notifications.webhook_url.label',
      valuePath: ['notifications', 'webhook_url'],
      description: 'setting.notifications.webhook_url.description',
    },
    {
      type: OptionType.Checkbox,
      label: 'setting.notifications.notify_on_download_start.label',
      valuePath: ['notifications', 'notify_on_download_start'],
      description: null,
    },
    {
      type: OptionType.Checkbox,
      label: 'setting.notifications.notify_on_download_complete.label',
      valuePath: ['notifications', 'notify_on_download_complete'],
      description: null,
    },
    {
      type: OptionType.Checkbox,
      label: 'setting.notifications.notify_on_extraction_complete.label',
      valuePath: ['notifications', 'notify_on_extraction_complete'],
      description: null,
    },
    {
      type: OptionType.Checkbox,
      label: 'setting.notifications.notify_on_extraction_failed.label',
      valuePath: ['notifications', 'notify_on_extraction_failed'],
      description: null,
    },
    {
      type: OptionType.Checkbox,
      label: 'setting.notifications.notify_on_delete_complete.label',
      valuePath: ['notifications', 'notify_on_delete_complete'],
      description: null,
    },
    {
      type: OptionType.Password,
      label: 'setting.notifications.discord_webhook_url.label',
      valuePath: ['notifications', 'discord_webhook_url'],
      description: 'setting.notifications.discord_webhook_url.description',
    },
    {
      type: OptionType.Password,
      label: 'setting.notifications.telegram_bot_token.label',
      valuePath: ['notifications', 'telegram_bot_token'],
      description: 'setting.notifications.telegram_bot_token.description',
    },
    {
      type: OptionType.Text,
      label: 'setting.notifications.telegram_chat_id.label',
      valuePath: ['notifications', 'telegram_chat_id'],
      description: 'setting.notifications.telegram_chat_id.description',
    },
  ],
};

export const OPTIONS_CONTEXT_VALIDATE: IOptionsContext = {
  header: 'section.integrity-check',
  id: 'integrity-check',
  options: [
    {
      type: OptionType.Checkbox,
      label: 'setting.validate.xfer_verify.label',
      valuePath: ['validate', 'xfer_verify'],
      description: 'setting.validate.xfer_verify.description',
    },
    {
      type: OptionType.Checkbox,
      label: 'setting.validate.enabled.label',
      valuePath: ['validate', 'enabled'],
      description: 'setting.validate.enabled.description',
    },
    {
      type: OptionType.Checkbox,
      label: 'setting.validate.auto_validate.label',
      valuePath: ['validate', 'auto_validate'],
      description: 'setting.validate.auto_validate.description',
      disabledWhen: 'validateDisabled',
    },
    {
      type: OptionType.Select,
      label: 'setting.validate.algorithm.label',
      valuePath: ['validate', 'algorithm'],
      description: 'setting.validate.algorithm.description',
      choices: ['md5', 'sha1', 'sha256'],
      disabledWhen: 'validateDisabled',
    },
  ],
};

export const OPTIONS_CONTEXT_EXTRACT: IOptionsContext = {
  header: 'section.extraction',
  id: 'extraction',
  options: [
    {
      type: OptionType.Checkbox,
      label: 'setting.controller.use_local_path_as_extract_path.label',
      valuePath: ['controller', 'use_local_path_as_extract_path'],
      description: null,
      requiresRestart: true,
    },
    {
      type: OptionType.Text,
      label: 'setting.controller.extract_path.label',
      valuePath: ['controller', 'extract_path'],
      description: 'setting.controller.extract_path.description',
      requiresRestart: true,
    },
  ],
};
