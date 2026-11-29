import cronstrue from "cronstrue";

// Standard cron: 0 (or 7) is Sunday, 6 is Saturday.
export function describeScheduledCron(expression) {
    try {
        return cronstrue.toString(expression, { dayOfWeekStartIndexZero: true });
    } catch {
        return expression;
    }
}

// Display the server-provided schedule time and offset as-is. Parsing a
// timezone-less SQL-style date in the browser can change its meaning.
export function formatScheduledNextRun(task) {
    const timezone = task.timezone ? ` (${task.timezone})` : "";
    const iso = typeof task.next_run_iso === "string" ? task.next_run_iso : "";
    const match = /^(\d{4}-\d{2}-\d{2})T(\d{2}:\d{2}:\d{2})(Z|[+-]\d{2}:\d{2})$/.exec(iso);
    if (match) {
        return `${match[1]} ${match[2]} ${match[3] === "Z" ? "+00:00" : match[3]}${timezone}`;
    }
    return task.next_run ? `${task.next_run}${timezone} — offset unavailable` : "Unavailable";
}
