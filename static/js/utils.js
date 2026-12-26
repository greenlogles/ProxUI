// static/js/utils.js — shared frontend helpers (ES module)

export function escapeHtml(text) {
  const div = document.createElement('div');
  div.textContent = text == null ? '' : String(text);
  return div.innerHTML;
}

export function formatBytes(bytes, decimals = 1) {
  if (!bytes || bytes <= 0) return '0 B';
  const k = 1024;
  const units = ['B', 'KB', 'MB', 'GB', 'TB', 'PB'];
  const i = Math.floor(Math.log(bytes) / Math.log(k));
  return `${(bytes / Math.pow(k, i)).toFixed(decimals)} ${units[i]}`;
}

export function formatUptime(seconds) {
  seconds = Number(seconds) || 0;
  const days = Math.floor(seconds / 86400);
  const hours = Math.floor((seconds % 86400) / 3600);
  if (days > 0) return `${days}d ${hours}h`;
  const mins = Math.floor((seconds % 3600) / 60);
  return `${hours}h ${mins}m`;
}

export const TASK_TYPE_NAMES = {
  qmstart: 'Start VM', qmstop: 'Stop VM', qmshutdown: 'Shutdown VM',
  qmreset: 'Reset VM', qmreboot: 'Reboot VM', qmigrate: 'Migrate VM',
  qmclone: 'Clone VM', qmcreate: 'Create VM', qmdestroy: 'Destroy VM',
  qmtemplate: 'Create VM template', qmrestore: 'Restore VM',
  vzstart: 'Start Container', vzstop: 'Stop Container', vzshutdown: 'Shutdown Container',
  vzmigrate: 'Migrate Container', vzclone: 'Clone Container', vzcreate: 'Create Container',
  vzdestroy: 'Destroy Container', vzdump: 'Backup Container',
  vzrestore: 'Restore Container',
  download: 'Download ISO', aptupdate: 'Update package database',
  startall: 'Bulk start VMs and Containers', stopall: 'Bulk stop VMs and Containers',
  srvreload: 'SRV networking - reload', vncproxy: 'VNC Console',
  clusterjoin: 'Add node to cluster', resize: 'Disk resize',
  imgdel: 'Delete storage volume',
};

export function taskTypeName(type) {
  return TASK_TYPE_NAMES[type] || (type ? String(type).toUpperCase() : 'UNKNOWN');
}

// Items from /api/activity: native Proxmox tasks (source "pve") and ProxUI
// jobs (source "proxui") share one shape.
export function activityTitle(item) {
  if (item.title) return item.title;
  const name = taskTypeName(item.type);
  return item.vmid ? `${name} ${item.vmid}` : name;
}

export function activityUrl(item) {
  return `/tasks/${encodeURIComponent(item.id)}`;
}

export function activityVmUrl(item) {
  if (!item.vmid || !item.node) return null;
  return `/vm/${encodeURIComponent(item.node)}/${encodeURIComponent(item.vmid)}`;
}

export function activityIsActive(item) {
  return item.status === 'running' || item.status === 'queued';
}

const ACTIVITY_STATUS = {
  running: { label: 'Running', pill: 'info', color: 'primary', icon: 'bi-arrow-repeat spin' },
  queued:  { label: 'Queued',  pill: 'info', color: 'secondary', icon: 'bi-clock' },
  ok:      { label: 'OK',      pill: 'ok',   color: 'success', icon: 'bi-check-circle' },
  warning: { label: 'Warnings', pill: 'maint', color: 'warning', icon: 'bi-exclamation-triangle' },
  failed:  { label: 'Failed',  pill: 'err',  color: 'danger', icon: 'bi-x-circle' },
};
const ACTIVITY_STATUS_UNKNOWN = { label: 'Unknown', pill: 'info', color: 'secondary', icon: 'bi-dash-circle' };

