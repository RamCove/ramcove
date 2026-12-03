/** The dashboard's searchable lists: their filters, sorts and page sizes, the URL that carries them, and a local
 *  fallback that pages through the dashboard's own rows when the list endpoints cannot be reached (the public
 *  preview snapshot, or an API that predates them). */

export type ListPage<T> = {
  items: T[];
  total: number;
  page: number;
  pages: number;
  size: number;
  q: string;
  sort: string;
  status?: string;
  /** true when the page was cut from the dashboard's latest rows rather than read from the full list */
  partial?: boolean;
};

export const STATUS_OPTIONS = [
  { value: "all", label: "All statuses" },
  { value: "queued", label: "In the queue" },
  { value: "screening", label: "Screening" },
  { value: "evaluating", label: "Evaluating" },
  { value: "king", label: "Kings" },
  { value: "rejected", label: "Rejected" },
  { value: "closed", label: "Closed" },
] as const;

export const SORT_OPTIONS = [
  { value: "updated", label: "Latest activity" },
  { value: "newest", label: "Newest first" },
  { value: "oldest", label: "Oldest first" },
  { value: "gain", label: "Highest gain" },
] as const;

export const MINER_SORT_OPTIONS = [
  { value: "rank", label: "Rank" },
  { value: "sent", label: "Most submissions" },
  { value: "won", label: "Most wins" },
  { value: "gain", label: "Best gain" },
] as const;

export const PAGE_SIZES = [25, 50, 100] as const;
export const DEFAULT_SIZE = 25;

/** The states each status filter covers; mirrors the API. In review and held results share "evaluating". */
export const STATUS_STATES: Record<string, string[]> = {
  queued: ["preflight_passed", "waitlisted", "invited", "admitted"],
  screening: ["screening"],
  evaluating: [
    "eval_queued",
    "evaluating",
    "reproduce_queued",
    "reproducing",
    "in_review",
    "result_held",
    "ready_for_promotion",
  ],
  king: ["promoted"],
  rejected: [
    "not_promoted",
    "rejected_preflight",
    "rejected_screen",
    "review_rejected",
    "expired_unregistered",
  ],
  closed: ["withdrawn", "operator_failed", "rolled_back"],
};

export type ListParams = {
  q: string;
  status: string;
  sort: string;
  page: number;
  size: number;
};

function one(v: string | string[] | undefined): string {
  return (Array.isArray(v) ? v[0] : v) ?? "";
}

/** The list settings in a URL, with anything unknown replaced by its default. */
export function readListParams(
  sp: Record<string, string | string[] | undefined>,
  sorts: readonly { value: string }[] = SORT_OPTIONS,
): ListParams {
  const status = one(sp.status);
  const sort = one(sp.sort);
  const size = Number(one(sp.size));
  const page = Number(one(sp.page));
  return {
    q: one(sp.q).trim().slice(0, 120),
    status: STATUS_OPTIONS.some((o) => o.value === status) ? status : "all",
    sort: sorts.some((o) => o.value === sort) ? sort : sorts[0].value,
    page: Number.isInteger(page) && page > 0 ? page : 1,
    size: (PAGE_SIZES as readonly number[]).includes(size)
      ? size
      : DEFAULT_SIZE,
  };
}

/** A dashboard URL with some list settings changed; defaults are left out so links stay short. */
export function dashboardHref(
  tab: string,
  current: Partial<ListParams>,
  change: Partial<ListParams> = {},
): string {
  const p = { ...current, ...change };
  const q = new URLSearchParams({ tab });
  if (p.q) q.set("q", p.q);
  if (p.status && p.status !== "all") q.set("status", p.status);
  if (p.sort && p.sort !== "updated" && p.sort !== "rank")
    q.set("sort", p.sort);
  if (p.size && p.size !== DEFAULT_SIZE) q.set("size", String(p.size));
  if (p.page && p.page > 1) q.set("page", String(p.page));
  return `/dashboard?${q}`;
}

