//-----------------------------------------------------------------------
// <copyright company="Microsoft Corporation">
//        Copyright (c) Microsoft Corporation.  All rights reserved.
//        Licensed under the MIT license. See LICENSE file in the project root for full license information.
// </copyright>
//-----------------------------------------------------------------------

import { useContext, useEffect, useMemo, useState } from 'react';
import { ThemeContext } from './hooks/theme.context';
import { impact, parseSnapshot, type LineageEdge, type LineageSnapshot, type TransformationLogic } from './lineage';

function Explorer({ data }: { data: LineageSnapshot }) {
  const theme = useContext(ThemeContext);
  const [selected, setSelected] = useState(
    data.nodes.find((node) => node.label === 'Total Sales')?.id ?? data.nodes[0]?.id ?? ''
  );
  const [search, setSearch] = useState('');
  const [direction, setDirection] = useState<'both' | 'upstream' | 'downstream'>('both');
  const [derived, setDerived] = useState(true);
  const [zoom, setZoom] = useState(1);
  const [edgeId, setEdgeId] = useState<string>();
  const edges = useMemo(() => data.edges.filter((edge) => derived || edge.kind === 'extracted'),
    [data.edges, derived]);
  const connected = useMemo(() => impact(selected, edges, direction), [selected, edges, direction]);
  const nodes = data.nodes.filter((node) => connected.has(node.id));
  const visibleEdges = edges.filter((edge) => connected.has(edge.source) && connected.has(edge.target));
  const current = data.nodes.find((node) => node.id === selected);
  const edge = visibleEdges.find((entry) => entry.id === edgeId);
  const evidenceIds = edge?.evidence ?? current?.evidence ?? [];
  const columns = [...new Set(nodes.map((node) => node.layer))].sort((a, b) => a - b);
  const positions = new Map(nodes.map((node) => {
    const group = nodes.filter((entry) => entry.layer === node.layer);
    return [node.id, { x: columns.indexOf(node.layer) * 275 + 20,
      y: group.indexOf(node) * 88 + 55 }];
  }));
  const width = Math.max(550, columns.length * 275);
  const height = Math.max(360, ...columns.map((layer) =>
    nodes.filter((node) => node.layer === layer).length * 88 + 70));
  const matches = data.nodes.filter((node) =>
    `${node.workspace ?? ''} ${node.dataset} ${node.label}`.toLowerCase().includes(search.toLowerCase()));
  return (
    <main className="min-h-screen bg-background text-foreground font-base">
      <header className="flex flex-wrap items-center justify-between gap-400 border-b border-border p-600">
        <div>
          <p className="text-200 font-semibold tracking-widest text-primary">{data.workspace.toUpperCase()} / FABRIC COLUMN LINEAGE</p>
          <h1 className="text-hero-800 font-heading font-semibold">Follow the column.</h1>
          <p className="text-300 text-muted-foreground">dbt to Fabric to Power BI. Evidence, not assumptions.</p>
        </div>
        <button className="rounded-lg border border-border px-400 py-200" onClick={theme.toggleTheme}>
          {theme.isDark ? 'Light' : 'Dark'} theme
        </button>
      </header>
      <section className="flex flex-wrap gap-600 border-b border-border bg-card px-600 py-400 text-300" aria-label="Snapshot coverage">
        <span><strong>{data.nodes.length}</strong> metadata nodes</span>
        <span><strong>{data.edges.length}</strong> evidenced links</span>
        <span><strong>{data.reports}</strong> existing reports</span>
        <span><strong>{data.extractorVersion}</strong></span>
        <span className="text-muted-foreground">Snapshot {new Date(data.extractedAt).toLocaleString()}</span>
      </section>
      <div className="lineage-layout">
        <aside className="border-r border-border bg-card p-400" aria-label="Column browser">
          <label htmlFor="search" className="block text-300 font-semibold mb-200">Find a field or measure</label>
          <input id="search" value={search} onChange={(event) => setSearch(event.target.value)}
            placeholder="Search name or table" className="w-full rounded-lg border border-input bg-background p-300 text-300" />
          <p className="my-300 text-200 text-muted-foreground">{matches.length} fields. Select to trace impact.</p>
          <div className="lineage-fields">
            {matches.map((node) => <button key={node.id} onClick={() => { setSelected(node.id); setEdgeId(undefined); }}
              aria-pressed={node.id === selected}
              className={`block w-full text-left rounded-lg p-300 mb-100 border ${node.id === selected ? 'border-primary bg-accent' : 'border-transparent hover:bg-muted'}`}>
              <span className="block text-200 text-muted-foreground">{node.workspace ? `${node.workspace} · ` : ''}{node.dataset}</span>
              <span className="text-300 font-semibold">{node.label}</span>
              <span className="block text-200 text-primary">{node.kind}</span>
            </button>)}
            {!matches.length && <p className="text-300">No matching metadata.</p>}
          </div>
        </aside>
        <section className="min-w-0 p-400" aria-label="Lineage graph">
          <div className="flex flex-wrap items-center gap-300 mb-400">
            <label className="text-300">Trace{' '}
              <select value={direction} onChange={(event) => setDirection(event.target.value as typeof direction)}
                className="rounded-lg border border-border bg-card p-200">
                <option value="both">Upstream + downstream</option>
                <option value="upstream">Upstream inputs</option>
                <option value="downstream">Downstream impact</option>
              </select>
            </label>
            <label className="text-300 flex items-center gap-200"><input type="checkbox" checked={derived}
              onChange={(event) => setDerived(event.target.checked)} /> Include attributed supplements</label>
            <button aria-label="Zoom out" className="border border-border rounded-lg px-300 py-200"
              onClick={() => setZoom(Math.max(0.5, zoom - 0.25))}>-</button>
            <span className="text-200">{Math.round(zoom * 100)}%</span>
            <button aria-label="Zoom in" className="border border-border rounded-lg px-300 py-200"
              onClick={() => setZoom(Math.min(2, zoom + 0.25))}>+</button>
          </div>
          <div className="lineage-graph rounded-xl border border-border bg-card">
            <svg width={width * zoom} height={height * zoom} viewBox={`0 0 ${width} ${height}`}
              role="group" aria-label={`Impact graph for ${current?.label ?? 'selected field'}`}>
              <defs><marker id="arrow" markerWidth="8" markerHeight="8" refX="7" refY="3" orient="auto">
                <path d="M0,0 L0,6 L7,3 z" fill="currentColor" />
              </marker></defs>
              {columns.map((layer, index) => <text key={layer} x={index * 275 + 20} y={28}
                className="fill-muted-foreground text-200">{[...new Set(nodes.filter((node) => node.layer === layer).map((node) => node.kind))].join(' / ').slice(0, 38)}</text>)}
              {visibleEdges.map((link) => {
                const from = positions.get(link.source)!;
                const to = positions.get(link.target)!;
                return <g key={link.id} role="button" tabIndex={0} aria-label={link.description}
                  onClick={() => setEdgeId(link.id)}
                  onKeyDown={(event) => { if (event.key === 'Enter' || event.key === ' ') setEdgeId(link.id); }}>
                  <title>{link.kind}: {link.description}</title>
                  <path d={`M${from.x + 225},${from.y + 30} C${from.x + 255},${from.y + 30} ${to.x - 30},${to.y + 30} ${to.x},${to.y + 30}`}
                    fill="none" stroke="currentColor" strokeWidth={link.id === edgeId ? 4 : 2}
                    strokeDasharray={link.kind === 'extracted' ? undefined : '6 4'}
                    className={link.kind === 'extracted' ? 'text-primary' : 'text-muted-foreground'} markerEnd="url(#arrow)" />
                </g>;
              })}
              {nodes.map((node) => {
                const position = positions.get(node.id)!;
                return <g key={node.id} transform={`translate(${position.x},${position.y})`}
                  role="button" tabIndex={0} aria-label={`${node.dataset}: ${node.label}`}
                  onClick={() => { setSelected(node.id); setEdgeId(undefined); }}
                  onKeyDown={(event) => { if (event.key === 'Enter' || event.key === ' ') { setSelected(node.id); setEdgeId(undefined); } }}>
                  <title>{node.workspace ? `${node.workspace} / ` : ''}{node.dataset}.{node.label}</title>
                  <rect width="225" height="62" rx="8" strokeWidth={selected === node.id ? 2 : 1}
                    className={selected === node.id ? 'fill-accent stroke-primary' : 'fill-card stroke-border'} />
                  <text x="12" y="21" className="fill-muted-foreground text-200">{node.dataset.slice(-33)}</text>
                  <text x="12" y="44" className="fill-foreground text-300 font-semibold">{node.label.slice(0, 29)}</text>
                </g>;
              })}
            </svg>
          </div>
          <p className="my-300 text-200 text-muted-foreground">Solid: declared in a Fabric definition (Direct Lake sourceColumn, report field binding). Dashed: parsed from dbt SQL or DAX, or a table-level dependency. Select a link to inspect its evidence.</p>
          <section className="rounded-xl border border-border bg-card p-400" aria-label="Evidence inspector">
            <h2 className="text-400 font-semibold">{edge ? `${edge.kind} link` : current?.label}</h2>
            <p className="text-300 my-200">{edge?.description ?? (current && `${current.workspace ? `${current.workspace} / ` : ''}${current.dataset}`)}</p>
            {data.evidence.filter((entry) => evidenceIds.includes(entry.id)).map((entry) =>
              <details key={entry.id} className="border-t border-border py-300 text-300">
                <summary className="cursor-pointer font-semibold">{entry.label}</summary>
                <p className="my-200">{entry.details}</p>
                <p className="text-200 break-all">{entry.source}</p>
                <p className="text-200 text-muted-foreground">Captured {entry.capturedAt} / SHA-256 {entry.sha256}</p>
              </details>)}
          </section>
          <TransformationPanel logic={edge ? edge.logic ?? [] : incomingLogic(selected, visibleEdges, data)} />
        </section>
      </div>
      <footer className="border-t border-border p-600 bg-card">
        <h2 className="text-400 font-semibold">Coverage is deliberately bounded</h2>
        <p className="text-300 my-200 text-muted-foreground">Executed dbt artifact: {data.dbtGeneratedAt}. Metadata only; no business rows. This is a published snapshot, not a live synchronization.</p>
        <ul className="list-disc pl-600 text-300 space-y-200">{data.gaps.map((gap) => <li key={gap}>{gap}</li>)}</ul>
        {data.itemRelations.length > 0 && <ItemRelations data={data} />}
      </footer>
    </main>
  );
}

