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
export const OVERRIDE_NOTE = 'Overridden by Path Pairs when any pair is enabled';

/** Note shown on FTPS-only options while the transfer protocol is SFTP. */
export const FTPS_ONLY_NOTE = 'Enabled only when Transfer Protocol is set to FTPS';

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
  header: 'Server',
  id: 'server',
  options: [
    {
      type: OptionType.Text,
      label: 'Server Address',
      valuePath: ['lftp', 'remote_address'],
      description: null,
      requiresRestart: true,
    },
    {
      type: OptionType.Text,
      label: 'Server User',
      valuePath: ['lftp', 'remote_username'],
      description: null,
      requiresRestart: true,
    },
    {
      type: OptionType.Password,
      label: 'Server Password',
      valuePath: ['lftp', 'remote_password'],
      description: 'Required unless SSH key authentication is enabled',
      requiresRestart: true,
    },
    {
      type: OptionType.Checkbox,
      label: 'Use password-less key-based authentication',
      valuePath: ['lftp', 'use_ssh_key'],
      description: null,
      requiresRestart: true,
    },
    {
      type: OptionType.Text,
      label: 'Remote SSH Port',
      valuePath: ['lftp', 'remote_port'],
      description: null,
      requiresRestart: true,
    },
    {
      type: OptionType.Directory,
      label: 'Server Directory',
      valuePath: ['lftp', 'remote_path'],
      description: 'Path to your files on the remote server',
      requiresRestart: true,
      disabledWhen: 'pairsEnabled',
      overrideNote: OVERRIDE_NOTE,
    },
    {
      type: OptionType.Directory,
      label: 'Local Directory',
      valuePath: ['lftp', 'local_path'],
      description: 'Downloaded files are placed here',
      requiresRestart: true,
      disabledWhen: 'pairsEnabled',
      overrideNote: OVERRIDE_NOTE,
    },
    {
      type: OptionType.Text,
      label: 'Server Script Path',
      valuePath: ['lftp', 'remote_path_to_scan_script'],
      description: 'Where to install scanner script on remote server',
      requiresRestart: true,
    },
    {
      type: OptionType.Text,
      label: 'Remote Python Path',
      valuePath: ['lftp', 'remote_python_path'],
      description:
        'Path to Python 3 on the remote server. Leave empty to use the default "python3". ' +
        'Set this if your seedbox has a custom Python install (e.g. "~/python3/bin/python3").',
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
  header: 'Transfer Protocol',
  id: 'ftps',
  options: [
    {
      type: OptionType.Select,
      label: 'Transfer Protocol',
      valuePath: ['lftp', 'protocol'],
      description:
        'SFTP (default) or FTPS for bulk file transfers. FTPS can be substantially faster ' +
        'on high-latency links. File discovery always uses SSH, so SSH access is required ' +
        'even when FTPS is selected.',
      choices: ['sftp', 'ftps'],
      requiresRestart: true,
    },
    {
      type: OptionType.Text,
      label: 'Remote FTP Port',
      valuePath: ['lftp', 'remote_ftp_port'],
      description: 'FTPS port on the remote server. Used only when the transfer protocol is FTPS.',
      requiresRestart: true,
      disabledWhen: 'protocolSftp',
      overrideNote: FTPS_ONLY_NOTE,
    },
    {
      type: OptionType.Checkbox,
      label: 'Verify FTPS certificate',
      valuePath: ['lftp', 'ftp_ssl_verify_certificate'],
      description:
        'Validate the remote server\'s TLS certificate when using FTPS. ' +
        'Off by default because many seedboxes use self-signed or mismatched certificates; ' +
        'leaving it off means the connection is encrypted but not authenticated.',
      requiresRestart: true,
      disabledWhen: 'protocolSftp',
      overrideNote: FTPS_ONLY_NOTE,
    },
  ],
};

export const OPTIONS_CONTEXT_DISCOVERY: IOptionsContext = {
  header: 'File Discovery',
  id: 'file-discovery',
  options: [
    {
      type: OptionType.Text,
      label: 'Exclude Patterns',
      valuePath: ['general', 'exclude_patterns'],
      description:
        'Comma-separated glob patterns for files to ignore (e.g. ".*,*.nfo,*.txt"). ' +
        'Matching remote files will be hidden and never synced.',
    },
    {
      type: OptionType.Text,
      label: 'Remote Scan Interval (ms)',
      valuePath: ['controller', 'interval_ms_remote_scan'],
      description: 'How often the remote server is scanned for new files',
      requiresRestart: true,
    },
    {
      type: OptionType.Text,
      label: 'Local Scan Interval (ms)',
      valuePath: ['controller', 'interval_ms_local_scan'],
      description: 'How often the local directory is scanned',
      requiresRestart: true,
    },
    {
      type: OptionType.Text,
      label: 'Downloading Scan Interval (ms)',
      valuePath: ['controller', 'interval_ms_downloading_scan'],
      description: 'How often the downloading information is updated',
      requiresRestart: true,
    },
  ],
};

export const OPTIONS_CONTEXT_CONNECTIONS: IOptionsContext = {
  header: 'Connections',
  id: 'connections',
  options: [
    {
      type: OptionType.Text,
      label: 'Max Parallel Downloads',
      valuePath: ['lftp', 'num_max_parallel_downloads'],
      description:
        'How many items download in parallel.\n' + '(cmd:queue-parallel)',
    },
    {
      type: OptionType.Text,
      label: 'Max Total Connections',
      valuePath: ['lftp', 'num_max_total_connections'],
      description:
        'Maximum number of connections. 0 for unlimited.\n' + '(net:connection-limit)',
    },
    {
      type: OptionType.Text,
      label: 'Max Connections Per File (Single-File)',
      valuePath: ['lftp', 'num_max_connections_per_root_file'],
      description:
        'Number of connections for single-file download.\n' +
        '(pget:default-n)',
    },
    {
      type: OptionType.Text,
      label: 'Max Connections Per File (Directory)',
      valuePath: ['lftp', 'num_max_connections_per_dir_file'],
      description:
        'Number of per-file connections for directory download.\n' +
        '(mirror:use-pget-n)',
    },
    {
      type: OptionType.Text,
      label: 'Max Parallel Files (Directory)',
      valuePath: ['lftp', 'num_max_parallel_files_per_download'],
      description:
        'Maximum number of files to fetch in parallel for single directory download.\n' +
        '(mirror:parallel-transfer-count)',
    },
    {
      type: OptionType.Checkbox,
      label: 'Rename unfinished/downloading files',
      valuePath: ['lftp', 'use_temp_file'],
      description: 'Unfinished and downloading files will be named *.lftp',
    },
    {
      type: OptionType.Text,
      label: 'Bandwidth Limit',
      valuePath: ['lftp', 'net_limit_rate'],
      description:
        'Download speed limit. Supports suffixes: K, M (e.g. 500K, 2M). ' +
        '0 or empty for unlimited.\n' +
        '(net:limit-rate)',
    },
  ],
};

export const OPTIONS_CONTEXT_OTHER: IOptionsContext = {
  header: 'Other Settings',
  id: 'other-settings',
  options: [
    {
      type: OptionType.Text,
      label: 'Web GUI Port',
      valuePath: ['web', 'port'],
      description: null,
      requiresRestart: true,
    },
    {
      type: OptionType.Password,
      label: 'API Key',
      valuePath: ['web', 'api_key'],
      description: 'Require this key for API access. Leave empty to disable.',
      requiresRestart: true,
    },
    {
      type: OptionType.Checkbox,
      label: 'Enable nested folder navigation',
      valuePath: ['controller', 'enable_nested_navigation'],
      description:
        'Browse into subfolders of a tracked directory and queue, stop, or delete ' +
        'individual nested files and folders as independent jobs. Nested files ' +
        "can't be queued while the staging directory is in use.",
    },
  ],
};

export const OPTIONS_CONTEXT_AUTOQUEUE: IOptionsContext = {
  header: 'AutoQueue',
  id: 'autoqueue',
  options: [
    {
      type: OptionType.Checkbox,
      label: 'Enable AutoQueue',
      valuePath: ['autoqueue', 'enabled'],
      description: null,
      requiresRestart: true,
      disabledWhen: 'pairsEnabled',
      overrideNote: OVERRIDE_NOTE,
    },
    {
      type: OptionType.Checkbox,
      label: 'Restrict to patterns',
      valuePath: ['autoqueue', 'patterns_only'],
      description: 'Only autoqueue files that match a pattern',
      requiresRestart: true,
    },
    {
      type: OptionType.Checkbox,
      label: 'Enable auto extraction',
      valuePath: ['autoqueue', 'auto_extract'],
      description: 'Automatically extract files',
      requiresRestart: true,
    },
    {
      type: OptionType.Checkbox,
      label: 'Delete from remote after download',
      valuePath: ['autoqueue', 'auto_delete_remote'],
      description:
        'Automatically delete files from the remote server after successful download',
    },
  ],
};

export const OPTIONS_CONTEXT_STAGING: IOptionsContext = {
  header: 'Staging Directory',
  id: 'staging',
  options: [
    {
      type: OptionType.Checkbox,
      label: 'Use staging directory',
      valuePath: ['controller', 'use_staging'],
      description: 'Download files to a staging directory before moving to the final location',
      requiresRestart: true,
    },
    {
      type: OptionType.Text,
      label: 'Staging Path',
      valuePath: ['controller', 'staging_path'],
      description: 'Temporary directory where files are downloaded before being moved',
      requiresRestart: true,
    },
  ],
};

export const OPTIONS_CONTEXT_ADVANCED_LFTP: IOptionsContext = {
  header: 'Advanced LFTP',
  id: 'advanced-lftp',
  options: [
    {
      type: OptionType.Text,
      label: 'Socket Buffer Size',
      valuePath: ['lftp', 'net_socket_buffer'],
      description:
        'Socket buffer size. Supports suffixes: K, M (e.g. 8M, 16M). ' +
        'Larger values improve throughput on fast links.\n' +
        '(net:socket-buffer)',
    },
    {
      type: OptionType.Text,
      label: 'SFTP Packets In Flight',
      valuePath: ['lftp', 'sftp_max_packets_in_flight'],
      description:
        'Number of SFTP read requests kept in flight per connection. ' +
        'Higher values greatly improve throughput on high-latency links.\n' +
        '(sftp:max-packets-in-flight)',
    },
    {
      type: OptionType.Text,
      label: 'SFTP Read Size',
      valuePath: ['lftp', 'sftp_size_read'],
      description:
        'Size of each SFTP read request, in bytes (hex like 0x20000 is accepted). ' +
        'Per-connection throughput is capped near (packets in flight × read size) ÷ round-trip time.\n' +
        '(sftp:size-read)',
    },
    {
      type: OptionType.Text,
      label: 'Min Chunk Size',
      valuePath: ['lftp', 'pget_min_chunk_size'],
      description:
        'Minimum chunk size for parallel file downloads. Supports suffixes: K, M, G (e.g. 100M).\n' +
        '(pget:min-chunk-size)',
    },
    {
      type: OptionType.Checkbox,
      label: 'Parallel Directories',
      valuePath: ['lftp', 'mirror_parallel_directories'],
      description:
        'Download directory contents in parallel rather than sequentially.\n' +
        '(mirror:parallel-directories)',
    },
    {
      type: OptionType.Text,
      label: 'Network Timeout (s)',
      valuePath: ['lftp', 'net_timeout'],
      description:
        'Seconds to wait for network operations before timing out.\n' +
        '(net:timeout)',
    },
    {
      type: OptionType.Text,
      label: 'Max Retries',
      valuePath: ['lftp', 'net_max_retries'],
      description:
        'Maximum number of retries on network errors. 0 for unlimited.\n' +
        '(net:max-retries)',
    },
    {
      type: OptionType.Text,
      label: 'Reconnect Interval Base (s)',
      valuePath: ['lftp', 'net_reconnect_interval_base'],
      description:
        'Base delay in seconds before reconnecting after a failure.\n' +
        '(net:reconnect-interval-base)',
    },
    {
      type: OptionType.Text,
      label: 'Reconnect Interval Multiplier',
      valuePath: ['lftp', 'net_reconnect_interval_multiplier'],
      description:
        'Multiplier applied to the reconnect delay after each consecutive failure.\n' +
        '(net:reconnect-interval-multiplier)',
    },
  ],
};

export const OPTIONS_CONTEXT_LOGGING: IOptionsContext = {
  header: 'Logging',
  id: 'logging',
  options: [
    {
      type: OptionType.Select,
      label: 'Log Level',
      valuePath: ['general', 'log_level'],
      description: 'Controls which log messages are recorded',
      choices: ['DEBUG', 'INFO', 'WARNING', 'ERROR', 'CRITICAL'],
      requiresRestart: true,
    },
    {
      type: OptionType.Checkbox,
      label: 'Verbose LFTP Logging',
      valuePath: ['general', 'verbose'],
      description: 'Log all LFTP command output (log level must be set to DEBUG for logs to appear).',
    },
    {
      type: OptionType.Select,
      label: 'Log Format',
      valuePath: ['logging', 'log_format'],
      description: 'Log output format',
      choices: ['standard', 'json'],
      requiresRestart: true,
    },
  ],
};

export const OPTIONS_CONTEXT_NOTIFICATIONS: IOptionsContext = {
  header: 'Notifications',
  id: 'notifications',
  options: [
    {
      type: OptionType.Text,
      label: 'Webhook URL',
      valuePath: ['notifications', 'webhook_url'],
      description: 'HTTP(S) URL to POST notifications to. Leave empty to disable.',
    },
    {
      type: OptionType.Checkbox,
      label: 'Notify on download start',
      valuePath: ['notifications', 'notify_on_download_start'],
      description: null,
    },
    {
      type: OptionType.Checkbox,
      label: 'Notify on download complete',
      valuePath: ['notifications', 'notify_on_download_complete'],
      description: null,
    },
    {
      type: OptionType.Checkbox,
      label: 'Notify on extraction complete',
      valuePath: ['notifications', 'notify_on_extraction_complete'],
      description: null,
    },
    {
      type: OptionType.Checkbox,
      label: 'Notify on extraction failed',
      valuePath: ['notifications', 'notify_on_extraction_failed'],
      description: null,
    },
    {
      type: OptionType.Checkbox,
      label: 'Notify on delete complete',
      valuePath: ['notifications', 'notify_on_delete_complete'],
      description: null,
    },
    {
      type: OptionType.Password,
      label: 'Discord Webhook URL',
      valuePath: ['notifications', 'discord_webhook_url'],
      description: 'Discord channel webhook URL. Leave empty to disable.',
    },
    {
      type: OptionType.Password,
      label: 'Telegram Bot Token',
      valuePath: ['notifications', 'telegram_bot_token'],
      description: 'Token from @BotFather. Leave empty to disable.',
    },
    {
      type: OptionType.Text,
      label: 'Telegram Chat ID',
      valuePath: ['notifications', 'telegram_chat_id'],
      description: 'Numeric ID of the chat/channel to post to.',
    },
  ],
};

export const OPTIONS_CONTEXT_VALIDATE: IOptionsContext = {
  header: 'Integrity Check',
  id: 'integrity-check',
  options: [
    {
      type: OptionType.Checkbox,
      label: 'Verify transfers inline (recommended)',
      valuePath: ['validate', 'xfer_verify'],
      description:
        'Have LFTP verify checksums during transfer using the Hash Algorithm below. ' +
        'Independent of the post-download validation settings.\n' +
        '(xfer:verify)',
    },
    {
      type: OptionType.Checkbox,
      label: 'Enable post-download validation',
      valuePath: ['validate', 'enabled'],
      description:
        'Allow manual and automatic validation of downloaded files by comparing local and remote checksums via SSH. ' +
        'Not available when auto-remote delete is enabled.',
    },
    {
      type: OptionType.Checkbox,
      label: 'Auto-validate after download',
      valuePath: ['validate', 'auto_validate'],
      description: 'Automatically validate files when download completes. Requires post-download validation above.',
      disabledWhen: 'validateDisabled',
    },
    {
      type: OptionType.Select,
      label: 'Hash Algorithm',
      valuePath: ['validate', 'algorithm'],
      description: 'Checksum algorithm used for both inline transfer verification and post-download validation',
      choices: ['md5', 'sha1', 'sha256'],
      disabledWhen: 'validateDisabled',
    },
  ],
};

export const OPTIONS_CONTEXT_EXTRACT: IOptionsContext = {
  header: 'Archive Extraction',
  id: 'extraction',
  options: [
    {
      type: OptionType.Checkbox,
      label: 'Extract archives in the downloads directory',
      valuePath: ['controller', 'use_local_path_as_extract_path'],
      description: null,
      requiresRestart: true,
    },
    {
      type: OptionType.Text,
      label: 'Extract Path',
      valuePath: ['controller', 'extract_path'],
      description:
        'When option above is disabled, extract archives to this directory',
      requiresRestart: true,
    },
  ],
};
