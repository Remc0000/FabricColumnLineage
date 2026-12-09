import { render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import App from './App';

afterEach(() => vi.unstubAllGlobals());

describe('Lineage loading', () => {
  it('shows an actionable error instead of demo data when extraction is unavailable', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: false, status: 404 }));
    render(<App />);
    expect(await screen.findByRole('alert')).toHaveTextContent('Metadata snapshot unavailable (404)');
    expect(screen.queryByText('Follow the column.')).not.toBeInTheDocument();
  });

  it('rejects malformed snapshots explicitly', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: true, json: async () => ({}) }));
    render(<App />);
    expect(await screen.findByRole('alert')).toHaveTextContent('Invalid lineage snapshot');
  });
});
