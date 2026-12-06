import { AutoRefresh, TimeAgo } from "@/components/client";
import {
  RunningJobs,
  type Progress,
  type RunningItem,
} from "@/components/running";
import {
  Card,
  Empty,
  MinerId,
  Mono,
  PageHeader,
  Pill,
  StatePill,
  Table,
  Td,
} from "@/components/ui";
import {
  admissionKey,
  BELOW_CHAMPION_PPM,
  gain,
  gainOrBelow,
  rps,
  runSpan,
} from "@/lib/format";
import { ListToolbar } from "@/components/list-controls";
import { ListSummary, Pager } from "@/components/pager";
import {
  apiQuery,
  dashboardHref,
  localMiners,
  localSubmissions,
  MINER_SORT_OPTIONS,
  minerQuery,
  readListParams,
  SORT_OPTIONS,
  STATUS_OPTIONS,
  type ListPage,
  type ListParams,
} from "@/lib/lists";
import { apiGetOrNull } from "@/lib/server-api";
import clsx from "clsx";
import type { Metadata } from "next";
import Link from "next/link";
import type { ReactNode } from "react";

export const dynamic = "force-dynamic";
export const metadata: Metadata = { title: "Dashboard" };

type Group = "in_progress" | "waiting" | "promoted" | "rejected" | "closed";

type RunTime = {
  seconds: number;
  running: boolean;
  stages: { stage: string; seconds: number; running: boolean }[];
} | null;

type Item = {
  submission_id: string;
  hotkey: string | null;
  // older snapshots predate the bound
  gain_below_ppm?: number | null;
  // older snapshots predate the UID
  uid?: number | null;
  lineage: string;
  method: string | null;
  mechanism: string | null;
  trusted_fixture: string | null;
  state: string;
  state_label: string;
  group: Group;
  current_stage: {
    stage: string;
    status: string;
    progress: Progress | null;
    progress_label: string | null;
    progress_at: string | null;
  } | null;
  first_gain_ppm: number | null;
  bound_gain_ppm: number | null;
  run_time?: RunTime;
  outcome: { code: string; summary: string } | null;
  created_at: string;
  updated_at: string;
  paired?: {
    schedules: number;
    run: number;
    held: number;
    lost_schedule: number | null;
    short_bp: number | null;
  } | null;
};

type King = {
  slot: number;
  version: number | null;
  author: string | null;
  author_uid?: number | null;
  status: string;
  share_bp: number;
  eligible: boolean;
  promoted_at: string | null;
};

type Dashboard = {
  // older snapshots predate the GPU name
  profile: { id: string; version: string; title: string; gpu?: string };
  generated_at: string;
  champion: {
    version: number;
    author: string | null;
    author_uid?: number | null;
    is_baseline: boolean;
    capacity_milli_rps: number | null;
    bound_gain_ppm: number | null;
    promoted_at: string | null;
    measured_against_milli_rps: number | null;
    measured_on_worker: string | null;
    reading_milli_rps: number | null;
    // older snapshots predate this field
    readings?: { reading_milli_rps: number; against_milli_rps: number }[];
  };
  // the recorded preview snapshot may predate the king queue
  kings?: King[];
  counts: Record<Group, number>;
  total: number;
  items: Item[];
  running?: RunningItem[];
  rejection_reasons: { code: string; count: number; example: string | null }[];
  miners: Miner[];
  // older APIs predate the searchable lists
  miners_total?: number;
  list_counts?: Record<string, number>;
};

type Miner = {
  hotkey: string | null;
  uid?: number | null;
  submissions: number;
  promoted: number;
  rejected: number;
  best_bound_gain_ppm: number | null;
  best_gain_below_ppm?: number | null;
  is_champion: boolean;
  king_slots?: number[];
};

type QueueItem = {
  submission_id: string;
  hotkey: string | null;
  uid?: number | null;
  lineage: string;
  state: string;
  state_label: string;
  admission_key: [number, number] | null;
  current_stage: {
    stage: string;
    status: string;
    worker: string | null;
    progress_label: string | null;
  } | null;
  updated_at: string;
};
type QueuePage = { items: QueueItem[] };

