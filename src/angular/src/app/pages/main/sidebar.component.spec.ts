import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { ComponentFixture, TestBed } from '@angular/core/testing';
import { provideRouter } from '@angular/router';
import { TranslocoService } from '@jsverse/transloco';
import { of, throwError } from 'rxjs';

import { SidebarComponent } from './sidebar.component';
import { ServerCommandService } from '../../services/server/server-command.service';
import { ConnectedService } from '../../services/utils/connected.service';
import { LanguageService } from '../../services/utils/language.service';
import { ThemeService } from '../../services/utils/theme.service';

describe('SidebarComponent language selector', () => {
  let fixture: ComponentFixture<SidebarComponent>;
  let select: HTMLSelectElement;

  beforeEach(async () => {
    localStorage.clear();
    TestBed.configureTestingModule({
      imports: [SidebarComponent],
      providers: [
        provideRouter([]),
        { provide: ServerCommandService, useValue: { restart: vi.fn() } },
        { provide: ConnectedService, useValue: { connected$: of(true) } },
        { provide: ThemeService, useValue: { theme$: of('dark'), toggle: vi.fn() } },
      ],
    });
    await TestBed.inject(LanguageService).init();
    fixture = TestBed.createComponent(SidebarComponent);
    fixture.detectChanges();
    select = fixture.nativeElement.querySelector('select.language-select');
  });

  afterEach(() => {
    localStorage.clear();
    document.documentElement.lang = 'en';
  });

  it('lists the languages with English selected', () => {
    expect([...select.options].map((option) => option.text.trim())).toEqual(['English', 'Français']);
    expect(select.value).toBe('en');
    expect(fixture.nativeElement.textContent).toContain('Light Mode');
  });

  it('translates the menu when another language is chosen', async () => {
    select.value = 'fr';
    select.dispatchEvent(new Event('change'));
    await vi.waitFor(() => {
      fixture.detectChanges();
      expect(fixture.nativeElement.textContent).toContain('Mode clair');
    });
    expect(fixture.nativeElement.textContent).not.toContain('Restart');
  });

  it('goes back to the active language when the chosen one cannot be loaded', async () => {
    vi.spyOn(TestBed.inject(TranslocoService), 'load').mockReturnValue(throwError(() => new Error('chunk missing')));
    select.value = 'fr';
    select.dispatchEvent(new Event('change'));
    await vi.waitFor(() => expect(select.value).toBe('en'));
  });
});
