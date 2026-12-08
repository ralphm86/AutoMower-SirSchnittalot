'use strict';

const GUI_VIEWS = ['overview', 'control', 'planning', 'activity', 'settings'];
const GUI_LABELS = {
  overview: 'Overview',
  control: 'Control',
  planning: 'Planning',
  activity: 'Activity',
  settings: 'Settings',
};
const GUI_WATCHDOG = {
  disabled: 'Watchdog off',
  monitoring: 'Monitoring',
  weather_hold: 'Weather hold',
  drying_delay: 'Drying delay',
  unavailable: 'Weather unavailable',
};
const GUI_WATCHDOG_ICONS = {
  disabled: 'shield-slash',
  monitoring: 'shield-check',
  weather_hold: 'cloud-lightning-rain',
  drying_delay: 'droplet-half',
  unavailable: 'cloud-slash',
};
const GUI_ACTIVITY = {
  parked: { title: 'Parked at home', icon: 'house-check', tone: '' },
  mowing: { title: 'Mowing', icon: 'play-circle', tone: '' },
  charging: { title: 'Charging between sessions', icon: 'battery-charging', tone: '' },
  paused: { title: 'Paused in the garden', icon: 'pause-circle', tone: 'warn' },
  returning: { title: 'Returning home', icon: 'house-down', tone: 'info' },
  error: { title: 'Needs attention', icon: 'exclamation-octagon', tone: 'bad' },
  unknown: { title: 'Status unknown', icon: 'question-circle', tone: 'off' },
};

const GUI = {
  route: null,
  initialized: false,
  loading: true,
  loadError: null,
  loadSequence: 0,
  connection: null,
  status: null,
  planner: null,
  selectedPlanDate: null,
  planPhaseEstimates: {},
  config: null,
  savedConfig: null,
  forecast: null,
  watchdog: null,
  capabilities: null,
  schedule: null,
  scheduleDraft: null,
  scheduleError: null,
  scheduleSource: 'unavailable',
  scheduleFetchedAt: null,
  scheduleBackup: null,
  scheduleBackupError: null,
  scheduleSaving: false,
  modeRestoreCalendar: false,
  winter: null,
  sessions: [],
  sessionDetail: null,
  sessionDetailError: null,
  sessionDetailLoading: null,
  ruleErrors: {},
  messages: [],
  events: [],
  statistics: null,
  command: null,
  recalculating: false,
  savingRules: false,
  estimate: null,
  estimateError: null,
  estimating: false,
  connecting: false,
  scan: null,
  scanError: null,
  scanning: false,
  geocode: null,
  geocodeError: null,
  geocoding: false,
  drafts: {
    mowMinutes: 60,
    parkMinutes: 60,
    estimateMinutes: 180,
    scanTimeout: 10,
    mowError: null,
    parkError: null,
    address: '',
    channel: null,
    pin: '',
    connectionError: null,
    city: '',
  },
};

