import { useEffect, useMemo, useRef, useState } from 'react';
import { select, selectAll } from 'd3-selection';
import { drag } from 'd3-drag';
import { zoom, zoomIdentity, type ZoomBehavior, type ZoomTransform } from 'd3-zoom';
import { linkHorizontal } from 'd3-shape';
import 'd3-transition';
import { impact, type LineageEdge, type LineageNode } from './lineage';
import { CARD_WIDTH, ROW_HEIGHT, functionTokens, kindGlyph, layoutGraph, workspaceColor } from './graph-layout';

interface Props {
  nodes: LineageNode[];
  edges: LineageEdge[];
  selected: string;
  /** Column the graph is traced from; the view only re-centres when this changes, not on every click. */
  root?: string;
  edgeId?: string;
  onSelectNode: (id: string) => void;
  onSelectEdge: (id: string) => void;
}

const VIEW_HEIGHT = 640;
const READABLE_SCALE = 0.7;
type Point = [number, number];
const path = linkHorizontal<[Point, Point], Point>().source((d) => d[0]).target((d) => d[1]);
const reducedMotion = () => typeof window !== 'undefined' &&
  window.matchMedia?.('(prefers-reduced-motion: reduce)').matches;

export function LineageGraph({ nodes, edges, selected, root = selected, edgeId, onSelectNode, onSelectEdge }: Props) {
  const svgRef = useRef<SVGSVGElement>(null);
  const behavior = useRef<ZoomBehavior<SVGSVGElement, unknown> | null>(null);
  const [transform, setTransform] = useState<ZoomTransform>(zoomIdentity);
  const [hovered, setHovered] = useState<string>();
  const layout = useMemo(() => layoutGraph(nodes, edges), [nodes, edges]);
  const color = useMemo(() => workspaceColor(nodes.map((node) => node.workspace)), [nodes]);
  const focus = hovered ?? selected;
  const lit = useMemo(() => impact(focus, edges, 'both'), [focus, edges]);
  const workspaces = [...new Set(nodes.map((node) => node.workspace).filter(Boolean))] as string[];
  const [offsets, setOffsets] = useState<ReadonlyMap<string, Point>>(new Map());
  const cardOf = useMemo(() => new Map(layout.cards.flatMap((card) => card.rows.map((row) => [row.node.id, card.key] as const))), [layout]);
  const offsetOf = (key: string | undefined): Point => (key && offsets.get(key)) || [0, 0];
  const placed = (id: string) => {
    const position = layout.positions.get(id);
    if (!position) return undefined;
    const [dx, dy] = offsetOf(cardOf.get(id));
    return { ...position, x: position.x + dx, y: position.y + dy };
  };

  useEffect(() => { setOffsets(new Map()); }, [layout]);
  useEffect(() => {
    const behaviour = drag<SVGGElement, unknown>().clickDistance(4)
      .on('start', (event: { sourceEvent?: Event }) => { event.sourceEvent?.stopPropagation(); })
      .on('drag', function dragged(this: SVGGElement, event: { dx: number; dy: number }) {
        const key = this.dataset.card;
        if (!key) return;
        this.classList.add('is-dragging');
        setOffsets((current) => {
          const [x, y] = current.get(key) ?? [0, 0];
          return new Map(current).set(key, [x + event.dx, y + event.dy]);
        });
      })
      .on('end', function ended(this: SVGGElement) { this.classList.remove('is-dragging'); });
    const targets = selectAll<SVGGElement, unknown>(svgRef.current!.querySelectorAll<SVGGElement>('[data-card]'));
    targets.call(behaviour);
    return () => { targets.on('.drag', null); };
  }, [layout]);

  useEffect(() => {
    const svg = select(svgRef.current!);
    const instance = zoom<SVGSVGElement, unknown>().scaleExtent([0.15, 3])
      .extent(function extent(this: SVGSVGElement) { return [[0, 0], [this.clientWidth || 900, VIEW_HEIGHT]]; })
      .on('zoom', (event: { transform: ZoomTransform }) => setTransform(event.transform));
    svg.call(instance).on('dblclick.zoom', null);
    behavior.current = instance;
    return () => { svg.on('.zoom', null); };
  }, []);

  const apply = (next: (current: ZoomTransform, width: number) => ZoomTransform) => {
    if (!svgRef.current || !behavior.current) return;
    const svg = select(svgRef.current);
    const width = svgRef.current.clientWidth || 900;
    const target = next(transform, width);
    if (reducedMotion()) svg.call(behavior.current.transform, target);
    else svg.transition().duration(450).call(behavior.current.transform, target);
  };
  const fit = () => apply((_, width) => {
    const scale = Math.min(1.1, width / layout.width, VIEW_HEIGHT / layout.height);
    return zoomIdentity.translate((width - layout.width * scale) / 2, Math.max(0, (VIEW_HEIGHT - layout.height * scale) / 2)).scale(scale);
  });
  const focusSelected = () => apply((_, width) => {
    const fits = Math.min(1.1, width / layout.width, VIEW_HEIGHT / layout.height);
    const position = placed(selected);
    if (fits >= READABLE_SCALE || !position) return zoomIdentity
      .translate((width - layout.width * fits) / 2, Math.max(0, (VIEW_HEIGHT - layout.height * fits) / 2)).scale(fits);
    const scale = Math.max(READABLE_SCALE, Math.min(0.9, VIEW_HEIGHT / layout.height));
    return zoomIdentity.translate(width / 2 - (position.x + CARD_WIDTH / 2) * scale,
      VIEW_HEIGHT / 2 - position.y * scale).scale(scale);
  });
  const fitKey = `${nodes.length}:${root}`;
  // eslint-disable-next-line react-hooks/exhaustive-deps
  useEffect(focusSelected, [fitKey]);

  const anchor = (id: string, side: 'out' | 'in'): Point | undefined => {
    const position = placed(id);
    return position && [position.x + (side === 'out' ? CARD_WIDTH : 0), position.y + ROW_HEIGHT / 2];
  };

  return (
    <div className="lineage-canvas rounded-xl border border-border bg-card">
      <div className="lineage-canvas-tools">
        <button aria-label="Zoom in" onClick={() => apply((current) => current.scale(1.3))}>+</button>
        <button aria-label="Zoom out" onClick={() => apply((current) => current.scale(1 / 1.3))}>−</button>
        <button onClick={fit}>Fit all</button>
        <button onClick={focusSelected}>Focus</button>
        <button onClick={() => setOffsets(new Map())} disabled={!offsets.size}>Reset layout</button>
        <span>{Math.round(transform.k * 100)}%</span>
      </div>
      <div className="lineage-legend" aria-label="Workspaces">
        {workspaces.map((name) => <span key={name}><i style={{ background: color(name) }} />{name}</span>)}
        <span><svg width="28" height="6"><line x1="0" y1="3" x2="28" y2="3" className="edge-extracted" /></svg>declared</span>
        <span><svg width="28" height="6"><line x1="0" y1="3" x2="28" y2="3" className="edge-derived" /></svg>parsed</span>
        <span><svg width="28" height="6"><line x1="0" y1="3" x2="28" y2="3" className="edge-table" /></svg>table-level</span>
      </div>
      <svg ref={svgRef} width="100%" height={VIEW_HEIGHT} role="group"
        aria-label={`Impact graph for ${nodes.find((node) => node.id === selected)?.label ?? 'selected field'}`}>
        <defs>
          <pattern id="lineage-dots" width="22" height="22" patternUnits="userSpaceOnUse">
            <circle cx="1" cy="1" r="1" className="fill-border" />
          </pattern>
        </defs>
        <rect width="100%" height="100%" fill="url(#lineage-dots)" onClick={() => onSelectNode(root)} />
        <g transform={transform.toString()}>
          {layout.cards.map((card) => <g key={card.key} className="lineage-card" data-card={card.key}
                      style={{ transform: `translate(${card.x + offsetOf(card.key)[0]}px, ${card.y + offsetOf(card.key)[1]}px)` }}>
            <text x="2" y="-7" className="fill-muted-foreground lineage-column-label">{card.kind.slice(0, 40)}</text>
            <rect width={CARD_WIDTH} height={card.height} rx="10" className="fill-background stroke-border" />
            <rect width="6" height={card.height} rx="3" fill={color(card.workspace)} />
            <text x="16" y="17" className="lineage-card-workspace" fill={color(card.workspace)}>{card.workspace ?? ''}</text>
            <text x="16" y="32" className="fill-foreground lineage-card-title">{card.dataset.split('.').slice(-2).join('.').slice(0, 30)}</text>
            <title>{card.workspace ? `${card.workspace} / ` : ''}{card.dataset}</title>
          </g>)}
          {edges.map((edge) => {
            const from = anchor(edge.source, 'out');
            const to = anchor(edge.target, 'in');
            if (!from || !to) return null;
            const active = lit.has(edge.source) && lit.has(edge.target);
            const tokens = functionTokens(edge.logic);
            const mid: Point = [(from[0] + to[0]) / 2, (from[1] + to[1]) / 2];
            const label = tokens.length > 2 ? `${tokens.slice(0, 2).join(' · ')} +${tokens.length - 2}` : tokens.join(' · ');
            return <g key={edge.id} role="button" tabIndex={0} aria-label={edge.description}
              className={`lineage-edge edge-${edge.kind}${active ? ' is-active' : ' is-dim'}${edge.id === edgeId ? ' is-selected' : ''}`}
              onClick={() => onSelectEdge(edge.id)}
              onKeyDown={(event) => { if (event.key === 'Enter' || event.key === ' ') onSelectEdge(edge.id); }}>
              <title>{edge.kind}: {edge.description}</title>
              <path d={path([from, to]) ?? ''} className="lineage-edge-hit" />
              <path d={path([from, to]) ?? ''} className="lineage-edge-line" />
              {label && <g transform={`translate(${mid[0]},${mid[1]})`} className="lineage-badge">
                <rect x={-label.length * 3.4 - 8} y="-10" width={label.length * 6.8 + 16} height="20" rx="10" />
                <text textAnchor="middle" y="4">{label}</text>
              </g>}
            </g>;
          })}
          {[...layout.positions.values()].map(({ node }) => {
            const { x, y } = placed(node.id)!;
            const active = lit.has(node.id);
            return <g key={node.id} role="button" tabIndex={0} aria-label={`${node.dataset}: ${node.label}`}
              data-card={cardOf.get(node.id)}
              className={`lineage-row${active ? '' : ' is-dim'}${node.id === selected ? ' is-selected' : ''}`}
              style={{ transform: `translate(${x}px, ${y}px)` }}
              onMouseEnter={() => setHovered(node.id)} onMouseLeave={() => setHovered(undefined)}
              onFocus={() => setHovered(node.id)} onBlur={() => setHovered(undefined)}
              onClick={() => onSelectNode(node.id)}
              onKeyDown={(event) => { if (event.key === 'Enter' || event.key === ' ') onSelectNode(node.id); }}>
              <title>{node.workspace ? `${node.workspace} / ` : ''}{node.dataset}.{node.label} ({node.kind})</title>
              <rect x="4" y="1" width={CARD_WIDTH - 8} height={ROW_HEIGHT - 2} rx="6" />
              <text x="14" y="18" className="lineage-glyph">{kindGlyph(node.kind)}</text>
              <text x="32" y="18" className="lineage-row-label">{node.label.slice(0, 28)}</text>
              <circle cx="0" cy={ROW_HEIGHT / 2} r="3.5" fill={color(node.workspace)} />
              <circle cx={CARD_WIDTH} cy={ROW_HEIGHT / 2} r="3.5" fill={color(node.workspace)} />
            </g>;
          })}
        </g>
      </svg>
    </div>
  );
}
