/**
 * The laser parts of a printer card: the camera still, the job's running
 * time and the laser's own hours.
 */
import { describe, it, expect, vi, afterEach } from 'vitest';
import { act, screen } from '@testing-library/react';
import { render } from '../utils';
import { LaserCameraThumb, LaserElapsed } from '../../components/LaserCard';
import { formatLaserHours } from '../../utils/laserHours';

class LoadingImage {
  static made: LoadingImage[] = [];
  onload: (() => void) | null = null;
  src = '';
  constructor() {
    LoadingImage.made.push(this);
  }
}

afterEach(() => {
  vi.unstubAllGlobals();
  vi.useRealTimers();
  LoadingImage.made = [];
});

describe('LaserCameraThumb', () => {
  it('shows the fallback until a still has loaded, then the still', () => {
    vi.stubGlobal('Image', LoadingImage);
    render(<LaserCameraThumb printerId={6} fallback={<span>cube</span>} />);

    expect(screen.getByText('cube')).toBeInTheDocument();
    expect(LoadingImage.made).toHaveLength(1);
    expect(LoadingImage.made[0].src).toMatch(/^\/api\/v1\/printers\/6\/camera\/snapshot\?t=\d+/);

    act(() => LoadingImage.made[0].onload?.());
    expect(screen.getByTestId('laser-camera-thumb')).toHaveAttribute('src', LoadingImage.made[0].src);
    expect(screen.queryByText('cube')).not.toBeInTheDocument();
  });

  it('keeps the fallback when the camera gives no picture', () => {
    vi.stubGlobal('Image', LoadingImage);
    render(<LaserCameraThumb printerId={6} fallback={<span>cube</span>} />);
    // No onload: the still never arrived (camera off, laser unreachable).
    expect(screen.getByText('cube')).toBeInTheDocument();
    expect(screen.queryByTestId('laser-camera-thumb')).not.toBeInTheDocument();
  });

  it('asks again on its interval and swaps only a loaded still in', () => {
    vi.useFakeTimers();
    vi.stubGlobal('Image', LoadingImage);
    render(<LaserCameraThumb printerId={6} intervalMs={1000} fallback={<span>cube</span>} />);
    act(() => LoadingImage.made[0].onload?.());
    const first = LoadingImage.made[0].src;

    act(() => {
      vi.advanceTimersByTime(1000);
    });
    expect(LoadingImage.made).toHaveLength(2);
    // The next still has not loaded yet: the first stays on screen.
    expect(screen.getByTestId('laser-camera-thumb')).toHaveAttribute('src', first);
  });
});

describe('LaserElapsed', () => {
  const now = Date.parse('2026-12-17T11:25:30Z');

  it('says how long the job has been running', () => {
    render(<LaserElapsed startedAt="2026-12-17T11:18:01+00:00" now={now} />);
    expect(screen.getByTestId('laser-elapsed')).toHaveTextContent('Running 7m');
  });

  it('shows hours for a long job', () => {
    render(<LaserElapsed startedAt="2026-12-17T09:00:00+00:00" now={now} />);
    expect(screen.getByTestId('laser-elapsed')).toHaveTextContent('Running 2h 25m');
  });

  it.each([null, undefined, 'not a date'])('shows nothing without a start (%s)', (startedAt) => {
    render(<LaserElapsed startedAt={startedAt} now={now} />);
    expect(screen.queryByTestId('laser-elapsed')).not.toBeInTheDocument();
  });
});

describe('formatLaserHours', () => {
  it.each([
    [0, '0.0h'],
    [9416, '2.6h'],
    [35_999, '10h'],
    [133_200, '37h'],
  ])('%i seconds read %s', (seconds, label) => {
    expect(formatLaserHours(seconds)).toBe(label);
  });
});
