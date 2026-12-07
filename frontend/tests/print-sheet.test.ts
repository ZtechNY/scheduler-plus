import test from "node:test";
import assert from "node:assert/strict";
import type { DayScheduleEvent, WeekScheduleDay } from "../src/api";
import { buildPrintHtml, escapeHtml } from "../src/print-sheet";

function event(overrides: Partial<DayScheduleEvent> = {}): DayScheduleEvent {
  return {
    schedule_id: "s",
    schedule_name: "Shul <Main>",
    device_type: "light",
    entities: ["light.a"],
    rule_id: "r",
    rule_name: "Evening",
    action: {},
    on_at: "2026-12-12T18:00:00",
    off_at: "2026-12-12T23:00:00",
    ...overrides,
  };
}

const shabbos: WeekScheduleDay = {
  date: "2026-12-12",
  events: [event()],
  calendar: {
    hebrew_date: { en: "2 Teves 5787", he: "ב׳ טבת תשפ״ז" },
    holidays: [{ en: "Chanuka", he: "חנוכה" }],
    parsha: { en: "Mikeitz", he: "מקץ" },
  },
};

test("escapes user-provided names", () => {
  const page = buildPrintHtml([shabbos], "en", () => "Lamp & <b>");
  assert.ok(page.includes("Shul &lt;Main&gt;"));
  assert.ok(page.includes("Lamp &amp; &lt;b&gt;"));
  assert.ok(!page.includes("<Main>"));
});

test("English sheet shows Hebrew date, holiday and parsha", () => {
  const page = buildPrintHtml([shabbos, { ...shabbos, date: "2026-12-13", calendar: undefined }], "en", (id) => id);
  assert.ok(page.includes("2 Teves 5787"));
  assert.ok(page.includes("Chanuka"));
  assert.ok(page.includes("Parshas Mikeitz"));
  assert.ok(page.includes('dir="ltr"'));
  assert.ok(page.includes("Weekly schedule"));
});

test("Yiddish sheet is right-to-left and uses Hebrew labels", () => {
  const page = buildPrintHtml([shabbos], "yi", (id) => id);
  assert.ok(page.includes('dir="rtl"'));
  assert.ok(page.includes("שבת קודש"));
  assert.ok(page.includes("פרשת מקץ"));
  assert.ok(page.includes("ב׳ טבת תשפ״ז"));
  assert.ok(!page.includes("Parshas"));
});

test("both languages appear together", () => {
  const page = buildPrintHtml([shabbos], "both", (id) => id);
  assert.ok(page.includes("Parshas Mikeitz"));
  assert.ok(page.includes("פרשת מקץ"));
});

test("a skipped occurrence prints as skipped, and empty days say so", () => {
  const skipped = event({ on_at: null, off_at: null, planned_on_at: "2026-12-12T18:00:00" });
  const page = buildPrintHtml(
    [{ ...shabbos, events: [skipped] }, { date: "2026-12-13", events: [] }],
    "en",
    (id) => id,
  );
  assert.ok(page.includes('class="tag tag-skipped">Skipped'));
  assert.ok(page.includes('<s class="cancelled">'));
  assert.ok(page.includes("Nothing scheduled"));
});

test("a moved occurrence shows the new time, the old one struck, and a Changed tag", () => {
  const moved = event({ on_at: "2026-12-12T18:30:00", planned_on_at: "2026-12-12T18:00:00" });
  const page = buildPrintHtml([{ ...shabbos, events: [moved] }], "en", (id) => id);
  assert.ok(page.includes("tag-changed"));
  assert.ok(page.includes('class="was"'));
});

test("week header shows the date range and column headings", () => {
  const page = buildPrintHtml([shabbos, { date: "2026-12-13", events: [] }], "both", (id) => id);
  assert.ok(page.includes("Devices"));
  assert.ok(page.includes("מכשירים"));
  assert.ok(page.includes(" – "));
});

test("shows the Scheduler+ mark without a site logo, and the site logo when set", () => {
  const plain = buildPrintHtml([shabbos], "en", (id) => id);
  assert.ok(plain.includes('class="mark"'));
  const logo = "data:image/png;base64,iVBORw0KGgo=";
  const branded = buildPrintHtml([shabbos], "en", (id) => id, { logo });
  assert.ok(branded.includes(`<img class="logo" src="${logo}"`));
  assert.ok(!branded.includes('class="mark"'));
});

test("a logo that is not a plain image data URL is ignored", () => {
  const page = buildPrintHtml([shabbos], "en", (id) => id, { logo: 'javascript:alert(1)"' });
  assert.ok(!page.includes("javascript:"));
  assert.ok(page.includes('class="mark"'));
});

test("escapeHtml covers quotes", () => {
  assert.equal(escapeHtml(`"a" 'b'`), "&quot;a&quot; &#39;b&#39;");
});
