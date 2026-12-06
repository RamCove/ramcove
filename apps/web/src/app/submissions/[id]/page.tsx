import { AutoRefresh, CopyRef, TimeAgo } from "@/components/client";
import {
  Card,
  Empty,
  KeyValue,
  Mono,
  Notice,
  PageHeader,
  Pill,
  SimulatedTag,
  Stat,
  StatePill,
  Table,
  Td,
  Term,
} from "@/components/ui";
import { apiGetOrNull } from "@/lib/server-api";
import {
  admissionKey,
  centiHours,
  gain,
  gainOrBelow,
  rps,
  runSpan,
  shortHash,
  utcClock,
  when,
} from "@/lib/format";
import type { Metadata } from "next";
import Link from "next/link";

export const dynamic = "force-dynamic";
export const metadata: Metadata = { title: "Submission" };

type View = {
  submission_id: string;
  state: string;
  state_label: string;
  hotkey: string;
  lineage: string;
  profile_id: string;
  profile_version: string;
  rule_hash: string;
  support_ref: string;
  created_at: string;
  updated_at: string;
  admission_key: [number, number] | null;
  admitted_at: string | null;
  compared_champion_version: number | null;
  current_champion_version: number;
  first_gain_ppm: number | null;
  bound_gain_ppm: number | null;
  // older snapshots predate the bound
  gain_below_ppm?: number | null;
  margin_ppm: number;
  grid_step_ppm?: number;
  clear_win_ppm: number;
  paired_schedules?: number | null;
  paired_load_ppm?: number | null;
  paired_detail?: {
    schedules: number;
    run: number;
    held: number;
    lost_schedule: number | null;
    short_bp: number | null;
    rows: {
      schedule: number;
      held: boolean;
      champion_bp: number | null;
      challenger_bp: number | null;
    }[];
  } | null;
  outcome: { code: string | null; summary: string | null };
  method: string | null;
  mechanism: string | null;
  trusted_fixture: string | null;
  blocking_submissions: string[];
  registration_deadline: string | null;
  timeline: {
    stage: string;
    status: string;
    worker: string | null;
    champion_version: number | null;
    attempts: number;
    created_at: string;
    updated_at: string;
    lease_expires_at: string | null;
    gpu_centi_used: number | null;
    run?: {
      started_at: string | null;
      ended_at: string | null;
      seconds: number | null;
    };
  }[];
  run_time?: {
    seconds: number;
    running: boolean;
    stages: { stage: string; seconds: number; running: boolean }[];
  } | null;
  comparisons: {
    id: string;
    champion_version: number;
    status: string;
    validator: string;
    worker: string;
    anchor_block: number;
    beacon_round: number;
    beacon_simulated: boolean;
    void_reason: string | null;
    challenger_milli_rps: number | null;
    // a reading with no passing rate: the lowest rate tried, and the gain it stands for (older snapshots lack them)
    below_milli_rps?: number | null;
    below_gain_ppm?: number | null;
    champion_milli_rps: number | null;
  }[];
  reviews: {
    id: string;
    reviewer: string;
    decision: string | null;
    criteria: {
      id: string;
      title: string;
      passed?: boolean;
      flagged?: boolean;
    }[];
    reasons: string | null;
    due_at: string;
    decided_at: string | null;
  }[];
  appeals: {
    id: string;
    status: string;
    kind: string;
    grounds: string;
    decision_reason: string | null;
    due_at: string;
  }[];
  reports: {
    id: string;
    kind: string;
    hash: string;
    simulated: boolean;
    body: Record<string, unknown> | null;
    created_at: string;
  }[];
};

const STAGE_TITLE: Record<string, string> = {
  screen: "Screening",
  full: "Evaluation",
  reproduce: "Reproduction by a second group",
  calibration: "Champion calibration",
  soak: "Soak test",
};

const share = (bp: number | null) =>
  bp === null ? "—" : `${(bp / 100).toFixed(2)}%`;

