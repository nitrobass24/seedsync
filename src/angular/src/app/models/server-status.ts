export interface DamagedFile {
  name: string;
  problem: string;
}

/**
 * ServerStatus model.
 */
export interface ServerStatus {
  server: {
    up: boolean;
    errorMessage: string | null;
    /** Saved files that could not be loaded; syncing is stopped until they are fixed. */
    damagedFiles: DamagedFile[];
  };
  controller: {
    latestRemoteScanTime: Date | null;
    latestRemoteScanFailed: boolean;
    latestRemoteScanError: string | null;
    noEnabledPairs: boolean;
  };
}

/** A delete or cleanup that failed after its request was answered, as serialized by the backend. */
export interface CommandFailure {
  time: string;
  pair_id: string | null;
  name: string;
  error: string;
}

/**
 * ServerStatus as serialized by the backend.
 * Note: naming convention matches that used in JSON.
 */
export interface ServerStatusJson {
  server: {
    up: boolean;
    error_msg: string;
    damaged_files: DamagedFile[];
  };
  controller: {
    latest_local_scan_time: string | null;
    latest_remote_scan_time: string | null;
    latest_remote_scan_failed: boolean;
    latest_remote_scan_error: string | null;
    no_enabled_pairs: boolean;
    latest_command_failure: CommandFailure | null;
  };
}

export function serverStatusFromJson(json: ServerStatusJson): ServerStatus {
  let latestRemoteScanTime: Date | null = null;
  if (json.controller.latest_remote_scan_time != null) {
    latestRemoteScanTime = new Date(1000 * +json.controller.latest_remote_scan_time);
  }

  return {
    server: {
      up: json.server.up,
      errorMessage: json.server.error_msg,
      damagedFiles: json.server.damaged_files,
    },
    controller: {
      latestRemoteScanTime,
      latestRemoteScanFailed: json.controller.latest_remote_scan_failed,
      latestRemoteScanError: json.controller.latest_remote_scan_error,
      noEnabledPairs: json.controller.no_enabled_pairs,
    },
  };
}
