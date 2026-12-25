// The VM list: filtering and sorting in the browser, kept current by polling.
import * as ProxUtils from './utils.js';

// The guest agent can take seconds to answer, so ask only a few at a time.
const IP_REQUESTS = 3;

export function vmList() {
  const params = new URLSearchParams(window.location.search);
  return {
    guests: [],
    search: '', status: '', type: '', node: '', tag: '',
    sort: params.get('sort') || 'cpu',
    order: params.get('order') || 'desc',
    ips: {},
    selected: [],
    migrateTarget: '',
    backupStorages: null,
    backupStorage: '',
    bulkBusy: false,
    _asked: new Set(),
    _queue: [],
    _busy: 0,
    _poller: null,

    init() {
      this.guests = JSON.parse(document.getElementById('vmListData').textContent);
      this.fetchIps();
      this._poller = ProxUtils.createAdaptivePoller(() => this.load(), 5000);
    },
    destroy() { this._poller?.destroy(); },

    async load() {
      try {
        const data = await ProxUtils.apiJson('/api/resources');
        // An empty answer is more likely a connection hiccup than no guests.
        if (Array.isArray(data) && data.length) this.guests = data;
        this.fetchIps();
      } catch (e) {
        console.error('Error refreshing guests:', e);
      }
    },

    key: (vm) => `${vm.node}/${vm.vmid}`,
    url: (vm) => `/vm/${vm.node}/${vm.vmid}`,
    cap: (s) => (s ? s[0].toUpperCase() + s.slice(1) : 'Unknown'),
    cpu: (vm) => (vm.cpu || 0) * 100,
    mem: (vm) => (vm.maxmem ? (vm.mem || 0) / vm.maxmem * 100 : 0),
    bar: (pct) => (pct > 80 ? 'crit' : pct > 60 ? 'hot' : 'okc'),
    tagsOf: (vm) => String(vm.tags || '').split(/[;, ]+/).filter(Boolean),

    get nodes() { return [...new Set(this.guests.map((g) => g.node))].sort(); },
    get tags() { return [...new Set(this.guests.flatMap((g) => this.tagsOf(g)))].sort(); },

    get rows() {
      const q = this.search.trim().toLowerCase();
      const by = {
        name: (g) => String(g.name || '').toLowerCase(),
        cpu: (g) => g.cpu || 0,
        mem: (g) => g.mem || 0,
        memory: (g) => g.mem || 0,
      }[this.sort] || ((g) => g.cpu || 0);
      const dir = this.order === 'asc' ? 1 : -1;
      return this.guests
        .filter((g) => (!this.type || g.type === this.type)
          && (!this.node || g.node === this.node)
          && (!this.tag || this.tagsOf(g).includes(this.tag))
          && (!this.status || (this.status === 'template' ? !!g.template : !g.template && g.status === this.status))
          && (!q || [g.name, g.vmid, g.node, ...(this.ips[this.key(g)] || [])].join(' ').toLowerCase().includes(q)))
        // VMID breaks ties so idle guests don't swap places on every refresh.
        .sort((a, b) => (by(a) > by(b) ? dir : by(a) < by(b) ? -dir : a.vmid - b.vmid));
    },

    sortBy(column) {
      this.order = this.sort === column && this.order === 'desc' ? 'asc' : 'desc';
      this.sort = column;
    },

    // Only what is both ticked and on screen: a filter must not hide targets.
    get picked() { return this.rows.filter((g) => this.selected.includes(this.key(g))); },
    get allPicked() { return this.rows.length > 0 && this.picked.length === this.rows.length; },
    toggleAll() { this.selected = this.allPicked ? [] : this.rows.map((g) => this.key(g)); },

    // Which of the picked guests an action makes sense for.
    eligible(action) {
      return this.picked.filter((g) => {
        if (g.template) return false;
        if (action === 'start') return g.status === 'stopped';
        if (action === 'shutdown' || action === 'stop') return g.status === 'running';
        if (action === 'migrate') return g.node !== this.migrateTarget;
        return true;
      });
    },

    async bulk(action) {
      const guests = this.eligible(action);
      if (!guests.length) { ProxUtils.notify('None of the selected guests can do that', 'warning'); return; }
      const names = guests.map((g) => g.name || g.vmid).join(', ');
      const verb = { start: 'Start', shutdown: 'Shut down', stop: 'Force stop', migrate: 'Migrate', backup: 'Back up' }[action];
      if (!confirm(`${verb} ${guests.length} guest(s): ${names}?`)) return;
      this.bulkBusy = true;
      // One after another, so a large selection doesn't flood the API.
      for (const g of guests) {
        if (action === 'backup') await this.backup(g);
        else if (action === 'migrate') {
          const body = new FormData();
          body.append('target_node', this.migrateTarget);
          await ProxUtils.powerAction(`${this.url(g)}/migrate`, body);
        } else await ProxUtils.powerAction(`${this.url(g)}/${action}`);
      }
      this.bulkBusy = false;
      this.selected = [];
    },

    async backup(g) {
      try {
        const r = await ProxUtils.apiJson(`/api/backups/guest/${g.vmid}/run`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ storage: this.backupStorage, mode: 'snapshot', compress: 'zstd' }),
        });
        ProxUtils.notify(r.message, 'info');
        ProxUtils.watchTask(r.upid, `Backup of ${g.name || g.vmid}`);
      } catch (e) {
        ProxUtils.notify(`Backup of ${g.name || g.vmid}: ${e.message}`, 'error', 15000);
      }
    },

    async loadBackupStorages() {
      if (this.backupStorages) return;
      this.backupStorages = [];
      try {
        const list = await ProxUtils.apiJson('/api/backups/storages');
        // The same storage name can exist on several nodes.
        this.backupStorages = [...new Set(list.map((s) => s.storage))];
      } catch (e) {
        this.backupStorages = null;
        ProxUtils.notify('Could not list backup storages: ' + e.message, 'error');
      }
    },

    // Asked once per guest each time it is seen running.
    fetchIps() {
      for (const g of this.guests) {
        const key = this.key(g);
        if (g.status !== 'running') { this._asked.delete(key); delete this.ips[key]; continue; }
        if (!this._asked.has(key)) { this._asked.add(key); this._queue.push(g); }
      }
      this.pump();
    },

    pump() {
      while (this._busy < IP_REQUESTS && this._queue.length) {
        const g = this._queue.shift();
        this._busy++;
        ProxUtils.apiJson(`/api/vm/${g.node}/${g.vmid}/ips`)
          .then((ips) => { if (Array.isArray(ips)) this.ips[this.key(g)] = ips; })
          .catch(() => {})
          .finally(() => { this._busy--; this.pump(); });
      }
    },
  };
}
