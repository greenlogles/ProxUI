import { apiJson, notify } from './utils.js';

export function resourceMappings() {
  return {
    loading: false, loaded: false, busy: false, devicesLoading: false, error: '',
    entries: [], nodes: [], devices: { pci: [], usb: [] },
    form: { kind: 'pci', node: '', device: '', mapping: '' },
    init() { this.load(); },
    get names() {
      return [...new Set(this.entries.filter(e => e.kind === this.form.kind).map(e => e.mapping))];
    },
    async load() {
      this.loading = true; this.error = '';
      try {
        Object.assign(this, await apiJson('/api/cluster/mappings'));
        this.loaded = true;
      } catch (e) { this.error = e.message; }
      finally { this.loading = false; }
    },
    async loadDevices() {
      const node = this.form.node;
      this.form.device = '';
      this.devices = { pci: [], usb: [] };
      if (!node) return;
      this.devicesLoading = true; this.error = '';
      try {
        const devices = await apiJson(`/api/node/${node}/mappable-devices`);
        if (this.form.node === node) this.devices = devices;
      } catch (e) { this.error = e.message; }
      finally { this.devicesLoading = false; }
    },
    async send(method, body) {
      this.busy = true; this.error = '';
      try {
        const r = await apiJson('/api/cluster/mappings', {
          method,
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(body),
        });
        notify(r.message, 'success');
        await this.load();
        return true;
      } catch (e) { this.error = e.message; }
      finally { this.busy = false; }
    },
    async add() {
      if (await this.send('POST', this.form)) this.form.device = '';
    },
    remove(e) {
      const last = this.entries.filter(x => x.kind === e.kind && x.mapping === e.mapping).length === 1;
      const what = last ? `Delete mapping ${e.mapping}?` : `Remove the ${e.node} device from ${e.mapping}?`;
      if (!confirm(`${what} VMs that use it on ${e.node} will not start there.`)) return;
      return this.send('DELETE', { kind: e.kind, mapping: e.mapping, raw: e.raw });
    },
  };
}
