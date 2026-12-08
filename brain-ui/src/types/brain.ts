export type LayoutMode = "constellation" | "semantic";
export type ColorByMode = "cluster" | "type";

export interface ExecutionSummary {
  goals: number;
  tasks: number;
  checkpoints: number;
  handoffs: number;
}

export interface GraphNode {
  id: string;
  node_type: string;
  layer: "knowledge" | "execution";
  tier: 0 | 1 | 2;
  depth?: number;
  shelf_path?: string[];
  is_shelf?: boolean;
  primary_project_key: string | null;
  history_count: number;
  canonical_key: string;
  title: string;
  summary: string;
  status: string;
  sensitivity: string;
  importance: number;
  source_client: string;
  degree: number;
  betweenness: number;
  community_id: number;
  community_label: string;
  evidence_count: number;
  execution_summary?: ExecutionSummary;
  sx: number;
  sy: number;
  sz: number;
  created_at: string | null;
  updated_at: string | null;
  x?: number;
  y?: number;
  z?: number;
  fx?: number;
  fy?: number;
  fz?: number;
}

export interface GraphEdge {
  id: string;
  source: string | GraphNode;
  target: string | GraphNode;
  relation_type: string;
  edge_role?: "containment" | "associative";
  weight: number;
  valid_from: string | null;
  valid_to: string | null;
}

export interface CommunityInfo {
  id: number;
  label: string;
  node_count: number;
  top_concepts: string[];
}

export interface GraphMeta {
  total_nodes: number;
  total_edges: number;
  active_nodes: number;
  sleeping_nodes?: number;
  superseded_nodes: number;
  knowledge_nodes: number;
  execution_nodes: number;
  include_execution: boolean;
  include_sleeping?: boolean;
  has_semantic_coords: boolean;
  sqlite_vec_active: boolean;
}

export interface GraphResponse {
  nodes: GraphNode[];
  edges: GraphEdge[];
  communities: CommunityInfo[];
  meta: GraphMeta;
}

export interface NeighborSummary {
  id: string;
  title: string;
  node_type: string;
  canonical_key: string;
  status: string;
  sensitivity: string;
}

export interface NodeEdgeItem {
  id: string;
  relation_type: string;
  weight: number;
  valid_to: string | null;
  neighbor: NeighborSummary | null;
}

export interface SupersedesItem {
  id: string;
  title: string;
  summary: string;
  status: string;
  updated_at: string | null;
}

export interface NodeEpisodeItem {
  id: number;
  source_type: string;
  source_client: string;
  created_at: string | null;
  preview: string;
}

export interface ExecutionEvidenceItem {
  id: string;
  title: string;
  summary: string;
  status: string;
  node_type: string;
}

export interface NodeHistoryEntry {
  previous_title: string;
  previous_summary: string;
  previous_status?: string;
  replaced_at: string;
  replaced_by_client: string;
  reason?: string;
}

export interface NodeDetailResponse {
  id: string;
  node_type: string;
  layer: "knowledge" | "execution";
  canonical_key: string;
  title: string;
  summary: string;
  attributes: Record<string, unknown>;
  history: NodeHistoryEntry[];
  sources?: string[];
  aliases: string[];
  ref_table: string | null;
  ref_id: string | null;
  status: string;
  sensitivity: string;
  importance: number;
  source_client: string;
  created_at: string | null;
  updated_at: string | null;
  incoming_edges: NodeEdgeItem[];
  outgoing_edges: NodeEdgeItem[];
  supersedes_chain: {
    older: SupersedesItem[];
    newer: SupersedesItem[];
  };
  episodes: NodeEpisodeItem[];
  evidence?: {
    statements: NodeEpisodeItem[];
    attached_execution: {
      goals: ExecutionEvidenceItem[];
      tasks: ExecutionEvidenceItem[];
      checkpoints: ExecutionEvidenceItem[];
      handoffs: ExecutionEvidenceItem[];
      priorities: ExecutionEvidenceItem[];
      blockers: ExecutionEvidenceItem[];
    };
  };
}

