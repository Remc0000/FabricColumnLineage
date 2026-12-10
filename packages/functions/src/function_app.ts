import {
  AudienceType,
  UserDataFunctions,
  type RayfinContext,
} from '@microsoft/fabric-user-data-functions';
import sql from 'mssql';

/*
 * Management API for the lineage app. Functions run with the app identity, so
 * every management call is gated by the admin allow-list in the lineage
 * lakehouse (Files/config/admins.json); only people who can write to that
 * lakehouse can change it. Reading scan results is open to signed-in users.
 */

const LINEAGE_WORKSPACE = '7672928c-f04b-4a22-b35c-eca5f7dca91f';
const LINEAGE_LAKEHOUSE = '3802780b-a144-45cd-8e3f-c1932a1af93a';
const NOTEBOOK_NAME = 'lineage_extractor';
const FABRIC = 'https://api.fabric.microsoft.com/v1';
const FILES = `https://onelake.dfs.fabric.microsoft.com/${LINEAGE_WORKSPACE}/${LINEAGE_LAKEHOUSE}/Files`;
const GUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const EMAIL = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;
const APP_URL = 'https://game-frost-f2d54e8a46-westus3.webapp.fabricapps.net';
const TIMEOUT_MS = 30_000;

type Tokens = { Fabric: string; Storage: string; Sql: string };
type Caller = { user: { id: string }; Tokens: Tokens };

export type Access = {
  userId: string;
  isAdmin: boolean;
  adminsConfigured: boolean;
};

export type Workspace = { id: string; name: string; type: string };

export type FabricItem = { id: string; name: string; type: string };

export type ScanSources = {
  dbt: boolean;
  notebooks: boolean;
  pipelines: boolean;
  semanticModels: boolean;
  reports: boolean;
};

export type ScanConfig = {
  workspaces: string[];
  crossWorkspace: boolean;
  direction: 'both' | 'upstream' | 'downstream';
  itemTypes: string[];
  items: string[];
  excludeItems: string[];
  excludeWorkspaces: string[];
  sources: ScanSources;
  columns: 'delta' | 'sql';
  maxItems: number;
  replaceScope: boolean;
  keepRuns: number;
  graph: boolean;
};

export type ScanProfile = { name: string; config: ScanConfig; updatedAt: string };

export type ActionRequest = {
  action: 'scan' | 'delete' | 'prune' | 'health' | 'cleanup' | 'optimize';
  config: ScanConfig | null;
  runIds: string[];
  keepRuns: number;
  olderThanDays: number;
  dryRun: boolean;
  vacuumHours: number;
};

export type Started = { jobId: string; activityId: string };

export type JobState = {
  status: string;
  startedAt: string | null;
  endedAt: string | null;
  failure: string | null;
  summary: string | null;
};

export type RunRow = {
  runId: string;
  extractedAt: string;
  workspace: string;
  scope: string;
  workspaces: string;
  nodes: number;
  edges: number;
  gaps: number;
  reports: number;
};

export type ActivityRow = {
  id: string;
  action: string;
  startedAt: string;
  finishedAt: string;
  status: string;
  summary: string;
};

export type HealthRow = {
  checkedAt: string;
  runId: string;
  item: string;
  name: string;
  type: string;
  workspace: string;
  status: string;
  currentName: string | null;
  detail: string | null;
};

export type AdminPerson = { id: string; name: string; email: string };

export type MaintenanceSettings = {
  /** 0 = Sunday ... 6 = Saturday (UTC); -1 = no automatic maintenance. */
  weekday: number;
  keepRuns: number;
  olderThanDays: number;
  cleanup: boolean;
  optimize: boolean;
  vacuumHours: number;
};

export type ScheduleSettings = {
  enabled: boolean;
  /** HH:mm in timeZone. */
  time: string;
  /** Windows time zone ID, as the Fabric scheduler expects. */
  timeZone: string;
  scans: string[];
  maintenance: MaintenanceSettings;
  alerts: boolean;
};

export type ScheduleState = {
  settings: ScheduleSettings;
  fabricScheduleId: string | null;
  fabricEnabled: boolean;
};

