import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from 'react';
import { getRayfinClient, type AppClient } from '@/lib/rayfin-client';
import { parseSnapshot, type LineageSnapshot } from './lineage';

type Schema = AppClient['functions'];
type Out<K extends keyof Schema> = Awaited<ReturnType<Schema[K]['invoke']>>;
type Access = Out<'whoami'>;
type Workspace = Out<'listWorkspaces'>[number];
type Item = Out<'listItems'>[number];
type Profile = Out<'getProfiles'>[number];
type Config = Profile['config'];
type Request = Parameters<Schema['startAction']['invoke']>[0]['request'];
type Job = Out<'getJob'>;
type Run = Out<'listRuns'>[number];

const ITEM_TYPES = ['DataBuildToolJob', 'Notebook', 'DataPipeline', 'Lakehouse', 'Warehouse', 'SemanticModel', 'Report'];
const SOURCES: { key: keyof Config['sources']; label: string }[] = [
  { key: 'dbt', label: 'dbt jobs (manifest + compiled SQL)' },
  { key: 'notebooks', label: 'Notebooks (Spark SQL / PySpark)' },
  { key: 'pipelines', label: 'Pipelines (Copy activities)' },
  { key: 'semanticModels', label: 'Semantic models (TMDL + DAX)' },
  { key: 'reports', label: 'Reports (PBIR visuals)' },
];
const DONE = new Set(['Completed', 'Failed', 'Cancelled', 'Deduped']);

const emptyConfig = (): Config => ({
  workspaces: [], crossWorkspace: true, direction: 'both', itemTypes: [], items: [], excludeItems: [],
  excludeWorkspaces: [], sources: { dbt: true, notebooks: true, pipelines: true, semanticModels: true, reports: true },
  columns: 'delta', maxItems: 300, replaceScope: true, keepRuns: 0, graph: false,
});

const request = (action: Request['action'], extra: Partial<Request> = {}): Request => ({
  action, config: null, runIds: [], keepRuns: 0, olderThanDays: 0, dryRun: false, vacuumHours: 168, ...extra,
});

const message = (error: unknown) => error instanceof Error ? error.message : 'The request failed';
const toggle = (values: string[], value: string, on: boolean) =>
  on ? [...new Set([...values, value])] : values.filter((entry) => entry !== value);

async function fn() { return (await getRayfinClient()).functions; }

/** Tracks one notebook job started by the app until Fabric reports a terminal state. */
type JobState = { label: string; state: Job | null; error?: string; startedAt: number };

function useJob(onDone: () => void) {
  const [job, setJob] = useState<JobState>();
  const [now, setNow] = useState(() => Date.now());
  const timer = useRef<ReturnType<typeof setTimeout>>(undefined);
  useEffect(() => () => clearTimeout(timer.current), []);
  const start = useCallback(async (label: string, body: Request) => {
    clearTimeout(timer.current);
    const startedAt = Date.now();
    setJob({ label, state: null, startedAt });
    try {
      const started = await (await fn()).startAction.invoke({ request: body });
      const poll = async (attempt: number) => {
        try {
          const state = await (await fn()).getJob.invoke(started);
          setJob({ label, state, startedAt });
          if (DONE.has(state.status)) { onDone(); return; }
        } catch (error) {
          if (attempt >= 3) { setJob({ label, state: null, error: message(error), startedAt }); return; }
        }
        timer.current = setTimeout(() => void poll(attempt + 1), 5_000);
      };
      timer.current = setTimeout(() => void poll(0), 2_000);
    } catch (error) {
      setJob({ label, state: null, error: message(error), startedAt });
    }
  }, [onDone]);
  const busy = !!job && !job.error && !DONE.has(job.state?.status ?? '');
  useEffect(() => {
    if (!busy) return;
    const tick = setInterval(() => setNow(Date.now()), 1_000);
    return () => clearInterval(tick);
  }, [busy]);
  const elapsed = job ? Math.max(0, Math.round((now - job.startedAt) / 1000)) : 0;
  return { job, start, busy, elapsed };
}

const JobContext = createContext<{ job?: JobState; busy: boolean; elapsed: number }>({ busy: false, elapsed: 0 });
const clock = (seconds: number) => `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, '0')}`;

/** Inline state of the job started from this panel: running with elapsed time, or finished. */
function JobHint({ labels }: { labels: string[] }) {
  const { job, busy, elapsed } = useContext(JobContext);
  if (!job || !labels.includes(job.label)) return null;
  if (job.error) return <p className="manage-hint text-300 text-destructive" role="alert">{job.label} could not start: {job.error}</p>;
  if (busy) return (
    <p className="manage-hint text-300" role="status" aria-live="polite" data-running="true">
      <span className="manage-spinner" aria-hidden="true" />
      {job.label} is running in Fabric ({job.state?.status ?? 'Starting'}, {clock(elapsed)}). Results appear here when it finishes.
    </p>
  );
  const ok = job.state?.status === 'Completed';
  return <p className={`manage-hint text-300 ${ok ? 'text-primary' : 'text-destructive'}`} role="status">
    {job.label} {ok ? 'finished, results refreshed.' : `ended: ${job.state?.status}.`}
  </p>;
}

