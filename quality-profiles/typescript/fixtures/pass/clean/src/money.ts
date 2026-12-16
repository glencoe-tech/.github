export function splitMinor(totalMinor: number, parts: number): number[] {
  if (!Number.isInteger(parts) || parts <= 0) {
    throw new RangeError("parts must be a positive integer");
  }
  const share = Math.floor(totalMinor / parts);
  const remainder = totalMinor - share * parts;
  return Array.from({ length: parts }, (_, index) => (index < remainder ? share + 1 : share));
}

export async function loadTotal(read: () => Promise<number>): Promise<number> {
  const total = await read();
  return Math.max(total, 0);
}
