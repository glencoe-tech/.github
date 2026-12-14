async function record(event: string): Promise<void> {
  await Promise.resolve(event);
}

export function run(): void {
  record("started");
}
