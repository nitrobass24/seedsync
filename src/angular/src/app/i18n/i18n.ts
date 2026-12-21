import { registerLocaleData } from '@angular/common';
import { EnvironmentProviders, Injectable } from '@angular/core';
import {
  DefaultTranspiler,
  Translation,
  TranslocoLoader,
  TranspileParams,
  provideTransloco,
  provideTranslocoTranspiler,
} from '@jsverse/transloco';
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
// keys. Every other language is a lazy chunk, downloaded only when selected,
// together with the Angular locale data that the date pipe needs.
const LAZY_TRANSLATIONS: Record<Exclude<Language, 'en'>, () => Promise<Translation>> = {
  fr: async () => {
    const [translation, locale] = await Promise.all([import('./fr.json'), import('@angular/common/locales/fr')]);
    registerLocaleData(locale.default);
    return translation.default;
  },
};

@Injectable({ providedIn: 'root' })
export class BundledTranslationLoader implements TranslocoLoader {
  getTranslation(lang: string): Observable<Translation> {
    const load = LAZY_TRANSLATIONS[lang as Exclude<Language, 'en'>];
    return load ? from(load()) : of(en);
  }
}

const PLACEHOLDER = /{{\s*([^{}]*?)\s*}}/g;

/**
 * Fills each placeholder once. Transloco's default transpiler scans its own output
 * again, so a `{{x}}` inside a parameter (a pattern, a file name, server text)
 * would be replaced too, or loop forever when it names itself.
 */
@Injectable()
export class SinglePassTranspiler extends DefaultTranspiler {
  override transpile(args: TranspileParams): unknown {
    const { value, params = {}, translation } = args;
    if (typeof value !== 'string') {
      return super.transpile(args);
    }
    return value.replace(PLACEHOLDER, (_match, name: string) => {
      const param: unknown = (params as Record<string, unknown>)[name];
      if (param !== undefined && param !== null) {
        return String(param);
      }
      // A reference to another translation, as the default transpiler allows.
      const other: unknown = translation[name];
      return typeof other === 'string' ? String(this.transpile({ ...args, value: other })) : '';
    });
  }
}

export function provideI18n(): EnvironmentProviders[] {
  return [
    ...provideTransloco({
      config: {
        availableLangs: LANGUAGES.map((language) => language.id),
        defaultLang: DEFAULT_LANGUAGE,
        fallbackLang: DEFAULT_LANGUAGE,
        // Not logged: notifications may carry the server's own text, which is not a key.
        missingHandler: { useFallbackTranslation: true, logMissingKey: false },
        reRenderOnLangChange: true,
      },
      loader: BundledTranslationLoader,
    }),
    provideTranslocoTranspiler(SinglePassTranspiler),
  ];
}