/** The query string the list endpoints take. */
export function apiQuery(p: ListParams, status?: string): string {
  const q = new URLSearchParams({
    q: p.q,
    sort: p.sort,
    page: String(p.page),
    size: String(p.size),
  });
  if (status) q.set("status", status);
  return q.toString();
}

/** How a miner is searched for from a link: by UID when registered, else by the masked hotkey. */
export function minerQuery(
  uid: number | null | undefined,
  hotkey: string | null,
): string {
  return uid != null ? `uid ${uid}` : (hotkey ?? "");
}

// ----------------------------------------------------------------- local fallback

type Searchable = {
  hotkey: string | null;
  uid?: number | null;
  submission_id?: string;
  lineage?: string;
};

function matches(row: Searchable, q: string): boolean {
  if (!q) return true;
  const uid = /^(?:uid\s*[:#]?\s*|#)(\d{1,5})$/i.exec(q);
  if (uid) return row.uid === Number(uid[1]);
  const masked = /^(\w{2,})\s*(?:…|\.{2,3})\s*(\w{2,})$/.exec(q);
  const hk = row.hotkey ?? "";
  if (masked) return hk.startsWith(masked[1]) && hk.endsWith(masked[2]);
  const t = q.toLowerCase();
  // rows here carry masked hotkeys (first six and last four characters): a full key matches on both ends
  const byHotkey =
    q.length >= 40
      ? hk.startsWith(q.slice(0, 6)) && hk.endsWith(q.slice(-4))
      : q.length >= 3 && hk.startsWith(q.slice(0, 6));
  return (
    (row.submission_id ?? "").toLowerCase().includes(t) ||
    (row.lineage ?? "").toLowerCase().includes(t) ||
    byHotkey ||
    (/^\d+$/.test(q) && row.uid === Number(q))
  );
}

function cut<T>(
  rows: T[],
  p: ListParams,
  extra: Partial<ListPage<T>> = {},
): ListPage<T> {
  const pages = Math.max(1, Math.ceil(rows.length / p.size));
  const page = Math.min(p.page, pages);
  return {
    items: rows.slice((page - 1) * p.size, page * p.size),
    total: rows.length,
    page,
    pages,
    size: p.size,
    q: p.q,
    sort: p.sort,
    partial: true,
    ...extra,
  };
}

type LocalItem = Searchable & {
  submission_id: string;
  lineage: string;
  state: string;
  bound_gain_ppm: number | null;
  first_gain_ppm: number | null;
  created_at: string;
  updated_at: string;
};

export function localSubmissions<T extends LocalItem>(
  items: T[],
  p: ListParams,
  status: string,
): ListPage<T> {
  const states = STATUS_STATES[status];
  const rows = items.filter(
    (i) => (!states || states.includes(i.state)) && matches(i, p.q),
  );
  const gainOf = (i: T) => i.bound_gain_ppm ?? i.first_gain_ppm;
  const by = {
    updated: (a: T, b: T) => b.updated_at.localeCompare(a.updated_at),
    newest: (a: T, b: T) => b.created_at.localeCompare(a.created_at),
    oldest: (a: T, b: T) => a.created_at.localeCompare(b.created_at),
    gain: (a: T, b: T) => (gainOf(b) ?? -Infinity) - (gainOf(a) ?? -Infinity),
  }[p.sort as "updated"];
  return cut([...rows].sort(by ?? (() => 0)), p, { status });
}

type LocalMiner = Searchable & {
  submissions: number;
  promoted: number;
  best_bound_gain_ppm: number | null;
};

export function localMiners<T extends LocalMiner>(
  miners: T[],
  p: ListParams,
): ListPage<T> {
  const rows = miners.filter((m) => matches(m, p.q));
  const key = {
    sent: (m: T) => m.submissions,
    won: (m: T) => m.promoted,
    gain: (m: T) => m.best_bound_gain_ppm ?? -Infinity,
  }[p.sort as "sent"];
  return cut(key ? [...rows].sort((a, b) => key(b) - key(a)) : rows, p);
}
