import { describe, expect, it } from "vitest";
import { describeScheduledCron, formatScheduledNextRun } from "../scheduledTaskPresentation.js";

describe("scheduled task presentation", () => {
    it("uses standard zero-based cron weekdays", () => {
        expect(describeScheduledCron("30 2 * * 6")).toContain("Saturday");
        expect(describeScheduledCron("0 0 * * 0")).toContain("Sunday");
        expect(describeScheduledCron("0 0 * * 7")).toContain("Sunday");
        expect(describeScheduledCron("0 0 * * 1")).toContain("Monday");
    });

    it("falls back to the original invalid cron expression", () => {
        expect(describeScheduledCron("invalid")).toBe("invalid");
    });

    it("distinguishes both real instants in a repeated local hour", () => {
        const base = { next_run: "2026-10-25 02:30:00", timezone: "Europe/Rome" };
        expect(formatScheduledNextRun({ ...base, next_run_iso: "2026-10-25T02:30:00+02:00" })).toBe("2026-10-25 02:30:00 +02:00 (Europe/Rome)");
        expect(formatScheduledNextRun({ ...base, next_run_iso: "2026-10-25T02:30:00+01:00" })).toBe("2026-10-25 02:30:00 +01:00 (Europe/Rome)");
    });

    it("does not invent an offset for legacy responses", () => {
        expect(formatScheduledNextRun({ next_run: "2026-03-29 03:30:00", timezone: "Europe/Rome" })).toBe("2026-03-29 03:30:00 (Europe/Rome) — offset unavailable");
        expect(formatScheduledNextRun({ next_run_iso: "2026-03-29T01:30:00Z", timezone: "UTC" })).toBe("2026-03-29 01:30:00 +00:00 (UTC)");
        expect(formatScheduledNextRun({})).toBe("Unavailable");
    });
});
