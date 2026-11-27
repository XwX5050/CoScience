export interface Dimension {
  key: string;
  label: string;
}

/** Dimension filter used by the matrix view; empty filter means "all". */
export function filterDimensions(dimensions: Dimension[], selected: string[]): Dimension[] {
  if (!selected.length) return dimensions;
  return dimensions.filter((dimension) => selected.includes(dimension.key));
}