async function call(url: string, token: string, init: RequestInit = {}): Promise<Response> {
  return fetch(url, {
    ...init,
    signal: AbortSignal.timeout(TIMEOUT_MS),
    headers: { Authorization: `Bearer ${token}`, ...(init.headers ?? {}) },
  });
}

async function readFile(token: string, path: string): Promise<string | null> {
  const response = await call(`${FILES}/${path}`, token);
  if (response.status === 404) return null;
  if (!response.ok) throw new Error(`OneLake read of ${path} failed (${response.status})`);
  return response.text();
}

async function writeFile(token: string, path: string, text: string): Promise<void> {
  const body = new TextEncoder().encode(text);
  const url = `${FILES}/${path}`;
  const create = await call(`${url}?resource=file&overwrite=true`, token, { method: 'PUT' });
  if (!create.ok) throw new Error(`OneLake create of ${path} failed (${create.status})`);
  const append = await call(`${url}?action=append&position=0`, token, { method: 'PATCH', body });
  if (!append.ok) throw new Error(`OneLake append to ${path} failed (${append.status})`);
  const flush = await call(`${url}?action=flush&position=${body.length}`, token, { method: 'PATCH' });
  if (!flush.ok) throw new Error(`OneLake flush of ${path} failed (${flush.status})`);
}

async function access(ctx: Caller): Promise<Access> {
  const text = await readFile(ctx.Tokens.Storage, 'config/admins.json');
  const admins = text ? ((JSON.parse(text) as { admins?: string[] }).admins ?? []) : [];
  return {
    userId: ctx.user.id,
    isAdmin: admins.includes(ctx.user.id),
    adminsConfigured: admins.length > 0,
  };
}

async function requireAdmin(ctx: Caller): Promise<void> {
  if (!(await access(ctx)).isAdmin) {
    throw new Error(
      `Not authorized: add ${ctx.user.id} to Files/config/admins.json in the lineage lakehouse to manage scans.`,
    );
  }
}

async function fabricList<T>(ctx: Caller, path: string): Promise<T[]> {
  const values: T[] = [];
  let continuation: string | undefined;
  do {
    const sep = path.includes('?') ? '&' : '?';
    const suffix = continuation ? `${sep}continuationToken=${encodeURIComponent(continuation)}` : '';
    const response = await call(`${FABRIC}${path}${suffix}`, ctx.Tokens.Fabric);
    if (!response.ok) throw new Error(`Fabric request ${path} failed (${response.status})`);
    const page = (await response.json()) as { value: T[]; continuationToken?: string };
    values.push(...page.value);
    continuation = page.continuationToken;
  } while (continuation && values.length < 5000);
  return values;
}

function guid(value: string, label: string): string {
  if (!GUID.test(value)) throw new Error(`${label} must be a GUID`);
  return value.toLowerCase();
}

function checkConfig(config: ScanConfig): ScanConfig {
  if (!config.workspaces.length) throw new Error('Select at least one workspace');
  for (const id of [...config.workspaces, ...config.items, ...config.excludeItems, ...config.excludeWorkspaces]) {
    guid(id, 'Workspace and item IDs');
  }
  if (!(config.maxItems >= 1 && config.maxItems <= 5000)) {
    throw new Error('Max items must be between 1 and 5000');
  }
  return config;
}

async function profiles(token: string): Promise<ScanProfile[]> {
  const text = await readFile(token, 'config/profiles.json');
  return text ? ((JSON.parse(text) as { profiles?: ScanProfile[] }).profiles ?? []) : [];
}

async function notebookId(ctx: Caller): Promise<string> {
  const notebooks = await fabricList<{ id: string; displayName: string }>(
    ctx,
    `/workspaces/${LINEAGE_WORKSPACE}/notebooks`,
  );
  const notebook = notebooks.find((n) => n.displayName === NOTEBOOK_NAME);
  if (!notebook) throw new Error(`Notebook ${NOTEBOOK_NAME} is not deployed in the lineage workspace`);
  return notebook.id;
}

let sqlServer: Promise<string> | undefined;

