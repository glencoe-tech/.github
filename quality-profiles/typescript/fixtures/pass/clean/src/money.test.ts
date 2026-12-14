import { splitMinor } from "./money";

const shares = splitMinor(100, 3);
if (shares[0] !== 34) {
  throw new Error("unexpected share");
}
