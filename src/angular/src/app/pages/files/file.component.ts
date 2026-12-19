import {
  Component, ChangeDetectionStrategy, ChangeDetectorRef, OnChanges, OnDestroy, SimpleChanges,
  ViewChild, ElementRef, input, output, inject
} from '@angular/core';
import { AsyncPipe, DatePipe } from '@angular/common';
import { TranslocoDirective, TranslocoPipe } from '@jsverse/transloco';

import { ViewFile, ViewFileStatus } from '../../models/view-file';
import { ViewFileOptions } from '../../models/view-file-options';
import { FileAction, FILE_ACTIONS } from '../../models/file-action';
import { FileSizePipe } from '../../common/file-size.pipe';
import { EtaPipe } from '../../common/eta.pipe';
import { ClickStopPropagationDirective } from '../../common/click-stop-propagation.directive';
import { DoubleClickConfirm } from '../../common/double-click-confirm';

type DeleteKind = 'local' | 'remote' | 'cleanup';
import { Observable } from 'rxjs';

// CLEANUP_LOCAL isn't part of the shared FileAction enum (it's not one of the
// backend's six per-file commands — see models/file-action.ts), so activeAction
// tracks it via this sentinel alongside the shared enum's values.
type ActiveAction = FileAction | 'cleanup';

// Payload emitted for each single-file action. Carries the action, the target
// file, plus a callback the parent invokes to clear this child's activeAction
// when the backend rejects the request — the file model never changes on
// failure, so ngOnChanges cannot recover the row on its own. The callback is
// necessary because <app-file> is rendered inside *cdkVirtualFor, which
// recycles instances and prevents the parent from keying a @ViewChildren to a
// file.
export interface FileActionEvent {
  action: FileAction;
  file: ViewFile;
  clearActiveAction: () => void;
}

// Cleanup Local has no backend FileAction of its own, so its event omits `action`.
export interface FileCleanupEvent {
  file: ViewFile;
  clearActiveAction: () => void;
}

@Component({
  selector: 'app-file',
  standalone: true,
  imports: [
    AsyncPipe,
    DatePipe,
    FileSizePipe,
    EtaPipe,
    TranslocoDirective,
    TranslocoPipe,
    ClickStopPropagationDirective,
  ],
  templateUrl: './file.component.html',
  styleUrls: ['./file.component.scss'],
  changeDetection: ChangeDetectionStrategy.OnPush
})
export class FileComponent implements OnChanges, OnDestroy {
  private readonly cdr = inject(ChangeDetectorRef);
  ViewFileStatus = ViewFileStatus;
  FileAction = FileAction;
  min = Math.min;

  @ViewChild('fileElement') fileElement!: ElementRef;

  file = input.required<ViewFile>();
  options = input.required<Observable<ViewFileOptions>>();
  /** Nesting depth in the flattened, expansion-aware display list (0 = top-level). */
  depth = input<number>(0);
  /** Whether this row has nested children to expand (only true when nested nav is enabled). */
  hasChildren = input<boolean>(false);
  isExpanded = input<boolean>(false);

  checkEvent = output<{file: ViewFile, shiftKey: boolean}>();
  toggleExpandEvent = output<ViewFile>();
  actionEvent = output<FileActionEvent>();
  cleanupLocalEvent = output<FileCleanupEvent>();

  activeAction: ActiveAction | null = null;

  // Inline double-click delete confirmation state
  private readonly deleteConfirm = new DoubleClickConfirm<DeleteKind>(() => this.cdr.markForCheck());

  get confirmingDelete(): DeleteKind | null {
    return this.deleteConfirm.confirming;
  }

