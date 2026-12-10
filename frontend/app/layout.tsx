import type { Metadata } from "next";
import { Archivo, JetBrains_Mono } from "next/font/google";
import "./globals.css";

// UI text: Archivo, with its width axis for semi-condensed panel legends.
const archivo = Archivo({
  variable: "--font-archivo",
  subsets: ["latin"],
  axes: ["wdth"],
  display: "swap",
});

// Logs, test ids, SHAs, URLs: JetBrains Mono.
const jetbrainsMono = JetBrains_Mono({
  variable: "--font-jetbrains-mono",
  subsets: ["latin"],
  display: "swap",
});

export const metadata: Metadata = {
  title: "CI Failure Investigator",
  description:
    "Paste a failed GitHub Actions run. The agent finds what broke, why, and what to do, and asks before acting.",
};

// Design direction contract (impeccable, seed 4a70deb3). Emitted as an HTML comment so it survives the build.
const DIRECTION_CONTRACT = `<!--
THESIS: A bench instrument for a red CI run: a ruled front panel of legends and readouts, refusing the gradient-hero "AI app" and the glowing dark dashboard.
OWN-WORLD: Cool neutral panels (bg / panel / sunken), 1px rules, 3px corners, no shadows. Archivo with semi-condensed engraved legends; JetBrains Mono only for logs, ids, SHAs. One cobalt key for action and focus. Status lamps mean state only: red fail, green pass, amber attention, grey info.
STORY: The engineer pastes a run, watches each step land in a numbered timeline, reads the failing tests and failed step in Findings within two seconds, and checks the evidence lines themselves.
FIRST VIEWPORT: Home: name and one-line purpose top-left, a full-width run-URL field with the cobalt Investigate key directly under it, demo runs beneath, a four-step ruled strip below. Investigation: run header with status pill and Stop at the top; timeline left, sticky Findings right.
FORM: Bench test-instrument front panel fused into the pinned CI console; candidate 3 of 7; seed 4a70deb3.
FINISH: unreviewed and undocumented is unfinished; this build ends with the finish review, the verdict, DESIGN.md, and every shipping raster carrying its provenance
-->`;

export default function RootLayout({ children }: LayoutProps<"/">) {
  return (
    <html lang="en" className={`${archivo.variable} ${jetbrainsMono.variable}`}>
      <body className="flex min-h-dvh flex-col bg-bg text-ink">
        <template dangerouslySetInnerHTML={{ __html: DIRECTION_CONTRACT }} />
        {children}
      </body>
    </html>
  );
}
