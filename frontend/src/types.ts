/**
 * TypeScript types mirroring Scheduler+'s Python domain models
 * (custom_components/scheduler_plus/models.py, const.py). These are the
 * exact shapes that arrive over the websocket API as JSON.
 */

/**
 * "light" and "switch" are still valid values (schedules created before
 * the Light/Switch merge keep working, unmigrated), but are no longer
 * offered when creating a new schedule - see DEVICE_TYPES.
 */
export type DeviceType = "light" | "climate" | "switch" | "light_switch";

/** Selectable when creating a NEW schedule. */
export const DEVICE_TYPES: readonly DeviceType[] = ["light_switch", "climate"];

export const DEVICE_TYPE_LABELS: Record<DeviceType, string> = {
  light: "Light",
  climate: "Climate",
  switch: "Switch",
  light_switch: "Lights & Switches",
};

/**
 * The real Home Assistant entity domain(s) each DeviceType allows - used to
 * filter entity pickers. Not the same thing as DEVICE_TYPE_LABELS: e.g.
 * "light_switch" is a single schedule-level choice but spans two domains.
 */
export const DEVICE_TYPE_DOMAINS: Record<DeviceType, string[]> = {
  light: ["light"],
  climate: ["climate"],
  switch: ["switch"],
  light_switch: ["light", "switch"],
};

/** Every entity domain Scheduler+ supports, for pickers not tied to one schedule's device type. */
export const ALL_DEVICE_DOMAINS: readonly string[] = ["light", "climate", "switch"];

/**
 * Whether a ScheduleTemplate represents one reusable rule or a whole
 * schedule's rule set - see models.py's TemplateScope. Purely a display/
 * filtering tag: "rule" templates only ever show in the rule editor's
 * "Start from template" picker, "schedule" templates only in the card's
 * "From template" list - the two never mix.
 */
export type TemplateScope = "rule" | "schedule";

/**
 * Climate "on" HVAC modes a rule can select. "off" is deliberately
 * excluded - a rule's off_time already turns the entity off via
 * ClimateDeviceHandler.async_turn_off, so it's never a meaningful
 * on-action. This is a UI-only concern: the backend's ClimateDeviceHandler
 * forwards whatever string it's given straight to climate.set_hvac_mode
 * without validating it against this list. Shared between the rule editor
 * (to pick a mode) and the Day view report (to display one).
 */
export const CLIMATE_HVAC_MODES = [
  "heat",
  "cool",
  "heat_cool",
  "auto",
  "dry",
  "fan_only",
] as const;

export type ClimateHvacMode = (typeof CLIMATE_HVAC_MODES)[number];

export const CLIMATE_HVAC_MODE_LABELS: Record<ClimateHvacMode, string> = {
  heat: "Heat",
  cool: "Cool",
  heat_cool: "Heat/Cool",
  auto: "Auto",
  dry: "Dry",
  fan_only: "Fan only",
};

export type TimeProviderType = "fixed" | "sunrise" | "sunset" | "yidcal";

export const TIME_PROVIDER_TYPES: readonly TimeProviderType[] = [
  "fixed",
  "sunrise",
  "sunset",
  "yidcal",
];

export const TIME_PROVIDER_LABELS: Record<TimeProviderType, string> = {
  fixed: "Fixed time",
  sunrise: "Sunrise",
  sunset: "Sunset",
  yidcal: "YidCal",
};

/**
 * YidCal zmanim (halachic times) selectable when a Rule's on_time/off_time
 * provider is "yidcal", via TimeSpec.params.zman. Every value here has a
 * registered backend entity - see time_providers/__init__.py.
 */
export type YidcalZmanType = "candle_lighting" | "motzei_shabbos";

export const YIDCAL_ZMAN_TYPES: readonly YidcalZmanType[] = [
  "candle_lighting",
  "motzei_shabbos",
];

export const YIDCAL_ZMAN_LABELS: Record<YidcalZmanType, string> = {
  candle_lighting: "הדלקות הנירות",
  motzei_shabbos: 'מוצש"ק',
};

export type Weekday = "mon" | "tue" | "wed" | "thu" | "fri" | "sat" | "sun";

export const WEEKDAYS: readonly Weekday[] = [
  "mon",
  "tue",
  "wed",
  "thu",
  "fri",
  "sat",
  "sun",
];

export const WEEKDAY_LABELS: Record<Weekday, string> = {
  mon: "Monday",
  tue: "Tuesday",
  wed: "Wednesday",
  thu: "Thursday",
  fri: "Friday",
  sat: "Saturday",
  sun: "Sunday",
};