const STAGE_NAMES: Record<string, string> = {
  screen: "screening",
  full: "evaluation",
  reproduce: "reproduction by a second group",
  calibration: "calibration",
};

const TABS = [
  "queue",
  "screening",
  "evaluating",
  "kings",
  "rejected",
  "all",
  "miners",
] as const;
type Tab = (typeof TABS)[number];

// The submission lists and the status filter each one shows (the API defines what a status covers).
const LIST_TABS: Partial<Record<Tab, string>> = {
  screening: "screening",
  evaluating: "evaluating",
  rejected: "rejected",
  all: "all",
};

const TAB_INFO: Record<Tab, { label: string; blurb: string }> = {
  queue: {
    label: "Queue",
    blurb:
      "Every submission in the queue, in the order it is tested: the finalized block when it joined, then its place within that block. Finishing first never lets a later submission jump ahead.",
  },
  screening: {
    label: "Screening",
    blurb:
      "The first GPU step, about 12 minutes: the patch is built in isolation, the engine starts, and it answers smoke questions under a short load. Screening can only reject; it never judges speed.",
  },
  evaluating: {
    label: "Evaluating",
    blurb:
      "Quality on this week's questions, then capacity readings against the champion's fixed score. A winner is finalized before it is promoted.",
  },
  kings: {
    label: "Kings",
    blurb:
      "The challenger that beats King #1 becomes the new King #1, every king moves down one place, and King #5 leaves the queue. Each king below King #1 earns 20%; King #1 earns the rest, including the share of every empty slot.",
  },
  rejected: {
    label: "Rejected",
    blurb:
      "Submissions that did not replace the champion or failed a check. Every one names the rule it failed; open a row for the measurements.",
  },
  all: {
    label: "All submissions",
    blurb:
      "Every submission. Search by submission ID, lineage, hotkey or UID, filter by status, and sort; open a row for its full timeline and measurements.",
  },
  miners: {
    label: "Miners",
    blurb:
      "Masked hotkeys, with each miner's record so far. Open a miner to see every submission it sent.",
  },
};

// Older links used ?show=<group>.
const LEGACY_SHOW: Record<string, Tab> = {
  in_progress: "evaluating",
  waiting: "queue",
  promoted: "kings",
  rejected: "rejected",
  closed: "all",
};

function isTab(v: string | undefined): v is Tab {
  return !!v && (TABS as readonly string[]).includes(v);
}