function guiRoute() {
  const parts = location.hash.replace(/^#/, '').split('/').filter(Boolean);
  return {
    view: GUI_VIEWS.includes(parts[0]) ? parts[0] : 'overview',
    sub: parts[1] || null,
    arg: parts[2] || null,
  };
}

function guiEscape(value) {
  return String(value ?? '')
    .replaceAll('&', '&amp;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;')
    .replaceAll("'", '&#039;');
}

function guiIcon(name, className = '') {
  const classes = ['bi', `bi-${name}`, className].filter(Boolean).join(' ');
  return `<i class="${guiEscape(classes)}" aria-hidden="true"></i>`;
}

function guiFormatNumber(value, digits = 1) {
  if (value == null || value === '' || !Number.isFinite(Number(value))) return '—';
  return Number(value).toFixed(digits);
}

function guiClockInTimezone(value, timezone) {
  if (!value) return '—';
  const date = new Date(value);
  if (Number.isNaN(date.valueOf())) return String(value);
  const options = { hour: '2-digit', minute: '2-digit' };
  if (timezone) options.timeZone = timezone;
  try {
    return new Intl.DateTimeFormat([], options).format(date);
  } catch {
    return guiClock(value);
  }
}

function guiWeatherIcon(value) {
  if (value == null || value === '' || !Number.isFinite(Number(value))) return 'cloud-slash';
  const code = Number(value);
  if (code === 0) return 'sun';
  if (code === 1) return 'cloud-sun';
  if ([2, 3].includes(code)) return 'cloud';
  if ([45, 48].includes(code)) return 'cloud-fog';
  if ([51, 53, 55, 56, 57].includes(code)) return 'cloud-drizzle';
  if ([61, 63, 65, 66, 67, 80, 81, 82].includes(code)) return 'cloud-rain';
  if ([71, 73, 75, 77, 85, 86].includes(code)) return 'cloud-snow';
  if ([95, 96, 99].includes(code)) return 'cloud-lightning-rain';
  return 'cloud';
}

function guiForecastPeriod() {
  const periods = Array.isArray(GUI.forecast?.forecast) ? GUI.forecast.forecast : [];
  const valid = periods
    .map(period => ({ period, timestamp: Date.parse(period?.dt || '') }))
    .filter(item => item.period && Number.isFinite(item.timestamp))
    .sort((left, right) => left.timestamp - right.timestamp);
  const upcoming = valid.find(item => item.timestamp >= Date.now());
  if (upcoming) return { ...upcoming, upcoming: true };
  return valid.length ? { ...valid.at(-1), upcoming: false } : null;
}

function guiDuration(seconds) {
  if (seconds == null || !Number.isFinite(Number(seconds))) return '—';
  const minutes = Math.max(0, Math.round(Number(seconds) / 60));
  const hours = Math.floor(minutes / 60);
  const rest = minutes % 60;
  if (hours && rest) return `${hours} h ${rest} m`;
  if (hours) return `${hours} h`;
  return `${rest} m`;
}

function guiClock(value) {
  if (!value) return '—';
  const date = new Date(value);
  if (Number.isNaN(date.valueOf())) return String(value);
  return date.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
}

function guiDate(value) {
  if (!value) return '—';
  const date = value.length === 10 ? new Date(`${value}T12:00:00`) : new Date(value);
  if (Number.isNaN(date.valueOf())) return String(value);
  return date.toLocaleDateString([], { weekday: 'short', day: 'numeric', month: 'short' });
}

function guiErrorDetail(error) {
  if (typeof error?.detail === 'string') return error.detail;
  if (Array.isArray(error?.detail)) {
    return error.detail.map(issue => `${issue.loc?.at(-1) || 'value'}: ${issue.msg || 'invalid value'}`).join('; ');
  }
  if (error?.detail?.error) return error.detail.error;
  return error?.message || 'The request failed.';
}

async function guiApi(path, options = {}) {
  const config = {
    method: options.method || (options.body ? 'POST' : 'GET'),
    headers: { 'Content-Type': 'application/json' },
    ...options,
  };
  if (config.body && typeof config.body !== 'string') config.body = JSON.stringify(config.body);
  const response = await fetch(path, config);
  const payload = await response.json().catch(() => ({}));
  if (!response.ok) {
    const error = new Error(guiErrorDetail(payload) || `HTTP ${response.status}`);
    error.status = response.status;
    error.payload = payload;
    throw error;
  }
  return payload;
}

async function guiOptional(path) {
  try {
    return await guiApi(path);
  } catch (error) {
    return { __error: error };
  }
}

async function guiLoadState(options = {}) {
  const { render = true, preserveDrafts = false } = options;
  const sequence = ++GUI.loadSequence;
  const configDraft = preserveDrafts && GUI.config && GUI.savedConfig
    && JSON.stringify(GUI.config) !== JSON.stringify(GUI.savedConfig)
    ? structuredClone(GUI.config) : null;
  const scheduleDraft = preserveDrafts && GUI.scheduleDraft && GUI.schedule
    && JSON.stringify(GUI.scheduleDraft) !== JSON.stringify(GUI.schedule.tasks || [])
    ? structuredClone(GUI.scheduleDraft) : null;
  const paths = {
    connection: '/api/connection',
    status: '/api/status',
    planner: '/api/planner/status',
    config: '/api/planner/config',
    forecast: '/api/planner/forecast',
    watchdog: '/api/watchdog/status',
    capabilities: '/api/capabilities',
    schedule: '/api/schedule',
    scheduleBackup: '/api/schedule/backup',
    winter: '/api/winter/advice',
    sessions: '/api/sessions?limit=100',
    messages: '/api/messages?count=50',
    events: '/api/events?limit=100',
    statistics: '/api/statistics',
  };
  const entries = await Promise.all(
    Object.entries(paths).map(async ([key, path]) => [key, await guiOptional(path)])
  );
  if (sequence !== GUI.loadSequence) return false;
  const payloads = Object.fromEntries(entries);
  GUI.loading = false;
  const criticalFailures = ['connection', 'status'].filter(key => payloads[key]?.__error);
  GUI.loadError = criticalFailures.length ? 'Live mower data could not be refreshed. Any values still shown are from the last successful response.' : null;
  for (const [key, value] of Object.entries(payloads)) {
    if (!value?.__error) GUI[key] = value;
  }
  if (payloads.forecast?.__error) {
    GUI.forecast = {
      ...(GUI.forecast || {}),
      source: 'cached',
      error: guiErrorDetail(payloads.forecast.__error),
    };
  }
  if (payloads.watchdog?.__error) {
    GUI.watchdog = {
      ...(GUI.watchdog || {}),
      enabled: null,
      state: 'unavailable',
      next_action_at: null,
      last_status: `Watchdog status request failed: ${guiErrorDetail(payloads.watchdog.__error)}`,
    };
  }
  if (payloads.schedule?.__error) {
    GUI.scheduleError = guiErrorDetail(payloads.schedule.__error);
    GUI.scheduleSource = GUI.schedule ? 'cached' : 'unavailable';
  } else if (payloads.schedule) {
    GUI.scheduleError = null;
    GUI.scheduleSource = 'live';
    GUI.scheduleFetchedAt = new Date().toISOString();
  }
  if (payloads.scheduleBackup?.__error) {
    if (payloads.scheduleBackup.__error.status === 404) {
      GUI.scheduleBackup = null;
      GUI.scheduleBackupError = null;
    } else {
      GUI.scheduleBackupError = guiErrorDetail(payloads.scheduleBackup.__error);
    }
  } else if (payloads.scheduleBackup) {
    GUI.scheduleBackup = payloads.scheduleBackup;
    GUI.scheduleBackupError = null;
  }
  if (payloads.connection && !payloads.connection.__error) delete GUI.connection.saved_pin;
  if (payloads.config && !payloads.config.__error) {
    GUI.savedConfig = structuredClone(GUI.config);
    if (configDraft) GUI.config = configDraft;
  }
  if (payloads.schedule && !payloads.schedule.__error) {
    const sourceTasks = Array.isArray(GUI.schedule?.tasks) ? GUI.schedule.tasks : [];
    GUI.scheduleDraft = scheduleDraft || structuredClone(sourceTasks);
  }
  if (Array.isArray(GUI.sessions?.sessions)) GUI.sessions = GUI.sessions.sessions;
  if (Array.isArray(GUI.messages?.messages)) GUI.messages = GUI.messages.messages;
  if (GUI.events?.supported === false) GUI.events = { supported: false, items: [] };
  else if (Array.isArray(GUI.events?.items)) GUI.events = GUI.events.items;
  if (render) GUI.render();
  return true;
}

function guiIsDemo() {
  return Boolean(
    GUI.connection?.demo || GUI.status?.demo || GUI.status?.source === 'demo' ||
    GUI.planner?.source === 'demo'
  );
}

function guiIsSmart() {
  if (typeof GUI.config?.enabled === 'boolean') return GUI.config.enabled;
  return GUI.status?.control_mode === 'smart';
}

function guiMowerConnected() {
  return GUI.connection?.connected === true;
}

function guiStatusIsStale() {
  return GUI.status?.source === 'cached' || Number(GUI.status?.age_s) > 120;
}

function guiAgeLabel() {
  const age = Number(GUI.status?.age_s);
  if (!Number.isFinite(age) || age < 60) return 'Updated just now';
  if (age < 3600) return `Updated ${Math.floor(age / 60)} min ago`;
  return `Updated ${Math.floor(age / 3600)} h ago`;
}

function guiConnectionState() {
  if (GUI.connection?.connected) return 'connected';
  return GUI.connection?.auto_reconnect && GUI.connection?.reconnect_target
    ? 'reconnecting'
    : 'disconnected';
}

function guiRenderChrome() {
  const connectionState = guiConnectionState();
  const connected = connectionState === 'connected';
  const reconnecting = connectionState === 'reconnecting';
  const stale = guiStatusIsStale() || (!connected && GUI.status);
  const winter = GUI.winter?.winter_mode === true;
  const mode = guiIsSmart() ? 'Smart mode' : 'Classic mode';
  const chips = [];
  const connectionLabel = GUI.connecting ? 'Connecting' : connected ? 'Connected' : reconnecting ? 'Reconnecting' : 'Not connected';
  chips.push(`<span class="chip ${connected ? 'ok' : reconnecting || GUI.connecting ? 'info' : 'bad'}">${connectionLabel}</span>`);
  if (stale) chips.push('<span class="chip warn">Last known data</span>');
  chips.push(`<span class="chip ${guiIsSmart() ? 'info' : ''}">${mode}</span>`);
  if (winter) chips.push('<span class="chip info">Winter mode</span>');
  if (guiIsDemo()) chips.push('<span class="chip demo">DEMO · SIMULATED</span>');
  const chipRoot = document.getElementById('chips');
  if (chipRoot) chipRoot.innerHTML = chips.join('');

  const model = GUI.status?.model || GUI.connection?.model || (guiIsDemo() ? 'Demo mower' : 'Mower');
  const address = GUI.status?.address || GUI.connection?.address;
  const bottom = document.getElementById('sidebar-bottom');
  if (bottom) {
    bottom.innerHTML = `<p><strong>${guiEscape(GUI.status?.mower_name || (guiIsDemo() ? 'Demo Mower' : 'Sir Schnittalot'))}</strong></p><small class="muted">${guiEscape(model)}${address ? ` · ${guiEscape(address)}` : ''}</small>`;
  }

  const footerSource = document.getElementById('footer-source');
  if (footerSource) footerSource.textContent = GUI.loading ? 'Waiting for server data' : GUI.loadError ? 'Last successful data shown' : guiIsDemo() ? 'Simulated mower data' : `Mower data: ${guiAgeLabel().toLowerCase()}`;
  document.body.classList.toggle('winter', winter);
  guiRenderSnow();
  guiRenderNavError();
}

function guiRenderNavError() {
  const activityLink = document.querySelector('#nav [data-view="activity"]');
  if (!activityLink) return;
  const hasError = Number(GUI.status?.error_code || 0) > 0 || GUI.status?.activity === 'error';
  activityLink.querySelector('.nav-dot')?.remove();
  if (hasError) {
    activityLink.insertAdjacentHTML('beforeend', '<span class="nav-dot" role="img" aria-label="Active error"></span>');
  }
}

function guiRenderSnow() {
  const root = document.getElementById('snow');
  const winterActive = GUI.winter?.winter_mode === true;
  document.body.classList.toggle('winter-mode', winterActive);
  const active = winterActive && localStorage.getItem('gui-snow') !== 'off';
  if (!root) return;
  if (!active || matchMedia('(prefers-reduced-motion: reduce)').matches) {
    root.innerHTML = '';
    return;
  }
  if (root.childElementCount) return;
  const randomBetween = (min, max) => Math.random() * (max - min) + min;
  root.innerHTML = Array.from({ length: 96 }, () => {
    const depth = Math.random();
    const flakeSize = depth < 0.1 ? 10 : depth < 0.36 ? 6 : 3;
    const duration = flakeSize === 10
      ? randomBetween(9, 15)
      : flakeSize === 6 ? randomBetween(14, 22) : randomBetween(20, 30);
    const opacity = flakeSize === 10
      ? randomBetween(0.62, 0.92)
      : randomBetween(0.34, 0.76);
    const sway = () => `${randomBetween(-55, 55).toFixed(1)}px`;
    return `<i style="left:${randomBetween(0, 100).toFixed(2)}%;--flake-size:${flakeSize}px;--flake-sway-a:${sway()};--flake-sway-b:${sway()};--flake-sway-c:${sway()};--flake-drift:${sway()};animation-duration:${duration.toFixed(2)}s;animation-delay:${randomBetween(-duration, 0).toFixed(2)}s;opacity:${opacity.toFixed(2)}"></i>`;
  }).join('');
}

function guiRenderBanners() {
  const root = document.getElementById('banners');
  if (!root) return;
  const route = guiRoute();
  const banners = [];
  if (GUI.loadError) banners.push(`<div class="banner warn" role="alert"><div class="grow"><strong>Live refresh unavailable.</strong> ${guiEscape(GUI.loadError)}<div class="actions"><button class="button small" data-action="refresh">Retry refresh</button></div></div></div>`);
  const advice = GUI.winter?.advice;
  if (advice === 'enter' && route.view !== 'overview') {
    banners.push(`<div class="banner warn"><div class="grow"><strong>Winter is approaching.</strong> ${guiEscape(GUI.winter.reason || 'Review the seasonal advice before changing anything.')}<div class="actions"><button class="button primary small" data-action="winter-enter">Review and enter winter mode</button><button class="button small" data-action="winter-later">Later</button></div></div></div>`);
  }
  if (advice === 'exit' && route.view !== 'overview') {
    banners.push(`<div class="banner ok"><div class="grow"><strong>Growth is possible again.</strong> ${guiEscape(GUI.winter.reason || '')}<div class="actions"><button class="button primary small" data-action="winter-leave">End winter mode</button><button class="button small" data-action="winter-later">Later</button></div></div></div>`);
  }
  if (GUI.status?.activity === 'error' && route.view !== 'overview' && route.sub !== 'messages') {
    banners.push(`<div class="banner bad" role="alert"><div class="grow"><strong>The mower needs attention:</strong> ${guiEscape(GUI.status.error_name || 'Unknown mower error')}.<div class="actions"><a class="button small" href="#activity/messages">Error details</a></div></div></div>`);
  }
  if (guiConnectionState() !== 'connected' && !GUI.winter?.winter_mode && route.view !== 'overview' && route.view !== 'settings') {
    banners.push('<div class="banner warn"><div class="grow"><strong>Not connected.</strong> Values shown are last known and commands are unavailable.<div class="actions"><a class="button small" href="#settings">Connection settings</a></div></div></div>');
  }
  root.innerHTML = banners.join('');
}

function guiStatusSide() {
  const smart = guiIsSmart();
  const session = GUI.status?.session;
  if (session?.active && session.ends_at) {
    const remaining = Number(session.remaining_s || 0);
    return {
      eyebrow: 'Current session',
      title: `Until ${guiClock(session.ends_at)}`,
      sub: `${Math.max(0, Math.ceil(remaining / 60))} min remaining${GUI.status.activity === 'charging' ? ' · charging first' : ''}. Mowing so far ${guiDuration(session.mowing_s)}; elapsed including charging ${guiDuration(session.elapsed_s)}.`,
      tag: session.kind === 'manual' ? 'Manual session' : 'Session in progress',
    };
  }
  const next = GUI.planner?.summary?.next_start_at || GUI.status?.next_start_time;
  if (!next) {
    return {
      eyebrow: smart ? 'Next planned session' : 'Next scheduled start',
      title: GUI.planner?.state === 'zero_sessions' ? 'None this week' : 'None',
      sub: GUI.planner?.state === 'zero_sessions' ? 'No suitable session was found by the last calculation.' : 'No start is currently scheduled.',
      tag: '',
    };
  }
  return {
    eyebrow: smart ? 'Next planned session' : 'Next scheduled start',
    title: `${guiDate(next)}, ${guiClock(next)}`,
    sub: smart ? 'The planner starts this session when conditions are suitable.' : 'The mower follows its schedule.',
    tag: smart ? 'Smart mode · planner in control' : 'Classic mode · mower schedule',
  };
}

function guiStatusModel() {
  if (GUI.winter?.winter_mode) {
    return {
      title: 'Winter mode', icon: 'snow', tone: 'info',
      reason: 'Planning, the weather watchdog and auto-reconnect are paused. This does not stop or store the mower, and its schedule is unchanged.',
      actions: '<button class="button primary" data-action="winter-leave">Leave winter mode</button><a class="button" href="#settings">Season settings</a>',
      side: { eyebrow: 'Since', title: GUI.winter.since || 'Today', sub: 'Winter mode remains active until you leave it.', tag: 'Planner paused' },
    };
  }
  if (!GUI.connection?.connected && GUI.connection && !GUI.status) {
    return {
      title: 'No mower connected yet', icon: 'bluetooth', tone: 'off',
      reason: 'Connect an Automower over Bluetooth to see its status and plan mowing.',
      actions: '<a class="button primary" href="#settings">Set up connection</a>',
      side: { eyebrow: 'What you need', title: 'Mower in range', sub: 'Scanning and pairing live in Settings.', tag: '' },
    };
  }
  if (guiConnectionState() !== 'connected') {
    return {
      title: 'Connection lost', icon: 'bluetooth', tone: 'bad',
      reason: `Live data is unavailable. Showing last known values from ${guiClock(GUI.status?.fetched_at)}.`,
      actions: '<button class="button primary" data-action="reconnect">Reconnect now</button><a class="button" href="#settings">Connection settings</a>',
      side: { ...guiStatusSide(), tag: 'Last known data' },
    };
  }
  const activity = GUI_ACTIVITY[GUI.status?.activity] || GUI_ACTIVITY.unknown;
  const side = guiStatusSide();
  if (GUI.status?.activity === 'paused') {
    return {
      ...activity,
      reason: guiIsSmart()
        ? 'Stopped where it is. The planner is paused too: no session starts until you resume.'
        : 'Stopped where it is. Press Resume to continue.',
      actions: `${guiControlButton('resume', 'resume', 'Resume', true)}${guiControlButton('park', 'park-home', 'Park home')}`,
      side,
    };
  }
  if (GUI.status?.activity === 'mowing' || GUI.status?.activity === 'charging') {
    const session = GUI.status?.session;
    return {
      ...activity,
      reason: GUI.status.activity === 'charging'
        ? `Charging at the station; mowing continues automatically${session?.ends_at ? ` until ${guiClock(session.ends_at)}` : ''}.`
        : (session?.kind === 'manual' ? 'Manual session. The mower returns home when the override ends.' : 'Planned session; weather checks passed at start.'),
      actions: `${guiControlButton('pause', 'pause', 'Pause')}<a class="button icon" href="#control" aria-label="All mower controls" title="All mower controls">${guiIcon('three-dots')}</a>`,
      side,
    };
  }
  if (GUI.status?.activity === 'error') {
    return {
      ...activity,
      reason: `${GUI.status.error_name || 'Mower error'}. The mower has stopped.`,
      actions: '<a class="button primary" href="#activity/messages">View error details</a>',
      side,
    };
  }
  return {
    ...activity,
    reason: guiIsSmart()
      ? 'No session is running. The planner starts the next session when conditions are suitable.'
      : 'The mower follows its schedule.',
    actions: `<select class="button" id="qs-dur" aria-label="Quick-start duration"><option value="30">30 min</option><option value="60">1 hour</option><option value="120" selected>2 hours</option><option value="180">3 hours</option></select><button class="button primary" data-action="quick-mow">${guiIcon('play-fill')}<span>Mow now</span></button><a class="button icon" href="#control" aria-label="All mower controls" title="All mower controls">${guiIcon('three-dots')}</a>`,
    side,
  };
}

function guiCommandBrief() {
  if (!GUI.command) return '';
  return `<div class="command-brief">${guiCommandStatus()}</div>`;
}

function guiCommandStatus() {
  const command = GUI.command;
  if (!command) return '';
  if (command.state === 'failed' || command.state === 'timed_out') {
    return `<div class="banner bad" role="alert"><div class="grow"><strong>${guiEscape(command.label || 'Command')}: not completed.</strong> ${guiEscape(command.error || 'The mower did not confirm the command.')}<div class="actions"><button class="button small" data-action="command-retry">Retry with the same settings</button><button class="button small" data-action="command-dismiss">Dismiss</button></div></div></div>`;
  }
  const text = {
    sent: 'Sending to the mower…',
    accepted: 'Accepted by the mower. Waiting for it to confirm…',
    observed: 'Confirmed by the mower.',
  }[command.state] || 'Waiting for the mower…';
  const sent = ['accepted', 'observed'].includes(command.state);
  const accepted = ['accepted', 'observed'].includes(command.state);
  const observed = command.state === 'observed';
  return `<div class="card" role="region" aria-label="Command status"><strong>${guiEscape(command.label || command.command || 'Command')}</strong><p class="muted small">${text}</p><div class="legend"><span>${guiIcon(sent ? 'check2' : 'circle')} Sent</span><span>${guiIcon(accepted ? 'check2' : 'circle')} Accepted</span><span>${guiIcon(observed ? 'check2' : 'circle')} Observed</span></div></div>`;
}

function guiGardenConditions() {
  const forecastPayload = GUI.forecast || {};
  const locationConfigured = GUI.config?.location_lat != null
    && GUI.config.location_lat !== ''
    && GUI.config?.location_lon != null
    && GUI.config.location_lon !== '';
  const forecastEntry = guiForecastPeriod();
  const forecastPeriod = forecastEntry?.period;
  const forecastAge = forecastPayload.age_s == null ? null : Number(forecastPayload.age_s);
  const forecastStale = forecastPayload.source === 'cached' ||
    (Number.isFinite(forecastAge) && forecastAge > 3 * 3600);
  const forecastSource = !forecastPeriod
    ? 'Forecast unavailable'
    : forecastPayload.source === 'demo'
      ? 'Demo forecast'
      : forecastStale
        ? 'Cached forecast'
        : forecastPayload.source === 'live'
          ? 'Live forecast'
          : 'Forecast freshness unknown';
  const forecastClass = forecastSource === 'Demo forecast'
    ? 'demo'
    : forecastSource === 'Live forecast'
      ? 'ok'
      : forecastSource === 'Forecast unavailable' || forecastSource === 'Forecast freshness unknown'
        ? 'gray'
        : 'warn';
  const forecastTimezone = forecastPayload.timezone || '';
  const forecast = {
    source: forecastSource,
    sourceClass: forecastClass,
    icon: forecastPeriod ? guiWeatherIcon(forecastPeriod.icon) : 'cloud-slash',
    temperature: forecastPeriod ? guiFormatNumber(forecastPeriod.temp_c) : '—',
    description: forecastPeriod?.description || 'Forecast description unavailable.',
    periodLabel: forecastPeriod
      ? `${forecastEntry.upcoming ? 'Forecast for' : 'Latest forecast at'} ${guiClockInTimezone(forecastPeriod.dt, forecastTimezone)}`
      : 'No forecast period available',
    rain: forecastPeriod ? guiFormatNumber(forecastPeriod.rain_mm) : '—',
    wind: forecastPeriod ? guiFormatNumber(forecastPeriod.wind_ms) : '—',
    fetched: forecastPayload.fetched_at
      ? `Forecast fetched ${guiClockInTimezone(forecastPayload.fetched_at, forecastTimezone)}`
      : 'Forecast fetch time unavailable',
    error: forecastPayload.error
      ? `Forecast refresh failed: ${forecastPayload.error}`
      : forecastPeriod ? '' : locationConfigured
        ? 'No successful forecast is available yet.'
        : 'Set a garden location in Settings to load the forecast.',
  };

  const watchdog = GUI.watchdog || {};
  const weather = watchdog.last_weather || {};
  const hasObservation = Boolean(watchdog.last_weather);
  const measurements = [];
  if (weather.description) measurements.push(weather.description);
  if (hasObservation) {
    measurements.push(`${guiFormatNumber(weather.rain_mm)} mm/h rain`);
    measurements.push(`${guiFormatNumber(weather.wind_ms)} m/s wind`);
  }
  const timing = [];
  if (watchdog.last_check) timing.push(`Last check ${guiClockInTimezone(watchdog.last_check, forecastTimezone)}`);
  if (weather.checked_at && weather.checked_at !== watchdog.last_check) {
    timing.push(`Observation ${guiClockInTimezone(weather.checked_at, forecastTimezone)}`);
  }
  if (watchdog.next_action_at) timing.push(`Next action ${guiClockInTimezone(watchdog.next_action_at, forecastTimezone)}`);

  let watchdogTitle;
  let watchdogTiming;
  let watchdogDetail;
  let watchdogIcon;
  let watchdogClass = '';
  let disabledNote = '';
  if (GUI.winter?.winter_mode) {
    watchdogTitle = 'Paused for winter';
    watchdogTiming = timing.length ? timing.join(' · ') : 'Weather checks are paused in winter mode';
    watchdogIcon = 'snow';
    watchdogClass = 'gray';
  } else if (watchdog.enabled === false || watchdog.state === 'disabled') {
    watchdogTitle = GUI_WATCHDOG.disabled;
    watchdogTiming = timing.length ? timing.join(' · ') : 'No check scheduled while disabled';
    watchdogDetail = measurements.length
      ? `Last observation: ${measurements.join(' · ')}`
      : watchdog.last_status || 'Weather checks are disabled.';
    watchdogIcon = GUI_WATCHDOG_ICONS.disabled;
    watchdogClass = 'gray';
    disabledNote = 'Disabled in Planning rules';
  } else if (watchdog.state === 'unavailable') {
    watchdogTitle = GUI_WATCHDOG.unavailable;
    watchdogTiming = timing.length ? timing.join(' · ') : 'Current weather check unavailable';
    const unavailableDetails = [];
    if (watchdog.last_status) unavailableDetails.push(watchdog.last_status);
    if (measurements.length) {
      unavailableDetails.push(`Last successful observation: ${measurements.join(' · ')}`);
    }
    watchdogDetail = unavailableDetails.join(' · ') || 'The latest current-weather check is unavailable.';
    watchdogIcon = GUI_WATCHDOG_ICONS.unavailable;
    watchdogClass = 'red';
  } else if (!watchdog.last_check) {
    watchdogTitle = 'First check pending';
    watchdogTiming = 'Checking current weather after enablement';
    watchdogDetail = 'Current-condition evidence will appear after the first completed check.';
    watchdogIcon = GUI_WATCHDOG_ICONS[watchdog.state] || GUI_WATCHDOG_ICONS.monitoring;
    watchdogClass = 'blue';
  } else {
    watchdogTitle = GUI_WATCHDOG[watchdog.state] || 'Watchdog status unavailable';
    watchdogTiming = timing.join(' · ') || 'Check time unavailable';
    watchdogDetail = measurements.length
      ? measurements.join(' · ')
      : watchdog.last_status || 'Current weather result unavailable.';
    watchdogIcon = GUI_WATCHDOG_ICONS[watchdog.state] || GUI_WATCHDOG_ICONS.monitoring;
    watchdogClass = watchdog.state === 'monitoring' ? '' : 'amber';
  }

  const smart = guiIsSmart();
  const winter = GUI.winter?.winter_mode === true;
  const config = GUI.config || {};
  const protectionDefinitions = [
    {
      key: 'hedgehog_protection',
      title: 'Daylight-only mowing',
      icon: 'sun',
      detail: enabled => enabled
        ? 'Mowing is restricted to sunrise–sunset.'
        : 'No daylight restriction is applied.',
    },
    {
      key: 'dew_avoidance_enabled',
      title: 'Dew avoidance',
      icon: 'droplet-half',
      detail: enabled => {
        if (!enabled) return 'No dew delay is applied.';
        const hours = guiFormatNumber(config.dew_avoidance_hours_after_sunrise, 1);
        if (hours === '—' || typeof config.dew_avoidance_auto !== 'boolean') {
          return 'Dew-delay settings are unavailable.';
        }
        return config.dew_avoidance_auto
          ? `Forecast-estimated delay, capped at ${hours} h after sunrise.`
          : `Fixed ${hours} h delay after sunrise.`;
      },
    },
    {
      key: 'heat_stress_protection',
      title: 'Heat-stress protection',
      icon: 'thermometer-high',
      detail: enabled => {
        if (!enabled) return 'No heat-stress limits are applied.';
        const temperature = guiFormatNumber(config.heat_stress_temp_celsius, 1);
        const start = guiFormatNumber(config.heat_stress_no_mow_start_hour, 0);
        const end = guiFormatNumber(config.heat_stress_no_mow_end_hour, 0);
        const interval = guiFormatNumber(config.heat_stress_interval_days, 0);
        if ([temperature, start, end, interval].includes('—')) {
          return 'Heat-protection settings are incomplete.';
        }
        return `On hot days (≥ ${temperature} °C), avoids ${start}:00–${end}:00 and spaces sessions at least ${interval} days apart.`;
      },
    },
  ].map(item => {
    const enabled = typeof config[item.key] === 'boolean' ? config[item.key] : null;
    const status = enabled == null
      ? 'Unknown'
      : winter ? (enabled ? 'Paused' : 'Off')
        : smart ? (enabled ? 'On' : 'Off')
          : enabled ? 'Saved on' : 'Off';
    const statusClass = enabled == null || !smart || winter || !enabled ? 'gray' : '';
    return {
      ...item,
      status,
      statusClass,
      description: enabled == null ? 'Setting unavailable.' : item.detail(enabled),
    };
  });
  const protectionNote = !GUI.config
    ? 'Protection settings are unavailable.'
    : winter
      ? 'Planner protections are paused in winter mode.'
      : smart
        ? 'Applied by Smart planning when enabled.'
        : 'Saved settings are inactive in Classic mode.';

  return {
    forecast,
    watchdog: {
      title: watchdogTitle,
      timing: watchdogTiming,
      detail: watchdogDetail,
      icon: watchdogIcon,
      statusClass: watchdogClass,
      disabledNote,
      mode: smart ? 'Smart' : 'Classic',
    },
    protections: protectionDefinitions,
    protectionNote,
  };
}

function guiRenderGardenConditions(conditions) {
  const forecast = conditions.forecast;
  const watchdog = conditions.watchdog;
  const protectionRows = conditions.protections.map(item => (
    `<div class="protection-row" data-protection="${item.key}">${guiIcon(item.icon)}<div class="protection-copy"><strong>${guiEscape(item.title)}</strong><small>${guiEscape(item.description)}</small></div><span class="tag ${item.statusClass} protection-status">${guiEscape(item.status)}</span></div>`
  )).join('');
  const protectionBlock = guiIsSmart()
    ? `<div class="condition-block protection-block"><div class="protection-heading">Planner protections</div><p class="protection-note">${guiEscape(conditions.protectionNote)}</p><div class="protection-list">${protectionRows}</div></div>`
    : '';
  return `<section class="garden-conditions" aria-labelledby="h-conditions"><div class="card-title"><h2 id="h-conditions">Garden conditions</h2><span class="tag gray">${guiEscape(GUI.config?.location_name || 'No location')}</span></div>
    <div class="condition-block forecast-block"><div class="forecast-heading"><div class="forecast-primary"><span class="weather-symbol">${guiIcon(forecast.icon)}</span><div class="forecast-copy"><div class="eyebrow">Hourly forecast</div><strong class="forecast-temperature">${guiEscape(forecast.temperature)} °C</strong><p class="small muted forecast-description">${guiEscape(forecast.description)} · ${guiEscape(forecast.periodLabel)}</p></div></div><span class="chip ${forecast.sourceClass} forecast-status">${guiEscape(forecast.source)}</span></div>
      <div class="weather-measurements"><div class="weather-measurement measurement-rain">${guiIcon('cloud-rain')}<span><small>Rain</small><strong>${guiEscape(forecast.rain)} mm/h</strong></span></div><div class="weather-measurement measurement-wind">${guiIcon('wind')}<span><small>Wind</small><strong>${guiEscape(forecast.wind)} m/s</strong></span></div></div>
      <p class="weather-freshness">${guiEscape(forecast.fetched)}</p>${forecast.error ? `<p class="forecast-error">${guiEscape(forecast.error)}</p>` : ''}</div>
    <div class="condition-block watchdog-block"><div class="watchdog-heading">${guiIcon(watchdog.icon)}<div class="watchdog-copy"><strong>Weather watchdog</strong><small>${guiEscape(watchdog.mode)} mode · current-weather checks</small></div><span class="tag ${watchdog.statusClass}">${guiEscape(watchdog.title)}</span></div><p class="watchdog-timing">${guiEscape(watchdog.timing)}</p>${watchdog.disabledNote ? `<p class="watchdog-disabled">${guiEscape(watchdog.disabledNote)}</p>` : ''}<p class="watchdog-detail">${guiEscape(watchdog.detail)}</p></div>
    ${protectionBlock}</section>`;
}

function guiRenderOverview() {
  const model = guiStatusModel();
  const session = model.side;
  const connectionReady = guiConnectionState() === 'connected';
  const live = connectionReady && !guiStatusIsStale();
  const fetched = live ? guiAgeLabel() : `Last known values from ${guiClock(GUI.status?.fetched_at)}`;
  const battery = GUI.status?.battery_level;
  const target = GUI.status?.daily_target;
  const mowing = GUI.status?.session?.mowing_s || 0;
  const targetBlock = target?.mode === 'adaptive'
    ? `<div class="metric"><h3>Mowing owed</h3><strong>${Number((target.growth?.owed_s || 0) / 3600).toFixed(1)} h</strong><div class="meter blue"><span style="width:${Math.min(100, (target.growth?.owed_s || 0) / Math.max(1, target.growth?.threshold_s || 1) * 100)}%"></span></div><small>Session due at ${guiDuration(target.growth?.threshold_s)} · adaptive</small></div>`
    : `<div class="metric"><h3>Mowing today</h3><strong>${guiDuration(mowing)}</strong><div class="meter"><span style="width:${Math.min(100, mowing / Math.max(1, target?.target_s || 5400) * 100)}%"></span></div><small>of ${guiDuration(target?.target_s || 5400)} daily target</small></div>`;
  const upcoming = (GUI.planner?.days || []).flatMap(day => day.sessions || []).slice(0, 3);
  const rows = upcoming.length
    ? upcoming.map(item => `<a class="row" href="#planning/week"><div class="row-main"><strong>${guiDate(item.start_at)}, ${guiClock(item.start_at)}</strong><small>${guiDuration(item.mowing_s)} mowing · window ${guiDuration(item.window_s)}</small></div><span class="tag">Planned</span></a>`).join('')
    : '<div class="row"><div class="row-main"><strong>No upcoming session</strong><small>The last planner state determines why.</small></div></div>';
  const health = Number(GUI.status?.error_code || 0) === 0
    ? `<strong style="color:var(--green-dark)">${live ? 'All clear' : 'Last report clear'}</strong><small>${live ? 'No active errors' : 'Not a live error check'}</small>`
    : `<strong style="color:var(--red)">Needs attention</strong><small><a class="text-link" href="#activity/messages">${guiEscape(GUI.status?.error_name || 'Details')}</a></small>`;
  const conditions = guiGardenConditions();

  let html = `<div class="page-title"><div><h1 id="h-overview" tabindex="-1">Your garden, at a glance.</h1><p class="subtitle">${guiEscape(guiDate(new Date().toISOString()))} · ${guiEscape(fetched)}</p></div><button class="button" data-action="refresh" ${connectionReady ? '' : 'disabled'}>Refresh</button></div>`;
  if (GUI.winter?.advice === 'enter') {
    html += `<div class="banner warn"><div class="grow"><strong>Winter is approaching.</strong> ${guiEscape(GUI.winter.reason || 'Review the seasonal advice before changing anything.')}<div class="actions"><button class="button primary small" data-action="winter-enter">Review and enter winter mode</button><button class="button small" data-action="winter-later">Later</button></div></div></div>`;
  }
  if (GUI.winter?.advice === 'exit') {
    html += `<div class="banner ok"><div class="grow"><strong>Growth is possible again.</strong> ${guiEscape(GUI.winter.reason || '')}<div class="actions"><button class="button primary small" data-action="winter-leave">End winter mode</button><button class="button small" data-action="winter-later">Later</button></div></div></div>`;
  }
  html += `<div class="status-band tone-${model.tone || 'ok'}"><div><div class="eyebrow">${guiEscape(GUI.status?.mower_name || 'Demo Mower')} · ${guiEscape(GUI.status?.model || 'Automower')}</div><div class="live-status"><span class="status-symbol" aria-hidden="true">${guiIcon(model.icon)}</span><h2>${guiEscape(model.title)}</h2></div><p class="status-description">${guiEscape(model.reason)}</p><div class="actions">${model.actions}</div>${guiCommandBrief()}</div><div class="session-info"><div class="eyebrow">${guiEscape(session.eyebrow)}</div><strong>${guiEscape(session.title)}</strong><p>${guiEscape(session.sub)}</p>${session.tag ? `<span class="tag">${guiEscape(session.tag)}</span>` : ''}</div></div>`;
  html += `<div class="metrics"><div class="metric"><h3>Battery</h3><strong>${battery == null ? '—' : `${battery}%`}</strong><div class="meter"><span style="width:${Math.max(0, Math.min(100, battery || 0))}%"></span></div><small>${live ? (GUI.status?.charging ? 'Charging' : 'Live') : 'Last known'}</small></div>${targetBlock}<div class="metric"><h3>Mower health</h3>${health}</div><div class="metric"><h3>Data</h3><strong>${live ? 'Live' : 'Last known'}</strong><small>${live ? guiAgeLabel() : `From ${guiClock(GUI.status?.fetched_at)}`}</small></div></div>`;
  html += `<div class="cols"><section aria-labelledby="h-coming"><div class="card-title"><h2 id="h-coming">Coming up</h2><a class="text-link" href="#planning">Full plan</a></div><div class="list">${rows}</div></section>${guiRenderGardenConditions(conditions)}</div>`;
  return html;
}

function guiCanCommand() {
  return guiConnectionState() === 'connected' && GUI.winter?.winter_mode !== true &&
    !['sent', 'accepted'].includes(GUI.command?.state);
}

function guiAvailability(key) {
  if (!guiCanCommand()) {
    if (GUI.winter?.winter_mode) return { ok: false, why: 'Winter mode is active' };
    if (GUI.command && ['sent', 'accepted'].includes(GUI.command.state)) return { ok: false, why: 'Another command is in progress' };
    return { ok: false, why: 'Not connected' };
  }
  const command = { mow: 'mow', pause: 'pause', park: 'park_home', parkfor: 'park_duration', skip: 'park', resume: 'resume' }[key];
  if (Array.isArray(GUI.capabilities?.commands) && !GUI.capabilities.commands.includes(command)) {
    return { ok: false, why: 'Not reported for this mower' };
  }
  const activity = GUI.status?.activity;
  const active = GUI.status?.session?.active === true || ['mowing', 'charging', 'paused'].includes(activity);
  const checks = {
    mow: true,
    pause: ['mowing', 'charging', 'returning'].includes(activity) || 'The mower is not moving',
    park: !(activity === 'parked' && GUI.planner?.inhibit === 'parked_until_resumed') || 'Already parked until resumed',
    parkfor: true,
    skip: guiIsSmart() ? active || 'No active session to skip' : ['mowing', 'charging'].includes(activity) || 'The mower is not mowing',
    resume: Boolean(GUI.planner?.inhibit || activity === 'paused' || GUI.watchdog?.state === 'weather_hold' || GUI.watchdog?.state === 'drying_delay') || 'Nothing to resume',
  };
  const result = checks[key];
  return result === true ? { ok: true } : { ok: false, why: result };
}

function guiCommandLabel(kind, value) {
  const labels = {
    pause: 'Pause',
    park_home: 'Return home until resumed',
    park_duration: `Park for ${guiDuration(value * 60)}`,
    park: guiIsSmart() ? 'Skip this session' : 'Park until next start',
    resume: 'Resume',
  };
  return kind === 'mow' ? `Mow for ${guiDuration(value * 60)}` : labels[kind] || kind;
}

async function guiPollCommand(command) {
  let current = command;
  while (current.state === 'sent' || current.state === 'accepted') {
    await new Promise(resolve => setTimeout(resolve, current.state === 'accepted' ? 700 : 250));
    current = await guiApi(`/api/commands/${encodeURIComponent(current.command_id)}`);
    GUI.command = { ...GUI.command, ...current };
    GUI.render();
  }
  if (current.state === 'observed') await guiLoadState();
}

async function guiRunCommand(kind, value = null) {
  if (GUI.command && ['sent', 'accepted'].includes(GUI.command.state)) return;
  const endpoint = kind === 'park' && guiIsSmart() ? 'park' : kind;
  const payload = kind === 'mow' || kind === 'park_duration'
    ? { duration_hours: Number(value) / 60 }
    : undefined;
  GUI.command = {
    command: kind,
    label: guiCommandLabel(kind, Number(value)),
    state: 'sent',
    payload,
  };
  GUI.render();
  try {
    const submitted = await guiApi(`/api/command/${endpoint}`, {
      method: 'POST',
      ...(payload ? { body: payload } : { body: null }),
    });
    GUI.command = { ...GUI.command, ...submitted };
    GUI.render();
    await guiPollCommand(submitted);
  } catch (error) {
    GUI.command = {
      ...GUI.command,
      state: 'failed',
      error: guiErrorDetail(error.payload || error),
    };
    GUI.render();
  }
}

function guiControlButton(key, action, label, primary = false) {
  const available = guiAvailability(key);
  const icons = {
    mow: 'play-fill', pause: 'pause-fill', 'park-home': 'house-down',
    'park-duration': 'hourglass-split', skip: 'skip-forward', resume: 'play-fill',
  };
  return `${available.ok ? '' : `<span class="small muted">Unavailable: ${guiEscape(available.why)}.</span>`}<button class="button ${primary ? 'primary' : ''}" data-action="${action}" ${available.ok ? '' : 'disabled'}>${guiIcon(icons[action] || 'circle')}<span>${guiEscape(label)}</span></button>`;
}

function guiRenderControl() {
  const smart = guiIsSmart();
  const mowValue = GUI.drafts.mowMinutes;
  const parkValue = GUI.drafts.parkMinutes;
  const command = guiCommandStatus();
  const manualCopy = smart
    ? 'Starts a manual session. When it ends the mower returns home and the planner continues with the next planned session. Any pause is cleared.'
    : 'Starts a manual mowing session for the chosen time. Your weekly schedule is not changed.';
  return `<div class="page-title"><div><h1 id="h-control" tabindex="-1">Mower control</h1><p class="subtitle">${guiEscape(GUI.status?.mower_name || (guiIsDemo() ? 'Demo Mower' : 'Mower'))} · ${smart ? 'Smart mode' : 'Classic mode'}</p></div></div>
    ${GUI.command ? command : ''}
    <div class="card"><h2>Manual mowing</h2><p class="muted small" style="margin:6px 0 12px">${manualCopy}</p><div class="field-grid" style="align-items:start"><label class="field">Duration (minutes)<input id="mow-min" type="number" inputmode="numeric" min="15" max="720" step="1" data-draft="mowMinutes" value="${guiEscape(mowValue)}" ${GUI.drafts.mowError ? 'aria-invalid="true" aria-describedby="mow-err"' : 'aria-describedby="mow-hint"'}>${GUI.drafts.mowError ? `<span class="error" id="mow-err">${guiEscape(GUI.drafts.mowError)}</span>` : '<span class="hint" id="mow-hint">Whole minutes, 15 to 720 (12 h).</span>'}</label><div style="align-self:end">${guiControlButton('mow', 'mow', 'Start mowing', true)}</div></div></div>
    <div class="card"><h2>Pause, park and resume</h2><p class="muted small" style="margin:6px 0 12px">Each action states how the mower restarts and whether the planner keeps starting sessions.</p><div class="list">
      <div class="row" style="align-items:flex-start;flex-wrap:wrap"><div class="row-main"><strong>Pause</strong><small>${smart ? 'Stops in place and skips planner sessions until Resume.' : 'Pauses the mower. Press Resume when you want it to start again.'}</small></div><div class="actions">${guiControlButton('pause', 'pause', 'Pause')}</div></div>
      <div class="row" style="align-items:flex-start;flex-wrap:wrap"><div class="row-main"><strong>${smart ? 'Return home until resumed' : 'Park until resumed'}</strong><small>${smart ? 'Sends the mower home and inhibits future sessions until Resume.' : 'Uses HOME mode. Restart is manual.'}</small></div><div class="actions">${guiControlButton('park', 'park-home', smart ? 'Return home' : 'Park')}</div></div>
      <div class="row" style="align-items:flex-start;flex-wrap:wrap"><div class="row-main"><strong>Park for a set time</strong><small>${smart ? 'Skips planner sessions until the park window expires, then restarts automatically.' : 'The mower returns to its schedule when the timed park ends.'}</small><label class="field" style="max-width:180px;margin-top:8px">Timed park minutes<input id="park-min" type="number" inputmode="numeric" min="15" max="720" data-draft="parkMinutes" value="${guiEscape(parkValue)}" ${GUI.drafts.parkError ? 'aria-invalid="true" aria-describedby="park-err"' : ''}>${GUI.drafts.parkError ? `<span class="error" id="park-err">${guiEscape(GUI.drafts.parkError)}</span>` : ''}</label></div><div class="actions">${guiControlButton('parkfor', 'park-duration', 'Park')}</div></div>
      <div class="row" style="align-items:flex-start;flex-wrap:wrap"><div class="row-main"><strong>${smart ? 'Skip this session' : 'Park until next scheduled start'}</strong><small>${smart ? 'Ends only the active session. The planner continues with the next one.' : 'Sends the mower home until the next scheduled start.'}</small></div><div class="actions">${guiControlButton('skip', 'skip', smart ? 'Skip session' : 'Park')}</div></div>
      <div class="row" style="align-items:flex-start;flex-wrap:wrap"><div class="row-main"><strong>Resume</strong><small>${smart ? 'Clears the inhibit and restores or waits for the current planned session.' : 'Clears the override and returns to its schedule.'}</small></div><div class="actions">${guiControlButton('resume', 'resume', 'Resume', true)}</div></div>
    </div></div>
    <div class="card"><h2>Maintenance</h2><div class="stack"><div><button class="button" data-action="sync-clock" ${guiCanCommand() ? '' : 'disabled'}>Synchronise mower clock</button></div><a class="button" href="#activity/performance">Blade usage and statistics</a></div></div>`;
}

const GUI_DECISIONS = {
  session: { label: 'Planned', className: '', icon: 'check2' },
  done: { label: 'Completed', className: 'gray', icon: 'check2-circle' },
  cold: { label: 'Too cold', className: 'blue', icon: 'thermometer-low' },
  rain: { label: 'Rain', className: 'blue', icon: 'cloud-rain' },
  interval: { label: 'Rest day', className: 'gray', icon: 'calendar-x' },
  growth: { label: 'Lawn recovery', className: 'gray', icon: 'flower1' },
  no_window: { label: 'No window', className: 'amber', icon: 'clock-history' },
  firmware: { label: 'Scheduled start', className: 'gray', icon: 'clock' },
  hedgehog: { label: 'Daylight restriction', className: 'gray', icon: 'sun' },
  dew: { label: 'Dew delay', className: 'blue', icon: 'droplet-half' },
  heat_stress: { label: 'Heat protection', className: 'amber', icon: 'thermometer-high' },
  none: { label: 'No start', className: 'gray', icon: 'dash-circle' },
};

function guiTabs(view, tabs, current) {
  return `<div class="subnav" role="tablist" aria-label="${view}">${tabs.map(([key, label]) => `<a role="tab" id="tab-${key}" aria-selected="${key === current}" tabindex="${key === current ? 0 : -1}" href="#${view.toLowerCase()}/${key}">${label}</a>`).join('')}</div>`;
}

function guiDecision(day) {
  return GUI_DECISIONS[day.decision] || GUI_DECISIONS.none;
}

function guiPlanningForecast() {
  const payload = GUI.forecast || {};
  const entries = Object.entries(payload.daily || {}).slice(0, 7);
  const stale = Number(payload.age_s) > 3 * 3600 || payload.source === 'cached';
  const label = payload.source === 'demo' ? 'Demo forecast' : stale ? 'Cached forecast' : 'Live forecast';
  if (payload.error || !entries.length) {
    return `<section class="card"><div class="card-title"><h2>Forecast evidence</h2><span class="chip ${payload.error ? 'warn' : 'gray'}">${guiEscape(label)}</span></div><p class="muted small">${payload.error ? `Weather is unavailable: ${guiEscape(payload.error)}` : 'No successful forecast is available yet.'}</p></section>`;
  }
  return `<section class="card"><div class="card-title"><h2>Forecast evidence</h2><span class="chip ${stale ? 'warn' : ''}">${guiEscape(label)} · fetched ${guiClock(payload.fetched_at)}</span></div><p class="muted small" style="margin-bottom:10px">Daily limits and daylight evidence behind the planner. ${stale ? 'This data is stale; the stored values are shown truthfully.' : 'Times use the forecast timezone.'}</p><table class="decision-table"><thead><tr><th>Day</th><th>Temperature</th><th>Precipitation</th><th>Wind</th><th>Daylight</th></tr></thead><tbody>${entries.map(([date, day]) => `<tr><td>${guiDate(date)}</td><td>${day.temp_min_c == null ? '—' : `${guiEscape(day.temp_min_c)} to ${guiEscape(day.temp_max_c)} °C`}</td><td>${day.precip_mm == null ? '—' : `${guiEscape(day.precip_mm)} mm`}${day.snow_cm ? ` · ${guiEscape(day.snow_cm)} cm snow` : ''}</td><td>${day.wind_max_ms == null ? '—' : `${guiEscape(day.wind_max_ms)} m/s`}</td><td>${guiClock(day.sunrise)} – ${guiClock(day.sunset)}</td></tr>`).join('')}</tbody></table></section>`;
}

function guiPlanningSummary() {
  const state = GUI.planner?.state || (guiIsSmart() ? 'idle' : 'idle');
  if (state === 'failed') return '<div class="plan-summary bad"><div><strong>Recalculation failed</strong><small>The previous plan remains visible and is marked cached.</small></div></div>';
  if (state === 'invalid_setup') return '<div class="plan-summary warn"><div><strong>Planning setup is incomplete</strong><small>Add a location and at least one mowing window.</small></div></div>';
  if (state === 'running') return '<div class="plan-summary info" role="status"><div><strong>Recalculating…</strong><small>Fetching weather and evaluating the next seven days.</small></div></div>';
  if (state === 'zero_sessions') return '<div class="plan-summary info"><div><strong>Calculated: no suitable sessions in the next 7 days</strong><small>Each day below shows the measured reason. A zero-session plan is a successful calculation.</small></div></div>';
  const count = GUI.planner?.summary?.session_count || 0;
  const next = GUI.planner?.summary?.next_start_at;
  return `<div class="plan-summary"><div><strong>${count} upcoming session${count === 1 ? '' : 's'} · ${guiDuration(GUI.planner?.summary?.cutting_s)} of mowing</strong><small>${next ? `Next: ${guiDate(next)}, ${guiClock(next)}. ` : ''}Calculated ${guiClock(GUI.planner?.calculated_at)} · ${guiEscape(GUI.planner?.timezone || 'local time')}.</small></div></div>`;
}

function guiPlanningReason(day) {
  return String(day.reason || '').replace(/\s*\[(?:cycle-aware|growth)[^\]]*\]/g, '').trim();
}

