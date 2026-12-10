import type { ReactNode } from "react";

/** A plain empty or error state. `problem` adds a red rule and announces it to screen readers. */
export function Notice({ title, children, problem = false }: { title: string; children: ReactNode; problem?: boolean }) {
  return (
    <div className={problem ? "notice notice-problem" : "notice"} {...(problem ? { role: "alert" } : {})}>
      <h2>{title}</h2>
      {children}
    </div>
  );
}
