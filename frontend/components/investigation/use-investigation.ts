"use client";

import { useCallback, useEffect, useState } from "react";

import { ApiError, eventsUrl, getInvestigation, type Investigation } from "@/lib/api";
import { TERMINAL_EVENT_TYPES, insertEvent, parseEnvelope, type InvestigationEvent } from "@/lib/events";

export type LoadState =
  | { kind: "loading" }
  | { kind: "ok"; investigation: Investigation }
  | { kind: "not_found" }
  | { kind: "unreachable" };

/** GET /investigations/{id} once on load, so a refresh shows the current status. */
export function useInvestigation(id: string) {
  const [state, setState] = useState<LoadState>({ kind: "loading" });
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    getInvestigation(id, controller.signal)
      .then((investigation) => setState({ kind: "ok", investigation }))
      .catch((error: unknown) => {
        if (controller.signal.aborted) return;
        // 422: the id is not even a UUID, so it cannot exist.
        const missing = error instanceof ApiError && (error.status === 404 || error.status === 422);
        setState({ kind: missing ? "not_found" : "unreachable" });
      });
    return () => controller.abort();
  }, [id, attempt]);

  const retry = useCallback(() => {
    setState({ kind: "loading" });
    setAttempt((n) => n + 1);
  }, []);

  return { state, retry };
}

export type Connection = "connecting" | "open" | "reconnecting" | "closed" | "failed";

/**
 * Live events over SSE. Events are deduplicated by seq (the SSE id). The server ends the stream once the
 * investigation has ended; if the last event received then is an ending one (report, error, stopped,
 * interrupted), the stream is closed for good — otherwise EventSource would reconnect forever. An ending
 * event is not acted on as it arrives: a replay can continue past "interrupted" with "resumed".
 * Waiting for approval or for CI keeps the stream open (the server sends pings).
 * While not ended, a dropped connection shows as "reconnecting" and EventSource resumes from
 * Last-Event-ID by itself.
 */
export function useEventStream(id: string, enabled: boolean) {
  const [events, setEvents] = useState<InvestigationEvent[]>([]);
  const [connection, setConnection] = useState<Connection>("connecting");
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    if (!enabled) return;
    const source = new EventSource(eventsUrl(id));
    let ended = false;

    source.onopen = () => setConnection("open");
    source.onmessage = (message: MessageEvent<string>) => {
      const event = parseEnvelope(message.data);
      if (!event) return;
      setEvents((current) => insertEvent(current, event));
      ended = TERMINAL_EVENT_TYPES.has(event.type);
      setConnection("open");
    };
    source.onerror = () => {
      if (ended) {
        source.close();
        setConnection("closed");
        return;
      }
      // CLOSED: the browser gave up (an HTTP error, not a dropped connection).
      setConnection(source.readyState === EventSource.CLOSED ? "failed" : "reconnecting");
    };

    return () => source.close();
  }, [id, enabled, attempt]);

  /** Open the stream again (after "Reconnect", or after Resume continued an ended investigation). */
  const reconnect = useCallback(() => {
    setConnection("connecting");
    setAttempt((n) => n + 1);
  }, []);

  return { events, connection, reconnect };
}