export default async function DashboardPage({
  searchParams,
}: {
  searchParams: Promise<Record<string, string | string[] | undefined>>;
}) {
  const sp = await searchParams;
  const one = (v: string | string[] | undefined) => (Array.isArray(v) ? v[0] : v);
  const tabParam = one(sp.tab);
  const show = one(sp.show);
  const tab: Tab = isTab(tabParam)
    ? tabParam
    : ((show ? LEGACY_SHOW[show] : undefined) ?? "all");
  const listStatus = LIST_TABS[tab];
  const params = readListParams(sp, tab === "miners" ? MINER_SORT_OPTIONS : SORT_OPTIONS);
  // only the All tab has a status filter; the other lists are one status each
  const status = tab === "all" ? params.status : (listStatus ?? "all");
  const [data, admitted, waiting, listPage, minerPage] = await Promise.all([
    apiGetOrNull<Dashboard>("/v1/dashboard"),
    apiGetOrNull<QueuePage>("/v1/queue?kind=admitted"),
    apiGetOrNull<QueuePage>("/v1/queue?kind=waiting"),
    listStatus
      ? apiGetOrNull<ListPage<Item>>(`/v1/submissions?${apiQuery(params, status)}`)
      : Promise.resolve(null),
    tab === "miners"
      ? apiGetOrNull<ListPage<Miner>>(`/v1/miners?${apiQuery(params)}`)
      : Promise.resolve(null),
  ]);
  if (!data) {
    return (
      <Empty title="The dashboard is unavailable">
        Start the API and reload this page.
      </Empty>
    );
  }
  const kings = data.kings ?? [];
  const running = data.running ?? [];
  const inQueue = admitted?.items ?? [];
  const onWaitingList = waiting?.items ?? [];
  // without the list endpoints (the preview snapshot), page through the dashboard's own latest rows
  const list = listStatus ? (listPage ?? localSubmissions(data.items, params, status)) : null;
  const minersList = tab === "miners" ? (minerPage ?? localMiners(data.miners, params)) : null;
  const lc = data.list_counts;
  const local = (s: string) => localSubmissions(data.items, { ...params, q: "", page: 1 }, s).total;
  const held = kings.filter((k) => k.author).length;
  const counts: Record<Tab, ReactNode> = {
    queue: inQueue.length + onWaitingList.length,
    screening: lc?.screening ?? local("screening"),
    evaluating: lc?.evaluating ?? local("evaluating"),
    kings: kings.length ? `${held}/${kings.length}` : held,
    rejected: lc?.rejected ?? data.counts.rejected,
    all: lc?.all ?? data.total,
    miners: data.miners_total ?? data.miners.length,
  };
  const listParams: ListParams = { ...params, status };
  // the next submission a free worker takes: the first in the queue that is not on a GPU yet
  const next = inQueue.find(
    (it) => !it.current_stage || it.current_stage.status !== "leased",
  );

  return (
    <div className="min-w-0 space-y-6">
      <PageHeader
        eyebrow="For miners"
        title="Dashboard"
        lede="What is running now, what is next, and how every submission ended."
        actions={<AutoRefresh seconds={5} />}
      />

      <ChampionStrip data={data} held={held} slots={kings.length} />

      <section id="running" className="scroll-mt-24">
        {running.length === 0 ? (
          <div
            className="flex flex-wrap items-baseline gap-x-4 gap-y-1 rounded-[var(--radius-card)] border border-line bg-surface px-6 py-4"
            style={{ boxShadow: "var(--shadow)" }}
          >
            <span className="eyebrow">Running now</span>
            <span className="text-[14px] text-muted">
              Nothing is running right now.{" "}
              {next ? (
                <>
                  Next up:{" "}
                  <Link
                    href={`/submissions/${next.submission_id}`}
                    className="font-medium text-text hover:underline"
                  >
                    {next.lineage}
                  </Link>
                  , as soon as a worker is free.
                </>
              ) : (
                "The queue is empty."
              )}
            </span>
          </div>
        ) : (
          <Card
            eyebrow="Running now"
            title={
              running.length === 1
                ? "1 job on a GPU"
                : `${running.length} jobs on GPUs`
            }
            subtitle="Live from the workers. Times are in your time zone; the finish time is an estimate from how long each step usually takes on this GPU."
          >
            <div className="pb-1 pt-2">
              <RunningJobs
                jobs={running}
                generatedAt={data.generated_at}
                gpu={data.profile.gpu}
              />
            </div>
          </Card>
        )}
      </section>

      <section id="submissions" className="scroll-mt-24">
        <TabBar active={tab} counts={counts} />
        <p className="mt-4 max-w-3xl text-[13.5px] leading-relaxed text-muted">
          {TAB_INFO[tab].blurb}
        </p>
        <div className="mt-4">
          {tab === "queue" && (
            <QueueTab inQueue={inQueue} waitingList={onWaitingList} />
          )}
          {tab === "kings" && <KingsTab data={data} kings={kings} />}
          {list && (
            <ListView
              tab={tab}
              params={listParams}
              page={list}
              statusOptions={tab === "all" ? STATUS_OPTIONS : undefined}
              noun={["submission", "submissions"]}
            >
              <Submissions
                items={list.items}
                empty={
                  params.q || status !== LIST_TABS[tab]
                    ? `No submission matches${params.q ? ` “${params.q}”` : " this filter"}.`
                    : EMPTY[tab] ?? "Nothing here yet."
                }
              />
            </ListView>
          )}
          {minersList && (
            <ListView
              tab={tab}
              params={listParams}
              page={minersList}
              sortOptions={MINER_SORT_OPTIONS}
              placeholder="Search by hotkey or UID"
              noun={["miner", "miners"]}
            >
              <MinersTab
                miners={minersList.items}
                empty={params.q ? `No miner matches “${params.q}”.` : "No miners yet."}
              />
            </ListView>
          )}
        </div>
      </section>
    </div>
  );
}

