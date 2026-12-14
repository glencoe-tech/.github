declare const test: { only: (name: string, run: () => void) => void };

test.only("adds", () => {
  if (1 + 1 !== 2) {
    throw new Error("arithmetic");
  }
});
