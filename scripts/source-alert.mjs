/**
 * source-alert.mjs
 * Turns repeated failures into something that gets noticed. A red run alone
 * wasn't: 35 of them in a row went unseen while the site sat five weeks behind.
 * After two failed runs in a row this opens one GitHub issue (which emails the
 * repository's watchers); the next good run closes it.
 *
 * CI only (deploy.yml, last step). Uses the runner's gh CLI and GITHUB_TOKEN.
 * Never fails the job.
 */
import { execFileSync } from "node:child_process";
import { pathToFileURL } from "node:url";

export const ALERT_TITLE = "Data pipeline is failing: the site is out of date";

// What to do, given this run, the run before it and any open alert. A cancelled
// run says nothing either way.
export function alertAction({ failed, cancelled = false, previousFailed, openIssue }) {
  if (cancelled) return "none";
  if (failed) return openIssue ? "none" : previousFailed ? "open" : "none";
  return openIssue ? "close" : "none";
}

const gh = (...args) => execFileSync("gh", args, { encoding: "utf8" }).trim();

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) try {
  const env = process.env;
  const steps = { Jolpica: env.JOLPICA_OUTCOME, OpenF1: env.OPENF1_OUTCOME, quotes: env.QUOTES_OUTCOME };
  const down = Object.entries(steps).filter(([, v]) => v === "failure").map(([k]) => k);
  const failed = env.JOB_STATUS !== "success";
  const runs = JSON.parse(gh("run", "list", "--workflow", "deploy.yml", "--branch", "main", "--status", "completed", "--limit", "10", "--json", "conclusion,databaseId"));
  const before = runs.find(r => String(r.databaseId) !== env.GITHUB_RUN_ID && (r.conclusion === "success" || r.conclusion === "failure"));
  const open = JSON.parse(gh("issue", "list", "--state", "open", "--search", `"${ALERT_TITLE}" in:title`, "--json", "number,title")).find(i => i.title === ALERT_TITLE);
  const action = alertAction({ failed, cancelled: env.JOB_STATUS === "cancelled", previousFailed: before?.conclusion === "failure", openIssue: open });
  const url = `${env.GITHUB_SERVER_URL}/${env.GITHUB_REPOSITORY}/actions/runs/${env.GITHUB_RUN_ID}`;
  if (action === "open") {
    gh("issue", "create", "--title", ALERT_TITLE, "--body",
      `Two runs in a row have failed. ${down.length ? `Failing source: **${down.join(", ")}**. The site still deploys, with that source's last good data.` : "No data source failed, so it is the build, the deploy or saving the data: the run says which."}\n\nLatest run: ${url}\n\nThis issue closes itself when a run succeeds.`);
  } else if (action === "close") {
    gh("issue", "close", String(open.number), "--comment", `Recovered: ${url}`);
  }
  console.log(`Alert: ${action}`);
} catch (e) {
  console.log(`::warning title=Source alert::could not check or update the alert issue: ${e.message.split("\n")[0]}`);
}
