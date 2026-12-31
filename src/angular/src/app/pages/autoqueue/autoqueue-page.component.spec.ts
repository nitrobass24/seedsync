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

describe('AutoQueuePageComponent enabled state (#938)', () => {
  let fixture: ComponentFixture<AutoQueuePageComponent>;
  const pairs$ = new BehaviorSubject<ReturnType<typeof pair>[]>([]);
  const config$ = new BehaviorSubject<unknown>(null);

  beforeEach(() => {
    pairs$.next([]);
    config$.next(null);
    TestBed.configureTestingModule({
      providers: [
        { provide: AutoQueueService, useValue: { patterns$: of([]) } },
        { provide: ConfigService, useValue: { config$ } },
        { provide: PathPairsService, useValue: { pairs$ } },
        { provide: ConnectedService, useValue: { connected$: of(true) } },
        { provide: NotificationService, useValue: {} },
      ],
    });
    fixture = TestBed.createComponent(AutoQueuePageComponent);
    fixture.detectChanges();
  });

  // Emits after the first render, as the HTTP responses do.
  async function show(globalEnabled: boolean, pairs: ReturnType<typeof pair>[]) {
    config$.next({ autoqueue: { enabled: globalEnabled, patterns_only: true } });
    pairs$.next(pairs);
    await fixture.whenStable();
    const el = fixture.nativeElement as HTMLElement;
    return {
      text: el.querySelector('#description')!.textContent,
      inputDisabled: el.querySelector<HTMLInputElement>('input[type=search]')!.disabled,
    };
  }

  const ON = 'automatically queued';
  const OFF = 'Auto-Queue is disabled.';
  const SETTINGS_HINT = 'Enable AutoQueue in Settings';
  const PAIRS_HINT = 'Overridden by Path Pairs';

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
    const { text, inputDisabled } = await show(global, pairs);

    expect(text).toContain(on ? ON : OFF);
    expect(text).not.toContain(on ? OFF : ON);
    expect(inputDisabled).toBe(!on);
    for (const h of [SETTINGS_HINT, PAIRS_HINT]) {
      expect(text!.includes(h)).toBe(h === hint);
    }
  });
});