async function query<T>(ctx: Caller, statement: string): Promise<T[]> {
  sqlServer ??= (async () => {
    const response = await call(
      `${FABRIC}/workspaces/${LINEAGE_WORKSPACE}/lakehouses/${LINEAGE_LAKEHOUSE}`,
      ctx.Tokens.Fabric,
    );
    if (!response.ok) throw new Error(`Lakehouse lookup failed (${response.status})`);
    const lakehouse = (await response.json()) as {
      properties: { sqlEndpointProperties: { connectionString: string } };
    };
    return lakehouse.properties.sqlEndpointProperties.connectionString;
  })().catch((error: unknown) => {
    sqlServer = undefined;
    throw error;
  });
  const pool = await new sql.ConnectionPool({
    server: await sqlServer,
    database: 'lineage_lh',
    options: { encrypt: true, trustServerCertificate: false },
    authentication: {
      type: 'azure-active-directory-access-token',
      options: { token: ctx.Tokens.Sql },
    },
    requestTimeout: TIMEOUT_MS,
  }).connect();
  try {
    return (await pool.request().query<T>(statement)).recordset;
  } catch (error) {
    // 208: the table has not been written yet, which means no rows.
    if ((error as { number?: number }).number === 208) return [];
    throw error;
  } finally {
    await pool.close();
  }
}

const udf = new UserDataFunctions();

udf.func(
  'whoami',
  async (
    ctx: RayfinContext<Record<string, never>, AudienceType.Fabric | AudienceType.Storage | AudienceType.Sql>,
  ): Promise<Access> => access(ctx),
  [],
);

udf.func(
  'listWorkspaces',
  async (
    ctx: RayfinContext<Record<string, never>, AudienceType.Fabric | AudienceType.Storage | AudienceType.Sql>,
  ): Promise<Workspace[]> => {
    await requireAdmin(ctx);
    const rows = await fabricList<{ id: string; displayName: string; type: string }>(ctx, '/workspaces');
    return rows
      .map((w) => ({ id: w.id, name: w.displayName, type: w.type }))
      .sort((a, b) => a.name.localeCompare(b.name));
  },
  [],
);

udf.func(
  'listItems',
  async (
    workspaceId: string,
    ctx: RayfinContext<Record<string, never>, AudienceType.Fabric | AudienceType.Storage | AudienceType.Sql>,
  ): Promise<FabricItem[]> => {
    await requireAdmin(ctx);
    const rows = await fabricList<{ id: string; displayName: string; type: string }>(
      ctx,
      `/workspaces/${guid(workspaceId, 'Workspace')}/items`,
    );
    return rows
      .map((i) => ({ id: i.id, name: i.displayName, type: i.type }))
      .sort((a, b) => a.type.localeCompare(b.type) || a.name.localeCompare(b.name));
  },
  [],
);

udf.func(
  'getProfiles',
  async (
    ctx: RayfinContext<Record<string, never>, AudienceType.Fabric | AudienceType.Storage | AudienceType.Sql>,
  ): Promise<ScanProfile[]> => {
    await requireAdmin(ctx);
    return profiles(ctx.Tokens.Storage);
  },
  [],
);

udf.func(
  'saveProfile',
  async (
    name: string,
    config: ScanConfig,
    ctx: RayfinContext<Record<string, never>, AudienceType.Fabric | AudienceType.Storage | AudienceType.Sql>,
  ): Promise<ScanProfile[]> => {
    await requireAdmin(ctx);
    const clean = name.trim().slice(0, 80);
    if (!clean) throw new Error('Name the profile');
    const profile: ScanProfile = { name: clean, config: checkConfig(config), updatedAt: new Date().toISOString() };
    const next = [...(await profiles(ctx.Tokens.Storage)).filter((p) => p.name !== clean), profile].sort((a, b) =>
      a.name.localeCompare(b.name),
    );
    await writeFile(ctx.Tokens.Storage, 'config/profiles.json', JSON.stringify({ profiles: next }, null, 2));
    return next;
  },
  [],
);

udf.func(
  'deleteProfile',
  async (
    name: string,
    ctx: RayfinContext<Record<string, never>, AudienceType.Fabric | AudienceType.Storage | AudienceType.Sql>,
  ): Promise<ScanProfile[]> => {
    await requireAdmin(ctx);
    const next = (await profiles(ctx.Tokens.Storage)).filter((p) => p.name !== name);
    await writeFile(ctx.Tokens.Storage, 'config/profiles.json', JSON.stringify({ profiles: next }, null, 2));
    return next;
  },
  [],
);

