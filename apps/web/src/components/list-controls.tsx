"use client";

import { dashboardHref, PAGE_SIZES, type ListParams } from "@/lib/lists";
import clsx from "clsx";
import { useRouter } from "next/navigation";
import { useEffect, useId, useRef, useState, useTransition } from "react";

type Option = { readonly value: string; readonly label: string };

const field =
  "h-10 rounded-[var(--radius-sm)] border border-line-strong bg-surface text-[14px] text-text transition-colors hover:border-text/40 focus:border-accent focus:outline-none";

/** Search, filter, sort and page size for one dashboard list. Every change goes into the URL (so a search can
 *  be shared or bookmarked) and starts again at page 1; typing searches after a short pause. */
export function ListToolbar({
  tab,
  current,
  placeholder,
  statusOptions,
  sortOptions,
}: {
  tab: string;
  current: ListParams;
  placeholder: string;
  statusOptions?: readonly Option[];
  sortOptions: readonly Option[];
}) {
  const router = useRouter();
  const [pending, startTransition] = useTransition();
  const [q, setQ] = useState(current.q);
  // a search set from elsewhere (a link to a miner's submissions, the back button) replaces what is typed here,
  // but never the value this box itself just sent while the user keeps typing
  const [seen, setSeen] = useState(current.q);
  const [sent, setSent] = useState<string | null>(null);
  if (current.q !== seen) {
    setSeen(current.q);
    if (current.q !== sent) setQ(current.q);
  }
  const timer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  useEffect(() => () => clearTimeout(timer.current), []);
  // changes sent but not on the page yet: a second change made before the first arrives builds on it, so a
  // cleared search does not come back when a filter is changed right after
  const inFlight = useRef<Partial<ListParams>>({});
  useEffect(() => {
    inFlight.current = {};
  }, [current.q, current.status, current.sort, current.size, current.page]);
  const ids = { q: useId(), status: useId(), sort: useId(), size: useId() };

  function go(change: Partial<ListParams>) {
    if (change.q !== undefined) setSent(change.q);
    inFlight.current = { ...inFlight.current, ...change };
    const href = dashboardHref(tab, { ...current, ...inFlight.current }, { page: 1 });
    startTransition(() => router.replace(href, { scroll: false }));
  }
  function type(value: string) {
    setQ(value);
    clearTimeout(timer.current);
    timer.current = setTimeout(() => go({ q: value.trim() }), 350);
  }
  function now() {
    clearTimeout(timer.current);
    go({ q: q.trim() });
  }

  return (
    <form
      role="search"
      className="flex flex-col gap-2.5 sm:flex-row sm:flex-wrap sm:items-center"
      onSubmit={(e) => {
        e.preventDefault();
        now();
      }}
    >
      <div className="relative min-w-0 flex-1 sm:min-w-[260px]">
        <label htmlFor={ids.q} className="sr-only">
          Search
        </label>
        <svg
          aria-hidden
          viewBox="0 0 20 20"
          className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-faint"
          fill="none"
          stroke="currentColor"
          strokeWidth="2"
          strokeLinecap="round"
        >
          <circle cx="8.5" cy="8.5" r="5.5" />
          <path d="m13 13 4 4" />
        </svg>
        <input
          id={ids.q}
          type="search"
          value={q}
          onChange={(e) => type(e.target.value)}
          placeholder={placeholder}
          maxLength={120}
          autoComplete="off"
          spellCheck={false}
          enterKeyHint="search"
          className={clsx(
            field,
            "w-full pl-9 pr-9 placeholder:text-faint [&::-webkit-search-cancel-button]:hidden",
          )}
        />
        {pending ? (
          <span
            aria-hidden
            className="absolute right-3 top-1/2 h-3.5 w-3.5 -translate-y-1/2 animate-spin rounded-full border-2 border-faint border-t-transparent"
          />
        ) : (
          q && (
            <button
              type="button"
              aria-label="Clear the search"
              onClick={() => {
                setQ("");
                clearTimeout(timer.current);
                go({ q: "" });
              }}
              className="absolute right-2 top-1/2 flex h-6 w-6 -translate-y-1/2 items-center justify-center rounded-full text-faint hover:bg-surface-2 hover:text-text"
            >
              <svg
                aria-hidden
                viewBox="0 0 16 16"
                className="h-3 w-3"
                stroke="currentColor"
                strokeWidth="2"
                strokeLinecap="round"
              >
                <path d="M4 4l8 8M12 4l-8 8" />
              </svg>
            </button>
          )
        )}
      </div>
      <div className="flex flex-wrap items-center gap-2.5">
        {statusOptions && (
          <Select
            id={ids.status}
            label="Status"
            value={current.status}
            options={statusOptions}
            onChange={(status) => go({ status })}
          />
        )}
        <Select
          id={ids.sort}
          label="Sort"
          value={current.sort}
          options={sortOptions}
          onChange={(sort) => go({ sort })}
        />
        <Select
          id={ids.size}
          label="Rows"
          value={String(current.size)}
          options={PAGE_SIZES.map((n) => ({
            value: String(n),
            label: `${n} per page`,
          }))}
          onChange={(size) => go({ size: Number(size) })}
        />
      </div>
    </form>
  );
}

function Select({
  id,
  label,
  value,
  options,
  onChange,
}: {
  id: string;
  label: string;
  value: string;
  options: readonly Option[];
  onChange: (v: string) => void;
}) {
  return (
    <div className="relative">
      <label htmlFor={id} className="sr-only">
        {label}
      </label>
      <select
        id={id}
        value={value}
        onChange={(e) => onChange(e.target.value)}
        className={clsx(field, "cursor-pointer appearance-none py-0 pl-3 pr-8")}
      >
        {options.map((o) => (
          <option key={o.value} value={o.value}>
            {o.label}
          </option>
        ))}
      </select>
      <svg
        aria-hidden
        viewBox="0 0 16 16"
        className="pointer-events-none absolute right-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-muted"
        fill="none"
        stroke="currentColor"
        strokeWidth="2"
        strokeLinecap="round"
        strokeLinejoin="round"
      >
        <path d="m4 6 4 4 4-4" />
      </svg>
    </div>
  );
}
