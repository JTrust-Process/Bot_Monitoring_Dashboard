// Market calendar checks for the web card. Offline, with fixed times. Run from the repository root.
const fs = require("fs"), path = require("path"), vm = require("vm");
const cal = JSON.parse(fs.readFileSync(path.join(__dirname, "market_calendar.json")));
const src = fs.readFileSync("dashboard/components/HealthDashboard.jsx", "utf8");
const code = src.slice(src.indexOf("const NYSE_HOLIDAYS_ISO"), src.indexOf("function deriveStatus"));

let now;
class Clock extends Date { constructor(...args) { super(...(args.length ? args : [now])); } }
const ctx = vm.createContext({ Date: Clock, Intl, console });
vm.runInContext(code + "\nthis.open = inMarketHours; this.stale = holidayDataIsStale;", ctx);

let checks = 0, failures = 0;
const check = (stamp, actual, expected, why) => {
  checks++;
  if (actual !== expected) { failures++; console.log("FAIL", stamp, why, "expected", expected); }
};
const openAt = (stamp) => { now = stamp; return ctx.open(); };

const [first, last] = [cal.years[0], cal.years.at(-1)];
for (let d = new Date(Date.UTC(first, 0, 1)); d.getUTCFullYear() <= last; d.setUTCDate(d.getUTCDate() + 1)) {
  if ([0, 6].includes(d.getUTCDay())) continue;
  const iso = d.toISOString().slice(0, 10);
  const openDay = !cal.holidays.includes(iso);
  check(iso, openAt(`${iso}T16:30:00Z`), openDay, "midday");
  check(iso, openAt(`${iso}T19:00:00Z`), openDay && !cal.early_closes.includes(iso), "afternoon");
}
for (const [stamp, expected, why] of cal.moments) check(stamp, openAt(stamp), expected, why);
for (const [year, expected] of [[2027, false], [2028, false], [2029, true]]) {
  now = `${year}-06-01T16:00:00Z`;
  check(now, ctx.stale(), expected, "coverage warning");
}
console.log(`${checks} checks, ${failures} failures`);
process.exitCode = failures || checks < 1500 ? 1 : 0;
