declare const test: { skip: (name: string, run: () => void) => void };

test.skip("adds", () => {
  if (1 + 1 !== 2) {
    throw new Error("arithmetic");
  }
});
