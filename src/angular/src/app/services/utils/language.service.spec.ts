import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { TestBed } from '@angular/core/testing';
import { TranslocoService } from '@jsverse/transloco';
import { Subject, of, throwError } from 'rxjs';

import { LanguageService, START_TIMEOUT_MS } from './language.service';
import { LoggerService } from './logger.service';
import { StorageKeys } from '../../common/storage-keys';

describe('LanguageService', () => {
  let service: LanguageService;
  let transloco: TranslocoService;
  let logger: { error: ReturnType<typeof vi.fn> };

  beforeEach(() => {
    localStorage.clear();
    logger = { error: vi.fn() };
    TestBed.configureTestingModule({ providers: [{ provide: LoggerService, useValue: logger }] });
    service = TestBed.inject(LanguageService);
    transloco = TestBed.inject(TranslocoService);
  });

  afterEach(() => {
    vi.restoreAllMocks();
    localStorage.clear();
    document.documentElement.lang = 'en';
  });

  it('defaults to English', async () => {
    await service.init();
    expect(service.language()).toBe('en');
    expect(transloco.translate('nav.settings')).toBe('Settings');
  });

  it('restores the saved language', async () => {
    localStorage.setItem(StorageKeys.LANGUAGE, 'fr');
    await service.init();
    expect(service.language()).toBe('fr');
    expect(transloco.translate('nav.settings')).toBe('Réglages');
    expect(document.documentElement.lang).toBe('fr');
  });

  it('ignores an unknown saved language', async () => {
    localStorage.setItem(StorageKeys.LANGUAGE, 'xx');
    await service.init();
    expect(service.language()).toBe('en');
  });

  it('switches language and saves the choice', async () => {
    await service.init();
    await service.use('fr');
    expect(service.language()).toBe('fr');
    expect(localStorage.getItem(StorageKeys.LANGUAGE)).toBe('fr');
  });

  it('falls back to English for a key missing from the active language', async () => {
    await service.init();
    await service.use('fr');
    transloco.setTranslation({ nav: { settings: '' } }, 'fr', { merge: false });
    expect(transloco.translate('nav.logs')).toBe('Logs');
  });

  it('ignores a slow load that was superseded by a newer choice', async () => {
    await service.init();
    const french = new Subject<object>();
    vi.spyOn(transloco, 'load').mockImplementation((lang) => (lang === 'fr' ? french : of({})));

    const slow = service.use('fr');
    await service.use('en');
    french.next({});
    await slow;

    expect(service.language()).toBe('en');
    expect(transloco.getActiveLang()).toBe('en');
    expect(localStorage.getItem(StorageKeys.LANGUAGE)).toBe('en');
  });

  it('starts in English when the saved language stalls, then switches when it arrives', async () => {
    vi.useFakeTimers();
    try {
      localStorage.setItem(StorageKeys.LANGUAGE, 'fr');
      const french = new Subject<object>();
      vi.spyOn(transloco, 'load').mockImplementation((lang) => (lang === 'fr' ? french : of({})));

      const started = service.init();
      await vi.advanceTimersByTimeAsync(START_TIMEOUT_MS);
      await started;
      expect(service.language()).toBe('en');

      french.next({});
      await vi.waitFor(() => expect(service.language()).toBe('fr'));
    } finally {
      vi.useRealTimers();
    }
  });

  it('keeps the current language when the translation cannot be loaded', async () => {
    await service.init();
    vi.spyOn(transloco, 'load').mockReturnValue(throwError(() => new Error('chunk missing')));
    await service.use('fr');
    expect(service.language()).toBe('en');
    expect(localStorage.getItem(StorageKeys.LANGUAGE)).toBeNull();
    expect(logger.error).toHaveBeenCalled();
  });
});