export interface SearchMatch {
  node_id: string;
  title: string;
  node_type: string;
  canonical_key: string;
  score: number;
  summary: string;
}

export interface GraphSearchResponse {
  query: string;
  matches: SearchMatch[];
  highlight_node_ids: string[];
  highlight_edge_ids: string[];
  withheld_secrets_count: number;
  vector_backend: string;
}

export interface TelemetryResponse {
  ontology_counts: {
    nodes_by_class: Record<string, number>;
    edges_by_relation: Record<string, number>;
  };
  stream_counts: Record<string, number>;
  projects: Array<{
    id: string;
    canonical_key: string;
    slug: string;
    title: string;
    connected_nodes: number;
    checkpoints: number;
    pending_handoffs: number;
  }>;
  sync_cursors: Array<{
    client_id: string;
    project_key: string;
    last_episode_id: number;
    updated_at: string | null;
  }>;
  pending_handoffs: Array<{
    id: string;
    title: string;
    summary: string;
    status: string;
    source_client: string;
    target_client: string;
    created_at: string | null;
  }>;
  recent_checkpoints: Array<{
    id: string;
    title: string;
    summary: string;
    source_client: string;
    tests_status: string;
    files_changed: string[];
    created_at: string | null;
  }>;
  recent_audit: Array<{
    id: number;
    client_id: string;
    operation: string;
    tier: string;
    decision: string;
    redacted_count: number;
    created_at: string | null;
  }>;
  db_status: {
    journal_mode: string;
    sqlite_vec_active: boolean;
    total_nodes: number;
    total_edges: number;
    total_episodes: number;
  };
}

export interface PhysicsSettings {
  repelForce: number; // -40 to -450
  linkDistance: number; // 25 to 160
  centerGravity: number; // 0.01 to 0.2
}

import {
  getSpectralClusterColor,
  SECRET_COLOR,
  SPECTRAL_PALETTE,
  SUPERSEDED_COLOR,
  TYPE_SPECTRAL_COLORS,
} from "../lib/optics";

export const COMMUNITY_PALETTE: string[] = SPECTRAL_PALETTE;
export const ONTOLOGY_COLORS: Record<string, string> = TYPE_SPECTRAL_COLORS;

export function getCommunityColor(communityId: number): string {
  return getSpectralClusterColor(communityId);
}

export function getNodeColor(
  node: Pick<GraphNode, "node_type" | "sensitivity" | "community_id" | "layer"> & { status?: string },
  colorBy: ColorByMode = "cluster"
): string {
  if (node.status === "superseded") return SUPERSEDED_COLOR;
  if (node.sensitivity === "secret") return SECRET_COLOR;
  if (node.node_type === "self") return "#ffffff";
  if (node.layer === "execution") {
    return TYPE_SPECTRAL_COLORS[node.node_type.toLowerCase()] || "#c9a87c";
  }
  if (colorBy === "cluster") {
    return getSpectralClusterColor(node.community_id);
  }
  return TYPE_SPECTRAL_COLORS[node.node_type.toLowerCase()] || "#d4dae3";
}

export function getRoleLabel(nodeType: string, layer: string): string {
  const t = nodeType.toLowerCase();
  if (t === "self") return "IDENTITY ROOT";
  if (t === "identity") return "IDENTITY";
  if (t === "project") return "PROJECT HUB";
  if (t === "domain") return "LIFE DOMAIN";
  if (t === "feature") return "FEATURE SHELF";
  if (t === "pillar") return "PILLAR SHELF";
  if (t === "topic") return "TOPIC SHELF";
  if (t === "concept") return "BRIDGE CONCEPT";
  if (t === "tech") return "TECH";
  if (t === "person") return "PERSON";
  if (layer === "execution") return `EXECUTION · ${t.toUpperCase()}`;
  return `KNOWLEDGE · ${t.toUpperCase()}`;
}
