/**
 * The parts of a printer card that differ for an xTool laser.
 *
 * A laser reports no progress while a job runs, has no print bed to clear and
 * counts its own working hours. Its card shows a still from its overview
 * camera instead of a slicer cover, how long the job has been running instead
 * of a progress bar stuck at 0 %, and the laser's own hours.
 */
import { useEffect, useState, type ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { withStreamToken } from '../api/client';
import { formatDuration } from '../utils/date';

/** How often the card asks the laser for a new still while a job runs. */
export const LASER_THUMB_INTERVAL_MS = 60_000;

/** A camera still of the laser bed, refreshed while shown.
 *
 * Each still is loaded off-screen first and swapped in only once it has
 * loaded, so a refresh never blanks the picture, and a laser whose camera is
 * off or unreachable keeps showing `fallback`.
 */
export function LaserCameraThumb({
  printerId,
  fallback,
  className = 'w-24 h-24',
  intervalMs = LASER_THUMB_INTERVAL_MS,
}: {
  printerId: number;
  fallback: ReactNode;
  className?: string;
  intervalMs?: number;
}) {
  const { t } = useTranslation();
  const [src, setSrc] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    const load = () => {
      const url = withStreamToken(`/api/v1/printers/${printerId}/camera/snapshot?t=${Date.now()}`);
      const img = new Image();
      img.onload = () => {
        if (!cancelled) setSrc(url);
      };
      img.src = url;
    };
    load();
    const timer = window.setInterval(load, intervalMs);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, [printerId, intervalMs]);

  if (!src) return <>{fallback}</>;
  return (
    <img
      src={src}
      alt={t('printers.laserCard.camera')}
      data-testid="laser-camera-thumb"
      className={`${className} flex-shrink-0 rounded-lg bg-bambu-dark-tertiary object-cover`}
    />
  );
}

/** "Running 7m" for a laser job, from when it started; nothing without a start. */
export function LaserElapsed({ startedAt, now }: { startedAt: string | null | undefined; now?: number }) {
  const { t } = useTranslation();
  const [tick, setTick] = useState(() => Date.now());

  useEffect(() => {
    if (now !== undefined || !startedAt) return;
    const timer = window.setInterval(() => setTick(Date.now()), 30_000);
    return () => window.clearInterval(timer);
  }, [now, startedAt]);

  const started = startedAt ? Date.parse(startedAt) : NaN;
  if (Number.isNaN(started)) return null;
  const seconds = Math.max(0, Math.floor(((now ?? tick) - started) / 1000));
  return (
    <span data-testid="laser-elapsed">
      {t('printers.laserCard.running', { time: formatDuration(seconds) })}
    </span>
  );
}
