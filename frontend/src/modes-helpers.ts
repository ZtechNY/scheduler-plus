/**
 * Pure presentation and date helpers for the Modes dashboard and editor.
 * Kept free of Lit/DOM dependencies so they can be unit-tested directly.
 */

import type { OperatingMode } from "./api";
import type { Schedule, Weekday } from "./types";
import { WEEKDAYS, WEEKDAY_LABELS } from "./types";
import { formatAction } from "./format-action";

/** Display order for the 7-day repeat pill row (Sunday first). */
export const DISPLAY_WEEKDAYS: readonly Weekday[] = [
  "sun",
  "mon",
  "tue",
  "wed",
  "thu",
  "fri",
  "sat",
];

export const SHORT_WEEKDAY_LABELS: Record<Weekday, string> = {
  sun: "Sun",
  mon: "Mon",
  tue: "Tue",
  wed: "Wed",
  thu: "Thu",
  fri: "Fri",
  sat: "Sat",
};

export type ModeScheduleRole = "none" | "run" | "skip";

export interface WeekStripDay {
  date: string;
  weekday: Weekday;
  shortWeekday: string;
  dayNumber: number;
  isToday: boolean;
  hasActiveMode: boolean;
  hasOverride: boolean;
}

export interface NextOccurrence {
  date: string;
  weekday: Weekday;
  shortLabel: string;
  isActive: boolean;
  isOverridden: boolean;
}

export interface ScheduleSummary {
  typeLabel: string;
  deviceCount: string;
  ruleCount: string;
  actionSummary: string;
  timing: string;
  compactLine: string;
}

export interface BidiSegment {
  text: string;
  rtl: boolean;
}

/** Shift a YYYY-MM-DD date string by `count` days using UTC noon (DST-safe). */
export function addDays(day: string, count: number): string {
  const date = new Date(`${day}T12:00:00Z`);
  date.setUTCDate(date.getUTCDate() + count);
  return date.toISOString().slice(0, 10);
}

/** Return the Scheduler+ weekday key ("mon".."sun") for a YYYY-MM-DD string. */
export function weekdayOf(day: string): Weekday {
  const utcDay = new Date(`${day}T12:00:00Z`).getUTCDay();
  return WEEKDAYS[(utcDay + 6) % 7]!;
}

/**
 * Mirrors modes.mode_active in the backend: an explicit date choice wins,
 * otherwise the weekly repeat decides.
 */
export function isModeActive(mode: OperatingMode, day: string): boolean {
  if (!day || mode.disabled) return false;
  if (Object.prototype.hasOwnProperty.call(mode.dates, day)) {
    return Boolean(mode.dates[day]);
  }
  return mode.weekdays.includes(weekdayOf(day));
}

/** Whether `day` has an explicit per-date override stored on `mode`. */
export function isModeOverridden(mode: OperatingMode, day: string): boolean {
  return Boolean(day && Object.prototype.hasOwnProperty.call(mode.dates, day));
}

/** Pluralize a count cleanly (e.g. "1 rule", "3 rules"). */
export function formatPlural(count: number, singular: string, plural = `${singular}s`): string {
  return `${count} ${count === 1 ? singular : plural}`;
}

/** Format a 24-hour "HH:MM" string into 12-hour "h:mm AM/PM" when valid. */
export function formatTime12h(value: string): string {
  const match = /^(\d{1,2}):(\d{2})$/.exec(value.trim());
  if (!match) return value;
  const hour24 = Number(match[1]);
  const minute = match[2];
  if (Number.isNaN(hour24) || hour24 < 0 || hour24 > 23) return value;
  const period = hour24 >= 12 ? "PM" : "AM";
  const hour12 = hour24 % 12 || 12;
  return `${hour12}:${minute} ${period}`;
}

/** Format a YYYY-MM-DD string as e.g. "Fri, Dec 11" (in UTC noon, matching HA calendar date). */
export function formatShortDate(day: string): string {
  if (!day) return "";
  const date = new Date(`${day}T12:00:00Z`);
  return date.toLocaleDateString("en-US", {
    timeZone: "UTC",
    weekday: "short",
    month: "short",
    day: "numeric",
  });
}

/** Format a YYYY-MM-DD string as e.g. "Dec 11". */
export function formatMonthDay(day: string): string {
  if (!day) return "";
  const date = new Date(`${day}T12:00:00Z`);
  return date.toLocaleDateString("en-US", {
    timeZone: "UTC",
    month: "short",
    day: "numeric",
  });
}

