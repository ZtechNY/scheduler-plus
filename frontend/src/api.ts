/**
 * Thin typed wrapper around Home Assistant's websocket API for Scheduler+'s
 * own commands. Nothing outside this file should construct a
 * `hass.callWS()` message directly.
 */

import type {
  Action,
  DeviceType,
  OutdoorCondition,
  Rule,
  RuleDateMode,
  Schedule,
  TemplateScope,
  Weekday,
} from "./types";

/** The minimal shape of one entity's state, as found in `hass.states`. */
export interface HassEntityState {
  state: string;
  attributes: Record<string, unknown>;
}

/**
 * The slice of Home Assistant's frontend `hass` object this card depends
 * on. Deliberately minimal: Home Assistant does not publish a small
 * standalone types package, so this interface only grows as the card
 * actually needs more of `hass`'s surface, rather than copying its entire
 * (large) real shape up front. `states` is keyed directly by entity_id (no
 * entity-registry lookup needed), unlike the `hass.entities` reverse
 * lookup this card used to depend on for the next-event feature and no
 * longer does.
 */
export interface HomeAssistant {
  callWS<T>(msg: Record<string, unknown>): Promise<T>;
  states: Record<string, HassEntityState>;
  auth?: { data?: { access_token?: string } };
}

const DOMAIN = "scheduler_plus";

/** A date-based operating mode - see custom_components/scheduler_plus/modes.py. */
export interface OperatingMode {
  id: string;
  name: string;
  weekdays: Weekday[];
  /** Per-date choices, overriding `weekdays`. Only ever written via setModeDate. */
  dates: Record<string, boolean>;
  run_schedules: string[];
  skip_schedules: string[];
  /** When true, active scheduled windows in run_schedules suppress overlapping regular events on the same devices. */
  override_overlapping?: boolean;
  /** An inactive mode is off every day; its settings are kept. Set via setModeEnabled. */
  disabled?: boolean;
  /**
   * Bumped by the backend on every write. saveMode sends back the `rev` the
   * editor was opened with, so a form left open can't overwrite a date
   * toggle that landed in the meantime - the save is rejected instead.
   */
  rev: number;
}

/** The body every mode command answers with, so one round trip refreshes the lot. */
export interface ModesResult {
  modes: OperatingMode[];
  /** "Today" in the Home Assistant timezone, not the browser's. */
  today: string;
  timezone: string;
}

/** Names of schedules a mode write just paused - see ModesResult and _paused_by. */
export interface ModeWriteResult extends ModesResult {
  paused_schedules: string[];
}

export function fetchModes(hass: HomeAssistant) {
  return hass.callWS<ModesResult>({ type: `${DOMAIN}/list_modes` });
}

/**
 * Creates or updates a mode. `dates` is deliberately not sent: date choices
 * belong to setModeDate, and round-tripping them through the editor is what
 * would let a stale form clobber them.
 */
export function saveMode(hass: HomeAssistant, mode: OperatingMode) {
  return hass.callWS<ModeWriteResult>({
    type: `${DOMAIN}/save_mode`,
    name: mode.name,
    weekdays: mode.weekdays,
    run_schedules: mode.run_schedules,
    skip_schedules: mode.skip_schedules,
    override_overlapping: Boolean(mode.override_overlapping),
    ...(mode.id ? { mode_id: mode.id, rev: mode.rev } : {}),
  });
}

/** Make a mode active or inactive without deleting it. */
export function setModeEnabled(hass: HomeAssistant, id: string, enabled: boolean) {
  return hass.callWS<ModesResult & { mode: OperatingMode }>({
    type: `${DOMAIN}/set_mode_enabled`,
    mode_id: id,
    enabled,
  });
}

export function deleteMode(hass: HomeAssistant, id: string) {
  return hass.callWS<ModeWriteResult>({ type: `${DOMAIN}/delete_mode`, mode_id: id });
}

export function setModeDate(hass: HomeAssistant, id: string, date: string, active: boolean | null) {
  return hass.callWS<ModesResult & { mode: OperatingMode }>({
    type: `${DOMAIN}/set_mode_date`,
    mode_id: id,
    date,
    active,
  });
}

/** Convert Home Assistant websocket errors into a useful user-facing message. */
export function formatApiError(error: unknown): string {
  if (error instanceof Error) return error.message;
  if (typeof error === "string") return error;
  if (error && typeof error === "object") {
    const value = error as Record<string, unknown>;
    if (typeof value.message === "string") return value.message;
    if (typeof value.error === "string") return value.error;
    try { return JSON.stringify(error); } catch { /* fall through */ }
  }
  return String(error);
}

