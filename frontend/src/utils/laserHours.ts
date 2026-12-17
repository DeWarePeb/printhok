/** The laser's own working time: "2.6h" below ten hours, "37h" from there. */
export function formatLaserHours(seconds: number): string {
  const tenths = Math.round(seconds / 360) / 10;
  return tenths < 10 ? `${tenths.toFixed(1)}h` : `${Math.round(seconds / 3600)}h`;
}
