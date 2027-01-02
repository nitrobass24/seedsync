import { ChangeDetectionStrategy, ChangeDetectorRef, Component, DestroyRef, OnInit, inject } from '@angular/core';
import { takeUntilDestroyed } from '@angular/core/rxjs-interop';
import { FormsModule } from '@angular/forms';
import { AsyncPipe } from '@angular/common';
import { TranslocoPipe } from '@jsverse/transloco';
import { combineLatest } from 'rxjs';

import { AutoQueueService } from '../../services/autoqueue/autoqueue.service';
import { AutoQueuePattern } from '../../models/autoqueue-pattern';
import { NotificationService } from '../../services/utils/notification.service';
import { ConnectedService } from '../../services/utils/connected.service';
import { ConfigService } from '../../services/settings/config.service';
import { PathPairsService } from '../../services/settings/path-pairs.service';
import { createNotification, escapeHtml, NotificationLevel } from '../../models/notification';
import { ClickStopPropagationDirective } from '../../common/click-stop-propagation.directive';

@Component({
  selector: 'app-autoqueue-page',
  standalone: true,
  imports: [FormsModule, AsyncPipe, ClickStopPropagationDirective, TranslocoPipe],
  templateUrl: './autoqueue-page.component.html',
  styleUrls: ['./autoqueue-page.component.scss'],
  changeDetection: ChangeDetectionStrategy.OnPush,
})
export class AutoQueuePageComponent implements OnInit {
  private readonly changeDetector = inject(ChangeDetectorRef);
  private readonly autoqueueService = inject(AutoQueueService);
  private readonly notifService = inject(NotificationService);
  private readonly configService = inject(ConfigService);
  private readonly pathPairsService = inject(PathPairsService);
  private readonly connectedService = inject(ConnectedService);
  private readonly destroyRef = inject(DestroyRef);

  readonly patterns$ = this.autoqueueService.patterns$;

  newPattern = '';
  connected = false;
  configLoaded = false;
  enabled = false;
  overriddenByPairs = false;
  patternsOnly = false;
  private lastSubmitted = '';

  ngOnInit(): void {
    this.connectedService.connected$.subscribe({
      next: (connected: boolean) => {
        this.connected = connected;
        if (!this.connected) {
          this.newPattern = '';
        }
        this.changeDetector.markForCheck();
      },
    });

    combineLatest([this.configService.config$, this.pathPairsService.pairs$]).pipe(
      takeUntilDestroyed(this.destroyRef),
    ).subscribe({
      next: ([config, pairs]) => {
        // Same rule as the backend (auto_queue.py): enabled pairs override the global setting.
        const enabledPairs = pairs.filter((p) => p.enabled);
        this.overriddenByPairs = enabledPairs.length > 0;
        this.configLoaded = config != null;
        if (config != null) {
          this.enabled = this.overriddenByPairs
            ? enabledPairs.some((p) => p.auto_queue)
            : !!config.autoqueue.enabled;
          this.patternsOnly = !!config.autoqueue.patterns_only;
        } else {
          this.enabled = false;
          this.patternsOnly = false;
        }
        this.changeDetector.detectChanges();
      },
    });
  }

  onAddPattern(): void {
    // Clear on submit, not on the response, so text typed while the request is in flight is kept.
    const pattern = this.newPattern;
    this.lastSubmitted = pattern;
    this.newPattern = '';
    this.autoqueueService.add(pattern).subscribe({
      next: (reaction) => {
        if (!reaction.success) {
          // An older failed add must not take the input from a newer one.
          if (pattern === this.lastSubmitted) {
            this.newPattern ||= pattern;
          }
          this.changeDetector.markForCheck();
          const notif = createNotification(
            NotificationLevel.DANGER,
            escapeHtml(reaction.errorMessage ?? 'action.failed'),
            true,
            reaction.errorParams,
          );
          this.notifService.show(notif);
        }
      },
    });
  }

  onRemovePattern(pattern: AutoQueuePattern): void {
    this.autoqueueService.remove(pattern.pattern).subscribe({
      next: (reaction) => {
        if (!reaction.success) {
          const notif = createNotification(
            NotificationLevel.DANGER,
            escapeHtml(reaction.errorMessage ?? 'action.failed'),
            true,
            reaction.errorParams,
          );
          this.notifService.show(notif);
        }
      },
    });
  }
}
