/**
 * The printer card of an xTool laser (G1). The laser is watched, not driven:
 * its card keeps the status, the job and pause / resume / stop, and drops the
 * Bambu controls it cannot use. A Bambu card next to it keeps them, so the
 * test also proves the gate is the provider and not something on the page.
 * Offline, the card gives the client's reason: pairing required, or plain
 * offline.
 */
import { describe, it, expect, beforeEach } from 'vitest';
import { waitFor, within } from '@testing-library/react';
import { http, HttpResponse } from 'msw';
import { render } from '../utils';
import { PrintersPage } from '../../pages/PrintersPage';
import { server } from '../mocks/server';

const base = {
  enabled: true,
  is_active: true,
  nozzle_diameter: 0.4,
  nozzle_type: 'hardened_steel',
  location: 'Workshop',
  auto_archive: true,
  created_at: '2024-01-01T00:00:00Z',
  updated_at: '2024-01-01T00:00:00Z',
};

const bambu = {
  ...base,
  id: 1,
  name: 'X1 Carbon',
  ip_address: '192.168.1.100',
  serial_number: '00M09A350100001',
  access_code: '12345678',
  model: 'X1C',
  provider: 'bambu',
};

const laser = {
  ...base,
  id: 6,
  name: 'M2',
  ip_address: '192.168.2.42',
  serial_number: 'XTOOL-192-168-2-42',
  model: 'M2',
  provider: 'xtool',
  api_url: 'http://192.168.2.42',
};

const running = {
  connected: true,
  state: 'RUNNING',
  current_print: 'coaster',
  subtask_name: 'coaster',
  gcode_file: 'coaster',
  progress: 0,
  layer_num: 0,
  total_layers: 0,
  temperatures: {},
  remaining_time: 0,
  hms_errors: [],
  ams: [],
  vt_tray: [],
  speed_level: 2,
};

const offline = {
  connected: false,
  state: 'unknown',
  progress: 0,
  layer_num: 0,
  total_layers: 0,
  temperatures: {},
  remaining_time: 0,
  hms_errors: [],
  ams: [],
  vt_tray: [],
};

const card = async (id: number) => {
  await waitFor(() => expect(document.getElementById(`printer-card-${id}`)).not.toBeNull());
  return within(document.getElementById(`printer-card-${id}`)!);
};

describe('PrintersPage - an xTool laser card', () => {
  beforeEach(() => {
    server.use(http.get('/api/v1/queue/', () => HttpResponse.json([])));
  });

  it('keeps pause and stop and drops the controls a laser cannot use', async () => {
    server.use(
      http.get('/api/v1/printers/', () => HttpResponse.json([bambu, laser])),
      http.get('/api/v1/printers/:id/status', () => HttpResponse.json(running)),
    );

    render(<PrintersPage />);

    const m2 = await card(6);
    const x1 = await card(1);
    // Both cards have their status; the X1C card still has its controls.
    await waitFor(() => expect(x1.getByTestId('speed-control')).toBeEnabled());
    await waitFor(() => expect(m2.getByRole('button', { name: /pause/i })).toBeEnabled());

    expect(m2.getByRole('button', { name: /stop/i })).toBeEnabled();
    expect(m2.getByText('coaster')).toBeInTheDocument();

    expect(m2.queryByTestId('speed-control')).not.toBeInTheDocument();
    expect(m2.queryByTitle('Turn on chamber light')).not.toBeInTheDocument();
    expect(m2.queryByTitle('Browse printer files')).not.toBeInTheDocument();
    expect(m2.queryByTitle('Skip objects')).not.toBeInTheDocument();
    expect(m2.queryByRole('button', { name: /^print$/i })).not.toBeInTheDocument();

    expect(x1.getByTitle('Turn on chamber light')).toBeInTheDocument();
    expect(x1.getByTitle('Browse printer files')).toBeInTheDocument();
    expect(x1.getByTitle('Skip objects')).toBeInTheDocument();
    expect(x1.getByRole('button', { name: /^print$/i })).toBeInTheDocument();
  });

  it('reads like a laser: lasering, running time, its own hours, no plate', async () => {
    const started = new Date(Date.now() - 7 * 60_000 - 5_000).toISOString();
    server.use(
      http.get('/api/v1/printers/', () => HttpResponse.json([bambu, laser])),
      http.get('/api/v1/printers/:id/status', ({ params }) =>
        HttpResponse.json(
          params.id === '6'
            ? { ...running, laser_job_started_at: started, laser_work_seconds: 9416 }
            : { ...running, progress: 42 },
        ),
      ),
    );

    render(<PrintersPage />);

    const m2 = await card(6);
    const x1 = await card(1);
    expect(await m2.findByText('Lasering')).toBeInTheDocument();
    expect(m2.getByTestId('laser-elapsed')).toHaveTextContent('Running 7m');
    expect(m2.getByTestId('laser-work-hours')).toHaveTextContent('2.6h');
    expect(m2.queryByText('0%')).not.toBeInTheDocument();
    expect(m2.queryByText('Plate in Use')).not.toBeInTheDocument();

    // The 3D printer next to it keeps its own words and its progress.
    expect(await x1.findByText('42%')).toBeInTheDocument();
    expect(x1.getByText('Printing')).toBeInTheDocument();
    expect(x1.queryByTestId('laser-elapsed')).not.toBeInTheDocument();
  });

  it('says pairing is required when the laser refused its token', async () => {
    server.use(
      http.get('/api/v1/printers/', () => HttpResponse.json([laser])),
      http.get('/api/v1/printers/:id/status', () => HttpResponse.json({ ...offline, pairing_required: true })),
    );

    render(<PrintersPage />);

    const m2 = await card(6);
    expect(await m2.findByTestId('xtool-offline-reason')).toHaveTextContent(
      'Pairing required: pair the laser again from the printer settings.',
    );
    expect(m2.queryByText(/switched off or cannot be reached/)).not.toBeInTheDocument();
  });

  it('gives the plain offline hint when pairing is not the reason', async () => {
    server.use(
      http.get('/api/v1/printers/', () => HttpResponse.json([laser])),
      http.get('/api/v1/printers/:id/status', () => HttpResponse.json({ ...offline, pairing_required: false })),
    );

    render(<PrintersPage />);

    const m2 = await card(6);
    expect(await m2.findByTestId('xtool-offline-reason')).toHaveTextContent(
      'Offline. The laser is switched off or cannot be reached on the network.',
    );
    expect(m2.queryByText(/Pairing required/)).not.toBeInTheDocument();
  });
});
