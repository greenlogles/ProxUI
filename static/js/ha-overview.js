import { apiJson, notify } from './utils.js';

const KINDS = [
  { value: 'node-affinity/positive', type: 'node-affinity', label: 'Run on these nodes' },
  { value: 'node-affinity/negative', type: 'node-affinity', label: 'Avoid these nodes' },
  { value: 'resource-affinity/positive', type: 'resource-affinity', label: 'Keep guests on the same node' },
  { value: 'resource-affinity/negative', type: 'resource-affinity', label: 'Keep guests on separate nodes' },
];

export function haOverview() {
  return {
    loading: false, loaded: false, busy: false, error: '',
    status: [], resources: [], rules: [], nodes: [], warnings: [], rulesSupported: false,
    // Kept after closing: Alpine re-evaluates the form's bindings while removing it.
    editing: false, form: {}, kinds: KINDS,
    init() { this.load(); },
    get isNodeRule() { return this.form.kind.startsWith('node-affinity'); },
    effect(r) {
      const label = KINDS.find(k => k.value === `${r.type}/${r.affinity}`)?.label || r.type;
      const nodes = r.nodes.map(n => (n.priority ? `${n.name} (${n.priority})` : n.name)).join(', ');
      return nodes ? `${label}: ${nodes}${r.strict ? ', strict' : ''}` : label;
    },
    async load() {
      this.loading = true; this.error = '';
      try {
        Object.assign(this, await apiJson('/api/cluster/ha'));
        this.loaded = true;
      } catch (e) { this.error = e.message; }
      finally { this.loading = false; }
    },
    edit(r) {
      this.form = {
        existing: !!r, rule: r?.rule || '', type: r?.type || 'node-affinity',
        kind: r ? `${r.type}/${r.affinity}` : KINDS[0].value,
        resources: [...(r?.resources || [])],
        nodes: (r?.nodes || []).map(n => n.name),
        priorities: Object.fromEntries((r?.nodes || []).map(n => [n.name, n.priority])),
        strict: !!r?.strict, comment: r?.comment || '', digest: r?.digest,
      };
      this.editing = true;
    },
    async send(method, rule, body) {
      this.busy = true; this.error = '';
      try {
        const r = await apiJson('/api/cluster/ha/rules' + (rule ? `/${rule}` : ''), {
          method,
          headers: { 'Content-Type': 'application/json' },
          body: body ? JSON.stringify(body) : undefined,
        });
        notify(r.message, 'success');
        this.editing = false;
        await this.load();
      } catch (e) { this.error = e.message; }
      finally { this.busy = false; }
    },
    save() {
      const f = this.form;
      const [type, affinity] = f.kind.split('/');
      const body = {
        rule: f.rule, type, affinity, resources: f.resources, comment: f.comment, digest: f.digest,
        strict: f.strict,
        nodes: f.nodes.map(name => ({ name, priority: f.priorities[name] || '' })),
      };
      return f.existing ? this.send('PUT', f.rule, body) : this.send('POST', '', body);
    },
    toggle(r) { return this.send('PUT', r.rule, { type: r.type, disable: !r.disabled, digest: r.digest }); },
    remove(r) {
      if (!confirm(`Delete HA rule ${r.rule}?`)) return;
      return this.send('DELETE', r.rule);
    },
  };
}
