/**
 * Function schema types for RayfinClient.
 *
 * AUTO-GENERATED — do not edit manually.
 * Re-generated automatically when function source files change.
 *
 * If this file is not updating automatically, run:
 *   rayfin dev functions apply
 *
 * The schema is a closed object type: only the function names listed
 * below are accepted by RayfinClient.functions.<name>.invoke(...).
 * Adding, renaming, or changing the signature of a udf.func() call
 * regenerates this file and surfaces type errors at every consumer.
 *
 * IMPORTANT: This file must NOT import any Node.js packages — it is
 * resolved by the frontend app's TypeScript compiler.
 */

export type AppFunctionsSchema = {
  whoami: {
    input: Record<string, never>;
    output: { userId: string; isAdmin: boolean; adminsConfigured: boolean };
  };
  listWorkspaces: {
    input: Record<string, never>;
    output: { id: string; name: string; type: string }[];
  };
  listItems: {
    input: { workspaceId: string };
    output: { id: string; name: string; type: string }[];
  };
  getProfiles: {
    input: Record<string, never>;
    output: { name: string; config: { workspaces: string[]; crossWorkspace: boolean; direction: 'both' | 'upstream' | 'downstream'; itemTypes: string[]; items: string[]; excludeItems: string[]; excludeWorkspaces: string[]; sources: { dbt: boolean; notebooks: boolean; pipelines: boolean; semanticModels: boolean; reports: boolean }; columns: 'delta' | 'sql'; maxItems: number; replaceScope: boolean; keepRuns: number; graph: boolean }; updatedAt: string }[];
  };
  saveProfile: {
    input: { name: string; config: { workspaces: string[]; crossWorkspace: boolean; direction: 'both' | 'upstream' | 'downstream'; itemTypes: string[]; items: string[]; excludeItems: string[]; excludeWorkspaces: string[]; sources: { dbt: boolean; notebooks: boolean; pipelines: boolean; semanticModels: boolean; reports: boolean }; columns: 'delta' | 'sql'; maxItems: number; replaceScope: boolean; keepRuns: number; graph: boolean } };
    output: { name: string; config: { workspaces: string[]; crossWorkspace: boolean; direction: 'both' | 'upstream' | 'downstream'; itemTypes: string[]; items: string[]; excludeItems: string[]; excludeWorkspaces: string[]; sources: { dbt: boolean; notebooks: boolean; pipelines: boolean; semanticModels: boolean; reports: boolean }; columns: 'delta' | 'sql'; maxItems: number; replaceScope: boolean; keepRuns: number; graph: boolean }; updatedAt: string }[];
  };
  deleteProfile: {
    input: { name: string };
    output: { name: string; config: { workspaces: string[]; crossWorkspace: boolean; direction: 'both' | 'upstream' | 'downstream'; itemTypes: string[]; items: string[]; excludeItems: string[]; excludeWorkspaces: string[]; sources: { dbt: boolean; notebooks: boolean; pipelines: boolean; semanticModels: boolean; reports: boolean }; columns: 'delta' | 'sql'; maxItems: number; replaceScope: boolean; keepRuns: number; graph: boolean }; updatedAt: string }[];
  };
  startAction: {
    input: { request: { action: 'scan' | 'delete' | 'prune' | 'health' | 'cleanup' | 'optimize'; config: null | { workspaces: string[]; crossWorkspace: boolean; direction: 'both' | 'upstream' | 'downstream'; itemTypes: string[]; items: string[]; excludeItems: string[]; excludeWorkspaces: string[]; sources: { dbt: boolean; notebooks: boolean; pipelines: boolean; semanticModels: boolean; reports: boolean }; columns: 'delta' | 'sql'; maxItems: number; replaceScope: boolean; keepRuns: number; graph: boolean }; runIds: string[]; keepRuns: number; olderThanDays: number; dryRun: boolean; vacuumHours: number } };
    output: { jobId: string; activityId: string };
  };
  getJob: {
    input: { jobId: string; activityId: string };
    output: { status: string; startedAt: null | string; endedAt: null | string; failure: null | string; summary: null | string };
  };
  listRuns: {
    input: Record<string, never>;
    output: { runId: string; extractedAt: string; workspace: string; scope: string; workspaces: string; nodes: number; edges: number; gaps: number; reports: number }[];
  };
  getSnapshot: {
    input: { runId: string };
    output: null | string;
  };
  listActivity: {
    input: Record<string, never>;
    output: { id: string; action: string; startedAt: string; finishedAt: string; status: string; summary: string }[];
  };
  listHealth: {
    input: Record<string, never>;
    output: { checkedAt: string; runId: string; item: string; name: string; type: string; workspace: string; status: string; currentName: null | string; detail: null | string }[];
  };
  listAdmins: {
    input: Record<string, never>;
    output: { id: string; name: string; email: string }[];
  };
  saveAdmins: {
    input: { people: { id: string; name: string; email: string }[] };
    output: { id: string; name: string; email: string }[];
  };
  getSchedule: {
    input: Record<string, never>;
    output: { settings: { enabled: boolean; time: string; timeZone: string; scans: string[]; maintenance: { weekday: number; keepRuns: number; olderThanDays: number; cleanup: boolean; optimize: boolean; vacuumHours: number }; alerts: boolean }; fabricScheduleId: null | string; fabricEnabled: boolean };
  };
  saveSchedule: {
    input: { settings: { enabled: boolean; time: string; timeZone: string; scans: string[]; maintenance: { weekday: number; keepRuns: number; olderThanDays: number; cleanup: boolean; optimize: boolean; vacuumHours: number }; alerts: boolean } };
    output: { settings: { enabled: boolean; time: string; timeZone: string; scans: string[]; maintenance: { weekday: number; keepRuns: number; olderThanDays: number; cleanup: boolean; optimize: boolean; vacuumHours: number }; alerts: boolean }; fabricScheduleId: null | string; fabricEnabled: boolean };
  };
};