function guiPlanningEvidence(day) {
  const detail = day.detail || {};
  const evidence = [];
  const has = key => detail[key] !== null && detail[key] !== undefined;
  const duration = (seconds, label) => {
    if (has(seconds)) evidence.push(`${label} ${guiDuration(detail[seconds])}`);
  };

  if (has('temp_c') && has('min_temp_c')) {
    evidence.push(`Minimum temperature ${Number(detail.temp_c).toFixed(1)}°C (limit ${Number(detail.min_temp_c).toFixed(1)}°C)`);
  }
  if (has('rain_mm') && has('max_rain_mm_h')) {
    evidence.push(`Rain up to ${Number(detail.rain_mm).toFixed(1)} mm/h (limit ${Number(detail.max_rain_mm_h).toFixed(1)} mm/h)`);
  }
  if (has('wind_ms') && has('max_wind_ms')) {
    evidence.push(`Wind up to ${Number(detail.wind_ms).toFixed(1)} m/s (limit ${Number(detail.max_wind_ms).toFixed(1)} m/s)`);
  }
  if (has('available_windows')) evidence.push('No mowing windows configured');
  if (has('session_count') && Number(detail.session_count) > 0) {
    evidence.push(`${detail.session_count} session${Number(detail.session_count) === 1 ? '' : 's'}`);
  }
  duration('scheduled_mowing_s', 'Cutting');
  duration('scheduled_window_s', 'Total window');
  duration('target_s', 'Target');
  duration('mowed_s', 'Mowed');
  duration('backlog_s', 'Mowing owed');
  duration('trigger_s', 'Start from');
  duration('available_s', 'Usable daylight');
  duration('window_s', 'Window');
  duration('session_s', 'Usable session');
  duration('min_session_s', 'Minimum');
  if (!has('scheduled_window_s')) duration('target_window_s', 'Needed window');
  if (has('growth_index')) evidence.push(`Growth index ${Number(detail.growth_index).toFixed(2)}`);
  if (has('min_interval_days')) evidence.push(`Minimum interval ${detail.min_interval_days} days`);
  if (has('last_mow_date')) evidence.push(`Last cut ${guiDate(detail.last_mow_date)}`);
  if (detail.heat_stress === true) evidence.push('Extended by heat protection');
  if (has('window_start') && has('window_end')) evidence.push(`Window ${detail.window_start}–${detail.window_end}`);
  if (has('ended_at')) evidence.push(`Ended ${guiClock(detail.ended_at)}`);
  if (has('sunrise')) evidence.push(`Sunrise ${guiClock(detail.sunrise)}`);
  if (has('sunset')) evidence.push(`Sunset ${guiClock(detail.sunset)}`);
  if (has('dew_clear_at')) evidence.push(`Grass dry ${guiClock(detail.dew_clear_at)}`);
  if (has('temp_max_c') && has('threshold_c')) {
    evidence.push(`Maximum ${Number(detail.temp_max_c).toFixed(1)}°C · limit ${Number(detail.threshold_c).toFixed(1)}°C`);
  }
  if (has('no_mow_start') && has('no_mow_end')) evidence.push(`No-mow period ${detail.no_mow_start}–${detail.no_mow_end}`);
  return evidence.join(' · ');
}

function guiPlanningHourlyDetails(day) {
  const failures = Array.isArray(day.detail?.weather_failures)
    ? day.detail.weather_failures : [];
  if (!failures.length) return '';

  const rows = failures.map(failure => {
    const measurements = [];
    if (failure.rain_mm != null) measurements.push(`Rain ${Number(failure.rain_mm).toFixed(1)} mm/h`);
    if (failure.temp_c != null) measurements.push(`Temperature ${Number(failure.temp_c).toFixed(1)}°C`);
    if (failure.wind_ms != null) measurements.push(`Wind ${Number(failure.wind_ms).toFixed(1)} m/s`);
    const time = failure.at ? guiClock(failure.at) : 'Time unavailable';
    const datetime = failure.at ? ` datetime="${guiEscape(failure.at)}"` : '';
    return `<li><time${datetime}>${guiEscape(time)}</time>${measurements.length ? ` · ${measurements.map(guiEscape).join(' · ')}` : ''}</li>`;
  }).join('');
  const count = failures.length;
  return `<details class="plan-weather-details"><summary>Hourly details (${count} period${count === 1 ? '' : 's'})</summary><ul>${rows}</ul></details>`;
}

function guiPlanningSelectedDay(days) {
  const selected = days.find(day => String(day.date) === String(GUI.selectedPlanDate));
  if (selected) return selected;

  const nextStart = GUI.planner?.summary?.next_start_at;
  const nextDate = typeof nextStart === 'string' ? nextStart.slice(0, 10) : null;
  const initial = days.find(day => day.date === nextDate)
    || days.find(day => Array.isArray(day.sessions) && day.sessions.length)
    || days[0]
    || null;
  GUI.selectedPlanDate = initial?.date ?? null;
  return initial;
}

