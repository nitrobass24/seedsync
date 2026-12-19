import { Injectable } from '@angular/core';
import { TranslocoMissingHandler, provideTranslocoMissingHandler } from '@jsverse/transloco';

import { provideI18n } from './app/i18n/i18n';

/** Fails a spec that renders a key missing from en.json, e.g. a typo such as 'optoins.all'. */
@Injectable()
class FailOnMissingKey implements TranslocoMissingHandler {
  handle(key: string): string {
    // Literal text, such as a server message in a notification, is shown as is.
    if (/^[a-z]\w*(\.\w+)+$/.test(key)) {
      throw new Error(`Missing translation key: ${key}`);
    }
    return key;
  }
}

// Applied to every spec so templates render the English strings, as the app does by default.
export default [provideI18n(), provideTranslocoMissingHandler(FailOnMissingKey)];
