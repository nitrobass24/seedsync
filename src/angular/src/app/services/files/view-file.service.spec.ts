import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { TestBed } from "@angular/core/testing";
import { BehaviorSubject, of } from "rxjs";
import { ViewFileService, ViewFileFilterCriteria, VIEW_FILE_COALESCE_MS } from "./view-file.service";
import { ModelFileService } from "./model-file.service";
import { PathPairsService } from "../settings/path-pairs.service";
import { ConfigService } from "../settings/config.service";
import { LoggerService } from "../utils/logger.service";
import { ModelFile, ModelFileState } from "../../models/model-file";
import { PathPair } from "../../models/path-pair";
import { ViewFile, ViewFileStatus } from "../../models/view-file";
import { FileAction } from "../../models/file-action";
import { WebReaction } from "../utils/rest.service";
import { fileKey } from "./file-key";

function makeModelFile(
  overrides: Partial<ModelFile> & { name: string },
): ModelFile {
  return {
    pair_id: null,
    is_dir: false,
    local_size: 0,
    remote_size: 0,
    state: ModelFileState.DEFAULT,
    downloading_speed: 0,
    eta: 0,
    // Matches the real backend invariant: a top-level ModelFile's full_path
    // always equals its name (ModelFile.full_path returns self.name when
    // parent is None). ViewFileService's diffing keys off fullPath, so tests
    // must uphold this or the indices/prevModelFiles key spaces diverge.
    full_path: overrides.name,
    is_extractable: false,
    local_created_timestamp: null,
    local_modified_timestamp: null,
    remote_created_timestamp: null,
    remote_modified_timestamp: null,
    children: [],
    ...overrides,
  };
}

interface TestConfig {
  controller: { enable_nested_navigation: boolean; use_staging?: boolean; staging_path?: string };
}
const STAGING_ON: TestConfig = {
  controller: { enable_nested_navigation: true, use_staging: true, staging_path: "/staging" },
};