function incomingLogic(selected: string, edges: LineageEdge[], data: LineageSnapshot) {
  const labels = new Map(data.nodes.map((node) => [node.id, node.label]));
  const found = new Map<string, TransformationLogic & { from: string[] }>();
  for (const edge of edges.filter((entry) => entry.target === selected)) {
    for (const entry of edge.logic ?? []) {
      const key = `${entry.statement}\n${entry.code}`;
      const existing = found.get(key) ?? { ...entry, from: [] };
      existing.from.push(labels.get(edge.source) ?? edge.source);
      found.set(key, existing);
    }
  }
  return [...found.values()];
}

function TransformationPanel({ logic }: { logic: (TransformationLogic & { from?: string[] })[] }) {
  if (logic.length === 0) return null;
  return (
    <section className="mt-400 rounded-xl border border-border bg-card p-400" aria-label="Transformation logic">
      <h2 className="text-400 font-semibold">Transformation logic</h2>
      <p className="text-200 text-muted-foreground my-200">The exact code that computes this column, upstream steps first. The explanation lists the functions and operators found in the code; it does not infer intent.</p>
      {logic.map((entry) =>
        <article key={`${entry.statement}\n${entry.code}`} className="border-t border-border py-300">
          <h3 className="text-300 font-semibold">{entry.statement} <span className="text-200 text-muted-foreground uppercase">{entry.language}</span></h3>
          {entry.from && <p className="text-200 text-muted-foreground">From: {entry.from.join(', ')}</p>}
          <pre className="my-200 overflow-x-auto rounded-lg bg-muted p-300 text-200"><code>{entry.code}</code></pre>
          {entry.explanation.length > 0 && <ul className="list-disc pl-600 text-300 space-y-100">
            {entry.explanation.map((line) => <li key={line}>{line}</li>)}</ul>}
        </article>)}
    </section>
  );
}

