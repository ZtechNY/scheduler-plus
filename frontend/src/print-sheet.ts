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
  nothing: "גארנישט באשטימט",
  skipped: "איבערגעהיפּט",
  nextDay: "ווייטער טאג",
} as const;

const EN = {
  title: "Weekly schedule",
  dayTitle: "Daily schedule",
  parsha: "Parshas",
  on: "On",
  off: "Off",
  nothing: "Nothing scheduled",
  skipped: "Skipped",
  nextDay: "next day",
} as const;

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

function time(iso: string): string {
  return new Date(iso).toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" });
}

/** Text kept left-to-right inside a right-to-left (Yiddish) page. */
function ltr(text: string): string {
  return `<bdi dir="ltr">${escapeHtml(text)}</bdi>`;
}

/** Text in English, Yiddish, or both (English first, Yiddish right-aligned after). */
function bilingual(lang: PrintLanguage, en: string, yi: string): string {
  if (lang === "en") return escapeHtml(en);
  if (lang === "yi") return `<span dir="rtl">${escapeHtml(yi)}</span>`;
  return `${escapeHtml(en)} <span class="yi" dir="rtl">${escapeHtml(yi)}</span>`;
}

function eventTime(event: DayScheduleEvent, dayIso: string, lang: PrintLanguage): string {
  const nextDay = (iso: string) =>
    localDateIso(new Date(iso)) > dayIso
      ? ` <small>(${bilingual(lang, EN.nextDay, YI.nextDay)})</small>`
      : "";
  if (event.on_at && event.off_at) {
    return `${ltr(`${time(event.on_at)} – ${time(event.off_at)}`)}${nextDay(event.off_at)}`;
  }
  if (event.on_at) {
    return `${bilingual(lang, EN.on, YI.on)} ${ltr(time(event.on_at))}`;
  }
  if (event.off_at) {
    return `${bilingual(lang, EN.off, YI.off)} ${ltr(time(event.off_at))}${nextDay(event.off_at)}`;
  }
  return `<s>${bilingual(lang, EN.skipped, YI.skipped)}</s>`;
}

function sortKey(event: DayScheduleEvent): string {
  return event.on_at ?? event.off_at ?? event.planned_on_at ?? event.planned_off_at ?? "";
}

function renderDay(
  day: WeekScheduleDay,
  lang: PrintLanguage,
  entityName: (entityId: string) => string,
): string {
  const date = new Date(`${day.date}T00:00:00`);
  const english = date.toLocaleDateString(undefined, {
    weekday: "long",
    month: "short",
    day: "numeric",
  });
  const yiddish = YIDDISH_WEEKDAYS[date.getDay()] ?? "";
  const calendar = day.calendar;
  const hebrewDate = calendar
    ? bilingual(lang, calendar.hebrew_date.en, calendar.hebrew_date.he)
    : "";
  const notes = [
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
  const events = [...day.events].sort((a, b) => sortKey(a).localeCompare(sortKey(b)));
  const rows = events.length
    ? events
        .map(
          (event) => `
        <tr>
          <td class="time">${eventTime(event, day.date, lang)}</td>
          <td dir="auto"><strong>${escapeHtml(event.schedule_name)}</strong> · ${escapeHtml(event.rule_name)}</td>
          <td dir="auto" class="devices">${event.entities.map((id) => escapeHtml(entityName(id))).join(", ")}</td>
        </tr>`,
        )
        .join("")
    : `<tr><td colspan="3" class="empty">${bilingual(lang, EN.nothing, YI.nothing)}</td></tr>`;
  return `
    <section class="day">
      <h2>
        <span>${bilingual(lang, english, yiddish)}</span>
        <span class="hebrew-date">${hebrewDate}</span>
      </h2>
      ${notes.length ? `<div class="notes">${notes.join(" · ")}</div>` : ""}
      <table>${rows}</table>
    </section>`;
}

/**
 * A complete, self-contained HTML page for printing one day or a week:
 * each day's Gregorian and Hebrew date, holidays, the parsha, and every
 * scheduled event. Everything user-provided is escaped.
 */
export function buildPrintHtml(
  days: WeekScheduleDay[],
  lang: PrintLanguage,
  entityName: (entityId: string) => string,
): string {
  const single = days.length === 1;
  const first = days[0];
  const range = first
    ? new Date(`${first.date}T00:00:00`).toLocaleDateString(undefined, {
        month: "long",
        day: "numeric",
        year: "numeric",
      })
    : "";
  const parsha = days.find((day) => day.calendar?.parsha)?.calendar?.parsha;
  const title = bilingual(
    lang,
    single ? EN.dayTitle : EN.title,
    single ? YI.dayTitle : YI.title,
  );
  const subtitle = [
    escapeHtml(range),
    ...(parsha && !single
      ? [bilingual(lang, `${EN.parsha} ${parsha.en}`, `${YI.parsha} ${parsha.he}`)]
      : []),
  ].join(" · ");
  return `<!DOCTYPE html>
<html lang="${lang === "yi" ? "yi" : "en"}" dir="${lang === "yi" ? "rtl" : "ltr"}">
<head>
<meta charset="utf-8">
<title>${single ? EN.dayTitle : EN.title} – ${escapeHtml(range)}</title>
<style>
  body { font-family: system-ui, -apple-system, "Segoe UI", Arial, sans-serif; margin: 24px; color: #111; }
  h1 { font-size: 22px; margin: 0 0 4px; }
  .subtitle { color: #444; margin-bottom: 16px; }
  .day { break-inside: avoid; border-top: 2px solid #111; padding: 6px 0 10px; }
  .day h2 { display: flex; justify-content: space-between; gap: 12px; font-size: 16px; margin: 0 0 4px; }
  .hebrew-date { font-weight: normal; }
  .notes { font-size: 13px; font-weight: 600; margin-bottom: 4px; }
  table { width: 100%; border-collapse: collapse; font-size: 13px; }
  td { padding: 3px 6px 3px 0; vertical-align: top; border-bottom: 1px solid #ddd; }
  td.time { white-space: nowrap; width: 1%; font-weight: 600; }
  td.devices { color: #444; }
  td.empty { color: #666; font-style: italic; }
  .yi { margin-inline-start: 6px; }
  @media print { body { margin: 0; } }
</style>
</head>
<body>
  <h1>${title}</h1>
  <div class="subtitle">${subtitle}</div>
  ${days.map((day) => renderDay(day, lang, entityName)).join("")}
</body>
</html>`;
}
