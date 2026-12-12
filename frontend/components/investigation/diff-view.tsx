import { CheckIcon, CrossIcon } from "@/components/primitives";
import { checkLabel, parseUnifiedDiff, type ValidationCheck } from "@/lib/events";

const ROW_TONE = {
  add: "bg-pass-bg",
  del: "bg-fail-bg",
  ctx: "",
} as const;

const SIGN = { add: "+", del: "-", ctx: " " } as const;

/**
 * A unified diff as a readout window: sunken, mono, an unselectable gutter with the old and new line
 * numbers, added lines on the pass tint and removed lines on the fail tint (the sign column says it too,
 * so colour is never the only signal). Long lines scroll sideways instead of wrapping.
 */
export function DiffView({ diff, label = "Proposed patch" }: { diff: string; label?: string }) {
  const lines = parseUnifiedDiff(diff);
  return (
    <div role="region" aria-label={label} className="overflow-x-auto rounded-sm border border-rule bg-sunken">
      <table className="w-full border-collapse font-mono text-mono-sm">
        <tbody>
          {lines.map((line, index) => {
            if (line.kind === "file") {
              return (
                <tr key={index} className="border-b border-rule">
                  <td colSpan={4} className="px-3 py-1.5 font-medium whitespace-pre text-ink">
                    {line.text}
                  </td>
                </tr>
              );
            }
            if (line.kind === "hunk") {
              return (
                <tr key={index}>
                  <td colSpan={4} className="px-3 py-0.5 whitespace-pre text-ink-3 select-none">
                    {line.text}
                  </td>
                </tr>
              );
            }
            return (
              <tr key={index} className={ROW_TONE[line.kind]}>
                <td className="w-8 pr-1 pl-2 text-right text-ink-3 tabular-nums select-none">{line.oldNo ?? ""}</td>
                <td className="w-8 pr-2 text-right text-ink-3 tabular-nums select-none">{line.newNo ?? ""}</td>
                <td
                  aria-hidden="true"
                  className={`w-4 select-none ${line.kind === "add" ? "text-pass" : line.kind === "del" ? "text-fail" : "text-ink-3"}`}
                >
                  {SIGN[line.kind]}
                </td>
                <td className="pr-3 whitespace-pre text-ink">
                  <span className="sr-only">{line.kind === "add" ? "added: " : line.kind === "del" ? "removed: " : ""}</span>
                  {line.text}
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

/** The fix rules the backend checked on the computed diff. A failed check rejects the patch, so it is red. */
export function ValidationChecks({ checks }: { checks: ValidationCheck[] }) {
  if (checks.length === 0) return null;
  return (
    <ul aria-label="Fix rule checks" className="flex flex-col gap-1 text-sm">
      {checks.map((check) => (
        <li key={check.check} className="flex items-start gap-2">
          <span className={`mt-0.5 flex shrink-0 ${check.passed ? "text-pass" : "text-fail"}`}>
            {check.passed ? <CheckIcon /> : <CrossIcon />}
          </span>
          <span className="min-w-0 [overflow-wrap:anywhere]">
            <span className="sr-only">{check.passed ? "Passed: " : "Failed: "}</span>
            {checkLabel(check.check)}
            {check.detail ? <span className="text-ink-2"> — {check.detail}</span> : null}
          </span>
        </li>
      ))}
    </ul>
  );
}
