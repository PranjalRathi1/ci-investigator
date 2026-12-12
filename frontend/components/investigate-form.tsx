"use client";

import { useRouter } from "next/navigation";
import { useId, useRef, useState, useTransition, type FormEvent } from "react";

import { Notice, StatusLamp, buttonPrimary } from "@/components/primitives";
import { useBackendHealth } from "@/components/use-backend-health";
import { ApiError, createInvestigation } from "@/lib/api";
import { DEMO_RUNS, runUrlProblem } from "@/lib/run-url";

export function InvestigateForm() {
  const router = useRouter();
  const health = useBackendHealth();
  const inputRef = useRef<HTMLInputElement>(null);
  const [url, setUrl] = useState("");
  const [problem, setProblem] = useState<string | null>(null);
  // 429: a rate limit, the daily AI budget or "busy". Not a mistake in the URL, so not shown in red.
  const [limited, setLimited] = useState<string | null>(null);
  const [isPending, startTransition] = useTransition();
  const inputId = useId();
  const problemId = useId();

  const submit = (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const localProblem = runUrlProblem(url);
    setProblem(localProblem);
    setLimited(null);
    if (localProblem) {
      inputRef.current?.focus();
      return;
    }
    startTransition(async () => {
      try {
        const created = await createInvestigation(url.trim());
        router.push(`/investigations/${created.id}`);
      } catch (error) {
        if (error instanceof ApiError && error.status === 429) {
          setLimited(error.message);
          return;
        }
        setProblem(error instanceof ApiError ? error.message : "Something went wrong. Try again.");
        inputRef.current?.focus();
      }
    });
  };

  const fillDemo = (demoUrl: string) => {
    setUrl(demoUrl);
    setProblem(null);
    inputRef.current?.focus();
  };

  return (
    <>
      <form onSubmit={submit} noValidate className="mt-8">
        <label htmlFor={inputId} className="legend">
          Failed run URL
        </label>
        <div className="mt-2 flex flex-col gap-2 sm:flex-row">
          <input
            ref={inputRef}
            id={inputId}
            type="url"
            inputMode="url"
            autoComplete="off"
            spellCheck={false}
            placeholder="https://github.com/owner/repo/actions/runs/123456789"
            value={url}
            onChange={(e) => {
              setUrl(e.target.value);
              if (problem) setProblem(null);
            }}
            aria-invalid={problem ? true : undefined}
            aria-describedby={problem ? problemId : undefined}
            className="h-11 w-full min-w-0 rounded-sm border border-rule-strong bg-sunken px-3 font-mono text-md text-ink sm:flex-1 placeholder:text-ink-3 hover:border-ink-3 aria-invalid:border-fail"
          />
          <button type="submit" className={buttonPrimary} disabled={isPending}>
            {isPending ? "Starting…" : "Investigate"}
          </button>
        </div>

        <div className="mt-3 min-h-9" aria-live="polite">
          {limited ? (
            <Notice tone="warn" role="alert">
              {limited}
            </Notice>
          ) : problem ? (
            <p id={problemId} role="alert" className="flex items-start gap-2 text-sm text-fail">
              <span className="mt-1.5 flex">
                <StatusLamp tone="fail" />
              </span>
              {problem}
            </p>
          ) : health === "slow" ? (
            <Notice tone="info" live role="status">
              Waking up the server (free hosting sleeps when idle) — this can take up to a minute…
            </Notice>
          ) : health === "online" ? (
            <p className="flex items-center gap-2 text-sm text-ink-2">
              <StatusLamp tone="info" />
              Server online
            </p>
          ) : (
            <p className="flex items-center gap-2 text-sm text-ink-2">
              <StatusLamp tone="info" live />
              Checking the server…
            </p>
          )}
        </div>
      </form>

      <section aria-labelledby="demo-heading" className="mt-6">
        <h2 id="demo-heading" className="legend">
          Try a demo
        </h2>
        <ul className="mt-2 grid gap-2 sm:grid-cols-3">
          {DEMO_RUNS.map((demo) => (
            <li key={demo.runId}>
              <button
                type="button"
                onClick={() => fillDemo(demo.url)}
                data-selected={url.trim() === demo.url ? "" : undefined}
                className="flex w-full flex-col items-start gap-0.5 rounded-sm border border-rule bg-bg px-3 py-2.5 text-left transition-colors duration-150 hover:border-rule-strong hover:bg-panel data-selected:border-accent data-selected:bg-panel"
              >
                <span className="font-medium">{demo.label}</span>
                <span className="font-mono text-mono-sm text-ink-3 tabular-nums">run {demo.runId}</span>
              </button>
            </li>
          ))}
        </ul>
      </section>
    </>
  );
}
