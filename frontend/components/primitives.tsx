import { Fragment, type ReactNode, type SVGProps } from "react";

import type { Tone } from "@/lib/status";

// ---------------------------------------------------------------- icons (drawn, 16px, 1.5 stroke)

function Icon(props: SVGProps<SVGSVGElement>) {
  return (
    <svg
      width="16"
      height="16"
      viewBox="0 0 16 16"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.5"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      focusable="false"
      {...props}
    />
  );
}

export function ExternalIcon() {
  return (
    <Icon width="13" height="13">
      <path d="M9.5 3h3.5v3.5M13 3 7.5 8.5M11.5 9.5V13h-8.5V4.5h3.5" />
    </Icon>
  );
}

export function StopIcon() {
  return (
    <Icon width="12" height="12">
      <rect x="3.5" y="3.5" width="9" height="9" rx="1" fill="currentColor" stroke="none" />
    </Icon>
  );
}

export function RetryIcon() {
  return (
    <Icon width="14" height="14">
      <path d="M13 8a5 5 0 1 1-1.6-3.7M13 2.5v3h-3" />
    </Icon>
  );
}

/** A chevron without its own rotation (the caller turns it). */
export function ChevronGlyph() {
  return (
    <Icon width="12" height="12">
      <path d="m6 4 4 4-4 4" />
    </Icon>
  );
}

export function ChevronIcon() {
  return (
    <Icon width="12" height="12" className="transition-transform duration-150 group-open:rotate-90">
      <path d="m6 4 4 4-4 4" />
    </Icon>
  );
}

/** A passed rule check. */
export function CheckIcon() {
  return (
    <Icon width="14" height="14">
      <path d="m3.5 8.5 3 3 6-7" />
    </Icon>
  );
}

/** A rule check that did not pass. */
export function CrossIcon() {
  return (
    <Icon width="14" height="14">
      <path d="m4.5 4.5 7 7M11.5 4.5l-7 7" />
    </Icon>
  );
}

export function ArrowIcon() {
  return (
    <Icon width="14" height="14">
      <path d="M3 8h10M9 4l4 4-4 4" />
    </Icon>
  );
}

// ---------------------------------------------------------------- identifiers

const ID_BREAK_RE = /(\/|::|_)/;

/**
 * A test id or path that may wrap only after "/", "::" or "_", never mid-word.
 * <wbr> adds no characters, so copying the id still gives the exact text.
 */
export function BreakableId({ value }: { value: string }) {
  return (
    <>
      {value.split(ID_BREAK_RE).map((part, index) => (
        <Fragment key={index}>
          {part}
          {ID_BREAK_RE.test(part) ? <wbr /> : null}
        </Fragment>
      ))}
    </>
  );
}

// ---------------------------------------------------------------- status

const LAMP: Record<Tone, string> = {
  fail: "bg-fail",
  pass: "bg-pass",
  warn: "bg-warn-lamp",
  info: "bg-info-lamp",
  env: "bg-env-lamp",
};

const PILL: Record<Tone, string> = {
  fail: "border-fail-rule bg-fail-bg text-fail",
  pass: "border-pass-rule bg-pass-bg text-pass",
  warn: "border-warn-rule bg-warn-bg text-warn",
  info: "border-info-rule bg-info-bg text-info",
  env: "border-env-rule bg-env-bg text-env",
};

/** An 8px status lamp. Decorative: the text next to it always states the status. */
export function StatusLamp({ tone, live = false }: { tone: Tone; live?: boolean }) {
  return <span aria-hidden="true" className={`inline-block size-2 shrink-0 ${LAMP[tone]} ${live ? "lamp-live" : ""}`} />;
}

export function StatusPill({ tone, live = false, children }: { tone: Tone; live?: boolean; children: ReactNode }) {
  return (
    <span
      className={`inline-flex h-8 items-center gap-2 rounded-sm border px-2.5 text-sm font-medium whitespace-nowrap ${PILL[tone]}`}
    >
      <StatusLamp tone={tone} live={live} />
      {children}
    </span>
  );
}

/** Inline notice: a lamp, one sentence naming the problem, and the recovery. Never a modal. */
export function Notice({
  tone,
  live = false,
  role,
  children,
}: {
  tone: Tone;
  live?: boolean;
  role?: "status" | "alert";
  children: ReactNode;
}) {
  return (
    <div role={role} className={`flex items-start gap-2.5 rounded-sm border px-3 py-2 text-sm ${PILL[tone]}`}>
      <span className="mt-1.5 flex">
        <StatusLamp tone={tone} live={live} />
      </span>
      <div className="min-w-0 text-ink">{children}</div>
    </div>
  );
}

// ---------------------------------------------------------------- buttons and links

const BUTTON_BASE =
  "inline-flex items-center justify-center gap-2 rounded-sm border font-medium whitespace-nowrap transition-colors duration-150 ease-out disabled:cursor-not-allowed disabled:opacity-55";

export const buttonPrimary = `${BUTTON_BASE} h-11 px-5 text-md border-accent bg-accent text-on-accent hover:border-accent-hover hover:bg-accent-hover active:bg-accent-hover`;

export const buttonSecondary = `${BUTTON_BASE} h-8 px-3 text-sm border-rule-strong bg-transparent text-ink hover:bg-panel active:bg-sunken`;

export const textLink = "text-accent underline decoration-accent/40 hover:decoration-accent";

export function ExternalLink({ href, children, className = "" }: { href: string; children: ReactNode; className?: string }) {
  return (
    <a href={href} target="_blank" rel="noreferrer" className={`inline-flex items-center gap-1 ${textLink} ${className}`}>
      {children}
      <ExternalIcon />
      <span className="sr-only">(opens in a new tab)</span>
    </a>
  );
}
