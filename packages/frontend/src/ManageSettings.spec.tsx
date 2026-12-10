import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import { Manage } from './Manage';

const ADMIN = '61aff3c4-b492-4001-9ef2-293f87cc77b0';
const OTHER = '11111111-2222-3333-4444-555555555555';
const SETTINGS = {
  enabled: false, time: '02:00', timeZone: 'UTC', scans: [], alerts: false,
  maintenance: { weekday: -1, keepRuns: 5, olderThanDays: 30, cleanup: true, optimize: true },
};

const api = vi.hoisted(() => {
  const fn = (value: unknown) => ({ invoke: vi.fn().mockResolvedValue(value) });
  return {
    whoami: fn({ userId: '61aff3c4-b492-4001-9ef2-293f87cc77b0', isAdmin: true, adminsConfigured: true }),
    listWorkspaces: fn([]),
    getProfiles: fn([{ name: 'CentralLake', config: {} }]),
    listRuns: fn([]),
    getSchedule: fn(null),
    saveSchedule: fn(null),
    listAdmins: fn([]),
    saveAdmins: fn([]),
  };
});

vi.mock('@/lib/rayfin-client', () => ({
  getRayfinClient: async () => ({ functions: api }),
}));

describe('schedule and admins tabs', () => {
  beforeEach(() => vi.clearAllMocks());

  it('saves a daily schedule with the chosen profile, maintenance day and alerts', async () => {
    api.getSchedule.invoke.mockResolvedValueOnce({ settings: SETTINGS, fabricScheduleId: null, fabricEnabled: false });
    api.saveSchedule.invoke.mockImplementationOnce(async ({ settings }) => ({ settings, fabricScheduleId: 's-1', fabricEnabled: true }));
    render(<Manage onExplore={vi.fn()} onClose={vi.fn()} />);
    fireEvent.click(await screen.findByRole('tab', { name: 'Schedule' }));

    fireEvent.click(await screen.findByLabelText('Run every day'));
    fireEvent.click(await screen.findByLabelText('CentralLake'));
    fireEvent.change(screen.getByLabelText('Day'), { target: { value: '0' } });
    fireEvent.click(screen.getByLabelText('Send alerts'));
    fireEvent.click(screen.getByRole('button', { name: 'Save schedule' }));

    await waitFor(() => expect(api.saveSchedule.invoke).toHaveBeenCalledTimes(1));
    expect(api.saveSchedule.invoke.mock.calls[0][0].settings).toMatchObject({
      enabled: true, scans: ['CentralLake'], alerts: true, maintenance: { weekday: 0 },
    });
    expect(await screen.findByText('Scheduled daily at 02:00 (UTC).')).toBeVisible();
  });

  it('edits admin emails and keeps the signed-in admin from removing themselves', async () => {
    api.listAdmins.invoke.mockResolvedValueOnce([
      { id: ADMIN, name: 'Me', email: '' },
      { id: OTHER, name: 'Other', email: 'other@x.com' },
    ]);
    api.saveAdmins.invoke.mockImplementation(async ({ people }) => people);
    vi.spyOn(window, 'confirm').mockReturnValue(true);
    render(<Manage onExplore={vi.fn()} onClose={vi.fn()} />);
    fireEvent.click(await screen.findByRole('tab', { name: 'Admins' }));

    expect(await screen.findByText(`${ADMIN} (you)`)).toBeVisible();
    expect(screen.getAllByRole('button', { name: 'Remove' })).toHaveLength(1);

    fireEvent.change(screen.getAllByLabelText('Email')[0], { target: { value: 'me@x.com' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save changes' }));
    await waitFor(() => expect(api.saveAdmins.invoke).toHaveBeenCalledTimes(1));
    expect(api.saveAdmins.invoke.mock.calls[0][0].people[0]).toEqual({ id: ADMIN, name: 'Me', email: 'me@x.com' });

    fireEvent.click(screen.getByRole('button', { name: 'Remove' }));
    await waitFor(() => expect(api.saveAdmins.invoke).toHaveBeenCalledTimes(2));
    expect(api.saveAdmins.invoke.mock.calls[1][0].people.map((p: { id: string }) => p.id)).toEqual([ADMIN]);
  });
});
