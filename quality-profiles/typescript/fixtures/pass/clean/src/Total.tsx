import { splitMinor } from "./money";

export function Total(props: { totalMinor: number }) {
  const [first = 0] = splitMinor(props.totalMinor, 2);
  return <p>{String(first)}</p>;
}
