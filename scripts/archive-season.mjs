/**
 * archive-season.mjs
 * Keeps a finished season. Changing scripts/season.json makes every fetch
 * overwrite public/ with the new year, so fetch-f1-data.mjs calls archiveSeason()
 * before it writes: when the data on disk belongs to another season, all of it is
 * copied to public/archive/{season}/ first. The app opens it at ?season=2026.
 *
 * By hand: npm run archive-season
 */
import fs from "node:fs";
import path from "node:path";
import { pathToFileURL } from "node:url";

const FILES = ["data.json", "season-stats.json", "driver-quotes.json", "tracks.json", "openf1"];
const read = p => { try { return JSON.parse(fs.readFileSync(p, "utf8")); } catch { return null; } };

// Copy the season on disk to the archive, unless it is `next` (still current) or
// already there. Returns the season archived, or null.
export function archiveSeason({ root = "public", next = null } = {}) {
  const season = read(path.join(root, "data.json"))?.season;
  if (!season || season === next) return null;
  const to = path.join(root, "archive", String(season));
  if (fs.existsSync(path.join(to, "data.json"))) return null;
  fs.mkdirSync(to, { recursive: true });
  // data.json last: its presence marks a complete archive
  for (const f of [...FILES.slice(1), FILES[0]]) if (fs.existsSync(path.join(root, f))) fs.cpSync(path.join(root, f), path.join(to, f), { recursive: true });
  console.log(`🗄️  Archived ${season} to ${to}`);
  return season;
}

// [{season, champion, team, constructors}], newest first — for the season links
export function archivedSeasons(root = "public") {
  const dir = path.join(root, "archive");
  if (!fs.existsSync(dir)) return [];
  return fs.readdirSync(dir).map(y => read(path.join(dir, y, "data.json"))).filter(Boolean)
    .map(d => ({ season: d.season, champion: d.drivers?.[0]?.name || null, team: d.drivers?.[0]?.team || null, constructors: d.constructors?.[0]?.team || null }))
    .sort((a, b) => b.season - a.season);
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href && !archiveSeason()) console.log("Nothing to archive (already there).");