describe("ViewFileService", () => {
  let service: ViewFileService;
  let modelFilesSubject: BehaviorSubject<Map<string, ModelFile>>;
  let pairsSubject: BehaviorSubject<PathPair[]>;
  // Nested navigation on by default, so nested-row specs see children.
  let configSubject: BehaviorSubject<TestConfig>;
  let mockModelFileService: {
    files$: ReturnType<BehaviorSubject<Map<string, ModelFile>>["asObservable"]>;
    command: ReturnType<typeof vi.fn>;
  };

  beforeEach(() => {
    modelFilesSubject = new BehaviorSubject<Map<string, ModelFile>>(new Map());
    pairsSubject = new BehaviorSubject<PathPair[]>([]);
    configSubject = new BehaviorSubject<TestConfig>({
      controller: { enable_nested_navigation: true },
    });
    mockModelFileService = {
      files$: modelFilesSubject.asObservable(),
      command: vi.fn(),
    };
    TestBed.configureTestingModule({
      providers: [
        ViewFileService,
        { provide: ModelFileService, useValue: mockModelFileService },
        { provide: PathPairsService, useValue: { pairs$: pairsSubject.asObservable() } },
        { provide: ConfigService, useValue: { config$: configSubject.asObservable() } },
        {
          provide: LoggerService,
          useValue: {
            debug: vi.fn(),
            error: vi.fn(),
            info: vi.fn(),
            warn: vi.fn(),
          },
        },
      ],
    });
    service = TestBed.inject(ViewFileService);
  });

  function latestFiles(): ViewFile[] {
    let result: ViewFile[] = [];
    service.files$.subscribe((f) => (result = f));
    return result;
  }

  function latestFilteredFiles(): ViewFile[] {
    let result: ViewFile[] = [];
    service.filteredFiles$.subscribe((f) => (result = f));
    return result;
  }

  function emitModelFiles(files: ModelFile[]): void {
    const map = new Map<string, ModelFile>();
    for (const f of files) {
      const key = fileKey(f.pair_id, f.name);
      map.set(key, f);
    }
    modelFilesSubject.next(map);
  }

  // --- Status mapping ---

  it("should map DEFAULT state with local_size > 0 and remote_size > 0 to STOPPED", () => {
    emitModelFiles([
      makeModelFile({
        name: "partial",
        local_size: 50,
        remote_size: 200,
        state: ModelFileState.DEFAULT,
      }),
    ]);

    const files = latestFiles();
    expect(files.length).toBe(1);
    expect(files[0].status).toBe(ViewFileStatus.STOPPED);
  });

  it("should map DEFAULT state with local_size = 0 to DEFAULT", () => {
    emitModelFiles([
      makeModelFile({
        name: "empty",
        local_size: 0,
        remote_size: 200,
        state: ModelFileState.DEFAULT,
      }),
    ]);

    expect(latestFiles()[0].status).toBe(ViewFileStatus.DEFAULT);
  });

  it("should map QUEUED state to QUEUED status", () => {
    emitModelFiles([
      makeModelFile({ name: "q", state: ModelFileState.QUEUED }),
    ]);
    expect(latestFiles()[0].status).toBe(ViewFileStatus.QUEUED);
  });

  it("should map DOWNLOADING state to DOWNLOADING status", () => {
    emitModelFiles([
      makeModelFile({ name: "dl", state: ModelFileState.DOWNLOADING }),
    ]);
    expect(latestFiles()[0].status).toBe(ViewFileStatus.DOWNLOADING);
  });

  it("should map DOWNLOADED state to DOWNLOADED status", () => {
    emitModelFiles([
      makeModelFile({ name: "done", state: ModelFileState.DOWNLOADED }),
    ]);
    expect(latestFiles()[0].status).toBe(ViewFileStatus.DOWNLOADED);
  });

  it("should map DELETED state to DELETED status", () => {
    emitModelFiles([
      makeModelFile({ name: "del", state: ModelFileState.DELETED }),
    ]);
    expect(latestFiles()[0].status).toBe(ViewFileStatus.DELETED);
  });

  it("should map EXTRACTING state to EXTRACTING status", () => {
    emitModelFiles([
      makeModelFile({ name: "ext", state: ModelFileState.EXTRACTING }),
    ]);
    expect(latestFiles()[0].status).toBe(ViewFileStatus.EXTRACTING);
  });

  it("should map EXTRACTED state to EXTRACTED status", () => {
    emitModelFiles([
      makeModelFile({ name: "exd", state: ModelFileState.EXTRACTED }),
    ]);
    expect(latestFiles()[0].status).toBe(ViewFileStatus.EXTRACTED);
  });

  // --- Percent downloaded ---

  it("should set percentDownloaded to 100 when remoteSize is 0", () => {
    emitModelFiles([
      makeModelFile({ name: "noremote", local_size: 50, remote_size: 0 }),
    ]);
    expect(latestFiles()[0].percentDownloaded).toBe(100);
  });

  it("should calculate percentDownloaded as truncated integer", () => {
    emitModelFiles([
      makeModelFile({ name: "partial", local_size: 50, remote_size: 200 }),
    ]);
    expect(latestFiles()[0].percentDownloaded).toBe(25);
  });

  it("should truncate percentDownloaded (not round)", () => {
    emitModelFiles([
      makeModelFile({ name: "trunc", local_size: 1, remote_size: 3 }),
    ]);
    // 100 * 1 / 3 = 33.33... → truncated to 33
    expect(latestFiles()[0].percentDownloaded).toBe(33);
  });

  // --- Action flags ---

  it("should set isQueueable for STOPPED status with remoteSize > 0", () => {
    emitModelFiles([
      makeModelFile({
        name: "stopped",
        local_size: 50,
        remote_size: 200,
        state: ModelFileState.DEFAULT,
      }),
    ]);

    const file = latestFiles()[0];
    expect(file.status).toBe(ViewFileStatus.STOPPED);
    expect(file.isQueueable).toBe(true);
    expect(file.isStoppable).toBe(false);
  });

  it("should set isStoppable for DOWNLOADING status", () => {
    emitModelFiles([
      makeModelFile({ name: "dl", state: ModelFileState.DOWNLOADING }),
    ]);

    const file = latestFiles()[0];
    expect(file.isStoppable).toBe(true);
    expect(file.isQueueable).toBe(false);
  });

  it("should set isStoppable for QUEUED status", () => {
    emitModelFiles([
      makeModelFile({ name: "q", state: ModelFileState.QUEUED }),
    ]);
    expect(latestFiles()[0].isStoppable).toBe(true);
  });

  it("should set isExtractable when status allows and localSize > 0", () => {
    emitModelFiles([
      makeModelFile({
        name: "downloaded",
        local_size: 100,
        remote_size: 100,
        state: ModelFileState.DOWNLOADED,
      }),
    ]);
    expect(latestFiles()[0].isExtractable).toBe(true);
  });

  it("should not set isExtractable when localSize is 0", () => {
    emitModelFiles([
      makeModelFile({
        name: "remote-only",
        local_size: 0,
        remote_size: 100,
        state: ModelFileState.DOWNLOADED,
      }),
    ]);
    expect(latestFiles()[0].isExtractable).toBe(false);
  });

  it("should set isLocallyDeletable when status allows and localSize > 0", () => {
    emitModelFiles([
      makeModelFile({
        name: "local",
        local_size: 100,
        remote_size: 100,
        state: ModelFileState.DOWNLOADED,
      }),
    ]);
    expect(latestFiles()[0].isLocallyDeletable).toBe(true);
  });

  it("should set isRemotelyDeletable when status allows and remoteSize > 0", () => {
    emitModelFiles([
      makeModelFile({
        name: "remote",
        local_size: 0,
        remote_size: 100,
        state: ModelFileState.DEFAULT,
      }),
    ]);
    expect(latestFiles()[0].isRemotelyDeletable).toBe(true);
  });

  it("should set isRemotelyDeletable for DELETED status with remoteSize > 0", () => {
    emitModelFiles([
      makeModelFile({
        name: "del",
        remote_size: 100,
        state: ModelFileState.DELETED,
      }),
    ]);
    expect(latestFiles()[0].isRemotelyDeletable).toBe(true);
  });

  // --- isCleanupLocalable ---

  it("should not set isCleanupLocalable when not a directory, even with local-only content", () => {
    emitModelFiles([
      makeModelFile({
        name: "file",
        is_dir: false,
        state: ModelFileState.DEFAULT,
        children: [makeModelFile({ name: "child", local_size: 10, remote_size: null })],
      }),
    ]);
    expect(latestFiles()[0].isCleanupLocalable).toBe(false);
  });

  it("should not set isCleanupLocalable for a directory with no children", () => {
    emitModelFiles([
      makeModelFile({ name: "dir", is_dir: true, state: ModelFileState.DEFAULT, children: [] }),
    ]);
    expect(latestFiles()[0].isCleanupLocalable).toBe(false);
  });

  it("should not set isCleanupLocalable when the only child is mirrored remotely", () => {
    emitModelFiles([
      makeModelFile({
        name: "dir",
        is_dir: true,
        state: ModelFileState.DEFAULT,
        children: [makeModelFile({ name: "child", local_size: 10, remote_size: 10 })],
      }),
    ]);
    expect(latestFiles()[0].isCleanupLocalable).toBe(false);
  });

  it("should set isCleanupLocalable when a child exists locally but not remotely", () => {
    emitModelFiles([
      makeModelFile({
        name: "dir",
        is_dir: true,
        state: ModelFileState.DEFAULT,
        children: [makeModelFile({ name: "child", local_size: 10, remote_size: null })],
      }),
    ]);
    expect(latestFiles()[0].isCleanupLocalable).toBe(true);
  });

  it("should set isCleanupLocalable when a nested descendant is local-only", () => {
    const localOnlyChild = makeModelFile({ name: "stray", local_size: 10, remote_size: null });
    const nestedDir = makeModelFile({
      name: "nested",
      is_dir: true,
      local_size: 10,
      remote_size: 10,
      children: [localOnlyChild],
    });
    emitModelFiles([
      makeModelFile({
        name: "dir",
        is_dir: true,
        state: ModelFileState.DEFAULT,
        children: [nestedDir],
      }),
    ]);
    expect(latestFiles()[0].isCleanupLocalable).toBe(true);
  });

  it("should not set isCleanupLocalable when the only child is a mirrored empty directory", () => {
    emitModelFiles([
      makeModelFile({
        name: "dir",
        is_dir: true,
        state: ModelFileState.DEFAULT,
        children: [
          makeModelFile({ name: "child", is_dir: true, local_size: 0, remote_size: 0, children: [] }),
        ],
      }),
    ]);
    expect(latestFiles()[0].isCleanupLocalable).toBe(false);
  });

  it("should not set isCleanupLocalable when status does not allow local actions", () => {
    emitModelFiles([
      makeModelFile({
        name: "dir",
        is_dir: true,
        state: ModelFileState.QUEUED,
        children: [makeModelFile({ name: "child", local_size: 10, remote_size: null })],
      }),
    ]);
    expect(latestFiles()[0].isCleanupLocalable).toBe(false);
  });

  it("should not set isCleanupLocalable when the folder no longer exists remotely", () => {
    // Mirrors the backend's "folder no longer exists remotely" guard: with an
    // empty/failed remote listing every child reads as local-only, so cleanup
    // would gut a folder that is actually still mirrored (#663 review).
    const children = [makeModelFile({ name: "child", local_size: 10, remote_size: null })];
    emitModelFiles([
      makeModelFile({ name: "dir", is_dir: true, state: ModelFileState.DEFAULT, remote_size: null, children }),
    ]);
    expect(latestFiles()[0].isCleanupLocalable).toBe(false);

    // Same tree with the folder present remotely is cleanupable, so the
    // assertion above is not passing on the status gate.
    emitModelFiles([
      makeModelFile({ name: "dir", is_dir: true, state: ModelFileState.DEFAULT, remote_size: 10, children }),
    ]);
    expect(latestFiles()[0].isCleanupLocalable).toBe(true);
  });

  it("should update isCleanupLocalable when only a child's remote_size changes, with identical parent fields", () => {
    // A remote rename replaces a same-size mirrored child with a local-only one;
    // every scalar field on the parent dir stays the same (#663 review).
    const mirroredChild = makeModelFile({ name: "x.mkv", local_size: 100, remote_size: 100 });
    emitModelFiles([
      makeModelFile({
        name: "dir",
        is_dir: true,
        local_size: 100,
        remote_size: 100,
        state: ModelFileState.DEFAULT,
        children: [mirroredChild],
      }),
    ]);
    expect(latestFiles()[0].isCleanupLocalable).toBe(false);

    const orphanedChild = makeModelFile({ name: "x.mkv", local_size: 100, remote_size: null });
    emitModelFiles([
      makeModelFile({
        name: "dir",
        is_dir: true,
        local_size: 100,
        remote_size: 100,
        state: ModelFileState.DEFAULT,
        children: [orphanedChild],
      }),
    ]);
    expect(latestFiles()[0].isCleanupLocalable).toBe(true);
  });

  // --- hasDownloadingDescendant ---

  it("should not set hasDownloadingDescendant when not a directory, even with an active child", () => {
    emitModelFiles([
      makeModelFile({
        name: "file",
        is_dir: false,
        children: [makeModelFile({ name: "child", state: ModelFileState.DOWNLOADING })],
      }),
    ]);
    expect(latestFiles()[0].hasDownloadingDescendant).toBe(false);
  });

  it("should not set hasDownloadingDescendant for a directory with no children", () => {
    emitModelFiles([
      makeModelFile({ name: "dir", is_dir: true, state: ModelFileState.DEFAULT, children: [] }),
    ]);
    expect(latestFiles()[0].hasDownloadingDescendant).toBe(false);
  });

  it("should not set hasDownloadingDescendant when all children are Default/Downloaded", () => {
    emitModelFiles([
      makeModelFile({
        name: "dir",
        is_dir: true,
        state: ModelFileState.DEFAULT,
        children: [
          makeModelFile({ name: "a", state: ModelFileState.DOWNLOADED }),
          makeModelFile({ name: "b", state: ModelFileState.DEFAULT }),
        ],
      }),
    ]);
    expect(latestFiles()[0].hasDownloadingDescendant).toBe(false);
  });

  it("should set hasDownloadingDescendant when a direct child is Queued", () => {
    emitModelFiles([
      makeModelFile({
        name: "dir",
        is_dir: true,
        state: ModelFileState.DEFAULT,
        children: [makeModelFile({ name: "child", state: ModelFileState.QUEUED })],
      }),
    ]);
    expect(latestFiles()[0].hasDownloadingDescendant).toBe(true);
  });

  it("should set hasDownloadingDescendant when a direct child is Downloading", () => {
    emitModelFiles([
      makeModelFile({
        name: "dir",
        is_dir: true,
        state: ModelFileState.DEFAULT,
        children: [makeModelFile({ name: "child", state: ModelFileState.DOWNLOADING })],
      }),
    ]);
    expect(latestFiles()[0].hasDownloadingDescendant).toBe(true);
  });

  it("should not set hasDownloadingDescendant on a subfolder whose ancestor's own job is active", () => {
    // "dir" is mirroring: "sub" has no independent job, its leaf is just part of that mirror.
    const leaf = makeModelFile({ name: "leaf.rar", state: ModelFileState.DOWNLOADING });
    const sub = makeModelFile({ name: "sub", is_dir: true, state: ModelFileState.DEFAULT, children: [leaf] });
    emitModelFiles([makeModelFile({ name: "dir", is_dir: true, state: ModelFileState.DOWNLOADING, children: [sub] })]);
    expect(latestFiles()[0].children[0].hasDownloadingDescendant).toBe(false);
  });

  it("should set hasDownloadingDescendant when a deeply nested (grandchild) descendant is Downloading", () => {
    const grandchild = makeModelFile({ name: "leaf.rar", state: ModelFileState.DOWNLOADING });
    const child = makeModelFile({ name: "Sub", is_dir: true, state: ModelFileState.DEFAULT, children: [grandchild] });
    emitModelFiles([
      makeModelFile({ name: "dir", is_dir: true, state: ModelFileState.DEFAULT, children: [child] }),
    ]);
    expect(latestFiles()[0].hasDownloadingDescendant).toBe(true);
  });

  it("sets hasDownloadingDescendant on every folder in the stack, not just the top-level one", () => {
    // Mirrors NestedTest/Extras/bonus.bin: downloading the leaf should flag
    // BOTH the top-level folder and the intermediate nested folder.
    const bonus = makeModelFile({ name: "bonus.bin", full_path: "NestedTest/Extras/bonus.bin", state: ModelFileState.DOWNLOADING });
    const extras = makeModelFile({
      name: "Extras", full_path: "NestedTest/Extras", is_dir: true, state: ModelFileState.DEFAULT, children: [bonus],
    });
    emitModelFiles([
      makeModelFile({ name: "NestedTest", is_dir: true, state: ModelFileState.DEFAULT, children: [extras] }),
    ]);

    expect(findByName(latestFiles(), "NestedTest")!.hasDownloadingDescendant).toBe(true);
    expect(findByName(latestFiles(), "Extras")!.hasDownloadingDescendant).toBe(true);
  });

  it("widens isStoppable to true for an intermediate nested folder with hasDownloadingDescendant", () => {
    const bonus = makeModelFile({ name: "bonus.bin", full_path: "NestedTest/Extras/bonus.bin", state: ModelFileState.DOWNLOADING });
    const extras = makeModelFile({
      name: "Extras", full_path: "NestedTest/Extras", is_dir: true, state: ModelFileState.DEFAULT, children: [bonus],
    });
    emitModelFiles([
      makeModelFile({ name: "NestedTest", is_dir: true, state: ModelFileState.DEFAULT, children: [extras] }),
    ]);

    expect(findByName(latestFiles(), "Extras")!.isStoppable).toBe(true);
  });

  it("should NOT set hasDownloadingDescendant when the folder's own state is Downloading", () => {
    emitModelFiles([
      makeModelFile({
        name: "dir",
        is_dir: true,
        state: ModelFileState.DOWNLOADING,
        children: [makeModelFile({ name: "child", state: ModelFileState.DOWNLOADING })],
      }),
    ]);
    expect(latestFiles()[0].hasDownloadingDescendant).toBe(false);
  });

  it("should NOT set hasDownloadingDescendant when the folder's own state is Queued", () => {
    emitModelFiles([
      makeModelFile({
        name: "dir",
        is_dir: true,
        state: ModelFileState.QUEUED,
        children: [makeModelFile({ name: "child", state: ModelFileState.QUEUED })],
      }),
    ]);
    expect(latestFiles()[0].hasDownloadingDescendant).toBe(false);
  });

  it("should widen isStoppable to true when hasDownloadingDescendant is true even though status is Default", () => {
    emitModelFiles([
      makeModelFile({
        name: "dir",
        is_dir: true,
        state: ModelFileState.DEFAULT,
        children: [makeModelFile({ name: "child", state: ModelFileState.DOWNLOADING })],
      }),
    ]);
    const file = latestFiles()[0];
    expect(file.status).toBe(ViewFileStatus.DEFAULT);
    expect(file.isStoppable).toBe(true);
  });

  it("does not set hasDownloadingDescendant while nested navigation is off", () => {
    configSubject.next({ controller: { enable_nested_navigation: false } });
    emitModelFiles([
      makeModelFile({
        name: "dir",
        is_dir: true,
        state: ModelFileState.DEFAULT,
        children: [makeModelFile({ name: "child", state: ModelFileState.DOWNLOADING })],
      }),
    ]);
    const dir = latestFiles()[0];
    expect(dir.hasDownloadingDescendant).toBe(false);
    expect(dir.isStoppable).toBe(false);
  });

  function emitQueueableTree(): void {
    emitModelFiles([
      makeModelFile({
        name: "dir",
        is_dir: true,
        remote_size: 100,
        children: [makeModelFile({ name: "child", remote_size: 100 })],
      }),
    ]);
  }

  it("blocks queuing nested rows while staging is on, but not the top-level row", () => {
    configSubject.next(STAGING_ON);
    emitQueueableTree();
    expect(findByName(latestFiles(), "dir")!.isQueueable).toBe(true);
    expect(findByName(latestFiles(), "child")!.isQueueable).toBe(false);
  });

  it("re-enables queuing nested rows when staging is turned off", () => {
    configSubject.next(STAGING_ON);
    emitQueueableTree();
    configSubject.next({ controller: { enable_nested_navigation: true, use_staging: false } });
    expect(findByName(latestFiles(), "child")!.isQueueable).toBe(true);
  });

  it("should update hasDownloadingDescendant when only a nested descendant's state changes, with identical parent scalar fields", () => {
    const idleChild = makeModelFile({ name: "leaf.rar", state: ModelFileState.DEFAULT });
    emitModelFiles([
      makeModelFile({ name: "dir", is_dir: true, state: ModelFileState.DEFAULT, children: [idleChild] }),
    ]);
    expect(latestFiles()[0].hasDownloadingDescendant).toBe(false);

    const activeChild = makeModelFile({ name: "leaf.rar", state: ModelFileState.DOWNLOADING });
    emitModelFiles([
      makeModelFile({ name: "dir", is_dir: true, state: ModelFileState.DEFAULT, children: [activeChild] }),
    ]);
    expect(latestFiles()[0].hasDownloadingDescendant).toBe(true);
  });

  // --- Disabling Queue/Stop on nested descendants under an active ancestor ---

  it("forces isQueueable/isStoppable false for a nested child when its parent's own state is active", () => {
    const child = makeModelFile({ name: "leaf.rar", full_path: "Top/leaf.rar", state: ModelFileState.QUEUED });
    emitModelFiles([
      makeModelFile({ name: "Top", is_dir: true, state: ModelFileState.DOWNLOADING, children: [child] }),
    ]);
    const nested = latestFiles()[0].children[0];
    expect(nested.isQueueable).toBe(false);
    expect(nested.isStoppable).toBe(false);
  });

  it("leaves isQueueable/isStoppable derived normally for a nested child when no ancestor is active", () => {
    const child = makeModelFile({
      name: "leaf.rar", full_path: "Top/leaf.rar", state: ModelFileState.DEFAULT,
      local_size: 0, remote_size: 100,
    });
    emitModelFiles([
      makeModelFile({ name: "Top", is_dir: true, state: ModelFileState.DEFAULT, children: [child] }),
    ]);
    const nested = latestFiles()[0].children[0];
    expect(nested.isQueueable).toBe(true);
    expect(nested.isStoppable).toBe(false);
  });

  // --- Disabling delete/cleanup where it would hit an in-flight download ---

  it("disables delete for a downloaded nested file while its parent's own job is active", () => {
    const child = makeModelFile({
      name: "leaf.rar", full_path: "Top/leaf.rar", state: ModelFileState.DOWNLOADED,
      local_size: 100, remote_size: 100,
    });
    emitModelFiles([
      makeModelFile({
        name: "Top", is_dir: true, state: ModelFileState.DOWNLOADING,
        local_size: 100, remote_size: 200, children: [child],
      }),
    ]);
    const nested = latestFiles()[0].children[0];
    expect(nested.isLocallyDeletable).toBe(false);
    expect(nested.isRemotelyDeletable).toBe(false);
  });

  it("disables delete and cleanup for a folder with an independently active descendant", () => {
    const active = makeModelFile({
      name: "leaf.rar", full_path: "Top/leaf.rar", state: ModelFileState.DOWNLOADING,
      local_size: 50, remote_size: 100,
    });
    const stray = makeModelFile({ name: "stray.nfo", full_path: "Top/stray.nfo", local_size: 5, remote_size: null });
    emitModelFiles([
      makeModelFile({
        name: "Top", is_dir: true, state: ModelFileState.DEFAULT,
        local_size: 55, remote_size: 100, children: [active, stray],
      }),
    ]);
    const top = latestFiles()[0];
    expect(top.hasDownloadingDescendant).toBe(true);
    expect(top.isLocallyDeletable).toBe(false);
    expect(top.isRemotelyDeletable).toBe(false);
    expect(top.isCleanupLocalable).toBe(false);
  });

  // --- isValidatable and validateTooltip ---

  it("should set isValidatable when status allows and both sizes are non-null", () => {
    emitModelFiles([
      makeModelFile({
        name: "valid",
        local_size: 100,
        remote_size: 100,
        state: ModelFileState.DOWNLOADED,
      }),
    ]);
    expect(latestFiles()[0].isValidatable).toBe(true);
    expect(latestFiles()[0].validateTooltip).toBeNull();
  });

  it("should not set isValidatable when remote_size is null and show tooltip", () => {
    emitModelFiles([
      makeModelFile({
        name: "no-remote",
        local_size: 100,
        remote_size: null,
        state: ModelFileState.DOWNLOADED,
      }),
    ]);
    expect(latestFiles()[0].isValidatable).toBe(false);
    expect(latestFiles()[0].validateTooltip).toBe("Remote file not available for checksum comparison");
  });

  it("should not set isValidatable when local_size is null", () => {
    emitModelFiles([
      makeModelFile({
        name: "no-local",
        local_size: null,
        remote_size: 100,
        state: ModelFileState.DOWNLOADED,
      }),
    ]);
    expect(latestFiles()[0].isValidatable).toBe(false);
    expect(latestFiles()[0].validateTooltip).toBeNull();
  });

  it("should not set isValidatable for non-validatable status", () => {
    emitModelFiles([
      makeModelFile({
        name: "queued",
        local_size: 100,
        remote_size: 100,
        state: ModelFileState.QUEUED,
      }),
    ]);
    expect(latestFiles()[0].isValidatable).toBe(false);
    expect(latestFiles()[0].validateTooltip).toBeNull();
  });

  // --- Filter criteria ---

  it("should apply filter criteria to filteredFiles$", () => {
    emitModelFiles([
      makeModelFile({
        name: "alpha",
        remote_size: 100,
        state: ModelFileState.QUEUED,
      }),
      makeModelFile({
        name: "beta",
        remote_size: 200,
        state: ModelFileState.DOWNLOADED,
      }),
    ]);

    const criteria: ViewFileFilterCriteria = (vf: ViewFile) => vf.status === ViewFileStatus.QUEUED;
    service.setFilterCriteria(criteria);

    const filtered = latestFilteredFiles();
    expect(filtered.length).toBe(1);
    expect(filtered[0].name).toBe("alpha");
  });

  it("should show all files when filter criteria is null", () => {
    emitModelFiles([
      makeModelFile({ name: "a", remote_size: 100 }),
      makeModelFile({ name: "b", remote_size: 200 }),
    ]);

    service.setFilterCriteria(null);

    expect(latestFilteredFiles().length).toBe(2);
  });

  // --- Comparator / sorting ---

  it("should sort files when comparator is set", () => {
    emitModelFiles([
      makeModelFile({ name: "banana", remote_size: 100 }),
      makeModelFile({ name: "apple", remote_size: 200 }),
    ]);

    service.setComparator((a, b) => a.name.localeCompare(b.name));

    const files = latestFiles();
    expect(files[0].name).toBe("apple");
    expect(files[1].name).toBe("banana");
  });

  it("should sort nested children the same way as the top level when a comparator is set", () => {
    const child1 = makeModelFile({ name: "banana.txt", remote_size: 100 });
    const child2 = makeModelFile({ name: "apple.txt", remote_size: 100 });
    emitModelFiles([
      makeModelFile({ name: "dir", is_dir: true, remote_size: 100, children: [child1, child2] }),
    ]);

    service.setComparator((a, b) => a.name.localeCompare(b.name));

    const children = latestFiles()[0].children;
    expect(children.map((c) => c.name)).toEqual(["apple.txt", "banana.txt"]);
  });

  it("should sort children at every depth, not just direct children", () => {
    const grandchild1 = makeModelFile({ name: "zebra.txt", remote_size: 100 });
    const grandchild2 = makeModelFile({ name: "aardvark.txt", remote_size: 100 });
    const sub = makeModelFile({
      name: "Sub", is_dir: true, remote_size: 100, children: [grandchild1, grandchild2],
    });
    emitModelFiles([
      makeModelFile({ name: "dir", is_dir: true, remote_size: 100, children: [sub] }),
    ]);

    service.setComparator((a, b) => a.name.localeCompare(b.name));

    const grandchildren = latestFiles()[0].children[0].children;
    expect(grandchildren.map((c) => c.name)).toEqual(["aardvark.txt", "zebra.txt"]);
  });

  it("re-sorts a folder's freshly rebuilt children on an SSE update, not just on setComparator", () => {
    const child1 = makeModelFile({ name: "banana.txt", remote_size: 100, local_size: 0 });
    const child2 = makeModelFile({ name: "apple.txt", remote_size: 100, local_size: 0 });
    emitModelFiles([
      makeModelFile({ name: "dir", is_dir: true, remote_size: 100, children: [child1, child2] }),
    ]);
    service.setComparator((a, b) => a.name.localeCompare(b.name));
    expect(latestFiles()[0].children.map((c) => c.name)).toEqual(["apple.txt", "banana.txt"]);

    // Only child1's state changes (still constructed in the same raw
    // "banana, apple" backend order) - the parent "dir" gets fully rebuilt
    // by childrenEqual's diffing, so its children must be re-sorted again.
    const updatedChild1 = makeModelFile({
      name: "banana.txt", remote_size: 100, local_size: 100, state: ModelFileState.DOWNLOADED,
    });
    emitModelFiles([
      makeModelFile({ name: "dir", is_dir: true, remote_size: 100, children: [updatedChild1, child2] }),
    ]);

    expect(latestFiles()[0].children.map((c) => c.name)).toEqual(["apple.txt", "banana.txt"]);
  });

  it("sorts a newly added top-level folder's children immediately using the active comparator", () => {
    emitModelFiles([]);
    service.setComparator((a, b) => a.name.localeCompare(b.name));

    const child1 = makeModelFile({ name: "banana.txt", remote_size: 100 });
    const child2 = makeModelFile({ name: "apple.txt", remote_size: 100 });
    emitModelFiles([
      makeModelFile({ name: "dir", is_dir: true, remote_size: 100, children: [child1, child2] }),
    ]);

    expect(latestFiles()[0].children.map((c) => c.name)).toEqual(["apple.txt", "banana.txt"]);
  });

  it("preserves unchanged child object identity when re-sorting after setComparator", () => {
    const child1 = makeModelFile({ name: "apple.txt", remote_size: 100 });
    const child2 = makeModelFile({ name: "banana.txt", remote_size: 100 });
    emitModelFiles([
      makeModelFile({ name: "dir", is_dir: true, remote_size: 100, children: [child1, child2] }),
    ]);
    const beforeChild = latestFiles()[0].children.find((c) => c.name === "apple.txt")!;

    // Already in ascending-name order, so setting the same-order comparator
    // shouldn't reorder anything.
    service.setComparator((a, b) => a.name.localeCompare(b.name));

    const afterChild = latestFiles()[0].children.find((c) => c.name === "apple.txt")!;
    expect(afterChild).toBe(beforeChild);
  });

  // --- Selection ---

  it("should select a file via setSelected", () => {
    emitModelFiles([
      makeModelFile({ name: "file1", remote_size: 100 }),
      makeModelFile({ name: "file2", remote_size: 200 }),
    ]);

    const target = latestFiles().find((f) => f.name === "file1")!;
    service.setSelected(target);

    const files = latestFiles();
    const selected = files.find((f) => f.name === "file1")!;
    expect(selected.isSelected).toBe(true);
    expect(files.find((f) => f.name === "file2")!.isSelected).toBe(false);
  });

  it("should unselect all files via unsetSelected", () => {
    emitModelFiles([makeModelFile({ name: "file1", remote_size: 100 })]);

    const target = latestFiles()[0];
    service.setSelected(target);
    expect(latestFiles()[0].isSelected).toBe(true);

    service.unsetSelected();
    expect(latestFiles()[0].isSelected).toBe(false);
  });

  it("should deselect previous file when selecting a different one", () => {
    emitModelFiles([
      makeModelFile({ name: "file1", remote_size: 100 }),
      makeModelFile({ name: "file2", remote_size: 200 }),
    ]);

    service.setSelected(latestFiles().find((f) => f.name === "file1")!);
    service.setSelected(latestFiles().find((f) => f.name === "file2")!);

    const files = latestFiles();
    expect(files.find((f) => f.name === "file1")!.isSelected).toBe(false);
    expect(files.find((f) => f.name === "file2")!.isSelected).toBe(true);
  });

  // --- Selection: nested rows ---
  //
  // A nested ViewFile's key is never in `indices` (built only from the
  // top-level array), so selection has to walk the whole tree instead of
  // doing a flat top-level lookup - a nested row's action buttons only
  // render when `isSelected`, so without this, nested rows could never be
  // selected and their Queue/Stop/etc. buttons were permanently unreachable.

  it("should select a nested (depth > 0) file", () => {
    const leaf = makeModelFile({ name: "leaf.rar", full_path: "Top/leaf.rar", remote_size: 100 });
    emitModelFiles([
      makeModelFile({ name: "Top", is_dir: true, remote_size: 100, children: [leaf] }),
    ]);

    const nested = latestFiles()[0].children[0];
    service.setSelected(nested);

    const top = latestFiles()[0];
    expect(top.isSelected).toBe(false);
    expect(top.children[0].isSelected).toBe(true);
  });

  it("should deselect a top-level file when a nested one is selected", () => {
    const leaf = makeModelFile({ name: "leaf.rar", full_path: "Top/leaf.rar", remote_size: 100 });
    emitModelFiles([
      makeModelFile({ name: "Top", is_dir: true, remote_size: 100, children: [leaf] }),
      makeModelFile({ name: "other", remote_size: 100 }),
    ]);

    service.setSelected(latestFiles().find((f) => f.name === "other")!);
    expect(latestFiles().find((f) => f.name === "other")!.isSelected).toBe(true);

    const nested = latestFiles().find((f) => f.name === "Top")!.children[0];
    service.setSelected(nested);

    const files = latestFiles();
    expect(files.find((f) => f.name === "other")!.isSelected).toBe(false);
    expect(files.find((f) => f.name === "Top")!.children[0].isSelected).toBe(true);
  });

  it("should move selection between nested files in different top-level subtrees", () => {
    const leafA = makeModelFile({ name: "a.rar", full_path: "TopA/a.rar", remote_size: 100 });
    const leafB = makeModelFile({ name: "b.rar", full_path: "TopB/b.rar", remote_size: 100 });
    emitModelFiles([
      makeModelFile({ name: "TopA", is_dir: true, remote_size: 100, children: [leafA] }),
      makeModelFile({ name: "TopB", is_dir: true, remote_size: 100, children: [leafB] }),
    ]);

    service.setSelected(latestFiles().find((f) => f.name === "TopA")!.children[0]);
    service.setSelected(latestFiles().find((f) => f.name === "TopB")!.children[0]);

    const files = latestFiles();
    expect(files.find((f) => f.name === "TopA")!.children[0].isSelected).toBe(false);
    expect(files.find((f) => f.name === "TopB")!.children[0].isSelected).toBe(true);
  });

  it("should clear a nested selection via unsetSelected", () => {
    const leaf = makeModelFile({ name: "leaf.rar", full_path: "Top/leaf.rar", remote_size: 100 });
    emitModelFiles([
      makeModelFile({ name: "Top", is_dir: true, remote_size: 100, children: [leaf] }),
    ]);

    service.setSelected(latestFiles()[0].children[0]);
    expect(latestFiles()[0].children[0].isSelected).toBe(true);

    service.unsetSelected();
    expect(latestFiles()[0].children[0].isSelected).toBe(false);
  });

  it("should be a no-op when re-selecting an already-selected nested file", () => {
    const leaf = makeModelFile({ name: "leaf.rar", full_path: "Top/leaf.rar", remote_size: 100 });
    emitModelFiles([
      makeModelFile({ name: "Top", is_dir: true, remote_size: 100, children: [leaf] }),
    ]);

    service.setSelected(latestFiles()[0].children[0]);
    const selected = latestFiles()[0].children[0];
    service.setSelected(selected);

    expect(latestFiles()[0].children[0]).toBe(selected);
  });

  // --- Add / update / remove diffs ---

  it("should grow files$ when a new file is added to the model", () => {
    emitModelFiles([makeModelFile({ name: "existing", remote_size: 100 })]);
    expect(latestFiles().length).toBe(1);

    emitModelFiles([
      makeModelFile({ name: "existing", remote_size: 100 }),
      makeModelFile({ name: "newfile", remote_size: 200 }),
    ]);
    expect(latestFiles().length).toBe(2);
    expect(latestFiles().find((f) => f.name === "newfile")).toBeDefined();
  });

  it("should shrink files$ when a file is removed from the model", () => {
    emitModelFiles([
      makeModelFile({ name: "keep", remote_size: 100 }),
      makeModelFile({ name: "remove", remote_size: 200 }),
    ]);
    expect(latestFiles().length).toBe(2);

    emitModelFiles([makeModelFile({ name: "keep", remote_size: 100 })]);
    expect(latestFiles().length).toBe(1);
    expect(latestFiles()[0].name).toBe("keep");
  });

  it("should update a file in-place when model file changes", () => {
    emitModelFiles([
      makeModelFile({
        name: "file1",
        local_size: 0,
        remote_size: 200,
        state: ModelFileState.DEFAULT,
      }),
    ]);
    expect(latestFiles()[0].status).toBe(ViewFileStatus.DEFAULT);

    emitModelFiles([
      makeModelFile({
        name: "file1",
        local_size: 100,
        remote_size: 200,
        state: ModelFileState.DOWNLOADING,
      }),
    ]);
    expect(latestFiles()[0].status).toBe(ViewFileStatus.DOWNLOADING);
    expect(latestFiles()[0].percentDownloaded).toBe(50);
  });

  // --- Action delegation ---

  it("should delegate command() to ModelFileService", () => {
    const mf = makeModelFile({ name: "file1", remote_size: 100 });
    emitModelFiles([mf]);
    mockModelFileService.command.mockReturnValue(
      of({ success: true, data: null, errorMessage: null }),
    );

    const vf = latestFiles()[0];
    let result: WebReaction | undefined;
    service.command(FileAction.QUEUE, vf).subscribe((r) => (result = r));

    expect(mockModelFileService.command).toHaveBeenCalledWith(FileAction.QUEUE, mf);
    expect(result!.success).toBe(true);
  });

  it("should return error reaction when file not found for command()", () => {
    emitModelFiles([]);

    const fakeVf = {
      name: "nonexistent",
      pairId: null,
      fullPath: "nonexistent",
    } as ViewFile;
    let result: WebReaction | undefined;
    service.command(FileAction.QUEUE, fakeVf).subscribe((r) => (result = r));

    expect(result!.success).toBe(false);
  });

  // --- Composite key (pair_id:name) ---

  it("should distinguish two files with the same name but different pair_id values", () => {
    emitModelFiles([
      makeModelFile({ name: "movie.mkv", pair_id: "pair-a", remote_size: 100 }),
      makeModelFile({ name: "movie.mkv", pair_id: "pair-b", remote_size: 200 }),
    ]);

    const files = latestFiles();
    expect(files.length).toBe(2);
    expect(files.find((f) => f.pairId === "pair-a")).toBeDefined();
    expect(files.find((f) => f.pairId === "pair-b")).toBeDefined();
  });

  it("should select the correct file when same-name files have different pair_ids", () => {
    emitModelFiles([
      makeModelFile({ name: "movie.mkv", pair_id: "pair-a", remote_size: 100 }),
      makeModelFile({ name: "movie.mkv", pair_id: "pair-b", remote_size: 200 }),
    ]);

    const targetB = latestFiles().find((f) => f.pairId === "pair-b")!;
    service.setSelected(targetB);

    const files = latestFiles();
    expect(files.find((f) => f.pairId === "pair-a")!.isSelected).toBe(false);
    expect(files.find((f) => f.pairId === "pair-b")!.isSelected).toBe(true);
  });

  it("should check the correct file when same-name files have different pair_ids", () => {
    emitModelFiles([
      makeModelFile({ name: "movie.mkv", pair_id: "pair-a", remote_size: 100, state: ModelFileState.DOWNLOADED, local_size: 100 }),
      makeModelFile({ name: "movie.mkv", pair_id: "pair-b", remote_size: 200, state: ModelFileState.DOWNLOADED, local_size: 200 }),
    ]);

    const targetA = latestFiles().find((f) => f.pairId === "pair-a")!;
    service.toggleCheck(targetA);

    const files = latestFiles();
    expect(files.find((f) => f.pairId === "pair-a")!.isChecked).toBe(true);
    expect(files.find((f) => f.pairId === "pair-b")!.isChecked).toBe(false);
  });

  it("should delegate command() to the correct model file when same-name files have different pair_ids", () => {
    const mfA = makeModelFile({ name: "movie.mkv", pair_id: "pair-a", remote_size: 100 });
    const mfB = makeModelFile({ name: "movie.mkv", pair_id: "pair-b", remote_size: 200 });
    emitModelFiles([mfA, mfB]);
    mockModelFileService.command.mockReturnValue(
      of({ success: true, data: null, errorMessage: null }),
    );

    const vfB = latestFiles().find((f) => f.pairId === "pair-b")!;
    service.command(FileAction.QUEUE, vfB).subscribe();

    expect(mockModelFileService.command).toHaveBeenCalledWith(FileAction.QUEUE, mfB);
    expect(mockModelFileService.command).not.toHaveBeenCalledWith(FileAction.QUEUE, mfA);
  });

  it("should remove the correct file when same-name files have different pair_ids", () => {
    emitModelFiles([
      makeModelFile({ name: "movie.mkv", pair_id: "pair-a", remote_size: 100 }),
      makeModelFile({ name: "movie.mkv", pair_id: "pair-b", remote_size: 200 }),
    ]);
    expect(latestFiles().length).toBe(2);

    // Remove pair-a, keep pair-b
    emitModelFiles([
      makeModelFile({ name: "movie.mkv", pair_id: "pair-b", remote_size: 200 }),
    ]);

    const files = latestFiles();
    expect(files.length).toBe(1);
    expect(files[0].pairId).toBe("pair-b");
  });

  // --- Pair name resolution ---

  it("should set pairName to null when pair_id is null", () => {
    pairsSubject.next([{ id: "pair-a", name: "Seedbox", remote_path: "/r", local_path: "/l", enabled: true, auto_queue: false, arr_target_ids: [] }]);
    emitModelFiles([makeModelFile({ name: "file1", pair_id: null, remote_size: 100 })]);

    expect(latestFiles()[0].pairName).toBeNull();
  });

  it("should resolve pairName from PathPairsService when pair_id matches", () => {
    pairsSubject.next([
      { id: "pair-a", name: "Seedbox", remote_path: "/r", local_path: "/l", enabled: true, auto_queue: false, arr_target_ids: [] },
      { id: "pair-b", name: "Media", remote_path: "/r2", local_path: "/l2", enabled: true, auto_queue: false, arr_target_ids: [] },
    ]);
    emitModelFiles([
      makeModelFile({ name: "file1", pair_id: "pair-a", remote_size: 100 }),
      makeModelFile({ name: "file2", pair_id: "pair-b", remote_size: 200 }),
    ]);

    const files = latestFiles();
    expect(files.find((f) => f.pairId === "pair-a")!.pairName).toBe("Seedbox");
    expect(files.find((f) => f.pairId === "pair-b")!.pairName).toBe("Media");
  });

  it("should set pairName to null when pair_id does not match any known pair", () => {
    pairsSubject.next([{ id: "pair-a", name: "Seedbox", remote_path: "/r", local_path: "/l", enabled: true, auto_queue: false, arr_target_ids: [] }]);
    emitModelFiles([makeModelFile({ name: "file1", pair_id: "pair-unknown", remote_size: 100 })]);

    expect(latestFiles()[0].pairName).toBeNull();
  });

  it("should update pairName immediately when pairs$ emits after model files", () => {
    // Pairs not yet known
    pairsSubject.next([]);
    emitModelFiles([makeModelFile({ name: "file1", pair_id: "pair-a", remote_size: 100 })]);
    expect(latestFiles()[0].pairName).toBeNull();

    // Pairs arrive — view should rebuild automatically without new model file emission
    pairsSubject.next([{ id: "pair-a", name: "Seedbox", remote_path: "/r", local_path: "/l", enabled: true, auto_queue: false, arr_target_ids: [] }]);
    expect(latestFiles()[0].pairName).toBe("Seedbox");
  });

  it("should update pairName on nested rows when pairs$ emits after model files", () => {
    pairsSubject.next([]);
    const child = makeModelFile({ name: "child", pair_id: "pair-a", remote_size: 100 });
    emitModelFiles([makeModelFile({ name: "dir", is_dir: true, pair_id: "pair-a", remote_size: 100, children: [child] })]);
    expect(latestFiles()[0].children[0].pairName).toBeNull();

    pairsSubject.next([{ id: "pair-a", name: "Seedbox", remote_path: "/r", local_path: "/l", enabled: true, auto_queue: false, arr_target_ids: [] }]);
    expect(latestFiles()[0].children[0].pairName).toBe("Seedbox");
  });

  // --- Validation / isValidatable / validateTooltip ---

  it("should set isValidatable true when downloaded file has both local and remote sizes", () => {
    emitModelFiles([
      makeModelFile({ name: "file1", state: ModelFileState.DOWNLOADED, local_size: 100, remote_size: 100 }),
    ]);
    expect(latestFiles()[0].isValidatable).toBe(true);
    expect(latestFiles()[0].validateTooltip).toBeNull();
  });

  it("should set isValidatable false when remote_size is null", () => {
    emitModelFiles([
      makeModelFile({ name: "file1", state: ModelFileState.DOWNLOADED, local_size: 100, remote_size: null }),
    ]);
    expect(latestFiles()[0].isValidatable).toBe(false);
    expect(latestFiles()[0].validateTooltip).toBe("Remote file not available for checksum comparison");
  });

  it("should set isValidatable false when local_size is null", () => {
    emitModelFiles([
      makeModelFile({ name: "file1", state: ModelFileState.DOWNLOADED, local_size: null, remote_size: 100 }),
    ]);
    expect(latestFiles()[0].isValidatable).toBe(false);
    expect(latestFiles()[0].validateTooltip).toBeNull();
  });

  it("should set isValidatable false when both sizes are null", () => {
    emitModelFiles([
      makeModelFile({ name: "file1", state: ModelFileState.DOWNLOADED, local_size: null, remote_size: null }),
    ]);
    expect(latestFiles()[0].isValidatable).toBe(false);
    expect(latestFiles()[0].validateTooltip).toBe("Remote file not available for checksum comparison");
  });

  it("should not set isValidatable for non-validatable states even with sizes present", () => {
    emitModelFiles([
      makeModelFile({ name: "file1", state: ModelFileState.DEFAULT, local_size: 100, remote_size: 100 }),
    ]);
    expect(latestFiles()[0].isValidatable).toBe(false);
    expect(latestFiles()[0].validateTooltip).toBeNull();
  });

  it("should set isValidatable true for EXTRACTED state with sizes present", () => {
    emitModelFiles([
      makeModelFile({ name: "file1", state: ModelFileState.EXTRACTED, local_size: 100, remote_size: 100 }),
    ]);
    expect(latestFiles()[0].isValidatable).toBe(true);
  });

  it("should set isValidatable true for EXTRACT_FAILED state with sizes present", () => {
    emitModelFiles([
      makeModelFile({ name: "file1", state: ModelFileState.EXTRACT_FAILED, local_size: 100, remote_size: 100 }),
    ]);
    expect(latestFiles()[0].isValidatable).toBe(true);
  });

  it("should set isValidatable true for VALIDATED state with sizes present", () => {
    emitModelFiles([
      makeModelFile({ name: "file1", state: ModelFileState.VALIDATED, local_size: 100, remote_size: 100 }),
    ]);
    expect(latestFiles()[0].isValidatable).toBe(true);
  });

  it("should set isValidatable true for CORRUPT state allowing re-validation", () => {
    emitModelFiles([
      makeModelFile({ name: "file1", state: ModelFileState.CORRUPT, local_size: 100, remote_size: 100 }),
    ]);
    expect(latestFiles()[0].isValidatable).toBe(true);
  });

  it("should update the correct file when same-name files have different pair_ids", () => {
    emitModelFiles([
      makeModelFile({ name: "movie.mkv", pair_id: "pair-a", remote_size: 100, state: ModelFileState.DEFAULT, local_size: 0 }),
      makeModelFile({ name: "movie.mkv", pair_id: "pair-b", remote_size: 200, state: ModelFileState.DEFAULT, local_size: 0 }),
    ]);

    // Update only pair-a to DOWNLOADING
    emitModelFiles([
      makeModelFile({ name: "movie.mkv", pair_id: "pair-a", remote_size: 100, state: ModelFileState.DOWNLOADING, local_size: 50 }),
      makeModelFile({ name: "movie.mkv", pair_id: "pair-b", remote_size: 200, state: ModelFileState.DEFAULT, local_size: 0 }),
    ]);

    const files = latestFiles();
    expect(files.find((f) => f.pairId === "pair-a")!.status).toBe(ViewFileStatus.DOWNLOADING);
    expect(files.find((f) => f.pairId === "pair-b")!.status).toBe(ViewFileStatus.DEFAULT);
  });

  // --- Reference identity: unchanged rows keep === identity (issue #521 #4) ---

  it("should preserve object identity of unchanged rows when toggling one checkbox", () => {
    emitModelFiles([
      makeModelFile({ name: "a", remote_size: 100, local_size: 100, state: ModelFileState.DOWNLOADED }),
      makeModelFile({ name: "b", remote_size: 100, local_size: 100, state: ModelFileState.DOWNLOADED }),
      makeModelFile({ name: "c", remote_size: 100, local_size: 100, state: ModelFileState.DOWNLOADED }),
    ]);
    const before = latestFiles();

    service.toggleCheck(before.find((f) => f.name === "b")!);
    const after = latestFiles();

    // Only the toggled row's object reference changed; isChecked stays derived.
    expect(after.find((f) => f.name === "b")!.isChecked).toBe(true);
    expect(after.find((f) => f.name === "b")!).not.toBe(before.find((f) => f.name === "b")!);
    expect(after.find((f) => f.name === "a")!).toBe(before.find((f) => f.name === "a")!);
    expect(after.find((f) => f.name === "c")!).toBe(before.find((f) => f.name === "c")!);
  });

  // --- Nested checkbox reconciliation (isChecked/isIndeterminate at any depth) ---

  function findByName(files: readonly ViewFile[], name: string): ViewFile | undefined {
    for (const f of files) {
      if (f.name === name) return f;
      const found = findByName(f.children, name);
      if (found) return found;
    }
    return undefined;
  }

  it("toggling a nested child's checkbox sets only its own isChecked, not the parent's", () => {
    const child = makeModelFile({ name: "child", remote_size: 100 });
    emitModelFiles([makeModelFile({ name: "Top", is_dir: true, remote_size: 100, children: [child] })]);

    const childVf = findByName(latestFiles(), "child")!;
    service.toggleCheck(childVf);

    expect(findByName(latestFiles(), "child")!.isChecked).toBe(true);
    expect(findByName(latestFiles(), "Top")!.isChecked).toBe(false);
  });

  it("sets a folder's isIndeterminate when a nested child is checked but the folder itself isn't", () => {
    const child = makeModelFile({ name: "child", remote_size: 100 });
    emitModelFiles([makeModelFile({ name: "Top", is_dir: true, remote_size: 100, children: [child] })]);

    service.toggleCheck(findByName(latestFiles(), "child")!);

    expect(findByName(latestFiles(), "Top")!.isIndeterminate).toBe(true);
  });

  it("propagates isIndeterminate up through a deeply nested (grandchild) checked descendant", () => {
    const grandchild = makeModelFile({ name: "grandchild", remote_size: 100 });
    const child = makeModelFile({ name: "child", is_dir: true, remote_size: 100, children: [grandchild] });
    emitModelFiles([makeModelFile({ name: "Top", is_dir: true, remote_size: 100, children: [child] })]);

    service.toggleCheck(findByName(latestFiles(), "grandchild")!);

    expect(findByName(latestFiles(), "child")!.isIndeterminate).toBe(true);
    expect(findByName(latestFiles(), "Top")!.isIndeterminate).toBe(true);
  });

  it("does not set isIndeterminate when no descendant is checked", () => {
    const child = makeModelFile({ name: "child", remote_size: 100 });
    emitModelFiles([makeModelFile({ name: "Top", is_dir: true, remote_size: 100, children: [child] })]);

    expect(findByName(latestFiles(), "Top")!.isIndeterminate).toBe(false);
  });

  it("shows a folder as plainly checked (not indeterminate) when checked directly, even with a checked descendant", () => {
    const child = makeModelFile({ name: "child", remote_size: 100 });
    emitModelFiles([makeModelFile({ name: "Top", is_dir: true, remote_size: 100, children: [child] })]);

    service.toggleCheck(findByName(latestFiles(), "child")!);
    service.toggleCheck(findByName(latestFiles(), "Top")!);

    const top = findByName(latestFiles(), "Top")!;
    expect(top.isChecked).toBe(true);
    expect(top.isIndeterminate).toBe(false);
  });

  it("clears isIndeterminate once the checked descendant is unchecked", () => {
    const child = makeModelFile({ name: "child", remote_size: 100 });
    emitModelFiles([makeModelFile({ name: "Top", is_dir: true, remote_size: 100, children: [child] })]);

    const childVf = findByName(latestFiles(), "child")!;
    service.toggleCheck(childVf);
    expect(findByName(latestFiles(), "Top")!.isIndeterminate).toBe(true);

    service.toggleCheck(findByName(latestFiles(), "child")!);
    expect(findByName(latestFiles(), "Top")!.isIndeterminate).toBe(false);
  });

  it("re-derives isIndeterminate for a nested folder when only a deeper descendant's state changes via SSE", () => {
    const grandchild = makeModelFile({ name: "grandchild", remote_size: 100, local_size: 0 });
    const child = makeModelFile({ name: "child", is_dir: true, remote_size: 100, children: [grandchild] });
    emitModelFiles([makeModelFile({ name: "Top", is_dir: true, remote_size: 100, children: [child] })]);
    service.toggleCheck(findByName(latestFiles(), "grandchild")!);
    expect(findByName(latestFiles(), "child")!.isIndeterminate).toBe(true);

    // Re-emit with only the grandchild's local_size advancing - child/Top's own
    // ModelFile fields are unchanged, so childrenEqual must still trigger a
    // rebuild for isIndeterminate to survive on the new tree.
    const grandchild2 = makeModelFile({ name: "grandchild", remote_size: 100, local_size: 50 });
    const child2 = makeModelFile({ name: "child", is_dir: true, remote_size: 100, children: [grandchild2] });
    emitModelFiles([makeModelFile({ name: "Top", is_dir: true, remote_size: 100, children: [child2] })]);

    expect(findByName(latestFiles(), "grandchild")!.isChecked).toBe(true);
    expect(findByName(latestFiles(), "child")!.isIndeterminate).toBe(true);
    expect(findByName(latestFiles(), "Top")!.isIndeterminate).toBe(true);
  });

  it("checkAll() checks every top-level and nested descendant key", () => {
    const child = makeModelFile({ name: "child", remote_size: 100 });
    emitModelFiles([
      makeModelFile({ name: "Top", is_dir: true, remote_size: 100, children: [child] }),
      makeModelFile({ name: "Solo", remote_size: 100 }),
    ]);

    service.checkAll();

    expect(findByName(latestFiles(), "Top")!.isChecked).toBe(true);
    expect(findByName(latestFiles(), "child")!.isChecked).toBe(true);
    expect(findByName(latestFiles(), "Solo")!.isChecked).toBe(true);
  });

  function latestChecked(): Set<string> {
    let result = new Set<string>();
    service.checked$.subscribe((c) => (result = c));
    return result;
  }

  it("keeps a nested row selected when its subtree is rebuilt by an SSE update", () => {
    const leaf = (localSize: number) => makeModelFile({
      name: "leaf.rar", full_path: "Top/leaf.rar", remote_size: 100, local_size: localSize,
      state: ModelFileState.DOWNLOADING,
    });
    emitModelFiles([makeModelFile({ name: "Top", is_dir: true, remote_size: 100, children: [leaf(10)] })]);
    service.setSelected(latestFiles()[0].children[0]);

    // Only the nested child's progress changes.
    emitModelFiles([makeModelFile({ name: "Top", is_dir: true, remote_size: 100, children: [leaf(60)] })]);

    const nested = latestFiles()[0].children[0];
    expect(nested.localSize).toBe(60);
    expect(nested.isSelected).toBe(true);
    expect(latestFiles()[0].isSelected).toBe(false);
  });

  it("prunes the checked key of a nested row removed from a folder that stays", () => {
    const keep = makeModelFile({ name: "keep", full_path: "Top/keep", remote_size: 100 });
    const gone = makeModelFile({ name: "gone", full_path: "Top/gone", remote_size: 100 });
    emitModelFiles([makeModelFile({ name: "Top", is_dir: true, remote_size: 200, children: [keep, gone] })]);
    service.toggleCheck(findByName(latestFiles(), "gone")!);
    expect(latestChecked().has(fileKey(null, "Top/gone"))).toBe(true);

    emitModelFiles([makeModelFile({ name: "Top", is_dir: true, remote_size: 100, children: [keep] })]);

    expect(latestChecked().size).toBe(0);
  });

  it("prunes the checked keys of nested rows when their top-level folder is removed", () => {
    const child = makeModelFile({ name: "child", full_path: "Top/child", remote_size: 100 });
    emitModelFiles([
      makeModelFile({ name: "Top", is_dir: true, remote_size: 100, children: [child] }),
      makeModelFile({ name: "Solo", remote_size: 100 }),
    ]);
    service.toggleCheck(findByName(latestFiles(), "child")!);

    emitModelFiles([makeModelFile({ name: "Solo", remote_size: 100 })]);

    expect(latestChecked().size).toBe(0);
  });

  it("builds no nested rows while nested navigation is off, and drops checked nested keys when it is turned off", () => {
    const child = makeModelFile({ name: "child", full_path: "Top/child", remote_size: 100 });
    emitModelFiles([makeModelFile({ name: "Top", is_dir: true, remote_size: 100, children: [child] })]);
    service.toggleCheck(findByName(latestFiles(), "child")!);

    configSubject.next({ controller: { enable_nested_navigation: false } });

    expect(latestFiles()[0].children).toEqual([]);
    expect(latestChecked().size).toBe(0);
    service.checkAll();
    expect([...latestChecked()]).toEqual([fileKey(null, "Top")]);

    configSubject.next({ controller: { enable_nested_navigation: true } });
    expect(latestFiles()[0].children.map((c) => c.name)).toEqual(["child"]);
  });

  it("should preserve object identity of unchanged rows on a single-file SSE update", () => {
    emitModelFiles([
      makeModelFile({ name: "a", remote_size: 200, local_size: 50, state: ModelFileState.DOWNLOADING }),
      makeModelFile({ name: "b", remote_size: 200, local_size: 50, state: ModelFileState.DOWNLOADING }),
      makeModelFile({ name: "c", remote_size: 200, local_size: 50, state: ModelFileState.DOWNLOADING }),
    ]);
    const before = latestFiles();

    // Only "b" advances (eta/local_size change → an "updated" key).
    emitModelFiles([
      makeModelFile({ name: "a", remote_size: 200, local_size: 50, state: ModelFileState.DOWNLOADING }),
      makeModelFile({ name: "b", remote_size: 200, local_size: 120, state: ModelFileState.DOWNLOADING }),
      makeModelFile({ name: "c", remote_size: 200, local_size: 50, state: ModelFileState.DOWNLOADING }),
    ]);
    const after = latestFiles();

    expect(after.find((f) => f.name === "b")!.percentDownloaded).toBe(60);
    expect(after.find((f) => f.name === "b")!).not.toBe(before.find((f) => f.name === "b")!);
    expect(after.find((f) => f.name === "a")!).toBe(before.find((f) => f.name === "a")!);
    expect(after.find((f) => f.name === "c")!).toBe(before.find((f) => f.name === "c")!);
  });

  it("should preserve object identity of rows whose pairName is unchanged", () => {
    pairsSubject.next([
      { id: "pair-a", name: "Seedbox", remote_path: "/r", local_path: "/l", enabled: true, auto_queue: false, arr_target_ids: [] },
    ]);
    emitModelFiles([
      makeModelFile({ name: "x", pair_id: "pair-a", remote_size: 100 }),
      makeModelFile({ name: "y", pair_id: null, remote_size: 100 }),
    ]);
    const before = latestFiles();

    // Add a second pair; only pair-a-resolved rows are affected, pair-b not present.
    pairsSubject.next([
      { id: "pair-a", name: "Seedbox", remote_path: "/r", local_path: "/l", enabled: true, auto_queue: false, arr_target_ids: [] },
      { id: "pair-b", name: "Media", remote_path: "/r2", local_path: "/l2", enabled: true, auto_queue: false, arr_target_ids: [] },
    ]);
    const after = latestFiles();

    // Neither row's resolved pairName changed → both keep identity.
    expect(after.find((f) => f.name === "x")!.pairName).toBe("Seedbox");
    expect(after.find((f) => f.name === "x")!).toBe(before.find((f) => f.name === "x")!);
    expect(after.find((f) => f.name === "y")!).toBe(before.find((f) => f.name === "y")!);
  });

  it("should re-spread only the row whose pairName actually changed", () => {
    pairsSubject.next([]);
    emitModelFiles([
      makeModelFile({ name: "x", pair_id: "pair-a", remote_size: 100 }),
      makeModelFile({ name: "y", pair_id: null, remote_size: 100 }),
    ]);
    const before = latestFiles();
    expect(before.find((f) => f.name === "x")!.pairName).toBeNull();

    // pair-a name now resolvable → only "x" changes; "y" (null pair) keeps identity.
    pairsSubject.next([
      { id: "pair-a", name: "Seedbox", remote_path: "/r", local_path: "/l", enabled: true, auto_queue: false, arr_target_ids: [] },
    ]);
    const after = latestFiles();

    expect(after.find((f) => f.name === "x")!.pairName).toBe("Seedbox");
    expect(after.find((f) => f.name === "x")!).not.toBe(before.find((f) => f.name === "x")!);
    expect(after.find((f) => f.name === "y")!).toBe(before.find((f) => f.name === "y")!);
  });

  it("re-sorts when a pairName change affects the active pairName sort (#540)", () => {
    pairsSubject.next([
      { id: "pair-a", name: "Zeta", remote_path: "/r", local_path: "/l", enabled: true, auto_queue: false, arr_target_ids: [] },
      { id: "pair-b", name: "Alpha", remote_path: "/r", local_path: "/l", enabled: true, auto_queue: false, arr_target_ids: [] },
    ]);
    emitModelFiles([
      makeModelFile({ name: "x", pair_id: "pair-a", remote_size: 100 }),
      makeModelFile({ name: "y", pair_id: "pair-b", remote_size: 100 }),
    ]);
    // Sort ascending by pairName: Alpha(y) before Zeta(x).
    service.setComparator((a, b) => (a.pairName ?? "").localeCompare(b.pairName ?? ""));
    expect(latestFiles().map((f) => f.name)).toEqual(["y", "x"]);

    // Rename pair-a "Zeta" -> "Aaa": file x should now sort first.
    pairsSubject.next([
      { id: "pair-a", name: "Aaa", remote_path: "/r", local_path: "/l", enabled: true, auto_queue: false, arr_target_ids: [] },
      { id: "pair-b", name: "Alpha", remote_path: "/r", local_path: "/l", enabled: true, auto_queue: false, arr_target_ids: [] },
    ]);

    // The pairName update must reapply the comparator, not leave the order stale.
    expect(latestFiles().map((f) => f.name)).toEqual(["x", "y"]);
  });

  // --- Bulk remove single-pass (issue #521 #3) ---

  it("should correctly remove an interleaved set of files in a single pass", () => {
    emitModelFiles([
      makeModelFile({ name: "f0", remote_size: 100 }),
      makeModelFile({ name: "f1", remote_size: 100 }),
      makeModelFile({ name: "f2", remote_size: 100 }),
      makeModelFile({ name: "f3", remote_size: 100 }),
      makeModelFile({ name: "f4", remote_size: 100 }),
    ]);

    // Remove an interleaved pattern (f1, f3) — survivors keep relative order.
    emitModelFiles([
      makeModelFile({ name: "f0", remote_size: 100 }),
      makeModelFile({ name: "f2", remote_size: 100 }),
      makeModelFile({ name: "f4", remote_size: 100 }),
    ]);

    const files = latestFiles();
    expect(files.map((f) => f.name)).toEqual(["f0", "f2", "f4"]);
  });

  it("should drop checkedSet entries for removed files and re-emit checked$", () => {
    emitModelFiles([
      makeModelFile({ name: "keep", remote_size: 100, local_size: 100, state: ModelFileState.DOWNLOADED }),
      makeModelFile({ name: "gone", remote_size: 100, local_size: 100, state: ModelFileState.DOWNLOADED }),
    ]);
    service.toggleCheck(latestFiles().find((f) => f.name === "gone")!);

    let checked = new Set<string>();
    service.checked$.subscribe((s) => (checked = s));
    expect(checked.has(fileKey(null, "gone"))).toBe(true);

    emitModelFiles([
      makeModelFile({ name: "keep", remote_size: 100, local_size: 100, state: ModelFileState.DOWNLOADED }),
    ]);

    expect(latestFiles().map((f) => f.name)).toEqual(["keep"]);
    expect(checked.has(fileKey(null, "gone"))).toBe(false);
  });

  // --- Filter memoization (issue #521 #2) ---

  it("should reuse the filtered array reference when membership is unchanged", () => {
    emitModelFiles([
      makeModelFile({ name: "a", remote_size: 200, local_size: 50, state: ModelFileState.DOWNLOADING }),
      makeModelFile({ name: "b", remote_size: 200, local_size: 0, state: ModelFileState.DEFAULT }),
    ]);
    const criteria: ViewFileFilterCriteria = (vf) => vf.status === ViewFileStatus.DEFAULT;
    service.setFilterCriteria(criteria);

    let emissions = 0;
    let lastFiltered: ViewFile[] = [];
    service.filteredFiles$.subscribe((f) => {
      emissions += 1;
      lastFiltered = f;
    });
    const baselineEmissions = emissions;
    const filteredBefore = lastFiltered;
    expect(filteredBefore.map((f) => f.name)).toEqual(["b"]);

    // Update "a" (not in the filtered set) — "b" (the only filtered row) is left
    // identical, so filtered membership is unchanged and filteredFiles$ must NOT
    // re-emit; the array reference is reused.
    emitModelFiles([
      makeModelFile({ name: "a", remote_size: 200, local_size: 120, state: ModelFileState.DOWNLOADING }),
      makeModelFile({ name: "b", remote_size: 200, local_size: 0, state: ModelFileState.DEFAULT }),
    ]);

    expect(emissions).toBe(baselineEmissions);
    expect(lastFiltered).toBe(filteredBefore);
    expect(lastFiltered.map((f) => f.name)).toEqual(["b"]);
  });

  it("should re-emit the filtered list when membership changes", () => {
    const criteria: ViewFileFilterCriteria = (vf) => vf.status === ViewFileStatus.DOWNLOADING;
    service.setFilterCriteria(criteria);
    emitModelFiles([
      makeModelFile({ name: "a", remote_size: 200, local_size: 50, state: ModelFileState.DEFAULT }),
    ]);
    expect(latestFilteredFiles().length).toBe(0);

    // "a" enters the filtered set.
    emitModelFiles([
      makeModelFile({ name: "a", remote_size: 200, local_size: 50, state: ModelFileState.DOWNLOADING }),
    ]);
    expect(latestFilteredFiles().map((f) => f.name)).toEqual(["a"]);
  });

  // --- Nested navigation: createViewFile's recursive children mapping ---

  it("maps a top-level ModelFile's nested children recursively into ViewFile.children", () => {
    const leaf = makeModelFile({ name: "leaf.txt", full_path: "Top/Sub/leaf.txt" });
    const sub = makeModelFile({
      name: "Sub", full_path: "Top/Sub", is_dir: true, children: [leaf],
    });
    const top = makeModelFile({
      name: "Top", full_path: "Top", is_dir: true, children: [sub],
    });
    emitModelFiles([top]);

    const files = latestFiles();
    expect(files.length).toBe(1);
    expect(files[0].children.length).toBe(1);
    expect(files[0].children[0].name).toBe("Sub");
    expect(files[0].children[0].fullPath).toBe("Top/Sub");
    expect(files[0].children[0].children.length).toBe(1);
    expect(files[0].children[0].children[0].name).toBe("leaf.txt");
    expect(files[0].children[0].children[0].fullPath).toBe("Top/Sub/leaf.txt");
  });

  it("a top-level file with no children maps to an empty children array", () => {
    emitModelFiles([makeModelFile({ name: "flat.txt" })]);

    expect(latestFiles()[0].children).toEqual([]);
  });

  it("forces isExtractable/isValidatable false for nested children regardless of derived capabilities", () => {
    // A state/size combo that would normally derive isExtractable/isValidatable
    // true for a top-level file (Downloaded, local+remote sizes known).
    const leaf = makeModelFile({
      name: "leaf.rar",
      full_path: "Top/leaf.rar",
      state: ModelFileState.DOWNLOADED,
      local_size: 100,
      remote_size: 100,
    });
    const top = makeModelFile({
      name: "Top", full_path: "Top", is_dir: true, children: [leaf],
    });
    emitModelFiles([top]);

    const child = latestFiles()[0].children[0];
    expect(child.isExtractable).toBe(false);
    expect(child.isValidatable).toBe(false);
    expect(child.validateTooltip).toBeNull();
  });

  it("does not force isExtractable/isValidatable false for the top-level row itself", () => {
    const top = makeModelFile({
      name: "Top.rar",
      state: ModelFileState.DOWNLOADED,
      local_size: 100,
      remote_size: 100,
    });
    emitModelFiles([top]);

    // Top-level capability derivation is untouched by the nested-only override.
    expect(latestFiles()[0].isExtractable).toBe(true);
  });
});

