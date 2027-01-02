import {
  AfterViewInit,
  ChangeDetectionStrategy,
  Component,
  DestroyRef,
  ElementRef,
  NgZone,
  OnDestroy,
  ViewChild,
  inject,
  signal,
  viewChildren,
} from '@angular/core';
import { takeUntilDestroyed, toObservable } from '@angular/core/rxjs-interop';
import { AsyncPipe, NgTemplateOutlet } from '@angular/common';
import { Observable, combineLatest, map } from 'rxjs';
import { CdkVirtualScrollViewport, CdkFixedSizeVirtualScroll, CdkVirtualForOf } from '@angular/cdk/scrolling';
import { TranslocoPipe } from '@jsverse/transloco';

import { ViewFileService } from '../../services/files/view-file.service';
import { WebReaction } from '../../services/utils/rest.service';
import { ViewFile } from '../../models/view-file';
import { ViewFileOptions } from '../../models/view-file-options';
import { ViewFileOptionsService } from '../../services/files/view-file-options.service';
import { ServerStatusService } from '../../services/server/server-status.service';
import { CommandFailure } from '../../models/server-status';
import { LoggerService } from '../../services/utils/logger.service';
import { NotificationService } from '../../services/utils/notification.service';
import { NotificationLevel, createNotification, escapeHtml } from '../../models/notification';
import { fileKey, viewFileKey } from '../../services/files/file-key';
import { flattenVisibleRows, FlatViewFileRow } from '../../services/files/view-file-tree-flatten';
import { FileAction } from '../../models/file-action';
import { FileComponent, FileActionEvent, FileCleanupEvent } from './file.component';
import { BulkActionBarComponent } from './bulk-action-bar.component';

const MOBILE_FILE_LIST_QUERY = '(max-width: 600px)';

@Component({
  selector: 'app-file-list',
  standalone: true,
  imports: [AsyncPipe, NgTemplateOutlet, FileComponent, BulkActionBarComponent, CdkVirtualScrollViewport, CdkFixedSizeVirtualScroll, CdkVirtualForOf, TranslocoPipe],
  templateUrl: './file-list.component.html',
  styleUrls: ['./file-list.component.scss'],
  changeDetection: ChangeDetectionStrategy.OnPush
})
export class FileListComponent implements AfterViewInit, OnDestroy {
  @ViewChild(CdkVirtualScrollViewport) viewport?: CdkVirtualScrollViewport;
  private readonly rows = viewChildren(FileComponent);

  private readonly logger = inject(LoggerService);
  private readonly viewFileService = inject(ViewFileService);
  private readonly viewFileOptionsService = inject(ViewFileOptionsService);
  private readonly notifService = inject(NotificationService);
  private readonly destroyRef = inject(DestroyRef);
  private readonly elRef = inject<ElementRef<HTMLElement>>(ElementRef);
  private readonly zone = inject(NgZone);

  private resizeObserver: ResizeObserver | null = null;
  private pendingFrame: number | null = null;
  private mobileMediaQuery: MediaQueryList | null = null;

  readonly useNativeScrolling = signal(false);

  // Rows expanded via the chevron toggle. Keyed by viewFileKey (fullPath), so
  // it stays keyed correctly across an incremental model update that swaps
  // out a row's ViewFile object.
  private readonly expandedKeys = signal(new Set<string>());

  options: Observable<ViewFileOptions> = this.viewFileOptionsService.options$;
  checked$ = this.viewFileService.checked$;
  identify = FileListComponent.identify;

  // Flattened, expansion-aware display list. Each row carries its own depth
  // and expand state so <app-file> stays a plain row component - see
  // view-file-tree-flatten.ts for why this can't be recursive rendering.
  files: Observable<FlatViewFileRow[]> = combineLatest([
    this.viewFileService.filteredFiles$,
    toObservable(this.expandedKeys),
  ]).pipe(
    map(([files, expandedKeys]) => flattenVisibleRows(files, expandedKeys)),
  );