udf.func(
  'startAction',
  async (
    request: ActionRequest,
    ctx: RayfinContext<Record<string, never>, AudienceType.Fabric | AudienceType.Storage | AudienceType.Sql>,
  ): Promise<Started> => {
    await requireAdmin(ctx);
    const parameters: Record<string, { value: string | number | boolean; type: string }> = {
      action: { value: request.action, type: 'string' },
    };
    switch (request.action) {
      case 'scan':
        if (!request.config) throw new Error('A scan needs a configuration');
        parameters.config = { value: JSON.stringify(checkConfig(request.config)), type: 'string' };
        break;
      case 'delete':
        if (!request.runIds.length) throw new Error('Select at least one run');
        parameters.run_ids = { value: request.runIds.map((id) => guid(id, 'Run')).join(','), type: 'string' };
        break;
      case 'prune':
        if (request.keepRuns <= 0 && request.olderThanDays <= 0) {
          throw new Error('Set the runs to keep or a maximum age');
        }
        parameters.keep_runs = { value: Math.trunc(request.keepRuns), type: 'int' };
        parameters.older_than_days = { value: Math.trunc(request.olderThanDays), type: 'int' };
        parameters.dry_run = { value: request.dryRun, type: 'bool' };
        break;
      case 'cleanup':
        parameters.dry_run = { value: request.dryRun, type: 'bool' };
        break;
      case 'optimize':
        parameters.vacuum_hours = { value: Math.max(0, Math.trunc(request.vacuumHours)), type: 'int' };
        break;
      case 'health':
        break;
      default:
        throw new Error('Unknown action');
    }
    const activityId = crypto.randomUUID();
    parameters.activity_id = { value: activityId, type: 'string' };
    const response = await call(
      `${FABRIC}/workspaces/${LINEAGE_WORKSPACE}/items/${await notebookId(ctx)}/jobs/instances?jobType=RunNotebook`,
      ctx.Tokens.Fabric,
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ executionData: { parameters } }),
      },
    );
    if (response.status !== 202) throw new Error(`Could not start the notebook job (${response.status})`);
    const jobId = (response.headers.get('Location') ?? '').split('/').pop() ?? '';
    if (!GUID.test(jobId)) throw new Error('The job was accepted without a job ID');
    return { jobId, activityId };
  },
  [],
);

udf.func(
  'getJob',
  async (
    jobId: string,
    activityId: string,
    ctx: RayfinContext<Record<string, never>, AudienceType.Fabric | AudienceType.Storage | AudienceType.Sql>,
  ): Promise<JobState> => {
    await requireAdmin(ctx);
    const response = await call(
      `${FABRIC}/workspaces/${LINEAGE_WORKSPACE}/items/${await notebookId(ctx)}/jobs/instances/${guid(jobId, 'Job')}`,
      ctx.Tokens.Fabric,
    );
    if (!response.ok) throw new Error(`Job lookup failed (${response.status})`);
    const job = (await response.json()) as {
      status: string;
      startTimeUtc?: string | null;
      endTimeUtc?: string | null;
      failureReason?: { message?: string } | null;
    };
    let failure = job.failureReason?.message ?? null;
    if (job.status === 'Failed') {
      const log = await readFile(ctx.Tokens.Storage, `logs/${guid(activityId, 'Activity')}.txt`);
      if (log) failure = log.slice(-4000);
    }
    let summary: string | null = null;
    if (job.status === 'Completed') {
      const rows = await query<{ summary: string }>(
        ctx,
        `SELECT summary FROM dbo.lineage_activity WHERE id = '${guid(activityId, 'Activity')}'`,
      );
      summary = rows[0]?.summary ?? null;
    }
    return {
      status: job.status,
      startedAt: job.startTimeUtc ?? null,
      endedAt: job.endTimeUtc ?? null,
      failure,
      summary,
    };
  },
  [],
);

