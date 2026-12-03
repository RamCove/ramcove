"use client";

import { Pill } from "@/components/ui";
import clsx from "clsx";
import Link from "next/link";
import {
  useEffect,
  useState,
  useSyncExternalStore,
  type CSSProperties,
} from "react";

/** The worker's last report for a running stage: numbers only, the words come from the API. */
export type Progress = {
  step: string;
  done?: number;
  total?: number;
  reading?: number;
  run?: number;
  rate_milli_rps?: number;
  over_champion_ppm?: number;
  minutes?: number;
};

/** One step of a running job's plan, as the API describes it. */
export type PlanStep = {
  key: string;
  name: string;
  what: string;
  conditional: boolean;
  state: "done" | "current" | "next";
};

/** Where a running job is, built by the API from the worker's last report (display only). */
export type Timeline = {
  started_at: string;
  step: number;
  steps: number;
  plan: PlanStep[];
  step_started_at: string | null;
  now: string;
  activity: {
    seconds?: number;
    started_at?: string;
    done?: number;
    total?: number;
  };
  last_report_at: string | null;
  remaining_s: number;
  finish_at: string;
  if_winner_s: number | null;
};

/** A running submission, or a calibration (the champion measured on one worker), which has no submission. */
export type RunningItem = {
  submission_id: string | null;
  kind?: "calibration";
  champion_version?: number | null;
  worker?: string | null;
  hotkey: string | null;
  // older snapshots predate the UID
  uid?: number | null;
  lineage: string;
  method: string | null;
  trusted_fixture: string | null;
  state: string;
  current_stage: {
    stage: string;
    status: string;
    worker?: string | null;
    progress: Progress | null;
    progress_label: string | null;
    progress_at: string | null;
    // older snapshots predate the timeline
    timeline?: Timeline | null;
  } | null;
};

const KIND: Record<string, { label: string; blurb: string }> = {
  calibration: {
    label: "Calibration",
    blurb:
      "Runs once, when a profile is set up: measures the tuned baseline's score and the numbers later evaluations compare against. A new champion keeps the score it won with and is never measured again. The queue starts when it finishes.",
  },
  screen: {
    label: "Screening",
    blurb:
      "Quick checks before the full evaluation: build, start, smoke questions and a short load.",
  },
  full: {
    label: "Evaluation",
    blurb:
      "A capacity reading against the champion's score; question quality and the winner checks follow only if it wins.",
  },
  reproduce: {
    label: "Reproduction",
    blurb:
      "A second evaluation group repeats the winning reading on its own worker.",
  },
};

// ---------------------------------------------------------------------------------------------- time

const noop = () => () => {};

/** True in the browser after hydration, false on the server: times switch to the viewer's own zone then. */
function useLocal() {
  return useSyncExternalStore(
    noop,
    () => true,
    () => false,
  );
}

/** "Now" in server time, ticking every second. Each page refresh brings the server's clock, so a viewer
 *  whose own clock is off still sees the right elapsed time and time left. */
function useServerNow(generatedAt: string | undefined) {
  // a response without the server's time (an old snapshot) falls back to the viewer's clock
  const server = generatedAt ? Date.parse(generatedAt) : NaN;
  const [now, setNow] = useState(() =>
    Number.isNaN(server) ? Date.now() : server,
  );
  useEffect(() => {
    const skew = Number.isNaN(server) ? 0 : server - Date.now();
    const tick = () => setNow(Date.now() + skew);
    tick();
    const id = setInterval(tick, 1000);
    return () => clearInterval(id);
  }, [server]);
  return now;
}

const pad = (n: number) => String(n).padStart(2, "0");

/** "2 h 04 min", "14 min", "under a minute". */
function span(seconds: number) {
  const s = Math.max(0, Math.floor(seconds));
  if (s < 60) return "under a minute";
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  return h ? `${h} h ${pad(m)} min` : `${m} min`;
}

/** A rounded estimate: "about 4 h 05 min", "about 35 min", "a few minutes"; with ``mark``, "≈ 4 h 05 min"
 *  for a tile, where the word would crowd a phone screen. */
function about(seconds: number, mark = false) {
  const s = Math.max(0, seconds);
  if (s < 180) return "a few minutes";
  const word = mark ? "≈" : "about";
  if (s < 900) return `${word} ${Math.round(s / 60)} min`;
  const total = Math.round(s / 300) * 5; // minutes, to the nearest 5
  const h = Math.floor(total / 60);
  const m = total % 60;
  return h ? `${word} ${h} h ${pad(m)} min` : `${word} ${m} min`;
}

/** "11:42" (minutes:seconds) for a run's own clock. */
function mmss(seconds: number) {
  const s = Math.max(0, Math.floor(seconds));
  return `${Math.floor(s / 60)}:${pad(s % 60)}`;
}

