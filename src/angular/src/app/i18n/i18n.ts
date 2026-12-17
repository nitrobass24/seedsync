import { EnvironmentProviders, Injectable } from '@angular/core';
import { Translation, TranslocoLoader, provideTransloco } from '@jsverse/transloco';
import { Observable, from, of } from 'rxjs';

import en from './en.json';

export const DEFAULT_LANGUAGE = 'en';

/** Selectable UI languages. Labels are written in their own language on purpose. */
export const LANGUAGES = [
  { id: 'en', label: 'English' },
  { id: 'fr', label: 'Français' },
] as const;

export type Language = (typeof LANGUAGES)[number]['id'];

export function isLanguage(value: string | null): value is Language {
  return LANGUAGES.some((language) => language.id === value);
}

// English ships in the main bundle because it is also the fallback for missing
// keys. Every other language is a lazy chunk, downloaded only when selected.
const LAZY_TRANSLATIONS: Record<Exclude<Language, 'en'>, () => Promise<Translation>> = {
  fr: () => import('./fr.json').then((module) => module.default),
};

@Injectable({ providedIn: 'root' })
export class BundledTranslationLoader implements TranslocoLoader {
  getTranslation(lang: string): Observable<Translation> {
    const load = LAZY_TRANSLATIONS[lang as Exclude<Language, 'en'>];
    return load ? from(load()) : of(en);
  }
}

export function provideI18n(): EnvironmentProviders[] {
  return provideTransloco({
    config: {
      availableLangs: LANGUAGES.map((language) => language.id),
      defaultLang: DEFAULT_LANGUAGE,
      fallbackLang: DEFAULT_LANGUAGE,
      // Not logged: notifications may carry literal server text, and i18n.spec.ts catches missing keys.
      missingHandler: { useFallbackTranslation: true, logMissingKey: false },
      reRenderOnLangChange: true,
    },
    loader: BundledTranslationLoader,
  });
}
