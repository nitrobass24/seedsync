import { Injectable, inject } from '@angular/core';
import { HttpClient, HttpErrorResponse } from '@angular/common/http';
import { TranslocoService } from '@jsverse/transloco';
import { Observable, of } from 'rxjs';
import { catchError, map } from 'rxjs/operators';

import { TestResult, failureFromHttpError } from '../utils/test-result';

export type { TestResult };

export const NOTIFICATION_CHANNELS = ['discord', 'telegram'] as const;
export type NotificationChannel = (typeof NOTIFICATION_CHANNELS)[number];

const BASE_URL = '/server/notifications/test';

@Injectable({ providedIn: 'root' })
export class NotificationsService {
  private readonly http = inject(HttpClient);
  private readonly transloco = inject(TranslocoService);

  test(channel: NotificationChannel): Observable<TestResult> {
    return this.http.post(`${BASE_URL}/${channel}`, {}).pipe(
      map(() => ({ success: true, message: this.transloco.translate('settings.notificationSent') })),
      catchError((err: HttpErrorResponse) => of(failureFromHttpError(err, this.transloco.translate('settings.notificationFailed')))),
    );
  }
}