  // Latest flattened, on-screen row keys (top-level + expanded nested rows),
  // kept in sync so a shift-click range can span exactly what's visible,
  // including nested rows - shiftCheck needs this synchronously at click time.
  private latestVisibleKeys: string[] = [];

  constructor() {
    this.files.pipe(takeUntilDestroyed()).subscribe((rows) => {
      this.latestVisibleKeys = rows.map((row) => viewFileKey(row.file));
    });

    inject(ServerStatusService).commandFailed$.pipe(takeUntilDestroyed())
      .subscribe((failure) => this.onCommandFailed(failure));

    if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return;

    this.mobileMediaQuery = window.matchMedia(MOBILE_FILE_LIST_QUERY);
    this.useNativeScrolling.set(this.mobileMediaQuery.matches);
    this.mobileMediaQuery.addEventListener('change', this.onMobileMediaChange);
  }

  static identify(_index: number, row: FlatViewFileRow): string {
    return viewFileKey(row.file);
  }

  ngAfterViewInit(): void {
    this.installChromeHeightObserver();
  }

  ngOnDestroy(): void {
    this.mobileMediaQuery?.removeEventListener('change', this.onMobileMediaChange);
    this.mobileMediaQuery = null;
    this.resizeObserver?.disconnect();
    this.resizeObserver = null;
    if (this.pendingFrame !== null) {
      cancelAnimationFrame(this.pendingFrame);
      this.pendingFrame = null;
    }
    document.documentElement.style.removeProperty('--file-list-chrome-height');
  }

  // The virtual-scroll viewport's height must equal
  //   100dvh − (sticky top header + file-options bar + column header + bulk-action-bar)
  // Hardcoding those heights breaks whenever a breakpoint shifts, a notification
  // banner appears, or the browser's own chrome changes between iOS Safari/Chrome
  // and Android Chrome/Firefox. Instead, measure the viewport's page-Y position
  // (everything stacked above it flows into that offset) and expose it to CSS.
  private installChromeHeightObserver(): void {
    if (typeof ResizeObserver === 'undefined') return;

    this.zone.runOutsideAngular(() => {
      const update = (): void => {
        this.pendingFrame = null;
        const viewportEl = this.elRef.nativeElement.querySelector<HTMLElement>('.file-viewport');
        if (!viewportEl) return;
        const top = viewportEl.getBoundingClientRect().top + window.scrollY;
        const chrome = Math.max(0, Math.ceil(top));
        document.documentElement.style.setProperty(
          '--file-list-chrome-height', `${chrome}px`,
        );
        this.viewport?.checkViewportSize();
      };

      const schedule = (): void => {
        if (this.pendingFrame !== null) return;
        this.pendingFrame = requestAnimationFrame(update);
      };

      this.resizeObserver = new ResizeObserver(schedule);

      // Observe the elements whose size contributes to the chrome above the
      // list. The #file-list host covers the column header and bulk-action-bar
      // because they live inside it above .file-viewport.
      const targets: (Element | null)[] = [
        document.querySelector('#top-header'),
        document.querySelector('#file-options'),
        this.elRef.nativeElement,
      ];
      for (const t of targets) {
        if (t) this.resizeObserver!.observe(t);
      }

      schedule();
    });
  }

  private readonly onMobileMediaChange = (event: MediaQueryListEvent): void => {
    this.useNativeScrolling.set(event.matches);
  };

  onToggleExpand(file: ViewFile): void {
    const key = viewFileKey(file);
    const next = new Set(this.expandedKeys());
    if (next.has(key)) {
      next.delete(key);
    } else {
      next.add(key);
    }
    this.expandedKeys.set(next);
  }

  onSelect(file: ViewFile): void {
    if (file.isSelected) {
      this.viewFileService.unsetSelected();
    } else {
      this.viewFileService.setSelected(file);
    }
  }

