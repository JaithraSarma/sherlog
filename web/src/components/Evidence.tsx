"use client";

// Evidence threading: hovering or focusing a finding or an evidence ref highlights the tool step it cites;
// following the ref scrolls to that step, expands its response and keeps it highlighted. Plain React context,
// scoped to one investigation page.

import { createContext, use, useCallback, useEffect, useMemo, useState, type ReactNode } from "react";

import { stepAnchor } from "@/lib/format";

import { ChevronRight } from "./icons";

interface Thread {
  /** The step key highlighted right now: the hovered or focused source, else the last one followed. */
  highlighted: string | null;
  hover: (key: string | null) => void;
  follow: (key: string) => void;
  isOpen: (key: string) => boolean;
  toggle: (key: string) => void;
}

const ThreadContext = createContext<Thread | null>(null);

function useThread(): Thread {
  const thread = use(ThreadContext);
  if (thread === null) throw new Error("evidence components must be inside <EvidenceThread>");
  return thread;
}

export function EvidenceThread({ stepKeys, children }: { stepKeys: string[]; children: ReactNode }) {
  const [hovered, setHovered] = useState<string | null>(null);
  const [followed, setFollowed] = useState<string | null>(null);
  const [open, setOpen] = useState<ReadonlySet<string>>(() => new Set());

  const follow = useCallback((key: string) => {
    setFollowed(key);
    setOpen((prev) => (prev.has(key) ? prev : new Set(prev).add(key)));
  }, []);

  // A link to /i/<id>#step-<tool>-<n> (shared in Slack, or the back button) lands on that step expanded.
  useEffect(() => {
    function fromHash() {
      let hash: string;
      try {
        hash = decodeURIComponent(window.location.hash.slice(1));
      } catch {
        // A mangled fragment (a link cut short in Slack, "#step-%zz") just means no step to open.
        return;
      }
      const key = stepKeys.find((k) => stepAnchor(k) === hash);
      if (key !== undefined) follow(key);
    }
    fromHash();
    window.addEventListener("hashchange", fromHash);
    return () => window.removeEventListener("hashchange", fromHash);
  }, [stepKeys, follow]);

  const thread = useMemo<Thread>(
    () => ({
      highlighted: hovered ?? followed,
      hover: setHovered,
      follow,
      isOpen: (key) => open.has(key),
      toggle: (key) =>
        setOpen((prev) => {
          const next = new Set(prev);
          if (!next.delete(key)) next.add(key);
          return next;
        }),
    }),
    [hovered, followed, open, follow],
  );

  return <ThreadContext value={thread}>{children}</ThreadContext>;
}

/** A link to the tool step `stepKey`: highlights it on hover and focus, follows it on click. */
export function StepLink({ stepKey, children, className }: { stepKey: string; children: ReactNode; className?: string }) {
  const { hover, follow } = useThread();
  return (
    <a
      href={`#${stepAnchor(stepKey)}`}
      className={className}
      onMouseEnter={() => hover(stepKey)}
      onMouseLeave={() => hover(null)}
      onFocus={() => hover(stepKey)}
      onBlur={() => hover(null)}
      onClick={() => follow(stepKey)}
    >
      {children}
    </a>
  );
}

/** A list item whose whole area highlights the step it cites (a finding row). mouseover, not mouseenter:
 * leaving a StepLink inside it clears the highlight, and the row must take it straight back. */
export function CitingItem({
  stepKey,
  id,
  className,
  children,
}: {
  stepKey: string | null;
  id: string;
  className: string;
  children: ReactNode;
}) {
  const { hover } = useThread();
  return (
    <li
      id={id}
      className={className}
      onMouseOver={stepKey === null ? undefined : () => hover(stepKey)}
      onMouseLeave={stepKey === null ? undefined : () => hover(null)}
    >
      {children}
    </li>
  );
}

/** One tool step on the timeline; `response` renders only while expanded. */
export function StepEvent({
  stepKey,
  error,
  time,
  head,
  details,
  response,
}: {
  stepKey: string;
  error: boolean;
  time: ReactNode;
  head: ReactNode;
  details: ReactNode;
  response: ReactNode;
}) {
  const { highlighted, isOpen, toggle } = useThread();
  const anchor = stepAnchor(stepKey);
  const expanded = isOpen(stepKey);
  return (
    <li id={anchor} className={error ? "event event-step event-error" : "event event-step"} data-cited={highlighted === stepKey}>
      {time}
      <div className="event-body">
        {head}
        {details}
        <button
          type="button"
          className="expand"
          aria-expanded={expanded}
          aria-controls={`${anchor}-response`}
          onClick={() => toggle(stepKey)}
        >
          <ChevronRight />
          Response
        </button>
        <div id={`${anchor}-response`} hidden={!expanded}>
          {expanded ? response : null}
        </div>
      </div>
    </li>
  );
}
