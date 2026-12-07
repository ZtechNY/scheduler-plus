import { LitElement, css, html, nothing } from "lit";
import { customElement, property, state } from "lit/decorators.js";

import type { DayCalendar, DayScheduleEvent, HomeAssistant, WeekScheduleDay } from "./api";
import {
  clearOccurrenceEdit,
  fetchDayScheduleWithCalendar,
  fetchReportLogo,
  fetchWeekSchedule,
  formatApiError,
  setOccurrenceEdit,
} from "./api";
import { formatAction } from "./format-action";
import type { PrintLanguage } from "./print-sheet";
import { PRINT_LANGUAGE_LABELS, buildPrintHtml } from "./print-sheet";
import type { DeviceType } from "./types";
import { describeOutdoorCondition } from "./types";

/** "YYYY-MM-DD" for a Date in local time, not UTC (unlike Date#toISOString). */
function localDateIso(date: Date): string {
  const year = date.getFullYear();
  const month = String(date.getMonth() + 1).padStart(2, "0");
  const day = String(date.getDate()).padStart(2, "0");
  return `${year}-${month}-${day}`;
}

/** "YYYY-MM-DD" for the caller's local today. */
function todayIso(): string {
  return localDateIso(new Date());
}

/** "HH:MM" (24h) for an ISO datetime, in local time - a time input's value. */
function localTimeValue(iso: string): string {
  const d = new Date(iso);
  return `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;
}

/** Local "YYYY-MM-DDTHH:MM" for a Date - the shape a one-day "move" takes. */
function localDateTimeValue(d: Date): string {
  return `${localDateIso(d)}T${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;
}

/** Identifies one Day view row (an occurrence, split by device offset). */
function eventKey(event: DayScheduleEvent): string {
  return `${event.schedule_id}|${event.rule_id}|${event.date ?? ""}|${event.offset_minutes ?? 0}`;
}

const PRINT_LANGUAGE_STORAGE_KEY = "scheduler-plus-print-language";

/** The saved print language; localStorage can throw where storage is blocked. */
function loadPrintLanguage(): PrintLanguage {
  try {
    const saved = window.localStorage.getItem(PRINT_LANGUAGE_STORAGE_KEY);
    return saved === "yi" || saved === "both" ? saved : "en";
  } catch {
    return "en";
  }
}

function savePrintLanguage(lang: PrintLanguage): void {
  try {
    window.localStorage.setItem(PRINT_LANGUAGE_STORAGE_KEY, lang);
  } catch {
    // Not remembered between visits - printing still works.
  }
}

/** Renders an ISO datetime's time portion, e.g. "6:00 AM". */
function formatTime(iso: string): string {
  return new Date(iso).toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" });
}

/**
 * Where an ISO datetime falls on a 24h scale for `dayIso`, as 0-100. An
 * overnight event's off_at on the *next* calendar day clips to 100 (the
 * end of this day's bar) rather than wrapping - the following day's own
 * bar starts fresh at 0, it doesn't show the tail of a rule that started
 * the day before.
 */
function dayPositionPct(iso: string, dayIso: string): number {
  const instant = new Date(iso);
  const instantDayIso = localDateIso(instant);
  if (instantDayIso > dayIso) {
    return 100;
  }
  if (instantDayIso < dayIso) {
    return 0;
  }
  const minutesIntoDay = instant.getHours() * 60 + instant.getMinutes();
  return (minutesIntoDay / (24 * 60)) * 100;
}

interface TimelineSegment {
  leftPct: number;
  widthPct: number;
  title: string;
}

/**
 * Builds one event's horizontal-bar segment (or thin point-marker for an
 * on-only/off-only event); null for an occurrence skipped for the day.
 */
function segmentForEvent(event: DayScheduleEvent, dayIso: string): TimelineSegment | null {
  const label = `${event.schedule_name} · ${event.rule_name}`;
  if (event.on_at !== null && event.off_at !== null) {
    const left = dayPositionPct(event.on_at, dayIso);
    const right = dayPositionPct(event.off_at, dayIso);
    return {
      leftPct: left,
      widthPct: Math.max(right - left, 1),
      title: `${label} (${formatTime(event.on_at)} → ${formatTime(event.off_at)})`,
    };
  }
  if (event.on_at !== null) {
    return {
      leftPct: dayPositionPct(event.on_at, dayIso),
      widthPct: 1,
      title: `${label} (on at ${formatTime(event.on_at)})`,
    };
  }
  if (event.off_at === null) {
    return null;
  }
  return {
    leftPct: dayPositionPct(event.off_at, dayIso),
    widthPct: 1,
    title: `${label} (off at ${formatTime(event.off_at)})`,
  };
}

/** One segment per event, for a day's combined bar - see segmentForEvent. */
function timelineSegments(day: WeekScheduleDay): TimelineSegment[] {
  return day.events
    .map((event) => segmentForEvent(event, day.date))
    .filter((segment): segment is TimelineSegment => segment !== null);
}

/** Whether two [on_at, off_at) ISO-datetime windows overlap at all. */
function windowsOverlap(aOn: string, aOff: string, bOn: string, bOff: string): boolean {
  return aOn < bOff && bOn < aOff;
}

/**
 * Whether `event`'s full on/off window overlaps a DIFFERENT schedule's
 * window among `events` - false for an on-only/off-only event, since a
 * single moment can't meaningfully "overlap" a window.
 */
function eventOverlapsOtherSchedule(event: DayScheduleEvent, events: DayScheduleEvent[]): boolean {
  const { on_at: onAt, off_at: offAt, schedule_id: scheduleId } = event;
  if (onAt === null || offAt === null) {
    return false;
  }
  return events.some((other) => {
    if (other.schedule_id === scheduleId || other.on_at === null || other.off_at === null) {
      return false;
    }
    return windowsOverlap(onAt, offAt, other.on_at, other.off_at);
  });
}

interface ScheduleSwimlane {
  scheduleId: string;
  scheduleName: string;
  segments: (TimelineSegment & { conflict: boolean })[];
}

/**
 * Groups a day's events into one row per schedule ("swimlane"), each row's
 * bars built the same way timelineSegments builds a week-day's single
 * combined bar - but kept separate per schedule here, specifically so two
 * zones running at the same time show as two parallel bars rather than
 * one shared row where an overlap can only be told apart by hovering.
 * Segments whose full on/off window overlaps a DIFFERENT schedule's are
 * flagged `conflict`, so the row-per-schedule layout can call the overlap
 * out visually rather than leaving it to be spotted by eye - an on-only/
 * off-only point marker is never flagged, since a single moment can't
 * meaningfully "overlap" a window.
 */
function scheduleSwimlanes(events: DayScheduleEvent[], dayIso: string): ScheduleSwimlane[] {
  const bySchedule = new Map<string, DayScheduleEvent[]>();
  for (const event of events) {
    const list = bySchedule.get(event.schedule_id);
    if (list) {
      list.push(event);
    } else {
      bySchedule.set(event.schedule_id, [event]);
    }
  }

  return [...bySchedule.values()]
    .map((scheduleEvents): ScheduleSwimlane => {
      // Every group started from `[event]` in the loop above, so this is
      // always non-empty - the assertion just tells the (array-index-wary)
      // compiler what that construction already guarantees.
      const [{ schedule_id: scheduleId, schedule_name: scheduleName }] = scheduleEvents as [
        DayScheduleEvent,
        ...DayScheduleEvent[],
      ];
      const segments = scheduleEvents.flatMap((event): (TimelineSegment & { conflict: boolean })[] => {
        const segment = segmentForEvent(event, dayIso);
        return segment ? [{ ...segment, conflict: eventOverlapsOtherSchedule(event, events) }] : [];
      });
      return { scheduleId, scheduleName, segments };
    })
    .sort((a, b) => a.scheduleName.localeCompare(b.scheduleName));
}

/**
 * Caps a long entity-name list at `max` visible names, e.g. a schedule
 * covering twenty rooms - `full` (all names, comma-separated) goes in a
 * title tooltip so nothing is actually hidden, just decluttered by default.
 */
function summarizeEntityNames(
  names: string[],
  max = 4,
): { visible: string; full: string; overflow: number } {
  const full = names.join(", ");
  if (names.length <= max) {
    return { visible: full, full, overflow: 0 };
  }
  return { visible: names.slice(0, max).join(", "), full, overflow: names.length - max };
}

/**
 * How events group in the report. Light and switch are merged into one
 * "Lights & Switches" bucket - most users don't think in terms of that
 * technical distinction, they just think "things that turn on and off".
 * Climate stays on its own since it's genuinely a different kind of
 * control (HVAC mode/temperature, not just on/off).
 */
type ReportGroup = "devices" | "climate";

const REPORT_GROUPS: readonly ReportGroup[] = ["devices", "climate"];

const REPORT_GROUP_LABELS: Record<ReportGroup, string> = {
  devices: "Lights & Switches",
  climate: "Climate",
};

function reportGroupFor(deviceType: DeviceType): ReportGroup {
  return deviceType === "climate" ? "climate" : "devices";
}

type ReportFilter = "all" | ReportGroup;

const REPORT_FILTERS: readonly ReportFilter[] = ["all", ...REPORT_GROUPS];

const REPORT_FILTER_LABELS: Record<ReportFilter, string> = {
  all: "All",
  ...REPORT_GROUP_LABELS,
};

/**
 * Read-only "Day view" report: pick a date (and optionally a device type),
 * see every rule occurrence across all schedules for that day, grouped by
 * device type. Purely a reporting view - it fetches from
 * scheduler_plus/get_day_schedule and never mutates anything, unlike every
 * other dialog in this card.
 */
@customElement("scheduler-plus-day-view")
export class SchedulerPlusDayView extends LitElement {
  @property({ attribute: false }) hass!: HomeAssistant;

  /** The owning card's own device filter, if configured - see scheduler-plus-card.ts. */
  @property({ attribute: false }) entityFilter?: string[];

  @state() private _open = false;

  @state() private _viewMode: "day" | "week" = "day";

  @state() private _date = todayIso();

  @state() private _reportFilter: ReportFilter = "all";

  @state() private _events: DayScheduleEvent[] = [];

  @state() private _weekDays: WeekScheduleDay[] = [];

  @state() private _calendar?: DayCalendar;

  /** The row whose "Change time" panel is open. */
  @state() private _editingKey?: string;

  @state() private _editOn = "";

  @state() private _editOff = "";

  /** The row with a one-day edit being saved. */
  @state() private _busyKey?: string;

  @state() private _editError?: { key: string; message: string };

  @state() private _printLanguage: PrintLanguage = "en";

  @state() private _loading = false;

  @state() private _error?: string;

  public showDialog(): void {
    this._printLanguage = loadPrintLanguage();
    this._editingKey = undefined;
    this._editError = undefined;
    this._viewMode = "day";
    this._date = todayIso();
    this._reportFilter = "all";
    this._open = true;
    void this._load();
  }

  private _closeDialog = (): void => {
    this._open = false;
  };

  /** The entity's friendly name, falling back to its entity_id if unknown. */
  private _entityName(entityId: string): string {
    const friendlyName = this.hass.states[entityId]?.attributes.friendly_name;
    return typeof friendlyName === "string" ? friendlyName : entityId;
  }

  /**
   * Applies the report-group filter and the card's own device filter, the
   * same two client-side filters day and week mode both need - neither is
   * something the backend endpoints take directly: "Lights & Switches"
   * spans two backend DeviceTypes (no single value to send), and the
   * card's entity filter is a card-level (per-dashboard-page) concern.
   */
  private _matchesFilters(event: DayScheduleEvent): boolean {
    if (this._reportFilter !== "all" && reportGroupFor(event.device_type) !== this._reportFilter) {
      return false;
    }
    const filter = this.entityFilter;
    if (filter && filter.length > 0 && !event.entities.some((id) => filter.includes(id))) {
      return false;
    }
    return true;
  }

  private async _load(): Promise<void> {
    this._loading = true;
    this._error = undefined;
    try {
      if (this._viewMode === "day") {
        const result = await fetchDayScheduleWithCalendar(this.hass, this._date);
        this._calendar = result.calendar;
        this._events = result.events.filter((event) => this._matchesFilters(event));
      } else {
        const days = await fetchWeekSchedule(this.hass, this._date);
        this._weekDays = days.map((day) => ({
          ...day,
          events: day.events.filter((event) => this._matchesFilters(event)),
        }));
      }
    } catch (err) {
      this._error = err instanceof Error ? err.message : String(err);
    } finally {
      this._loading = false;
    }
  }

  private _handleViewModeChange = (mode: "day" | "week"): void => {
    this._viewMode = mode;
    void this._load();
  };

  private _handleDateChange = (e: Event): void => {
    this._date = (e.target as HTMLInputElement).value;
    void this._load();
  };

  private _handleReportFilterChange = (e: Event): void => {
    this._reportFilter = (e.target as HTMLSelectElement).value as ReportFilter;
    void this._load();
  };

  /** One-day edits can't be made for dates already over. */
  private _canEdit(event: DayScheduleEvent): boolean {
    if (!event.date) return false;
    const yesterday = new Date();
    yesterday.setDate(yesterday.getDate() - 1);
    return event.date >= localDateIso(yesterday);
  }

  private async _runEdit(event: DayScheduleEvent, work: () => Promise<unknown>): Promise<void> {
    const key = eventKey(event);
    this._busyKey = key;
    this._editError = undefined;
    try {
      await work();
      this._editingKey = undefined;
      await this._load();
    } catch (err) {
      this._editError = { key, message: formatApiError(err) };
    } finally {
      this._busyKey = undefined;
    }
  }

  private _occurrenceKey(event: DayScheduleEvent) {
    return { schedule_id: event.schedule_id, rule_id: event.rule_id, date: event.date! };
  }

  private _skipDay(event: DayScheduleEvent): void {
    void this._runEdit(event, () =>
      setOccurrenceEdit(this.hass, { ...this._occurrenceKey(event), side: "all", action: "skip" }),
    );
  }

  /** Each press adds 30 minutes to the day's delay. */
  private _delayDay(event: DayScheduleEvent): void {
    const current = event.edits?.all?.action === "delay" ? (event.edits.all.minutes ?? 0) : 0;
    void this._runEdit(event, () =>
      setOccurrenceEdit(this.hass, {
        ...this._occurrenceKey(event),
        side: "all",
        action: "delay",
        minutes: current + 30,
      }),
    );
  }

  private _restoreDay(event: DayScheduleEvent): void {
    void this._runEdit(event, () => clearOccurrenceEdit(this.hass, this._occurrenceKey(event)));
  }

  private _openChangeTime(event: DayScheduleEvent): void {
    const key = eventKey(event);
    if (this._editingKey === key) {
      this._editingKey = undefined;
      return;
    }
    const on = event.on_at ?? event.planned_on_at;
    const off = event.off_at ?? event.planned_off_at;
    this._editOn = on ? localTimeValue(on) : "";
    this._editOff = off ? localTimeValue(off) : "";
    this._editingKey = key;
    this._editError = undefined;
  }

  /**
   * Moves each changed side to its new time, for this day only. The time
   * shown includes this row's device offset, but the edit moves the rule
   * itself, so the offset is taken back off before sending. The side that
   * would otherwise cross the other is sent first.
   */
  private _saveChangeTime(event: DayScheduleEvent): void {
    const offset = event.offset_minutes ?? 0;
    const target = (iso: string | null | undefined, value: string): Date | null => {
      if (!iso || !value) return null;
      const moved = new Date(`${localDateIso(new Date(iso))}T${value}`);
      return localTimeValue(iso) === value ? null : moved;
    };
    const onIso = event.on_at ?? event.planned_on_at;
    const offIso = event.off_at ?? event.planned_off_at;
    const newOn = target(onIso, this._editOn);
    const newOff = target(offIso, this._editOff);
    const send = (side: "on" | "off", at: Date) =>
      setOccurrenceEdit(this.hass, {
        ...this._occurrenceKey(event),
        side,
        action: "move",
        at: localDateTimeValue(new Date(at.getTime() - offset * 60_000)),
      });
    void this._runEdit(event, async () => {
      const offFirst = newOn !== null && offIso !== null && offIso !== undefined && newOn >= new Date(offIso);
      if (offFirst && newOff) await send("off", newOff);
      if (newOn) await send("on", newOn);
      if (!offFirst && newOff) await send("off", newOff);
    });
  }

  private _handlePrintLanguageChange = (e: Event): void => {
    this._printLanguage = (e.target as HTMLSelectElement).value as PrintLanguage;
    savePrintLanguage(this._printLanguage);
  };

  /** Opens the current day or week as a printable page (respecting the filters). */
  private _print = (): void => {
    const days: WeekScheduleDay[] =
      this._viewMode === "day"
        ? [{ date: this._date, events: this._events, calendar: this._calendar }]
        : this._weekDays;
    // Open the window now, while the click still counts, or pop-up blockers stop it.
    const page = window.open("", "_blank");
    if (!page) {
      this._error = "Allow pop-ups for Home Assistant to print.";
      return;
    }
    const language = this._printLanguage;
    this._printLogo ??= fetchReportLogo(this.hass);
    void this._printLogo.then((logo) => {
      if (page.closed) return;
      page.document.open();
      page.document.write(
        buildPrintHtml(days, language, (id) => this._entityName(id), { logo }),
      );
      page.document.close();
      page.focus();
      // Let the logo load before the print dialog opens.
      page.setTimeout(() => page.print(), 350);
    });
  };

  /** The site's report logo, fetched once per dialog. */
  private _printLogo?: Promise<string | null>;

  /** "26 Kislev 5787 · כ״ו כסלו · Chanuka" for a header. */
  private _renderCalendarLine(calendar: DayCalendar | undefined) {
    if (!calendar) return nothing;
    const notes = [
      ...calendar.holidays.map((h) => h.en),
      ...(calendar.parsha ? [`Parshas ${calendar.parsha.en}`] : []),
    ];
    return html`
      <div class="calendar-line">
        <span>${calendar.hebrew_date.en}</span>
        ${notes.length ? html`<span class="calendar-notes">${notes.join(" · ")}</span>` : nothing}
      </div>
    `;
  }

  protected override render() {
    if (!this._open) {
      return nothing;
    }
    return html`
      <ha-dialog open @closed=${this._closeDialog}>
        <div class="form">
          <div class="dialog-title">Day view</div>

          <div class="view-toggle">
            <button
              type="button"
              class="day-chip ${this._viewMode === "day" ? "active" : ""}"
              @click=${() => this._handleViewModeChange("day")}
            >
              Day
            </button>
            <button
              type="button"
              class="day-chip ${this._viewMode === "week" ? "active" : ""}"
              @click=${() => this._handleViewModeChange("week")}
            >
              Week
            </button>
          </div>

          <div class="controls">
            <div class="control">
              <label class="field-label" for="day-view-date">
                ${this._viewMode === "week" ? "Week starting" : "Date"}
              </label>
              <input
                id="day-view-date"
                type="date"
                class="native-input"
                .value=${this._date}
                @change=${this._handleDateChange}
              />
            </div>
            <div class="control">
              <label class="field-label" for="day-view-device-type">Device type</label>
              <select
                id="day-view-device-type"
                class="native-select"
                .value=${this._reportFilter}
                @change=${this._handleReportFilterChange}
              >
                ${REPORT_FILTERS.map(
                  (filter) => html`<option value=${filter}>${REPORT_FILTER_LABELS[filter]}</option>`,
                )}
              </select>
            </div>
          </div>

          ${this._viewMode === "day" ? this._renderCalendarLine(this._calendar) : nothing}

          <div class="content">
            ${this._viewMode === "day" ? this._renderContent() : this._renderWeekContent()}
          </div>

          <div class="dialog-actions">
            <select
              class="native-select print-language"
              aria-label="Print language"
              .value=${this._printLanguage}
              @change=${this._handlePrintLanguageChange}
            >
              ${(Object.keys(PRINT_LANGUAGE_LABELS) as PrintLanguage[]).map(
                (lang) => html`<option value=${lang} ?selected=${lang === this._printLanguage}>
                  ${PRINT_LANGUAGE_LABELS[lang]}
                </option>`,
              )}
            </select>
            <button type="button" class="btn" ?disabled=${this._loading} @click=${this._print}>
              Print
            </button>
            <span class="spacer"></span>
            <button type="button" class="btn" @click=${this._closeDialog}>Close</button>
          </div>
        </div>
      </ha-dialog>
    `;
  }

  private _renderContent() {
    if (this._loading) {
      return html`<div class="placeholder">Loading…</div>`;
    }
    if (this._error) {
      return html`<div class="placeholder error">${this._error}</div>`;
    }
    if (this._events.length === 0) {
      return html`<div class="placeholder">No activity scheduled for this day.</div>`;
    }

    const groups = REPORT_GROUPS.map((group) => ({
      group,
      events: this._events
        .filter((event) => reportGroupFor(event.device_type) === group)
        .sort((a, b) =>
          (a.on_at ?? a.off_at ?? a.planned_on_at ?? "").localeCompare(
            b.on_at ?? b.off_at ?? b.planned_on_at ?? "",
          ),
        ),
    })).filter((g) => g.events.length > 0);

    return html`
      ${this._renderDayTimeline()}
      ${groups.map(
        (g) => html`
          <div class="group">
            <h3 class="group-title">${REPORT_GROUP_LABELS[g.group]}</h3>
            <ul class="events">
              ${g.events.map((event) => this._renderEvent(event))}
            </ul>
          </div>
        `,
      )}
    `;
  }

  /**
   * One timeline row per schedule for the selected day - see
   * scheduleSwimlanes' docstring for why this is separate from the
   * week view's single combined bar per day. Reuses the week view's
   * .day-timeline styling for each row so the two views read as the same
   * visual language, just at different granularities.
   */
  private _renderDayTimeline() {
    const lanes = scheduleSwimlanes(this._events, this._date);
    const isToday = this._date === todayIso();
    const now = new Date();
    const nowPct = isToday ? ((now.getHours() * 60 + now.getMinutes()) / (24 * 60)) * 100 : null;
    return html`
      <div class="swimlanes">
        ${lanes.map(
          (lane) => html`
            <div class="swimlane">
              <span class="swimlane-label" title=${lane.scheduleName}>${lane.scheduleName}</span>
              <div class="day-timeline" title="12 AM to 12 AM">
                <span class="day-timeline-tick" style="left: 25%"></span>
                <span class="day-timeline-tick" style="left: 50%"></span>
                <span class="day-timeline-tick" style="left: 75%"></span>
                ${lane.segments.map(
                  (seg) => html`
                    <span
                      class="day-timeline-segment ${seg.conflict ? "conflict" : ""}"
                      style="left: ${seg.leftPct}%; width: ${seg.widthPct}%"
                      title="${seg.conflict ? "⚠ Overlaps another schedule - " : ""}${seg.title}"
                    ></span>
                  `,
                )}
                ${nowPct !== null
                  ? html`<span class="day-timeline-now" style="left: ${nowPct}%" title="Now"></span>`
                  : nothing}
              </div>
            </div>
          `,
        )}
      </div>
    `;
  }

  private _renderWeekContent() {
    if (this._loading) {
      return html`<div class="placeholder">Loading…</div>`;
    }
    if (this._error) {
      return html`<div class="placeholder error">${this._error}</div>`;
    }
    if (this._weekDays.every((day) => day.events.length === 0)) {
      return html`<div class="placeholder">No activity scheduled this week.</div>`;
    }
    return html`
      <div class="week-list">${this._weekDays.map((day) => this._renderWeekDay(day))}</div>
    `;
  }

  private _renderWeekDay(day: WeekScheduleDay) {
    const label = new Date(`${day.date}T00:00:00`).toLocaleDateString(undefined, {
      weekday: "long",
      month: "short",
      day: "numeric",
    });
    const isToday = day.date === todayIso();
    const sorted = [...day.events].sort((a, b) =>
      (a.on_at ?? a.off_at ?? a.planned_on_at ?? "").localeCompare(
        b.on_at ?? b.off_at ?? b.planned_on_at ?? "",
      ),
    );
    const segments = timelineSegments(day);
    const now = new Date();
    const nowPct = isToday ? ((now.getHours() * 60 + now.getMinutes()) / (24 * 60)) * 100 : null;
    return html`
      <div class="week-day">
        <div class="week-day-header">
          <span class=${isToday ? "today" : ""}>${label}</span>
          ${isToday ? html`<span class="today-badge">Today</span>` : nothing}
        </div>
        ${this._renderCalendarLine(day.calendar)}
        <div class="day-timeline" title="12 AM to 12 AM">
          <span class="day-timeline-tick" style="left: 25%"></span>
          <span class="day-timeline-tick" style="left: 50%"></span>
          <span class="day-timeline-tick" style="left: 75%"></span>
          ${segments.map(
            (seg) => html`
              <span
                class="day-timeline-segment"
                style="left: ${seg.leftPct}%; width: ${seg.widthPct}%"
                title=${seg.title}
              ></span>
            `,
          )}
          ${nowPct !== null
            ? html`<span class="day-timeline-now" style="left: ${nowPct}%" title="Now"></span>`
            : nothing}
        </div>
        ${sorted.length === 0
          ? html`<div class="placeholder small">Nothing scheduled</div>`
          : html`<ul class="events">${sorted.map((event) => this._renderEvent(event))}</ul>`}
      </div>
    `;
  }

  private _renderEvent(event: DayScheduleEvent) {
    const overnight =
      event.on_at !== null &&
      event.off_at !== null &&
      event.off_at.slice(0, 10) !== event.on_at.slice(0, 10);
    const action = formatAction(event.device_type, event.action);
    const entities = summarizeEntityNames(event.entities.map((id) => this._entityName(id)));
    const edits = event.edits ?? {};
    const skippedDay = edits.all?.action === "skip";
    const edited = Object.keys(edits).length > 0;
    const key = eventKey(event);
    const busy = this._busyKey === key;
    const planned =
      event.planned_on_at && event.planned_off_at
        ? `${formatTime(event.planned_on_at)} → ${formatTime(event.planned_off_at)}`
        : event.planned_on_at
          ? `on at ${formatTime(event.planned_on_at)}`
          : event.planned_off_at
            ? `off at ${formatTime(event.planned_off_at)}`
            : "";
    return html`
      <li class="event ${skippedDay ? "skipped" : ""}">
        <div class="event-top">
          <span class="event-time">
            ${skippedDay || (event.on_at === null && event.off_at === null)
              ? html`Skipped this day`
              : event.on_at !== null && event.off_at !== null
                ? html`${formatTime(event.on_at)} → ${formatTime(event.off_at)}`
                : event.on_at !== null
                  ? html`On at ${formatTime(event.on_at)}${event.off_enabled
                      ? html` <span class="hint">· off skipped</span>`
                      : nothing}`
                  : html`Off at ${formatTime(event.off_at!)}${event.on_enabled
                      ? html` <span class="hint">· on skipped</span>`
                      : nothing}`}
          </span>
          ${overnight ? html`<span class="hint">next day</span>` : nothing}
          ${event.offset_minutes
            ? html`<span class="hint">${event.offset_minutes > 0 ? "+" : ""}${event.offset_minutes} min stagger</span>`
            : nothing}
        </div>
        ${edited && planned
          ? html`<span class="edit-note">Changed for this day only · usually ${planned}</span>`
          : nothing}
        <span class="event-name">${event.schedule_name} · ${event.rule_name}</span>
        ${action ? html`<span class="event-action">${action}</span>` : nothing}
        ${event.outdoor_condition
          ? html`<span class="event-action">${describeOutdoorCondition(event.outdoor_condition)}</span>`
          : nothing}
        <span class="event-entities" title=${entities.full}>
          ${entities.visible}${entities.overflow > 0
            ? html` <span class="event-entities-more">+${entities.overflow} more</span>`
            : nothing}
        </span>
        ${this._canEdit(event) ? this._renderEventActions(event, edited, skippedDay, busy) : nothing}
        ${this._editError?.key === key
          ? html`<span class="edit-error">${this._editError.message}</span>`
          : nothing}
      </li>
    `;
  }

  /** Skip / Delay 30 min / Change time / Restore - for this one day only. */
  private _renderEventActions(
    event: DayScheduleEvent,
    edited: boolean,
    skippedDay: boolean,
    busy: boolean,
  ) {
    const editing = this._editingKey === eventKey(event);
    const canMove = !event.time_plan;
    return html`
      <div class="event-actions">
        ${skippedDay
          ? nothing
          : html`
              <button type="button" class="chip-btn" ?disabled=${busy} @click=${() => this._skipDay(event)}>
                Skip this day
              </button>
              <button type="button" class="chip-btn" ?disabled=${busy} @click=${() => this._delayDay(event)}>
                Delay 30 min
              </button>
              ${canMove
                ? html`<button
                    type="button"
                    class="chip-btn ${editing ? "active" : ""}"
                    ?disabled=${busy}
                    @click=${() => this._openChangeTime(event)}
                  >
                    Change time
                  </button>`
                : nothing}
            `}
        ${edited
          ? html`<button type="button" class="chip-btn" ?disabled=${busy} @click=${() => this._restoreDay(event)}>
              Restore
            </button>`
          : nothing}
      </div>
      ${editing
        ? html`
            <div class="change-time">
              ${event.on_enabled !== false
                ? html`<label>
                    On
                    <input
                      type="time"
                      class="native-input"
                      .value=${this._editOn}
                      @input=${(e: Event) => {
                        this._editOn = (e.target as HTMLInputElement).value;
                      }}
                    />
                  </label>`
                : nothing}
              ${event.off_enabled !== false
                ? html`<label>
                    Off
                    <input
                      type="time"
                      class="native-input"
                      .value=${this._editOff}
                      @input=${(e: Event) => {
                        this._editOff = (e.target as HTMLInputElement).value;
                      }}
                    />
                  </label>`
                : nothing}
              <button type="button" class="btn" ?disabled=${busy} @click=${() => this._saveChangeTime(event)}>
                Save for this day
              </button>
              <span class="hint">Only this day changes; the rule stays as it is.</span>
            </div>
          `
        : nothing}
    `;
  }

  static override styles = css`
    .form {
      display: flex;
      flex-direction: column;
      gap: 16px;
      min-width: 320px;
      max-width: min(92vw, 520px);
    }
    .dialog-title {
      font-size: 1.25rem;
      font-weight: 500;
      color: var(--primary-text-color);
    }
    .view-toggle {
      display: flex;
      gap: 4px;
    }
    .day-chip {
      font: inherit;
      color: var(--primary-text-color);
      background: var(--card-background-color);
      border: 1px solid var(--divider-color);
      border-radius: 16px;
      padding: 6px 12px;
      cursor: pointer;
    }
    .day-chip.active {
      color: var(--text-primary-color, #fff);
      background: var(--primary-color);
      border-color: var(--primary-color);
    }
    .week-list {
      display: flex;
      flex-direction: column;
      gap: 14px;
    }
    .week-day {
      border: 1px solid var(--divider-color);
      border-radius: 10px;
      padding: 10px 12px;
    }
    .week-day-header {
      display: flex;
      align-items: center;
      gap: 8px;
      margin-bottom: 8px;
      font-size: 0.9em;
      font-weight: 600;
      color: var(--primary-text-color);
    }
    .week-day-header .today {
      color: var(--primary-color);
    }
    .today-badge {
      font-size: 0.68em;
      font-weight: 700;
      text-transform: uppercase;
      letter-spacing: 0.03em;
      color: var(--text-primary-color, #fff);
      background: var(--primary-color);
      padding: 2px 8px;
      border-radius: 10px;
    }
    .placeholder.small {
      padding: 0;
      font-size: 0.85em;
      text-align: left;
    }
    .day-timeline {
      position: relative;
      height: 8px;
      margin-bottom: 10px;
      border-radius: 4px;
      background: var(--secondary-background-color, rgba(0, 0, 0, 0.06));
      overflow: hidden;
    }
    .day-timeline-tick {
      position: absolute;
      top: 0;
      bottom: 0;
      width: 1px;
      background: var(--card-background-color);
      opacity: 0.6;
    }
    .day-timeline-segment {
      position: absolute;
      top: 0;
      bottom: 0;
      min-width: 3px;
      border-radius: 3px;
      background: var(--primary-color);
      opacity: 0.8;
    }
    .day-timeline-now {
      position: absolute;
      top: -2px;
      bottom: -2px;
      width: 2px;
      background: var(--error-color, #db4437);
      border-radius: 1px;
    }
    .day-timeline-segment.conflict {
      background: var(--warning-color, #ffa600);
      opacity: 1;
    }
    .swimlanes {
      display: flex;
      flex-direction: column;
      gap: 8px;
      margin-bottom: 18px;
    }
    .swimlane {
      display: grid;
      grid-template-columns: minmax(0, 100px) 1fr;
      align-items: center;
      gap: 8px;
    }
    .swimlane-label {
      font-size: 0.78em;
      color: var(--secondary-text-color);
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }
    .swimlane .day-timeline {
      margin-bottom: 0;
    }
    .controls {
      display: flex;
      gap: 12px;
    }
    .control {
      flex: 1;
      display: flex;
      flex-direction: column;
      gap: 4px;
    }
    .field-label {
      font-size: 0.85em;
      color: var(--secondary-text-color);
    }
    .native-select,
    .native-input {
      font: inherit;
      color: var(--primary-text-color);
      background: var(--card-background-color);
      border: 1px solid var(--divider-color);
      border-radius: 4px;
      padding: 8px;
    }
    .content {
      min-height: 80px;
    }
    .placeholder {
      padding: 16px 0;
      color: var(--secondary-text-color);
      text-align: center;
    }
    .placeholder.error {
      color: var(--error-color);
    }
    .group {
      margin-bottom: 18px;
    }
    .group:last-child {
      margin-bottom: 0;
    }
    .group-title {
      margin: 0 0 8px;
      font-size: 0.8em;
      font-weight: 600;
      text-transform: uppercase;
      letter-spacing: 0.03em;
      color: var(--secondary-text-color);
    }
    ul.events {
      list-style: none;
      margin: 0;
      padding: 0;
      display: flex;
      flex-direction: column;
      gap: 6px;
    }
    .event {
      display: flex;
      flex-direction: column;
      gap: 3px;
      padding: 10px 12px;
      border-radius: 8px;
      background: var(--secondary-background-color, rgba(0, 0, 0, 0.035));
    }
    .event-top {
      display: flex;
      align-items: baseline;
      gap: 8px;
    }
    .event-time {
      font-weight: 600;
      font-size: 0.9em;
      color: var(--primary-color);
    }
    .event-name {
      font-size: 0.9em;
      font-weight: 500;
      color: var(--primary-text-color);
    }
    .event-action {
      font-size: 0.85em;
      color: var(--primary-color);
    }
    .event-entities {
      font-size: 0.8em;
      color: var(--secondary-text-color);
    }
    .event-entities-more {
      font-style: italic;
    }
    .hint {
      font-size: 0.85em;
      color: var(--secondary-text-color);
    }
    .calendar-line {
      display: flex;
      flex-wrap: wrap;
      gap: 4px 10px;
      font-size: 0.85em;
      color: var(--secondary-text-color);
      margin: -6px 0 6px;
    }
    .calendar-notes {
      font-weight: 600;
      color: var(--primary-color);
    }
    .event.skipped .event-time {
      color: var(--secondary-text-color);
      text-decoration: line-through;
    }
    .edit-note {
      font-size: 0.8em;
      color: var(--warning-color, #b26a00);
    }
    .edit-error {
      font-size: 0.8em;
      color: var(--error-color);
    }
    .event-actions {
      display: flex;
      flex-wrap: wrap;
      gap: 6px;
      margin-top: 4px;
    }
    .chip-btn {
      font: inherit;
      font-size: 0.78em;
      color: var(--primary-color);
      background: transparent;
      border: 1px solid var(--divider-color);
      border-radius: 14px;
      padding: 3px 10px;
      cursor: pointer;
    }
    .chip-btn.active {
      border-color: var(--primary-color);
    }
    .chip-btn:disabled {
      opacity: 0.5;
      cursor: default;
    }
    .change-time {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 8px;
      margin-top: 6px;
      font-size: 0.85em;
    }
    .change-time label {
      display: flex;
      align-items: center;
      gap: 4px;
    }
    .spacer {
      flex: 1;
    }
    .print-language {
      padding: 6px;
    }
    .dialog-actions {
      display: flex;
      justify-content: flex-end;
      align-items: center;
      gap: 8px;
      padding-top: 8px;
      border-top: 1px solid var(--divider-color);
    }
    .btn {
      font: inherit;
      font-weight: 500;
      font-size: 14px;
      padding: 8px 16px;
      border-radius: 6px;
      border: 1px solid var(--divider-color);
      background: var(--card-background-color);
      color: var(--primary-text-color);
      cursor: pointer;
    }
    .btn:hover {
      background: var(--secondary-background-color, rgba(0, 0, 0, 0.06));
    }
  `;
}

declare global {
  interface HTMLElementTagNameMap {
    "scheduler-plus-day-view": SchedulerPlusDayView;
  }
}