/* ------------------------------------------------------------------ champion */

function ChampionStrip({
  data,
  held,
  slots,
}: {
  data: Dashboard;
  held: number;
  slots: number;
}) {
  const c = data.champion;
  return (
    <section
      aria-label="Current champion"
      className="grid gap-x-8 gap-y-5 rounded-[var(--radius-card)] bg-band px-6 py-5 text-on-band lg:grid-cols-[1.4fr_2fr] lg:items-end"
      style={{ boxShadow: "var(--shadow)" }}
    >
      <div>
        <p className="font-mono text-[10.5px] uppercase tracking-[0.14em] text-on-band/60">
          King #1 · current champion
        </p>
        <p className="font-display mt-2 text-[28px] leading-none">
          Version {c.version}
          <span className="ml-2 text-[17px] italic text-on-band/60">
            {c.is_baseline ? "baseline" : "challenger"}
          </span>
        </p>
        <p className="mt-2 text-[13px] leading-snug text-on-band/70">
          {c.is_baseline ? (
            "No miner holds the crown yet: beat this baseline to take it."
          ) : (
            <>
              Held by <MinerId uid={c.author_uid} hotkey={c.author} tone="band" />
            </>
          )}
        </p>
      </div>
      <div className="grid grid-cols-3 gap-4 border-t border-on-band/15 pt-4 lg:border-0 lg:pt-0">
        <StripStat label="Capacity" value={rps(c.capacity_milli_rps)} />
        <StripStat
          label="Gain"
          value={c.is_baseline ? "—" : gain(c.bound_gain_ppm)}
          accent={!c.is_baseline}
        />
        <StripStat
          label="King slots"
          value={slots ? `${held} of ${slots}` : String(held)}
        />
      </div>
    </section>
  );
}

function StripStat({
  label,
  value,
  accent,
}: {
  label: string;
  value: string;
  accent?: boolean;
}) {
  // "0.394 req/s": the number large, the unit small, on one line
  const [num, ...unit] = value.split(" ");
  return (
    <div className="min-w-0">
      <p className="font-mono text-[10px] uppercase tracking-[0.14em] text-on-band/55">
        {label}
      </p>
      <p
        className={clsx(
          "num mt-1.5 whitespace-nowrap font-mono text-[18px] leading-none sm:text-[20px]",
          accent && "text-accent",
        )}
      >
        {num}
        {unit.length > 0 && (
          <span className="ml-1 text-[11px] text-on-band/60 sm:text-[13px]">
            {unit.join(" ")}
          </span>
        )}
      </p>
    </div>
  );
}

/* ------------------------------------------------------------------ tabs */

function TabBar({
  active,
  counts,
}: {
  active: Tab;
  counts: Record<Tab, ReactNode>;
}) {
  return (
    <nav
      aria-label="Submissions"
      className="-mx-5 overflow-x-auto px-5 [scrollbar-width:none] sm:mx-0 sm:px-0"
    >
      <ul className="flex w-max min-w-full gap-1 border-b border-line">
        {TABS.map((t) => {
          const on = t === active;
          return (
            <li key={t}>
              <Link
                href={`/dashboard?tab=${t}`}
                scroll={false}
                aria-current={on ? "page" : undefined}
                className={clsx(
                  "relative flex items-center gap-2 whitespace-nowrap rounded-t-[var(--radius-sm)] px-3.5 pb-3 pt-2.5 text-[14px] font-medium transition-colors",
                  on
                    ? "text-text"
                    : "text-muted hover:bg-surface-2/60 hover:text-text",
                )}
              >
                {TAB_INFO[t].label}
                <span
                  className={clsx(
                    "num min-w-[1.5rem] rounded-full px-1.5 py-0.5 text-center font-mono text-[11.5px] leading-none",
                    on ? "bg-accent text-on-accent" : "bg-surface-2 text-muted",
                  )}
                >
                  {counts[t]}
                </span>
                {on && (
                  <span
                    aria-hidden
                    className="absolute inset-x-2 -bottom-px h-[2px] rounded-full bg-accent"
                  />
                )}
              </Link>
            </li>
          );
        })}
      </ul>
    </nav>
  );
}

