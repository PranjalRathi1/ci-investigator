import Link from "next/link";

/** Thin top strip on inner pages: the product name links home. The home page has its own header. */
export function SiteHeader() {
  return (
    <header className="border-b border-rule bg-panel">
      <div className="mx-auto flex h-11 max-w-[80rem] items-center justify-between gap-4 px-4 sm:px-6">
        <Link href="/" className="inline-flex h-11 items-center font-semibold tracking-[-0.01em] text-ink hover:text-accent">
          CI Failure Investigator
        </Link>
        <Link href="/" className="inline-flex h-11 items-center text-sm text-ink-2 hover:text-accent">
          New investigation
        </Link>
      </div>
    </header>
  );
}
