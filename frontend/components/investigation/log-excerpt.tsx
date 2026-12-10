import { ChevronIcon } from "@/components/primitives";
import { plural } from "@/lib/status";

const COLLAPSE_OVER_LINES = 30;
// Lines that state a failure are tinted red: that is evidence, not decoration.
const FAILURE_LINE_RE = /^(E\s|FAILED\b|ERROR\b)|##\[error\]|Error:|Traceback \(most recent call last\)/;

/** Mono readout window with a line-number gutter. Starts collapsed when longer than 30 lines. */
export function LogExcerpt({ lines }: { lines: string[] }) {
  if (lines.length === 0) {
    return <p className="text-sm text-ink-2">No error lines were found in this step&apos;s log.</p>;
  }
  const gutter = `${String(lines.length).length + 1}ch`;

  return (
    <details open={lines.length <= COLLAPSE_OVER_LINES} className="group rounded-sm border border-rule bg-sunken">
      <summary className="flex items-center gap-2 px-3 py-2 text-sm text-ink-2 select-none hover:text-ink [&::-webkit-details-marker]:hidden">
        <ChevronIcon />
        Log excerpt
        <span className="font-mono text-mono-sm text-ink-3 tabular-nums">{plural(lines.length, "line")}</span>
      </summary>
      <div className="max-h-[32rem] overflow-auto border-t border-rule py-2 font-mono text-mono-sm">
        {lines.map((line, index) => (
          <div key={index} className="flex px-3">
            <span
              aria-hidden="true"
              style={{ minWidth: gutter }}
              className="shrink-0 pr-3 text-right text-ink-3 tabular-nums select-none"
            >
              {index + 1}
            </span>
            <code
              className={`min-w-0 whitespace-pre-wrap [overflow-wrap:anywhere] ${FAILURE_LINE_RE.test(line) ? "text-fail" : "text-ink"}`}
            >
              {line || " "}
            </code>
          </div>
        ))}
      </div>
    </details>
  );
}