function guiPlanningDayDetail(day) {
  if (!day) return '';

  const detail = day.detail || {};
  const sessions = Array.isArray(day.sessions) ? day.sessions : [];
  const decision = guiDecision(day);
  const date = new Date(`${day.date}T12:00:00`);
  const title = Number.isNaN(date.valueOf())
    ? guiDate(day.date)
    : date.toLocaleDateString([], { weekday: 'long', month: 'long', day: 'numeric' });
  const rows = [
    `<dt>Decision</dt><dd><span class="tag ${guiEscape(decision.className)}">${guiIcon(decision.icon)}${guiEscape(decision.label)}</span></dd>`,
  ];
  const addRow = (label, value) => {
    if (value !== null && value !== undefined && value !== '') {
      rows.push(`<dt>${guiEscape(label)}</dt><dd>${guiEscape(value)}</dd>`);
    }
  };
  const hasNumber = value => value !== null && value !== undefined && value !== ''
    && Number.isFinite(Number(value));
  const total = (detailKey, sessionKey) => {
    if (hasNumber(detail[detailKey])) return Number(detail[detailKey]);
    if (sessions.length && sessions.every(session => hasNumber(session[sessionKey]))) {
      return sessions.reduce((sum, session) => sum + Number(session[sessionKey]), 0);
    }
    return null;
  };

  if (sessions.length) {
    sessions.forEach((session, index) => {
      const label = sessions.length > 1 ? `Session ${index + 1}` : 'Session';
      addRow(label, `${guiClock(session.start_at)} – ${guiClock(session.end_at)}`);
    });
    addRow('Mowing', guiDuration(total('scheduled_mowing_s', 'mowing_s')));
    addRow('Total window', guiDuration(total('scheduled_window_s', 'window_s')));
  } else {
    addRow('Session', 'No session planned');
  }

  const forecast = GUI.forecast?.daily?.[day.date] || {};
  const forecastParts = [];
  if (hasNumber(forecast.temp_max_c) && hasNumber(forecast.temp_min_c)) {
    forecastParts.push(`High ${Number(forecast.temp_max_c).toFixed(1)}°C / low ${Number(forecast.temp_min_c).toFixed(1)}°C`);
  } else if (hasNumber(forecast.temp_max_c) || hasNumber(forecast.temp_min_c)) {
    const temperature = hasNumber(forecast.temp_max_c) ? forecast.temp_max_c : forecast.temp_min_c;
    forecastParts.push(`Temperature ${Number(temperature).toFixed(1)}°C`);
  }
  if (hasNumber(forecast.precip_mm)) forecastParts.push(`Precipitation ${Number(forecast.precip_mm).toFixed(1)} mm`);
  if (hasNumber(forecast.snow_cm) && Number(forecast.snow_cm) > 0) {
    forecastParts.push(`Snow ${Number(forecast.snow_cm).toFixed(1)} cm`);
  }
  if (hasNumber(forecast.wind_max_ms)) forecastParts.push(`Wind up to ${Number(forecast.wind_max_ms).toFixed(1)} m/s`);
  addRow(
    'Forecast',
    forecastParts.length
      ? forecastParts.join(' · ')
      : GUI.forecast?.error ? `Unavailable: ${GUI.forecast.error}` : 'No daily forecast available',
  );

  if (forecast.sunrise || forecast.sunset) {
    addRow(
      'Daylight',
      `${guiClockInTimezone(forecast.sunrise, GUI.forecast?.timezone)} – ${guiClockInTimezone(forecast.sunset, GUI.forecast?.timezone)}`,
    );
  }

  const config = GUI.config || {};
  const thresholds = [];
  if (hasNumber(config.min_temp_celsius)) thresholds.push(`Min ${Number(config.min_temp_celsius).toFixed(1)}°C`);
  if (hasNumber(config.max_rain_mm_h)) thresholds.push(`Max rain ${Number(config.max_rain_mm_h).toFixed(1)} mm/h`);
  if (hasNumber(config.max_wind_speed_ms)) thresholds.push(`Max wind ${Number(config.max_wind_speed_ms).toFixed(1)} m/s`);
  if (thresholds.length) addRow('Thresholds', thresholds.join(' · '));

  const lawn = [];
  if (config.adaptive_enabled) {
    lawn.push('Adaptive growth');
    if (hasNumber(detail.backlog_s)) lawn.push(`${guiDuration(detail.backlog_s)} mowing owed`);
    if (hasNumber(detail.growth_index)) lawn.push(`Growth index ${Number(detail.growth_index).toFixed(2)}`);
    if (hasNumber(config.adaptive_session_hours)) {
      lawn.push(`${guiDuration(Number(config.adaptive_session_hours) * 3600)} per session at peak`);
    }
    if (hasNumber(config.adaptive_peak_interval_days)) {
      lawn.push(`every ${config.adaptive_peak_interval_days} days at peak`);
    }
  } else {
    if (hasNumber(config.target_hours_per_day)) {
      lawn.push(`Fixed target ${guiDuration(Number(config.target_hours_per_day) * 3600)} per mowing day`);
    }
    if (hasNumber(config.mowing_interval_days)) lawn.push(`every ${config.mowing_interval_days} days`);
  }
  if (lawn.length) addRow('Lawn', lawn.join(' · '));

  const reason = guiPlanningReason(day);
  const reasonMarkup = reason ? `<p class="muted small" style="margin-bottom:10px">${guiEscape(reason)}</p>` : '';
  return `<section class="card detail-panel" id="planning-day-detail" role="region" aria-labelledby="planning-day-detail-title"><div class="card-title"><h2 id="planning-day-detail-title">${guiEscape(title)}</h2></div>${reasonMarkup}<dl class="kv">${rows.join('')}</dl><div id="planning-day-phases">${guiPlanningSessionPhases(day)}</div>${guiPlanningHourlyDetails(day)}</section>`;
}

function guiPlannedSessionWindowSeconds(session) {
  const windowSeconds = Number(session.window_s);
  if (Number.isFinite(windowSeconds) && windowSeconds > 0) return windowSeconds;

  const start = Date.parse(session.start_at || '');
  const end = Date.parse(session.end_at || '');
  return Number.isFinite(start) && Number.isFinite(end) && end > start
    ? (end - start) / 1000 : null;
}

function guiPlanPhaseEstimateKey(day, session, windowSeconds) {
  const planVersion = GUI.planner?.last_run || GUI.planner?.calculated_at || '';
  return [planVersion, day.date, session.start_at || '', Math.round(windowSeconds)].join('|');
}

function guiPlanningSessionPhases(day) {
  const sessions = Array.isArray(day.sessions) ? day.sessions : [];
  if (!sessions.length) return '';

  const colors = { mowing: 'var(--green)', charging: 'var(--blue)', searching: '#c89a1a' };
  const sourceNames = {
    samples: 'recorded samples',
    statistics: 'mower statistics',
    insufficient_data: 'available history',
  };
  const phaseRows = sessions.map((session, index) => {
    const windowSeconds = guiPlannedSessionWindowSeconds(session);
    const supported = Number.isFinite(windowSeconds) && windowSeconds >= 900 && windowSeconds <= 43200;
    const key = supported ? guiPlanPhaseEstimateKey(day, session, windowSeconds) : null;
    const estimate = key ? GUI.planPhaseEstimates[key] : null;
    const heading = sessions.length > 1
      ? `<h4>Session ${index + 1} · ${guiClock(session.start_at)} – ${guiClock(session.end_at)}</h4>`
      : '';
    let content;

    if (!guiMowerConnected()) {
      content = '<p class="small muted">Connect to the mower to estimate these phases.</p>';
    } else if (!supported) {
      content = '<p class="small muted">A phase estimate needs a session window between 15 minutes and 12 hours.</p>';
    } else if (!estimate || estimate.status === 'loading') {
      content = '<p class="small muted" role="status">Estimating phases from mower history…</p>';
    } else if (estimate.error) {
      content = `<p class="small muted">Phase estimate unavailable: ${guiEscape(estimate.error)}</p>`;
    } else if (!estimate.result?.projection) {
      const source = sourceNames[estimate.result?.data_source] || estimate.result?.data_source || 'available history';
      content = `<p class="small muted">Not enough observed data for a phase estimate. Source: ${guiEscape(source)}.</p>`;
    } else {
      const result = estimate.result;
      const projection = result.projection;
      const segments = Array.isArray(projection.segments) ? projection.segments : [];
      const durationSeconds = Number(projection.duration_hours || windowSeconds / 3600) * 3600;
      const phaseDescription = segments
        .map(segment => `${segment.kind} ${guiDuration(segment.duration_s)}`)
        .join(', ');
      const timeline = segments.length
        ? `<div class="timeline plan-phase-timeline" role="img" aria-label="Estimated phases: ${guiEscape(phaseDescription)}">${segments.map(segment => `<span style="width:${Math.max(0, Number(segment.duration_s) / Math.max(1, durationSeconds) * 100)}%;background:${colors[segment.kind] || '#6b756f'}" title="${guiEscape(segment.kind)} ${guiDuration(segment.duration_s)}"></span>`).join('')}</div>`
        : '<p class="small muted">No phase timeline is available.</p>';
      const samples = Number(result.sample_count || 0);
      const evidence = `Estimate from ${sourceNames[result.data_source] || result.data_source || 'mower history'}${samples ? ` · ${samples} sample${samples === 1 ? '' : 's'}` : ''}. Actual phase timing may vary.`;
      const hours = value => Number.isFinite(Number(value)) ? `${Number(value).toFixed(2)} h` : '—';
      const stops = Number.isFinite(Number(projection.estimated_charge_stops))
        ? String(Number(projection.estimated_charge_stops)) : '—';
      content = `<div class="metrics plan-phase-metrics"><div class="metric"><h3>Estimated mowing</h3><strong>${hours(projection.estimated_mowing_hours)}</strong></div><div class="metric"><h3>Charging</h3><strong>${hours(projection.estimated_charging_hours)}</strong></div><div class="metric"><h3>Searching</h3><strong>${hours(projection.estimated_searching_hours)}</strong></div><div class="metric"><h3>Charge stops</h3><strong>${guiEscape(stops)}</strong></div></div>${timeline}<div class="legend plan-phase-legend"><span><i class="phase-swatch mowing" aria-hidden="true"></i>Mowing</span><span><i class="phase-swatch charging" aria-hidden="true"></i>Charging</span><span><i class="phase-swatch searching" aria-hidden="true"></i>Searching</span></div><p class="small muted">${guiEscape(evidence)}</p>`;
    }

    return `<div class="plan-phase-session">${heading}${content}</div>`;
  }).join('');

  return `<section class="plan-phase-details" aria-labelledby="planning-phase-title"><h3 id="planning-phase-title">Estimated phases</h3>${phaseRows}</section>`;
}

function guiEnsurePlanPhaseEstimates(day) {
  const sessions = Array.isArray(day?.sessions) ? day.sessions : [];
  if (!sessions.length || !guiMowerConnected()) return;

  const pending = [];
  sessions.forEach(session => {
    const windowSeconds = guiPlannedSessionWindowSeconds(session);
    if (!Number.isFinite(windowSeconds) || windowSeconds < 900 || windowSeconds > 43200) return;
    const key = guiPlanPhaseEstimateKey(day, session, windowSeconds);
    if (GUI.planPhaseEstimates[key]) return;
    GUI.planPhaseEstimates[key] = { status: 'loading' };
    pending.push({ key, windowSeconds });
  });
  if (!pending.length) return;

  void (async () => {
    for (const item of pending) {
      try {
        const durationHours = (item.windowSeconds / 3600).toFixed(4);
        const result = await guiApi(`/api/runtime_estimate?duration_hours=${durationHours}`);
        GUI.planPhaseEstimates[item.key] = { status: 'ready', result };
      } catch (error) {
        GUI.planPhaseEstimates[item.key] = {
          status: 'error',
          error: guiErrorDetail(error.payload || error),
        };
      }
    }

    const route = guiRoute();
    if (route.view !== 'planning' || (route.sub && route.sub !== 'week')
      || GUI.selectedPlanDate !== day.date) return;
    const currentDay = (GUI.planner?.days || []).find(item => item.date === day.date);
    const phaseRegion = document.getElementById('planning-day-phases');
    if (currentDay && phaseRegion) {
      phaseRegion.innerHTML = guiPlanningSessionPhases(currentDay);
    }
  })();
}

function guiPlanningWeek() {
  if (GUI.winter?.winter_mode === true) {
    return '<div class="empty"><h2>Planning is paused for winter</h2><p>No weather-aware plan is active.</p></div>';
  }
  if (!guiIsSmart()) {
    return '<div class="empty"><h2>No Smart plan to show</h2><p>Classic mode follows the mower\'s schedule.</p><a class="text-link" href="#planning/calendar">View mower schedule</a></div>';
  }
  const days = GUI.planner?.days || [];
  const selectedDay = guiPlanningSelectedDay(days);
  const cards = days.map(day => {
    const decision = guiDecision(day);
    const sessions = Array.isArray(day.sessions) ? day.sessions : [];
    const selected = day.date === selectedDay?.date;
    const date = new Date(`${day.date}T12:00:00`);
    const weekday = Number.isNaN(date.valueOf()) ? '' : date.toLocaleDateString([], { weekday: 'short' });
    const label = Number.isNaN(date.valueOf()) ? day.date : date.getDate();
    const body = sessions.length
      ? `<div class="slots">${sessions.map(session => `<div class="slot"><strong>${guiClock(session.start_at)} – ${guiClock(session.end_at)}</strong>${guiDuration(session.mowing_s)} mowing</div>`).join('')}</div>`
      : `<div class="noslot">${guiIcon(decision.icon)}<span>No session</span></div>`;
    return `<div class="week-day ${selected ? 'selected' : ''}"><button type="button" data-action="select-plan-day" data-arg="${guiEscape(day.date)}" aria-label="${guiEscape(guiDate(day.date))}" aria-pressed="${selected}" aria-controls="planning-day-detail"><span class="week-date"><span>${guiEscape(weekday)}</span><strong>${guiEscape(label)}</strong></span>${body}</button></div>`;
  }).join('');
  const table = days.map(day => {
    const decision = guiDecision(day);
    const evidence = guiPlanningEvidence(day);
    return `<tr><td>${guiEscape(guiDate(day.date))}</td><td><span class="tag ${decision.className}">${guiIcon(decision.icon)}${guiEscape(decision.label)}</span></td><td>${guiEscape(guiPlanningReason(day))}${evidence ? `<small class="plan-evidence">${guiEscape(evidence)}</small>` : ''}${guiPlanningHourlyDetails(day)}</td></tr>`;
  }).join('');
  if (!days.length) {
    return '<div class="empty"><h2>No plan is available</h2><p>Run the planner after completing the location and window setup.</p><button class="button primary" data-action="recalculate">Calculate plan</button></div>';
  }
  return `${guiPlanningSummary()}<div class="week-grid" role="group" aria-label="Next seven days">${cards}</div>${guiPlanningDayDetail(selectedDay)}<section class="card"><div class="card-title"><h2>Why this plan?</h2><span class="subtitle">Weather, growth, windows and protections</span></div><table class="decision-table"><thead><tr><th>Day</th><th>Decision</th><th>Reason</th></tr></thead><tbody>${table}</tbody></table></section>${guiPlanningForecast()}`;
}

function guiRulesDirty() {
  return Boolean(GUI.config && GUI.savedConfig && JSON.stringify(GUI.config) !== JSON.stringify(GUI.savedConfig));
}

function guiRuleError(key) {
  const message = GUI.ruleErrors?.[key];
  return message ? `<span class="error" id="rule-${key}-error">${guiEscape(message)}</span>` : '';
}

function guiRuleField(label, key, options = {}) {
  const value = GUI.config?.[key] ?? options.defaultValue ?? '';
  const error = GUI.ruleErrors?.[key];
  const attributes = [
    options.type || 'number', options.min, options.max, options.step,
  ];
  return `<label class="field">${label}${options.unit ? ` (${options.unit})` : ''}<input type="${options.type || 'number'}" value="${guiEscape(value)}" data-config="${key}" ${attributes[1] == null ? '' : `min="${attributes[1]}"`} ${attributes[2] == null ? '' : `max="${attributes[2]}"`} ${attributes[3] == null ? '' : `step="${attributes[3]}"`} ${error ? `aria-invalid="true" aria-describedby="rule-${key}-error"` : ''}>${options.hint ? `<span class="hint">${guiEscape(options.hint)}</span>` : ''}${guiRuleError(key)}</label>`;
}

function guiRuleCheck(label, key, hint = '') {
  return `<label class="check"><input type="checkbox" data-config="${key}" ${GUI.config?.[key] ? 'checked' : ''}><span>${label}${hint ? `<small>${hint}</small>` : ''}</span></label>`;
}

function guiHourOptions(selected, endHour = false) {
  const first = endHour ? 1 : 0;
  const last = endHour ? 24 : 23;
  return Array.from({ length: last - first + 1 }, (_, index) => first + index)
    .map(hour => `<option value="${hour}" ${Number(selected) === hour ? 'selected' : ''}>${String(hour).padStart(2, '0')}:00</option>`)
    .join('');
}

function guiWindowRows() {
  const windows = GUI.config?.available_windows || [];
  return Array.from({ length: 7 }, (_, day) => {
    const entries = windows.map((window, index) => ({ window, index }))
      .filter(({ window }) => Number(window.day) === day);
    const dateName = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday'][day];
    const rows = entries.map(({ window, index }, position) => `<div class="win-row"><select aria-label="${dateName} window ${position + 1} start" data-window-index="${index}" data-window-field="start_hour" ${GUI.ruleErrors?.[`window-${index}`] ? 'aria-invalid="true"' : ''}>${guiHourOptions(window.start_hour)}</select><span aria-hidden="true">to</span><select aria-label="${dateName} window ${position + 1} end" data-window-index="${index}" data-window-field="end_hour" ${GUI.ruleErrors?.[`window-${index}`] ? 'aria-invalid="true"' : ''}>${guiHourOptions(window.end_hour, true)}</select><button type="button" class="button small icon-button" data-action="window-remove" data-index="${index}" aria-label="Remove ${dateName} window ${position + 1}" title="Remove ${dateName} window">×</button>${guiRuleError(`window-${index}`)}</div>`).join('');
    return `<div class="win-day" role="group" aria-label="${dateName}"><div class="win-name">${dateName}</div><div class="win-rows">${rows || '<span class="muted">No mowing</span>'}</div><button type="button" class="button small" data-action="window-add" data-day="${day}" aria-label="Add a window on ${dateName}">Add window</button></div>`;
  }).join('');
}

