export function parse(text: string): string {
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  const value: any = JSON.parse(text);
  return String(value);
}
