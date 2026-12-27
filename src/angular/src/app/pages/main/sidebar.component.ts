import { ChangeDetectionStrategy, Component, DestroyRef, OnInit, inject, signal } from '@angular/core';
import { takeUntilDestroyed } from '@angular/core/rxjs-interop';
import { RouterLink, RouterLinkActive } from '@angular/router';
import { TranslocoPipe } from '@jsverse/transloco';

import { LANGUAGES, isLanguage } from '../../i18n/i18n';
import { ROUTE_INFOS } from '../../routes';
import { ServerCommandService } from '../../services/server/server-command.service';
import { LoggerService } from '../../services/utils/logger.service';
import { ConnectedService } from '../../services/utils/connected.service';
import { LanguageService } from '../../services/utils/language.service';
import { ThemeService, Theme } from '../../services/utils/theme.service';

@Component({
  selector: 'app-sidebar',
  standalone: true,
  imports: [RouterLink, RouterLinkActive, TranslocoPipe],
  templateUrl: './sidebar.component.html',
  styleUrls: ['./sidebar.component.scss'],
  changeDetection: ChangeDetectionStrategy.OnPush,
})
export class SidebarComponent implements OnInit {
  routeInfos = ROUTE_INFOS;
  readonly languages = LANGUAGES;

  public readonly commandsEnabled = signal(false);
  public readonly theme = signal<Theme>('light');

  private readonly _logger = inject(LoggerService);
  private readonly _connectedService = inject(ConnectedService);
  private readonly _commandService = inject(ServerCommandService);
  private readonly _themeService = inject(ThemeService);
  private readonly _languageService = inject(LanguageService);
  private readonly _destroyRef = inject(DestroyRef);

  readonly language = this._languageService.language;

  ngOnInit() {
    this._connectedService.connected$.pipe(
      takeUntilDestroyed(this._destroyRef),
    ).subscribe({
      next: (connected: boolean) => {
        this.commandsEnabled.set(connected);
      }
    });

    this._themeService.theme$.pipe(
      takeUntilDestroyed(this._destroyRef),
    ).subscribe({
      next: (theme: Theme) => {
        this.theme.set(theme);
      }
    });
  }

  onCommandRestart() {
    this._commandService.restart().subscribe({
      next: reaction => {
        if (reaction.success) {
          this._logger.info(reaction.data);
        } else {
          this._logger.error(reaction.errorMessage);
        }
      }
    });
  }

  onToggleTheme() {
    this._themeService.toggle();
  }

  async onLanguageChange(event: Event) {
    const select = event.target as HTMLSelectElement;
    const language = select.value;
    if (isLanguage(language)) {
      await this._languageService.use(language);
      // On a failed load language() is unchanged, so the bindings would leave
      // the browser's own selection in place. A newer choice is left alone.
      if (select.value === language) {
        select.value = this.language();
      }
    }
  }
}