/** Button label that switches to a running state while its own job is in progress. */
function useRunningLabel(label: string, idle: string) {
  const { job, busy } = useContext(JobContext);
  return busy && job?.label === label ? 'Running…' : idle;
}

function JobCard() {
  const { job, busy, elapsed } = useContext(JobContext);
  if (!job) return null;
  const status = job.error ? 'Failed to start' : job.state?.status ?? 'Starting';
  const summary = job.state?.summary;
  let pretty = summary;
  try { if (summary) pretty = JSON.stringify(JSON.parse(summary), null, 2); } catch { /* keep raw */ }
  return (
    <section className="manage-job" role="status" aria-live="polite" data-status={status} data-running={busy || undefined}>
      <p className="text-200 font-semibold tracking-widest text-primary">NOTEBOOK JOB</p>
      <h3 className="text-400 font-semibold flex items-center gap-200">
        {busy && <span className="manage-spinner" aria-hidden="true" />}
        {job.label}: {status}{busy && ` · ${clock(elapsed)}`}
      </h3>
      {busy && <p className="text-300 text-muted-foreground">Running inside Fabric. Other jobs are disabled until it finishes; a scan takes a few minutes.</p>}
      {job.error && <p className="text-300 text-destructive">{job.error}</p>}
      {job.state?.failure && <pre className="manage-pre text-destructive">{job.state.failure}</pre>}
      {pretty && <details><summary className="text-200">Job summary</summary><pre className="manage-pre">{pretty}</pre></details>}
    </section>
  );
}

function Panel({ title, intro, children }: { title: string; intro?: string; children: ReactNode }) {
  return (
    <section className="manage-panel">
      <h2 className="text-500 font-heading font-semibold">{title}</h2>
      {intro && <p className="text-300 text-muted-foreground mb-400">{intro}</p>}
      {children}
    </section>
  );
}

