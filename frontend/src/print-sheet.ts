import type { DayScheduleEvent, WeekScheduleDay } from "./api";

/** Which language(s) the printed sheet uses. */
export type PrintLanguage = "en" | "yi" | "both";

export const PRINT_LANGUAGE_LABELS: Record<PrintLanguage, string> = {
  en: "English",
  yi: "אידיש",
  both: "English + אידיש",
};

const YIDDISH_WEEKDAYS = [
  "זונטאג",
  "מאנטאג",
  "דינסטאג",
  "מיטוואך",
  "דאנערשטאג",
  "פרייטאג",
  "שבת קודש",
];

const YI = {
  title: "פלאן פאר די וואך",
  dayTitle: "פלאן פאר דעם טאג",
  parsha: "פרשת",
  on: "אן",
  off: "אויס",
  schedule: "פלאן",
  devices: "מכשירים",
  nothing: "גארנישט באשטימט",
  skipped: "איבערגעהיפט",
  changed: "געטוישט",
  nextDay: "ווייטער טאג",
  printed: "געדרוקט",
} as const;

const EN = {
  title: "Weekly schedule",
  dayTitle: "Daily schedule",
  parsha: "Parshas",
  on: "On",
  off: "Off",
  schedule: "Schedule",
  devices: "Devices",
  nothing: "Nothing scheduled",
  skipped: "Skipped",
  changed: "Changed",
  nextDay: "next day",
  printed: "Printed",
} as const;

type Label = keyof typeof EN;

/** The Scheduler+ mark (assets/icon.svg), used when the site has no logo of its own. */
const SCHEDULER_PLUS_MARK = `<svg class="mark" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 60 60" role="img" aria-label="Scheduler+">
  <rect x="9" y="13" width="34" height="14" rx="7" fill="#FFFFFF" stroke="#14181F" stroke-width="4"/>
  <circle cx="37" cy="20" r="8.5" fill="#14181F"/>
  <rect x="9" y="31" width="34" height="14" rx="7" fill="#FFFFFF" stroke="#14181F" stroke-width="4"/>
  <circle cx="15" cy="38" r="8.5" fill="#14181F"/>
  <circle cx="47" cy="47" r="12" fill="#F2A93B" stroke="#FFFFFF" stroke-width="3.5"/>
  <line x1="41" y1="47" x2="53" y2="47" stroke="#FFFFFF" stroke-width="3" stroke-linecap="round"/>
  <line x1="47" y1="41" x2="47" y2="53" stroke="#FFFFFF" stroke-width="3" stroke-linecap="round"/>
</svg>`;

export interface PrintOptions {
  /** The site's own logo as a data URL; the Scheduler+ mark is used without one. */
  logo?: string | null;
}

function logoHtml(logo: string | null | undefined): string {
  if (logo && /^data:image\/(png|jpeg);base64,[A-Za-z0-9+/]+={0,2}$/.test(logo)) {
    return `<img class="logo" src="${logo}" alt="">`;
  }
  return `<div class="brand">${SCHEDULER_PLUS_MARK}<span>${ltr("Scheduler+")}</span></div>`;
}

