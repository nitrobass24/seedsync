import { describe, it, expect, beforeEach } from 'vitest';
import { ComponentFixture, TestBed } from '@angular/core/testing';
import { BehaviorSubject, of } from 'rxjs';

import { AutoQueuePageComponent } from './autoqueue-page.component';
import { AutoQueueService } from '../../services/autoqueue/autoqueue.service';
import { ConfigService } from '../../services/settings/config.service';
import { PathPairsService } from '../../services/settings/path-pairs.service';
import { ConnectedService } from '../../services/utils/connected.service';
import { NotificationService } from '../../services/utils/notification.service';

const pair = (enabled: boolean, auto_queue: boolean) => ({ enabled, auto_queue });

describe('AutoQueuePageComponent (#938)', () => {
  let fixture: ComponentFixture<AutoQueuePageComponent>;
  const pairs$ = new BehaviorSubject<ReturnType<typeof pair>[]>([]);
  const config$ = new BehaviorSubject<unknown>(null);
  const connected$ = new BehaviorSubject(true);

  beforeEach(() => {
    pairs$.next([]);
    config$.next(null);
    connected$.next(true);
    TestBed.configureTestingModule({
      providers: [
        { provide: AutoQueueService, useValue: { patterns$: of([{ pattern: 'movies*' }]) } },
        { provide: ConfigService, useValue: { config$ } },
        { provide: PathPairsService, useValue: { pairs$ } },
        { provide: ConnectedService, useValue: { connected$ } },
        { provide: NotificationService, useValue: {} },
      ],
    });
    fixture = TestBed.createComponent(AutoQueuePageComponent);
    fixture.detectChanges();
  });

  // Emits after the first render, as the HTTP responses do.
  async function show(globalEnabled: boolean, patternsOnly: boolean, pairs: ReturnType<typeof pair>[]) {
    config$.next({ autoqueue: { enabled: globalEnabled, patterns_only: patternsOnly } });
    pairs$.next(pairs);
    await fixture.whenStable();
  }

  const el = () => fixture.nativeElement as HTMLElement;
  const text = () => el().querySelector('#description')?.textContent ?? '';
  const inputDisabled = () => el().querySelector<HTMLInputElement>('input[type=search]')!.disabled;
  const removeDisabled = () =>
    el().querySelector<HTMLButtonElement>('button[aria-label="Remove pattern movies*"]')!.disabled;

  const ON = 'automatically queued';
  const OFF = 'Auto-Queue is disabled.';
  const SETTINGS_HINT = 'Enable AutoQueue in Settings';
  const PAIRS_HINT = 'Turn on Auto Queue for a pair';

  it.each([
    { name: 'no pairs, global on', global: true, pairs: [], on: true },
    { name: 'no pairs, global off', global: false, pairs: [], on: false, hint: SETTINGS_HINT },
    { name: 'global off, one enabled pair on', global: false, pairs: [pair(true, false), pair(true, true)], on: true },
    { name: 'global on, all enabled pairs off', global: true, pairs: [pair(true, false)], on: false, hint: PAIRS_HINT },
    {
      name: 'a disabled pair does not turn an enabled pair on',
      global: true,
      pairs: [pair(true, false), pair(false, true)],
      on: false,
      hint: PAIRS_HINT,
    },
    {
      name: 'only a disabled pair, global off',
      global: false,
      pairs: [pair(false, true)],
      on: false,
      hint: SETTINGS_HINT,
    },
    { name: 'only a disabled pair, global on', global: true, pairs: [pair(false, false)], on: true },
  ])('$name', async ({ global, pairs, on, hint }) => {
    await show(global, true, pairs);

    expect(text()).toContain(on ? ON : OFF);
    expect(text()).not.toContain(on ? OFF : ON);
    for (const h of [SETTINGS_HINT, PAIRS_HINT]) {
      expect(text().includes(h)).toBe(h === hint);
    }
  });

  // Patterns also select files for auto extract and delete remote, which run with AutoQueue off.
  it.each([
    { name: 'pairs off', global: true, pairs: [pair(true, false)] },
    { name: 'no pairs, global off', global: false, pairs: [] },
  ])('patterns stay editable while AutoQueue is off: $name', async ({ global, pairs }) => {
    await show(global, true, pairs);

    expect(text()).toContain(OFF);
    expect(inputDisabled()).toBe(false);
    expect(removeDisabled()).toBe(false);
  });

  it('locks patterns when they are not in use', async () => {
    await show(true, false, []);

    expect(inputDisabled()).toBe(true);
    expect(removeDisabled()).toBe(true);
  });

  it('shows no description until the config has loaded', async () => {
    config$.next(null);
    pairs$.next([pair(true, true)]);
    await fixture.whenStable();

    expect(text()).toBe('');
    expect(inputDisabled()).toBe(true);

    await show(false, true, [pair(true, true)]);

    expect(text()).toContain(ON);
    expect(inputDisabled()).toBe(false);
  });

  it('hides the description and locks patterns on disconnect', async () => {
    await show(true, true, [pair(true, true)]);
    expect(inputDisabled()).toBe(false);

    // PathPairsService clears its list before this page hears about the disconnect.
    pairs$.next([]);
    connected$.next(false);
    await fixture.whenStable();

    expect(text()).toBe('');
    expect(inputDisabled()).toBe(true);
    expect(removeDisabled()).toBe(true);
  });
});