function ScanTab({ start, busy }: { start: (label: string, body: Request) => Promise<void>; busy: boolean }) {
  const [workspaces, setWorkspaces] = useState<Workspace[]>();
  const scanLabel = useRunningLabel('Scan', 'Run scan now');
  const [profiles, setProfiles] = useState<Profile[]>([]);
  const [items, setItems] = useState<Record<string, Item[] | 'loading' | string>>({});
  const [config, setConfig] = useState<Config>(emptyConfig);
  const [name, setName] = useState('');
  const [filter, setFilter] = useState('');
  const [error, setError] = useState('');
  const [saved, setSaved] = useState('');
  const set = <K extends keyof Config>(key: K, value: Config[K]) => setConfig((old) => ({ ...old, [key]: value }));

  useEffect(() => {
    void (async () => {
      try {
        const api = await fn();
        const [found, stored] = await Promise.all([api.listWorkspaces.invoke(), api.getProfiles.invoke()]);
        setWorkspaces(found);
        setProfiles(stored);
      } catch (reason) { setError(message(reason)); }
    })();
  }, []);

  const loadItems = async (workspaceId: string) => {
    if (items[workspaceId]) return;
    setItems((old) => ({ ...old, [workspaceId]: 'loading' }));
    try {
      const found = await (await fn()).listItems.invoke({ workspaceId });
      setItems((old) => ({ ...old, [workspaceId]: found }));
    } catch (reason) { setItems((old) => ({ ...old, [workspaceId]: message(reason) })); }
  };

  const role = (id: string) => config.workspaces.includes(id) ? 'scan' : config.excludeWorkspaces.includes(id) ? 'exclude' : '';
  const setRole = (id: string, value: string) => {
    setConfig((old) => ({ ...old, workspaces: toggle(old.workspaces, id, value === 'scan'),
      excludeWorkspaces: toggle(old.excludeWorkspaces, id, value === 'exclude') }));
    if (value === 'scan') void loadItems(id);
  };
  const itemRole = (id: string) => config.items.includes(id) ? 'seed' : config.excludeItems.includes(id) ? 'exclude' : '';
  const setItemRole = (id: string, value: string) => setConfig((old) => ({ ...old,
    items: toggle(old.items, id, value === 'seed'), excludeItems: toggle(old.excludeItems, id, value === 'exclude') }));

  const pick = (profileName: string) => {
    const profile = profiles.find((entry) => entry.name === profileName);
    if (!profile) { setName(''); setConfig(emptyConfig()); return; }
    setName(profile.name);
    setConfig({ ...emptyConfig(), ...profile.config });
    profile.config.workspaces.forEach((id) => void loadItems(id));
  };
  const save = async () => {
    setError(''); setSaved('');
    try {
      setProfiles(await (await fn()).saveProfile.invoke({ name: name.trim(), config }));
      setSaved(`Saved profile “${name.trim()}”.`);
    } catch (reason) { setError(message(reason)); }
  };
  const remove = async () => {
    if (!window.confirm(`Delete profile “${name}”? Runs it produced are kept.`)) return;
    try { setProfiles(await (await fn()).deleteProfile.invoke({ name })); setName(''); setConfig(emptyConfig()); }
    catch (reason) { setError(message(reason)); }
  };

  const names = new Map((workspaces ?? []).map((ws) => [ws.id, ws.name]));
  const shown = (workspaces ?? []).filter((ws) => ws.name.toLowerCase().includes(filter.toLowerCase()));
  const valid = config.workspaces.length > 0;
  return (
    <div className="manage-grid">
      <Panel title="Scope" intro="Choose the workspaces that seed the scan. Lineage found from there may lead into other workspaces.">
        <label className="manage-field">Saved profile
          <select value={profiles.some((entry) => entry.name === name) ? name : ''} onChange={(event) => pick(event.target.value)}>
            <option value="">New configuration</option>
            {profiles.map((entry) => <option key={entry.name} value={entry.name}>{entry.name}</option>)}
          </select>
        </label>
        <input aria-label="Filter workspaces" placeholder="Filter workspaces" value={filter}
          onChange={(event) => setFilter(event.target.value)} className="manage-input mb-300" />
        {!workspaces && !error && <p className="text-300 text-muted-foreground" role="status">Loading the workspaces you can access…</p>}
        {workspaces && !workspaces.length && <p className="text-300">You cannot access any workspace.</p>}
        <ul className="manage-list" aria-label="Workspaces">
          {shown.map((ws) => <li key={ws.id}>
            <div className="manage-row">
              <span><strong>{ws.name}</strong><span className="block text-200 text-muted-foreground">{ws.type}</span></span>
              <select aria-label={`Role of ${ws.name}`} value={role(ws.id)} onChange={(event) => setRole(ws.id, event.target.value)}>
                <option value="">Not seeded</option><option value="scan">Scan</option><option value="exclude">Never follow into</option>
              </select>
            </div>
            {role(ws.id) === 'scan' && <ItemPicker state={items[ws.id]} role={itemRole} setRole={setItemRole} />}
          </li>)}
        </ul>
      </Panel>
      <Panel title="Options" intro="What to read and how far to follow it.">
        <label className="manage-check"><input type="checkbox" checked={config.crossWorkspace}
          onChange={(event) => set('crossWorkspace', event.target.checked)} />
          <span><strong>Cross workspace</strong><span className="block text-200 text-muted-foreground">Follow lineage into workspaces outside the scope (except excluded ones).</span></span></label>
        <label className="manage-field">Direction
          <select value={config.direction} onChange={(event) => set('direction', event.target.value as Config['direction'])}>
            <option value="both">Upstream and downstream</option><option value="upstream">Upstream sources only</option><option value="downstream">Downstream consumers only</option>
          </select></label>
        <fieldset className="manage-fieldset"><legend>Seed item types <span className="text-muted-foreground">(none = all)</span></legend>
          {ITEM_TYPES.map((type) => <label key={type} className="manage-chip"><input type="checkbox" checked={config.itemTypes.includes(type)}
            onChange={(event) => set('itemTypes', toggle(config.itemTypes, type, event.target.checked))} />{type}</label>)}
        </fieldset>
        <fieldset className="manage-fieldset"><legend>Parsers</legend>
          {SOURCES.map((source) => <label key={source.key} className="manage-check"><input type="checkbox" checked={config.sources[source.key]}
            onChange={(event) => set('sources', { ...config.sources, [source.key]: event.target.checked })} />{source.label}</label>)}
          <p className="text-200 text-muted-foreground">A disabled parser is recorded as a coverage gap, never silently skipped.</p>
        </fieldset>
        <label className="manage-field">Physical columns
          <select value={config.columns} onChange={(event) => set('columns', event.target.value as Config['columns'])}>
            <option value="delta">Delta log (OneLake, no SQL endpoint needed)</option><option value="sql">SQL analytics endpoint</option>
          </select></label>
        <div className="manage-pair">
          <label className="manage-field">Max items<input type="number" min={1} max={5000} value={config.maxItems}
            onChange={(event) => set('maxItems', Number(event.target.value))} /></label>
          <label className="manage-field">Keep runs per scope<input type="number" min={0} value={config.keepRuns}
            onChange={(event) => set('keepRuns', Number(event.target.value))} /></label>
        </div>
        <label className="manage-check"><input type="checkbox" checked={config.replaceScope}
          onChange={(event) => set('replaceScope', event.target.checked)} />Replace earlier runs of the same scope</label>
        <label className="manage-check"><input type="checkbox" checked={config.graph}
          onChange={(event) => set('graph', event.target.checked)} />Publish to Fabric Graph (<code>lineage_graph</code>, for GQL queries)</label>
        <p className="text-200 text-muted-foreground">Once published, every later scan or clean-up keeps the graph current. This app never reads it, so the graph cannot break the lineage view.</p>
      </Panel>
      <Panel title="Run" intro={valid ? `Scans ${config.workspaces.map((id) => names.get(id) ?? id).join(', ')}${config.items.length ? `, seeded by ${config.items.length} item(s)` : ''}.` : 'Select at least one workspace to scan.'}>
        <label className="manage-field">Profile name<input value={name} maxLength={60} onChange={(event) => setName(event.target.value)} placeholder="e.g. Sales domain" /></label>
        <div className="manage-actions">
          <button className="manage-primary" disabled={!valid || busy} onClick={() => void start('Scan', request('scan', { config }))}>{scanLabel}</button>
          <button disabled={!valid || !name.trim()} onClick={() => void save()}>Save profile</button>
          {profiles.some((entry) => entry.name === name) && <button onClick={() => void remove()}>Delete profile</button>}
        </div>
        <JobHint labels={['Scan']} />
        {saved && <p className="text-300 text-primary" role="status">{saved}</p>}
        {error && <p className="text-300 text-destructive" role="alert">{error}</p>}
      </Panel>
    </div>
  );
}

