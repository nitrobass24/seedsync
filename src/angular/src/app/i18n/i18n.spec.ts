import { describe, it, expect } from 'vitest';
import { firstValueFrom } from 'rxjs';
import { formatDate } from '@angular/common';
import { TestBed } from '@angular/core/testing';
import { Translation, TranslocoService } from '@jsverse/transloco';

import { BundledTranslationLoader, LANGUAGES, isLanguage } from './i18n';
import { Localization } from '../models/localization';
import { ViewFileStatus } from '../models/view-file';
import * as optionsList from '../pages/settings/options-list';
import { ROUTE_INFOS } from '../routes';

function flatten(node: Translation, prefix = ''): Record<string, string> {
  return Object.entries(node).reduce<Record<string, string>>((out, [key, value]) => {
    const path = prefix + key;
    return typeof value === 'string' ? { ...out, [path]: value } : { ...out, ...flatten(value, path + '.') };
  }, {});
}

const placeholders = (text: string) => (text.match(/{{\s*\w+\s*}}/g) ?? []).sort();

describe('translations', () => {
  const load = async (lang: string) =>
    flatten(await firstValueFrom(TestBed.inject(BundledTranslationLoader).getTranslation(lang)));

  for (const { id } of LANGUAGES) {
    it(`${id} has the same keys and placeholders as English, with no empty text`, async () => {
      const en = await load('en');
      const translated = await load(id);
      expect(Object.keys(translated).sort()).toEqual(Object.keys(en).sort());
      for (const key of Object.keys(en)) {
        expect(translated[key].trim(), key).not.toBe('');
        expect(placeholders(translated[key]), key).toEqual(placeholders(en[key]));
      }
    });
  }

  it('covers every key built at runtime', async () => {
    const en = await load('en');
    const statuses = Object.values(ViewFileStatus).filter((status) => status !== ViewFileStatus.DEFAULT);
    for (const key of [...statuses.map((status) => `status.${status}`), ...ROUTE_INFOS.map((r) => r.titleKey)]) {
      expect(en[key], key).toBeTruthy();
    }
  });

  it('covers every settings option and notification message', async () => {
    const en = await load('en');
    const contexts = Object.entries(optionsList)
      .filter(([name]) => name.startsWith('OPTIONS_CONTEXT_'))
      .map(([, context]) => context as optionsList.IOptionsContext);
    expect(contexts.length).toBeGreaterThan(0);
    const optionKeys = contexts.flatMap(({ header, options }) => [
      header,
      ...options.flatMap((option) => [option.label, option.description, option.overrideNote]),
    ]);
    const messageKeys = [...Object.values(Localization.Error), ...Object.values(Localization.Notification)].filter(
      (message) => typeof message === 'string',
    );
    for (const key of [...optionKeys, ...messageKeys]) {
      if (key) expect(en[key], key).toBeTruthy();
    }
  });

  it('makes specs fail on a key that is not in en.json', async () => {
    const transloco = TestBed.inject(TranslocoService);
    await firstValueFrom(transloco.load('en'));
    expect(() => transloco.translate('optoins.all')).toThrow('optoins.all');
    expect(transloco.translate('Some server message.')).toBe('Some server message.');
  });

  it('does not interpolate placeholders found inside a parameter value', async () => {
    const transloco = TestBed.inject(TranslocoService);
    await firstValueFrom(transloco.load('en'));
    expect(transloco.translate('autoqueue.patternExists', { pattern: '*{{pattern}}*' })).toBe(
      "Pattern '*{{pattern}}*' already exists.",
    );
    expect(transloco.translate('notification.remoteServerErrorDetails', { error: 'bad {{ name }} {{nav.dashboard}}' })).toBe(
      'Lost connection to remote server. Retrying automatically. <br />bad {{ name }} {{nav.dashboard}}',
    );
  });

  for (const { id } of LANGUAGES) {
    it(`${id} has a usable date format and six size units`, async () => {
      const translation = await load(id);
      expect(translation['format.sizeUnits'].split(',')).toHaveLength(6);
      expect(translation['format.sizeUnits'].split(',').every((unit) => unit.trim() !== '')).toBe(true);
      expect(formatDate(new Date(2026, 11, 17, 15, 4, 5), translation['format.dateTime'], 'en')).toMatch(/2026/);
    });
  }

  it('fails specs on a missing hyphenated key', async () => {
    const transloco = TestBed.inject(TranslocoService);
    await firstValueFrom(transloco.load('en'));
    expect(() => transloco.translate('section.advanced-lftpp')).toThrow('section.advanced-lftpp');
  });

  it('only accepts known languages', () => {
    expect(isLanguage('fr')).toBe(true);
    expect(isLanguage('xx')).toBe(false);
    expect(isLanguage(null)).toBe(false);
  });
});
