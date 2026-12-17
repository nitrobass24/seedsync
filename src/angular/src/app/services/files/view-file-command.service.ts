import { Injectable, inject } from '@angular/core';
import { TranslocoService } from '@jsverse/transloco';
import { Observable, of, from } from 'rxjs';
import { mergeMap, toArray, tap, catchError } from 'rxjs/operators';

import { LoggerService } from '../utils/logger.service';
import { ModelFileService } from './model-file.service';
import { WebReaction } from '../utils/rest.service';
import { ModelFile } from '../../models/model-file';
import { ViewFile } from '../../models/view-file';
import { FileAction, FILE_ACTIONS } from '../../models/file-action';
import { viewFileKey } from './file-key';
import { ViewFileSelectionService } from './view-file-selection.service';

/** Resolves a view-file key back to its backing {@link ModelFile}, or undefined. */
export type ModelFileResolver = (key: string) => ModelFile | undefined;

// The checked rows the action applies to, at any depth - so a bulk action
// reaches a checked nested row even when its parent folder is collapsed. A
// row under a checked folder the action also applies to is skipped: the
// folder's command already covers it, and a second command for it would only
// fail (already deleted, or blocked by the folder's own job).
function collectBulkTargets(
  files: readonly ViewFile[],
  isTarget: (f: ViewFile) => boolean,
  result: ViewFile[] = [],
): ViewFile[] {
  for (const file of files) {
    if (isTarget(file)) {
      result.push(file);
    } else {
      collectBulkTargets(file.children, isTarget, result);
    }
  }
  return result;
}

/**
 * Owns command dispatch (single + bulk) for view files.
 *
 * The command slice straddles two owners: it needs the diffing-owned snapshot
 * of model files (to resolve a {@link ViewFile} back to its {@link ModelFile})
 * AND the selection-owned checked state (for the bulk checked+capability
 * filter). Rather than duplicating either, this service is *input-driven*:
 *  - single dispatch takes a {@link ModelFileResolver} threaded in by the caller
 *    (so resolution semantics stay identical to the caller's authoritative
 *    snapshot — e.g. ViewFileService's `prevModelFiles`), and
 *  - bulk dispatch takes the current display-order view files threaded in by the
 *    caller, then filters them against {@link ViewFileSelectionService}'s checked
 *    set plus a per-action capability predicate.
 *
 * ViewFileService delegates its command/bulk methods here so consumers keep a
 * single facade while command logic lives in one focused place (issue #541).
 */
@Injectable({ providedIn: 'root' })
export class ViewFileCommandService {
  private readonly transloco = inject(TranslocoService);
  private readonly logger = inject(LoggerService);
  private readonly modelFileService = inject(ModelFileService);
  private readonly selection = inject(ViewFileSelectionService);

  command(action: FileAction, file: ViewFile, resolve: ModelFileResolver): Observable<WebReaction> {
    this.logger.debug(FILE_ACTIONS[action].logNoun + ' view file: ' + file.name);
    return this.createAction(file, resolve, (f) => this.modelFileService.command(action, f));
  }

  cleanupLocal(file: ViewFile, resolve: ModelFileResolver): Observable<WebReaction> {
    this.logger.debug('Clean up local-only contents of view file: ' + file.name);
    return this.createAction(file, resolve, (f) => this.modelFileService.cleanupLocal(f));
  }

  bulk(action: FileAction, files: readonly ViewFile[], resolve: ModelFileResolver): Observable<WebReaction[]> {
    const spec = FILE_ACTIONS[action];
    const checked = collectBulkTargets(files, (f) => this.selection.isChecked(viewFileKey(f)) && spec.isAllowed(f));
    if (checked.length === 0) {
      return of([]);
    }
    return from(checked).pipe(
      mergeMap((f) => this.command(action, f, resolve), spec.bulkConcurrency),
      toArray(),
    );
  }

  private createAction(
    file: ViewFile,
    resolve: ModelFileResolver,
    action: (file: ModelFile) => Observable<WebReaction>,
  ): Observable<WebReaction> {
    const key = viewFileKey(file);
    const modelFile = resolve(key);
    if (modelFile === undefined) {
      this.logger.error('File not found: ' + key);
      return of<WebReaction>({ success: false, data: null, errorMessage: this.transloco.translate('action.fileNotFound', { name: file.name }) });
    }
    // Return the inner observable's pipeline directly (no manual subscribe) so
    // the caller's subscription drives the request and unsubscribing cancels the
    // in-flight HTTP call. Errors are recovered in-pipeline into a failure
    // WebReaction so the returned observable never errors.
    return action(modelFile).pipe(
      tap((reaction) => this.logger.debug('Received model reaction: %O', reaction)),
      catchError((err) => {
        this.logger.error('Action failed for file: ' + key, err);
        return of<WebReaction>({ success: false, data: null, errorMessage: String(err?.message ?? err) });
      }),
    );
  }
}
