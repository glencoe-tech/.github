declare function useState<T>(initial: T): [T, (next: T) => void];

export function Counter(props: { enabled: boolean }) {
  if (props.enabled) {
    const [count] = useState(0);
    return <p>{String(count)}</p>;
  }
  return <p>off</p>;
}
