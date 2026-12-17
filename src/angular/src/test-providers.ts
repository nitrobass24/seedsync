import { inject, provideAppInitializer } from '@angular/core';
import { TranslocoService } from '@jsverse/transloco';

import { DEFAULT_LANGUAGE, provideI18n } from './app/i18n/i18n';

// Applied to every spec so code and templates see the English strings, as the app does by default.
export default [
  provideI18n(),
  provideAppInitializer(() => {
    inject(TranslocoService).load(DEFAULT_LANGUAGE).subscribe();
  }),
];
