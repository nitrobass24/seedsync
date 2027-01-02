import { Injectable, inject } from '@angular/core';
import { HttpClient, HttpErrorResponse } from '@angular/common/http';
import { Observable, of } from 'rxjs';
import { map, catchError, shareReplay } from 'rxjs/operators';

import { LoggerService } from './logger.service';

export interface WebReaction {
  readonly success: boolean;
  readonly data: string | null;
  /** A translation key, or the server's own text, which is shown as is. */
  readonly errorMessage: string | null;
  readonly errorParams?: Record<string, unknown>;
}

/**
 * The web server's own error pages are titled "Error: <status>" and have the message in a <pre>.
 * Of any other HTML page, such as a proxy's, only the status is shown. The rest of it can quote the
 * request URL, as HttpErrorResponse.message does, and that can hold a password.
 */
function errorText({ error, status, statusText }: HttpErrorResponse): string | null {
  if (!/^\s*<(!doctype|html)/i.test(error ?? '')) return error;
  const page = new DOMParser().parseFromString(error, 'text/html');
  const message = page.title.startsWith('Error: ') && page.querySelector('pre')?.textContent?.trim();
  return message || `${status} ${statusText}`;
}

@Injectable({ providedIn: 'root' })
export class RestService {
  private readonly logger = inject(LoggerService);
  private readonly http = inject(HttpClient);

  sendRequest(url: string): Observable<WebReaction> {
    return this.http.get(url, { responseType: 'text' }).pipe(
      map((data) => {
        this.logger.debug('%s http response: %s', url, data);
        return { success: true, data, errorMessage: null } as WebReaction;
      }),
      catchError((err: HttpErrorResponse) => {
        this.logger.debug('%s error: %O', url, err);
        const errorMessage =
          err.error instanceof Event ? err.error.type : errorText(err);
        return of({ success: false, data: null, errorMessage } as WebReaction);
      }),
      shareReplay(1),
    );
  }
}
