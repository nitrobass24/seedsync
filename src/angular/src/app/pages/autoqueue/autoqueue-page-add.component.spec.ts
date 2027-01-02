import { beforeEach, describe, expect, it, vi } from 'vitest';
import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { ComponentFixture, TestBed } from '@angular/core/testing';
import { BehaviorSubject } from 'rxjs';

import { AutoQueuePageComponent } from './autoqueue-page.component';
import { ConfigService } from '../../services/settings/config.service';
import { ConnectedService } from '../../services/utils/connected.service';
import { NotificationService } from '../../services/utils/notification.service';

describe('AutoQueuePageComponent adding a pattern (#964)', () => {
  let fixture: ComponentFixture<AutoQueuePageComponent>;
  let http: HttpTestingController;
  const show = vi.fn();

  beforeEach(async () => {
    show.mockClear();
    TestBed.configureTestingModule({
      providers: [
        provideHttpClient(),
        provideHttpClientTesting(),
        { provide: ConnectedService, useValue: { connected$: new BehaviorSubject(true) } },
        {
          provide: ConfigService,
          useValue: { config$: new BehaviorSubject({ autoqueue: { enabled: true, patterns_only: true } }) },
        },
        { provide: NotificationService, useValue: { show } },
      ],
    });
    fixture = TestBed.createComponent(AutoQueuePageComponent);
    http = TestBed.inject(HttpTestingController);
    await fixture.whenStable();
    http.expectOne('/server/autoqueue/get').flush('[]');
    await fixture.whenStable();
  });

  const input = () => (fixture.nativeElement as HTMLElement).querySelector<HTMLInputElement>('input[type=search]')!;

  async function type(text: string) {
    input().value = text;
    input().dispatchEvent(new Event('input'));
    await fixture.whenStable();
  }

  async function submit(text: string) {
    await type(text);
    (fixture.nativeElement as HTMLElement).querySelector<HTMLButtonElement>('#add-pattern button')!.click();
  }

  const addRequest = (pattern: string) => http.expectOne(`/server/autoqueue/add/${pattern}`);

  it.each(['second', 'first'])('keeps "%s" typed while the add of "first" is in flight', async (typed) => {
    await submit('first');
    await type(typed);

    addRequest('first').flush('Added');
    await fixture.whenStable();

    expect(input().value).toBe(typed);
  });

  it.each([
    { name: 'puts the pattern back when the add fails', typed: '', expected: 'first' },
    { name: 'keeps newer text when the add fails', typed: 'second', expected: 'second' },
  ])('$name', async ({ typed, expected }) => {
    await submit('first');
    await fixture.whenStable();
    expect(input().value).toBe('');
    if (typed) {
      await type(typed);
    }

    addRequest('first').flush('Failed to persist auto-queue', { status: 500, statusText: 'Error' });
    await fixture.whenStable();

    expect(input().value).toBe(expected);
    expect(show).toHaveBeenCalledOnce();
  });

  it('puts back the latest pattern when two pending adds fail in order', async () => {
    await submit('first');
    await fixture.whenStable();
    await submit('second');
    await fixture.whenStable();

    for (const pattern of ['first', 'second']) {
      addRequest(pattern).flush('Failed to persist auto-queue', { status: 500, statusText: 'Error' });
      await fixture.whenStable();
    }

    expect(input().value).toBe('second');
  });

  it.each([
    {
      reply: '<!DOCTYPE HTML><html><head><title>Error: 500 Error</title></head><body><pre>bad &lt;img src=http://h/x&gt;&lt;b&gt;bold&lt;/b&gt;</pre></body></html>',
      expected: 'bad <img src=http://h/x><b>bold</b>',
    },
    { reply: 'Bad value a & b < c &amp; d', expected: 'Bad value a & b < c &amp; d' },
  ])('shows the error $expected as text when an add or a remove fails', async ({ reply, expected }) => {
    await submit('first');
    addRequest('first').flush('Added');
    await submit('second');
    addRequest('second').flush(reply, { status: 500, statusText: 'Error' });
    fixture.componentInstance.onRemovePattern({ pattern: 'first' });
    http.expectOne('/server/autoqueue/remove/first').flush(reply, { status: 500, statusText: 'Error' });

    expect(show).toHaveBeenCalledTimes(2);
    for (const [notification] of show.mock.calls) {
      const banner = document.createElement('span');
      banner.innerHTML = notification.text;
      expect(banner.textContent).toBe(expected);
    }
  });

  it('shows a generic error when a failed add or remove has no text', async () => {
    await submit('first');
    addRequest('first').flush('Added');
    await submit('second');
    addRequest('second').flush(null, { status: 500, statusText: 'Error' });
    fixture.componentInstance.onRemovePattern({ pattern: 'first' });
    http.expectOne('/server/autoqueue/remove/first').flush(null, { status: 500, statusText: 'Error' });

    expect(show.mock.calls.map(([notification]) => notification.text)).toEqual(['action.failed', 'action.failed']);
  });
});
