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

@Injectable({ providedIn: 'root' })
export class RestService {
  private readonly logger = inject(LoggerService);
  private readonly http = inject(HttpClient);

  /** GET, or POST with a JSON body when one is given. */
  sendRequest(url: string, body?: unknown): Observable<WebReaction> {
    const request = body === undefined
      ? this.http.get(url, { responseType: 'text' })
      : this.http.post(url, body, { responseType: 'text' });
    return request.pipe(
      map((data) => {
        this.logger.debug('%s http response: %s', url, data);
        return { success: true, data, errorMessage: null } as WebReaction;
      }),
      catchError((err: HttpErrorResponse) => {
        this.logger.debug('%s error: %O', url, err);
        const errorMessage =
          err.error instanceof Event ? err.error.type : err.error;
        return of({ success: false, data: null, errorMessage } as WebReaction);
      }),
      shareReplay(1),
    );
  }
}
