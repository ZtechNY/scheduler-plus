import {
  mdiArrowLeft,
  mdiCalendar,
  mdiChevronDown,
  mdiChevronRight,
  mdiDeleteOutline,
  mdiMagnify,
  mdiPencil,
  mdiPauseCircleOutline,
  mdiPlayCircleOutline,
  mdiPlus,
  mdiRestore,
} from "@mdi/js";
import { LitElement, css, html, nothing, svg } from "lit";
import { customElement, property, state } from "lit/decorators.js";
import {
  fetchModes,
  fetchSchedules,
  fetchWeekSchedule,
  fetchDaySchedule,
  saveMode,
  deleteMode,
  setModeDate,
  setModeEnabled,
  formatApiError,
} from "./api";
import type { HomeAssistant, OperatingMode, ModesResult, DayScheduleEvent } from "./api";
import type { Schedule, Weekday } from "./types";
import { ALL_DEVICE_DOMAINS } from "./types";
import "./entity-multi-picker";
import { formatAction } from "./format-action";
import {
  DISPLAY_WEEKDAYS,
  SHORT_WEEKDAY_LABELS,
  addDays,
  buildWeekStrip,
  findNextScheduledDay,
  formatPlural,
  formatRepeatDays,
  formatShortDate,
  fullWeekdayLabel,
  getScheduleRole,
  isModeActive,
  isModeOverridden,
  normalizeWeekdays,
  partitionModeSchedules,
  pausedNotice,
  scopeToDevices,
  splitBidiText,
  summarizeSchedule,
} from "./modes-helpers";
import type { ModeScheduleRole } from "./modes-helpers";

/**
 * Starting points offered when no mode exists yet - purely a head start on
 * typing, never anything the backend knows about. Overridable per card via
 * `mode_presets`.
 */
const DEFAULT_MODE_PRESETS = [
  "No school",
  "Short day",
  "Bris",
  "Chasunah",
  "Rabbi here",
  "Rabbi away",
  "Friday night Tish",
];

/** How often the outlook re-polls while the tab is visible. */
const REFRESH_MS = 30000;

interface DashboardConfig {
  type?: string;
  title?: string;
  modes?: string[];
  mode_presets?: string[];
  show_devices?: boolean;
  /** Hide the whole Modes section (the outlook and devices stay). */
  show_modes?: boolean;
  /**
   * Only these devices appear in the outlook and live devices (empty/unset:
   * all). Home Assistant can't hide devices per user, so a card on a room's
   * page is scoped by this instead - same as the Scheduler+ card's filter.
   */
  entities?: string[];
  default_view?: DashboardView;
}

/** Outlook rows shown before "Show all". */
const OUTLOOK_PREVIEW_ROWS = 8;
/** Device tiles shown before "Show all". */
const DEVICE_PREVIEW_TILES = 12;

type DeviceFilter = "all" | "on" | "off";

type DashboardView = "now" | "24h" | "week";

/** Days of forecast each view needs beyond today - see _fetchEvents. */
const VIEW_SPAN: Record<DashboardView, number> = { now: 0, "24h": 1, week: 7 };

function renderIcon(path: string, size = 18) {
  return html`<svg
    class="icon"
    viewBox="0 0 24 24"
    width=${size}
    height=${size}
    aria-hidden="true"
  >
    ${svg`<path fill="currentColor" d=${path}></path>`}
  </svg>`;
}

/**
 * Render mixed Hebrew/Arabic + English text with isolated RTL runs so
 * numbers, dashes, and parentheticals stay in natural reading order.
 */
function renderBidi(text: string) {
  const segments = splitBidiText(text);
  if (!segments.length) return nothing;
  return html`<span class="bidi-text" dir="ltr"
    >${segments.map((seg) =>
      seg.rtl ? html`<bdi dir="rtl">${seg.text}</bdi>` : seg.text,
    )}</span
  >`;
}

function isDeviceActive(stateVal: string | undefined): boolean {
  if (!stateVal) return false;
  const s = stateVal.toLowerCase();
  return !["off", "unavailable", "unknown", "idle", "standby"].includes(s);
}

@customElement("scheduler-plus-dashboard-card")
export class SchedulerPlusDashboard extends LitElement {
  @property({ attribute: false }) hass?: HomeAssistant;
  /**
   * Set when the main Scheduler+ card embeds this inside its Modes tab.
   * The outer ha-card chrome then belongs to the host card.
   */
  @property({ type: Boolean, reflect: true }) embedded = false;
  /** Display options from the host Scheduler+ card when embedded (show_modes, show_devices). */
  @property({ attribute: false }) hostConfig?: Pick<
    DashboardConfig,
    "show_modes" | "show_devices" | "entities"
  >;

  @state() private _config: DashboardConfig = {};
  @state() private _modes: OperatingMode[] = [];
  @state() private _schedules: Schedule[] = [];
  @state() private _events: DayScheduleEvent[] = [];
  @state() private _date = "";
  @state() private _today = "";
  @state() private _timezone = "UTC";
  @state() private _view: DashboardView = "24h";
  @state() private _error = "";
  @state() private _notice = "";
  @state() private _busy = false;
  @state() private _loaded = false;
  @state() private _editing: OperatingMode | null = null;
  @state() private _scheduleSearch = "";
  @state() private _showOtherSchedules = false;
  @state() private _confirmDelete = false;
  @state() private _devicesOpen = false;
  @state() private _devicesShowAll = false;
  @state() private _deviceFilter: DeviceFilter = "all";
  @state() private _outlookShowAll = false;
  /** The mode whose card is asking "Delete?". */
  @state() private _confirmDeleteCard: string | null = null;

  private _timer?: ReturnType<typeof setInterval>;
  private _loading = false;
  private _epoch = 0;

  setConfig(config: DashboardConfig) {
    this._config = config;
    this._view = config.default_view ?? "24h";
  }

  static getConfigElement() {
    return document.createElement("scheduler-plus-dashboard-editor");
  }

  static getStubConfig() {
    return {
      title: "Operations dashboard",
      default_view: "24h",
      show_devices: true,
    };
  }

  getCardSize() {
    return 8;
  }

  override connectedCallback() {
    super.connectedCallback();
    this._timer = setInterval(this._tick, REFRESH_MS);
    document.addEventListener("visibilitychange", this._tick);
    if (this.hass) void this._load();
  }

  override disconnectedCallback() {
    super.disconnectedCallback();
    clearInterval(this._timer);
    document.removeEventListener("visibilitychange", this._tick);
    this._epoch++;
  }

  private _tick = () => {
    if (!document.hidden) void this._load();
  };

  protected override updated(changed: Map<string, unknown>) {
    if (changed.has("hass") && !this._loaded && !this._loading) {
      void this._load();
    }
  }

  private async _fetchEvents(today: string): Promise<DayScheduleEvent[]> {
    const hass = this.hass!;
    if (this._view === "week") {
      const [yesterday, week, last] = await Promise.all([
        fetchDaySchedule(hass, addDays(today, -1)),
        fetchWeekSchedule(hass, today),
        fetchDaySchedule(hass, addDays(today, VIEW_SPAN.week)),
      ]);
      return [...yesterday, ...week.flatMap((day) => day.events), ...last];
    }
    const offsets = [
      -1,
      ...Array.from({ length: VIEW_SPAN[this._view] + 1 }, (_, i) => i),
    ];
    const days = await Promise.all(
      offsets.map((offset) => fetchDaySchedule(hass, addDays(today, offset))),
    );
    return days.flat();
  }

  private async _load() {
    if (!this.hass) return;
    const epoch = ++this._epoch;
    this._loading = true;
    try {
      const [data, schedules] = await Promise.all([
        fetchModes(this.hass),
        fetchSchedules(this.hass),
      ]);
      const events = await this._fetchEvents(data.today);
      if (epoch !== this._epoch) return;
      this._apply(data);
      this._schedules = schedules;
      this._events = events;
      this._loaded = true;
      this._error = "";
    } catch (error) {
      if (epoch === this._epoch) this._error = formatApiError(error);
    } finally {
      if (epoch === this._epoch) this._loading = false;
    }
  }

  private _apply(data: ModesResult) {
    this._modes = data.modes;
    if (!this._date || this._date === this._today) this._date = data.today;
    this._today = data.today;
    this._timezone = data.timezone;
  }

  private async _write(
    operation: () => Promise<ModesResult & { paused_schedules?: string[] }>,
    closeEditor = true,
  ) {
    if (this._busy) return;
    this._busy = true;
    try {
      const result = await operation();
      if (closeEditor) {
        this._editing = null;
        this._confirmDelete = false;
      }
      this._error = "";
      this._notice = pausedNotice(result.paused_schedules ?? []);
      this._apply(result);
      await this._load();
    } catch (error) {
      this._error = formatApiError(error);
    } finally {
      this._busy = false;
    }
  }

  private async _setView(view: DashboardView) {
    if (this._view === view) return;
    this._view = view;
    await this._load();
  }

  private _newMode(name = "") {
    this._edit({
      id: "",
      rev: 0,
      name,
      weekdays: [],
      dates: {},
      run_schedules: [],
      skip_schedules: [],
      override_overlapping: false,
    });
  }