/** A rule as submitted to create/update_schedule: `id` is optional, filled in by the server for new rules. */
export type RuleInput = Omit<Rule, "id"> & { id?: string };

export interface ScheduleInput {
  name: string;
  device_type: Schedule["device_type"];
  entities: string[];
  enabled?: boolean;
  rules?: RuleInput[];
  active_date_mode?: RuleDateMode;
  active_date_ranges?: [string, string][];
  override_until?: string | null;
  entity_offsets?: Record<string, number>;
}

/**
 * Maps an existing Schedule back into an update_schedule payload, carrying
 * every field forward unchanged. update_schedule always replaces the whole
 * schedule, so a call site that wants to change just one field (the card's
 * quick-toggle, the pause dialog) must still resend every other field -
 * hand-picking a field list at each such call site is how a newly added
 * Schedule field silently gets dropped the next time that call site fires.
 */
export function toScheduleInput(schedule: Schedule): ScheduleInput {
  return {
    name: schedule.name,
    device_type: schedule.device_type,
    entities: schedule.entities,
    enabled: schedule.enabled,
    rules: schedule.rules,
    active_date_mode: schedule.active_date_mode,
    active_date_ranges: schedule.active_date_ranges,
    override_until: schedule.override_until,
    entity_offsets: schedule.entity_offsets ?? {},
  };
}

export async function fetchSchedules(hass: HomeAssistant): Promise<Schedule[]> {
  const result = await hass.callWS<{ schedules: Schedule[] }>({
    type: `${DOMAIN}/list_schedules`,
  });
  return result.schedules;
}

export async function createSchedule(
  hass: HomeAssistant,
  input: ScheduleInput,
): Promise<Schedule> {
  const result = await hass.callWS<{ schedule: Schedule }>({
    type: `${DOMAIN}/create_schedule`,
    ...input,
  });
  return result.schedule;
}

export async function updateSchedule(
  hass: HomeAssistant,
  scheduleId: string,
  input: ScheduleInput,
): Promise<Schedule> {
  const result = await hass.callWS<{ schedule: Schedule }>({
    type: `${DOMAIN}/update_schedule`,
    schedule_id: scheduleId,
    ...input,
  });
  return result.schedule;
}

export async function deleteSchedule(
  hass: HomeAssistant,
  scheduleId: string,
): Promise<void> {
  await hass.callWS({
    type: `${DOMAIN}/delete_schedule`,
    schedule_id: scheduleId,
  });
}

/**
 * The signed-in user's own weekday/weekend/working-hours split, used by
 * the rule editor to power its Weekdays/Weekend/After hours quick-fill
 * presets. Each Home Assistant user has their own (set via
 * updatePreferences/"My preferences" on the card); a user who hasn't set
 * one yet gets the admin-configured fallback from Scheduler+'s options
 * flow (Settings > Devices & Services > Scheduler+ > Configure) instead.
 *
 * enable_brightness/enable_fade_in are different: they're org-wide feature
 * toggles with no per-user override - set once by an admin in that same
 * options flow, and always the same for every user regardless of their own
 * saved weekday/weekend/hours preferences.
 */
export interface Preferences {
  weekday_days: Weekday[];
  weekend_days: Weekday[];
  working_hours_start: string;
  working_hours_end: string;
  enable_brightness: boolean;
  enable_fade_in: boolean;
  /** Org-wide default sensor for outdoor temperature conditions, if set. */
  outdoor_temperature_entity?: string | null;
}

export async function fetchPreferences(hass: HomeAssistant): Promise<Preferences> {
  return hass.callWS<Preferences>({ type: `${DOMAIN}/get_preferences` });
}

/** The subset of Preferences a user can actually set for themselves - see updatePreferences. */
export type UserPreferences = Pick<
  Preferences,
  "weekday_days" | "weekend_days" | "working_hours_start" | "working_hours_end"
>;

export async function updatePreferences(
  hass: HomeAssistant,
  preferences: UserPreferences,
): Promise<UserPreferences> {
  return hass.callWS<UserPreferences>({
    type: `${DOMAIN}/set_preferences`,
    ...preferences,
  });
}

export type OccurrenceSide = "on" | "off" | "all";

/** A one-day change to a single rule occurrence - see set_occurrence_edit in websocket.py. */
export interface OccurrenceEdit {
  schedule_id: string;
  rule_id: string;
  date: string;
  side: OccurrenceSide;
  action: "skip" | "delay" | "move";
  minutes?: number;
  /** Local "YYYY-MM-DDTHH:MM" for a move. */
  at?: string;
}

