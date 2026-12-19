import { Injectable, inject, signal } from '@angular/core';
import { TranslocoService } from '@jsverse/transloco';
import { firstValueFrom } from 'rxjs';

import { LoggerService } from './logger.service';
import { StorageKeys } from '../../common/storage-keys';
import { DEFAULT_LANGUAGE, Language, isLanguage } from '../../i18n/i18n';

export const START_TIMEOUT_MS = 3000;

@Injectable({ providedIn: 'root' })
export class LanguageService {
  private readonly logger = inject(LoggerService);
  private readonly transloco = inject(TranslocoService);

  private readonly _language = signal<Language>(DEFAULT_LANGUAGE);
  readonly language = this._language.asReadonly();

  /** Bumped per request, so a slow load can't override a newer choice. */
  private requestSeq = 0;

  /**
   * Activates the saved language. Awaited before first render to avoid a flash
   * of English, but for at most START_TIMEOUT_MS: a stalled load must not keep
   * the page blank. The UI then starts in English and switches when it arrives.
   */
  async init(): Promise<void> {
    let stored: string | null = null;
    try {
      stored = localStorage.getItem(StorageKeys.LANGUAGE);
    } catch {
      // localStorage may be unavailable (private browsing, test environments)
    }
    // Always load English: it is the fallback for keys a translation is missing.
    await firstValueFrom(this.transloco.load(DEFAULT_LANGUAGE));
    const activated = this.activate(isLanguage(stored) ? stored : DEFAULT_LANGUAGE);
    let timer: ReturnType<typeof setTimeout> | undefined;
    const timeout = new Promise<void>((resolve) => (timer = setTimeout(resolve, START_TIMEOUT_MS)));
    await Promise.race([activated, timeout]);
    clearTimeout(timer);
  }

  async use(language: Language): Promise<void> {
    if (!(await this.activate(language))) {
      return;
    }
    try {
      localStorage.setItem(StorageKeys.LANGUAGE, language);
    } catch {
      // localStorage may be unavailable
    }
  }

  /** @returns false when the load failed or a newer request took over. */
  private async activate(language: Language): Promise<boolean> {
    const seq = ++this.requestSeq;
    try {
      await firstValueFrom(this.transloco.load(language));
    } catch (err) {
      // e.g. the lazy chunk is gone after an upgrade: keep the current language.
      this.logger.error('Failed to load language %s: %O', language, err);
      return false;
    }
    if (seq !== this.requestSeq) {
      return false;
    }
    this.transloco.setActiveLang(language);
    this._language.set(language);
    document.documentElement.lang = language;
    return true;
  }
}