udf.func(
  'listRuns',
  async (
    ctx: RayfinContext<Record<string, never>, AudienceType.Fabric | AudienceType.Storage | AudienceType.Sql>,
  ): Promise<RunRow[]> =>
    query<RunRow>(
      ctx,
      `SELECT run_id AS runId, extracted_at AS extractedAt, workspace, scope,
              workspaces, CAST(nodes AS int) AS nodes, CAST(edges AS int) AS edges, CAST(gaps AS int) AS gaps,
              CAST(reports AS int) AS reports
         FROM dbo.lineage_runs ORDER BY extracted_at DESC`,
    ),
  [],
);

udf.func(
  'getSnapshot',
  async (
    runId: string,
    ctx: RayfinContext<Record<string, never>, AudienceType.Fabric | AudienceType.Storage | AudienceType.Sql>,
  ): Promise<string | null> => readFile(ctx.Tokens.Storage, `snapshots/${guid(runId, 'Run')}.json`),
  [],
);

udf.func(
  'listActivity',
  async (
    ctx: RayfinContext<Record<string, never>, AudienceType.Fabric | AudienceType.Storage | AudienceType.Sql>,
  ): Promise<ActivityRow[]> => {
    await requireAdmin(ctx);
    return query<ActivityRow>(
      ctx,
      `SELECT TOP 50 id, action, started_at AS startedAt,
              finished_at AS finishedAt, status, LEFT(summary, 4000) AS summary
         FROM dbo.lineage_activity ORDER BY started_at DESC`,
    );
  },
  [],
);

udf.func(
  'listHealth',
  async (
    ctx: RayfinContext<Record<string, never>, AudienceType.Fabric | AudienceType.Storage | AudienceType.Sql>,
  ): Promise<HealthRow[]> => {
    await requireAdmin(ctx);
    return query<HealthRow>(
      ctx,
      `SELECT TOP 500 checked_at AS checkedAt, run_id AS runId, item, name, type,
              workspace, status, current_name AS currentName, detail
         FROM dbo.lineage_health ORDER BY CASE WHEN status = 'ok' THEN 1 ELSE 0 END, name`,
    );
  },
  [],
);

type AdminsFile = { admins?: string[]; people?: AdminPerson[] };

async function adminPeople(token: string): Promise<AdminPerson[]> {
  const text = await readFile(token, 'config/admins.json');
  const file: AdminsFile = text ? (JSON.parse(text) as AdminsFile) : {};
  const people = new Map((file.people ?? []).map((p) => [p.id.toLowerCase(), p]));
  return (file.admins ?? []).map((id) => people.get(id.toLowerCase()) ?? { id, name: '', email: '' });
}

udf.func(
  'listAdmins',
  async (
    ctx: RayfinContext<Record<string, never>, AudienceType.Fabric | AudienceType.Storage | AudienceType.Sql>,
  ): Promise<AdminPerson[]> => {
    await requireAdmin(ctx);
    return adminPeople(ctx.Tokens.Storage);
  },
  [],
);

udf.func(
  'saveAdmins',
  async (
    people: AdminPerson[],
    ctx: RayfinContext<Record<string, never>, AudienceType.Fabric | AudienceType.Storage | AudienceType.Sql>,
  ): Promise<AdminPerson[]> => {
    await requireAdmin(ctx);
    const clean = new Map<string, AdminPerson>();
    for (const person of people) {
      const id = guid(person.id.trim(), 'Admin object IDs');
      const email = person.email.trim();
      if (email && !EMAIL.test(email)) throw new Error(`${email} is not an email address`);
      clean.set(id, { id, name: person.name.trim().slice(0, 120), email });
    }
    if (!clean.has(ctx.user.id.toLowerCase())) throw new Error('You cannot remove yourself as an admin');
    const next = [...clean.values()].sort((a, b) => (a.name || a.id).localeCompare(b.name || b.id));
    await writeFile(
      ctx.Tokens.Storage,
      'config/admins.json',
      JSON.stringify({ admins: next.map((p) => p.id), people: next }, null, 2),
    );
    return next;
  },
  [],
);

const DEFAULT_SCHEDULE: ScheduleSettings = {
  enabled: false,
  time: '02:00',
  timeZone: 'W. Europe Standard Time',
  scans: [],
  maintenance: { weekday: 0, keepRuns: 10, olderThanDays: 0, cleanup: true, optimize: true, vacuumHours: 168 },
  alerts: true,
};

type FabricSchedule = { id: string; enabled: boolean };