/** Describe a mode's weekly repeat days in plain English. */
export function formatRepeatDays(weekdays: readonly Weekday[]): string {
  if (!weekdays.length) return "Manual only";
  const set = new Set(weekdays);
  if (set.size === 7) return "Every day";
  const isWorkweek =
    set.size === 5 &&
    (["mon", "tue", "wed", "thu", "fri"] as const).every((d) => set.has(d));
  if (isWorkweek) return "Mon–Fri";
  const isWeekend = set.size === 2 && set.has("sat") && set.has("sun");
  if (isWeekend) return "Sat & Sun";
  const ordered = DISPLAY_WEEKDAYS.filter((d) => set.has(d));
  if (ordered.length === 1) {
    return `Every ${SHORT_WEEKDAY_LABELS[ordered[0]!]}`;
  }
  return `Every ${ordered.map((d) => SHORT_WEEKDAY_LABELS[d]).join(", ")}`;
}

/** Normalize a list of weekdays into canonical backend order ("mon".."sun") without duplicates. */
export function normalizeWeekdays(weekdays: readonly Weekday[]): Weekday[] {
  const set = new Set(weekdays);
  return WEEKDAYS.filter((d) => set.has(d));
}

/**
 * Find the next upcoming date (within 7 days starting after `fromDay`) on
 * which `mode` is scheduled via its weekly repeat. Returns null if the mode
 * has no weekly repeat or if `selectedDay` is already one of its repeat days.
 */
export function findNextScheduledDay(
  mode: OperatingMode,
  selectedDay: string,
  today: string,
): NextOccurrence | null {
  if (mode.disabled || !mode.weekdays.length || !selectedDay || !today) return null;
  // If the user is already looking at one of this mode's repeat days, the
  // card's main switch already controls that occurrence directly.
  if (mode.weekdays.includes(weekdayOf(selectedDay))) return null;
  const startFrom = selectedDay >= today ? selectedDay : today;
  for (let offset = 1; offset <= 7; offset++) {
    const candidate = addDays(startFrom, offset);
    const wd = weekdayOf(candidate);
    if (mode.weekdays.includes(wd)) {
      return {
        date: candidate,
        weekday: wd,
        shortLabel: `${SHORT_WEEKDAY_LABELS[wd]}, ${formatMonthDay(candidate)}`,
        isActive: isModeActive(mode, candidate),
        isOverridden: isModeOverridden(mode, candidate),
      };
    }
  }
  return null;
}

/** Build the 7-day quick selector strip starting from `today`. */
export function buildWeekStrip(today: string, modes: readonly OperatingMode[]): WeekStripDay[] {
  if (!today) return [];
  const days: WeekStripDay[] = [];
  for (let offset = 0; offset < 7; offset++) {
    const day = addDays(today, offset);
    const wd = weekdayOf(day);
    const dayNumber = Number(day.slice(8, 10));
    days.push({
      date: day,
      weekday: wd,
      shortWeekday: SHORT_WEEKDAY_LABELS[wd],
      dayNumber,
      isToday: offset === 0,
      hasActiveMode: modes.some((m) => isModeActive(m, day)),
      hasOverride: modes.some((m) => isModeOverridden(m, day)),
    });
  }
  return days;
}

/** Current assignment role of `scheduleId` inside `mode`. */
export function getScheduleRole(mode: OperatingMode, scheduleId: string): ModeScheduleRole {
  if (mode.run_schedules.includes(scheduleId)) return "run";
  if (mode.skip_schedules.includes(scheduleId)) return "skip";
  return "none";
}

/** Concise plain-English metadata for a schedule inside the Mode Editor. */
export function summarizeSchedule(schedule: Schedule): ScheduleSummary {
  const typeLabel = schedule.device_type === "climate" ? "Climate" : "Lights & switches";
  const deviceCount = formatPlural(schedule.entities.length, "device");
  const ruleCount = formatPlural(schedule.rules.length, "rule");
  const rule = schedule.rules.find((candidate) => candidate.enabled && candidate.on_enabled);
  const offRule = schedule.rules.find((candidate) => candidate.enabled && candidate.off_enabled);
  const actionType = schedule.device_type === "light_switch" ? "light" : schedule.device_type;
  const onAction = rule ? formatAction(actionType, rule.action) ?? "Turn on" : "";
  const offAction = offRule
    ? offRule.off_action
      ? formatAction(actionType, offRule.off_action) ?? "Setback"
      : "Off"
    : "";
  const actionSummary = onAction
    ? offAction
      ? `${onAction} → ${offAction}`
      : onAction
    : offAction || "";

  let timing = "";
  if (rule?.on_time?.provider === "fixed" && typeof rule.on_time.params.time === "string") {
    timing = formatTime12h(rule.on_time.params.time);
  } else if (rule?.on_time?.provider === "sunrise") {
    timing = "Sunrise";
  } else if (rule?.on_time?.provider === "sunset") {
    timing = "Sunset";
  } else if (rule?.on_time?.provider === "yidcal") {
    timing = "Zmanim";
  }

  const parts = [typeLabel, deviceCount];
  if (actionSummary) parts.push(actionSummary);
  if (timing) parts.push(timing);
  return {
    typeLabel,
    deviceCount,
    ruleCount,
    actionSummary,
    timing,
    compactLine: parts.join(" · "),
  };
}