/** One rule's on/off occurrence on a specific date, for the Day view report. */
export interface DayScheduleEvent {
  schedule_id: string;
  schedule_name: string;
  device_type: DeviceType;
  entities: string[];
  rule_id: string;
  rule_name: string;
  /** The occurrence's own date - the key for one-day edits. */
  date?: string;
  action: Action;
  off_action?: Action | null;
  outdoor_condition?: OutdoorCondition | null;
  /** When each side actually runs: null if disabled, skipped, or taken over by a mode. */
  on_at: string | null;
  off_at: string | null;
  on_enabled?: boolean;
  off_enabled?: boolean;
  /** The rule's own times, before any one-day edit (per-device offset included). */
  planned_on_at?: string | null;
  planned_off_at?: string | null;
  offset_minutes?: number;
  /** Time plan rules can only be skipped or delayed for the whole day. */
  time_plan?: boolean;
  edits?: Partial<Record<OccurrenceSide, OccurrenceEdit>>;
}

/** A Hebrew-calendar label in English and Hebrew. */
export interface CalendarLabel {
  en: string;
  he: string;
}

/** Hebrew date, holidays and (on Shabbos) parsha for one civil date. */
export interface DayCalendar {
  hebrew_date: CalendarLabel;
  holidays: CalendarLabel[];
  parsha: CalendarLabel | null;
}

export async function fetchDayScheduleWithCalendar(
  hass: HomeAssistant,
  date: string,
): Promise<{ events: DayScheduleEvent[]; calendar?: DayCalendar }> {
  return hass.callWS<{ events: DayScheduleEvent[]; calendar?: DayCalendar }>({
    type: `${DOMAIN}/get_day_schedule`,
    date,
  });
}

export function setOccurrenceEdit(
  hass: HomeAssistant,
  edit: Omit<OccurrenceEdit, "schedule_id" | "rule_id" | "date"> & {
    schedule_id: string;
    rule_id: string;
    date: string;
  },
) {
  return hass.callWS<{ occurrence_edits: OccurrenceEdit[] }>({
    type: `${DOMAIN}/set_occurrence_edit`,
    ...edit,
  });
}

export function clearOccurrenceEdit(
  hass: HomeAssistant,
  key: { schedule_id: string; rule_id: string; date: string; side?: OccurrenceSide },
) {
  return hass.callWS<{ occurrence_edits: OccurrenceEdit[] }>({
    type: `${DOMAIN}/clear_occurrence_edit`,
    ...key,
  });
}

export async function fetchDaySchedule(
  hass: HomeAssistant,
  date: string,
  deviceType?: DeviceType,
): Promise<DayScheduleEvent[]> {
  const result = await hass.callWS<{ events: DayScheduleEvent[] }>({
    type: `${DOMAIN}/get_day_schedule`,
    date,
    ...(deviceType ? { device_type: deviceType } : {}),
  });
  return result.events;
}

/** One day's worth of events, as returned by fetchWeekSchedule. */
export interface WeekScheduleDay {
  date: string;
  events: DayScheduleEvent[];
  calendar?: DayCalendar;
}

export async function fetchWeekSchedule(
  hass: HomeAssistant,
  startDate: string,
  deviceType?: DeviceType,
): Promise<WeekScheduleDay[]> {
  const result = await hass.callWS<{ days: WeekScheduleDay[] }>({
    type: `${DOMAIN}/get_week_schedule`,
    start_date: startDate,
    ...(deviceType ? { device_type: deviceType } : {}),
  });
  return result.days;
}

/**
 * A reusable, entity-agnostic set of rules a manager can save and reapply
 * later ("Save as template" / "From template" / "Start from template").
 * Has no entities/enabled of its own - see ScheduleTemplate in models.py.
 * `scope` determines which of the two pickers it shows up in.
 */
export interface ScheduleTemplate {
  id: string;
  name: string;
  device_type: DeviceType;
  rules: Rule[];
  scope: TemplateScope;
}

export interface TemplateInput {
  name: string;
  device_type: DeviceType;
  rules?: RuleInput[];
  scope: TemplateScope;
}

export async function fetchTemplates(hass: HomeAssistant): Promise<ScheduleTemplate[]> {
  const result = await hass.callWS<{ templates: ScheduleTemplate[] }>({
    type: `${DOMAIN}/list_templates`,
  });
  return result.templates;
}