// --- SSE fan-out coalescing (issue #521 #1) ---
// Uses a non-zero coalesce window so multiple model emissions within one window
// collapse into a single view rebuild + emission, instead of the synchronous
// pass-through used by the rest of the suite (coalesceMs = 0). auditTime uses the
// default asyncScheduler (setTimeout), which vitest fake timers drive — the same
// pattern as option.component.spec.ts.
describe("ViewFileService coalescing", () => {
  const COALESCE_MS = 100;
  let service: ViewFileService;
  let modelFilesSubject: BehaviorSubject<Map<string, ModelFile>>;

  beforeEach(() => {
    vi.useFakeTimers();
    modelFilesSubject = new BehaviorSubject<Map<string, ModelFile>>(new Map());
    const pairsSubject = new BehaviorSubject<PathPair[]>([]);
    TestBed.configureTestingModule({
      providers: [
        ViewFileService,
        { provide: VIEW_FILE_COALESCE_MS, useValue: COALESCE_MS },
        { provide: ModelFileService, useValue: { files$: modelFilesSubject.asObservable() } },
        { provide: PathPairsService, useValue: { pairs$: pairsSubject.asObservable() } },
        { provide: ConfigService, useValue: { config$: of(null) } },
        {
          provide: LoggerService,
          useValue: { debug: vi.fn(), error: vi.fn(), info: vi.fn(), warn: vi.fn() },
        },
      ],
    });
    service = TestBed.inject(ViewFileService);
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  function emit(files: ModelFile[]): void {
    const map = new Map<string, ModelFile>();
    for (const f of files) {
      map.set(fileKey(f.pair_id, f.name), f);
    }
    modelFilesSubject.next(map);
  }

  it("should collapse a burst of model emissions into one view emission per window", () => {
    let emissions = 0;
    let lastFiles: ViewFile[] = [];
    service.files$.subscribe((f) => {
      emissions += 1;
      lastFiles = f;
    });
    const baseline = emissions; // initial BehaviorSubject([]) emission

    // Three rapid per-file ticks within one coalescing window (the realistic
    // SSE fan-out: one event per changed file every controller cycle).
    emit([makeModelFile({ name: "a", remote_size: 200, local_size: 10, state: ModelFileState.DOWNLOADING })]);
    emit([makeModelFile({ name: "a", remote_size: 200, local_size: 20, state: ModelFileState.DOWNLOADING })]);
    emit([makeModelFile({ name: "a", remote_size: 200, local_size: 30, state: ModelFileState.DOWNLOADING })]);

    // Nothing rebuilt yet — the window has not elapsed.
    expect(emissions).toBe(baseline);

    vi.advanceTimersByTime(COALESCE_MS);

    // Exactly one rebuild for the whole burst, reflecting the LAST state.
    expect(emissions).toBe(baseline + 1);
    expect(lastFiles.length).toBe(1);
    expect(lastFiles[0].percentDownloaded).toBe(15);
  });

  it("should reflect the final coalesced state across add/update/remove in a window", () => {
    let lastFiles: ViewFile[] = [];
    service.files$.subscribe((f) => (lastFiles = f));

    emit([
      makeModelFile({ name: "a", remote_size: 100 }),
      makeModelFile({ name: "b", remote_size: 100 }),
    ]);
    emit([
      makeModelFile({ name: "a", remote_size: 100 }),
      makeModelFile({ name: "c", remote_size: 100 }),
    ]); // b removed, c added vs prev — but only final state matters

    vi.advanceTimersByTime(COALESCE_MS);

    expect(lastFiles.map((f) => f.name).sort()).toEqual(["a", "c"]);
  });
});