function guiValidateRules() {
  const config = GUI.config || {};
  const windows = Array.isArray(config.available_windows) ? config.available_windows : [];
  const errors = {};
  if (!windows.length) errors.available_windows = 'Add at least one mowing window.';
  windows.forEach((window, index) => {
    if (Number(window.end_hour) <= Number(window.start_hour)) errors[`window-${index}`] = 'The end must be after the start.';
    const overlaps = windows.some((other, otherIndex) => otherIndex !== index && Number(other.day) === Number(window.day)
      && Number(window.start_hour) < Number(other.end_hour) && Number(other.start_hour) < Number(window.end_hour));
    if (overlaps) errors[`window-${index}`] = 'Windows on the same day cannot overlap.';
  });
  if (!(Number(config.min_duration_minutes) >= 15 && Number(config.min_duration_minutes) <= 720)) errors.min_duration_minutes = 'Enter 15 to 720 minutes.';
  if (!(Number(config.max_duration_minutes) >= 15 && Number(config.max_duration_minutes) <= 720)) errors.max_duration_minutes = 'Enter 15 to 720 minutes.';
  if (Number(config.min_duration_minutes) > Number(config.max_duration_minutes)) errors.min_duration_minutes = 'Shortest cannot be longer than longest.';
  if (!(Number(config.target_hours_per_day) >= 0.25 && Number(config.target_hours_per_day) <= 12)) errors.target_hours_per_day = 'Enter 0.25 to 12 hours.';
  if (!(Number(config.mowing_interval_days) >= 1 && Number(config.mowing_interval_days) <= 14)) errors.mowing_interval_days = 'Enter 1 to 14 days.';
  if (!(Number(config.min_temp_celsius) >= -10 && Number(config.min_temp_celsius) <= 30)) errors.min_temp_celsius = 'Enter -10 to 30 °C.';
  if (Number(config.max_rain_mm_h) < 0) errors.max_rain_mm_h = 'Cannot be negative.';
  if (Number(config.max_wind_speed_ms) < 0) errors.max_wind_speed_ms = 'Cannot be negative.';
  if (config.adaptive_enabled && !(Number(config.adaptive_session_hours) > 0 && Number(config.adaptive_session_hours) <= 12)) errors.adaptive_session_hours = 'Enter 0.25 to 12 hours.';
  if (config.adaptive_enabled && !(Number(config.adaptive_peak_interval_days) >= 1 && Number(config.adaptive_peak_interval_days) <= 14)) errors.adaptive_peak_interval_days = 'Enter 1 to 14 days.';
  if (config.dew_avoidance_enabled && !(Number(config.dew_avoidance_hours_after_sunrise) >= 0.25 && Number(config.dew_avoidance_hours_after_sunrise) <= 4)) errors.dew_avoidance_hours_after_sunrise = 'Enter 0.25 to 4 hours.';
  if (config.watchdog_enabled && Number(config.watchdog_interval_minutes) < 1) errors.watchdog_interval_minutes = 'Enter at least 1 minute.';
  if (!(Number(config.replan_interval_hours) >= 1 && Number(config.replan_interval_hours) <= 168)) errors.replan_interval_hours = 'Enter 1 to 168 hours.';
  return errors;
}

function guiValidateWatchdogRules() {
  const config = GUI.config || {};
  const errors = {};
  if (Number(config.max_rain_mm_h) < 0) errors.max_rain_mm_h = 'Cannot be negative.';
  if (Number(config.max_wind_speed_ms) < 0) errors.max_wind_speed_ms = 'Cannot be negative.';
  if (config.watchdog_enabled && !(Number(config.watchdog_interval_minutes) >= 1 && Number(config.watchdog_interval_minutes) <= 120)) {
    errors.watchdog_interval_minutes = 'Enter 1 to 120 minutes.';
  }
  if (!(Number(config.watchdog_dry_delay_minutes) >= 0 && Number(config.watchdog_dry_delay_minutes) <= 360)) {
    errors.watchdog_dry_delay_minutes = 'Enter 0 to 360 minutes.';
  }
  return errors;
}

function guiPlanningWeatherLimits(classicMode = false) {
  const fields = classicMode
    ? `${guiRuleField('Maximum rain', 'max_rain_mm_h', { unit: 'mm/h', min: 0, step: 0.1, defaultValue: 0.5 })}${guiRuleField('Maximum wind', 'max_wind_speed_ms', { unit: 'm/s', min: 0, step: 0.5, defaultValue: 10 })}`
    : `${guiRuleField('Minimum temperature', 'min_temp_celsius', { unit: '°C', min: -10, max: 30, step: 0.5, defaultValue: 5 })}${guiRuleField('Maximum rain', 'max_rain_mm_h', { unit: 'mm/h', min: 0, step: 0.1, defaultValue: 0.5 })}${guiRuleField('Maximum wind', 'max_wind_speed_ms', { unit: 'm/s', min: 0, step: 0.5, defaultValue: 10 })}${guiRuleField('Delay after rain', 'rain_delay_minutes', { unit: 'min', min: 0, step: 1, defaultValue: 0 })}`;
  const description = classicMode
    ? 'The watchdog parks for rain or wind above these limits. Thunderstorms also trigger a park.'
    : 'Mowing sessions must meet every limit. The watchdog uses the rain and wind limits.';
  return `<div class="card"><h3>Weather limits</h3><p class="muted small" style="margin-bottom:10px">${description}</p><div class="field-grid">${fields}</div></div>`;
}

function guiWatchdogSettings(classicMode = false) {
  const config = GUI.config || {};
  return `<div class="card"><h3>Weather watchdog</h3>${guiRuleCheck('Park the mower during bad weather', 'watchdog_enabled', 'Checks current conditions during an active mowing session.')}${config.watchdog_enabled ? `<div class="subopts"><div class="field-grid">${guiRuleField('Check every', 'watchdog_interval_minutes', { unit: 'min', min: 1, max: 120, step: 1, defaultValue: 5 })}${guiRuleField('Drying delay after weather clears', 'watchdog_dry_delay_minutes', { unit: 'min', min: 0, max: 360, step: 1, defaultValue: 0 })}</div></div>` : ''}${classicMode ? '<p class="muted small">In Classic mode, the mower returns to its schedule after the drying delay and resumes only when a scheduled window is open.</p>' : ''}</div>`;
}

function guiWatchdogStatusCard() {
  const watchdog = GUI.watchdog || {};
  const enabled = GUI.config?.watchdog_enabled === true;
  const state = GUI_WATCHDOG[watchdog.state] || (enabled ? 'Status unavailable' : GUI_WATCHDOG.disabled);
  const offlineNote = enabled && !guiMowerConnected()
    ? `<div class="banner warn" role="status"><div class="grow"><strong>${GUI.connection ? 'Mower disconnected.' : 'Connection status unavailable.'}</strong> The watchdog cannot send park or resume commands until the mower is connected.</div></div>`
    : '';
  const checkedAt = watchdog.last_check
    ? `${guiDate(watchdog.last_check)} · ${guiClock(watchdog.last_check)}` : 'Not checked yet';
  const nextAction = watchdog.next_action_at
    ? `${guiDate(watchdog.next_action_at)} · ${guiClock(watchdog.next_action_at)}` : '—';
  const weather = watchdog.last_weather;
  const observation = weather
    ? `${weather.description || 'Current conditions'} · ${guiFormatNumber(weather.rain_mm)} mm/h rain · ${guiFormatNumber(weather.wind_ms)} m/s wind`
    : watchdog.last_status || (enabled ? 'Waiting for the first weather check.' : 'Watchdog is disabled.');
  const stateClass = watchdog.state === 'weather_hold' ? 'warn' : watchdog.state === 'unavailable' ? 'bad' : '';
  return `${offlineNote}<div class="card"><div class="card-title"><h2>Watchdog status</h2><span class="tag ${stateClass}">${guiEscape(state)}</span></div><p>${guiEscape(observation)}</p><dl class="kv"><dt>Last check</dt><dd>${guiEscape(checkedAt)}</dd><dt>Next action</dt><dd>${guiEscape(nextAction)}</dd></dl></div>`;
}

function guiPlanningRules() {
  const config = GUI.config || {};
  const adaptive = Boolean(config.adaptive_enabled);
  const dirty = guiRulesDirty();
  const windowError = GUI.ruleErrors?.available_windows
    ? `<p class="error" role="alert">${guiEscape(GUI.ruleErrors.available_windows)}</p>` : '';
  return `<div class="card-title"><h2>Rules &amp; windows</h2><span class="chip ${dirty ? 'warn' : 'ok'}" id="rules-chip" role="status">${dirty ? 'Unsaved changes' : 'Saved'}</span></div>
    <div class="card"><h3>Mowing windows (local time)</h3><p class="muted small" style="margin:4px 0 12px">Add several windows per day. The planner fills them in order until the daily mowing target is met. A day without a window gets no mowing.</p>${windowError}<div class="win-list">${guiWindowRows()}</div></div>
    <div class="card"><h3>Mowing model</h3><label class="field" style="max-width:340px">Plan sessions by<select data-config="adaptive_enabled"><option value="false" ${adaptive ? '' : 'selected'}>Fixed target and interval</option><option value="true" ${adaptive ? 'selected' : ''}>Adaptive lawn growth</option></select></label><div class="field-grid" style="margin-top:14px">${adaptive ? `${guiRuleField('Session length at peak growth', 'adaptive_session_hours', { unit: 'h', min: 0.25, max: 12, step: 0.25, defaultValue: 3 })}${guiRuleField('Days between sessions at peak', 'adaptive_peak_interval_days', { unit: 'days', min: 1, max: 14, step: 1, defaultValue: 2 })}${guiRuleField('Soil water capacity', 'adaptive_soil_capacity_mm', { unit: 'mm', min: 1, step: 1, defaultValue: 40 })}` : `${guiRuleField('Target mowing per day', 'target_hours_per_day', { unit: 'h', min: 0.25, max: 12, step: 0.25, defaultValue: 2 })}${guiRuleField('Mowing interval', 'mowing_interval_days', { unit: 'days', min: 1, max: 14, step: 1, defaultValue: 2 })}`} ${guiRuleField('Shortest session', 'min_duration_minutes', { unit: 'min', min: 15, max: 720, step: 1, defaultValue: 30 })}${guiRuleField('Longest session', 'max_duration_minutes', { unit: 'min', min: 15, max: 720, step: 1, defaultValue: 180 })}</div>${adaptive ? '' : '<p class="muted small" style="margin-top:8px">Lawn growth remains visible as information while adaptive mowing is off.</p>'}</div>
    ${guiPlanningWeatherLimits()}
    <div class="card"><h3>Protections</h3>${guiRuleCheck('Daylight-only mowing', 'hedgehog_protection', 'Protects nocturnal garden wildlife as well as meeting the daylight rule.')}${guiRuleCheck('Avoid morning dew', 'dew_avoidance_enabled', 'Waits for the lawn to dry after sunrise.')}${config.dew_avoidance_enabled ? `<div class="subopts">${guiRuleCheck('Estimate delay from the forecast', 'dew_avoidance_auto')}<div class="field-grid">${guiRuleField(config.dew_avoidance_auto ? 'Longest delay after sunrise' : 'Delay after sunrise', 'dew_avoidance_hours_after_sunrise', { unit: 'h', min: 0.25, max: 4, step: 0.25, defaultValue: 2 })}</div></div>` : ''}${guiRuleCheck('Heat-stress protection', 'heat_stress_protection', 'Avoids mowing in the hottest part of hot days.')}${config.heat_stress_protection ? `<div class="subopts field-grid">${guiRuleField('No mowing above', 'heat_stress_temp_celsius', { unit: '°C', min: 20, max: 45, step: 0.5, defaultValue: 28 })}${guiRuleField('No-mow hours begin', 'heat_stress_no_mow_start_hour', { unit: 'hour', min: 0, max: 23, step: 1, defaultValue: 11 })}${guiRuleField('No-mow hours end', 'heat_stress_no_mow_end_hour', { unit: 'hour', min: 1, max: 24, step: 1, defaultValue: 17 })}${guiRuleField('Minimum days between mows', 'heat_stress_interval_days', { unit: 'days', min: 1, max: 14, step: 1, defaultValue: 2 })}</div>` : ''}</div>
    ${guiWatchdogSettings()}
    <div class="card"><h3>Replanning</h3><div class="field-grid">${guiRuleField('Replan every', 'replan_interval_hours', { unit: 'h', min: 1, max: 168, step: 0.5, defaultValue: 6 })}${guiRuleField('Daily replan time', 'replan_time', { type: 'time', defaultValue: '' })}</div></div>
    <div class="actions"><button class="button primary" data-action="rules-save" ${dirty && !GUI.savingRules ? '' : 'disabled'}>${GUI.savingRules ? 'Saving…' : 'Save rules'}</button><button class="button" data-action="rules-save-recalc" ${dirty && !GUI.savingRules ? '' : 'disabled'}>${GUI.recalculating ? 'Recalculating…' : 'Save & recalculate'}</button><button class="button" data-action="rules-discard" ${dirty && !GUI.savingRules ? '' : 'disabled'}>Discard changes</button></div>${guiSmartCalendarStatus()}`;
}

function guiPlanningWatchdog() {
  const dirty = guiRulesDirty();
  return `${guiWatchdogStatusCard()}${guiPlanningWeatherLimits(true)}${guiWatchdogSettings(true)}<p class="small muted">Watchdog settings can be saved while offline. Weather checks may continue, but parking and resuming require a mower connection.</p><div class="actions"><button class="button primary" data-action="rules-save" ${dirty && !GUI.savingRules ? '' : 'disabled'}>${GUI.savingRules ? 'Saving…' : 'Save watchdog settings'}</button><button class="button" data-action="rules-discard" ${dirty && !GUI.savingRules ? '' : 'disabled'}>Discard changes</button></div>`;
}

function guiScheduleDirty() {
  return Boolean(GUI.scheduleDraft && GUI.schedule && JSON.stringify(GUI.scheduleDraft) !== JSON.stringify(GUI.schedule.tasks || []));
}

function guiScheduleIsLive() {
  return Boolean(GUI.schedule && GUI.scheduleSource === 'live' && guiMowerConnected());
}

function guiScheduleCanEdit() {
  return !guiIsSmart() && guiScheduleIsLive() && !GUI.scheduleSaving;
}

function guiScheduleSourceLabel() {
  if (!GUI.schedule) return 'Unavailable';
  return guiScheduleIsLive() ? 'Live from mower' : 'Last known';
}

function guiScheduleReadDetail() {
  if (!GUI.schedule) {
    if (GUI.scheduleError) return `Calendar unavailable: ${GUI.scheduleError}`;
    return guiMowerConnected()
      ? 'No schedule data is available from the mower.'
      : 'Connect to the mower to read its schedule.';
  }
  const timestamp = GUI.scheduleFetchedAt
    ? ` Last read ${guiDate(GUI.scheduleFetchedAt)} at ${guiClock(GUI.scheduleFetchedAt)}.` : '';
  if (guiScheduleIsLive()) return `Read directly from the connected mower.${timestamp}`;
  return `Showing the last known calendar.${timestamp} ${GUI.scheduleError || 'Connect to refresh or edit it.'}`;
}

function guiScheduleBackupSummary() {
  if (GUI.scheduleBackupError) return `Backup status unavailable: ${GUI.scheduleBackupError}`;
  if (!GUI.scheduleBackup) return 'No saved calendar backup is available.';
  const backup = GUI.scheduleBackup;
  const taskCount = Number(backup.task_count || 0);
  const savedAt = backup.taken_at
    ? ` · saved ${guiDate(backup.taken_at)} at ${guiClock(backup.taken_at)}` : '';
  return `${taskCount} saved task${taskCount === 1 ? '' : 's'}${savedAt}.`;
}

function guiScheduleBackupCard(canRestore) {
  const backup = GUI.scheduleBackup;
  const restore = backup?.backup_id
    ? `<div class="actions"><button class="button" data-action="schedule-restore" ${canRestore ? '' : 'disabled'}>Restore saved calendar…</button></div>${canRestore ? '' : '<p class="small muted">Connect to the mower and refresh its calendar before restoring.</p>'}`
    : '';
  return `<div class="card"><h3>Saved calendar backup</h3><p class="small muted">${guiEscape(guiScheduleBackupSummary())}</p>${restore}</div>`;
}

function guiCanSwitchMode() {
  return guiMowerConnected() && !GUI.savingRules && !GUI.scheduleSaving
    && !guiRulesDirty() && !guiScheduleDirty();
}

function guiModeSwitchBlockedReason() {
  if (!guiMowerConnected()) return 'Connect to the mower to change control modes.';
  if (GUI.savingRules || GUI.scheduleSaving) return 'Wait for the current save to finish.';
  if (guiRulesDirty() || guiScheduleDirty()) return 'Save or discard changes before switching modes.';
  return '';
}

function guiSmartCalendarStatus() {
  const live = guiScheduleIsLive();
  const status = !GUI.schedule
    ? 'Calendar status unavailable.'
    : live
      ? GUI.schedule.placeholder
        ? 'Planner placeholder verified on the connected mower.'
        : 'Schedule read directly from the mower; Smart planning currently controls it.'
      : `Last known: ${guiScheduleReadDetail()}`;
  return `<div class="card"><div class="card-title"><h3>Mower schedule &amp; recovery</h3><span class="chip ${live ? 'ok' : 'warn'}">${guiEscape(guiScheduleSourceLabel())}</span></div><p>${guiEscape(status)} ${GUI.scheduleError ? guiEscape(GUI.scheduleError) : ''}</p><p class="small muted"><strong>Backup:</strong> ${guiEscape(guiScheduleBackupSummary())}</p><p class="small muted">Switching to Classic can restore this backup. Switching without restoring leaves the current mower schedule in place; if it is the planner placeholder, the mower will not start until a calendar is restored or created.</p></div>`;
}

function guiPlanningCalendar() {
  const canEdit = guiScheduleCanEdit();
  const disabled = canEdit ? '' : 'disabled';
  const source = guiScheduleSourceLabel();
  if (!GUI.schedule) {
    return `<div class="card"><div class="card-title"><h2>Weekly mower schedule</h2><span class="chip warn">Unavailable</span><button class="button small" data-action="refresh">Refresh</button></div><p class="muted">${guiEscape(guiScheduleReadDetail())}</p></div>${guiScheduleBackupCard(false)}`;
  }
  const days = ['monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday'];
  const tasks = GUI.scheduleDraft || GUI.schedule.tasks || [];
  const dirty = guiScheduleDirty();
  const rows = tasks.map((task, index) => `<tr><td><input type="time" aria-label="Task ${index + 1} start" data-schedule-index="${index}" data-schedule-field="start_time" value="${guiEscape(task.start_time || '08:00')}" ${disabled}></td><td><input type="number" min="0.25" max="24" step="0.25" aria-label="Task ${index + 1} hours" data-schedule-index="${index}" data-schedule-field="duration_hours" value="${guiEscape(Number(task.duration_seconds || 0) / 3600)}" style="width:90px" ${disabled}></td><td><div class="days" role="group" aria-label="Task ${index + 1} days">${days.map(day => `<button type="button" class="button small ${task[day] ? 'active-day' : ''}" data-action="calendar-day" data-index="${index}" data-day="${day}" aria-pressed="${Boolean(task[day])}" aria-label="${day[0].toUpperCase() + day.slice(1)}" ${disabled}>${day.slice(0, 1).toUpperCase()}</button>`).join('')}</div></td><td><button type="button" class="button small danger" data-action="calendar-remove" data-index="${index}" aria-label="Remove task ${index + 1}" ${disabled}>Remove</button></td></tr>`).join('');
  const unavailableNote = canEdit ? '' : `<div class="banner warn"><div class="grow"><strong>${guiEscape(source)} calendar.</strong> ${guiEscape(guiScheduleReadDetail())}</div></div>`;
  const placeholderNote = GUI.schedule.placeholder
    ? '<div class="banner warn"><div class="grow"><strong>The mower holds the Smart-mode placeholder.</strong> It will not start by itself. Restore the saved schedule or create a new one.</div></div>' : '';
  return `${placeholderNote}${unavailableNote}<div class="card"><div class="card-title"><h2>Weekly mower schedule</h2><span class="chip ${dirty ? 'warn' : canEdit ? 'ok' : 'warn'}">${dirty ? 'Unsaved changes' : guiEscape(source)}</span><button class="button small" data-action="refresh">Refresh</button></div>${tasks.length ? `<div class="table-scroll" role="region" aria-label="Mower schedule tasks" tabindex="0"><table class="sched-table"><thead><tr><th>Start</th><th>Hours</th><th>Days</th><th><span class="sr-only">Remove</span></th></tr></thead><tbody>${rows}</tbody></table></div>` : '<p class="muted">No tasks. The mower will not start by itself.</p>'}<div class="actions" style="margin-top:14px"><button class="button" data-action="calendar-add" ${disabled}>Add task</button><button class="button primary" data-action="calendar-save" ${dirty && canEdit ? '' : 'disabled'}>Save calendar</button><button class="button" data-action="calendar-discard" ${dirty ? '' : 'disabled'}>Discard changes</button></div></div>${guiScheduleBackupCard(canEdit)}`;
}