export async function createTemplate(
  hass: HomeAssistant,
  input: TemplateInput,
): Promise<ScheduleTemplate> {
  const result = await hass.callWS<{ template: ScheduleTemplate }>({
    type: `${DOMAIN}/create_template`,
    ...input,
  });
  return result.template;
}

export async function deleteTemplate(hass: HomeAssistant, templateId: string): Promise<void> {
  await hass.callWS({
    type: `${DOMAIN}/delete_template`,
    template_id: templateId,
  });
}

/**
 * One detected overlap between a candidate schedule (being created or
 * edited) and a rule in a DIFFERENT, existing schedule - see
 * check_schedule_conflicts/ScheduleConflict in the backend. `entity_ids` is
 * the full shared-entity list between the two schedules, not just one.
 */
export interface ScheduleConflict {
  entity_ids: string[];
  candidate_rule_id: string;
  candidate_rule_name: string;
  conflicting_schedule_id: string;
  conflicting_schedule_name: string;
  conflicting_rule_id: string;
  conflicting_rule_name: string;
  date: string;
  candidate_on_at: string;
  candidate_off_at: string;
  conflicting_on_at: string;
  conflicting_off_at: string;
  fixable: boolean;
}

/**
 * Previews overlap conflicts `input` would have with other schedules,
 * without saving anything. `scheduleId` is null when previewing a
 * brand-new schedule, or the real id when previewing an edit (so the
 * schedule doesn't conflict with its own prior version).
 */
export async function checkScheduleConflicts(
  hass: HomeAssistant,
  scheduleId: string | null,
  input: ScheduleInput,
): Promise<ScheduleConflict[]> {
  const result = await hass.callWS<{ conflicts: ScheduleConflict[] }>({
    type: `${DOMAIN}/check_schedule_conflicts`,
    ...(scheduleId ? { schedule_id: scheduleId } : {}),
    ...input,
  });
  return result.conflicts;
}

/**
 * Whether a report point's change is provably a Scheduler+ rule firing
 * (matched against a Scheduler+ EVENT_RULE_TRIGGERED event close in time -
 * see report.py's module docstring) or not - "other" doesn't necessarily
 * mean "a person did it", it could equally be a different automation, so
 * the frontend should say "Other" rather than implying a human cause.
 */
export type ReportSource = "rule" | "other";

/** One state transition for a reported entity - see report.py's ReportPoint. */
export interface ReportPoint {
  at: string;
  state: string;
  attributes: Record<string, unknown>;
  source: ReportSource;
  rule_name: string | null;
  schedule_name: string | null;
}

/** One entity's reported history for the requested range - see report.py's EntityReport. */
export interface EntityReport {
  entity_id: string;
  domain: string;
  friendly_name: string;
  points: ReportPoint[];
  no_data: boolean;
  truncated: boolean;
}

/** A full report, as returned by generate_report - see report.py's ReportData. */
export interface Report {
  start_date: string;
  end_date: string;
  entities: EntityReport[];
}

export async function fetchReport(
  hass: HomeAssistant,
  entityIds: string[],
  startDate: string,
  endDate: string,
): Promise<Report> {
  return hass.callWS<Report>({
    type: `${DOMAIN}/generate_report`,
    entities: entityIds,
    start_date: startDate,
    end_date: endDate,
  });
}

/**
 * URL for the same report as a downloadable PDF (report_view.py). A plain
 * string, not a callWS call - the caller (report-card.ts's _downloadPdf)
 * must fetch it with an `Authorization: Bearer <hass.auth access token>`
 * header, the same way Home Assistant's own frontend authenticates its
 * other /api/* calls; a bare navigation/fetch with no token is rejected.
 */
export function reportPdfUrl(entityIds: string[], startDate: string, endDate: string): string {
  const params = new URLSearchParams({
    entities: entityIds.join(","),
    start: startDate,
    end: endDate,
  });
  return `/api/scheduler_plus/report/pdf?${params.toString()}`;
}


/**
 * The site's report logo from Scheduler+'s options (the one on PDF reports) as a
 * PNG data URL, or null if none is set or it can't be fetched.
 */
export async function fetchReportLogo(hass: HomeAssistant): Promise<string | null> {
  try {
    const result = await hass.callWS<{ png: string | null }>({ type: `${DOMAIN}/get_report_logo` });
    return result.png && /^[A-Za-z0-9+/]+={0,2}$/.test(result.png)
      ? `data:image/png;base64,${result.png}`
      : null;
  } catch {
    return null;
  }
}
