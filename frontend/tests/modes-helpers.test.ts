import test from "node:test";
import assert from "node:assert/strict";
import type { OperatingMode } from "../src/api";
import type { Schedule } from "../src/types";
import {
  addDays,
  buildWeekStrip,
  findNextScheduledDay,
  formatPlural,
  formatRepeatDays,
  formatTime12h,
  getScheduleRole,
  isModeActive,
  isModeOverridden,
  normalizeWeekdays,
  partitionModeSchedules,
  pausedNotice,
  scopeToDevices,
  splitBidiText,
  summarizeSchedule,
  weekdayOf,
} from "../src/modes-helpers";

function makeMode(overrides: Partial<OperatingMode> = {}): OperatingMode {
  return {
    id: "m1",
    name: "Rabbi In",
    weekdays: ["fri"],
    dates: {},
    run_schedules: ["s_tish"],
    skip_schedules: [],
    rev: 1,
    ...overrides,
  };
}

function makeSchedule(overrides: Partial<Schedule> = {}): Schedule {
  return {
    id: "s1",
    name: "היכל פרייטיג – 9:00 PM Tish",
    device_type: "climate",
    entities: ["climate.u2", "climate.u3"],
    enabled: true,
    rules: [
      {
        id: "r1",
        name: "9 PM Tish",
        enabled: true,
        on_enabled: true,
        off_enabled: false,
        on_time: { provider: "fixed", params: { time: "21:00" } },
        off_time: null,
        action: { hvac_mode: "cool", target_temperature: 65 },
        off_action: null,
        days: ["fri"],
        date_mode: "always",
        dates: [],
        day_conditions: [],
        outdoor_condition: null,
      },
    ],
    ...overrides,
  };
}

test("addDays and weekdayOf align with UTC calendar dates", () => {
  assert.equal(weekdayOf("2026-12-06"), "sun");
  assert.equal(weekdayOf("2026-12-11"), "fri");
  assert.equal(addDays("2026-12-06", 5), "2026-12-11");
  assert.equal(addDays("2026-12-31", 1), "2027-01-01");
});

test("isModeActive matches backend precedence: explicit date beats weekly repeat", () => {
  const m = makeMode({
    weekdays: ["fri"],
    dates: { "2026-12-11": false, "2026-12-07": true },
  });
  assert.equal(isModeActive(m, "2026-12-06"), false); // Sun, no override
  assert.equal(isModeActive(m, "2026-12-07"), true); // Mon, overridden ON
  assert.equal(isModeActive(m, "2026-12-11"), false); // Fri, overridden OFF
  assert.equal(isModeActive(m, "2026-12-18"), true); // Next Fri, weekly repeat
  assert.equal(isModeOverridden(m, "2026-12-11"), true);
  assert.equal(isModeOverridden(m, "2026-12-18"), false);
});

test("formatRepeatDays produces concise plain-English labels", () => {
  assert.equal(formatRepeatDays([]), "Manual only");
  assert.equal(formatRepeatDays(["fri"]), "Every Fri");
  assert.equal(formatRepeatDays(["mon", "tue", "wed", "thu", "fri"]), "Mon–Fri");
  assert.equal(formatRepeatDays(["sat", "sun"]), "Sat & Sun");
  assert.equal(
    formatRepeatDays(["mon", "tue", "wed", "thu", "fri", "sat", "sun"]),
    "Every day",
  );
  assert.equal(formatRepeatDays(["fri", "sun"]), "Every Sun, Fri");
});

test("normalizeWeekdays sorts canonically and deduplicates", () => {
  assert.deepEqual(normalizeWeekdays(["sun", "fri", "mon", "fri"]), [
    "mon",
    "fri",
    "sun",
  ]);
});

test("findNextScheduledDay finds next Friday from Sunday and hides on Friday itself", () => {
  const m = makeMode({ weekdays: ["fri"], dates: {} });
  const next = findNextScheduledDay(m, "2026-12-06", "2026-12-06");
  assert.ok(next);
  assert.equal(next.date, "2026-12-11");
  assert.equal(next.shortLabel, "Fri, Dec 11");
  assert.equal(next.isActive, true);
  assert.equal(next.isOverridden, false);

  // When already viewing Friday, main toggle controls it directly -> null
  assert.equal(findNextScheduledDay(m, "2026-12-11", "2026-12-06"), null);

  // When Friday is overridden OFF, next reflects skipped state
  const skipped = makeMode({ weekdays: ["fri"], dates: { "2026-12-11": false } });
  const nextSkipped = findNextScheduledDay(skipped, "2026-12-06", "2026-12-06");
  assert.ok(nextSkipped);
  assert.equal(nextSkipped.isActive, false);
  assert.equal(nextSkipped.isOverridden, true);

  // Manual-only modes have no weekly next occurrence
  const manual = makeMode({ weekdays: [] });
  assert.equal(findNextScheduledDay(manual, "2026-12-06", "2026-12-06"), null);
});