  private _edit(mode: OperatingMode) {
    const cloned = structuredClone(mode);
    const hasAssigned =
      cloned.run_schedules.length > 0 || cloned.skip_schedules.length > 0;
    this._editing = cloned;
    this._scheduleSearch = "";
    this._showOtherSchedules = !hasAssigned;
    this._confirmDelete = false;
    void this.updateComplete.then(() => {
      this.scrollIntoView({ behavior: "smooth", block: "start" });
    });
  }

  private _closeEditor() {
    this._editing = null;
    this._confirmDelete = false;
    this._scheduleSearch = "";
  }

  private _toggleWeekday(day: Weekday) {
    if (!this._editing) return;
    const exists = this._editing.weekdays.includes(day);
    const next = exists
      ? this._editing.weekdays.filter((d) => d !== day)
      : [...this._editing.weekdays, day];
    this._editing = {
      ...this._editing,
      weekdays: normalizeWeekdays(next),
    };
  }

  private _setScheduleRole(scheduleId: string, role: ModeScheduleRole) {
    if (!this._editing) return;
    const m = this._editing;
    this._editing = {
      ...m,
      run_schedules: [
        ...m.run_schedules.filter((s) => s !== scheduleId),
        ...(role === "run" ? [scheduleId] : []),
      ],
      skip_schedules: [
        ...m.skip_schedules.filter((s) => s !== scheduleId),
        ...(role === "skip" ? [scheduleId] : []),
      ],
    };
  }

  private _time(value: string) {
    return new Date(value).toLocaleString(undefined, {
      timeZone: this._timezone,
      weekday: "short",
      hour: "numeric",
      minute: "2-digit",
    });
  }

  private _openDatePicker() {
    const input = this.renderRoot.querySelector<HTMLInputElement>(".hidden-date-input");
    if (!input) return;
    if (typeof input.showPicker === "function") {
      try {
        input.showPicker();
        return;
      } catch {
        /* fallback to focus/click */
      }
    }
    input.focus();
    input.click();
  }

  private _renderScheduleEditorRow(schedule: Schedule, mode: OperatingMode) {
    const role = getScheduleRole(mode, schedule.id);
    const summary = summarizeSchedule(schedule);
    return html`<div class="sched-row ${role !== "none" ? `role-${role}` : ""}">
      <div class="sched-info">
        <div class="sched-title-line">
          <span class="sched-name">${renderBidi(schedule.name)}</span>
          ${!schedule.enabled ? html`<span class="mini-tag paused">Paused</span>` : nothing}
        </div>
        <div class="sched-meta">${summary.compactLine}</div>
      </div>
      <div
        class="seg-control"
        role="group"
        aria-label=${`Action for ${schedule.name}`}
      >
        <button
          type="button"
          class="seg-btn ${role === "none" ? "active-none" : ""}"
          aria-pressed=${role === "none"}
          @click=${() => this._setScheduleRole(schedule.id, "none")}
        >
          Off
        </button>
        <button
          type="button"
          class="seg-btn ${role === "run" ? "active-run" : ""}"
          aria-pressed=${role === "run"}
          @click=${() => this._setScheduleRole(schedule.id, "run")}
        >
          Run
        </button>
        <button
          type="button"
          class="seg-btn ${role === "skip" ? "active-skip" : ""}"
          aria-pressed=${role === "skip"}
          @click=${() => this._setScheduleRole(schedule.id, "skip")}
        >
          Skip
        </button>
      </div>
    </div>`;
  }

  private _renderEditor() {
    const m = this._editing;
    if (!m) return nothing;

    const { assigned, unassigned, totalUnassigned } = partitionModeSchedules(
      this._schedules,
      m,
      this._scheduleSearch,
    );
    const runCount = m.run_schedules.length;
    const skipCount = m.skip_schedules.length;
    const totalAssigned = runCount + skipCount;
    const hasSearch = this._scheduleSearch.trim().length > 0;
    const showOther = this._showOtherSchedules || hasSearch;
    const canSave = !this._busy && m.name.trim().length > 0;

    return html`<section class="editor-shell" aria-label=${m.id ? "Edit mode" : "New mode"}>
      <div class="editor-topbar">
        <button
          type="button"
          class="ghost-btn back-btn"
          ?disabled=${this._busy}
          @click=${() => this._closeEditor()}
        >
          ${renderIcon(mdiArrowLeft, 18)}
          <span>Modes</span>
        </button>
        <h2 class="editor-title">${m.id ? "Edit mode" : "New mode"}</h2>
        <button
          type="button"
          class="btn-primary btn-sm"
          ?disabled=${!canSave}
          @click=${() => this._write(() => saveMode(this.hass!, m))}
        >
          ${this._busy ? "Saving…" : "Save"}
        </button>
      </div>

      <div class="editor-group">
        <label class="field-label" for="mode-name-input">Mode name</label>
        <input
          id="mode-name-input"
          class="text-input"
          type="text"
          dir="auto"
          maxlength="80"
          .value=${m.name}
          placeholder="e.g. Rabbi In, No school, Bris"
          @input=${(e: Event) => {
            this._editing = {
              ...m,
              name: (e.target as HTMLInputElement).value,
            };
          }}
        />
      </div>

      <div class="editor-group">
        <div class="field-header">
          <span class="field-label">Repeat every week</span>
          <span class="field-hint">${formatRepeatDays(m.weekdays)}</span>
        </div>
        <div class="weekday-grid" role="group" aria-label="Repeat days">
          ${DISPLAY_WEEKDAYS.map((day) => {
            const selected = m.weekdays.includes(day);
            return html`<button
              type="button"
              class="day-pill ${selected ? "selected" : ""}"
              aria-pressed=${selected}
              aria-label=${fullWeekdayLabel(day)}
              @click=${() => this._toggleWeekday(day)}
            >
              ${SHORT_WEEKDAY_LABELS[day]}
            </button>`;
          })}
        </div>
        <p class="sub-hint">Leave all off to turn on for individual dates only.</p>
      </div>

      <div class="editor-group">
        <div class="field-header">
          <span class="field-label">Schedules for this mode</span>
          <span class="count-pills">
            ${runCount > 0 ? html`<span class="pill-mini run">${runCount} run</span>` : nothing}
            ${skipCount > 0 ? html`<span class="pill-mini skip">${skipCount} skip</span>` : nothing}
            ${totalAssigned === 0 ? html`<span class="field-hint">None selected</span>` : nothing}
          </span>
        </div>

        ${!this._schedules.length
          ? html`<div class="empty-inline">
              Create a schedule in the Schedules tab first, then link it here.
            </div>`
          : html`
              ${this._schedules.length > 4
                ? html`<div class="search-box">
                    ${renderIcon(mdiMagnify, 18)}
                    <input
                      type="search"
                      class="search-input"
                      placeholder="Filter schedules or devices…"
                      aria-label="Filter schedules"
                      .value=${this._scheduleSearch}
                      @input=${(e: Event) => {
                        this._scheduleSearch = (e.target as HTMLInputElement).value;
                      }}
                    />
                  </div>`
                : nothing}

              <div class="legend-row">
                <span><strong class="legend-run">Run</strong> only when mode is on</span>
                <span class="legend-sep">·</span>
                <span><strong class="legend-skip">Skip</strong> while mode is on</span>
              </div>

              ${assigned.length
                ? html`<div class="sched-list assigned-list">
                    ${assigned.map((s) => this._renderScheduleEditorRow(s, m))}
                  </div>`
                : !hasSearch
                  ? html`<div class="empty-inline">
                      No schedules linked yet — tap <strong>Run</strong> or
                      <strong>Skip</strong> on any schedule below.
                    </div>`
                  : nothing}

              ${totalUnassigned > 0
                ? html`<div class="other-block">
                    <button
                      type="button"
                      class="collapse-trigger"
                      aria-expanded=${showOther}
                      @click=${() => {
                        this._showOtherSchedules = !this._showOtherSchedules;
                      }}
                    >
                      <span class="collapse-left">
                        ${renderIcon(showOther ? mdiChevronDown : mdiChevronRight, 18)}
                        <span>Other schedules (${hasSearch ? unassigned.length : totalUnassigned})</span>
                      </span>
                      <span class="collapse-action">${showOther ? "Hide" : "Add"}</span>
                    </button>
                    ${showOther
                      ? unassigned.length
                        ? html`<div class="sched-list other-list">
                            ${unassigned.map((s) => this._renderScheduleEditorRow(s, m))}
                          </div>`
                        : html`<div class="empty-inline">No matching schedules.</div>`
                      : nothing}
                  </div>`
                : nothing}
            `}
      </div>

      <div class="editor-toggle-row">
        <div class="editor-toggle-copy">
          <div class="editor-toggle-title">Override overlapping schedules</div>
          <div class="editor-toggle-sub">
            Pause normal events on the same devices during this mode’s scheduled windows.
          </div>
        </div>
        <button
          type="button"
          class="switch-btn ${m.override_overlapping ? "checked" : ""}"
          role="switch"
          aria-label="Override overlapping schedules"
          aria-checked=${Boolean(m.override_overlapping)}
          ?disabled=${this._busy}
          @click=${() => {
            if (!this._editing) return;
            this._editing = {
              ...this._editing,
              override_overlapping: !this._editing.override_overlapping,
            };
          }}
        >
          <span class="switch-state">${m.override_overlapping ? "On" : "Off"}</span>
          <span class="switch-track"><span class="switch-thumb"></span></span>
        </button>
      </div>

      <p class="editor-note">
        Changes take effect right away. Single-day overrides are set from the Modes view.
      </p>

      ${this._confirmDelete && m.id
        ? html`<div class="delete-confirm" role="alert">
            <span>Delete <strong>${renderBidi(m.name)}</strong>? Exclusive schedules will pause.</span>
            <div class="confirm-actions">
              <button
                type="button"
                class="btn-danger btn-sm"
                ?disabled=${this._busy}
                @click=${() => this._write(() => deleteMode(this.hass!, m.id))}
              >
                Delete
              </button>
              <button
                type="button"
                class="btn-secondary btn-sm"
                ?disabled=${this._busy}
                @click=${() => {
                  this._confirmDelete = false;
                }}
              >
                Keep
              </button>
            </div>
          </div>`
        : nothing}

      <div class="editor-footer">
        <button
          type="button"
          class="btn-primary"
          ?disabled=${!canSave}
          @click=${() => this._write(() => saveMode(this.hass!, m))}
        >
          ${this._busy ? "Saving…" : "Save mode"}
        </button>
        <button
          type="button"
          class="btn-secondary"
          ?disabled=${this._busy}
          @click=${() => this._closeEditor()}
        >
          Cancel
        </button>
        ${m.id && !this._confirmDelete
          ? html`<button
              type="button"
              class="btn-danger-ghost"
              ?disabled=${this._busy}
              @click=${() => {
                this._confirmDelete = true;
              }}
            >
              ${renderIcon(mdiDeleteOutline, 16)}
              <span>Delete</span>
            </button>`
          : nothing}
      </div>
    </section>`;
  }