async function fabricSchedule(ctx: Caller, notebook: string): Promise<FabricSchedule | null> {
  const schedules = await fabricList<FabricSchedule>(
    ctx,
    `/workspaces/${LINEAGE_WORKSPACE}/items/${notebook}/jobs/RunNotebook/schedules`,
  );
  return schedules[0] ?? null;
}

async function scheduleSettings(token: string): Promise<ScheduleSettings> {
  const text = await readFile(token, 'config/schedule.json');
  const saved = text ? (JSON.parse(text) as Partial<ScheduleSettings>) : {};
  return {
    ...DEFAULT_SCHEDULE,
    ...saved,
    maintenance: { ...DEFAULT_SCHEDULE.maintenance, ...(saved.maintenance ?? {}) },
  };
}

function localDateTime(date: Date): string {
  return date.toISOString().slice(0, 19);
}

udf.func(
  'getSchedule',
  async (
    ctx: RayfinContext<Record<string, never>, AudienceType.Fabric | AudienceType.Storage | AudienceType.Sql>,
  ): Promise<ScheduleState> => {
    await requireAdmin(ctx);
    const current = await fabricSchedule(ctx, await notebookId(ctx));
    return {
      settings: await scheduleSettings(ctx.Tokens.Storage),
      fabricScheduleId: current?.id ?? null,
      fabricEnabled: current?.enabled ?? false,
    };
  },
  [],
);

udf.func(
  'saveSchedule',
  async (
    settings: ScheduleSettings,
    ctx: RayfinContext<Record<string, never>, AudienceType.Fabric | AudienceType.Storage | AudienceType.Sql>,
  ): Promise<ScheduleState> => {
    await requireAdmin(ctx);
    if (!/^([01]\d|2[0-3]):[0-5]\d$/.test(settings.time)) throw new Error('Time must be HH:mm');
    if (!settings.timeZone.trim()) throw new Error('Choose a time zone');
    const m = settings.maintenance;
    if (!Number.isInteger(m.weekday) || m.weekday < -1 || m.weekday > 6) throw new Error('Invalid maintenance day');
    const known = new Set((await profiles(ctx.Tokens.Storage)).map((p) => p.name));
    const missing = settings.scans.filter((name) => !known.has(name));
    if (missing.length) throw new Error(`Unknown scan profiles: ${missing.join(', ')}`);
    const clean: ScheduleSettings = {
      ...settings,
      timeZone: settings.timeZone.trim(),
      maintenance: {
        ...m,
        keepRuns: Math.max(0, Math.trunc(m.keepRuns)),
        olderThanDays: Math.max(0, Math.trunc(m.olderThanDays)),
        vacuumHours: Math.max(0, Math.trunc(m.vacuumHours)),
      },
    };
    await writeFile(
      ctx.Tokens.Storage,
      'config/schedule.json',
      JSON.stringify({ ...clean, appUrl: APP_URL, updatedAt: new Date().toISOString() }, null, 2),
    );

    const notebook = await notebookId(ctx);
    const current = await fabricSchedule(ctx, notebook);
    const base = `${FABRIC}/workspaces/${LINEAGE_WORKSPACE}/items/${notebook}/jobs/RunNotebook/schedules`;
    const now = new Date();
    const body = JSON.stringify({
      enabled: clean.enabled,
      configuration: {
        type: 'Daily',
        startDateTime: localDateTime(now),
        endDateTime: localDateTime(new Date(now.getTime() + 5 * 365 * 24 * 3600 * 1000)),
        localTimeZoneId: clean.timeZone,
        times: [clean.time],
      },
    });
    let saved: FabricSchedule | null = current;
    if (current || clean.enabled) {
      const response = await call(current ? `${base}/${current.id}` : base, ctx.Tokens.Fabric, {
        method: current ? 'PATCH' : 'POST',
        headers: { 'Content-Type': 'application/json' },
        body,
      });
      if (!response.ok) {
        throw new Error(`Fabric schedule update failed (${response.status}): ${(await response.text()).slice(0, 300)}`);
      }
      saved = (await response.json()) as FabricSchedule;
    }
    return { settings: clean, fabricScheduleId: saved?.id ?? null, fabricEnabled: saved?.enabled ?? false };
  },
  [],
);