export function escapeHtml(value: string): string {
  return value
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function localDateIso(date: Date): string {
  const month = String(date.getMonth() + 1).padStart(2, "0");
  const day = String(date.getDate()).padStart(2, "0");
  return `${date.getFullYear()}-${month}-${day}`;
}

function parseDay(iso: string): Date {
  return new Date(`${iso}T00:00:00`);
}

function time(iso: string): string {
  return new Date(iso).toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" });
}

/** Text kept left-to-right inside a right-to-left (Yiddish) page. */
function ltr(text: string): string {
  return `<bdi dir="ltr">${escapeHtml(text)}</bdi>`;
}

/** Text in English, Yiddish, or both (English first, Yiddish after). */
function bilingual(lang: PrintLanguage, en: string, yi: string): string {
  if (lang === "en") return escapeHtml(en);
  if (lang === "yi") return `<span dir="rtl">${escapeHtml(yi)}</span>`;
  return `${escapeHtml(en)} <span class="yi" dir="rtl">${escapeHtml(yi)}</span>`;
}

function label(lang: PrintLanguage, key: Label): string {
  return bilingual(lang, EN[key], YI[key]);
}

/** One side's cell: the time it runs, what it was moved from, or "—". */
function sideCell(
  actual: string | null,
  planned: string | null | undefined,
  enabled: boolean | undefined,
  dayIso: string,
): string {
  const nextDay = (iso: string) =>
    localDateIso(new Date(iso)) > dayIso
      ? `<sup class="plus" title="${escapeHtml(EN.nextDay)}">${ltr("+1")}</sup>`
      : "";
  if (actual) {
    const moved =
      planned && planned !== actual
        ? `<div class="was"><s>${ltr(time(planned))}</s></div>`
        : "";
    return `<span class="t">${ltr(time(actual))}</span>${nextDay(actual)}${moved}`;
  }
  if (planned && enabled !== false) {
    return `<s class="cancelled">${ltr(time(planned))}</s>`;
  }
  return `<span class="dash">—</span>`;
}

function eventStatus(event: DayScheduleEvent): "skipped" | "changed" | null {
  if (!event.on_at && !event.off_at) return "skipped";
  const moved =
    (event.on_at && event.planned_on_at && event.on_at !== event.planned_on_at) ||
    (event.off_at && event.planned_off_at && event.off_at !== event.planned_off_at);
  return moved || (event.edits && Object.keys(event.edits).length) ? "changed" : null;
}

function sortKey(event: DayScheduleEvent): string {
  return event.on_at ?? event.off_at ?? event.planned_on_at ?? event.planned_off_at ?? "";
}

function calendarNotes(day: WeekScheduleDay, lang: PrintLanguage): string[] {
  const calendar = day.calendar;
  return [
    ...(calendar?.holidays ?? []).map((h) => bilingual(lang, h.en, h.he)),
    ...(calendar?.parsha
      ? [
          bilingual(
            lang,
            `${EN.parsha} ${calendar.parsha.en}`,
            `${YI.parsha} ${calendar.parsha.he}`,
          ),
        ]
      : []),
  ];
}

function renderRow(
  event: DayScheduleEvent,
  dayIso: string,
  lang: PrintLanguage,
  entityName: (id: string) => string,
): string {
  const status = eventStatus(event);
  const tag = status
    ? `<span class="tag tag-${status}">${label(lang, status)}</span>`
    : "";
  const devices = event.entities.map((id) => `<bdi>${escapeHtml(entityName(id))}</bdi>`).join(", ");
  return `
          <tr class="${status ?? ""}">
            <td class="time">${sideCell(event.on_at, event.planned_on_at, event.on_enabled, dayIso)}</td>
            <td class="time">${sideCell(event.off_at, event.planned_off_at, event.off_enabled, dayIso)}</td>
            <td class="sched">
              <div class="name"><bdi>${escapeHtml(event.schedule_name)}</bdi>${tag}</div>
              <div class="rule"><bdi>${escapeHtml(event.rule_name)}</bdi></div>
            </td>
            <td class="devices">${devices}</td>
          </tr>`;
}

function renderDay(
  day: WeekScheduleDay,
  lang: PrintLanguage,
  entityName: (entityId: string) => string,
  showHeader: boolean,
): string {
  const date = parseDay(day.date);
  const english = date.toLocaleDateString(undefined, {
    weekday: "long",
    month: "long",
    day: "numeric",
  });
  const yiddish = YIDDISH_WEEKDAYS[date.getDay()] ?? "";
  const calendar = day.calendar;
  const hebrewDate = calendar
    ? bilingual(lang, calendar.hebrew_date.en, calendar.hebrew_date.he)
    : "";
  const notes = calendarNotes(day, lang);
  const special = date.getDay() === 6 || Boolean(calendar?.holidays.length);
  const events = [...day.events].sort((a, b) => sortKey(a).localeCompare(sortKey(b)));
  const body = events.length
    ? events.map((event) => renderRow(event, day.date, lang, entityName)).join("")
    : `<tr><td colspan="4" class="empty">${label(lang, "nothing")}</td></tr>`;
  return `
    <section class="day${special ? " special" : ""}">
      ${
        showHeader
          ? `<header class="day-head">
        <div class="day-name">${bilingual(lang, english, yiddish)}</div>
        <div class="hebrew-date">${hebrewDate}</div>
      </header>`
          : ""
      }
      ${showHeader && notes.length ? `<div class="badges">${notes.map((n) => `<span class="badge">${n}</span>`).join("")}</div>` : ""}
      <table>
        <colgroup><col class="c-time"><col class="c-time"><col class="c-sched"><col></colgroup>
        <thead>
          <tr>
            <th>${label(lang, "on")}</th>
            <th>${label(lang, "off")}</th>
            <th>${label(lang, "schedule")}</th>
            <th>${label(lang, "devices")}</th>
          </tr>
        </thead>
        <tbody>${body}
        </tbody>
      </table>
    </section>`;
}

const STYLE = `
  @page { size: auto; margin: 16mm 18mm; }
  * { box-sizing: border-box; }
  html { -webkit-print-color-adjust: exact; print-color-adjust: exact; }
  body {
    font-family: "Segoe UI", system-ui, -apple-system, Roboto, Arial, sans-serif;
    color: #1d2330; margin: 40px auto; max-width: 560px; padding: 0 28px;
    font-size: 12px; line-height: 1.35;
  }
  .yi { margin-inline-start: 6px; font-weight: inherit; }
  .brand { display: flex; align-items: center; gap: 7px; margin-bottom: 10px;
    font-size: 12px; font-weight: 700; letter-spacing: .02em; color: #14181f; }
  .brand .mark { width: 30px; height: 30px; }
  img.logo { display: block; max-height: 52px; max-width: 200px; object-fit: contain; margin-bottom: 10px; }
  .masthead {
    display: flex; justify-content: space-between; align-items: flex-end; gap: 24px;
    padding-bottom: 10px; border-bottom: 3px solid #1f4e79; margin-bottom: 16px;
  }
  h1 { font-size: 22px; margin: 0 0 2px; font-weight: 700; letter-spacing: -.01em; }
  .range { font-size: 13px; color: #4a5468; }
  .mast-side { text-align: end; }
  .mast-side .heb { font-size: 15px; font-weight: 600; }
  .mast-side .sub { color: #4a5468; margin-top: 2px; }
  .day {
    break-inside: avoid; page-break-inside: avoid; margin-bottom: 14px;
    border: 1px solid #d5dbe5; border-radius: 6px; overflow: hidden;
  }
  .day-head {
    display: flex; justify-content: space-between; align-items: baseline; gap: 12px;
    padding: 6px 10px; background: #eef2f8; border-bottom: 1px solid #d5dbe5;
    border-inline-start: 5px solid #1f4e79;
  }
  .day.special .day-head { background: #fbf5e4; border-inline-start-color: #b8892b; }
  .day-name { font-size: 14px; font-weight: 700; }
  .hebrew-date { font-size: 13px; color: #3b4558; font-weight: 600; }
  .badges { display: flex; flex-wrap: wrap; gap: 6px; padding: 6px 10px 0; }
  .badge {
    display: inline-block; padding: 2px 10px; border-radius: 999px; font-size: 11px; font-weight: 600;
    background: #fdf1cf; color: #6b4e0e; border: 1px solid #ecd28a;
  }
  table { width: 100%; border-collapse: collapse; }
  .badges + table { margin-top: 4px; }
  col.c-time { width: 70px; }
  col.c-sched { width: 40%; }
  th {
    text-align: start; font-size: 10px; text-transform: uppercase; letter-spacing: .08em;
    color: #6a7386; font-weight: 700; padding: 5px 10px 4px; border-bottom: 1px solid #d5dbe5;
  }
  td { padding: 5px 10px; vertical-align: top; border-bottom: 1px solid #edf0f5; }
  tbody tr:last-child td { border-bottom: none; }
  tbody tr:nth-child(even) td { background: #f8f9fc; }
  td.time { white-space: nowrap; font-variant-numeric: tabular-nums; }
  td.time .t { font-weight: 700; font-size: 12.5px; }
  .plus { font-size: 9px; font-weight: 700; color: #1f4e79; margin-inline-start: 2px; }
  .was { font-size: 10.5px; color: #8a93a5; }
  .cancelled { color: #9aa2b2; }
  .dash { color: #b3b9c6; }
  .sched .name { font-weight: 700; }
  .sched .rule { color: #5b6476; font-size: 11px; }
  td.devices { color: #3b4558; font-size: 11.5px; }
  td.empty { color: #7a8396; font-style: italic; text-align: center; padding: 14px; }
  tr.skipped .name, tr.skipped .rule, tr.skipped td.devices { color: #9aa2b2; }
  .tag {
    display: inline-block; margin-inline-start: 8px; padding: 0 7px; border-radius: 3px;
    font-size: 9.5px; font-weight: 700; text-transform: uppercase; letter-spacing: .06em; vertical-align: 1px;
  }
  .tag-skipped { background: #fde4e4; color: #9b1c1c; }
  .tag-changed { background: #e3edfb; color: #1f4e79; }
  [dir="rtl"] .tag { text-transform: none; letter-spacing: 0; }
  footer.foot {
    margin-top: 18px; padding-top: 6px; border-top: 1px solid #d5dbe5;
    text-align: end; color: #7a8396; font-size: 10.5px;
  }
  @media print {
    body { margin: 0 auto; padding: 0; max-width: 560px; }
  }
`;

/**
 * A complete, self-contained HTML page for printing one day or a week:
 * each day's Gregorian and Hebrew date, holidays, the parsha, and every
 * scheduled event. Everything user-provided is escaped.
 */
export function buildPrintHtml(
  days: WeekScheduleDay[],
  lang: PrintLanguage,
  entityName: (entityId: string) => string,
  options: PrintOptions = {},
): string {
  const single = days.length === 1;
  const first = days[0];
  const last = days[days.length - 1];
  const longDate: Intl.DateTimeFormatOptions = { month: "long", day: "numeric", year: "numeric" };
  let range = "";
  if (first && single) {
    range = parseDay(first.date).toLocaleDateString(undefined, { weekday: "long", ...longDate });
  } else if (first && last) {
    const start = parseDay(first.date).toLocaleDateString(undefined, { month: "long", day: "numeric" });
    const end = parseDay(last.date).toLocaleDateString(undefined, longDate);
    range = `${start} – ${end}`;
  }

  // A Yiddish single-day sheet names the weekday in Yiddish, then the civil date.
  let rangeHtml = ltr(range);
  if (single && first && lang !== "en") {
    const date = parseDay(first.date);
    const weekday = escapeHtml(YIDDISH_WEEKDAYS[date.getDay()] ?? "");
    rangeHtml =
      lang === "yi"
        ? `<span dir="rtl">${weekday}</span> · ${ltr(date.toLocaleDateString(undefined, longDate))}`
        : `${ltr(range)} <span class="yi" dir="rtl">${weekday}</span>`;
  }

  const hebrew = (() => {
    const a = first?.calendar?.hebrew_date;
    const b = last?.calendar?.hebrew_date;
    if (!a) return "";
    if (single || !b) return bilingual(lang, a.en, a.he);
    return bilingual(lang, `${a.en} – ${b.en}`, `${a.he} – ${b.he}`);
  })();
  const parsha = days.find((day) => day.calendar?.parsha)?.calendar?.parsha;
  const side = [
    hebrew ? `<div class="heb">${hebrew}</div>` : "",
    !single && parsha
      ? `<div class="sub">${bilingual(lang, `${EN.parsha} ${parsha.en}`, `${YI.parsha} ${parsha.he}`)}</div>`
      : "",
    single && first ? calendarNotes(first, lang).map((n) => `<div class="sub">${n}</div>`).join("") : "",
  ].join("");

  const printed = new Date().toLocaleString(undefined, {
    month: "short",
    day: "numeric",
    year: "numeric",
    hour: "numeric",
    minute: "2-digit",
  });
  const plainTitle = single ? EN.dayTitle : EN.title;

  return `<!DOCTYPE html>
<html lang="${lang === "yi" ? "yi" : "en"}" dir="${lang === "yi" ? "rtl" : "ltr"}">
<head>
<meta charset="utf-8">
<title>${plainTitle} – ${escapeHtml(range)}</title>
<style>${STYLE}</style>
</head>
<body>
  <header class="masthead">
    <div>
      ${logoHtml(options.logo)}
      <h1>${label(lang, single ? "dayTitle" : "title")}</h1>
      <div class="range">${rangeHtml}</div>
    </div>
    ${side ? `<div class="mast-side">${side}</div>` : ""}
  </header>
  ${days.map((day) => renderDay(day, lang, entityName, !single)).join("")}
  <footer class="foot">
    <span>${label(lang, "printed")} ${ltr(printed)}</span>
  </footer>
</body>
</html>`;
}
