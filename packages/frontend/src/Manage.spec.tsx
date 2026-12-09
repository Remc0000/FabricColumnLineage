import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import { Manage } from './Manage';

const api = vi.hoisted(() => {
  const fn = (value: unknown) => ({ invoke: vi.fn().mockResolvedValue(value) });
  return {
    whoami: fn({ userId: 'user-1', isAdmin: false, adminsConfigured: false }),
    listWorkspaces: fn([{ id: 'ws-1', name: 'DBTTest', type: 'Workspace' }]),
    getProfiles: fn([]),
    listItems: fn([{ id: 'it-1', name: 'sales_dbt_job', type: 'DataBuildToolJob' }]),
    listRuns: fn([]),
    startAction: fn({ jobId: 'job-1', activityId: 'act-1' }),
    getJob: fn({ status: 'Completed', startedAt: null, endedAt: null, failure: null, summary: null }),
  };
});

vi.mock('@/lib/rayfin-client', () => ({
  getRayfinClient: async () => ({ functions: api }),
}));

describe('management screen', () => {
  beforeEach(() => vi.clearAllMocks());

  it('shows non-admins the allow-list entry for their own ID', async () => {
    render(<Manage onExplore={vi.fn()} onClose={vi.fn()} />);
    expect(await screen.findByRole('heading', { name: 'You are not a lineage administrator' })).toBeVisible();
    expect(screen.getByText(/"user-1"/)).toBeVisible();
    expect(screen.queryByRole('tablist')).toBeNull();
    expect(api.listRuns.invoke).not.toHaveBeenCalled();
  });

  it('lets an admin scope a workspace and start a scan job', async () => {
    api.whoami.invoke.mockResolvedValueOnce({ userId: 'user-1', isAdmin: true, adminsConfigured: true });
    render(<Manage onExplore={vi.fn()} onClose={vi.fn()} />);
    const run = await screen.findByRole('button', { name: 'Run scan now' });
    expect(run).toBeDisabled();

    fireEvent.change(await screen.findByLabelText('Role of DBTTest'), { target: { value: 'scan' } });
    expect(await screen.findByLabelText('Role of sales_dbt_job')).toBeInTheDocument();
    expect(api.listItems.invoke).toHaveBeenCalledWith({ workspaceId: 'ws-1' });

    fireEvent.click(run);
    await waitFor(() => expect(api.startAction.invoke).toHaveBeenCalledTimes(1));
    const { request } = api.startAction.invoke.mock.calls[0][0];
    expect(request).toMatchObject({ action: 'scan', config: { workspaces: ['ws-1'], crossWorkspace: true } });
    expect(run).toBeDisabled();
    expect(run).toHaveTextContent('Running…');
    expect(screen.getByText(/Scan is running in Fabric/)).toBeInTheDocument();
  });
});