export default async function SubmissionPage({
  params,
}: {
  params: Promise<{ id: string }>;
}) {
  const { id } = await params;
  const v = await apiGetOrNull<View>(`/v1/submissions/${id}`);
  if (!v) {
    return (
      <Empty title="Submission not found">
        Check the link. Miners can also follow a submission with{" "}
        <Mono>ramcove-miner status</Mono>.
      </Empty>
    );
  }
  const measured = v.comparisons.filter((c) => c.status === "measured");
  return (
    <div className="min-w-0 space-y-8">
      <PageHeader
        eyebrow={<span className="num">{v.submission_id}</span>}
        title="Submission"
        actions={
          <>
            <AutoRefresh seconds={5} />
            <CopyRef
              value={v.support_ref}
              label={`Support ref ${v.support_ref}`}
            />
          </>
        }
      >
        <div className="flex flex-wrap items-center gap-2">
          <StatePill state={v.state} label={v.state_label} />
          {v.trusted_fixture && (
            <SimulatedTag what={`fixture: ${v.trusted_fixture}`} />
          )}
        </div>
      </PageHeader>

      {v.outcome.summary && (
        <Notice
          tone={
            v.state === "promoted"
              ? "ok"
              : v.outcome.code === "operator_failure"
                ? "warn"
                : "danger"
          }
          title={
            v.state === "promoted"
              ? "This submission is the champion"
              : v.outcome.code
                ? `Why it ended: ${v.outcome.code.replace(/_/g, " ")}`
                : "Outcome"
          }
        >
          {v.outcome.summary}
          {v.outcome.code && v.state !== "promoted" && (
            <p className="mt-1">
              <Link
                href={`/docs#outcome-${v.outcome.code}`}
                className="text-accent hover:underline"
              >
                What this outcome means, and what to do
              </Link>
            </p>
          )}
        </Notice>
      )}

      {v.registration_deadline && (
        <Notice
          tone="warn"
          title="Register the winning hotkey before this deadline"
        >
          The hotkey must be registered on the subnet by{" "}
          {when(v.registration_deadline)} (
          <TimeAgo at={v.registration_deadline} />
          ). If it is not, the submission ends unpromoted and the incumbent
          keeps the crown.
        </Notice>
      )}

      {v.state === "ready_for_promotion" &&
        v.blocking_submissions.length > 0 && (
          <Notice tone="info" title="Cleared, waiting for earlier admissions">
            {v.blocking_submissions.length} earlier submission(s) still hold
            priority. Promotion follows admission order, so finishing first does
            not move you ahead.
          </Notice>
        )}

      <div className="grid items-start gap-5 lg:grid-cols-[1.35fr_1fr]">
        <div className="space-y-5">
          <Card
            title="Progress"
            subtitle="Each stage, which worker ran it, and what it cost in GPU time."
          >
            {v.timeline.length === 0 ? (
              <Empty title="No work has started">
                Work starts once this submission joins the queue.
              </Empty>
            ) : (
              <ol className="space-y-3">
                {v.timeline.map((t, i) => (
                  <li key={i} className="flex gap-3">
                    <span
                      aria-hidden
                      className={
                        "mt-1.5 h-2 w-2 shrink-0 rounded-full " +
                        (t.status === "done"
                          ? "bg-ok"
                          : t.status === "leased"
                            ? "bg-accent"
                            : t.status === "failed" || t.status === "void"
                              ? "bg-danger"
                              : t.status === "cancelled"
                                ? "bg-warn"
                                : "bg-line-strong")
                      }
                    />
                    <div className="min-w-0 flex-1">
                      <div className="flex flex-wrap items-center gap-2">
                        <span className="text-[13px] font-medium text-text">
                          {STAGE_TITLE[t.stage] ?? t.stage}
                        </span>
                        <Pill
                          tone={
                            t.status === "done"
                              ? "ok"
                              : t.status === "leased"
                                ? "accent"
                                : t.status === "queued"
                                  ? "neutral"
                                  : t.status === "cancelled"
                                    ? "warn"
                                    : "danger"
                          }
                        >
                          {t.status}
                        </Pill>
                        {t.champion_version !== null && (
                          <Pill tone="neutral">
                            vs champion v{t.champion_version}
                          </Pill>
                        )}
                        {t.attempts > 1 && (
                          <Pill tone="warn">attempt {t.attempts}</Pill>
                        )}
                      </div>
                      {t.run && t.run.seconds !== null && (
                        <div className="mt-0.5 text-[12.5px] text-text">
                          {t.run.ended_at
                            ? `Ran ${runSpan(t.run.seconds)}, ${utcClock(t.run.started_at)}–${utcClock(t.run.ended_at)} UTC`
                            : `Running for ${runSpan(t.run.seconds)}, since ${utcClock(t.run.started_at)} UTC`}
                        </div>
                      )}
                      <div className="mt-0.5 text-[12px] text-muted">
                        {t.worker ? `worker ${t.worker} · ` : ""}
                        {<TimeAgo at={t.updated_at} />}
                        {t.gpu_centi_used
                          ? ` · ${centiHours(t.gpu_centi_used)} used`
                          : ""}
                        {t.lease_expires_at && t.status === "leased"
                          ? ` · lease ends ${when(t.lease_expires_at)}`
                          : ""}
                      </div>
                    </div>
                  </li>
                ))}
              </ol>
            )}
          </Card>

          {measured.length > 0 && (
            <Card
              title="Capacity readings"
              subtitle={
                v.paired_schedules && v.paired_load_ppm
                  ? `On the champion's own traffic, ${gain(v.paired_load_ppm, 2)} load: it must keep at least the champion's share of requests within the limits on all ${v.paired_schedules} of the period's schedules, and stops at the first it does not hold.`
                  : `Against the champion's fixed score. One reading decides, unless it lands between ${gain(v.margin_ppm, 0)} and ${gain(v.clear_win_ppm, 0)}: then a second reading does.`
              }
            >
              {v.paired_detail ? (
                <>
                  <Table
                    head={["Schedule", "Champion", "Challenger", "Result"]}
                  >
                    {Array.from(
                      { length: v.paired_detail.schedules },
                      (_, i) => v.paired_detail?.rows[i] ?? null,
                    ).map((row, i) => (
                      <tr key={i}>
                        <Td>{i + 1}</Td>
                        <Td className="num">
                          {row ? share(row.champion_bp) : "—"}
                        </Td>
                        <Td className="num">
                          {row ? share(row.challenger_bp) : "—"}
                        </Td>
                        <Td>
                          {!row ? (
                            <span className="text-faint">not run</span>
                          ) : row.held ? (
                            <span className="text-ok">held</span>
                          ) : (
                            <span className="text-danger">
                              lost
                              {row.champion_bp !== null &&
                              row.challenger_bp !== null &&
                              row.champion_bp > row.challenger_bp
                                ? ` · ${((row.champion_bp - row.challenger_bp) / 100).toFixed(2)} points short`
                                : ""}
                            </span>
                          )}
                        </Td>
                      </tr>
                    ))}
                  </Table>
                  <p className="mt-3 text-[12px] leading-relaxed text-muted">
                    The share of requests answered within the time limits, on
                    the very same requests: the champion at its fixed score, the
                    challenger {gain(v.paired_load_ppm ?? 60900, 2)} faster. A
                    schedule is held when the challenger&apos;s share is at
                    least the champion&apos;s; the reading stops at the first
                    schedule lost, and the schedules after it are not run.
                    Holding every schedule is a win, counted as{" "}
                    {gain(v.paired_load_ppm ?? 60900, 2)}.
                  </p>
                </>
              ) : (
                <>
                  <Table
                    head={[
                      "Reading",
                      "Challenger",
                      "Champion (fixed)",
                      "Gain",
                      "Worker",
                    ]}
                  >
                    {measured.map((c, i) => {
                      const ratio =
                        c.challenger_milli_rps && c.champion_milli_rps
                          ? (c.challenger_milli_rps / c.champion_milli_rps -
                              1) *
                            1e6
                          : null;
                      return (
                        <tr key={c.id}>
                          <Td>{i + 1}</Td>
                          <Td className="num">
                            {c.challenger_milli_rps === 0
                              ? c.below_milli_rps
                                ? `< ${rps(c.below_milli_rps)}`
                                : "below the champion"
                              : rps(c.challenger_milli_rps)}
                          </Td>
                          <Td className="num">{rps(c.champion_milli_rps)}</Td>
                          <Td className="num">
                            {c.challenger_milli_rps === 0
                              ? c.below_gain_ppm !== null &&
                                c.below_gain_ppm !== undefined
                                ? `< ${gain(c.below_gain_ppm)}`
                                : "below champion"
                              : gain(ratio)}
                          </Td>
                          <Td>{c.worker}</Td>
                        </tr>
                      );
                    })}
                  </Table>
                  {measured.some((c) => c.challenger_milli_rps === 0) && (
                    <p className="mt-3 text-[12px] leading-relaxed text-muted">
                      &ldquo;&lt;&rdquo; means below: a reading starts at the
                      champion&apos;s own score. When the first 8-minute run
                      there fails the speed rule, one more run is made a step (
                      {gain(v.grid_step_ppm ?? 30000, 0).replace("+", "")})
                      below. When that run fails too, the challenger&apos;s
                      capacity is below that lower rate, so its gain is below
                      the figure shown. No exact rate is measured; it does not
                      mean the challenger served nothing.
                    </p>
                  )}
                  <p className="mt-3 text-[12px] leading-relaxed text-muted">
                    Each reading runs fresh test traffic and finds the highest
                    request rate the challenger sustains within the latency and
                    quality limits. The champion&apos;s score is the score it
                    won with (version 0&apos;s was measured once on the GPU) and
                    is not measured again.
                  </p>
                </>
              )}
            </Card>
          )}

          {v.reports.some((r) => r.body) && (
            <Card
              title="Signed reports"
              subtitle="What the worker measured, signed with its key. The hash identifies the exact report."
            >
              {v.reports
                .filter((r) => r.body)
                .map((r) => (
                  <div
                    key={r.id}
                    className="border-b border-line py-3 first:pt-0 last:border-0 last:pb-0"
                  >
                    <p className="text-[13px] font-medium text-text">
                      {STAGE_TITLE[r.kind] ?? r.kind}{" "}
                      <span className="font-normal text-faint">
                        · <Mono>{shortHash(r.hash)}</Mono>
                      </span>
                    </p>
                    {r.kind === "full" && (
                      <ReportSummary
                        body={r.body as FullReport}
                        gridStepPpm={v.grid_step_ppm ?? 30000}
                      />
                    )}
                    <details className="mt-2">
                      <summary className="cursor-pointer text-[12.5px] text-muted hover:text-text">
                        The signed report (JSON)
                      </summary>
                      <pre className="mt-2 max-h-96 overflow-auto rounded-[var(--radius-sm)] border border-line bg-surface-2 p-3 font-mono text-[11px] leading-relaxed text-muted">
                        {JSON.stringify(r.body, null, 2)}
                      </pre>
                    </details>
                  </div>
                ))}
            </Card>
          )}

          {v.reviews.length > 0 && (
            <Card
              title="Review"
              subtitle="A rejection must cite a failed criterion."
            >
              {v.reviews.map((r) => (
                <div
                  key={r.id}
                  className="border-b border-line py-3 last:border-0"
                >
                  <div className="flex flex-wrap items-center gap-2">
                    <Pill
                      tone={
                        r.decision === "approve"
                          ? "ok"
                          : r.decision === "reject"
                            ? "danger"
                            : "info"
                      }
                    >
                      {r.decision ?? "open"}
                    </Pill>
                    <span className="text-[12px] text-muted">
                      {r.decided_at ? (
                        <>
                          {"decided "}
                          <TimeAgo at={r.decided_at} />
                        </>
                      ) : (
                        `due ${when(r.due_at)}`
                      )}
                    </span>
                  </div>
                  <ul className="mt-2 grid gap-1 sm:grid-cols-2">
                    {r.criteria.map((c) => (
                      <li key={c.id} className="text-[12px] text-muted">
                        {c.passed === undefined ? "•" : c.passed ? "✓" : "✗"}{" "}
                        {c.title}
                        {c.flagged && (
                          <span className="ml-1.5">
                            <Pill tone="warn">flagged</Pill>
                          </span>
                        )}
                      </li>
                    ))}
                  </ul>
                  {r.reasons && (
                    <p className="mt-2 text-[12px] leading-relaxed text-muted">
                      {r.reasons}
                    </p>
                  )}
                </div>
              ))}
            </Card>
          )}
        </div>

        <div className="space-y-5">
          <Card title="Result so far">
            <div className="grid grid-cols-2 gap-5">
              <Stat
                label="First reading"
                value={gain(v.first_gain_ppm)}
                hint="a close result gets a second"
              />
              <Stat
                label="Gain"
                value={gainOrBelow(v.bound_gain_ppm, v.gain_below_ppm)}
                tone={
                  v.bound_gain_ppm && v.bound_gain_ppm > v.margin_ppm
                    ? "ok"
                    : "default"
                }
                hint={`must exceed ${gain(v.margin_ppm, 0)}`}
              />
            </div>
            <div className="mt-4">
              <KeyValue
                rows={[
                  ["Admission", admissionKey(v.admission_key)],
                  [
                    "Run time",
                    v.run_time
                      ? `${runSpan(v.run_time.seconds)}${v.run_time.running ? " so far" : ""} on GPU workers`
                      : "not started",
                  ],
                  [
                    "Admitted",
                    v.admitted_at ? when(v.admitted_at) : "not admitted",
                  ],
                  [
                    "Compared against",
                    v.compared_champion_version !== null
                      ? `champion v${v.compared_champion_version}`
                      : "—",
                  ],
                  ["Current champion", `v${v.current_champion_version}`],
                  ...(v.method
                    ? ([
                        ["Method", v.method],
                        ["Mechanism", v.mechanism?.replace(/_/g, " ") ?? "—"],
                      ] as [string, string][])
                    : []),
                ]}
              />
            </div>
          </Card>

          <Card title="What the states mean">
            <dl className="space-y-2 text-[12px] leading-relaxed text-muted">
              <div>
                <dt className="font-medium text-text">Screening</dt>
                <dd>
                  Isolated build and a short smoke check. It can only reject
                  decisively; it never judges speed.
                </dd>
              </div>
              <div>
                <dt className="font-medium text-text">Evaluation</dt>
                <dd>
                  Capacity readings against the champion&apos;s fixed score
                  first. A challenger that clears it then answers the
                  week&apos;s quality questions, and a winner also passes the
                  memory, short-request, multi-turn and soak checks.
                </dd>
              </div>
            </dl>
          </Card>
        </div>
      </div>
      <p className="text-[12px] text-muted">
        <Link href="/dashboard#queue" className="text-accent hover:underline">
          ← Back to the queue
        </Link>
      </p>
    </div>
  );
}