function clock(ms: number, local: boolean) {
  const d = new Date(ms);
  if (!local) return `${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())}`;
  return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
}

function zone(ms: number, local: boolean) {
  if (!local) return "UTC";
  const part = new Intl.DateTimeFormat(undefined, { timeZoneName: "short" })
    .formatToParts(new Date(ms))
    .find((p) => p.type === "timeZoneName");
  return part?.value ?? "your time";
}

function dayWord(ms: number, nowMs: number, local: boolean) {
  const key = (t: number) => {
    const d = new Date(t);
    return local
      ? `${d.getFullYear()}-${d.getMonth()}-${d.getDate()}`
      : `${d.getUTCFullYear()}-${d.getUTCMonth()}-${d.getUTCDate()}`;
  };
  if (key(ms) === key(nowMs)) return "today";
  if (key(ms) === key(nowMs + 86_400_000)) return "tomorrow";
  return new Date(ms).toLocaleDateString(local ? [] : "en-GB", {
    weekday: "short",
    day: "numeric",
    month: "short",
    ...(local ? {} : { timeZone: "UTC" }),
  });
}

// ------------------------------------------------------------------------------------------- pieces

function Bar({
  value,
  label,
  tone = "accent",
  size = "md",
}: {
  value: number;
  label: string;
  tone?: "accent" | "ok";
  size?: "sm" | "md";
}) {
  const pct = Math.round(Math.min(1, Math.max(0, value)) * 100);
  return (
    <span
      role="progressbar"
      aria-label={label}
      aria-valuemin={0}
      aria-valuemax={100}
      aria-valuenow={pct}
      className={clsx(
        "block overflow-hidden rounded-full bg-surface-3",
        size === "md" ? "h-2" : "h-1.5",
      )}
    >
      <span
        className={clsx(
          "block h-full rounded-full transition-[width] duration-1000 ease-linear",
          tone === "ok" ? "bg-ok" : "bg-accent",
        )}
        style={{ width: `${Math.max(1.5, pct)}%` }}
      />
    </span>
  );
}

function Stat({
  label,
  value,
  sub,
  title,
}: {
  label: string;
  value: string;
  sub: string;
  title?: string;
}) {
  return (
    // a phone shows each figure as one row (label and note left, value right); wider screens, three tiles
    <div
      className="flex min-w-0 items-center justify-between gap-4 bg-surface px-4 py-3 sm:flex-col sm:items-start sm:justify-start sm:gap-0 sm:py-3.5"
      title={title}
    >
      <div className="min-w-0 sm:contents">
        <p className="whitespace-nowrap font-mono text-[10.5px] uppercase tracking-[0.14em] text-faint">
          {label}
        </p>
        <p className="mt-0.5 text-[12px] text-muted sm:order-last sm:mt-1 sm:truncate">
          {sub}
        </p>
      </div>
      <p className="num shrink-0 text-right font-mono text-[17px] leading-tight tracking-[-0.02em] text-text sm:mt-1.5 sm:text-left sm:text-[21px]">
        {value}
      </p>
    </div>
  );
}

function StepMarker({ step, index }: { step: PlanStep; index: number }) {
  if (step.state === "done") {
    return (
      <span className="flex h-7 w-7 shrink-0 items-center justify-center rounded-full bg-ok text-surface">
        <svg
          width="14"
          height="14"
          viewBox="0 0 24 24"
          fill="none"
          stroke="currentColor"
          strokeWidth="3"
          strokeLinecap="round"
          strokeLinejoin="round"
          aria-hidden
        >
          <path d="M5 12.5l4.5 4.5L19 7.5" />
        </svg>
      </span>
    );
  }
  if (step.state === "current") {
    return (
      <span className="relative flex h-7 w-7 shrink-0 items-center justify-center">
        <span
          aria-hidden
          className="absolute inset-0 rounded-full bg-accent/30 motion-safe:animate-ping"
        />
        <span className="num relative flex h-7 w-7 items-center justify-center rounded-full bg-accent font-mono text-[12.5px] font-semibold text-on-accent">
          {index + 1}
        </span>
      </span>
    );
  }
  return (
    <span
      className={clsx(
        "num flex h-7 w-7 shrink-0 items-center justify-center rounded-full border-2 bg-surface font-mono text-[12px] text-faint",
        step.conditional
          ? "border-dashed border-line-strong"
          : "border-line-strong",
      )}
    >
      {index + 1}
    </span>
  );
}