  ngOnChanges(changes: SimpleChanges): void {
    const fileChange = changes['file'];
    if (fileChange) {
      const oldFile: ViewFile | undefined = fileChange.previousValue;
      const newFile: ViewFile | undefined = fileChange.currentValue;
      if (oldFile != null && newFile != null) {
        if (oldFile.pairId !== newFile.pairId || oldFile.fullPath !== newFile.fullPath) {
          this.activeAction = null;
          this.deleteConfirm.reset();
        } else if (oldFile.status !== newFile.status) {
          this.activeAction = null;
          this.deleteConfirm.reset();
        } else if (this.activeAction === FileAction.DELETE_REMOTE &&
                   oldFile.isRemotelyDeletable && !newFile.isRemotelyDeletable) {
          this.activeAction = null;
          this.deleteConfirm.reset();
        } else if (this.activeAction === FileAction.DELETE_LOCAL &&
                   oldFile.isLocallyDeletable && !newFile.isLocallyDeletable) {
          this.activeAction = null;
          this.deleteConfirm.reset();
        } else if (this.activeAction === FileAction.VALIDATE &&
                   oldFile.isValidatable && !newFile.isValidatable) {
          this.activeAction = null;
        } else if (this.activeAction === 'cleanup' &&
                   oldFile.isCleanupLocalable && !newFile.isCleanupLocalable) {
          this.activeAction = null;
          this.deleteConfirm.reset();
        } else if (this.activeAction === FileAction.STOP &&
                   oldFile.hasDownloadingDescendant && !newFile.hasDownloadingDescendant) {
          this.activeAction = null;
        }

        if (!oldFile.isSelected && newFile.isSelected && this.fileElement &&
            !FileComponent.isElementInViewport(this.fileElement.nativeElement)) {
          this.fileElement.nativeElement.scrollIntoView();
        }
      }
    }
  }

  ngOnDestroy(): void {
    this.deleteConfirm.clearTimer();
  }

  onCheck(event: Event, file: ViewFile): void {
    event.stopPropagation();
    const shiftKey = (event as MouseEvent | KeyboardEvent).shiftKey ?? false;
    this.checkEvent.emit({file, shiftKey});
  }

  onToggleExpand(event: Event, file: ViewFile): void {
    event.stopPropagation();
    this.toggleExpandEvent.emit(file);
  }

  canDo(action: FileAction): boolean {
    return this.activeAction == null && FILE_ACTIONS[action].isAllowed(this.file());
  }

  isCleanupLocalable(): boolean {
    return this.activeAction == null && this.file().isCleanupLocalable;
  }

  // Cleared by the parent when an action's backend request fails or errors.
  // Runs inside the parent's async subscribe callback, so OnPush needs an
  // explicit markForCheck to re-enable the buttons and stop the spinner.
  // <app-file> is recycled by *cdkVirtualFor, so a late failure callback may
  // target an instance now bound to a different file/action; only clear when
  // this instance still represents the same file and the same in-flight action.
  clearActiveAction(forFile?: ViewFile, forAction?: ActiveAction | null): void {
    if (forFile !== undefined) {
      const current = this.file();
      if (
        current.pairId !== forFile.pairId ||
        current.fullPath !== forFile.fullPath ||
        this.activeAction !== forAction
      ) {
        return;
      }
    }
    this.activeAction = null;
    this.cdr.markForCheck();
  }

  onAction(action: FileAction, file: ViewFile): void {
    if (action === FileAction.DELETE_LOCAL && !this.deleteConfirm.confirm('local')) {
      return;
    }
    if (action === FileAction.DELETE_REMOTE && !this.deleteConfirm.confirm('remote')) {
      return;
    }
    this.activeAction = action;
    this.actionEvent.emit({ action, file, clearActiveAction: () => this.clearActiveAction(file, action) });
  }

  onCleanupLocal(file: ViewFile): void {
    if (this.deleteConfirm.confirm('cleanup')) {
      this.activeAction = 'cleanup';
      this.cleanupLocalEvent.emit({ file, clearActiveAction: () => this.clearActiveAction(file, 'cleanup') });
    }
  }

  private static isElementInViewport(el: HTMLElement): boolean {
    const rect = el.getBoundingClientRect();
    return (
      rect.top >= 0 &&
      rect.left >= 0 &&
      rect.bottom <= (window.innerHeight || document.documentElement.clientHeight) &&
      rect.right <= (window.innerWidth || document.documentElement.clientWidth)
    );
  }
}
