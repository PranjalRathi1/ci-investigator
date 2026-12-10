"use client";

import { useEffect, useState } from "react";

import { getHealth } from "@/lib/api";

export type Health = "checking" | "slow" | "online";

const SLOW_AFTER_MS = 3000;
const RETRY_EVERY_MS = 3000;

/** Calls GET /health on mount until it answers. "slow" means no answer after 3 s (the free host is waking). */
export function useBackendHealth(): Health {
  const [health, setHealth] = useState<Health>("checking");

  useEffect(() => {
    const controller = new AbortController();
    let retryTimer: ReturnType<typeof setTimeout> | undefined;
    const slowTimer = setTimeout(() => setHealth((h) => (h === "online" ? h : "slow")), SLOW_AFTER_MS);

    const check = async () => {
      try {
        await getHealth(controller.signal);
        clearTimeout(slowTimer);
        setHealth("online");
      } catch {
        if (controller.signal.aborted) return;
        retryTimer = setTimeout(check, RETRY_EVERY_MS);
      }
    };
    void check();

    return () => {
      controller.abort();
      clearTimeout(slowTimer);
      clearTimeout(retryTimer);
    };
  }, []);

  return health;
}
