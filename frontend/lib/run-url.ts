/** Client-side check of a GitHub Actions run URL. Mirrors the backend's parse_run_url; the backend stays the authority. */

const RUN_URL_RE =
  /^https?:\/\/(?:www\.)?github\.com\/[A-Za-z0-9][A-Za-z0-9-]*\/(?!\.{1,2}\/)[A-Za-z0-9._-]+\/actions\/runs\/\d+(?:\/job\/\d+|\/attempts\/\d+)?\/?(?:[?#].*)?$/i;

export const RUN_URL_EXAMPLE = "https://github.com/owner/repo/actions/runs/123456789";

export function runUrlProblem(value: string): string | null {
  const url = value.trim();
  if (!url) return "Paste the URL of a failed GitHub Actions run.";
  if (!RUN_URL_RE.test(url)) {
    return `That isn't a GitHub Actions run URL. It should look like ${RUN_URL_EXAMPLE}`;
  }
  return null;
}

export interface DemoRun {
  label: string;
  runId: string;
  url: string;
}

export const DEMO_RUNS: readonly DemoRun[] = [
  {
    label: "Regression + flaky",
    runId: "48623161495",
    url: "https://github.com/PranjalRathi1/ci-investigator-demo/actions/runs/48623161495",
  },
  {
    label: "Flaky test",
    runId: "48621408308",
    url: "https://github.com/PranjalRathi1/ci-investigator-demo/actions/runs/48621408308",
  },
  {
    label: "Environment failure",
    runId: "48623197921",
    url: "https://github.com/PranjalRathi1/ci-investigator-demo/actions/runs/48623197921",
  },
];