/** Opaque, provider-specific resolution parameters (e.g. {"time": "06:00"}). */
export type TimeParams = Record<string, unknown>;

export interface TimeSpec {
  provider: TimeProviderType;
  params: TimeParams;
}

/** Opaque, device-specific action parameters (e.g. {"brightness": 255}). */
export type Action = Record<string, unknown>;

/**
 * How a Rule's `dates` list constrains which days it's active on.
 * "always": `dates` is ignored - the rule follows `days` alone, every week.
 * "include": the rule ignores `days` entirely and only fires on the exact
 *   dates listed - a one-off/holiday-style rule.
 * "exclude": the rule follows `days` as usual, except it's skipped
 *   entirely on any listed date - an override/blackout for an otherwise-
 *   recurring rule.
 */
export type RuleDateMode = "always" | "include" | "exclude";

export const RULE_DATE_MODES: readonly RuleDateMode[] = ["always", "include", "exclude"];

export const RULE_DATE_MODE_LABELS: Record<RuleDateMode, string> = {
  always: "Always",
  include: "Only on these dates",
  exclude: "Except these dates",
};

/**
 * YidCal-backed day-type conditions a Rule's date filter can reference, as
 * an alternative to listing literal dates - e.g. "except every Yom Tov"
 * instead of maintaining a Yom Tov date list by hand.
 */
export type DayConditionType =
  | "shabbos"
  | "yom_tov"
  | "erev_shabbos"
  | "erev_yom_tov"
  | "rosh_chodesh"
  | "chanukah"
  | "chol_hamoed"
  | "purim"
  | "fast_day";

/** Selectable in the rule editor - every DayConditionType now has a registered plugin. */
export const DAY_CONDITION_TYPES: readonly DayConditionType[] = [
  "shabbos",
  "yom_tov",
  "erev_shabbos",
  "erev_yom_tov",
  "rosh_chodesh",
  "chanukah",
  "chol_hamoed",
  "purim",
  "fast_day",
];

export const DAY_CONDITION_LABELS: Record<DayConditionType, string> = {
  shabbos: "Shabbos",
  yom_tov: "Yom Tov",
  erev_shabbos: "Erev Shabbos",
  erev_yom_tov: "Erev Yom Tov",
  rosh_chodesh: "Rosh Chodesh",
  chanukah: "Chanukah",
  chol_hamoed: "Chol Hamoed",
  purim: "Purim",
  fast_day: "Fast day",
};

/**
 * Hebrew months for yearly Hebrew-date ranges, in calendar order from
 * Tishrei. "adar" is Adar II in a leap year; "adar_1" is Adar I in a leap
 * year and plain Adar otherwise (see day_conditions/hebrew_dates.py).
 */
export const HEBREW_MONTHS: readonly { key: string; label: string }[] = [
  { key: "tishrei", label: "Tishrei" },
  { key: "cheshvan", label: "Cheshvan" },
  { key: "kislev", label: "Kislev" },
  { key: "teves", label: "Teves" },
  { key: "shevat", label: "Shevat" },
  { key: "adar_1", label: "Adar I" },
  { key: "adar", label: "Adar (Adar II in a leap year)" },
  { key: "nisan", label: "Nisan" },
  { key: "iyar", label: "Iyar" },
  { key: "sivan", label: "Sivan" },
  { key: "tammuz", label: "Tammuz" },
  { key: "av", label: "Av" },
  { key: "elul", label: "Elul" },
];

/** "kislev-25" -> "25 Kislev". */
export function formatHebrewDay(value: string): string {
  const cut = value.lastIndexOf("-");
  const month = value.slice(0, cut);
  const label = HEBREW_MONTHS.find((m) => m.key === month)?.label.replace(/ \(.*\)$/, "") ?? month;
  return `${value.slice(cut + 1)} ${label}`;
}

/** e.g. "25 Kislev – 2 Teves", or "14 Adar" for a single day. */
export function formatHebrewRange([start, end]: [string, string]): string {
  return start === end
    ? formatHebrewDay(start)
    : `${formatHebrewDay(start)} – ${formatHebrewDay(end)}`;
}

