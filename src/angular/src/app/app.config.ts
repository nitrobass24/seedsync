import { ApplicationConfig, inject, provideAppInitializer, provideBrowserGlobalErrorListeners, provideZonelessChangeDetection } from '@angular/core';
import { provideRouter, RouteReuseStrategy } from '@angular/router';
import { provideHttpClient, withInterceptors, withXhr } from '@angular/common/http';

import { apiKeyInterceptor } from './services/utils/api-key.interceptor';

import { ROUTES } from './routes';
import { provideI18n } from './i18n/i18n';
import { CachedReuseStrategy } from './common/cached-reuse-strategy';
import { StreamDispatchService } from './services/base/stream-dispatch.service';
import { ConnectedService } from './services/utils/connected.service';
import { ServerStatusService } from './services/server/server-status.service';
import { ModelFileService } from './services/files/model-file.service';
import { LogService } from './services/logs/log.service';
import { ViewFileFilterService } from './services/files/view-file-filter.service';
import { ViewFileSortService } from './services/files/view-file-sort.service';
import { VIEW_FILE_COALESCE_MS } from './services/files/view-file.service';
import { ThemeService } from './services/utils/theme.service';
import { LanguageService } from './services/utils/language.service';
import { ConfigService } from './services/settings/config.service';
import { AutoQueueService } from './services/autoqueue/autoqueue.service';

function initializeStreaming(): () => void {
  // Eagerly inject all SSE handler services so they register with StreamDispatchService.
  // Services register in their constructors, so just injecting them is enough.
  inject(ConnectedService);
  inject(ServerStatusService);
  inject(ModelFileService);
  inject(LogService);

  // Eagerly inject services that subscribe to connected$ so they load data immediately
  inject(ConfigService);
  inject(AutoQueueService);

  // Eagerly inject filter/sort services so they subscribe to options changes
  inject(ViewFileFilterService);
  inject(ViewFileSortService);

  // Eagerly inject theme service so it applies the saved theme on startup
  inject(ThemeService);

  const streamDispatch = inject(StreamDispatchService);
  return () => streamDispatch.start();
}

export const appConfig: ApplicationConfig = {
  providers: [
    // Make the implicit zoneless contract explicit (zone.js is not installed).
    // No behavioral change; guards against a transitive dep reintroducing zone.js.
    provideZonelessChangeDetection(),
    provideBrowserGlobalErrorListeners(),
    provideRouter(ROUTES),
    provideHttpClient(withXhr(), withInterceptors([apiKeyInterceptor])),
    provideI18n(),
    provideAppInitializer(() => inject(LanguageService).init()),
    { provide: RouteReuseStrategy, useClass: CachedReuseStrategy },
    // Coalesce the per-file SSE fan-out into one view rebuild per ~100ms window
    // (issue #521). The backend controller loop ticks every ~0.5s, so this batches
    // a burst of per-file model events without any user-perceivable delay.
    { provide: VIEW_FILE_COALESCE_MS, useValue: 100 },
    // initializeStreaming() runs the eager injections and returns a thunk; invoke
    // the returned thunk to actually start StreamDispatchService (SSE streaming).
    provideAppInitializer(() => initializeStreaming()()),
  ]
};