type FullReport = {
  summary?: string;
  winner?: boolean;
  gates?: Record<string, boolean | null>;
  quality?: { passed?: boolean; accuracy_bp?: Record<string, number> };
  readings?: {
    flag?: string;
    trace?: [number, boolean][];
    champion_milli_rps?: number;
    challenger_milli_rps?: number;
  }[];
};

const GATE_NAMES: Record<string, string> = {
  offline_quality: "Answer quality",
  capacity_reading: "Capacity reading",
  resource_ceilings: "Memory and resource limits",
  accuracy_under_load: "Accuracy under load",
  memory_evidence: "Memory evidence",
  short_request_control: "Short-request check",
  live_conversation_check: "Real conversations",
  soak: "Soak",
  band_attainment: "Speed rule in every band",
};

/** The evaluation report in words: each check, the answer quality, and every speed run with its rate. */
function ReportSummary({
  body,
  gridStepPpm,
}: {
  body: FullReport;
  gridStepPpm: number;
}) {
  const gates = Object.entries(body.gates ?? {});
  const acc = body.quality?.accuracy_bp?.overall;
  return (
    <div className="mt-2 space-y-3 text-[13px]">
      {body.summary && <p className="text-muted">{body.summary}</p>}
      {gates.length > 0 && (
        <ul className="grid gap-x-6 gap-y-1 sm:grid-cols-2">
          {gates.map(([k, ok]) => (
            <li key={k} className="flex items-center gap-2">
              <span
                aria-hidden
                className={
                  ok === true
                    ? "text-ok"
                    : ok === false
                      ? "text-danger"
                      : "text-faint"
                }
              >
                {ok === true ? "✓" : ok === false ? "✗" : "–"}
              </span>
              <span className={ok === null ? "text-faint" : "text-text"}>
                {GATE_NAMES[k] ?? k.replace(/_/g, " ")}
              </span>
              <span className="text-[12px] text-faint">
                {ok === true ? "passed" : ok === false ? "failed" : "not run"}
              </span>
            </li>
          ))}
        </ul>
      )}
      {acc !== undefined && (
        <p className="text-muted">
          Answer quality: {(acc / 100).toFixed(2)}% of this week&apos;s
          questions answered correctly.
        </p>
      )}
      {(body.readings ?? []).map((rd, i) => (
        <div key={i}>
          <p className="text-muted">
            Speed runs
            {(body.readings?.length ?? 0) > 1 ? ` (reading ${i + 1})` : ""},
            each 8 minutes at a fixed request rate:
          </p>
          <ul className="mt-1 space-y-0.5 font-mono text-[12px]">
            {(rd.trace ?? []).map(([k, ok], j) => {
              const rate = rd.champion_milli_rps
                ? (rd.champion_milli_rps / 1000) * (1 + gridStepPpm / 1e6) ** k
                : null;
              return (
                <li key={j} className={ok ? "text-ok" : "text-danger"}>
                  {rate !== null ? `${rate.toFixed(3)} req/s` : `step ${k}`} (
                  {k === 0
                    ? "the champion's score"
                    : `${k > 0 ? "+" : ""}${k} step${Math.abs(k) === 1 ? "" : "s"}`}
                  ): {ok ? "met the speed rule" : "missed the speed rule"}
                </li>
              );
            })}
          </ul>
        </div>
      ))}
    </div>
  );
}