function ItemPicker({ state, role, setRole }: { state: Item[] | 'loading' | string | undefined; role: (id: string) => string; setRole: (id: string, value: string) => void }) {
  if (!state || state === 'loading') return <p className="manage-items text-200 text-muted-foreground">Loading items…</p>;
  if (typeof state === 'string') return <p className="manage-items text-200 text-destructive">{state}</p>;
  return (
    <details className="manage-items">
      <summary className="text-200">{state.length} items. Seed or exclude specific ones (default: all).</summary>
      {state.map((item) => <div key={item.id} className="manage-row text-200">
        <span>{item.name} <span className="text-muted-foreground">{item.type}</span></span>
        <select aria-label={`Role of ${item.name}`} value={role(item.id)} onChange={(event) => setRole(item.id, event.target.value)}>
          <option value="">Default</option><option value="seed">Only seed</option><option value="exclude">Exclude</option>
        </select>
      </div>)}
    </details>
  );
}

function RunsTab({ runs, onExplore, start, busy, error }: { runs?: Run[]; onExplore: (data: LineageSnapshot) => void; start: (label: string, body: Request) => Promise<void>; busy: boolean; error: string }) {
  const [picked, setPicked] = useState<string[]>([]);
  const [opening, setOpening] = useState('');
  const [openError, setOpenError] = useState('');
  const deleteLabel = useRunningLabel('Delete runs', 'Delete selected runs');
  const explore = async (runId: string) => {
    setOpening(runId); setOpenError('');
    try {
      const text = await (await fn()).getSnapshot.invoke({ runId });
      if (!text) throw new Error('This run has no snapshot file; scan again to create one.');
      onExplore(parseSnapshot(JSON.parse(text)));
    } catch (reason) { setOpenError(message(reason)); } finally { setOpening(''); }
  };
  const remove = () => {
    if (window.confirm(`Delete ${picked.length} run(s) and all their lineage rows? This cannot be undone.`))
      void start('Delete runs', request('delete', { runIds: picked })).then(() => setPicked([]));
  };
  return (
    <Panel title="Lineage runs" intro="Every scan stores one run. Open one in the explorer, or delete runs you no longer need.">
      {error && <p className="text-300 text-destructive" role="alert">{error}</p>}
      {!runs && !error && <p className="text-300 text-muted-foreground" role="status">Loading runs…</p>}
      {runs && !runs.length && <p className="text-300">No runs yet. Start a scan.</p>}
      {openError && <p className="text-300 text-destructive" role="alert">{openError}</p>}
      {runs && runs.length > 0 && <div className="overflow-x-auto"><table className="manage-table">
        <thead><tr><th /><th>Extracted</th><th>Scope</th><th>Nodes</th><th>Links</th><th>Gaps</th><th>Reports</th><th /></tr></thead>
        <tbody>{runs.map((run) => <tr key={run.runId}>
          <td><input type="checkbox" aria-label={`Select run ${run.runId}`} checked={picked.includes(run.runId)}
            onChange={(event) => setPicked(toggle(picked, run.runId, event.target.checked))} /></td>
          <td>{new Date(run.extractedAt).toLocaleString()}</td>
          <td title={run.scope}>{run.workspaces || run.workspace}</td>
          <td>{run.nodes}</td><td>{run.edges}</td><td>{run.gaps}</td><td>{run.reports}</td>
          <td><button disabled={!!opening} onClick={() => void explore(run.runId)}>{opening === run.runId ? 'Opening…' : 'Explore'}</button></td>
        </tr>)}</tbody>
      </table></div>}
      <div className="manage-actions"><button disabled={!picked.length || busy} onClick={remove}>{deleteLabel}</button></div>
      <JobHint labels={['Delete runs']} />
    </Panel>
  );
}