/**
 * Split schedules into pinned (assigned as Run or Skip) and unassigned lists,
 * applying an optional case-insensitive search query across name, type, and entities.
 */
export function partitionModeSchedules(
  schedules: readonly Schedule[],
  mode: OperatingMode,
  rawQuery: string,
): { assigned: Schedule[]; unassigned: Schedule[]; totalUnassigned: number } {
  const query = rawQuery.trim().toLocaleLowerCase();
  const matchesQuery = (schedule: Schedule): boolean => {
    if (!query) return true;
    const summary = summarizeSchedule(schedule);
    return [schedule.name, summary.typeLabel, summary.actionSummary, ...schedule.entities].some(
      (value) => value.toLocaleLowerCase().includes(query),
    );
  };

  const assignedAll: Schedule[] = [];
  const unassignedAll: Schedule[] = [];
  for (const schedule of schedules) {
    const role = getScheduleRole(mode, schedule.id);
    if (role !== "none") {
      assignedAll.push(schedule);
    } else {
      unassignedAll.push(schedule);
    }
  }

  // Sort assigned with "run" before "skip" for fast visual scanning.
  assignedAll.sort((a, b) => {
    const ra = getScheduleRole(mode, a.id) === "run" ? 0 : 1;
    const rb = getScheduleRole(mode, b.id) === "run" ? 0 : 1;
    return ra - rb;
  });

  return {
    assigned: assignedAll.filter(matchesQuery),
    unassigned: unassignedAll.filter(matchesQuery),
    totalUnassigned: unassignedAll.length,
  };
}

/**
 * Split mixed RTL (Hebrew/Arabic) and LTR text into segments so each contiguous
 * RTL run can be wrapped in `<bdi dir="rtl">`. This keeps titles like
 * "היכל פרייטיג – 9:00 PM Tish" and "היכל פרייטיג צינאכטס (Start: 2, 3, 5, 7)"
 * visually intact without UBA digit/punctuation scrambling.
 */
const RTL_RUN_RE = /([\u0590-\u05FF\u0600-\u06FF]+(?:\s+[\u0590-\u05FF\u0600-\u06FF]+)*)/g;

export function splitBidiText(text: string): BidiSegment[] {
  if (!text) return [];
  const segments: BidiSegment[] = [];
  let lastIndex = 0;
  for (const match of text.matchAll(RTL_RUN_RE)) {
    const start = match.index ?? 0;
    if (start > lastIndex) {
      segments.push({ text: text.slice(lastIndex, start), rtl: false });
    }
    segments.push({ text: match[0], rtl: true });
    lastIndex = start + match[0].length;
  }
  if (lastIndex < text.length) {
    segments.push({ text: text.slice(lastIndex), rtl: false });
  }
  return segments;
}

/** Accessible full weekday label helper (e.g. "Friday"). */
export function fullWeekdayLabel(day: Weekday): string {
  return WEEKDAY_LABELS[day];
}

/** Plain notice when removing a mode or Run assignment paused exclusive schedules. */
export function pausedNotice(names: readonly string[]): string {
  if (!names.length) return "";
  const quoted = names.map((name) => `“${name}”`).join(", ");
  const subject = names.length === 1 ? "it is" : "they are";
  return `Paused ${quoted} because ${subject} no longer assigned to any mode. Re-enable in Schedules if needed.`;
}

/**
 * Narrow the outlook and live devices to a card's "Devices to show".
 * `filter` empty or missing means every device. Events are kept if they
 * touch at least one shown device; `devices` lists each shown device once.
 */
export function scopeToDevices<E extends { entities: string[] }>(
  schedules: readonly { entities: string[] }[],
  events: readonly E[],
  filter: readonly string[] | undefined,
): { events: E[]; devices: string[]; inScope: (ids: readonly string[]) => string[] } {
  const allowed = filter?.length ? new Set(filter) : null;
  const inScope = (ids: readonly string[]) =>
    allowed ? ids.filter((id) => allowed.has(id)) : [...ids];
  return {
    events: allowed ? events.filter((e) => e.entities.some((id) => allowed.has(id))) : [...events],
    devices: [...new Set(schedules.flatMap((s) => inScope(s.entities)))],
    inScope,
  };
}
