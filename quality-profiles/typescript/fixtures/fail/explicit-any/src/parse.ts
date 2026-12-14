export function parse(text: string): string {
  const value: any = JSON.parse(text);
  return String(value);
}