  private _renderModeCard(m: OperatingMode, scheduleMap: Map<string, Schedule>) {
    const on = isModeActive(m, this._date);
    const overridden = isModeOverridden(m, this._date);
    const nextOcc = findNextScheduledDay(m, this._date, this._today);

    const assignedItems: Array<{ role: "run" | "skip"; id: string; schedule?: Schedule }> = [
      ...m.run_schedules.map((id) => ({
        role: "run" as const,
        id,
        schedule: scheduleMap.get(id),
      })),
      ...m.skip_schedules.map((id) => ({
        role: "skip" as const,
        id,
        schedule: scheduleMap.get(id),
      })),
    ];
    const shownItems = assignedItems.slice(0, 4);
    const overflowCount = Math.max(0, assignedItems.length - shownItems.length);

    if (m.disabled) {
      return html`<article class="mode-card is-off is-inactive">
        <div class="mode-card-top">
          <div class="mode-identity">
            <h3 class="mode-name">${renderBidi(m.name)}</h3>
            <div class="mode-subline">
              <span class="inactive-badge">Inactive</span>
              <span class="repeat-text">Off every day until made active again</span>
            </div>
          </div>
        </div>
        ${this._renderModeCardFooter(m)}
      </article>`;
    }

    return html`<article class="mode-card ${on ? "is-on" : "is-off"}">
      <div class="mode-card-top">
        <div class="mode-identity">
          <h3 class="mode-name">${renderBidi(m.name)}</h3>
          <div class="mode-subline">
            <span class="repeat-text">${formatRepeatDays(m.weekdays)}</span>
            ${m.override_overlapping
              ? html`<span class="overlap-badge">Overrides overlap</span>`
              : nothing}
            ${overridden
              ? html`<span class="override-badge">Override</span>
                  <button
                    type="button"
                    class="inline-reset-btn"
                    ?disabled=${this._busy}
                    @click=${() =>
                      this._write(() => setModeDate(this.hass!, m.id, this._date, null), false)}
                  >
                    ${renderIcon(mdiRestore, 14)}
                    <span>Reset</span>
                  </button>`
              : nothing}
          </div>
        </div>

        <button
          type="button"
          class="switch-btn ${on ? "checked" : ""}"
          role="switch"
          aria-label=${`${m.name} on ${this._date}`}
          aria-checked=${on}
          ?disabled=${this._busy}
          @click=${() =>
            this._write(() => setModeDate(this.hass!, m.id, this._date, !on), false)}
        >
          <span class="switch-state">${on ? "On" : "Off"}</span>
          <span class="switch-track" aria-hidden="true">
            <span class="switch-thumb"></span>
          </span>
        </button>
      </div>

      <div class="mode-pills">
        ${shownItems.length
          ? html`${shownItems.map(
              (item) => html`<span class="sched-chip ${item.role}">
                <span class="chip-tag">${item.role === "run" ? "Run" : "Skip"}</span>
                <span class="chip-name"
                  >${renderBidi(item.schedule?.name ?? item.id)}</span
                >
                ${item.schedule && !item.schedule.enabled
                  ? html`<span class="chip-paused">(paused)</span>`
                  : nothing}
              </span>`,
            )}${overflowCount > 0
              ? html`<span class="sched-chip more">+${overflowCount} more</span>`
              : nothing}`
          : html`<span class="empty-chips">No schedules linked yet</span>`}
      </div>

      ${nextOcc
        ? html`<div class="next-occ-bar ${nextOcc.isActive ? "occ-on" : "occ-off"}">
            <div class="next-occ-info">
              <span class="next-occ-label">Next: <strong>${nextOcc.shortLabel}</strong></span>
              <span class="occ-pill ${nextOcc.isActive ? "on" : "skipped"}"
                >${nextOcc.isActive ? "On" : "Skipped"}</span
              >
            </div>
            ${nextOcc.isActive
              ? html`<button
                  type="button"
                  class="quick-occ-btn skip-btn"
                  aria-label=${`Skip ${m.name} on ${nextOcc.shortLabel}`}
                  ?disabled=${this._busy}
                  @click=${() =>
                    this._write(
                      () => setModeDate(this.hass!, m.id, nextOcc.date, false),
                      false,
                    )}
                >
                  Skip
                </button>`
              : html`<button
                  type="button"
                  class="quick-occ-btn restore-btn"
                  aria-label=${`Restore ${m.name} on ${nextOcc.shortLabel}`}
                  ?disabled=${this._busy}
                  @click=${() =>
                    this._write(
                      () => setModeDate(this.hass!, m.id, nextOcc.date, null),
                      false,
                    )}
                >
                  Restore
                </button>`}
          </div>`
        : nothing}

      ${this._renderModeCardFooter(m)}
    </article>`;
  }

  /** Edit, make active/inactive and delete - right on the card. */
  private _renderModeCardFooter(m: OperatingMode) {
    if (this._confirmDeleteCard === m.id) {
      return html`<div class="delete-confirm" role="alert">
        <span>Delete <strong>${renderBidi(m.name)}</strong>? Schedules only this mode runs will pause.</span>
        <div class="confirm-actions">
          <button
            type="button"
            class="btn-danger btn-sm"
            ?disabled=${this._busy}
            @click=${() => {
              this._confirmDeleteCard = null;
              void this._write(() => deleteMode(this.hass!, m.id), false);
            }}
          >
            Delete
          </button>
          <button
            type="button"
            class="btn-secondary btn-sm"
            ?disabled=${this._busy}
            @click=${() => {
              this._confirmDeleteCard = null;
            }}
          >
            Keep
          </button>
        </div>
      </div>`;
    }
    return html`<div class="mode-card-footer">
      <button
        type="button"
        class="card-edit-btn"
        ?disabled=${this._busy}
        @click=${() => this._edit(m)}
      >
        ${renderIcon(mdiPencil, 15)}
        <span>Edit</span>
      </button>
      <button
        type="button"
        class="card-edit-btn"
        ?disabled=${this._busy}
        @click=${() =>
          this._write(() => setModeEnabled(this.hass!, m.id, Boolean(m.disabled)), false)}
      >
        ${renderIcon(m.disabled ? mdiPlayCircleOutline : mdiPauseCircleOutline, 15)}
        <span>${m.disabled ? "Make active" : "Make inactive"}</span>
      </button>
      <button
        type="button"
        class="card-edit-btn card-delete-btn"
        ?disabled=${this._busy}
        @click=${() => {
          this._confirmDeleteCard = m.id;
        }}
      >
        ${renderIcon(mdiDeleteOutline, 15)}
        <span>Delete</span>
      </button>
    </div>`;
  }

  /** "Show all 42 actions" / "Show fewer" under a list that was cut short. */
  private _renderShowAll(
    total: number,
    preview: number,
    open: boolean,
    set: (open: boolean) => void,
    noun: string,
  ) {
    if (total <= preview) return nothing;
    return html`<button type="button" class="show-all-btn" @click=${() => set(!open)}>
      ${renderIcon(open ? mdiChevronDown : mdiChevronRight, 16)}
      <span>${open ? "Show fewer" : `Show all ${formatPlural(total, noun)}`}</span>
    </button>`;
  }