export function activityStatus(item) {
  return ACTIVITY_STATUS[item?.status] || ACTIVITY_STATUS_UNKNOWN;
}

export function formatDuration(secs) {
  if (secs == null || secs < 0) return '';
  secs = Math.floor(secs);
  if (secs < 60) return `${secs}s`;
  if (secs < 3600) return `${Math.floor(secs / 60)}m ${secs % 60}s`;
  return `${Math.floor(secs / 3600)}h ${Math.floor((secs % 3600) / 60)}m`;
}

export function activityDuration(item) {
  if (!item.started_at) return '';
  if (item.ended_at) return formatDuration(item.ended_at - item.started_at);
  if (activityIsActive(item)) return formatDuration(Date.now() / 1000 - item.started_at);
  return '';
}

const DEMO_MODE = window.DEMO_MODE === true;

export async function apiFetch(url, options = {}) {
  const response = await fetch(url, options);
  if (!response.ok) {
    let errorMessage;
    try {
      const data = await response.clone().json();
      errorMessage = data.error || data.message || response.statusText;
      if (response.status === 401 && data.error === 'Login required') {
        window.location.href = '/login?next=' + encodeURIComponent(location.pathname + location.search);
      }
    } catch {
      errorMessage = response.statusText;
    }
    if (DEMO_MODE && (response.status === 403 || response.status === 401)) {
      errorMessage = 'Demo mode: This action requires write permissions that are not available in the demo.';
    }
    const error = new Error(errorMessage);
    error.status = response.status;
    error.response = response;
    throw error;
  }
  return response;
}

export async function apiJson(url, options = {}) {
  return (await apiFetch(url, options)).json();
}

/**
 * Adaptive poller: calls fn() on a base interval when the tab is active,
 * backs off exponentially when hidden, stops after the 10-minute step,
 * and immediately refreshes + resets when the tab becomes visible again.
 *
 * Backoff when hidden: baseMs → 60s → 2m → 5m → 10m → stop
 */
export function createAdaptivePoller(fn, baseMs = 30000) {
  const hiddenDelays = [60_000, 120_000, 300_000, 600_000];
  let timerId = null;
  let hiddenCount = 0;
  let active = true;

  function scheduleNext() {
    if (!active) return;
    const delay = (document.hidden && hiddenCount > 0)
      ? hiddenDelays[Math.min(hiddenCount - 1, hiddenDelays.length - 1)]
      : baseMs;
    timerId = setTimeout(tick, delay);
  }

  function tick() {
    timerId = null;
    if (!active) return;
    if (document.hidden) {
      hiddenCount++;
      if (hiddenCount > hiddenDelays.length) return; // stop; resumes on focus
    } else {
      hiddenCount = 0;
      fn();
    }
    scheduleNext();
  }

  function onVisible() {
    if (!active || document.hidden) return;
    clearTimeout(timerId);
    timerId = null;
    hiddenCount = 0;
    fn();
    scheduleNext();
  }

  document.addEventListener('visibilitychange', onVisible);
  scheduleNext();

  return {
    destroy() {
      active = false;
      clearTimeout(timerId);
      document.removeEventListener('visibilitychange', onVisible);
    },
  };
}

/**
 * Format a Unix timestamp (seconds) for a chart x-axis label, using the
 * *browser's* local timezone — Date's locale methods are always
 * timezone-correct for whoever is viewing the page, unlike formatting the
 * timestamp on the server (which depends on the server/container's own
 * timezone and is frequently wrong, e.g. Docker images defaulting to UTC).
 */
export function formatChartLabel(unixSeconds, timeframe) {
  const d = new Date(unixSeconds * 1000);
  switch (timeframe) {
    case 'hour':
    case 'day':
      return d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
    case 'week':
      return d.toLocaleDateString([], { month: '2-digit', day: '2-digit' }) + ' ' +
        d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
    case 'month':
      return d.toLocaleDateString([], { month: '2-digit', day: '2-digit' });
    default: // year
      return d.toLocaleDateString([], { year: 'numeric', month: '2-digit' });
  }
}

