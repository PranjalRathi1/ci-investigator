import { InvestigateForm } from "@/components/investigate-form";

const STEPS = [
  {
    title: "Investigate",
    text: "Reads the run, finds the failed step and pulls the log lines that explain it.",
  },
  {
    title: "Diagnose",
    text: "Classifies each failing test (regression, flaky or environment) and shows the evidence behind it.",
  },
  {
    title: "Ask approval",
    text: "Proposes a re-run or a draft fix PR and waits for you. Actions run only on the demo repo.",
  },
  {
    title: "Verify with real CI",
    text: "The repository's own pipeline runs again, so the result is CI's verdict, not the agent's.",
  },
] as const;

export default function HomePage() {
  return (
    <main className="mx-auto w-full max-w-[64rem] px-4 pt-10 pb-16 sm:px-6 sm:pt-14">
      <header className="max-w-[60ch]">
        <h1 className="text-xl font-semibold tracking-[-0.015em]">CI Failure Investigator</h1>
        <p className="mt-2 text-md text-pretty text-ink-2">
          Paste a failed GitHub Actions run. The agent finds what broke, why, and what to do — and asks before acting.
        </p>
      </header>

      <InvestigateForm />

      <section aria-labelledby="how-heading" className="mt-14">
        <h2 id="how-heading" className="text-lg font-semibold">
          How it works
        </h2>
        {/* 1px gaps over the rule colour draw the hairlines between cells at any column count. */}
        <ol className="mt-4 grid gap-px border border-rule bg-rule sm:grid-cols-2 lg:grid-cols-4">
          {STEPS.map((step, index) => (
            <li key={step.title} className="bg-panel p-4">
              <p className="flex items-baseline gap-2 font-semibold">
                <span className="font-mono text-sm text-ink-3 tabular-nums">{index + 1}</span>
                {step.title}
              </p>
              <p className="mt-1.5 text-sm text-ink-2">{step.text}</p>
            </li>
          ))}
        </ol>
      </section>
    </main>
  );
}