function guiRenderPlanning() {
  const route = guiRoute();
  const smart = guiIsSmart();
  const tabs = smart
    ? [['week', 'Upcoming week'], ['rules', 'Rules & windows']]
    : [['calendar', 'Calendar'], ['watchdog', 'Weather watchdog']];
  const defaultSub = smart ? 'week' : 'calendar';
  const sub = tabs.some(([key]) => key === route.sub) ? route.sub : defaultSub;
  const body = smart
    ? (sub === 'rules' ? guiPlanningRules() : guiPlanningWeek())
    : (sub === 'watchdog' ? guiPlanningWatchdog() : guiPlanningCalendar());
  const running = GUI.recalculating || GUI.planner?.state === 'running';
  const connected = guiMowerConnected();
  const switchDisabled = guiCanSwitchMode() ? '' : 'disabled';
  const blockedReason = guiModeSwitchBlockedReason();
  return `<div class="page-title"><div><h1 id="h-planning" tabindex="-1">${smart ? 'A plan that follows the lawn.' : 'Mower schedule and weather protection'}</h1><p class="subtitle">${guiEscape(GUI.config?.location_name || 'No location')} · ${guiEscape(GUI.planner?.timezone || 'local time')}</p></div>${smart ? `<button class="button primary" data-action="recalculate" ${running ? 'disabled aria-busy="true"' : ''}>${running ? 'Recalculating…' : 'Recalculate plan'}</button>` : ''}</div>
    <div class="card" style="padding:12px 18px;margin-bottom:18px;display:flex;gap:12px;align-items:center;justify-content:space-between;flex-wrap:wrap"><span><strong>${smart ? 'Smart mode' : 'Classic mode'}</strong> <span class="muted small">${smart ? 'The planner decides from weather and lawn growth.' : 'The mower follows its schedule.'}</span></span><button class="button small" data-action="mode-switch" ${switchDisabled}>${smart ? 'Switch to Classic…' : 'Enable Smart mode…'}</button>${blockedReason ? `<small class="muted">${guiEscape(blockedReason)}</small>` : ''}</div>
    ${guiTabs('Planning', tabs, sub)}
    <div role="tabpanel" aria-labelledby="tab-${sub}">${body}</div>`;
}

function guiOpenDialog(html) {
  const dialog = document.getElementById('dlg');
  if (!dialog.open) GUI.dialogReturnFocus = document.activeElement;
  document.getElementById('dlg-body').innerHTML = html;
  if (!dialog.open) dialog.showModal();
  requestAnimationFrame(() => dialog.querySelector('button, [href], input, select, textarea, [tabindex="0"]')?.focus());
}

function guiCloseDialog() {
  const dialog = document.getElementById('dlg');
  if (!dialog?.open) return;
  const returnTarget = GUI.dialogReturnFocus;
  dialog.close();
  GUI.dialogReturnFocus = null;
  requestAnimationFrame(() => {
    const target = returnTarget?.isConnected
      ? returnTarget
      : document.getElementById(`h-${guiRoute().view}`);
    target?.focus({ preventScroll: true });
  });
}

function guiOpenModeDialog() {
  if (!guiCanSwitchMode()) {
    guiToast(guiModeSwitchBlockedReason(), true);
    return;
  }
  const smart = guiIsSmart();
  if (smart) {
    const hasBackup = Boolean(GUI.scheduleBackup?.backup_id);
    GUI.modeRestoreCalendar = hasBackup;
    const restoreAction = hasBackup
      ? '<button class="button primary" data-action="mode-confirm" data-restore-calendar="true">Switch and restore saved calendar</button>'
      : '<button class="button primary" data-action="mode-confirm" data-restore-calendar="false">Switch to Classic without restore</button>';
    const noRestoreAction = hasBackup
      ? '<button class="button" data-action="mode-confirm-no-restore">Switch without restoring</button>'
      : '';
    guiOpenDialog(`<h2 id="dlg-title">Return to Classic mode?</h2><p>Smart planning stops and control returns to the mower's schedule.</p><p>${guiEscape(guiScheduleBackupSummary())}</p><p class="muted small">Without a restore, the current calendar remains in place. If it is the Smart placeholder, the mower will not start until you restore or create a calendar.</p><div class="actions"><button class="button" data-action="dialog-close">Cancel</button>${noRestoreAction}${restoreAction}</div>`);
    return;
  }
  GUI.modeRestoreCalendar = false;
  guiOpenDialog(`<h2 id="dlg-title">Let the planner take over?</h2><p>Smart mode saves a recoverable copy of the current mower schedule, stops planner sessions, writes the placeholder, and verifies it.</p><div class="actions"><button class="button" data-action="dialog-close">Cancel</button><button class="button primary" data-action="mode-confirm">Enable Smart mode</button></div>`);
}

async function guiConfirmModeSwitch(restoreCalendar = GUI.modeRestoreCalendar) {
  if (!guiMowerConnected()) {
    guiToast('Connect to the mower to change control modes.', true);
    return;
  }
  if (guiRulesDirty() || guiScheduleDirty()) {
    guiToast(guiModeSwitchBlockedReason(), true);
    return;
  }
  const targetMode = guiIsSmart() ? 'classic' : 'smart';
  const request = { target_mode: targetMode };
  if (targetMode === 'classic') {
    request.restore_calendar = Boolean(restoreCalendar);
    if (request.restore_calendar) {
      if (!GUI.scheduleBackup?.backup_id) {
        guiToast('No saved calendar backup is available to restore.', true);
        return;
      }
      request.backup_id = GUI.scheduleBackup.backup_id;
    }
  }
  GUI.modeRestoreCalendar = Boolean(restoreCalendar);
  try {
    const result = await guiApi('/api/planner/mode', { method: 'POST', body: request });
    await guiLoadState();
    guiCloseDialog();
    if (result.mode === 'classic' && result.placeholder) {
      guiToast('Classic mode enabled, but the mower schedule is still a placeholder. Restore or create a calendar before mowing.', true);
    } else if (result.mode === 'classic' && request.restore_calendar) {
      guiToast('Classic mode enabled and saved calendar restored.');
    } else {
      guiToast(result.mode === 'classic' ? 'Classic mode enabled and mower schedule verified.' : 'Smart mode enabled and verified.');
    }
  } catch (error) {
    const detail = error.payload?.detail || error.payload || {};
    const failed = detail.failed_step || 'write';
    const backup = detail.backup_id || '';
    const canRestore = !guiIsSmart() && Boolean(backup) && guiMowerConnected();
    guiOpenDialog(`<h2 id="dlg-title">Mode switch did not complete</h2><p><strong>${guiEscape(failed)} failed.</strong> ${guiEscape(detail.error || guiErrorDetail(error.payload || error))}</p><p class="muted small">The current control mode was not changed. The saved backup remains available for recovery.</p><div class="actions"><button class="button" data-action="dialog-close">Close</button>${canRestore ? `<button class="button" data-action="mode-restore" data-backup="${guiEscape(backup)}">Restore my saved calendar</button>` : ''}<button class="button primary" data-action="mode-retry">Retry</button></div>`);
  }
}

function guiSessions() {
  return Array.isArray(GUI.sessions) ? GUI.sessions : [];
}

function guiRecordLabel(state) {
  return {
    live: 'Live', complete: 'Complete', incomplete: 'Incomplete', imported: 'Imported',
  }[state] || state || 'Incomplete';
}

function guiSessionMowing(session) {
  return session.mowing_s ?? (session.mow_min != null ? session.mow_min * 60 : null);
}

function guiSessionElapsed(session) {
  return session.elapsed_s ?? (session.elapsed_min != null ? session.elapsed_min * 60 : null);
}

function guiSessionCurve(samples) {
  const points = (samples || []).filter(sample => Number.isFinite(Number(sample.battery)) && Number.isFinite(Number(sample.ts)));
  if (!points.length) return '<p class="muted small">No battery samples were recorded for this session.</p>';
  const first = Number(points[0].ts);
  const span = Math.max(1, Number(points.at(-1).ts) - first);
  const coordinates = points.map(sample => {
    const x = ((Number(sample.ts) - first) / span) * 600;
    const y = 116 - Math.max(0, Math.min(100, Number(sample.battery))) * 1.08;
    return `${x.toFixed(1)},${y.toFixed(1)}`;
  });
  if (coordinates.length === 1) coordinates.push(`${600},${coordinates[0].split(',')[1]}`);
  return `<svg class="curve" viewBox="0 0 600 120" preserveAspectRatio="none" role="img" aria-label="Battery curve from ${points[0].battery}% to ${points.at(-1).battery}%"><polyline fill="none" stroke="#16754f" stroke-width="3" points="${coordinates.join(' ')}"></polyline></svg><p class="small muted">${guiEscape(points[0].battery)}% at start · ${guiEscape(points.at(-1).battery)}% at latest sample</p>`;
}

function guiSessionTrack(track, session, coverage) {
  const points = (track?.track || []).filter(point => Number.isFinite(Number(point.lat)) && Number.isFinite(Number(point.lon)));
  if (!points.length) return '<p class="muted small">No GPS track was recorded for this session.</p>';
  const lats = points.map(point => Number(point.lat));
  const lons = points.map(point => Number(point.lon));
  const minLat = Math.min(...lats), maxLat = Math.max(...lats);
  const minLon = Math.min(...lons), maxLon = Math.max(...lons);
  const latSpan = Math.max(0.000001, maxLat - minLat), lonSpan = Math.max(0.000001, maxLon - minLon);
  const coordinates = points.map(point => `${20 + ((Number(point.lon) - minLon) / lonSpan) * 560},${20 + ((maxLat - Number(point.lat)) / latSpan) * 140}`).join(' ');
  const covered = coverage?.covered_m2 ?? session.covered_m2;
  const cellSize = Number(coverage?.cell_size_m ?? 1);
  return `<svg class="track-map" viewBox="0 0 600 180" role="img" aria-label="Recorded GPS track"><polyline fill="none" stroke="#16754f" stroke-width="3" stroke-linecap="round" stroke-linejoin="round" points="${coordinates}"></polyline></svg><div class="legend"><span>${guiEscape(covered ?? '—')} m² covered</span><span>${track.total_fixes || points.length} recorded fixes</span><span>${guiEscape(cellSize)} m cells</span></div><label class="field" style="max-width:220px;margin-top:10px">Coverage cell size<select data-coverage-size>${[0.5, 1, 2, 5].map(size => `<option value="${size}" ${size === cellSize ? 'selected' : ''}>${size} m</option>`).join('')}</select></label>`;
}

async function guiEnsureSessionDetail(id) {
  const key = String(id);
  if (GUI.sessionDetailLoading === key || String(GUI.sessionDetail?.session?.id || '') === key || GUI.sessionDetailError?.id === key) return;
  GUI.sessionDetailLoading = key;
  GUI.sessionDetailError = null;
  GUI.render();
  try {
    const detail = await guiApi(`/api/sessions/${encodeURIComponent(key)}`);
    const [track, coverage] = await Promise.all([
      guiOptional(`/api/gps/track?session=${encodeURIComponent(key)}`),
      guiOptional(`/api/gps/coverage?session=${encodeURIComponent(key)}&cell_m=1`),
    ]);
    GUI.sessionDetail = {
      ...detail,
      track: track?.__error ? null : track,
      coverage: coverage?.__error ? null : coverage,
    };
  } catch (error) {
    GUI.sessionDetailError = { id: key, message: guiErrorDetail(error.payload || error) };
  } finally {
    GUI.sessionDetailLoading = null;
    GUI.render();
  }
}

function guiSessionDetail(id) {
  const listSession = guiSessions().find(item => String(item.id) === String(id));
  const detailed = String(GUI.sessionDetail?.session?.id || '') === String(id) ? GUI.sessionDetail : null;
  const session = detailed?.session || listSession;
  if (GUI.sessionDetailLoading === String(id)) return '<div class="empty" role="status"><h2>Loading session evidence…</h2><p>Reading observed intervals, samples and GPS fixes.</p></div>';
  if (!session) {
    const error = GUI.sessionDetailError?.id === String(id) ? `<p class="error">${guiEscape(GUI.sessionDetailError.message)}</p>` : '';
    return `<div class="empty"><h2>This record is not available</h2><p>It may have been deleted or is no longer in the loaded history.</p>${error}<a class="button" href="#activity/sessions">Back to sessions</a></div>`;
  }
  const segments = session.segments || [];
  const elapsed = guiSessionElapsed(session);
  const segmentBars = segments.length ? `<div class="timeline" role="img" aria-label="Observed session intervals">${segments.map(segment => {
    const duration = Math.max(1, (new Date(segment.end) - new Date(segment.start)) / 1000);
    const color = { mowing: 'var(--green)', charging: 'var(--blue)', searching: '#c89a1a' }[segment.kind] || '#6b756f';
    return `<span style="width:${duration / Math.max(1, elapsed) * 100}%;background:${color}" title="${guiEscape(segment.kind)} ${guiDuration(duration)}"></span>`;
  }).join('')}</div>` : '<p class="muted small">No observed interval timeline is available for this record.</p>';
  const started = session.started_at || session.started;
  const ended = session.ended_at || session.ended;
  return `<a class="text-link" href="#activity/sessions">← All sessions</a><div class="page-title" style="margin-top:10px"><div><h2>${guiEscape(guiDate(started || session.date))}, ${guiEscape(guiClock(started))}</h2><p class="subtitle"><span class="tag ${session.record_state === 'incomplete' ? 'amber' : session.record_state === 'imported' ? 'gray' : ''}">${guiRecordLabel(session.record_state)}</span>${detailed ? ' · server detail loaded' : ''}</p></div></div>
    <dl class="kv"><dt>Started</dt><dd>${guiEscape(guiClock(started))}</dd><dt>Ended</dt><dd>${ended ? guiEscape(guiClock(ended)) : 'Still live'}</dd><dt>Source</dt><dd>${guiEscape(session.source || 'Mower record')}</dd></dl>
    <div class="metrics" style="margin-top:18px"><div class="metric"><h3>Mowing</h3><strong>${guiDuration(guiSessionMowing(session))}</strong></div><div class="metric"><h3>Charging</h3><strong>${guiDuration(session.charging_s)}</strong>${session.charging_s == null ? '<small>Not recorded</small>' : ''}</div><div class="metric"><h3>Searching</h3><strong>${guiDuration(session.searching_s)}</strong>${session.searching_s == null ? '<small>Not recorded</small>' : ''}</div><div class="metric"><h3>Elapsed, total</h3><strong>${guiDuration(elapsed)}</strong>${elapsed == null ? '<small>Not recorded</small>' : ''}</div></div>
    <div class="card"><h3>Observed intervals</h3>${segmentBars}<p class="small muted">Elapsed is reconciled to the same segments as the activity totals.</p></div><div class="card"><h3>Battery evidence</h3>${guiSessionCurve(detailed?.samples || [])}</div><div class="card"><h3>How it ended</h3><p>${guiEscape(session.end_reason || 'The end reason is unavailable.')}</p></div><div class="card"><h3>Location and coverage</h3>${guiSessionTrack(detailed?.track, session, detailed?.coverage)}</div>`;
}

function guiActivitySessions() {
  if (guiRoute().arg) return guiSessionDetail(guiRoute().arg);
  const sessions = guiSessions();
  return `<div class="list">${sessions.length ? sessions.map(session => {
    const start = session.started_at || session.started;
    const elapsed = guiSessionElapsed(session);
    const mowing = guiSessionMowing(session);
    const state = guiRecordLabel(session.record_state);
    return `<a class="row" href="#activity/sessions/${guiEscape(session.id)}"><div class="day-stamp"><small>${start ? guiEscape(new Date(start).toLocaleDateString([], { weekday: 'short' }).toUpperCase()) : 'DATE'}</small><strong>${start ? new Date(start).getDate() : '—'}</strong></div><div class="row-main"><strong>${start ? guiClock(start) : 'Start time unknown'} · ${guiDuration(mowing)} mowing</strong><small>${elapsed == null ? 'Elapsed time not recorded' : `${guiDuration(elapsed)} elapsed`}</small></div><span class="tag ${session.record_state === 'incomplete' ? 'amber' : session.record_state === 'imported' ? 'gray' : ''}">${state}</span></a>`;
  }).join('') : '<div class="row muted">No sessions yet.</div>'}</div>`;
}

function guiActivityMessages() {
  const messages = Array.isArray(GUI.messages) ? GUI.messages : [];
  const active = Number(GUI.status?.error_code || 0) > 0 || GUI.status?.activity === 'error';
  const emptyActive = guiConnectionState() === 'connected' && !guiStatusIsStale()
    ? 'No active errors are reported.'
    : 'Unknown: the mower is not reporting live status. Stored history remains available below.';
  return `<div class="card"><h3>Active errors</h3>${active ? `<div class="banner bad" role="alert"><div class="grow"><strong>${guiEscape(GUI.status?.error_name || 'Mower error')}</strong>. The last report says the mower has stopped.</div></div>` : `<p class="small muted">${emptyActive}</p>`}</div><div class="card"><h3>Message history</h3><div class="list">${messages.length ? messages.map(message => `<div class="row"><div class="row-main"><strong>${guiEscape(message.code_name || message.name || 'Mower message')}</strong><small>${guiEscape(message.time || message.when || '')}${message.severity != null ? ` · severity ${guiEscape(message.severity)}` : ''}</small></div></div>`).join('') : '<div class="row muted">No mower messages returned.</div>'}</div></div>`;
}

function guiActivityEvents() {
  const events = Array.isArray(GUI.events) ? GUI.events : [];
  return `<p class="small muted" style="margin-bottom:10px">Command, planner and mower records stored by this app. Device addresses and PINs are redacted.</p><div class="list">${events.length ? events.map(event => `<div class="row"><span class="muted small" style="min-width:120px">${guiDate(event.ts)} ${guiClock(event.ts)}</span><div class="row-main"><strong>${guiEscape(event.kind)}</strong><small>${guiEscape(event.detail || '')}</small></div><span class="tag gray">${guiEscape(event.source)}</span></div>`).join('') : '<div class="row muted">No events yet.</div>'}</div>`;
}

function guiEstimateResult() {
  if (GUI.estimateError) return `<p class="error" role="alert">${guiEscape(GUI.estimateError)}</p>`;
  if (GUI.estimating) return '<p class="muted small" role="status">Calculating from recorded samples…</p>';
  const projection = GUI.estimate?.projection;
  if (!GUI.estimate) return '<p class="small muted">Choose 15 to 720 minutes.</p>';
  if (!projection) return `<p class="small muted">Not enough observed data for a projection. Source: ${guiEscape(GUI.estimate.data_source || 'unavailable')}.</p>`;
  const colors = { mowing: 'var(--green)', charging: 'var(--blue)', searching: '#c89a1a' };
  const seconds = Number(projection.duration_hours || 0) * 3600;
  const timeline = (projection.segments || []).map(segment => `<span style="width:${Math.max(0, Number(segment.duration_s) / Math.max(1, seconds) * 100)}%;background:${colors[segment.kind] || '#6b756f'}" title="${guiEscape(segment.kind)} ${guiDuration(segment.duration_s)}"></span>`).join('');
  return `<div class="metrics" style="border:0;margin:12px 0;padding:0"><div class="metric"><h3>Estimated mowing</h3><strong>${projection.estimated_mowing_hours} h</strong></div><div class="metric"><h3>Charging</h3><strong>${projection.estimated_charging_hours} h</strong></div><div class="metric"><h3>Searching</h3><strong>${projection.estimated_searching_hours} h</strong></div><div class="metric"><h3>Charge stops</h3><strong>${projection.estimated_charge_stops}</strong></div></div><div class="timeline" role="img" aria-label="Estimated server projection intervals">${timeline}</div><p class="small muted">Exact projection intervals from the server · ${guiEscape(GUI.estimate.data_source)} data · ${GUI.estimate.sample_count || 0} samples.</p>`;
}

