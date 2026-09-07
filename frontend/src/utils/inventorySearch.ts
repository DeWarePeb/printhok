import type { InventorySpool } from '../api/client';
import { resolveSpoolColorName } from './colors';

/**
 * The spool ID a "#<number>" query asks for, or null for any other query.
 *
 * A hash-prefixed number is an explicit spool ID lookup. Plain numeric
 * searches stay backwards-compatible ("3" can still match #3, #13, #30, ...),
 * while "#3" selects only the physical spool whose label says #3.
 */
export function exactSpoolIdQuery(query: string): number | null {
  const match = query.trim().match(/^#(\d+)$/);
  return match ? Number(match[1]) : null;
}

/**
 * Return true when spool matches the search query across all searchable text fields.
 * Case-insensitive. Empty or whitespace-only query always returns true.
 * A query with several words matches when every word appears in at least one
 * field, so "abs black" finds a black ABS spool (material + colour) and
 * "bambu petg" a Bambu Lab PETG spool (brand + material).
 */
export function spoolMatchesQuery(spool: InventorySpool, query: string): boolean {
  const q = query.trim().toLowerCase();
  if (!q) return true;

  const exactId = exactSpoolIdQuery(q);
  if (exactId !== null) return spool.id === exactId;

  // Every word must match some field, but not necessarily the same one, so
  // "pla red" finds a red PLA spool (fork B3). Both the stored colour name and
  // the displayed one are searched: they often differ (#3090).
  const terms = q.split(/\s+/).filter(Boolean);
  const haystack = [
    String(spool.id),
    spool.material,
    spool.brand,
    spool.color_name,
    resolveSpoolColorName(spool.color_name, spool.rgba, spool.color_name_is_synthesized),
    spool.subtype,
    spool.note,
    spool.slicer_filament_name,
    spool.storage_location,
    spool.material_number,
    ...(spool.suppliers ?? []).flatMap((link) => [link.supplier_name, link.supplier_article_number]),
  ]
    .filter((value): value is string => Boolean(value))
    .map((value) => value.toLowerCase());

  return terms.every((term) => haystack.some((value) => value.includes(term)));
}

/** Filter a spool list by a free-text search query. */
export function filterSpoolsByQuery(spools: InventorySpool[], query: string): InventorySpool[] {
  if (!query.trim()) return spools;
  return spools.filter((spool) => spoolMatchesQuery(spool, query));
}
