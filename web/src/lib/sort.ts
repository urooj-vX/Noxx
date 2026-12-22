/**
 * Ordinal (UTF-16 code unit) string order: the same order as Array.prototype.sort() without a comparator, made
 * explicit. File names, run ids and hashed records are sorted this way on purpose; a locale-aware comparison
 * would make their order, and anything derived from it, depend on the machine's locale.
 */
export const byCodeUnit = (a: string, b: string): number => (a < b ? -1 : a > b ? 1 : 0);