/* ------------------------------------------------------------------ submissions */

const EMPTY: Partial<Record<Tab, string>> = {
  screening: "Nothing is in screening right now.",
  evaluating: "Nothing is being evaluated right now.",
  rejected: "No rejections yet.",
  all: "No submissions yet. The first one appears as soon as it passes the free checks.",
};

/** A searchable list: the toolbar, how many rows match, the rows, and the page links. */
function ListView<T>({
  tab,
  params,
  page,
  noun,
  statusOptions,
  sortOptions = SORT_OPTIONS,
  placeholder = "Search by submission ID, lineage, hotkey or UID",
  children,
}: {
  tab: Tab;
  params: ListParams;
  page: ListPage<T>;
  noun: [string, string];
  statusOptions?: typeof STATUS_OPTIONS;
  sortOptions?: typeof SORT_OPTIONS | typeof MINER_SORT_OPTIONS;
  placeholder?: string;
  children: ReactNode;
}) {
  const current = { ...params, page: page.page };
  return (
    <div className="space-y-3">
      <ListToolbar
        tab={tab}
        current={current}
        placeholder={placeholder}
        statusOptions={statusOptions}
        sortOptions={sortOptions}
      />
      <ListSummary
        tab={tab}
        current={current}
        total={page.total}
        page={page.page}
        noun={noun}
        partial={page.partial}
      />
      {children}
      <Pager tab={tab} current={current} page={page.page} pages={page.pages} />
    </div>
  );
}

/** A miner's id that opens every submission of that miner. */
function MinerLink({ uid, hotkey }: { uid?: number | null; hotkey: string | null }) {
  if (!hotkey) return <MinerId uid={uid} hotkey={hotkey} />;
  return (
    <Link
      href={dashboardHref("all", {}, { q: minerQuery(uid, hotkey) })}
      scroll={false}
      title="Show every submission of this miner"
      className="rounded-[6px] hover:opacity-80 hover:[&_span]:text-text"
    >
      <MinerId uid={uid} hotkey={hotkey} />
    </Link>
  );
}

function stageText(s: Item) {
  if (!s.current_stage) return null;
  return (
    s.current_stage.progress_label ??
    `${STAGE_NAMES[s.current_stage.stage] ?? s.current_stage.stage} · ${s.current_stage.status}`
  );
}

function GainValue({ s }: { s: Item }) {
  const pr = s.paired;
  if (pr && pr.held < pr.schedules && s.bound_gain_ppm !== null)
    return (
      <span
        title={`On the champion's own traffic, 6.09% faster: it kept the champion's share of requests within the limits on ${pr.held} of ${pr.schedules} schedules${pr.lost_schedule && pr.short_bp ? `, and schedule ${pr.lost_schedule} fell ${(pr.short_bp / 100).toFixed(2)} points short` : ""}.`}
      >
        held {pr.held} of {pr.schedules}
        {pr.lost_schedule && pr.short_bp ? (
          <span className="block text-[11.5px] text-faint">
            #{pr.lost_schedule} short {(pr.short_bp / 100).toFixed(1)} pt
          </span>
        ) : null}
      </span>
    );
  if (s.bound_gain_ppm !== null)
    return (
      <span
        title={
          s.bound_gain_ppm <= BELOW_CHAMPION_PPM
            ? "Every speed run missed the speed rule, so its gain is below the one the lowest rate it was tried at stands for"
            : "Gain over the champion's fixed score"
        }
      >
        {gainOrBelow(s.bound_gain_ppm, s.gain_below_ppm)}
      </span>
    );
  if (s.first_gain_ppm !== null)
    return (
      <span
        className="text-muted"
        title="First reading; the decision is not made yet"
      >
        ~{gain(s.first_gain_ppm)}
      </span>
    );
  return <span className="text-faint">—</span>;
}

