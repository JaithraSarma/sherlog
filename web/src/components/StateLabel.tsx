import type { State } from "@/lib/types";

const LABEL: Record<State, string> = {
  ready: "queued",
  running: "running",
  done: "done",
  dead: "failed",
};

export function StateLabel({ state, title }: { state: State; title?: string }) {
  return (
    <span className={`state state-${state}`} {...(title === undefined ? {} : { title })}>
      {LABEL[state]}
    </span>
  );
}