export interface Rule {
  id: string;
  name: string;
  enabled: boolean;
  days: Weekday[];
  date_mode: RuleDateMode;
  dates: string[];
  /** [start, end] pairs of "YYYY-MM-DD" strings, inclusive on both ends. */
  date_ranges: [string, string][];
  day_conditions: DayConditionType[];
  /** Yearly Hebrew-date ranges, e.g. [["kislev-25", "teves-2"]]. Missing on older rules. */
  hebrew_date_ranges?: [string, string][];
  on_time: TimeSpec;
  off_time: TimeSpec;
  /** Whether the engine acts on each side - a rule can be on-only or off-only, but not neither. */
  on_enabled: boolean;
  off_enabled: boolean;
  /**
   * Climate-only override enforcement: when false, a manual change to the
   * entity during the on-window is reverted after override_grace_minutes
   * (debounced) if it still doesn't match the rule's action.
   */
  allow_override: boolean;
  override_grace_minutes: number;
  action: Action;
  /** Ordered action payloads; action is retained for older clients/storage. */
  actions?: Action[];
  /**
   * Climate-only "eco setback": when set, off_time applies this action
   * (typically a milder hvac_mode/target_temperature) instead of actually
   * turning the entity off - e.g. holding 78° instead of shutting the AC
   * off entirely for an unoccupied afternoon. Null (the default) means off
   * behaves as it always has: a plain turn-off.
   */
  off_action: Action | null;
  /** Optional minute-based repeating timing inside the rule's on/off window. */
  time_plan?: {
    enabled: boolean;
    /** Separate fixed-clock start/end windows. */
    periods?: TimePlanPeriod[];
    /** Legacy duration fields retained so older saved plans still load. */
    on_minutes?: number;
    off_minutes?: number;
  } | null;
  /** Turn off a manually activated light after this many minutes. */
  manual_auto_off_minutes?: number | null;
  /** Climate-only: gate the On side on the outdoor temperature. */
  outdoor_condition?: OutdoorCondition | null;
}

/**
 * Only turn on while the outdoor temperature is below/above `threshold`
 * (see custom_components/scheduler_plus/outdoor.py). The Off time always
 * runs. With `watch`, the rule also turns on/off during its window as the
 * temperature crosses the threshold; once on, it stays on until the
 * temperature moves `hysteresis` degrees back past it.
 */
export interface OutdoorCondition {
  operator: "below" | "above";
  threshold: number;
  hysteresis: number;
  watch: boolean;
  /** Null uses the sensor chosen in Scheduler+ > Configure. */
  entity_id: string | null;
}

/** e.g. "Only if outside is below 45°". */
export function describeOutdoorCondition(condition: OutdoorCondition): string {
  return `Only if outside is ${condition.operator} ${condition.threshold}°${
    condition.watch ? " (watching)" : ""
  }`;
}

export interface Schedule {
  id: string;
  name: string;
  enabled: boolean;
  device_type: DeviceType;
  entities: string[];
  rules: Rule[];
  /** Soonest upcoming on/off moment across all of this schedule's rules, computed server-side. */
  next_event: string | null;
  next_event_action: "on" | "off" | null;
  /**
   * Seasonal active window, e.g. "Jul 1-Aug 31 only" - independent of each
   * rule's own date_mode/dates/date_ranges. See Schedule.is_active_on's
   * docstring in models.py for why this is schedule-level and range-only.
   */
  active_date_mode: RuleDateMode;
  active_date_ranges: [string, string][];
  /** Manager-triggered pause, "YYYY-MM-DD" (paused through and including this date) or null. */
  override_until: string | null;
  /**
   * Per-device stagger: entity_id -> minutes added to every on/off time of
   * every rule for that device. Missing/empty means no stagger.
   */
  entity_offsets?: Record<string, number>;
  /**
   * Whether the schedule can run today at all: its seasonal window (if any)
   * includes today, it isn't paused, and no operating mode is holding it
   * back. Server-computed - see websocket_list_schedules.
   */
  active_now: boolean;
  /** Set when operating modes specifically are what's holding it back today. */
  mode_blocked?: boolean;
  /**
   * Soonest upcoming date the schedule can actually run, if it can't today -
   * accounts for both active_date_ranges and modes, so it never promises a
   * resume date a mode will block.
   */
  next_active_date: string | null;
  /**
   * When a manual change to one of this schedule's entities, made during a
   * not-allow_override rule's on-window, will be reverted back to that
   * rule's action - null unless one is currently pending. Server-computed
   * from the engine's in-memory override-enforcement state (see
   * websocket_list_schedules in websocket.py), so it reflects only what's
   * pending right now, not history.
   */
  override_pending_until: string | null;
}

/**
 * One Time plan period. `action` holds this period's own settings, merged
 * over the rule's action when it starts - e.g. { target_temperature: 72 }
 * for a climate rule. Omitted means the period uses the rule's action.
 */
export interface TimePlanPeriod {
  start: string;
  end: string;
  action?: Action;
}
