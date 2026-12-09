import { useMemo } from 'react';
import { sankey, sankeyJustify, sankeyLinkHorizontal, type SankeyLink, type SankeyNode } from 'd3-sankey';
import type { LineageEdge, LineageNode } from './lineage';
import { datasetFlows, workspaceColor } from './graph-layout';

interface FlowNode { id: string; workspace?: string; dataset: string; columns: string[]; }
interface FlowLink { kinds: string[]; }
type Node = SankeyNode<FlowNode, FlowLink>;
type Link = SankeyLink<FlowNode, FlowLink>;

const MIN_WIDTH = 1100;
const COLUMN_WIDTH = 190;

export function FlowView({ nodes, edges, onSelectDataset }: {
  nodes: LineageNode[]; edges: LineageEdge[]; onSelectDataset: (columnIds: string[]) => void;
}) {
  const color = useMemo(() => workspaceColor(nodes.map((node) => node.workspace)), [nodes]);
  const result = useMemo(() => {
    const flow = datasetFlows(nodes, edges);
    const height = Math.max(380, flow.nodes.length * 36);
    const layout = (width: number) => sankey<FlowNode, FlowLink>().nodeId((node) => node.id).nodeAlign(sankeyJustify)
      .nodeWidth(14).nodePadding(26).extent([[8, 8], [width - 8, height - 8]])({
        nodes: flow.nodes.map((node) => ({ ...node })), links: flow.links.map((link) => ({ ...link })),
      });
    try {
      const columns = Math.max(1, ...layout(MIN_WIDTH).nodes.map((node) => (node.depth ?? 0) + 1));
      const width = Math.max(MIN_WIDTH, columns * COLUMN_WIDTH);
      return { graph: layout(width), height, width };
    } catch (error) {
      return { error: error instanceof Error ? error.message : String(error) };
    }
  }, [nodes, edges]);

  if ('error' in result)
    return <p role="alert" className="text-300">Dataset flow cannot be drawn: {result.error}</p>;
  if (!result.graph.nodes.length) return <p className="text-300">No cross-dataset links in this selection.</p>;
  const name = (node: Node) => {
    const text = node.dataset.split(' / ').slice(-1)[0].split('.').slice(-2).join('.');
    return text.length > 22 ? `${text.slice(0, 21)}…` : text;
  };
  return (
    <div className="lineage-flow rounded-xl border border-border bg-card">
      <div className="lineage-legend is-static" aria-label="Workspaces">
        {[...new Set(result.graph.nodes.map((node: Node) => node.workspace ?? ''))].map((name) =>
          <span key={name}><i style={{ background: color(name || undefined) }} />{name || 'Unknown workspace'}</span>)}
        <span>solid band: declared or extracted · faint band: parsed</span>
      </div>
      <div className="lineage-flow-scroll">
      <svg viewBox={`0 0 ${result.width} ${result.height}`} width={result.width} style={{ minWidth: '100%' }} role="group" aria-label="Dataset flow">
        <g fill="none">
          {result.graph.links.map((link: Link, index) => {
            const source = link.source as Node;
            const target = link.target as Node;
            return <path key={index} d={sankeyLinkHorizontal()(link) ?? ''} className="lineage-flow-link"
              stroke={color(source.workspace)} strokeWidth={Math.max(1.5, link.width ?? 1)}
              strokeOpacity={link.kinds.includes('extracted') ? 0.45 : 0.22}>
              <title>{`${name(source)} → ${name(target)}: ${link.value} column link(s) (${link.kinds.join(', ')})`}</title>
            </path>;
          })}
        </g>
        {result.graph.nodes.map((node: Node) => {
          const left = (node.x1 ?? 0) < result.width - 40;
          const labelX = left ? (node.x1 ?? 0) + 8 : (node.x0 ?? 0) - 8;
          return <g key={node.id} role="button" tabIndex={0} className="lineage-flow-node"
            aria-label={`${node.workspace ?? ''} ${node.dataset}`} onClick={() => onSelectDataset(node.columns)}
            onKeyDown={(event) => { if (event.key === 'Enter' || event.key === ' ') onSelectDataset(node.columns); }}>
            <title>{`${node.workspace ? `${node.workspace} / ` : ''}${node.dataset}: ${node.columns.length} column(s)`}</title>
            <rect x={node.x0} y={node.y0} width={(node.x1 ?? 0) - (node.x0 ?? 0)}
              height={Math.max(2, (node.y1 ?? 0) - (node.y0 ?? 0))} rx="3" fill={color(node.workspace)} />
            <text x={labelX} y={((node.y0 ?? 0) + (node.y1 ?? 0)) / 2 + 4}
              textAnchor={left ? 'start' : 'end'} className="fill-foreground lineage-flow-label">
              {name(node)}
            </text>
          </g>;
        })}
      </svg>
      </div>
    </div>
  );
}