  onAction(event: FileActionEvent): void {
    this.viewFileService.command(event.action, event.file).pipe(
      takeUntilDestroyed(this.destroyRef),
    ).subscribe({
      next: (data) => {
        this.handleActionResponse(data, event);
        // A check can end in the status it started from, with no row change to clear it
        if (data.success && event.action === FileAction.VALIDATE) {
          event.clearActiveAction();
        }
      },
      error: (err) => this.handleActionError(err, event),
    });
  }

  onCleanupLocal(event: FileCleanupEvent): void {
    this.viewFileService.cleanupLocal(event.file).pipe(
      takeUntilDestroyed(this.destroyRef),
    ).subscribe({
      next: (data) => this.handleActionResponse(data, event),
      error: (err) => this.handleActionError(err, event),
    });
  }

  // The request was answered when the delete or cleanup started. Look the row up now: it may
  // have been recycled for another file since, and the failure can arrive before the answer.
  // The virtual scroller keeps detached rows, so there can be more than one for the file.
  private onCommandFailed({ pair_id, name, error }: CommandFailure): void {
    const key = fileKey(pair_id, name);
    const rows = this.rows().filter((r) => viewFileKey(r.file()) === key);
    // Only the newest: a bulk delete can fail for every item. hide() ignores the params
    this.notifService.hide(createNotification(NotificationLevel.DANGER, 'action.lateFailure'));
    this.failAction(
      'action.lateFailure', { clearActiveAction: () => rows.forEach((r) => r.clearActiveAction()) }, { name, error },
    );
  }

  private handleActionResponse(reaction: WebReaction, event: Pick<FileActionEvent, 'clearActiveAction'>): void {
    if (reaction.success) {
      this.logger.info(reaction.data);
    } else {
      this.failAction(reaction.errorMessage ?? 'action.failed', event, reaction.errorParams);
    }
  }

  private handleActionError(err: unknown, event: Pick<FileActionEvent, 'clearActiveAction'>): void {
    this.failAction('action.failed', event);
    this.logger.error('Action failed:', err);
  }

  // A backend rejection leaves the file model unchanged, so the child's
  // ngOnChanges can't recover the row. Surface the error and clear the child's
  // activeAction so the buttons re-enable and the spinner stops without a reload.
  // `text` is a translation key or the server's own message.
  private failAction(
    text: string,
    event: Pick<FileActionEvent, 'clearActiveAction'>,
    params?: Record<string, unknown>,
  ): void {
    this.notifService.show(createNotification(NotificationLevel.DANGER, escapeHtml(text), true, params));
    event.clearActiveAction();
    this.logger.error(text);
  }

  onCheck(event: {file: ViewFile, shiftKey: boolean}): void {
    if (event.shiftKey) {
      this.viewFileService.shiftCheck(event.file, this.latestVisibleKeys);
    } else {
      this.viewFileService.toggleCheck(event.file);
    }
  }

  onCheckAll(): void {
    this.viewFileService.checkAll();
  }

  onUncheckAll(): void {
    this.viewFileService.uncheckAll();
  }

  onBulkAction(action: FileAction): void {
    this.handleBulkResponse(this.viewFileService.bulkCommand(action));
  }

  private handleBulkResponse(action$: Observable<WebReaction[]>): void {
    action$.pipe(
      takeUntilDestroyed(this.destroyRef),
    ).subscribe({
      next: (reactions) => {
        let failures = 0;
        reactions.forEach(r => {
          if (r.success) {
            if (r.data) this.logger.info(r.data);
          } else {
            failures++;
            this.logger.error('Bulk item failed:', r.errorMessage || r.data);
          }
        });
        if (failures > 0) {
          this.logger.warn(`Bulk action: ${failures} of ${reactions.length} items failed`);
          this.notifService.show(createNotification(
            NotificationLevel.DANGER,
            'action.bulkFailed',
            true,
            { failures, total: reactions.length },
          ));
        }
      },
      error: (err) => this.logger.error('Bulk action failed:', err),
    });
  }
}