function guiActivityPerformance() {
  const stats = GUI.statistics || {};
  const stat = (label, value) => `<div class="metric"><h3>${label}</h3><strong>${value ?? '—'}</strong></div>`;
  const bladeUsage = stats.cutting_blade_usage_hours == null
    ? '—' : `${stats.cutting_blade_usage_hours} h`;
  const canResetBladeUsage = guiCanCommand();
  return `<div class="card"><h3>Lifetime counters</h3><div class="metrics" style="border:0;margin:12px 0 0;padding:0">${stat('Running', stats.total_running_hours == null ? '—' : `${stats.total_running_hours} h`)}${stat('Cutting', stats.total_cutting_hours == null ? '—' : `${stats.total_cutting_hours} h`)}${stat('Charging', stats.total_charging_hours == null ? '—' : `${stats.total_charging_hours} h`)}${stat('Searching', stats.total_searching_hours == null ? '—' : `${stats.total_searching_hours} h`)}</div><div class="metrics" style="border:0;margin:12px 0 0;padding:0">${stat('Collisions', stats.number_of_collisions)}${stat('Charge cycles', stats.number_of_charging_cycles)}${stat('Blade wear', stats.blade_wear_pct == null ? '—' : `${stats.blade_wear_pct}%`)}${stat('Cutting ratio', stats.cutting_ratio_pct == null ? '—' : `${stats.cutting_ratio_pct}%`)}</div></div><div class="card"><h3>Runtime estimator</h3><div class="field-grid"><label class="field">Session duration (minutes)<input id="estimate-minutes" data-draft="estimateMinutes" type="number" min="15" max="720" value="${guiEscape(GUI.drafts.estimateMinutes)}"></label><div style="align-self:end"><button class="button primary" data-action="estimate" ${GUI.estimating ? 'disabled' : ''}>${GUI.estimating ? 'Estimating…' : 'Estimate'}</button></div></div><div id="estimate-result" style="margin-top:12px">${guiEstimateResult()}</div></div><div class="card"><h3>Blade maintenance</h3><p class="small muted">Blade usage: <strong>${guiEscape(bladeUsage)}</strong>. Reset only after replacing the blades. Session history and lifetime counters are unchanged.</p><div class="actions"><button class="button danger" data-action="reset-blade-usage" ${canResetBladeUsage ? '' : 'disabled'}>Reset blade usage…</button></div>${canResetBladeUsage ? '' : '<p class="small muted">Available when the mower is connected and ready.</p>'}</div>`;
}

function guiRenderActivity() {
  const route = guiRoute();
  const sub = ['sessions', 'messages', 'events', 'performance'].includes(route.sub) ? route.sub : 'sessions';
  const tabs = [['sessions', 'Sessions'], ['messages', `Messages${GUI.status?.error_code ? ' (1 active)' : ''}`]];
  if (!(GUI.events && !Array.isArray(GUI.events) && GUI.events.supported === false)) tabs.push(['events', 'Events']);
  tabs.push(['performance', 'Performance']);
  const bodies = {
    sessions: guiActivitySessions,
    messages: guiActivityMessages,
    events: guiActivityEvents,
    performance: guiActivityPerformance,
  };
  return `<div class="page-title"><div><h1 id="h-activity" tabindex="-1">The garden journal</h1><p class="subtitle">Sessions, mower messages, events and performance</p></div></div>${guiTabs('Activity', tabs, sub)}<div role="tabpanel" aria-labelledby="tab-${sub}">${bodies[sub]()}</div>`;
}

function guiScanResults() {
  if (GUI.scanning) return '<p class="muted small" role="status">Scanning for nearby Bluetooth devices…</p>';
  if (GUI.scanError) return `<p class="error" role="alert">${guiEscape(GUI.scanError)}</p>`;
  if (!GUI.scan) return '';
  if (!GUI.scan.length) return '<p class="muted small">No Bluetooth devices found.</p>';
  return `<div class="list">${GUI.scan.map((device, index) => `<div class="row"><div class="row-main"><strong>${guiEscape(device.name || 'Unknown device')}</strong><small>${guiEscape(device.address)}${device.husqvarna ? ' · Husqvarna' : ''}</small></div><span class="small muted">${device.rssi == null ? 'Signal —' : `${device.rssi} dBm`}</span><button class="button small" data-action="use-device" data-index="${index}">Use address</button></div>`).join('')}</div>`;
}

function guiGeocodeResults() {
  if (GUI.geocoding) return '<p class="muted small" role="status">Looking up places…</p>';
  if (GUI.geocodeError) return `<p class="error" role="alert">${guiEscape(GUI.geocodeError)}</p>`;
  if (!GUI.geocode) return '';
  if (!GUI.geocode.length) return '<p class="muted small">No matching places found.</p>';
  return `<div class="list">${GUI.geocode.map((place, index) => `<button class="row" type="button" data-action="use-location" data-index="${index}"><div class="row-main"><strong>${guiEscape(place.name)}${place.state ? `, ${guiEscape(place.state)}` : ''}${place.country ? `, ${guiEscape(place.country)}` : ''}</strong><small>${guiEscape(place.lat)}, ${guiEscape(place.lon)}</small></div></button>`).join('')}</div>`;
}

function guiRenderSettings() {
  const connectionState = guiConnectionState();
  const connected = connectionState === 'connected';
  const connectionLabel = GUI.connecting ? 'Connecting' : connected ? 'Connected' : connectionState === 'reconnecting' ? 'Reconnecting' : 'Not connected';
  const connection = GUI.connection || {};
  const config = GUI.config || {};
  const address = GUI.drafts.address || connection.address || '';
  const channel = GUI.drafts.channel ?? connection.saved_channel_id ?? 1197489078;
  const pin = GUI.drafts.pin || '';
  const connectionError = GUI.drafts.connectionError;
  return `<div class="page-title"><div><h1 id="h-settings" tabindex="-1">Garden settings</h1><p class="subtitle">Connection, location and seasonal preferences</p></div></div>
    <div class="stack"><div class="card"><div class="card-title"><h2>Mower connection</h2><span class="chip ${connected ? 'ok' : connectionState === 'reconnecting' || GUI.connecting ? 'info' : 'bad'}">${connectionLabel}</span></div>
      ${connected ? `<dl class="kv"><dt>Mower</dt><dd>${guiEscape(GUI.status?.mower_name || 'Sir Schnittalot')} · ${guiEscape(GUI.status?.model || 'Automower')}</dd><dt>Address</dt><dd>${guiEscape(connection.address || '—')}</dd><dt>Channel</dt><dd>${guiEscape(connection.saved_channel_id || channel)}</dd></dl><div class="actions" style="margin-top:12px"><button class="button" data-action="sync-clock">Synchronise clock</button><button class="button danger" data-action="disconnect">Disconnect…</button></div>` : `${connectionError ? `<div class="banner bad" role="alert"><div class="grow">${guiEscape(connectionError)}</div></div>` : ''}<h3>1. Find your mower</h3><div class="field-grid"><label class="field">Scan timeout (seconds)<input type="number" min="1" max="60" step="1" data-draft="scanTimeout" value="${guiEscape(GUI.drafts.scanTimeout)}"></label><div style="align-self:end"><button class="button" data-action="scan" ${GUI.scanning ? 'disabled' : ''}>${GUI.scanning ? 'Scanning…' : 'Scan'}</button></div></div><div id="scan-results" style="margin-top:10px">${guiScanResults()}</div><h3 style="margin-top:18px">2. Pairing details</h3><div class="field-grid"><label class="field">Bluetooth address<input data-draft="address" value="${guiEscape(address)}" placeholder="AA:BB:CC:11:22:33" autocomplete="off"></label><label class="field">Channel ID<input type="number" data-draft="channel" value="${guiEscape(channel)}"></label><label class="field">PIN (optional)<input type="password" data-draft="pin" value="${guiEscape(pin)}" inputmode="numeric" autocomplete="off"><span class="hint">Sent once to pair. It is never shown or logged.</span></label></div><div class="actions" style="margin-top:14px"><button class="button primary" data-action="connect" ${GUI.connecting ? 'disabled' : ''}>${GUI.connecting ? 'Connecting…' : 'Connect'}</button></div>`}
      <label class="check" style="margin-top:12px"><input type="checkbox" data-reconnect ${connection.auto_reconnect ? 'checked' : ''} ${GUI.winter?.winter_mode ? 'disabled' : ''}><span>Reconnect automatically<small>${GUI.winter?.winter_mode ? 'Paused by winter mode.' : 'The app reconnects after a lost connection.'}</small></span></label>
    </div>
    <div class="card"><h2>Garden location</h2><p class="muted small" style="margin:4px 0 12px">Used for weather forecasts and daylight times.</p><dl class="kv"><dt>Saved</dt><dd>${guiEscape(config.location_name || 'No location')}</dd><dt>Coordinates</dt><dd>${guiEscape(config.location_lat ?? '—')}, ${guiEscape(config.location_lon ?? '—')}</dd><dt>Timezone</dt><dd>${guiEscape(GUI.planner?.timezone || '—')}</dd></dl><div class="field-grid" style="margin-top:16px"><label class="field">City<input data-draft="city" value="${guiEscape(GUI.drafts.city)}" placeholder="Try Berlin or Munich"></label><div style="align-self:end"><button class="button" data-action="lookup" ${GUI.geocoding ? 'disabled' : ''}>${GUI.geocoding ? 'Looking up…' : 'Look up city'}</button></div></div><div style="margin-top:10px">${guiGeocodeResults()}</div><h3 style="margin-top:18px">Or enter coordinates</h3><div class="field-grid"><label class="field">Latitude<input type="number" step="0.0001" data-config="location_lat" value="${guiEscape(config.location_lat ?? '')}"></label><label class="field">Longitude<input type="number" step="0.0001" data-config="location_lon" value="${guiEscape(config.location_lon ?? '')}"></label></div><div style="margin-top:12px"><button class="button" data-action="location-save">Save location</button></div></div>
    <div class="card"><h2>Seasonal care</h2><div class="field-grid" style="margin:12px 0"><label class="field">Winter usually starts<input type="text" value="${guiEscape(config.winter_earliest_md || '10-01')}" data-config="winter_earliest_md"></label><label class="field">Winter usually ends<input type="text" value="${guiEscape(config.winter_exit_earliest_md || '03-01')}" data-config="winter_exit_earliest_md"></label></div><div class="actions" style="margin-bottom:12px"><button class="button" data-action="season-save">Save dates</button></div>${GUI.winter?.winter_mode ? `<p class="small"><strong>Winter mode is active</strong> since ${guiEscape(GUI.winter.since || 'today')}.</p><div style="margin-top:10px"><button class="button primary" data-action="winter-leave">Leave winter mode…</button></div>` : `<p class="small muted">Winter mode pauses planning, the weather watchdog and auto-reconnect. It does not stop or store the mower, and the mower schedule stays unchanged.</p><div style="margin-top:10px"><button class="button" data-action="winter-enter">Enter winter mode…</button></div>`}<label class="check" style="margin-top:12px"><input type="checkbox" data-snow ${localStorage.getItem('gui-snow') !== 'off' ? 'checked' : ''}><span>Show snow animation in winter mode<small>Saved in this browser only and disabled by reduced motion.</small></span></label></div></div>`;
}

function guiOpenWinterDialog(mode) {
  const enter = mode === 'enter';
  guiOpenDialog(enter
    ? '<h2 id="dlg-title">Enter winter mode?</h2><p>This pauses the app for the season. It does not stop or store the mower.</p><ul><li>Planning and the weather watchdog stop.</li><li>Auto-reconnect pauses.</li><li>Planned sessions are cleared.</li><li>The mower schedule is unchanged.</li></ul><div class="actions"><button class="button" data-action="dialog-close">Cancel</button><button class="button primary" data-action="winter-confirm-enter">Enter winter mode</button></div>'
    : '<h2 id="dlg-title">Leave winter mode?</h2><p>Planning, the weather watchdog and auto-reconnect restart. A new plan is calculated after connection returns.</p><div class="actions"><button class="button" data-action="dialog-close">Cancel</button><button class="button primary" data-action="winter-confirm-leave">Leave winter mode</button></div>');
}

function guiStubView(name, subtitle) {
  return `<div class="page-title"><div><h1 id="h-${name}" tabindex="-1">${GUI_LABELS[name]}</h1><p class="subtitle">${guiEscape(subtitle)}</p></div></div><div class="empty"><h2>Loading ${GUI_LABELS[name].toLowerCase()}…</h2></div>`;
}

GUI.render = function renderGui(navigated = false) {
  GUI.route = guiRoute();
  const route = GUI.route;
  if (route.view === 'planning' && (!route.sub || route.sub === 'week')
    && guiIsSmart() && GUI.winter?.winter_mode !== true) {
    const selectedDay = guiPlanningSelectedDay(GUI.planner?.days || []);
    guiEnsurePlanPhaseEstimates(selectedDay);
  }
  if (route.view !== 'settings') GUI.drafts.pin = '';
  document.querySelectorAll('#nav a[data-view]').forEach(link => {
    if (link.dataset.view === route.view) link.setAttribute('aria-current', 'page');
    else link.removeAttribute('aria-current');
  });
  document.querySelectorAll('.view').forEach(section => {
    section.hidden = section.id !== route.view;
  });
  const breadcrumb = document.getElementById('breadcrumb');
  if (breadcrumb) breadcrumb.textContent = GUI_LABELS[route.view];
  document.title = `${GUI_LABELS[route.view]} | Sir Schnittalot`;
  guiRenderChrome();
  guiRenderBanners();

  const renders = {
    overview: guiRenderOverview,
    control: guiRenderControl,
    planning: guiRenderPlanning,
    activity: guiRenderActivity,
    settings: guiRenderSettings,
  };
  const section = document.getElementById(route.view);
  if (section) section.innerHTML = renders[route.view]();
  if (route.view === 'activity' && route.sub === 'sessions' && route.arg) {
    guiEnsureSessionDetail(route.arg);
  }
  if (navigated) {
    window.scrollTo(0, 0);
    document.getElementById(`h-${route.view}`)?.focus({ preventScroll: true });
  }
};

function guiRenderRoute(navigated = false) {
  GUI.render(navigated);
}

function guiValidateMinutes(value) {
  return Number.isInteger(value) && value >= 15 && value <= 720;
}

async function guiSaveRules(recalculate = false, validate = true) {
  GUI.ruleErrors = validate ? guiValidateRules() : {};
  if (Object.keys(GUI.ruleErrors).length) {
    GUI.render();
    guiToast('Some rules are invalid. Fix the highlighted fields.', true);
    return;
  }
  GUI.savingRules = true;
  GUI.recalculating = Boolean(recalculate);
  GUI.render();
  try {
    const config = { ...(GUI.config || {}) };
    await guiApi('/api/planner/config', { method: 'POST', body: config });
    if (recalculate) await guiApi('/api/planner/run', { method: 'POST' });
    await guiLoadState();
    if (recalculate) guiCloseDialog();
    guiToast(recalculate ? 'Rules saved and plan recalculated.' : validate ? 'Rules saved.' : 'Settings saved.');
  } catch (error) {
    const detail = error.payload?.detail;
    if (Array.isArray(detail)) {
      GUI.ruleErrors = Object.fromEntries(detail.map(issue => [String(issue.loc?.at(-1) || 'form'), issue.msg || 'Invalid value']));
    }
    guiToast(guiErrorDetail(error.payload || error), true);
  } finally {
    GUI.savingRules = false;
    GUI.recalculating = false;
    GUI.render();
  }
}

async function guiSaveWatchdogSettings() {
  GUI.ruleErrors = guiValidateWatchdogRules();
  if (Object.keys(GUI.ruleErrors).length) {
    GUI.render();
    guiToast('Some watchdog settings are invalid. Fix the highlighted fields.', true);
    return;
  }
  await guiSaveRules(false, false);
}