function Steps({ t, now }: { t: Timeline; now: number }) {
  const stepStart = t.step_started_at ? Date.parse(t.step_started_at) : null;
  return (
    <ol
      aria-label={`Step ${t.step} of ${t.steps}`}
      className="grid gap-3 md:gap-0 md:[grid-template-columns:var(--cols)]"
      style={
        {
          "--cols": `repeat(${t.plan.length}, minmax(0, 1fr))`,
        } as CSSProperties
      }
    >
      {t.plan.map((s, i) => {
        const last = i === t.plan.length - 1;
        return (
          <li
            key={s.key}
            aria-current={s.state === "current" ? "step" : undefined}
            className="flex min-w-0 items-start gap-3 md:block"
          >
            <div className="flex items-center md:pr-0">
              <StepMarker step={s} index={i} />
              {!last && (
                <span
                  aria-hidden
                  className={clsx(
                    "mx-2 hidden h-[3px] flex-1 rounded-full md:block",
                    s.state === "done" ? "bg-ok" : "bg-surface-3",
                  )}
                />
              )}
            </div>
            <div className="min-w-0 md:mt-2.5 md:pr-4">
              <p
                className={clsx(
                  "text-[13.5px] leading-snug",
                  s.state === "current"
                    ? "font-semibold text-text"
                    : "font-medium",
                  s.state === "next" && "text-muted",
                  s.state === "done" && "text-text",
                )}
              >
                {s.name}
              </p>
              <p
                className={clsx(
                  "num mt-0.5 font-mono text-[11px] uppercase tracking-[0.08em]",
                  s.state === "current"
                    ? "text-accent-ink"
                    : s.state === "done"
                      ? "text-ok"
                      : "text-faint",
                )}
              >
                {s.state === "done"
                  ? "Done"
                  : s.state === "current"
                    ? stepStart
                      ? `Now · ${span((now - stepStart) / 1000)}`
                      : "Now"
                    : s.conditional
                      ? "Only if it wins"
                      : "Next"}
              </p>
            </div>
          </li>
        );
      })}
    </ol>
  );
}

function Activity({
  t,
  now,
  local,
}: {
  t: Timeline;
  now: number;
  local: boolean;
}) {
  const a = t.activity;
  const current = t.plan.find((s) => s.state === "current");
  let bar: { value: number; left: string; right: string } | null = null;
  if (a.seconds && a.started_at) {
    const start = Date.parse(a.started_at);
    const elapsed = (now - start) / 1000;
    const over = elapsed > a.seconds;
    // the run's window in whole minutes ("of 20:00"); the bar itself also covers the few seconds after it
    const window = Math.max(60, Math.round(a.seconds / 60) * 60);
    bar = {
      value: elapsed / a.seconds,
      left: `${mmss(Math.min(elapsed, window))} of ${mmss(window)}`,
      right: over
        ? "running a little long"
        : `ends about ${clock(start + a.seconds * 1000, local)}`,
    };
  } else if (a.total) {
    const done = a.done ?? 0;
    bar = {
      value: done / a.total,
      left: `${done.toLocaleString("en-US")} of ${a.total.toLocaleString("en-US")}`,
      right: `${Math.round((done / a.total) * 100)}%`,
    };
  }
  // a worker that has gone quiet for well past its current activity is worth saying out loud
  const last = t.last_report_at ? Date.parse(t.last_report_at) : null;
  const quietFor = last ? (now - last) / 1000 : 0;
  const expected = a.seconds ? a.seconds + 900 : 1800;
  return (
    <div className="rounded-[var(--radius-sm)] border border-accent/25 bg-accent-quiet/45 p-4">
      <p className="flex items-center gap-2 font-mono text-[10.5px] uppercase tracking-[0.14em] text-accent-ink">
        <span aria-hidden className="live-dot text-accent" />
        Now
      </p>
      <p className="mt-1.5 text-[15px] font-medium leading-snug text-text">
        {t.now}
      </p>
      {bar && (
        <div className="mt-3">
          <Bar value={bar.value} label="This activity" size="sm" />
          <p className="num mt-1.5 flex flex-wrap justify-between gap-x-4 font-mono text-[11.5px] text-muted">
            <span>{bar.left}</span>
            <span>{bar.right}</span>
          </p>
        </div>
      )}
      {current?.what && (
        <p className="mt-3 border-t border-accent/15 pt-3 text-[12.5px] leading-snug text-muted">
          <span className="font-medium text-text">{current.name}:</span>{" "}
          {current.what}
        </p>
      )}
      {last && quietFor > expected && (
        <p className="mt-3 text-[12.5px] text-warn">
          No report from the worker for {span(quietFor)}. It may be restarting;
          this view updates when it reports again.
        </p>
      )}
    </div>
  );
}

