import { ChangeDetectionStrategy, Component } from '@angular/core';
import { TranslocoPipe } from '@jsverse/transloco';

import packageJson from '../../../../package.json';

@Component({
  selector: 'app-about-page',
  standalone: true,
  imports: [TranslocoPipe],
  templateUrl: './about-page.component.html',
  styleUrls: ['./about-page.component.scss'],
  changeDetection: ChangeDetectionStrategy.OnPush,
})
export class AboutPageComponent {
  readonly version = packageJson.version;
}