function Submissions({ items, empty }: { items: Item[]; empty: string }) {
  if (items.length === 0)
    return (
      <div className="rounded-[var(--radius-card)] border border-dashed border-line-strong bg-surface/50 px-6 py-10 text-center text-[14px] text-muted">
        {empty}
      </div>
    );
  return (
    <>
      {/* phones: one card per submission */}
      <ul className="space-y-3 md:hidden">
        {items.map((s) => (
          <li key={s.submission_id}>
            <Link
              href={`/submissions/${s.submission_id}`}
              className="block rounded-[var(--radius-card)] border border-line bg-surface p-4 transition-colors hover:bg-bg"
              style={{ boxShadow: "var(--shadow)" }}
            >
              <div className="flex items-start justify-between gap-3">
                <StatePill state={s.state} label={s.state_label} />
                <span className="num shrink-0 font-mono text-[13px] text-text">
                  <GainValue s={s} />
                </span>
              </div>
              <p className="mt-2.5 line-clamp-3 text-[14.5px] font-medium leading-snug text-text">
                {s.lineage}
              </p>
              {stageText(s) && (
                <p className="mt-1.5 text-[12.5px] leading-snug text-muted">
                  {stageText(s)}
                </p>
              )}
              {s.outcome?.summary && (
                <p className="mt-1.5 line-clamp-2 text-[12.5px] leading-snug text-muted">
                  {s.outcome.summary}
                </p>
              )}
              <p className="num mt-3 flex flex-wrap gap-x-3 gap-y-1 font-mono text-[11.5px] text-faint">
                <MinerId uid={s.uid} hotkey={s.hotkey} />
                <span>
                  {s.run_time
                    ? `ran ${runSpan(s.run_time.seconds)}${s.run_time.running ? " so far" : ""}`
                    : "not started"}
                </span>
                <span>
                  <TimeAgo at={s.updated_at} />
                </span>
              </p>
            </Link>
          </li>
        ))}
      </ul>

      {/* wider screens: the table */}
      <div
        className="hidden min-w-0 rounded-[var(--radius-card)] border border-line bg-surface px-6 pb-3 pt-2 md:block"
        style={{ boxShadow: "var(--shadow)" }}
      >
        <Table
          head={[
            "Submission",
            "Miner",
            "Status",
            "Run time",
            "Gain",
            "Updated",
          ]}
          minWidth={900}
        >
          {items.map((s) => (
            <tr key={s.submission_id}>
              <Td>
                <Link
                  href={`/submissions/${s.submission_id}`}
                  className="group block"
                >
                  <span className="line-clamp-2 max-w-[360px] font-medium leading-snug text-text group-hover:underline">
                    {s.lineage}
                  </span>
                  <span className="num mt-0.5 block font-mono text-[11.5px] text-faint">
                    {s.submission_id}
                  </span>
                </Link>
              </Td>
              <Td className="whitespace-nowrap">
                <MinerLink uid={s.uid} hotkey={s.hotkey} />
              </Td>
              <Td>
                <StatePill state={s.state} label={s.state_label} />
                {(stageText(s) ?? s.outcome?.summary) && (
                  <span
                    className="mt-1.5 block max-w-[340px] text-[12.5px] leading-snug text-muted"
                    title={s.outcome?.summary}
                  >
                    {stageText(s) ?? s.outcome?.summary}
                  </span>
                )}
              </Td>
              <Td className="text-[13px]">
                <RunTimeCell run={s.run_time ?? null} />
              </Td>
              <Td className="num whitespace-nowrap font-mono text-[13px]">
                <GainValue s={s} />
              </Td>
              <Td className="whitespace-nowrap text-[13px] text-muted">
                <TimeAgo at={s.updated_at} />
              </Td>
            </tr>
          ))}
        </Table>
      </div>
    </>
  );
}

