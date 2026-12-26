import { apiJson, notify } from './utils.js';

export function haCard(node, vmid) {
  const base = `/api/vm/${node}/${vmid}`;
  return {
    loaded: false, loading: false, busy: false, error: '',
    resource: null, current: '', jobs: [], targets: [], warnings: [],
    ha: { state: 'started', max_restart: 1, max_relocate: 1 },
    job: { target: '', schedule: '*/15' },
    when(epoch) { return epoch ? new Date(epoch * 1000).toLocaleString() : 'never'; },
    async load() {
      this.loading = true; this.error = '';
      try {
        const data = await apiJson(`${base}/ha`);
        this.resource = data.resource;
        this.current = data.current || '';
        this.jobs = data.jobs;
        this.targets = data.targets;
        this.warnings = data.warnings;
        this.ha = data.resource
          ? {
              state: data.resource.state,
              max_restart: data.resource.max_restart ?? 1,
              max_relocate: data.resource.max_relocate ?? 1,
            }
          : { state: data.running ? 'started' : 'stopped', max_restart: 1, max_relocate: 1 };
        this.loaded = true;
      } catch (e) { this.error = e.message; }
      finally { this.loading = false; }
    },
    async send(path, method, body) {
      this.busy = true; this.error = '';
      try {
        const r = await apiJson(`${base}/${path}`, {
          method,
          headers: { 'Content-Type': 'application/json' },
          body: body ? JSON.stringify(body) : undefined,
        });
        notify(r.message, 'success');
        await this.load();
      } catch (e) { this.error = e.message; }
      finally { this.busy = false; }
    },
    saveHa() {
      if (!confirm(`Let HA keep guest ${vmid} ${this.ha.state}?`)) return;
      return this.send('ha', 'PUT', this.ha);
    },
    removeHa() {
      if (!confirm(`Remove guest ${vmid} from HA?`)) return;
      return this.send('ha', 'DELETE');
    },
    addJob() { return this.send('replication', 'POST', this.job); },
    runJob(j) { return this.send(`replication/${j.id}/run`, 'POST'); },
    toggleJob(j) { return this.send(`replication/${j.id}`, 'PUT', { disable: !j.disabled }); },
    removeJob(j) {
      if (!confirm(`Remove replication job ${j.id}? The copy on ${j.target} is deleted.`)) return;
      return this.send(`replication/${j.id}`, 'DELETE');
    },
  };
}
