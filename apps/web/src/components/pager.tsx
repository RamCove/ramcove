import { dashboardHref, type ListParams } from "@/lib/lists";
import clsx from "clsx";
import Link from "next/link";

/** Which page numbers to show: the first, the last, and two either side of the current one. */
function pageNumbers(page: number, pages: number): (number | "gap")[] {
  const keep = new Set([
    1,
    pages,
    page - 2,
    page - 1,
    page,
    page + 1,
    page + 2,
  ]);
  const out: (number | "gap")[] = [];
  for (let n = 1; n <= pages; n++) {
    if (keep.has(n)) out.push(n);
    else if (out[out.length - 1] !== "gap") out.push("gap");
  }
  return out;
}

const fmt = (n: number) => n.toLocaleString("en-US");

/** "Showing 26–50 of 1,234 submissions", or how many match a search, with a way back to the full list. */
export function ListSummary({
  tab,
  current,
  total,
  page,
  noun,
  partial,
}: {
  tab: string;
  current: ListParams;
  total: number;
  page: number;
  noun: [string, string];
  partial?: boolean;
}) {
  // only All submissions has a status filter; the other tabs are one status each, which is not a filter to undo
  const filtered = !!current.q || (tab === "all" && current.status !== "all");
  const first = total === 0 ? 0 : (page - 1) * current.size + 1;
  const last = Math.min(total, page * current.size);
  const word = total === 1 ? noun[0] : noun[1];
  return (
    <p className="text-[13px] text-muted">
      {current.q ? (
        <>
          <span className="num font-medium text-text">{fmt(total)}</span> {word}{" "}
          match{total === 1 ? "es" : ""}{" "}
          <span className="font-medium text-text">“{current.q}”</span>
        </>
      ) : (
        <>
          <span className="num font-medium text-text">{fmt(total)}</span> {word}
        </>
      )}
      {total > current.size && (
        <>
          {" "}
          · showing{" "}
          <span className="num">
            {fmt(first)}–{fmt(last)}
          </span>
        </>
      )}
      {filtered && (
        <>
          {" "}
          ·{" "}
          <Link
            href={dashboardHref(tab, {
              sort: current.sort,
              size: current.size,
            })}
            scroll={false}
            className="font-medium text-accent-ink hover:underline"
          >
            Show all
          </Link>
        </>
      )}
      {partial && <> · searching the latest {noun[1]} only</>}
    </p>
  );
}

/** Page links under a list. Each keeps the search, filter and sort, and brings the list's top into view. */
export function Pager({
  tab,
  current,
  page,
  pages,
}: {
  tab: string;
  current: ListParams;
  page: number;
  pages: number;
}) {
  if (pages <= 1) return null;
  const href = (n: number) =>
    `${dashboardHref(tab, current, { page: n })}#submissions`;
  const box =
    "num inline-flex h-9 min-w-9 items-center justify-center rounded-[var(--radius-sm)] border px-3 font-mono text-[13px] transition-colors";
  const idle =
    "border-line bg-surface text-text hover:border-text/40 hover:bg-surface-2";
  const off =
    "pointer-events-none border-line bg-surface text-faint opacity-60";
  return (
    <nav
      aria-label="Pages"
      className="flex flex-wrap items-center justify-center gap-1.5 pt-1"
    >
      <Link
        href={href(page - 1)}
        aria-disabled={page === 1}
        tabIndex={page === 1 ? -1 : undefined}
        className={clsx(box, "font-sans", page === 1 ? off : idle)}
      >
        ← Previous
      </Link>
      {pageNumbers(page, pages).map((n, i) =>
        n === "gap" ? (
          <span key={`gap${i}`} aria-hidden className="px-1 text-faint">
            …
          </span>
        ) : (
          <Link
            key={n}
            href={href(n)}
            aria-current={n === page ? "page" : undefined}
            aria-label={`Page ${n}`}
            className={clsx(
              box,
              n === page ? "border-accent bg-accent text-on-accent" : idle,
            )}
          >
            {n}
          </Link>
        ),
      )}
      <Link
        href={href(page + 1)}
        aria-disabled={page === pages}
        tabIndex={page === pages ? -1 : undefined}
        className={clsx(box, "font-sans", page === pages ? off : idle)}
      >
        Next →
      </Link>
    </nav>
  );
}