  /** The card's own config, with the host card's display options on top when embedded. */
  private get _display(): DashboardConfig {
    return { ...this._config, ...(this.hostConfig ?? {}) };
  }

  private _renderDashboard() {
    const now = Date.now();
    const end = now + Math.max(VIEW_SPAN[this._view], 1) * 86400000;
    const visibleModes = this._modes.filter(
      (m) => !this._config.modes || this._config.modes.includes(m.id),
    );
    const presets = this._config.mode_presets ?? DEFAULT_MODE_PRESETS;
    const scheduleMap = new Map(this._schedules.map((s) => [s.id, s]));

    // "Devices to show": the outlook and live devices only cover these.
    const {
      events: scopedEvents,
      devices: entities,
      inScope,
    } = scopeToDevices(this._schedules, this._events, this._display.entities);

    const current = scopedEvents.filter(
      (e) =>
        e.on_at &&
        e.off_at &&
        Date.parse(e.on_at) <= now &&
        Date.parse(e.off_at) > now,
    );
    const upcoming = scopedEvents
      .flatMap((e) => [
        ...(e.on_at
          ? [{ at: e.on_at, event: e, label: formatAction(e.device_type, e.action) ?? "On" }]
          : []),
        ...(e.off_at
          ? [
              {
                at: e.off_at,
                event: e,
                label: e.off_action
                  ? formatAction(e.device_type, e.off_action) ?? "Setback"
                  : "Off",
              },
            ]
          : []),
      ])
      .filter((e) => Date.parse(e.at) > now && Date.parse(e.at) <= end)
      .sort((a, b) => Date.parse(a.at) - Date.parse(b.at));

    const activeEntities = entities.filter((id) =>
      isDeviceActive(this.hass?.states[id]?.state),
    ).length;
    const activeOnSelected = visibleModes.filter((m) =>
      isModeActive(m, this._date),
    ).length;
    const inactiveCount = visibleModes.filter((m) => m.disabled).length;
    const shownUpcoming = this._outlookShowAll
      ? upcoming
      : upcoming.slice(0, OUTLOOK_PREVIEW_ROWS);
    const filteredDevices = entities.filter((id) => {
      if (this._deviceFilter === "all") return true;
      const on = isDeviceActive(this.hass?.states[id]?.state);
      return this._deviceFilter === "on" ? on : !on;
    });
    const shownDevices = this._devicesShowAll
      ? filteredDevices
      : filteredDevices.slice(0, DEVICE_PREVIEW_TILES);
    const weekStrip = buildWeekStrip(this._today, visibleModes);
    const isTodaySelected = this._date === this._today;
    const selectedDateLabel = isTodaySelected
      ? `Today · ${formatShortDate(this._date)}`
      : formatShortDate(this._date);

    return html`
      ${this.embedded
        ? nothing
        : html`<header class="standalone-header">
            <div class="eyebrow">SCHEDULER+</div>
            <h1>${this._config.title ?? "Modes & Outlook"}</h1>
            <p class="header-sub">
              ${formatPlural(activeOnSelected, "mode")} on ${isTodaySelected ? "today" : formatShortDate(this._date)} ·
              ${formatPlural(current.length, "active window")} ·
              ${formatPlural(entities.length, "device")}
            </p>
          </header>`}

      ${this._display.show_modes === false
        ? nothing
        : html`<section class="section modes-section">
        <div class="section-head">
          <div class="section-title-wrap">
            <h2>${this.embedded ? "Day modes" : "Modes"}</h2>
            <span class="status-meta">
              ${activeOnSelected} of ${visibleModes.filter((m) => !m.disabled).length} on${inactiveCount ? ` · ${inactiveCount} inactive` : ""}
            </span>
          </div>
          <button
            type="button"
            class="btn-primary btn-sm new-mode-btn"
            ?disabled=${this._busy}
            @click=${() => this._newMode()}
          >
            ${renderIcon(mdiPlus, 16)}
            <span>New mode</span>
          </button>
        </div>

        <div class="date-strip" role="tablist" aria-label="Next 7 days">
          ${weekStrip.map((day) => {
            const selected = day.date === this._date;
            return html`<button
              type="button"
              role="tab"
              aria-selected=${selected}
              class="strip-day ${selected ? "selected" : ""} ${day.isToday ? "is-today" : ""}"
              @click=${() => {
                this._date = day.date;
              }}
            >
              <span class="strip-wd">${day.shortWeekday}</span>
              <span class="strip-num">${day.dayNumber}</span>
              <span class="strip-dots" aria-hidden="true">
                ${day.hasActiveMode ? html`<span class="sdot active"></span>` : nothing}
                ${day.hasOverride ? html`<span class="sdot override"></span>` : nothing}
              </span>
            </button>`;
          })}
        </div>

        <div class="date-bar">
          <span class="selected-date-label">${selectedDateLabel}</span>
          <div class="date-bar-actions">
            ${!isTodaySelected
              ? html`<button
                  type="button"
                  class="btn-subtle btn-xs"
                  @click=${() => {
                    this._date = this._today;
                  }}
                >
                  Today
                </button>`
              : nothing}
            <label class="date-picker-pill" @click=${() => this._openDatePicker()}>
              ${renderIcon(mdiCalendar, 15)}
              <span>Pick date</span>
              <input
                type="date"
                class="hidden-date-input"
                aria-label="Choose date"
                .value=${this._date}
                @change=${(e: Event) => {
                  const d = (e.target as HTMLInputElement).value;
                  if (d) this._date = d;
                }}
              />
            </label>
          </div>
        </div>

        ${!visibleModes.length
          ? html`<div class="empty-card">
              <h3>Create your first mode</h3>
              <p>Pick a starting name, then choose which schedules it runs or skips.</p>
              <div class="preset-row">
                ${presets.map(
                  (name) => html`<button
                    type="button"
                    class="preset-pill"
                    @click=${() => this._newMode(name)}
                  >
                    ${name}
                  </button>`,
                )}
              </div>
            </div>`
          : html`<div class="modes-grid ${visibleModes.length === 1 ? "single" : ""}">
              ${visibleModes.map((m) => this._renderModeCard(m, scheduleMap))}
            </div>`}

        <p class="calm-note">
          Modes follow the start date of each schedule, including overnight shutoffs.
        </p>
      </section>`}

      <section class="section outlook-section">
        <div class="section-head outlook-head">
          <div>
            <h2>Activity outlook</h2>
            <span class="status-meta">${this._timezone} · live</span>
          </div>
          <div class="seg-control outlook-seg" role="group" aria-label="Outlook range">
            ${([
              ["now", "Now"],
              ["24h", "24h"],
              ["week", "7 days"],
            ] as const).map(
              ([value, label]) => html`<button
                type="button"
                class="seg-btn ${this._view === value ? "active-run" : ""}"
                aria-pressed=${this._view === value}
                @click=${() => void this._setView(value)}
              >
                ${label}
              </button>`,
            )}
          </div>
        </div>

        ${this._view === "now"
          ? current.length
            ? html`<div class="event-list">
                ${current.map(
                  (e) => html`<div class="event-row">
                    <span class="live-dot"></span>
                    <div class="event-main">
                      <div class="event-title">${renderBidi(e.schedule_name)}</div>
                      <div class="event-sub">
                        ${e.rule_name} · until ${this._time(e.off_at!)}
                      </div>
                    </div>
                    <span class="action-badge"
                      >${formatAction(e.device_type, e.action) ?? "On"}</span
                    >
                  </div>`,
                )}
              </div>`
            : html`<div class="empty-inline">No scheduled windows active right now.</div>`
          : upcoming.length
            ? html`<div class="event-list">
                ${shownUpcoming.map((item, index) => {
                  const dateHeading = new Date(item.at).toLocaleDateString(
                    undefined,
                    {
                      timeZone: this._timezone,
                      weekday: "long",
                      month: "short",
                      day: "numeric",
                    },
                  );
                  const prev = shownUpcoming[index - 1];
                  const showHeading =
                    !prev ||
                    new Date(prev.at).toLocaleDateString(undefined, {
                      timeZone: this._timezone,
                    }) !==
                      new Date(item.at).toLocaleDateString(undefined, {
                        timeZone: this._timezone,
                      });
                  return html`${showHeading
                      ? html`<div class="day-heading">${dateHeading}</div>`
                      : nothing}
                    <div class="event-row">
                      <time class="event-time">${this._time(item.at)}</time>
                      <div class="event-main">
                        <div class="event-title">
                          ${renderBidi(item.event.schedule_name)}
                        </div>
                        <div class="event-sub">
                          ${item.event.rule_name} ·
                          ${formatPlural(inScope(item.event.entities).length, "device")}
                        </div>
                      </div>
                      <span class="action-badge ${item.label === "Off" ? "is-off" : ""}"
                        >${item.label}</span
                      >
                    </div>`;
                })}
              </div>
              ${this._renderShowAll(
                upcoming.length,
                OUTLOOK_PREVIEW_ROWS,
                this._outlookShowAll,
                (open) => {
                  this._outlookShowAll = open;
                },
                "action",
              )}`
            : html`<div class="empty-inline">No actions scheduled in this period.</div>`}
      </section>

      ${this._display.show_devices !== false && entities.length > 0
        ? html`<section class="section devices-section">
            <button
              type="button"
              class="devices-toggle"
              aria-expanded=${this._devicesOpen}
              @click=${() => {
                this._devicesOpen = !this._devicesOpen;
              }}
            >
              <span class="devices-toggle-left">
                ${renderIcon(this._devicesOpen ? mdiChevronDown : mdiChevronRight, 18)}
                <h2>Live devices</h2>
              </span>
              <span class="devices-summary-pill">
                ${activeEntities > 0
                  ? `${activeEntities} active · ${entities.length} total`
                  : `${entities.length} off`}
              </span>
            </button>
            ${this._devicesOpen
              ? html`<p class="devices-help">
                    ${this._display.entities?.length
                      ? "The current state of the devices this card is set to show."
                      : "The current state of every device your schedules control."}
                  </p>
                  <div class="seg-control devices-filter" role="group" aria-label="Show devices">
                    ${([
                      ["all", `All ${entities.length}`],
                      ["on", `On ${activeEntities}`],
                      ["off", `Off ${entities.length - activeEntities}`],
                    ] as const).map(
                      ([value, label]) => html`<button
                        type="button"
                        class="seg-btn ${this._deviceFilter === value ? "active-run" : ""}"
                        aria-pressed=${this._deviceFilter === value}
                        @click=${() => {
                          this._deviceFilter = value;
                          this._devicesShowAll = false;
                        }}
                      >
                        ${label}
                      </button>`,
                    )}
                  </div>
                  <div class="devices-grid">
                  ${shownDevices.map((id) => {
                    const entity = this.hass?.states[id];
                    const stateText = entity?.state ?? "unavailable";
                    const activeState = isDeviceActive(stateText);
                    const friendly =
                      typeof entity?.attributes.friendly_name === "string"
                        ? entity.attributes.friendly_name
                        : id;
                    return html`<div class="device-pill ${activeState ? "is-active" : ""}">
                      <span class="device-name">${renderBidi(friendly)}</span>
                      <span class="device-state">
                        <span class="state-dot ${activeState ? "on" : ""}"></span>
                        ${stateText}
                      </span>
                    </div>`;
                  })}
                </div>
                ${shownDevices.length === 0
                  ? html`<div class="empty-inline">No devices in this group.</div>`
                  : nothing}
                ${this._renderShowAll(
                  filteredDevices.length,
                  DEVICE_PREVIEW_TILES,
                  this._devicesShowAll,
                  (open) => {
                    this._devicesShowAll = open;
                  },
                  "device",
                )}`
              : nothing}
          </section>`
        : nothing}
    `;
  }