function MaintenanceTab({ start, busy, refresh }: { start: (label: string, body: Request) => Promise<void>; busy: boolean; refresh: number }) {
  const [health, setHealth] = useState<Out<'listHealth'>>();
  const [error, setError] = useState('');
  const [keepRuns, setKeepRuns] = useState(3);
  const [olderThan, setOlderThan] = useState(0);
  const [vacuum, setVacuum] = useState(168);
  const labels = {
    health: useRunningLabel('Health check', 'Check now'),
    cleanPreview: useRunningLabel('Clean-up preview', 'Preview'),
    clean: useRunningLabel('Clean-up', 'Clean up'),
    prunePreview: useRunningLabel('Prune preview', 'Preview'),
    prune: useRunningLabel('Prune', 'Prune'),
    optimize: useRunningLabel('Optimize', 'Optimize'),
  };
  useEffect(() => {
    void (async () => {
      try { setHealth(await (await fn()).listHealth.invoke()); } catch (reason) { setError(message(reason)); }
    })();
  }, [refresh]);
  const findings = (health ?? []).filter((row) => row.status !== 'ok');
  const counts = (health ?? []).reduce<Record<string, number>>((acc, row) => ({ ...acc, [row.status]: (acc[row.status] ?? 0) + 1 }), {});
  const confirmRun = (label: string, body: Request) => {
    if (window.confirm(`${label} deletes lineage rows permanently. Did you review the dry run?`)) void start(label, body);
  };
  return (
    <div className="manage-grid">
      <Panel title="Health check" intro="Checks every item in stored lineage against Fabric: still there, renamed, or gone.">
        <div className="manage-actions"><button className="manage-primary" disabled={busy} onClick={() => void start('Health check', request('health'))}>{labels.health}</button></div>
        <JobHint labels={['Health check']} />
        {error && <p className="text-300 text-destructive" role="alert">{error}</p>}
        {health && !health.length && <p className="text-300">No health check has run yet.</p>}
        {health && health.length > 0 && <>
          <p className="text-300 my-300">Checked {new Date(health[0].checkedAt).toLocaleString()}: {Object.entries(counts).map(([status, count]) => `${count} ${status}`).join(' · ')}</p>
          {findings.length > 0 ? <ul className="manage-findings">{findings.map((row) => <li key={`${row.runId}-${row.item}`} data-status={row.status}>
            <strong>{row.name}</strong> <span className="text-muted-foreground">{row.type}</span> <span className="manage-badge">{row.status}</span>
            {row.detail && <span className="block text-200 text-muted-foreground">{row.detail}</span>}
          </li>)}</ul> : <p className="text-300 text-primary">Every lineage item still exists under the same name.</p>}
        </>}
      </Panel>
      <Panel title="Clean up removed workspaces" intro="Removes runs whose scanned workspaces no longer exist, then refreshes the health check. Preview first.">
        <div className="manage-actions">
          <button disabled={busy} onClick={() => void start('Clean-up preview', request('cleanup', { dryRun: true }))}>{labels.cleanPreview}</button>
          <button disabled={busy} onClick={() => confirmRun('Clean-up', request('cleanup'))}>{labels.clean}</button>
        </div>
        <JobHint labels={['Clean-up preview', 'Clean-up']} />
      </Panel>
      <Panel title="Retention" intro="Keep the newest runs per scope and/or drop runs older than a number of days.">
        <div className="manage-pair">
          <label className="manage-field">Keep runs per scope<input type="number" min={0} value={keepRuns} onChange={(event) => setKeepRuns(Number(event.target.value))} /></label>
          <label className="manage-field">Older than (days)<input type="number" min={0} value={olderThan} onChange={(event) => setOlderThan(Number(event.target.value))} /></label>
        </div>
        <div className="manage-actions">
          <button disabled={busy || (keepRuns <= 0 && olderThan <= 0)} onClick={() => void start('Prune preview', request('prune', { keepRuns, olderThanDays: olderThan, dryRun: true }))}>{labels.prunePreview}</button>
          <button disabled={busy || (keepRuns <= 0 && olderThan <= 0)} onClick={() => confirmRun('Prune', request('prune', { keepRuns, olderThanDays: olderThan }))}>{labels.prune}</button>
        </div>
        <JobHint labels={['Prune preview', 'Prune']} />
      </Panel>
      <Panel title="Optimize tables" intro="Compacts the lineage Delta tables and vacuums files older than the retention window.">
        <label className="manage-field">Vacuum retention (hours)<input type="number" min={168} value={vacuum} onChange={(event) => setVacuum(Number(event.target.value))} /></label>
        <div className="manage-actions"><button disabled={busy} onClick={() => void start('Optimize', request('optimize', { vacuumHours: vacuum }))}>{labels.optimize}</button></div>
        <JobHint labels={['Optimize']} />
      </Panel>
    </div>
  );
}

