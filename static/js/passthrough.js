import { apiJson, notify } from './utils.js';

export function passthroughCard(node, vmid) {
  const base = `/api/vm/${node}/${vmid}/passthrough`;
  return {
    loaded: false, loading: false, busy: false, error: '',
    current: [], pci: [], usb: [], mappings: { pci: [], usb: [] }, warnings: [],
    q35: false, pcie: false, kind: 'pci', choice: '',
    // Option values are "<source>|<id>".
    get options() {
      return [
        ...this.mappings[this.kind].map(m => ({ value: `mapping|${m.id}`, label: `Mapping: ${m.id}` })),
        ...this[this.kind].map(d => ({ value: `device|${d.id}`, label: d.label })),
      ];
    },
    async load() {
      this.loading = true; this.error = '';
      try {
        Object.assign(this, await apiJson(base));
        this.loaded = true;
      } catch (e) { this.error = e.message; }
      finally { this.loading = false; }
    },
    async change(url, options) {
      this.busy = true; this.error = '';
      try {
        const r = await apiJson(url, options);
        notify(r.message, 'success');
        this.choice = '';
        await this.load();
      } catch (e) { this.error = e.message; }
      finally { this.busy = false; }
    },
    add() {
      const [source, id] = this.choice.split('|');
      return this.change(base, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ kind: this.kind, source, id, pcie: this.kind === 'pci' && this.pcie }),
      });
    },
    remove(key) {
      if (!confirm(`Remove ${key} from VM ${vmid}?`)) return;
      return this.change(`${base}/${key}`, { method: 'DELETE' });
    },
  };
}