  protected override render() {
    const body = html`
      ${this._error
        ? html`<div role="alert" class="banner error">
            <span>${this._error}</span>
            <button type="button" class="btn-subtle btn-xs" @click=${() => void this._load()}>
              Retry
            </button>
          </div>`
        : nothing}
      ${this._notice
        ? html`<div role="status" class="banner notice">
            <span>${this._notice}</span>
            <button
              type="button"
              class="btn-subtle btn-xs"
              @click=${() => {
                this._notice = "";
              }}
            >
              Dismiss
            </button>
          </div>`
        : nothing}
      ${!this._loaded
        ? html`<div class="loading-pad">Loading modes…</div>`
        : this._editing
          ? this._renderEditor()
          : this._renderDashboard()}
    `;

    return this.embedded ? body : html`<ha-card>${body}</ha-card>`;
  }

  static override styles = css`
    :host {
      display: block;
      color: var(--primary-text-color, #1c1c1e);
      font-family: inherit;
      --sp-primary: var(--primary-color, #039be5);
      --sp-on-primary: var(--text-primary-color, #ffffff);
      --sp-surface: var(--card-background-color, #ffffff);
      --sp-subtle: var(
        --secondary-background-color,
        rgba(127, 127, 127, 0.08)
      );
      --sp-border: var(--divider-color, rgba(127, 127, 127, 0.22));
      --sp-muted: var(--secondary-text-color, #636b73);
      --sp-warn: var(--warning-color, #d97706);
      --sp-danger: var(--error-color, #dc2626);
      --sp-success: var(--success-color, #16a34a);
      --sp-primary-soft: rgba(3, 155, 229, 0.1);
      --sp-primary-soft: color-mix(in srgb, var(--sp-primary) 11%, transparent);
      --sp-primary-tint: rgba(3, 155, 229, 0.06);
      --sp-primary-tint: color-mix(in srgb, var(--sp-primary) 6%, transparent);
      --sp-warn-soft: rgba(217, 119, 6, 0.13);
      --sp-warn-soft: color-mix(in srgb, var(--sp-warn) 14%, transparent);
      --sp-danger-soft: rgba(220, 38, 38, 0.12);
      --sp-danger-soft: color-mix(in srgb, var(--sp-danger) 12%, transparent);
    }

    *,
    *::before,
    *::after {
      box-sizing: border-box;
    }

    ha-card {
      overflow: hidden;
      background: var(--sp-surface);
    }

    .icon {
      display: inline-block;
      flex: none;
    }

    .bidi-text {
      unicode-bidi: isolate;
    }

    /* Standalone header */
    .standalone-header {
      padding: 20px 20px 16px;
      background: linear-gradient(
        135deg,
        var(--sp-primary-soft),
        transparent 75%
      );
      border-bottom: 1px solid var(--sp-border);
    }
    .eyebrow {
      font-size: 11px;
      letter-spacing: 1.4px;
      font-weight: 700;
      color: var(--sp-primary);
    }
    .standalone-header h1 {
      font-size: 22px;
      font-weight: 700;
      margin: 4px 0 4px;
      line-height: 1.2;
    }
    .header-sub {
      margin: 0;
      font-size: 13px;
      color: var(--sp-muted);
    }

    /* Banners */
    .banner {
      display: flex;
      gap: 12px;
      align-items: center;
      justify-content: space-between;
      padding: 12px 16px;
      font-size: 13px;
      line-height: 1.45;
      border-bottom: 1px solid var(--sp-border);
    }
    .banner.error {
      background: var(--sp-danger-soft);
      color: var(--primary-text-color);
    }
    .banner.notice {
      background: var(--sp-primary-soft);
      color: var(--primary-text-color);
    }
    .loading-pad {
      padding: 28px 20px;
      font-size: 14px;
      color: var(--sp-muted);
      text-align: center;
    }

    /* Sections */
    .section {
      padding: 18px 20px;
      border-top: 1px solid var(--sp-border);
    }
    :host([embedded]) .modes-section,
    .section:first-of-type {
      border-top: 0;
    }

    .section-head {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      margin-bottom: 14px;
    }
    .section-title-wrap {
      min-width: 0;
    }
    h2 {
      font-size: 17px;
      font-weight: 600;
      margin: 0;
      line-height: 1.25;
    }
    h3 {
      font-size: 15px;
      font-weight: 600;
      margin: 0;
    }
    .status-meta {
      display: block;
      font-size: 12px;
      color: var(--sp-muted);
      margin-top: 2px;
    }

    /* Buttons */
    button {
      font: inherit;
      cursor: pointer;
      color: inherit;
      background: transparent;
      border: 1px solid transparent;
      border-radius: 10px;
      transition: background 0.14s ease, border-color 0.14s ease, opacity 0.14s ease;
    }
    button:disabled {
      opacity: 0.45;
      cursor: not-allowed;
    }
    button:focus-visible,
    input:focus-visible {
      outline: 2px solid var(--sp-primary);
      outline-offset: 2px;
    }

    .btn-primary {
      display: inline-flex;
      align-items: center;
      justify-content: center;
      gap: 6px;
      padding: 10px 16px;
      background: var(--sp-primary);
      color: var(--sp-on-primary);
      font-size: 13px;
      font-weight: 600;
      border-radius: 10px;
      white-space: nowrap;
    }
    .btn-secondary {
      display: inline-flex;
      align-items: center;
      justify-content: center;
      gap: 6px;
      padding: 10px 16px;
      background: var(--sp-surface);
      color: var(--primary-text-color);
      border: 1px solid var(--sp-border);
      font-size: 13px;
      font-weight: 500;
      border-radius: 10px;
    }
    .btn-subtle {
      display: inline-flex;
      align-items: center;
      gap: 5px;
      padding: 6px 11px;
      background: var(--sp-subtle);
      color: var(--primary-text-color);
      border: 1px solid var(--sp-border);
      font-size: 12px;
      font-weight: 500;
      border-radius: 8px;
    }
    .btn-sm {
      padding: 7px 13px;
      font-size: 13px;
    }
    .btn-xs {
      padding: 5px 10px;
      font-size: 12px;
    }
    .ghost-btn {
      display: inline-flex;
      align-items: center;
      gap: 4px;
      padding: 6px 8px;
      margin-left: -8px;
      color: var(--sp-primary);
      font-size: 13px;
      font-weight: 600;
      border-radius: 8px;
    }
    .btn-danger {
      display: inline-flex;
      align-items: center;
      gap: 5px;
      padding: 8px 14px;
      background: var(--sp-danger);
      color: #ffffff;
      font-size: 13px;
      font-weight: 600;
      border-radius: 8px;
    }
    .btn-danger-ghost {
      display: inline-flex;
      align-items: center;
      gap: 5px;
      padding: 9px 12px;
      color: var(--sp-danger);
      font-size: 13px;
      font-weight: 500;
      margin-left: auto;
      border-radius: 10px;
    }

    /* Quick 7-day strip */
    .date-strip {
      display: grid;
      grid-template-columns: repeat(7, minmax(0, 1fr));
      gap: 6px;
      margin-bottom: 10px;
    }
    .strip-day {
      display: flex;
      flex-direction: column;
      align-items: center;
      justify-content: center;
      gap: 2px;
      min-height: 58px;
      padding: 6px 2px;
      border-radius: 12px;
      border: 1px solid var(--sp-border);
      background: var(--sp-surface);
      color: var(--primary-text-color);
    }
    .strip-day.is-today:not(.selected) {
      border-color: var(--sp-primary);
    }
    .strip-day.selected {
      background: var(--sp-primary);
      border-color: var(--sp-primary);
      color: var(--sp-on-primary);
    }
    .strip-wd {
      font-size: 11px;
      font-weight: 600;
      opacity: 0.78;
      line-height: 1.1;
    }
    .strip-day.selected .strip-wd {
      opacity: 0.92;
    }
    .strip-num {
      font-size: 15px;
      font-weight: 700;
      line-height: 1.2;
    }
    .strip-dots {
      display: flex;
      align-items: center;
      justify-content: center;
      gap: 3px;
      height: 6px;
    }
    .sdot {
      width: 5px;
      height: 5px;
      border-radius: 50%;
    }
    .sdot.active {
      background: var(--sp-primary);
    }
    .strip-day.selected .sdot.active {
      background: var(--sp-on-primary);
    }
    .sdot.override {
      background: var(--sp-warn);
    }

    /* Selected date utility bar */
    .date-bar {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      margin-bottom: 14px;
      min-height: 32px;
    }
    .selected-date-label {
      font-size: 13px;
      font-weight: 600;
      color: var(--sp-muted);
    }
    .date-bar-actions {
      display: flex;
      align-items: center;
      gap: 8px;
    }
    .date-picker-pill {
      position: relative;
      display: inline-flex;
      align-items: center;
      gap: 5px;
      padding: 5px 10px;
      border-radius: 8px;
      border: 1px solid var(--sp-border);
      background: var(--sp-surface);
      color: var(--primary-text-color);
      font-size: 12px;
      font-weight: 500;
      cursor: pointer;
    }
    .hidden-date-input {
      position: absolute;
      inset: 0;
      opacity: 0;
      width: 100%;
      height: 100%;
      cursor: pointer;
      border: 0;
      padding: 0;
    }

    /* Mode cards */
    .modes-grid {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(min(100%, 320px), 1fr));
      gap: 12px;
    }
    .modes-grid.single {
      grid-template-columns: minmax(0, 520px);
    }
    .mode-card {
      display: flex;
      flex-direction: column;
      gap: 12px;
      padding: 15px;
      border-radius: 14px;
      border: 1px solid var(--sp-border);
      background: var(--sp-surface);
      transition: border-color 0.16s ease, background 0.16s ease, box-shadow 0.16s ease;
    }
    .mode-card.is-on {
      border-color: var(--sp-primary);
      background: var(--sp-primary-tint);
      box-shadow: 0 0 0 1px color-mix(in srgb, var(--sp-primary) 22%, transparent);
    }

    .mode-card-top {
      display: flex;
      align-items: flex-start;
      justify-content: space-between;
      gap: 12px;
    }
    .mode-identity {
      min-width: 0;
      flex: 1;
    }
    .mode-name {
      font-size: 16px;
      font-weight: 700;
      line-height: 1.3;
      word-break: break-word;
    }
    .mode-subline {
      display: flex;
      align-items: center;
      flex-wrap: wrap;
      gap: 6px;
      margin-top: 4px;
      font-size: 12px;
      color: var(--sp-muted);
    }
    .override-badge {
      padding: 2px 7px;
      border-radius: 999px;
      background: var(--sp-warn-soft);
      color: var(--sp-warn);
      font-size: 11px;
      font-weight: 600;
    }
    .overlap-badge {
      padding: 2px 7px;
      border-radius: 999px;
      background: var(--sp-primary-soft);
      color: var(--sp-primary);
      font-size: 11px;
      font-weight: 600;
    }
    .editor-toggle-row {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      margin-top: 14px;
      padding: 12px 14px;
      border-radius: 12px;
      border: 1px solid var(--sp-border);
      background: var(--sp-subtle);
    }
    .editor-toggle-copy {
      min-width: 0;
    }
    .editor-toggle-title {
      font-size: 14px;
      font-weight: 600;
      color: var(--sp-fg);
    }
    .editor-toggle-sub {
      margin-top: 2px;
      font-size: 12px;
      line-height: 1.35;
      color: var(--sp-muted);
    }
    .inline-reset-btn {
      display: inline-flex;
      align-items: center;
      gap: 3px;
      padding: 2px 6px;
      border-radius: 6px;
      color: var(--sp-primary);
      font-size: 12px;
      font-weight: 600;
    }

    /* Real tactile toggle switch */
    .switch-btn {
      display: inline-flex;
      align-items: center;
      gap: 8px;
      padding: 4px 4px 4px 10px;
      border-radius: 999px;
      border: 1px solid var(--sp-border);
      background: var(--sp-subtle);
      flex: none;
      min-height: 36px;
    }
    .switch-btn.checked {
      background: var(--sp-primary-soft);
      border-color: var(--sp-primary);
    }
    .switch-state {
      font-size: 12px;
      font-weight: 700;
      min-width: 22px;
      text-align: right;
      color: var(--sp-muted);
    }
    .switch-btn.checked .switch-state {
      color: var(--sp-primary);
    }
    .switch-track {
      position: relative;
      width: 42px;
      height: 24px;
      border-radius: 999px;
      background: rgba(127, 127, 127, 0.38);
      transition: background 0.16s ease;
      display: inline-flex;
      align-items: center;
      padding: 3px;
    }
    .switch-btn.checked .switch-track {
      background: var(--sp-primary);
    }
    .switch-thumb {
      width: 18px;
      height: 18px;
      border-radius: 50%;
      background: #ffffff;
      box-shadow: 0 1px 3px rgba(0, 0, 0, 0.25);
      transform: translateX(0);
      transition: transform 0.16s ease;
    }
    .switch-btn.checked .switch-thumb {
      transform: translateX(18px);
    }

    /* Assigned schedule pills on card */
    .mode-pills {
      display: flex;
      flex-wrap: wrap;
      gap: 6px;
    }
    .sched-chip {
      display: inline-flex;
      align-items: center;
      gap: 6px;
      max-width: 100%;
      padding: 5px 9px;
      border-radius: 8px;
      font-size: 12px;
      line-height: 1.3;
      border: 1px solid transparent;
    }
    .sched-chip.run {
      background: var(--sp-primary-soft);
      color: var(--primary-text-color);
    }
    .sched-chip.skip {
      background: var(--sp-warn-soft);
      color: var(--primary-text-color);
    }
    .sched-chip.more {
      background: var(--sp-subtle);
      color: var(--sp-muted);
      font-weight: 600;
    }
    .chip-tag {
      font-size: 10px;
      font-weight: 700;
      text-transform: uppercase;
      letter-spacing: 0.4px;
      flex: none;
    }
    .sched-chip.run .chip-tag {
      color: var(--sp-primary);
    }
    .sched-chip.skip .chip-tag {
      color: var(--sp-warn);
    }
    .chip-name {
      font-weight: 500;
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
    }
    .chip-paused {
      font-size: 11px;
      color: var(--sp-muted);
      flex: none;
    }
    .empty-chips {
      font-size: 12px;
      color: var(--sp-muted);
    }

    /* Smart 1-tap Next Occurrence bar */
    .next-occ-bar {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      padding: 9px 11px;
      border-radius: 10px;
      background: var(--sp-subtle);
      border: 1px solid var(--sp-border);
      flex-wrap: wrap;
    }
    .next-occ-info {
      display: flex;
      align-items: center;
      gap: 7px;
      flex-wrap: wrap;
      font-size: 12px;
      color: var(--sp-muted);
    }
    .next-occ-info strong {
      color: var(--primary-text-color);
      font-weight: 600;
    }
    .occ-pill {
      padding: 2px 7px;
      border-radius: 999px;
      font-size: 11px;
      font-weight: 600;
    }
    .occ-pill.on {
      background: var(--sp-primary-soft);
      color: var(--sp-primary);
    }
    .occ-pill.skipped {
      background: var(--sp-warn-soft);
      color: var(--sp-warn);
    }
    .quick-occ-btn {
      padding: 6px 11px;
      font-size: 12px;
      font-weight: 600;
      border-radius: 8px;
      white-space: nowrap;
    }
    .quick-occ-btn.skip-btn {
      background: var(--sp-surface);
      border: 1px solid var(--sp-border);
      color: var(--primary-text-color);
    }
    .quick-occ-btn.restore-btn {
      background: var(--sp-primary);
      color: var(--sp-on-primary);
    }

    .mode-card-footer {
      display: flex;
      align-items: center;
      justify-content: flex-start;
      padding-top: 2px;
    }
    .mode-card-footer {
      gap: 4px;
      flex-wrap: wrap;
    }
    .mode-card-footer .card-edit-btn + .card-edit-btn {
      margin-left: 0;
    }
    .card-delete-btn {
      color: var(--error-color, #db4437);
      margin-left: auto !important;
    }
    .mode-card.is-inactive {
      opacity: 0.72;
      border-style: dashed;
    }
    .inactive-badge {
      padding: 2px 7px;
      border-radius: 999px;
      background: var(--sp-subtle);
      color: var(--sp-muted);
      font-size: 11px;
      font-weight: 700;
    }
    .show-all-btn {
      display: inline-flex;
      align-items: center;
      gap: 4px;
      margin-top: 10px;
      padding: 6px 10px;
      margin-left: -10px;
      font-size: 13px;
      font-weight: 600;
      color: var(--sp-primary);
      border-radius: 8px;
    }
    .devices-help {
      margin: 10px 0 0;
      font-size: 12px;
      color: var(--sp-muted);
    }
    .devices-filter {
      margin-top: 10px;
    }
    .card-edit-btn {
      display: inline-flex;
      align-items: center;
      gap: 5px;
      padding: 6px 10px;
      margin-left: -10px;
      font-size: 13px;
      font-weight: 600;
      color: var(--sp-primary);
      border-radius: 8px;
    }

    .calm-note {
      margin: 14px 0 0;
      font-size: 12px;
      color: var(--sp-muted);
      line-height: 1.45;
    }

    /* Empty states */
    .empty-card {
      padding: 20px;
      border-radius: 14px;
      border: 1px dashed var(--sp-border);
      text-align: left;
    }
    .empty-card h3 {
      margin-bottom: 4px;
    }
    .empty-card p {
      margin: 0 0 12px;
      font-size: 13px;
      color: var(--sp-muted);
    }
    .preset-row {
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
    }
    .preset-pill {
      padding: 7px 12px;
      border-radius: 999px;
      border: 1px solid var(--sp-border);
      background: var(--sp-surface);
      font-size: 13px;
      font-weight: 500;
    }
    .empty-inline {
      padding: 14px;
      border-radius: 10px;
      border: 1px dashed var(--sp-border);
      font-size: 13px;
      color: var(--sp-muted);
      line-height: 1.45;
    }

    /* ============================================================
       Focused Mode Editor
       ============================================================ */
    .editor-shell {
      padding: 16px 20px 20px;
      max-width: 760px;
      margin: 0 auto;
    }
    .editor-topbar {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      padding-bottom: 14px;
      margin-bottom: 18px;
      border-bottom: 1px solid var(--sp-border);
    }
    .editor-title {
      font-size: 17px;
      font-weight: 700;
      margin: 0;
    }

    .editor-group {
      margin-bottom: 20px;
    }
    .field-header {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      margin-bottom: 8px;
      flex-wrap: wrap;
    }
    .field-label {
      display: block;
      font-size: 13px;
      font-weight: 600;
      color: var(--primary-text-color);
      margin-bottom: 6px;
    }
    .field-header .field-label {
      margin-bottom: 0;
    }
    .field-hint {
      font-size: 12px;
      color: var(--sp-muted);
    }
    .sub-hint {
      margin: 7px 0 0;
      font-size: 12px;
      color: var(--sp-muted);
    }

    .text-input {
      width: 100%;
      min-height: 44px;
      padding: 10px 13px;
      font: inherit;
      font-size: 15px;
      border: 1px solid var(--sp-border);
      border-radius: 10px;
      background: var(--sp-surface);
      color: var(--primary-text-color);
    }

    /* Single-row 7-day selector */
    .weekday-grid {
      display: grid;
      grid-template-columns: repeat(7, minmax(0, 1fr));
      gap: 6px;
    }
    .day-pill {
      min-height: 44px;
      padding: 8px 2px;
      border-radius: 10px;
      border: 1px solid var(--sp-border);
      background: var(--sp-surface);
      color: var(--primary-text-color);
      font-size: 12px;
      font-weight: 600;
      display: flex;
      align-items: center;
      justify-content: center;
    }
    .day-pill.selected {
      background: var(--sp-primary);
      border-color: var(--sp-primary);
      color: var(--sp-on-primary);
    }

    .count-pills {
      display: inline-flex;
      align-items: center;
      gap: 6px;
    }
    .pill-mini {
      padding: 2px 8px;
      border-radius: 999px;
      font-size: 11px;
      font-weight: 700;
    }
    .pill-mini.run {
      background: var(--sp-primary-soft);
      color: var(--sp-primary);
    }
    .pill-mini.skip {
      background: var(--sp-warn-soft);
      color: var(--sp-warn);
    }

    .search-box {
      display: flex;
      align-items: center;
      gap: 8px;
      padding: 0 12px;
      min-height: 40px;
      border: 1px solid var(--sp-border);
      border-radius: 10px;
      background: var(--sp-surface);
      color: var(--sp-muted);
      margin-bottom: 10px;
    }
    .search-input {
      flex: 1;
      min-width: 0;
      border: 0;
      outline: none;
      background: transparent;
      color: var(--primary-text-color);
      font: inherit;
      font-size: 14px;
      padding: 8px 0;
    }

    .legend-row {
      display: flex;
      align-items: center;
      flex-wrap: wrap;
      gap: 6px;
      font-size: 12px;
      color: var(--sp-muted);
      margin-bottom: 10px;
    }
    .legend-run {
      color: var(--sp-primary);
    }
    .legend-skip {
      color: var(--sp-warn);
    }
    .legend-sep {
      opacity: 0.5;
    }

    .sched-list {
      display: flex;
      flex-direction: column;
      gap: 8px;
    }
    .sched-row {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      padding: 12px;
      border-radius: 12px;
      border: 1px solid var(--sp-border);
      background: var(--sp-surface);
    }
    .sched-row.role-run {
      border-color: var(--sp-primary);
      background: var(--sp-primary-tint);
    }
    .sched-row.role-skip {
      border-color: var(--sp-warn);
      background: var(--sp-warn-soft);
    }
    .sched-info {
      min-width: 0;
      flex: 1;
    }
    .sched-title-line {
      display: flex;
      align-items: center;
      gap: 6px;
      flex-wrap: wrap;
    }
    .sched-name {
      font-size: 14px;
      font-weight: 600;
      line-height: 1.3;
      word-break: break-word;
    }
    .mini-tag.paused {
      font-size: 10px;
      font-weight: 700;
      text-transform: uppercase;
      padding: 2px 6px;
      border-radius: 6px;
      background: var(--sp-subtle);
      color: var(--sp-muted);
    }
    .sched-meta {
      margin-top: 3px;
      font-size: 12px;
      color: var(--sp-muted);
      line-height: 1.35;
    }

    /* 3-state segmented control (Off | Run | Skip) */
    .seg-control {
      display: inline-grid;
      grid-auto-flow: column;
      grid-auto-columns: 1fr;
      padding: 3px;
      border-radius: 10px;
      background: var(--sp-subtle);
      border: 1px solid var(--sp-border);
      flex: none;
    }
    .seg-btn {
      min-height: 34px;
      min-width: 48px;
      padding: 5px 10px;
      border-radius: 7px;
      font-size: 12px;
      font-weight: 600;
      color: var(--sp-muted);
      border: 0;
      white-space: nowrap;
    }
    .seg-btn.active-none {
      background: var(--sp-surface);
      color: var(--primary-text-color);
      box-shadow: 0 1px 2px rgba(0, 0, 0, 0.12);
    }
    .seg-btn.active-run {
      background: var(--sp-primary);
      color: var(--sp-on-primary);
    }
    .seg-btn.active-skip {
      background: var(--sp-warn);
      color: #ffffff;
    }

    /* Collapsible other schedules */
    .other-block {
      margin-top: 12px;
    }
    .collapse-trigger {
      width: 100%;
      display: flex;
      align-items: center;
      justify-content: space-between;
      padding: 10px 12px;
      border-radius: 10px;
      border: 1px solid var(--sp-border);
      background: var(--sp-subtle);
      font-size: 13px;
      font-weight: 600;
      color: var(--primary-text-color);
    }
    .collapse-left {
      display: inline-flex;
      align-items: center;
      gap: 6px;
    }
    .collapse-action {
      font-size: 12px;
      color: var(--sp-primary);
      font-weight: 600;
    }
    .other-list {
      margin-top: 8px;
    }

    .editor-note {
      margin: 0 0 16px;
      font-size: 12px;
      color: var(--sp-muted);
      line-height: 1.45;
    }

    .delete-confirm {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      flex-wrap: wrap;
      padding: 12px 14px;
      margin-bottom: 14px;
      border-radius: 10px;
      background: var(--sp-danger-soft);
      border: 1px solid var(--sp-danger);
      font-size: 13px;
    }
    .confirm-actions {
      display: flex;
      gap: 8px;
    }

    .editor-footer {
      display: flex;
      align-items: center;
      gap: 10px;
      flex-wrap: wrap;
      padding-top: 4px;
    }

    /* ============================================================
       Activity Outlook
       ============================================================ */
    .outlook-head {
      flex-wrap: wrap;
    }
    .outlook-seg .seg-btn {
      min-width: 52px;
      min-height: 30px;
      padding: 4px 10px;
    }

    .event-list {
      display: flex;
      flex-direction: column;
    }
    .day-heading {
      font-size: 12px;
      font-weight: 700;
      text-transform: uppercase;
      letter-spacing: 0.4px;
      color: var(--sp-primary);
      padding: 12px 0 6px;
    }
    .day-heading:first-child {
      padding-top: 2px;
    }
    .event-row {
      display: flex;
      align-items: center;
      gap: 12px;
      padding: 10px 0;
      border-bottom: 1px solid var(--sp-border);
    }
    .event-row:last-child {
      border-bottom: 0;
    }
    .live-dot {
      width: 8px;
      height: 8px;
      border-radius: 50%;
      background: var(--sp-primary);
      flex: none;
    }
    .event-time {
      min-width: 82px;
      font-size: 12px;
      font-weight: 500;
      color: var(--sp-muted);
      flex: none;
    }
    .event-main {
      flex: 1;
      min-width: 0;
    }
    .event-title {
      font-size: 13px;
      font-weight: 600;
      line-height: 1.3;
      word-break: break-word;
    }
    .event-sub {
      font-size: 12px;
      color: var(--sp-muted);
      margin-top: 2px;
    }
    .action-badge {
      padding: 4px 9px;
      border-radius: 8px;
      background: var(--sp-primary-soft);
      color: var(--primary-text-color);
      font-size: 12px;
      font-weight: 600;
      white-space: nowrap;
      flex: none;
    }
    .action-badge.is-off {
      background: var(--sp-subtle);
      color: var(--sp-muted);
    }

    /* ============================================================
       Live Devices
       ============================================================ */
    .devices-toggle {
      width: 100%;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      padding: 2px 0;
      text-align: left;
    }
    .devices-toggle-left {
      display: inline-flex;
      align-items: center;
      gap: 6px;
    }
    .devices-summary-pill {
      padding: 3px 9px;
      border-radius: 999px;
      background: var(--sp-subtle);
      color: var(--sp-muted);
      font-size: 12px;
      font-weight: 600;
    }
    .devices-grid {
      display: grid;
      grid-template-columns: repeat(auto-fill, minmax(210px, 1fr));
      gap: 8px;
      margin-top: 12px;
    }
    .device-pill {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      padding: 10px 12px;
      border-radius: 10px;
      background: var(--sp-subtle);
      border: 1px solid transparent;
      font-size: 13px;
    }
    .device-pill.is-active {
      border-color: var(--sp-primary);
      background: var(--sp-primary-tint);
    }
    .device-name {
      font-weight: 600;
      min-width: 0;
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
    }
    .device-state {
      display: inline-flex;
      align-items: center;
      gap: 5px;
      font-size: 12px;
      color: var(--sp-muted);
      flex: none;
      text-transform: capitalize;
    }
    .state-dot {
      width: 7px;
      height: 7px;
      border-radius: 50%;
      background: rgba(127, 127, 127, 0.45);
    }
    .state-dot.on {
      background: var(--sp-success);
    }

    /* ============================================================
       Mobile adjustments (<= 520px)
       ============================================================ */
    @media (max-width: 520px) {
      .section {
        padding: 16px;
      }
      .editor-shell {
        padding: 14px 16px 18px;
      }
      .standalone-header {
        padding: 16px;
      }
      .date-strip {
        gap: 4px;
      }
      .strip-day {
        min-height: 54px;
        border-radius: 10px;
      }
      .weekday-grid {
        gap: 4px;
      }
      .day-pill {
        font-size: 11px;
        min-height: 44px;
      }
      .sched-row {
        flex-direction: column;
        align-items: stretch;
        gap: 10px;
      }
      .sched-row .seg-control {
        width: 100%;
      }
      .event-time {
        min-width: 68px;
        font-size: 11px;
      }
      .devices-grid {
        grid-template-columns: 1fr;
      }
    }
  `;
}