async function guiHandleAction(action, element = null) {
  if (action === 'refresh') {
    await guiLoadState();
    return;
  }
  if (action === 'mow' || action === 'quick-mow') {
    const minutes = action === 'quick-mow'
      ? Number(document.getElementById('qs-dur')?.value || 120)
      : Number(GUI.drafts.mowMinutes);
    if (!guiValidateMinutes(minutes)) {
      GUI.drafts.mowError = 'Enter whole minutes from 15 to 720 (12 h).';
      GUI.render();
      return;
    }
    GUI.drafts.mowError = null;
    await guiRunCommand('mow', minutes);
    return;
  }
  if (action === 'park-duration') {
    const minutes = Number(GUI.drafts.parkMinutes);
    if (!guiValidateMinutes(minutes)) {
      GUI.drafts.parkError = 'Enter whole minutes from 15 to 720 (12 h).';
      GUI.render();
      return;
    }
    GUI.drafts.parkError = null;
    await guiRunCommand('park_duration', minutes);
    return;
  }
  const direct = {
    pause: 'pause',
    'park-home': 'park_home',
    skip: 'park',
    resume: 'resume',
  };
  if (direct[action]) {
    await guiRunCommand(direct[action]);
    return;
  }
  if (action === 'command-retry' && GUI.command) {
    const retry = GUI.command;
    GUI.command = null;
    await guiRunCommand(
      retry.command,
      retry.payload?.duration_hours ? retry.payload.duration_hours * 60 : null
    );
    return;
  }
  if (action === 'command-dismiss') {
    GUI.command = null;
    GUI.render();
    return;
  }
  if (action === 'sync-clock') {
    try {
      await guiApi('/api/sync_time', { method: 'POST' });
      guiToast('Mower clock synchronised.');
    } catch (error) {
      guiToast(guiErrorDetail(error.payload || error), true);
    }
    return;
  }
  if (action === 'reset-blade-usage') {
    guiOpenDialog(`<h2 id="dlg-title">Reset blade usage?</h2><p>This sets the mower's blade usage timer to 0 h. Only do this after replacing the blades. This cannot be undone. Session history and lifetime counters are unchanged.</p><div class="actions"><button class="button" data-action="dialog-close">Cancel</button><button class="button danger" data-action="reset-blade-usage-confirm">Reset blade usage</button></div>`);
    return;
  }
  if (action === 'reset-blade-usage-confirm') {
    if (element) {
      element.disabled = true;
      element.textContent = 'Resetting…';
    }
    try {
      const result = await guiApi('/api/command/reset_blade_usage', { method: 'POST' });
      guiCloseDialog();
      await guiLoadState();
      guiToast(result.message || 'Blade usage timer reset.');
    } catch (error) {
      if (element?.isConnected) {
        element.disabled = false;
        element.textContent = 'Reset blade usage';
      }
      guiToast(guiErrorDetail(error.payload || error), true);
    }
    return;
  }
  if (action === 'reconnect') {
    try {
      await guiApi('/api/reconnect/toggle?enabled=true', { method: 'POST' });
      guiToast('Auto-reconnect is enabled. The next connection attempt is running in the background.');
      await guiLoadState();
    } catch (error) {
      guiToast(guiErrorDetail(error.payload || error), true);
    }
    return;
  }
  if (action === 'scan') {
    GUI.scanning = true;
    GUI.scanError = null;
    GUI.render();
    try {
      const timeout = Math.min(60, Math.max(1, Number(GUI.drafts.scanTimeout) || 10));
      GUI.scan = await guiApi(`/api/scan?timeout=${timeout}`);
    } catch (error) {
      GUI.scanError = guiErrorDetail(error.payload || error);
    } finally {
      GUI.scanning = false;
      GUI.render();
    }
    return;
  }
  if (action === 'use-device') {
    const device = GUI.scan?.[Number(element?.dataset.index)];
    if (device) {
      GUI.drafts.address = device.address || '';
      GUI.drafts.connectionError = null;
      GUI.render();
      document.querySelector('[data-draft="address"]')?.focus();
    }
    return;
  }
  if (action === 'lookup') {
    const city = String(GUI.drafts.city || '').trim();
    if (!city) {
      GUI.geocodeError = 'Enter a city name first.';
      GUI.render();
      return;
    }
    GUI.geocoding = true;
    GUI.geocodeError = null;
    GUI.geocode = null;
    GUI.render();
    try {
      GUI.geocode = await guiApi(`/api/planner/geocode?city=${encodeURIComponent(city)}`);
    } catch (error) {
      GUI.geocodeError = guiErrorDetail(error.payload || error);
    } finally {
      GUI.geocoding = false;
      GUI.render();
    }
    return;
  }
  if (action === 'use-location') {
    const place = GUI.geocode?.[Number(element?.dataset.index)];
    if (place) {
      GUI.config = {
        ...(GUI.config || {}),
        location_lat: Number(place.lat),
        location_lon: Number(place.lon),
        location_name: [place.name, place.country].filter(Boolean).join(', '),
      };
      GUI.drafts.city = place.name || '';
      GUI.geocode = null;
      guiToast('Location selected. Save it to update the planner.');
      GUI.render();
    }
    return;
  }
  if (action === 'estimate') {
    const minutes = Number(document.getElementById('estimate-minutes')?.value || GUI.drafts.estimateMinutes);
    if (!guiValidateMinutes(minutes)) {
      GUI.estimateError = 'Enter whole minutes from 15 to 720 (12 h).';
      GUI.render();
      return;
    }
    GUI.drafts.estimateMinutes = minutes;
    GUI.estimating = true;
    GUI.estimateError = null;
    GUI.render();
    try {
      GUI.estimate = await guiApi(`/api/runtime_estimate?duration_hours=${minutes / 60}`);
    } catch (error) {
      GUI.estimateError = guiErrorDetail(error.payload || error);
    } finally {
      GUI.estimating = false;
      GUI.render();
    }
    return;
  }
  if (action === 'select-plan-day') {
    const day = (GUI.planner?.days || []).find(item => String(item.date) === String(element?.dataset.arg));
    if (!day) return;
    GUI.selectedPlanDate = day.date;
    GUI.render();
    document.querySelector('.week-day.selected > button')?.focus();
    return;
  }
  if (action === 'connect') {
    const address = String(GUI.drafts.address || '').trim();
    if (!/^([0-9a-f]{2}:){5}[0-9a-f]{2}$/i.test(address)) {
      GUI.drafts.connectionError = 'Use the format AA:BB:CC:11:22:33.';
      GUI.render();
      return;
    }
    GUI.drafts.connectionError = null;
    GUI.connecting = true;
    GUI.render();
    try {
      await guiApi('/api/connect', {
        method: 'POST',
        body: {
          address,
          channel_id: Number(GUI.drafts.channel ?? GUI.connection?.saved_channel_id ?? 1197489078),
          pin: GUI.drafts.pin ? Number(GUI.drafts.pin) : null,
        },
      });
      GUI.drafts.pin = '';
      await guiLoadState();
      guiToast('Connected to mower.');
    } catch (error) {
      GUI.drafts.connectionError = guiErrorDetail(error.payload || error);
      GUI.drafts.pin = '';
    } finally {
      GUI.connecting = false;
      GUI.render();
    }
    return;
  }
  if (action === 'disconnect') {
    await guiApi('/api/disconnect', { method: 'POST' });
    await guiLoadState();
    return;
  }
  if (action === 'winter-enter') {
    guiOpenWinterDialog('enter');
    return;
  }
  if (action === 'winter-leave') {
    guiOpenWinterDialog('leave');
    return;
  }
  if (action === 'winter-later') {
    GUI.winter = await guiApi('/api/winter/snooze', { method: 'POST' });
    GUI.render();
    return;
  }
  if (action === 'winter-confirm-enter' || action === 'winter-confirm-leave') {
    GUI.winter = await guiApi(
      action.endsWith('enter') ? '/api/winter/start' : '/api/winter/end',
      { method: 'POST' }
    );
    await guiLoadState();
    guiCloseDialog();
    return;
  }
  if (action === 'snow-toggle') {
    localStorage.setItem('gui-snow', element?.checked ? 'on' : 'off');
    guiRenderSnow();
    return;
  }
  if (action === 'mode-switch') {
    guiOpenModeDialog();
    return;
  }
  if (action === 'mode-confirm') {
    await guiConfirmModeSwitch(element?.dataset.restoreCalendar === 'true');
    return;
  }
  if (action === 'mode-confirm-no-restore') {
    await guiConfirmModeSwitch(false);
    return;
  }
  if (action === 'mode-retry') {
    await guiConfirmModeSwitch(GUI.modeRestoreCalendar);
    return;
  }
  if (action === 'mode-restore') {
    if (!guiMowerConnected()) {
      guiToast('Connect to the mower to restore its schedule.', true);
      return;
    }
    const backupId = element?.dataset.backup;
    if (!backupId) return;
    try {
      const result = await guiApi('/api/schedule/restore', {
        method: 'POST', body: { backup_id: backupId },
      });
      if (!result.verified) throw new Error('Calendar verification failed.');
      await guiLoadState();
      guiCloseDialog();
      guiToast('Saved calendar restored and verified.');
    } catch (error) {
      guiToast(guiErrorDetail(error.payload || error), true);
    }
    return;
  }
  if (action === 'schedule-restore') {
    if (!guiScheduleCanEdit() || !GUI.scheduleBackup?.backup_id) {
      guiToast('Connect to the mower and refresh its calendar before restoring.', true);
      return;
    }
    const backup = GUI.scheduleBackup;
    guiOpenDialog(`<h2 id="dlg-title">Restore saved calendar?</h2><p>This replaces the mower's current mower schedule with ${Number(backup.task_count || 0)} saved task${Number(backup.task_count || 0) === 1 ? '' : 's'}. The restored calendar will be read back and verified.</p><div class="actions"><button class="button" data-action="dialog-close">Cancel</button><button class="button primary" data-action="schedule-restore-confirm" data-backup="${guiEscape(backup.backup_id)}">Restore calendar</button></div>`);
    return;
  }
  if (action === 'schedule-restore-confirm') {
    const backupId = element?.dataset.backup;
    if (!guiScheduleCanEdit() || !backupId) {
      guiToast('Connect to the mower and refresh its calendar before restoring.', true);
      return;
    }
    GUI.scheduleSaving = true;
    if (element) {
      element.disabled = true;
      element.textContent = 'Restoring…';
    }
    try {
      const result = await guiApi('/api/schedule/restore', {
        method: 'POST', body: { backup_id: backupId },
      });
      if (!result.verified) throw new Error('Calendar verification failed.');
      await guiLoadState();
      guiCloseDialog();
      guiToast('Saved calendar restored and verified.');
    } catch (error) {
      GUI.scheduleError = guiErrorDetail(error.payload || error);
      GUI.scheduleSource = GUI.schedule ? 'cached' : 'unavailable';
      guiToast(GUI.scheduleError, true);
    } finally {
      GUI.scheduleSaving = false;
      GUI.render();
    }
    return;
  }
  if (action === 'dialog-close') {
    guiCloseDialog();
    return;
  }
  if (action === 'recalculate') {
    if (guiRulesDirty()) {
      guiOpenDialog('<h2 id="dlg-title">You have unsaved rule changes</h2><p>Recalculation normally uses the <strong>saved</strong> rules. Save your edits first, or calculate the currently saved plan without them.</p><div class="actions"><button class="button" data-action="dialog-close">Cancel</button><button class="button" data-action="recalculate-saved">Recalculate saved rules</button><button class="button primary" data-action="rules-save-recalc">Save &amp; recalculate</button></div>');
      return;
    }
  }
  if (action === 'recalculate' || action === 'recalculate-saved') {
    if (GUI.recalculating) return;
    guiCloseDialog();
    GUI.recalculating = true;
    GUI.render();
    try {
      await guiApi('/api/planner/run', { method: 'POST' });
      await guiLoadState();
      guiToast('Plan recalculated.');
    } catch (error) {
      guiToast(guiErrorDetail(error.payload || error), true);
    } finally {
      GUI.recalculating = false;
      GUI.render();
    }
    return;
  }
  if (['calendar-add', 'calendar-remove', 'calendar-day', 'calendar-save'].includes(action) && !guiScheduleCanEdit()) {
    guiToast('Connect to the mower and refresh its calendar before editing.', true);
    return;
  }
  if (action === 'calendar-add') {
    GUI.scheduleDraft = GUI.scheduleDraft || [];
    GUI.scheduleDraft.push({
      start_seconds: 10 * 3600,
      start_time: '10:00',
      duration_seconds: 2 * 3600,
      duration_str: '2 h',
      monday: true,
      tuesday: false,
      wednesday: false,
      thursday: false,
      friday: false,
      saturday: false,
      sunday: false,
    });
    GUI.scheduleError = null;
    GUI.render();
    return;
  }
  if (action === 'calendar-remove') {
    GUI.scheduleDraft = GUI.scheduleDraft || [];
    GUI.scheduleDraft.splice(Number(element?.dataset.index), 1);
    GUI.scheduleError = null;
    GUI.render();
    return;
  }
  if (action === 'calendar-day') {
    const index = Number(element?.dataset.index);
    const day = element?.dataset.day;
    if (GUI.scheduleDraft?.[index] && day) GUI.scheduleDraft[index][day] = !GUI.scheduleDraft[index][day];
    GUI.render();
    return;
  }
  if (action === 'calendar-discard') {
    GUI.scheduleDraft = structuredClone(GUI.schedule?.tasks || []);
    GUI.scheduleError = null;
    GUI.render();
    return;
  }
  if (action === 'calendar-save') {
    const days = ['monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday'];
    const invalid = (GUI.scheduleDraft || []).some(task => !/^\d{2}:\d{2}$/.test(task.start_time || '')
      || !(Number(task.duration_seconds) > 0)
      || !days.some(day => task[day]));
    if (invalid) {
      GUI.scheduleError = 'Every task needs a valid start, positive duration and at least one day.';
      GUI.render();
      return;
    }
    GUI.scheduleSaving = true;
    GUI.render();
    try {
      const tasks = (GUI.scheduleDraft || []).map(task => {
        const [hours, minutes] = task.start_time.split(':').map(Number);
        return {
          start_seconds: hours * 3600 + minutes * 60,
          duration_seconds: Number(task.duration_seconds),
          ...Object.fromEntries(days.map(day => [day, Boolean(task[day])])),
        };
      });
      await guiApi('/api/schedule', { method: 'POST', body: { tasks } });
      await guiLoadState();
      GUI.scheduleError = null;
      guiToast('Mower schedule saved and verified.');
    } catch (error) {
      GUI.scheduleError = guiErrorDetail(error.payload || error);
      GUI.scheduleSource = GUI.schedule ? 'cached' : 'unavailable';
      GUI.render();
    } finally {
      GUI.scheduleSaving = false;
      GUI.render();
    }
    return;
  }
  if (action === 'window-add') {
    GUI.config = GUI.config || {};
    const windows = Array.isArray(GUI.config.available_windows) ? GUI.config.available_windows : [];
    const day = Number(element?.dataset.day);
    const existing = windows.filter(window => Number(window.day) === day);
    const candidate = existing.length ? Math.max(...existing.map(window => Number(window.end_hour))) : 9;
    const start = candidate < 23 ? candidate : 9;
    const end = Math.min(existing.length ? start + 2 : 18, 24);
    windows.push({ day, start_hour: start, end_hour: end });
    GUI.config.available_windows = windows;
    GUI.ruleErrors = {};
    GUI.render();
    return;
  }
  if (action === 'window-remove') {
    GUI.config = GUI.config || {};
    const windows = Array.isArray(GUI.config.available_windows) ? GUI.config.available_windows : [];
    windows.splice(Number(element?.dataset.index), 1);
    GUI.ruleErrors = {};
    GUI.render();
    return;
  }
  if (action === 'rules-discard') {
    GUI.config = structuredClone(GUI.savedConfig || GUI.config || {});
    GUI.ruleErrors = {};
    GUI.render();
    guiToast('Unsaved rule changes discarded.');
    return;
  }
  if (action === 'location-save' || action === 'season-save') {
    await guiSaveRules(false, false);
    return;
  }
  if (action === 'rules-save') {
    if (guiIsSmart()) await guiSaveRules(false, true);
    else await guiSaveWatchdogSettings();
    return;
  }
  if (action === 'rules-save-recalc') {
    await guiSaveRules(true, true);
  }
}

function guiToast(text, bad = false) {
  const root = document.getElementById('toasts');
  if (!root) return;
  const toast = document.createElement('div');
  toast.className = `toast${bad ? ' bad' : ''}`;
  toast.textContent = text;
  root.appendChild(toast);
  window.setTimeout(() => toast.remove(), 4500);
}

function guiReadConfigInput(input) {
  if (input.type === 'checkbox') return input.checked;
  if (input.tagName === 'SELECT' && ['true', 'false'].includes(input.value)) return input.value === 'true';
  if (input.type === 'number') return input.value === '' ? null : Number(input.value);
  return input.value;
}

function guiSyncRulesDirtyControls() {
  const dirty = guiRulesDirty();
  const chip = document.getElementById('rules-chip');
  if (chip) {
    chip.className = `chip ${dirty ? 'warn' : 'ok'}`;
    chip.textContent = dirty ? 'Unsaved changes' : 'Saved';
  }
  document.querySelectorAll('[data-action="rules-save"]').forEach(button => { button.disabled = !dirty || GUI.savingRules; });
  document.querySelectorAll('[data-action="rules-save-recalc"]').forEach(button => { button.disabled = !dirty || !guiIsSmart() || GUI.savingRules; });
  document.querySelectorAll('[data-action="rules-discard"]').forEach(button => { button.disabled = !dirty || GUI.savingRules; });
}

function guiSyncScheduleDirtyControls() {
  const dirty = guiScheduleDirty();
  const canEdit = guiScheduleCanEdit();
  document.querySelectorAll('[data-action="calendar-add"], [data-action="calendar-remove"], [data-action="calendar-day"]').forEach(button => { button.disabled = !canEdit; });
  document.querySelectorAll('[data-action="calendar-save"]').forEach(button => { button.disabled = !dirty || !canEdit; });
  document.querySelectorAll('[data-action="calendar-discard"]').forEach(button => { button.disabled = !dirty || GUI.scheduleSaving; });
  const chip = document.querySelector('[data-action="calendar-save"]')?.closest('.card')?.querySelector('.card-title .chip');
  if (chip) chip.textContent = dirty ? 'Unsaved changes' : guiScheduleSourceLabel();
}

document.addEventListener('input', event => {
  const draft = event.target.closest('[data-draft]');
  if (draft) {
    const key = draft.dataset.draft;
    GUI.drafts[key] = draft.type === 'number' ? Number(draft.value) : draft.value;
    if (key === 'mowMinutes') GUI.drafts.mowError = null;
    if (key === 'parkMinutes') GUI.drafts.parkError = null;
    if (key === 'estimateMinutes') GUI.estimateError = null;
  }
  const configInput = event.target.closest('[data-config]');
  if (configInput) {
    GUI.config = GUI.config || {};
    GUI.config[configInput.dataset.config] = guiReadConfigInput(configInput);
    delete GUI.ruleErrors[configInput.dataset.config];
    guiSyncRulesDirtyControls();
  }
  const scheduleInput = event.target.closest('[data-schedule-index]');
  if (scheduleInput) {
    const index = Number(scheduleInput.dataset.scheduleIndex);
    const task = GUI.scheduleDraft?.[index];
    if (task) {
      if (scheduleInput.dataset.scheduleField === 'start_time') {
        task.start_time = scheduleInput.value;
        const [hours, minutes] = scheduleInput.value.split(':').map(Number);
        task.start_seconds = hours * 3600 + minutes * 60;
      }
      if (scheduleInput.dataset.scheduleField === 'duration_hours') {
        task.duration_seconds = Number(scheduleInput.value) * 3600;
      }
      guiSyncScheduleDirtyControls();
    }
  }
});

document.addEventListener('change', async event => {
  const input = event.target;
  if (input.matches('[data-config]')) {
    GUI.config = GUI.config || {};
    const key = input.dataset.config;
    GUI.config[key] = guiReadConfigInput(input);
    if (['adaptive_enabled', 'dew_avoidance_enabled', 'heat_stress_protection', 'watchdog_enabled', 'dew_avoidance_auto'].includes(key)) {
      GUI.render();
    } else {
      guiSyncRulesDirtyControls();
    }
  }
  if (input.matches('[data-window-field]')) {
    const index = Number(input.dataset.windowIndex);
    const hour = Number(String(input.value).split(':')[0]);
    if (Number.isInteger(index) && GUI.config?.available_windows?.[index]) {
      GUI.config.available_windows[index][input.dataset.windowField] = hour;
      delete GUI.ruleErrors[`window-${index}`];
      guiSyncRulesDirtyControls();
    }
  }
  if (input.matches('[data-coverage-size]')) {
    const sessionId = guiRoute().arg;
    if (sessionId && GUI.sessionDetail) {
      try {
        GUI.sessionDetail.coverage = await guiApi(`/api/gps/coverage?session=${encodeURIComponent(sessionId)}&cell_m=${Number(input.value)}`);
        GUI.render();
      } catch (error) {
        guiToast(guiErrorDetail(error.payload || error), true);
      }
    }
  }
  if (input.matches('[data-reconnect]')) {
    try {
      const result = await guiApi(`/api/reconnect/toggle?enabled=${input.checked}`, { method: 'POST' });
      GUI.connection = { ...(GUI.connection || {}), auto_reconnect: result.auto_reconnect };
      GUI.render();
      guiToast(result.auto_reconnect ? 'Auto-reconnect enabled.' : 'Auto-reconnect disabled.');
    } catch (error) {
      input.checked = GUI.connection?.auto_reconnect === true;
      guiToast(guiErrorDetail(error.payload || error), true);
    }
  }
  if (input.matches('[data-snow]')) {
    localStorage.setItem('gui-snow', input.checked ? 'on' : 'off');
    guiRenderSnow();
  }
});

document.addEventListener('click', event => {
  const target = event.target.closest('[data-action]');
  if (!target || target.disabled) return;
  event.preventDefault();
  guiHandleAction(target.dataset.action, target).catch(error => {
    GUI.render();
    guiToast(guiErrorDetail(error.payload || error), true);
  });
});

document.addEventListener('keydown', event => {
  const current = event.target.closest('[role="tab"]');
  if (!current || !['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
  const tabs = [...current.closest('[role="tablist"]').querySelectorAll('[role="tab"]')];
  const index = tabs.indexOf(current);
  const nextIndex = event.key === 'Home' ? 0 : event.key === 'End' ? tabs.length - 1
    : (index + (event.key === 'ArrowRight' ? 1 : -1) + tabs.length) % tabs.length;
  event.preventDefault();
  GUI.pendingTabFocus = tabs[nextIndex].id;
  tabs[nextIndex].focus();
  tabs[nextIndex].click();
});

document.getElementById('dlg')?.addEventListener('cancel', event => {
  event.preventDefault();
  guiCloseDialog();
});

document.getElementById('dlg')?.addEventListener('keydown', event => {
  if (event.key !== 'Tab') return;
  const dialog = event.currentTarget;
  const focusable = [...dialog.querySelectorAll('button:not(:disabled), [href], input:not(:disabled), select:not(:disabled), textarea:not(:disabled), [tabindex="0"]')]
    .filter(element => element.offsetParent !== null);
  if (!focusable.length) return;
  const first = focusable[0];
  const last = focusable.at(-1);
  if (event.shiftKey && (document.activeElement === first || !dialog.contains(document.activeElement))) {
    event.preventDefault();
    last.focus();
  } else if (!event.shiftKey && document.activeElement === last) {
    event.preventDefault();
    first.focus();
  }
});

window.addEventListener('hashchange', async () => {
  const route = guiRoute();
  const routeKey = `${route.view}/${route.sub || ''}/${route.arg || ''}`;
  const pendingTabFocus = GUI.pendingTabFocus;
  GUI.pendingTabFocus = null;
  guiRenderRoute(!pendingTabFocus);
  const focusId = pendingTabFocus || `h-${route.view}`;
  requestAnimationFrame(() => document.getElementById(focusId)?.focus({ preventScroll: true }));
  if (!GUI.initialized) return;

  const refreshed = await guiLoadState({ render: false, preserveDrafts: true });
  const current = guiRoute();
  if (!refreshed || `${current.view}/${current.sub || ''}/${current.arg || ''}` !== routeKey) return;
  GUI.render(false);
  requestAnimationFrame(() => document.getElementById(focusId)?.focus({ preventScroll: true }));
});
window.addEventListener('DOMContentLoaded', async () => {
  GUI.route = guiRoute();
  GUI.render(false);
  await guiLoadState();
  GUI.initialized = true;
});