function ItemRelations({ data }: { data: LineageSnapshot }) {
  const names = new Map(data.items.map((item) => [item.id, item]));
  const label = (id: string) => `${names.get(id)?.name ?? id} (${names.get(id)?.type ?? '?'})`;
  return (
    <section aria-label="Item-level relations" className="mt-600">
      <h2 className="text-400 font-semibold">Item-level relations</h2>
      <p className="text-300 my-200 text-muted-foreground">What the Fabric relations API (beta) returns: item to item, without columns. The column graph above adds the detail.</p>
      <table className="text-300">
        <thead><tr className="text-left"><th className="pr-600">Item</th><th className="pr-600">Depends on</th><th className="pr-600">Relation</th><th>Source</th></tr></thead>
        <tbody>{data.itemRelations.map((relation) =>
          <tr key={`${relation.item}-${relation.dependsOn}`} className="border-t border-border">
            <td className="pr-600 py-100">{label(relation.item)}</td>
            <td className="pr-600 py-100">{label(relation.dependsOn)}</td>
            <td className="pr-600 py-100">{relation.type}</td>
            <td className="py-100 text-muted-foreground">{relation.source}</td>
          </tr>)}</tbody>
      </table>
    </section>
  );
}

export default function App() {
  const [data, setData] = useState<LineageSnapshot>();
  const [error, setError] = useState('');
  useEffect(() => {
    const abort = new AbortController();
    fetch(`${import.meta.env.BASE_URL}lineage.json`, { signal: abort.signal })
      .then(async (response) => {
        if (!response.ok) throw new Error(`Metadata snapshot unavailable (${response.status})`);
        return parseSnapshot(await response.json());
      }).then(setData).catch((reason: unknown) => {
        if (!abort.signal.aborted) setError(reason instanceof Error ? reason.message : 'Metadata loading failed');
      });
    return () => abort.abort();
  }, []);
  if (error) return <main className="p-600" role="alert"><h1>Lineage metadata could not be loaded</h1><p>{error}</p><p>Restore or regenerate the reviewed extraction snapshot and republish the app.</p></main>;
  if (!data) return <main className="p-600" role="status">Loading the extracted metadata snapshot...</main>;
  return <Explorer data={data} />;
}