test("buildWeekStrip builds 7 days with active and override flags", () => {
  const modes = [
    makeMode({ weekdays: ["fri"], dates: { "2026-12-08": true } }),
  ];
  const strip = buildWeekStrip("2026-12-06", modes);
  assert.equal(strip.length, 7);
  assert.equal(strip[0]!.date, "2026-12-06");
  assert.equal(strip[0]!.isToday, true);
  assert.equal(strip[0]!.hasActiveMode, false);

  // Tue Dec 8 has override ON
  assert.equal(strip[2]!.date, "2026-12-08");
  assert.equal(strip[2]!.hasActiveMode, true);
  assert.equal(strip[2]!.hasOverride, true);

  // Fri Dec 11 has weekly repeat ON, no override
  assert.equal(strip[5]!.date, "2026-12-11");
  assert.equal(strip[5]!.hasActiveMode, true);
  assert.equal(strip[5]!.hasOverride, false);
});

test("partitionModeSchedules pins assigned schedules first and filters by query", () => {
  const s1 = makeSchedule({ id: "s1", name: "Ladies" });
  const s2 = makeSchedule({ id: "s2", name: "היכל פרייטיג – 9:00 PM Tish" });
  const s3 = makeSchedule({ id: "s3", name: "Shabbos AC" });
  const mode = makeMode({ run_schedules: ["s2"], skip_schedules: ["s1"] });

  const all = partitionModeSchedules([s1, s2, s3], mode, "");
  assert.deepEqual(
    all.assigned.map((s) => s.id),
    ["s2", "s1"], // run pinned before skip
  );
  assert.deepEqual(
    all.unassigned.map((s) => s.id),
    ["s3"],
  );
  assert.equal(all.totalUnassigned, 1);
  assert.equal(getScheduleRole(mode, "s2"), "run");
  assert.equal(getScheduleRole(mode, "s1"), "skip");
  assert.equal(getScheduleRole(mode, "s3"), "none");

  const filtered = partitionModeSchedules([s1, s2, s3], mode, "shabbos");
  assert.equal(filtered.assigned.length, 0);
  assert.deepEqual(
    filtered.unassigned.map((s) => s.id),
    ["s3"],
  );
});

test("formatPlural, formatTime12h, and summarizeSchedule format cleanly", () => {
  assert.equal(formatPlural(1, "rule"), "1 rule");
  assert.equal(formatPlural(3, "rule"), "3 rules");
  assert.equal(formatPlural(1, "device"), "1 device");
  assert.equal(formatTime12h("21:00"), "9:00 PM");
  assert.equal(formatTime12h("00:30"), "12:30 AM");
  assert.equal(formatTime12h("08:05"), "8:05 AM");

  const summary = summarizeSchedule(makeSchedule());
  assert.equal(summary.compactLine, "Climate · 2 devices · Cool · 65° · 9:00 PM");
});

test("splitBidiText isolates Hebrew runs without scrambling mixed titles", () => {
  const segs = splitBidiText("היכל פרייטיג – 9:00 PM Tish");
  assert.deepEqual(segs, [
    { text: "היכל פרייטיג", rtl: true },
    { text: " – 9:00 PM Tish", rtl: false },
  ]);

  const parens = splitBidiText("5 back דרום (room 1)");
  assert.deepEqual(parens, [
    { text: "5 back ", rtl: false },
    { text: "דרום", rtl: true },
    { text: " (room 1)", rtl: false },
  ]);

  assert.deepEqual(splitBidiText("Ladies"), [{ text: "Ladies", rtl: false }]);
});

test("pausedNotice handles singular and plural cleanly", () => {
  assert.equal(pausedNotice([]), "");
  assert.match(pausedNotice(["Tish"]), /it is no longer assigned/);
  assert.match(pausedNotice(["A", "B"]), /they are no longer assigned/);
});

test("an inactive mode is off every day and has no next occurrence", () => {
  const mode = makeMode({ disabled: true, dates: { "2026-12-11": true } });
  assert.equal(isModeActive(mode, "2026-12-11"), false);
  assert.equal(isModeActive(mode, "2026-12-18"), false);
  assert.equal(findNextScheduledDay(mode, "2026-12-08", "2026-12-08"), null);
  assert.equal(isModeActive({ ...mode, disabled: false }, "2026-12-18"), true);
});

test("scopeToDevices keeps only the card's devices and the actions touching them", () => {
  const schedules = [{ entities: ["light.a", "light.b"] }, { entities: ["light.c"] }];
  const events = [
    { id: 1, entities: ["light.a"] },
    { id: 2, entities: ["light.c"] },
    { id: 3, entities: ["light.b", "light.c"] },
  ];
  const scoped = scopeToDevices(schedules, events, ["light.b"]);
  assert.deepEqual(scoped.devices, ["light.b"]);
  assert.deepEqual(scoped.events.map((e) => e.id), [3]);
  assert.deepEqual(scoped.inScope(["light.b", "light.c"]), ["light.b"]);

  const all = scopeToDevices(schedules, events, []);
  assert.deepEqual(all.devices, ["light.a", "light.b", "light.c"]);
  assert.equal(all.events.length, 3);
});