/** How long a submission has run on GPU workers: the total, then each stage on its own line. */
function RunTimeCell({ run }: { run: RunTime }) {
  if (!run) return <span className="text-faint">not started</span>;
  return (
    <div className="whitespace-nowrap">
      <span
        className={
          "num font-mono " + (run.running ? "text-accent" : "text-text")
        }
      >
        {runSpan(run.seconds)}
      </span>
      {run.running && <span className="ml-1.5 text-accent">so far</span>}
      {run.stages.map((st, i) => (
        <span key={i} className="mt-0.5 block text-[12px] text-muted">
          {STAGE_NAMES[st.stage] ?? st.stage} {runSpan(st.seconds)}
          {st.running ? " (running)" : ""}
        </span>
      ))}
    </div>
  );
}

/* ------------------------------------------------------------------ queue */

function QueueTab({
  inQueue,
  waitingList,
}: {
  inQueue: QueueItem[];
  waitingList: QueueItem[];
}) {
  return (
    <div className="grid items-start gap-5 lg:grid-cols-[1.6fr_1fr]">
      <Card
        eyebrow="Order of work"
        title={
          inQueue.length === 0
            ? "The queue is empty"
            : `${inQueue.length} in the queue`
        }
      >
        {inQueue.length === 0 ? (
          <p className="py-3 text-[14px] text-muted">
            A new submission joins here when it passes the free checks.
          </p>
        ) : (
          <ol className="divide-y divide-line">
            {inQueue.map((it, i) => {
              const onGpu = it.current_stage?.status === "leased";
              return (
                <li
                  key={it.submission_id}
                  className="flex items-start gap-4 py-3.5"
                >
                  <span className="num w-7 shrink-0 pt-0.5 font-mono text-[20px] leading-none text-accent-ink">
                    {i + 1}
                  </span>
                  <div className="min-w-0 flex-1">
                    <div className="flex flex-wrap items-center gap-2">
                      <Link
                        href={`/submissions/${it.submission_id}`}
                        className="font-medium text-text hover:underline"
                      >
                        {it.lineage}
                      </Link>
                      {onGpu && (
                        <Pill tone="accent" dot>
                          on a GPU now
                        </Pill>
                      )}
                    </div>
                    <p className="num mt-0.5 font-mono text-[11.5px] text-faint">
                      <MinerId uid={it.uid} hotkey={it.hotkey} /> · admitted at{" "}
                      {admissionKey(it.admission_key)}
                    </p>
                    {it.current_stage?.progress_label && (
                      <p className="mt-1 text-[12.5px] leading-snug text-muted">
                        {it.current_stage.progress_label}
                      </p>
                    )}
                  </div>
                  <div className="hidden shrink-0 sm:block">
                    <StatePill state={it.state} label={it.state_label} />
                  </div>
                </li>
              );
            })}
          </ol>
        )}
      </Card>
      <Card
        eyebrow="Waiting list"
        title="Free, waiting for capacity"
        subtitle="When capacity frees up, the oldest waiting submission is invited to join the queue."
      >
        {waitingList.length === 0 ? (
          <p className="py-3 text-[14px] text-muted">Nobody is waiting.</p>
        ) : (
          <ol className="divide-y divide-line">
            {waitingList.map((it, i) => (
              <li
                key={it.submission_id}
                className="flex items-center gap-3 py-3"
              >
                <span className="num w-6 shrink-0 font-mono text-[14px] text-faint">
                  {i + 1}
                </span>
                <Link
                  href={`/submissions/${it.submission_id}`}
                  className="min-w-0 flex-1 truncate text-[14px] text-text hover:underline"
                >
                  {it.lineage}
                </Link>
                <StatePill state={it.state} label={it.state_label} />
              </li>
            ))}
          </ol>
        )}
      </Card>
    </div>
  );
}

