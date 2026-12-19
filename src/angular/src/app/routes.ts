import { Type } from '@angular/core';
import { Routes } from '@angular/router';

import { FilesPageComponent } from './pages/files/files-page.component';
import { SettingsPageComponent } from './pages/settings/settings-page.component';
import { AutoQueuePageComponent } from './pages/autoqueue/autoqueue-page.component';
import { LogsPageComponent } from './pages/logs/logs-page.component';
import { AboutPageComponent } from './pages/about/about-page.component';

export interface RouteInfo {
  path: string;
  /** Translation key of the page title. */
  titleKey: string;
  icon: string;
  component: Type<unknown>;
}

export const ROUTE_INFOS: RouteInfo[] = [
  {
    path: 'dashboard',
    titleKey: 'nav.dashboard',
    icon: 'assets/icons/dashboard.svg',
    component: FilesPageComponent
  },
  {
    path: 'settings',
    titleKey: 'nav.settings',
    icon: 'assets/icons/settings.svg',
    component: SettingsPageComponent
  },
  {
    path: 'autoqueue',
    titleKey: 'nav.autoqueue',
    icon: 'assets/icons/autoqueue.svg',
    component: AutoQueuePageComponent
  },
  {
    path: 'logs',
    titleKey: 'nav.logs',
    icon: 'assets/icons/logs.svg',
    component: LogsPageComponent
  },
  {
    path: 'about',
    titleKey: 'nav.about',
    icon: 'assets/icons/about.svg',
    component: AboutPageComponent
  }
];

export const ROUTES: Routes = [
  { path: '', redirectTo: '/dashboard', pathMatch: 'full' },
  ...ROUTE_INFOS.map(({ path, component }) => ({ path, component })),
];
