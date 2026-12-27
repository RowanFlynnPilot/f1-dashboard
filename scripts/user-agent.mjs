// How every fetch script identifies itself. Jolpica requires a custom
// User-Agent (https://github.com/jolpica/jolpica-f1/tree/main/docs) and answers
// 403 to runtime defaults such as Node's "node": from 23 Nov 2026 that froze
// the site at round 21 for five weeks. Name, version, and where to find us.
import fs from "node:fs";

const { version } = JSON.parse(fs.readFileSync(new URL("../package.json", import.meta.url), "utf8"));

export const USER_AGENT = `f1-season-sheets/${version} (+https://github.com/RowanFlynnPilot/f1-dashboard)`;