window.customCards = window.customCards ?? [];
window.customCards.push({
  type: "scheduler-plus-dashboard-card",
  name: "Scheduler+ Operations",
  description: "Day modes, live device states, and the next 24 hours or week.",
});

@customElement("scheduler-plus-dashboard-editor")
class SchedulerPlusDashboardEditor extends LitElement {
  @property({ attribute: false }) hass?: HomeAssistant;
  @state() private _config: DashboardConfig = {};
  @state() private _modes: OperatingMode[] = [];
  @state() private _error = "";

  setConfig(config: DashboardConfig) {
    this._config = config;
  }

  protected override updated(changed: Map<string, unknown>) {
    if (changed.has("hass") && this.hass && !this._modes.length) {
      void fetchModes(this.hass)
        .then((data) => {
          this._modes = data.modes;
        })
        .catch((error) => {
          this._error = formatApiError(error);
        });
    }
  }

  private _change(update: Partial<DashboardConfig>) {
    this._config = { ...this._config, ...update };
    this.dispatchEvent(
      new CustomEvent("config-changed", {
        detail: { config: this._config },
        bubbles: true,
        composed: true,
      }),
    );
  }

  private _changePresets(value: string) {
    const names = value
      .split(",")
      .map((name) => name.trim())
      .filter(Boolean);
    this._change({ mode_presets: names.length ? names : undefined });
  }

