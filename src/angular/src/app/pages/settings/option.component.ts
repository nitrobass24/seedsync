import { Component, ChangeDetectionStrategy, OnInit, OnDestroy, input, output, computed } from '@angular/core';
import { FormsModule } from '@angular/forms';
import { TranslocoPipe } from '@jsverse/transloco';
import { Subject, Subscription, debounceTime, filter } from 'rxjs';
import { REDACTED_SENTINEL } from '../../models/config';

export enum OptionType {
  Text,
  Checkbox,
  Password,
  Select,
  Directory,
}

/** Value emitted by OptionComponent — matches the possible config value types. */
export type OptionValue = string | number | boolean | null;

/**
 * Debounce window applied to onChange before the change event is emitted.
 * Exported so tests can reference the same value without re-declaring it.
 */
export const DEBOUNCE_TIME_MS = 1000;

let nextDirectoryInputId = 0;

@Component({
  selector: 'app-option',
  standalone: true,
  imports: [FormsModule, TranslocoPipe],
  templateUrl: './option.component.html',
  styleUrls: ['./option.component.scss'],
  changeDetection: ChangeDetectionStrategy.OnPush,
})
export class OptionComponent implements OnInit, OnDestroy {
  /** Unique id linking the Directory case's label to its input via for/id,
   * since a label can't contain both the input and the Browse button. */
  readonly directoryInputId = `option-directory-${nextDirectoryInputId++}`;

  readonly type = input<OptionType>(OptionType.Text);
  readonly label = input<string>('');
  readonly value = input<OptionValue>(null);
  readonly description = input<string | null>(null);
  readonly disabled = input<boolean>(false);
  /** Disables only the Browse button, leaving the text input editable. */
  readonly browseDisabled = input<boolean>(false);
  readonly choices = input<string[]>([]);

  readonly changeEvent = output<OptionValue>();
  readonly browseRequested = output<void>();

  readonly OptionType = OptionType;

  /** Effective choices list — includes the current value if it's not in the predefined choices. */
  readonly effectiveChoices = computed(() => {
    const c = this.choices();
    const v = this.value();
    if (v != null && typeof v === 'string' && v !== '' && !c.includes(v)) {
      return [v, ...c];
    }
    return c;
  });

  private readonly newValue = new Subject<OptionValue>();
  private subscription?: Subscription;

  ngOnInit(): void {
    // Compare against the bound value, not the last emission: the value can
    // also change from outside (e.g. the directory picker), after which
    // re-typing the previously emitted value is a real change again.
    // Going back to the bound value is emitted too when the last emission was
    // not taken over (refused), so that the parent can drop its error.
    let lastEmitted: OptionValue | undefined;
    this.subscription = this.newValue
      .pipe(
        debounceTime(DEBOUNCE_TIME_MS),
        filter((val) => val !== this.value() || (lastEmitted !== undefined && val !== lastEmitted)),
      )
      .subscribe({
        next: (val) => {
          lastEmitted = val;
          this.changeEvent.emit(val);
        },
      });
  }

  ngOnDestroy(): void {
    this.subscription?.unsubscribe();
  }

  onChange(value: OptionValue): void {
    // Don't send updates for password fields when the value is the redacted sentinel.
    // The server returns "********" for sensitive fields; sending it back would
    // overwrite the real password with the sentinel.
    if (this.type() === OptionType.Password && value === REDACTED_SENTINEL) {
      return;
    }
    this.newValue.next(value);
  }

  onBrowseClick(): void {
    this.browseRequested.emit();
  }
}