/** Format a Unix timestamp (seconds) as a full local date+time string. */
export function formatDateTime(unixSeconds) {
  if (!unixSeconds) return 'Unknown';
  return new Date(unixSeconds * 1000).toLocaleString([], {
    year: 'numeric', month: '2-digit', day: '2-digit',
    hour: '2-digit', minute: '2-digit', second: '2-digit',
  });
}

export function notify(message, type = 'info', ms = 5000) {
  const cls = type === 'error' ? 'danger' : type;
  const el = document.createElement('div');
  el.className = `alert alert-${cls} alert-dismissible fade show mb-0`;
  el.textContent = message;
  const btn = document.createElement('button');
  btn.type = 'button';
  btn.className = 'btn-close';
  btn.setAttribute('data-bs-dismiss', 'alert');
  el.appendChild(btn);
  let stack = document.getElementById('toastStack');
  if (!stack) {
    stack = document.createElement('div');
    stack.id = 'toastStack';
    stack.className = 'position-fixed d-flex flex-column gap-2';
    stack.style.cssText = 'top:20px;right:20px;z-index:10000;min-width:300px;max-height:90vh;overflow-y:auto;';
    document.body.appendChild(stack);
  }
  stack.appendChild(el);
  setTimeout(() => el.remove(), ms);
}

// Tasks started from this tab whose outcome hasn't been reported yet. Kept in
// sessionStorage so a page change doesn't lose them.
const WATCH_KEY = 'watchedTasks';
let watchTimer = null;

const watched = () => JSON.parse(sessionStorage.getItem(WATCH_KEY) || '{}');

export function watchTask(upid, label) {
  sessionStorage.setItem(WATCH_KEY, JSON.stringify({ ...watched(), [upid]: { label, since: Date.now() } }));
  resumeTaskWatch();
}

export function resumeTaskWatch() {
  if (watchTimer || !Object.keys(watched()).length) return;
  watchTimer = setTimeout(checkWatchedTasks, 1500);
}

async function checkWatchedTasks() {
  for (const [upid, task] of Object.entries(watched())) {
    let status;
    try {
      status = await apiJson(`/api/task-status/${encodeURIComponent(upid)}`);
    } catch {
      // Keep trying for an hour, then give up quietly.
      if (Date.now() - task.since < 3600_000) continue;
    }
    if (status?.running) continue;
    const left = watched();
    delete left[upid];
    sessionStorage.setItem(WATCH_KEY, JSON.stringify(left));
    if (!status) continue;
    if (status.exitstatus === 'OK') notify(`${task.label} succeeded`, 'success');
    else if (status.exitstatus.startsWith('WARNINGS')) notify(`${task.label} finished with ${status.exitstatus.toLowerCase()}`, 'warning', 15000);
    else notify(`${task.label} failed: ${status.exitstatus || 'unknown error'}`, 'error', 30000);
  }
  watchTimer = null;
  resumeTaskWatch();
}

// Runs a power action in place: no reload, and the outcome arrives as a toast.
export async function powerAction(url, body) {
  try {
    const result = await apiJson(url, { method: 'POST', headers: { Accept: 'application/json' }, body });
    notify(result.message || 'Requested', 'info');
    if (result.task) watchTask(result.task.upid, result.task.label);
    return true;
  } catch (e) {
    notify(e.message, 'error', 15000);
    return false;
  }
}

// Forms marked data-power are sent this way. The form still works as a plain
// POST if this script never loads.
document.addEventListener('submit', async (event) => {
  const form = event.target.closest('form[data-power]');
  if (!form || event.defaultPrevented) return;
  event.preventDefault();
  const button = form.querySelector('[type=submit]');
  if (button) button.disabled = true;
  await powerAction(form.getAttribute('action'));
  if (button) button.disabled = false;
});