function JobPanel({
  job,
  now,
  local,
  gpu,
}: {
  job: RunningItem;
  now: number;
  local: boolean;
  gpu?: string | null;
}) {
  const stage = job.current_stage?.stage ?? "";
  const kind = KIND[stage] ?? { label: stage, blurb: "" };
  const t = job.current_stage?.timeline ?? null;
  const worker = job.worker ?? job.current_stage?.worker ?? null;
  const title =
    job.kind === "calibration"
      ? job.champion_version != null
        ? `Champion v${job.champion_version} calibration`
        : "Champion calibration"
      : job.lineage;
  const meta = [
    job.hotkey
      ? `miner ${job.uid != null ? `UID ${job.uid} · ` : ""}${job.hotkey}`
      : null,
    worker ? `on ${worker}` : null,
    gpu ?? null,
  ].filter(Boolean);

  const started = t ? Date.parse(t.started_at) : null;
  const finish = t ? Date.parse(t.finish_at) : null;
  const elapsed = started ? (now - started) / 1000 : 0;
  const left = finish ? Math.max(0, (finish - now) / 1000) : 0;
  const overall =
    started && finish && finish > started
      ? (now - started) / (finish - started)
      : 0;

  return (
    <article className="overflow-hidden rounded-[var(--radius-sm)] border border-line bg-surface">
      <span aria-hidden className="block h-[3px] bg-accent" />
      <div className="space-y-5 p-5">
        <header className="flex flex-wrap items-start justify-between gap-x-6 gap-y-3">
          <div className="min-w-0 flex-1">
            <Pill tone="accent" dot>
              {kind.label}
            </Pill>
            <h3 className="mt-2.5 text-[18px] font-semibold leading-snug tracking-[-0.01em] text-text">
              {job.submission_id ? (
                <Link
                  href={`/submissions/${job.submission_id}`}
                  className="hover:underline"
                >
                  {title}
                </Link>
              ) : (
                title
              )}
            </h3>
            {meta.length > 0 && (
              <p className="num mt-1 font-mono text-[12px] text-faint">
                {meta.join(" · ")}
              </p>
            )}
            {kind.blurb && (
              <p className="mt-2 max-w-2xl text-[13.5px] leading-relaxed text-muted">
                {kind.blurb}
              </p>
            )}
          </div>
          {t && (
            <div className="shrink-0 text-right">
              <p className="font-mono text-[10.5px] uppercase tracking-[0.14em] text-faint">
                Step
              </p>
              <p className="font-display mt-1 text-[34px] leading-none text-text">
                {t.step}
                <span className="text-[18px] text-faint"> of {t.steps}</span>
              </p>
            </div>
          )}
        </header>

        {t ? (
          <>
            <div className="grid grid-cols-1 gap-px overflow-hidden rounded-[var(--radius-sm)] border border-line bg-line sm:grid-cols-3">
              <Stat
                label="Running for"
                value={span(elapsed)}
                sub={`since ${clock(started!, local)} ${dayWord(started!, now, local) === "today" ? "" : dayWord(started!, now, local)}`.trim()}
              />
              <Stat
                label="Time left"
                value={left < 60 ? "finishing" : about(left, true)}
                sub="estimate · can move"
                title="From the typical length of each remaining step on this GPU. A capacity search sometimes needs extra runs, so the estimate can change while it runs."
              />
              <Stat
                label="Estimated finish"
                value={clock(finish!, local)}
                sub={`${dayWord(finish!, now, local)} · ${zone(finish!, local)}`}
              />
            </div>

            <div>
              <div className="num mb-1.5 flex justify-between font-mono text-[11.5px] text-muted">
                <span>Overall</span>
                <span>
                  {Math.min(99, Math.round(overall * 100))}% · estimate
                </span>
              </div>
              <Bar
                value={Math.min(0.99, overall)}
                label="Overall progress (estimate)"
              />
              {t.if_winner_s ? (
                <p className="mt-2 text-[12.5px] text-muted">
                  If it beats the champion, the winner checks add{" "}
                  {about(t.if_winner_s)}.
                </p>
              ) : null}
            </div>

            <Steps t={t} now={now} />
            <Activity t={t} now={now} local={local} />
          </>
        ) : (
          // an older snapshot without a timeline: the worker's own line
          <p className="text-[14px] text-text">
            {job.current_stage?.progress_label ?? `${kind.label} · starting`}
          </p>
        )}
      </div>
    </article>
  );
}

/** The dashboard's "Running now": one panel per job on a GPU, ticking every second between page refreshes. */
export function RunningJobs({
  jobs,
  generatedAt,
  gpu,
}: {
  jobs: RunningItem[];
  generatedAt?: string;
  gpu?: string | null;
}) {
  const now = useServerNow(generatedAt);
  const local = useLocal();
  return (
    <ul className="space-y-4">
      {jobs.map((j) => (
        <li key={j.submission_id ?? `calibration-${j.worker}`}>
          <JobPanel job={j} now={now} local={local} gpu={gpu} />
        </li>
      ))}
    </ul>
  );
}