/* ------------------------------------------------------------------ kings, rejections, miners */

function KingsTab({ data, kings }: { data: Dashboard; kings: King[] }) {
  const c = data.champion;
  const anyKing = kings.some((k) => k.author);
  return (
    <Card flush>
      {!anyKing && (
        <p className="border-b border-line px-6 pb-4 pt-2 text-[14px] text-muted">
          No miner holds a king slot yet, so the whole miner allocation is
          burned until a challenger beats the baseline.
        </p>
      )}
      <div className="px-6 pb-3 pt-2">
        <Table
          head={["Slot", "King", "Version", "Share", "Status"]}
          minWidth={420}
        >
          {kings.map((k) => (
            <tr key={k.slot}>
              <Td className="whitespace-nowrap font-mono text-[13px]">
                King #{k.slot}
              </Td>
              <Td>
                {k.author ? (
                  <MinerId uid={k.author_uid} hotkey={k.author} />
                ) : (
                  <span className="text-muted">empty</span>
                )}
              </Td>
              <Td className="num font-mono text-[13px]">{k.version ?? "—"}</Td>
              <Td className="num font-mono text-[13px]">
                {(k.share_bp / 100).toFixed(0)}%
              </Td>
              <Td>
                <Pill
                  tone={
                    k.eligible
                      ? "ok"
                      : k.author || !kings[0]?.author
                        ? "warn"
                        : "neutral"
                  }
                >
                  {k.eligible
                    ? "earns"
                    : k.author
                      ? "ineligible · burned"
                      : kings[0]?.author
                        ? "empty · to King #1"
                        : "empty · burned"}
                </Pill>
              </Td>
            </tr>
          ))}
        </Table>
      </div>
      {c.measured_against_milli_rps ? (
        <p className="border-t border-line px-6 py-4 text-[12.5px] leading-relaxed text-muted">
          The champion&apos;s gain is{" "}
          {(c.readings?.length ?? 0) > 1
            ? `the average of ${c.readings!.map((r) => rps(r.reading_milli_rps)).join(" and ")}`
            : rps(c.reading_milli_rps)}{" "}
          against {rps(c.measured_against_milli_rps)}, the previous
          champion&apos;s fixed score on{" "}
          <span className="font-mono">{c.measured_on_worker}</span>. Each worker
          measures capacity for itself, so its capacity above has a different
          baseline.
        </p>
      ) : null}
    </Card>
  );
}

function MinersTab({ miners, empty }: { miners: Miner[]; empty: string }) {
  if (miners.length === 0)
    return (
      <div className="rounded-[var(--radius-card)] border border-dashed border-line-strong bg-surface/50 px-6 py-10 text-center text-[14px] text-muted">
        {empty}
      </div>
    );
  return (
    <Card flush>
      <div className="px-6 pb-3 pt-2">
        <Table
          head={["Miner", "Sent", "Won", "Rejected", "Best gain"]}
          minWidth={420}
        >
          {miners.map((m) => (
            <tr key={m.hotkey ?? "unknown"}>
              <Td className="whitespace-nowrap">
                <span className="inline-flex items-center gap-2">
                  <MinerLink uid={m.uid} hotkey={m.hotkey} />
                  {(m.king_slots ?? (m.is_champion ? [1] : [])).map((s) => (
                    <Pill key={s} tone="ok" dot>
                      king #{s}
                    </Pill>
                  ))}
                </span>
              </Td>
              <Td className="num font-mono text-[13px]">{m.submissions}</Td>
              <Td className="num font-mono text-[13px] text-ok">
                {m.promoted}
              </Td>
              <Td className="num font-mono text-[13px] text-danger">
                {m.rejected}
              </Td>
              <Td className="num font-mono text-[13px]">
                {gainOrBelow(m.best_bound_gain_ppm, m.best_gain_below_ppm)}
              </Td>
            </tr>
          ))}
        </Table>
      </div>
    </Card>
  );
}
