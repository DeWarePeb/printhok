/**
 * Adding an xTool laser (G1): the address, then the Pair step, which waits for
 * the button on the laser. Add stays disabled until the laser is paired, and
 * the token the pairing returned is what the printer is created with.
 */

import { describe, it, expect, beforeEach } from 'vitest';
import { screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { render } from '../utils';
import { PrintersPage } from '../../pages/PrintersPage';
import { http, HttpResponse } from 'msw';
import { server } from '../mocks/server';

describe('AddPrinterModal with an xTool laser', () => {
  let paired: Record<string, unknown>[];
  let created: Record<string, unknown> | null;

  beforeEach(() => {
    paired = [];
    created = null;
    server.use(
      http.get('/api/v1/printers/', () => HttpResponse.json([])),
      http.get('/api/v1/queue/', () => HttpResponse.json([])),
      http.get('/api/v1/discovery/info', () =>
        HttpResponse.json({ is_docker: false, ssdp_running: false, scan_running: false, subnets: [] }),
      ),
      http.post('/api/v1/printers/', async ({ request }) => {
        created = (await request.json()) as Record<string, unknown>;
        return HttpResponse.json({ id: 11, name: 'M2' });
      }),
    );
  });

  const openXtoolForm = async (user: ReturnType<typeof userEvent.setup>) => {
    render(<PrintersPage />);
    await user.click(await screen.findByText(/add printer/i));
    await user.click(await screen.findByRole('button', { name: 'xTool' }));
    await user.type(await screen.findByPlaceholderText('My Printer'), 'M2');
    await user.type(screen.getByPlaceholderText('192.168.1.42'), '192.168.2.42');
  };

  const submitButton = () =>
    screen.getAllByRole('button', { name: /add printer/i }).find((b) => b.getAttribute('type') === 'submit')!;

  it('says to disable Home Assistant and press the button, and adds only once paired', async () => {
    const user = userEvent.setup();
    server.use(
      http.post('/api/v1/printers/xtool/pair', async ({ request }) => {
        paired.push((await request.json()) as Record<string, unknown>);
        return HttpResponse.json({ success: true, message: 'Paired with the laser', token: 'tok-1' });
      }),
    );

    await openXtoolForm(user);
    expect(screen.getByText(/disable the xTool integration in Home Assistant/i)).toBeInTheDocument();
    expect(submitButton()).toBeDisabled();

    await user.click(screen.getByRole('button', { name: 'Pair' }));
    expect(await screen.findByText('Paired with the laser.')).toBeInTheDocument();
    expect(paired).toEqual([{ address: '192.168.2.42' }]);

    await waitFor(() => expect(submitButton()).not.toBeDisabled());
    await user.click(submitButton());
    await waitFor(() => expect(created).not.toBeNull());
    expect(created).toMatchObject({ provider: 'xtool', api_url: '192.168.2.42', auth_token: 'tok-1' });
  });

  it('shows why pairing failed and keeps Add disabled', async () => {
    const user = userEvent.setup();
    server.use(
      http.post('/api/v1/printers/xtool/pair', () =>
        HttpResponse.json({ success: false, message: 'Nobody pressed the button on the laser in time' }),
      ),
    );

    await openXtoolForm(user);
    await user.click(screen.getByRole('button', { name: 'Pair' }));

    expect(await screen.findByText('Pairing failed')).toBeInTheDocument();
    expect(screen.getByText('Nobody pressed the button on the laser in time')).toBeInTheDocument();
    expect(submitButton()).toBeDisabled();
    expect(created).toBeNull();
  });
});
