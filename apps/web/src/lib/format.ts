/** Display helpers. Units and their meaning are always shown; percentages never hide their basis. */

export const RAO_PER_TAO = 1_000_000_000;

export function tao(rao: number | null | undefined, places = 4): string {
  if (rao === null || rao === undefined) return "—";
  const sign = rao < 0 ? "-" : "";
  const abs = Math.abs(rao);
  const whole = Math.floor(abs / RAO_PER_TAO);
  const frac = String(abs % RAO_PER_TAO).padStart(9, "0").slice(0, places);
  return `${sign}${whole}.${frac}`;
}

export function usd(cents: number | null | undefined): string {
  if (cents === null || cents === undefined) return "—";
  return `$${(cents / 100).toFixed(2)}`;
}

/** The gain stored when a challenger fails its first speed run, at the champion's own score, and the one
 *  run a step below as well: no rate is measured, so the challenger is recorded as 0 req/s (-100%). It
 *  means "below the champion", not "serves nothing". (Passing the step below gives a measured gain, ~-3%.) */
export const BELOW_CHAMPION_PPM = -1_000_000;

/** parts-per-million gain -> "+12.4%" (or "below champion", see BELOW_CHAMPION_PPM) */
export function gain(ppm: number | null | undefined, digits = 1): string {
  if (ppm === null || ppm === undefined) return "—";
  if (ppm <= BELOW_CHAMPION_PPM) return "below champion";
  const pct = ppm / 10_000;
  return `${pct >= 0 ? "+" : ""}${pct.toFixed(digits)}%`;
}

/** A gain, or, for a challenger whose every speed run missed, its bound: "< -2.9%" (its gain is below the one
 *  the lowest rate it was tried at stands for). "below champion" only when even that bound is unknown. */
export function gainOrBelow(
  ppm: number | null | undefined,
  belowPpm: number | null | undefined,
): string {
  if (
    ppm !== null &&
    ppm !== undefined &&
    ppm <= BELOW_CHAMPION_PPM &&
    belowPpm !== null &&
    belowPpm !== undefined
  )
    return `< ${gain(belowPpm)}`;
  return gain(ppm);
}

/** milli requests per second -> "1.250 req/s" */
export function rps(milli: number | null | undefined, digits = 3): string {
  if (!milli) return "—";
  return `${(milli / 1000).toFixed(digits)} req/s`;
}

export function centiHours(centi: number | null | undefined): string {
  if (centi === null || centi === undefined) return "—";
  return `${(centi / 100).toFixed(2)} GPU-h`;
}

export function when(value: string | null | undefined): string {
  if (!value) return "—";
  const d = new Date(value);
  if (Number.isNaN(d.getTime())) return "—";
  return d.toISOString().replace("T", " ").slice(0, 19) + " UTC";
}

export function ago(value: string | null | undefined): string {
  if (!value) return "—";
  const then = new Date(value).getTime();
  if (Number.isNaN(then)) return "—";
  const secs = Math.round((Date.now() - then) / 1000);
  if (secs < 0) return `in ${humanDuration(-secs)}`;
  if (secs < 45) return "just now";
  return `${humanDuration(secs)} ago`;
}

/** How long something ran: "45 s", "12 min", "1 h 54 min". */
export function runSpan(seconds: number): string {
  const s = Math.max(0, Math.round(seconds));
  if (s < 60) return `${s} s`;
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  return h ? `${h} h ${String(m).padStart(2, "0")} min` : `${m} min`;
}

/** "19:58" in UTC, for a time shown next to its "UTC" label. */
export function utcClock(value: string | null | undefined): string {
  if (!value) return "—";
  const d = new Date(value);
  return Number.isNaN(d.getTime()) ? "—" : d.toISOString().slice(11, 16);
}

export function humanDuration(secs: number): string {
  if (secs < 90) return `${Math.round(secs)} s`;
  if (secs < 5400) return `${Math.round(secs / 60)} min`;
  if (secs < 172800) return `${Math.round(secs / 3600)} h`;
  return `${Math.round(secs / 86400)} days`;
}

export function shortHash(hash: string | null | undefined, head = 8): string {
  if (!hash) return "—";
  const clean = hash.startsWith("0x") ? hash.slice(2) : hash;
  return `${clean.slice(0, head)}…${clean.slice(-4)}`;
}

export function admissionKey(key: [number, number] | null | undefined): string {
  return key ? `block ${key[0]} · #${key[1]}` : "not admitted";
}