function ActivityTab({ refresh }: { refresh: number }) {
  const [rows, setRows] = useState<Out<'listActivity'>>();
  const [error, setError] = useState('');
  useEffect(() => {
    void (async () => {
      try { setRows(await (await fn()).listActivity.invoke()); } catch (reason) { setError(message(reason)); }
    })();
  }, [refresh]);
  return (
    <Panel title="Activity" intro="Every scan and maintenance job, newest first.">
      {error && <p className="text-300 text-destructive" role="alert">{error}</p>}
      {!rows && !error && <p className="text-300 text-muted-foreground" role="status">Loading activity…</p>}
      {rows && !rows.length && <p className="text-300">No activity yet.</p>}
      {rows && rows.length > 0 && <ul className="manage-findings">{rows.map((row) => <li key={row.id} data-status={row.status}>
        <strong>{row.action}</strong> <span className="manage-badge">{row.status}</span>
        <span className="text-200 text-muted-foreground"> {new Date(row.startedAt).toLocaleString()}</span>
        <details><summary className="text-200">Summary</summary><pre className="manage-pre">{row.summary}</pre></details>
      </li>)}</ul>}
    </Panel>
  );
}

const WEEKDAYS = ['Sunday', 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday'];
const TIME_ZONES = ['W. Europe Standard Time', 'GMT Standard Time', 'UTC', 'Eastern Standard Time', 'Pacific Standard Time'];
type Settings = Out<'getSchedule'>['settings'];

function ScheduleTab() {
  const [state, setState] = useState<Out<'getSchedule'>>();
  const [settings, setSettings] = useState<Settings>();
  const [profiles, setProfiles] = useState<Profile[]>([]);
  const [error, setError] = useState('');
  const [saving, setSaving] = useState(false);
  const [saved, setSaved] = useState('');
  useEffect(() => {
    void (async () => {
      try {
        const api = await fn();
        const [current, stored] = await Promise.all([api.getSchedule.invoke(), api.getProfiles.invoke()]);
        setState(current); setSettings(current.settings); setProfiles(stored);
      } catch (reason) { setError(message(reason)); }
    })();
  }, []);
  if (error && !settings) return <Panel title="Schedule"><p className="text-300 text-destructive" role="alert">{error}</p></Panel>;
  if (!settings) return <p className="text-300 text-muted-foreground" role="status">Loading the schedule…</p>;
  const set = <K extends keyof Settings>(key: K, value: Settings[K]) => setSettings({ ...settings, [key]: value });
  const setMaintenance = <K extends keyof Settings['maintenance']>(key: K, value: Settings['maintenance'][K]) =>
    set('maintenance', { ...settings.maintenance, [key]: value });
  const save = async () => {
    setSaving(true); setError(''); setSaved('');
    try {
      const next = await (await fn()).saveSchedule.invoke({ settings });
      setState(next); setSettings(next.settings);
      setSaved(next.fabricEnabled ? `Scheduled daily at ${next.settings.time} (${next.settings.timeZone}).` : 'Saved; the schedule is off.');
    } catch (reason) { setError(message(reason)); } finally { setSaving(false); }
  };
  return (
    <div className="manage-grid">
      <Panel title="Daily job" intro="A Fabric schedule on the lineage_extractor notebook runs the selected scan profiles, the weekly maintenance and a health check.">
        <label className="manage-check"><input type="checkbox" checked={settings.enabled} onChange={(event) => set('enabled', event.target.checked)} /> Run every day</label>
        <div className="manage-pair">
          <label className="manage-field">Time<input type="time" value={settings.time} onChange={(event) => set('time', event.target.value)} /></label>
          <label className="manage-field">Time zone<select value={settings.timeZone} onChange={(event) => set('timeZone', event.target.value)}>
            {[...new Set([settings.timeZone, ...TIME_ZONES])].map((zone) => <option key={zone}>{zone}</option>)}
          </select></label>
        </div>
        <fieldset className="manage-field"><legend>Scan profiles</legend>
          {!profiles.length && <p className="text-200 text-muted-foreground">Save a scan profile on the Scan tab first; without one only maintenance and the health check run.</p>}
          {profiles.map((profile) => <label key={profile.name} className="manage-check"><input type="checkbox" checked={settings.scans.includes(profile.name)}
            onChange={(event) => set('scans', toggle(settings.scans, profile.name, event.target.checked))} /> {profile.name}</label>)}
        </fieldset>
        <p className="text-200 text-muted-foreground">Fabric schedule: {state?.fabricScheduleId ? (state.fabricEnabled ? 'on' : 'off') : 'not created yet'}</p>
      </Panel>
      <Panel title="Automatic maintenance" intro="Runs on one day a week (UTC), after the scans.">
        <label className="manage-field">Day<select value={settings.maintenance.weekday} onChange={(event) => setMaintenance('weekday', Number(event.target.value))}>
          <option value={-1}>Never</option>
          {WEEKDAYS.map((day, index) => <option key={day} value={index}>{day}</option>)}
        </select></label>
        <div className="manage-pair">
          <label className="manage-field">Keep runs per scope<input type="number" min={0} value={settings.maintenance.keepRuns} onChange={(event) => setMaintenance('keepRuns', Number(event.target.value))} /></label>
          <label className="manage-field">Older than (days)<input type="number" min={0} value={settings.maintenance.olderThanDays} onChange={(event) => setMaintenance('olderThanDays', Number(event.target.value))} /></label>
        </div>
        <label className="manage-check"><input type="checkbox" checked={settings.maintenance.cleanup} onChange={(event) => setMaintenance('cleanup', event.target.checked)} /> Clean up runs of removed workspaces</label>
        <label className="manage-check"><input type="checkbox" checked={settings.maintenance.optimize} onChange={(event) => setMaintenance('optimize', event.target.checked)} /> Optimize and vacuum the tables</label>
      </Panel>
      <Panel title="Teams alerts" intro="When the health check finds missing, renamed or changed items, or a step fails, a Fabric Activator sends a Teams message to every admin with an email address.">
        <label className="manage-check"><input type="checkbox" checked={settings.alerts} onChange={(event) => set('alerts', event.target.checked)} /> Send alerts</label>
      </Panel>
      <div className="manage-actions">
        <button className="manage-primary" disabled={saving} onClick={() => void save()}>{saving ? 'Saving…' : 'Save schedule'}</button>
        {saved && <span className="text-300 text-primary" role="status">{saved}</span>}
        {error && <span className="text-300 text-destructive" role="alert">{error}</span>}
      </div>
    </div>
  );
}

type Person = Out<'listAdmins'>[number];

function AdminsTab({ userId }: { userId: string }) {
  const [people, setPeople] = useState<Person[]>();
  const [draft, setDraft] = useState<Person>({ id: '', name: '', email: '' });
  const [error, setError] = useState('');
  const [saving, setSaving] = useState(false);
  useEffect(() => {
    void (async () => {
      try { setPeople(await (await fn()).listAdmins.invoke()); } catch (reason) { setError(message(reason)); }
    })();
  }, []);
  const persist = async (next: Person[]) => {
    setSaving(true); setError('');
    try { setPeople(await (await fn()).saveAdmins.invoke({ people: next })); return true; }
    catch (reason) { setError(message(reason)); return false; } finally { setSaving(false); }
  };
  const update = (id: string, patch: Partial<Person>) => setPeople((old) => old?.map((p) => p.id === id ? { ...p, ...patch } : p));
  if (!people) return error ? <Panel title="Admins"><p className="text-300 text-destructive" role="alert">{error}</p></Panel>
    : <p className="text-300 text-muted-foreground" role="status">Loading admins…</p>;
  return (
    <Panel title="Admins" intro="Admins can scan, maintain and schedule. Teams alerts go to their email addresses. Sign-in only reveals the Entra object ID, so enter names and emails yourself.">
      <ul className="manage-findings">{people.map((person) => <li key={person.id}>
        <div className="manage-pair">
          <label className="manage-field">Name<input value={person.name} onChange={(event) => update(person.id, { name: event.target.value })} /></label>
          <label className="manage-field">Email<input type="email" value={person.email} onChange={(event) => update(person.id, { email: event.target.value })} /></label>
        </div>
        <span className="text-200 text-muted-foreground">{person.id}{person.id === userId.toLowerCase() && ' (you)'}</span>
        {person.id !== userId.toLowerCase() && <button disabled={saving} onClick={() => {
          if (window.confirm(`Remove ${person.name || person.id} as an admin?`)) void persist(people.filter((p) => p.id !== person.id));
        }}>Remove</button>}
      </li>)}</ul>
      <div className="manage-actions"><button className="manage-primary" disabled={saving} onClick={() => void persist(people)}>{saving ? 'Saving…' : 'Save changes'}</button></div>
      <h3 className="text-400 font-semibold mt-400">Add an admin</h3>
      <div className="manage-pair">
        <label className="manage-field">Entra object ID<input value={draft.id} placeholder="00000000-0000-0000-0000-000000000000" onChange={(event) => setDraft({ ...draft, id: event.target.value.trim() })} /></label>
        <label className="manage-field">Name<input value={draft.name} onChange={(event) => setDraft({ ...draft, name: event.target.value })} /></label>
        <label className="manage-field">Email<input type="email" value={draft.email} onChange={(event) => setDraft({ ...draft, email: event.target.value })} /></label>
      </div>
      <div className="manage-actions"><button disabled={saving || !draft.id} onClick={() => void (async () => {
        if (await persist([...people, draft])) setDraft({ id: '', name: '', email: '' });
      })()}>Add admin</button></div>
      {error && <p className="text-300 text-destructive" role="alert">{error}</p>}
    </Panel>
  );
}

const TABS = ['Scan', 'Runs', 'Maintenance', 'Schedule', 'Admins', 'Activity'] as const;

/** Admin screen: configure and run scans and maintenance through the app's functions (signed-in callers only). */
export function Manage({ onExplore, onClose }: { onExplore: (data: LineageSnapshot) => void; onClose: () => void }) {
  const [access, setAccess] = useState<Access>();
  const [error, setError] = useState('');
  const [tab, setTab] = useState<(typeof TABS)[number]>('Scan');
  const [refresh, setRefresh] = useState(0);
  const [runs, setRuns] = useState<Run[]>();
  const [runsError, setRunsError] = useState('');
  const done = useCallback(() => setRefresh((value) => value + 1), []);
  const { job, start, busy, elapsed } = useJob(done);
  const jobContext = useMemo(() => ({ job, busy, elapsed }), [job, busy, elapsed]);

  useEffect(() => {
    void (async () => {
      try { setAccess(await (await fn()).whoami.invoke()); } catch (reason) { setError(message(reason)); }
    })();
  }, []);
  useEffect(() => {
    if (!access?.isAdmin) return;
    void (async () => {
      try { setRuns(await (await fn()).listRuns.invoke()); setRunsError(''); } catch (reason) { setRunsError(message(reason)); }
    })();
  }, [access, refresh]);

  const body = useMemo(() => {
    if (error) return <Panel title="The management service is unavailable"><p className="text-300 text-destructive" role="alert">{error}</p></Panel>;
    if (!access) return <p className="p-600 text-300 text-muted-foreground" role="status">Checking your access…</p>;
    if (!access.isAdmin) return (
      <Panel title="You are not a lineage administrator" intro="Scans and maintenance are limited to the user IDs in the lineage lakehouse file Files/config/admins.json.">
        <p className="text-300">Ask an administrator to add your ID:</p>
        <pre className="manage-pre">{JSON.stringify({ admins: [access.userId] }, null, 2)}</pre>
        {!access.adminsConfigured && <p className="text-300 text-muted-foreground">No administrators are configured yet. A workspace contributor of the lineage workspace can upload this file to lineage_lh.</p>}
      </Panel>
    );
    return null;
  }, [access, error]);

  return (
    <main className="min-h-screen bg-background text-foreground font-base">
      <header className="flex flex-wrap items-center justify-between gap-400 border-b border-border p-600">
        <div>
          <p className="text-200 font-semibold tracking-widest text-primary">FABRIC COLUMN LINEAGE / MANAGEMENT</p>
          <h1 className="text-hero-800 font-heading font-semibold">Scan. Check. Clean.</h1>
          <p className="text-300 text-muted-foreground">Every job runs as the lineage_extractor notebook inside Fabric.</p>
        </div>
        <button className="rounded-lg border border-border px-400 py-200" onClick={onClose}>Back to lineage</button>
      </header>
      {body ?? <JobContext.Provider value={jobContext}>
        <nav role="tablist" aria-label="Management" className="lineage-tabs mx-600 mt-400">
          {TABS.map((name) => <button key={name} role="tab" aria-selected={tab === name} onClick={() => setTab(name)}>{name}</button>)}
        </nav>
        <div className="p-600 pt-400 space-y-400">
          <JobCard />
          {tab === 'Scan' && <ScanTab start={start} busy={busy} />}
          {tab === 'Runs' && <RunsTab runs={runs} onExplore={onExplore} start={start} busy={busy} error={runsError} />}
          {tab === 'Maintenance' && <MaintenanceTab start={start} busy={busy} refresh={refresh} />}
          {tab === 'Schedule' && <ScheduleTab />}
          {tab === 'Admins' && access && <AdminsTab userId={access.userId} />}
          {tab === 'Activity' && <ActivityTab refresh={refresh} />}
        </div>
      </JobContext.Provider>}
    </main>
  );
}