  protected override render() {
    return html`<label
        >Dashboard title<input
          .value=${this._config.title ?? ""}
          @input=${(e: Event) =>
            this._change({ title: (e.target as HTMLInputElement).value })}
      /></label>
      <label
        >Default view<select
          .value=${this._config.default_view ?? "24h"}
          @change=${(e: Event) =>
            this._change({
              default_view: (e.target as HTMLSelectElement).value as DashboardView,
            })}
        >
          <option value="now">Now</option>
          <option value="24h">Next 24 hours</option>
          <option value="week">Next 7 days</option>
        </select></label
      >
      <label
        ><input
          type="checkbox"
          .checked=${this._config.show_devices !== false}
          @change=${(e: Event) =>
            this._change({
              show_devices: (e.target as HTMLInputElement).checked,
            })}
        />Show live devices</label
      >
      <label
        ><input
          type="checkbox"
          .checked=${this._config.show_modes !== false}
          @change=${(e: Event) =>
            this._change({
              show_modes: (e.target as HTMLInputElement).checked,
            })}
        />Show modes</label
      >
      <h3>Devices to show</h3>
      <p>
        Leave empty to show every device. Otherwise the outlook and live
        devices only include these devices - useful for a card on a room's
        own dashboard page.
      </p>
      <scheduler-plus-entity-multi-picker
        .hass=${this.hass}
        .value=${this._config.entities ?? []}
        .domains=${ALL_DEVICE_DOMAINS}
        @value-changed=${(e: CustomEvent<{ value: string[] }>) =>
          this._change({ entities: e.detail.value.length ? e.detail.value : undefined })}
      ></scheduler-plus-entity-multi-picker>
      <h3>Suggested mode names</h3>
      <p>
        Offered as one-tap starting points until the first mode exists. Comma
        separated; leave empty for the defaults.
      </p>
      <label
        ><input
          .value=${(this._config.mode_presets ?? DEFAULT_MODE_PRESETS).join(", ")}
          @change=${(e: Event) =>
            this._changePresets((e.target as HTMLInputElement).value)}
      /></label>
      <h3>Visible mode controls</h3>
      <p>All modes are shown by default. These choices only change the display.</p>
      ${this._error ? html`<p role="alert">${this._error}</p>` : nothing}
      ${this._modes.map(
        (m) => html`<label
          ><input
            type="checkbox"
            .checked=${!this._config.modes || this._config.modes.includes(m.id)}
            @change=${(e: Event) => {
              const selected =
                this._config.modes ?? this._modes.map((mode) => mode.id);
              this._change({
                modes: (e.target as HTMLInputElement).checked
                  ? [...selected, m.id]
                  : selected.filter((id) => id !== m.id),
              });
            }}
          />${m.name}</label
        >`,
      )}`;
  }

  static override styles = css`
    label {
      display: flex;
      align-items: center;
      gap: 12px;
      margin: 16px 0;
      font-size: 14px;
    }
    input,
    select {
      padding: 10px;
      border: 1px solid var(--divider-color);
      border-radius: 6px;
      background: var(--card-background-color);
      color: var(--primary-text-color);
      font: inherit;
    }
    input:not([type="checkbox"]) {
      flex: 1;
      min-width: 0;
    }
    p {
      font-size: 13px;
      color: var(--secondary-text-color);
    }
  `;
}
