#!/usr/bin/env python3
"""
fetch-driver-quotes.py
Fetches YouTube auto-captions from official F1 post-race/qualifying reaction videos,
sends them to Claude to extract 1-2 quotes per driver, and writes driver-quotes.json.

Two-phase workflow:
  1. TRANSCRIPTS (local only — YouTube blocks cloud IPs):
     python scripts/fetch-driver-quotes.py --fetch-transcripts
     → Fetches captions from YouTube, caches them in scripts/transcripts/
     → Commit these files so CI can use them

  2. QUOTES (CI or local — needs ANTHROPIC_API_KEY):
     python scripts/fetch-driver-quotes.py
     → Reads cached transcripts, sends to Claude, writes driver-quotes.json

Other usage:
  python scripts/fetch-driver-quotes.py --video-id <ID>       # Process a single video
  python scripts/fetch-driver-quotes.py --race "Japanese Grand Prix"  # Process a specific race

Requires:
  pip install youtube-transcript-api anthropic requests
  ANTHROPIC_API_KEY environment variable (for quote extraction)
"""

import argparse
import io
import json
import os
import re
import sys
import time
import unicodedata
import xml.etree.ElementTree as ET

# Fix Windows console encoding for emoji output
if sys.stdout.encoding != "utf-8":
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
    sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")
from pathlib import Path

import requests

try:
    from youtube_transcript_api import YouTubeTranscriptApi
except ImportError:
    YouTubeTranscriptApi = None

try:
    import anthropic
except ImportError:
    anthropic = None


SCRIPT_DIR = Path(__file__).parent
PROJECT_DIR = SCRIPT_DIR.parent
VIDEO_IDS_PATH = SCRIPT_DIR / "video-ids.json"
OVERRIDES_PATH = SCRIPT_DIR / "quote-overrides.json"
TRANSCRIPTS_DIR = SCRIPT_DIR / "transcripts"
DATA_JSON_PATH = PROJECT_DIR / "public" / "data.json"
OUTPUT_PATH = PROJECT_DIR / "public" / "driver-quotes.json"
# One season setting for every script (scripts/season.json); SEASON=2027 in the
# environment overrides it for a dry run of the next season.
SEASON = int(os.environ.get("SEASON") or json.loads((SCRIPT_DIR / "season.json").read_text(encoding="utf-8"))["season"])

# Official F1 YouTube channel
F1_CHANNEL_ID = "UCB_qr75-ydFVKSF9Dmo6izg"
F1_RSS_URL = f"https://www.youtube.com/feeds/videos.xml?channel_id={F1_CHANNEL_ID}"

# Title patterns for driver reaction videos
# Note: F1 has been inconsistent with phrasing — "After The Race", "After To The Race",
# etc. Match all reasonable variants. Order in SESSION_PATTERNS matters: more specific
# patterns (sprintQualifying) must come before less specific ones (sprint, qualifying).
SESSION_PATTERNS: list[tuple[str, re.Pattern]] = [
# Case-insensitive: F1 titled 2026 R17 "Drivers React After the Race", and a
# case-sensitive match silently skipped the round's race quotes.
    ("sprintQualifying", re.compile(r"Drivers React (?:After|To) Sprint Qualifying \| (\d{4}) (.+)", re.I)),
    ("sprint",           re.compile(r"Drivers React (?:After|To) Sprint \| (\d{4}) (.+)", re.I)),
    ("qualifying",       re.compile(r"Drivers React (?:To|After) Qualifying \| (\d{4}) (.+)", re.I)),
    ("race",             re.compile(r"Drivers React (?:After(?: To)? The Race|To The Race) \| (\d{4}) (.+)", re.I)),
]
SESSION_TYPES = [name for name, _ in SESSION_PATTERNS]

# YouTube title -> Jolpica raceName, where F1's video naming differs from the
# API. Only add entries that are unambiguous within the season.
YOUTUBE_RACE_ALIASES: dict[str, str] = {
    "Barcelona-Catalunya Grand Prix": "Barcelona Grand Prix",   # 2026 R7 ("Spanish GP" is Madrid, R14)
    # 2026 R16 runs at Sepang under Bahrain's name — OpenF1 and F1's own titles
    # may use either form. The April Bahrain round was taken off the calendar.
    "Bahrain Grand Prix": "Bahrain Grand Prix in Malaysia",
    "Malaysian Grand Prix": "Bahrain Grand Prix in Malaysia",
    # F1 titles the Interlagos round "São Paulo Grand Prix"; Jolpica calls it Brazilian.
    "São Paulo Grand Prix": "Brazilian Grand Prix",
    # F1's titles drop "City": "2026 Mexico Grand Prix" (R19's race video sat unmatched)
    "Mexico Grand Prix": "Mexico City Grand Prix",
}

# Transcripts longer than this are cut before extraction (the longest so far is
# ~14.5k chars; Sonnet's context is far larger, so this only guards runaway input)
MAX_TRANSCRIPT_CHARS = 60000


def norm_race(name: str) -> str:
    """Case- and accent-insensitive race-name key ("São Paulo" == "Sao Paulo")."""
    return unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().casefold().strip()


ALIASES_NORM = {norm_race(k): v for k, v in YOUTUBE_RACE_ALIASES.items()}


def _race_tokens(name: str) -> set[str]:
    return {t for t in re.findall(r"[a-z]+", norm_race(name)) if t not in ("grand", "prix")}


_SCHEDULE_NAMES: list[str] | None = None


def schedule_race_names() -> list[str]:
    """This season's Jolpica race names, from data.json (empty if unreadable)."""
    global _SCHEDULE_NAMES
    if _SCHEDULE_NAMES is None:
        try:
            with open(DATA_JSON_PATH, encoding="utf-8") as f:
                _SCHEDULE_NAMES = [r["name"] for r in json.load(f).get("schedule", [])]
        except Exception:
            _SCHEDULE_NAMES = []
    return _SCHEDULE_NAMES


def canonical_race(title_race: str, names: list[str] | None = None) -> str:
    """Map a race name from a YouTube title to the Jolpica raceName it refers to.

    An exact (case/accent-insensitive) name is kept; then an alias whose race is
    on this season's calendar; otherwise a
    title whose words all appear in exactly ONE scheduled round's name maps to
    that round ("Mexico Grand Prix" → "Mexico City Grand Prix"). Ambiguous or
    unmatched names come back unchanged, so the caller's warning still fires.
    """
    names = schedule_race_names() if names is None else names
    # The calendar's own name first: aliases are per season (2026 ran its Bahrain
    # round at Sepang; a real Bahrain Grand Prix must not be filed under it)
    if any(norm_race(n) == norm_race(title_race) for n in names):
        return title_race.strip()
    alias = ALIASES_NORM.get(norm_race(title_race))
    if alias and (not names or any(norm_race(n) == norm_race(alias) for n in names)):
        return alias
    tokens = _race_tokens(title_race)
    hits = [n for n in names if tokens and tokens <= _race_tokens(n)]
    return hits[0] if len(hits) == 1 else title_race.strip()

EXTRACTION_PROMPT = """You are analyzing a transcript from an official Formula 1 YouTube video where drivers give their reactions after a {session_type} session at the {race_name}.

This is the {season} season. The COMPLETE list of drivers competing in {season} is below — every quote you extract MUST be from a driver on this list, using the team shown here. Do NOT use driver/team pairings from previous seasons. Drivers like Tsunoda, Ricciardo, Magnussen, Bottas (unless listed below) are NOT in F1 this year. If you think you hear a driver who isn't on this list, you are mistaken — either it's a different driver on the list, or the speaker is unclear and you should omit the quote.

OFFICIAL {season} DRIVER ROSTER (driver — team):
{roster}

Rules for extracting quotes:
1. Auto-generated YouTube captions have NO speaker labels. You must identify the speaker from context: the host/interviewer addressing them by name, the driver self-identifying ("as a Ferrari driver…"), or unambiguous content (e.g. discussing their own finishing position which matches results).
2. If you cannot confidently identify the speaker, OMIT the quote. Do not guess. It is much better to return fewer high-confidence quotes than to misattribute.
3. The "team" field MUST match the roster above exactly. Never use a driver's prior-season team.
4. The "driver" field MUST be a name from the roster above. Use the full name as shown.
5. Aim for 1-2 quotes per identified driver. Quotes should be complete, meaningful sentences capturing the driver's actual point. Clean up filler words and stuttering but stay faithful to what was said.

Return ONLY valid JSON in this exact format (no markdown, no extra text):
{{
  "quotes": [
    {{
      "driver": "Full Driver Name (must match roster)",
      "team": "Team Name (must match roster)",
      "quote": "The actual quote from the driver",
      "context": "Brief 3-8 word description of what they're discussing"
    }}
  ]
}}

Here is the transcript:

{transcript}"""

# Structured-output schema matching the JSON shape in EXTRACTION_PROMPT — the API
# guarantees the response parses against this, so no fence-stripping/retry needed.
QUOTES_SCHEMA = {
    "type": "object",
    "properties": {
        "quotes": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "driver": {"type": "string"},
                    "team": {"type": "string"},
                    "quote": {"type": "string"},
                    "context": {"type": "string"},
                },
                "required": ["driver", "team", "quote", "context"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["quotes"],
    "additionalProperties": False,
}


def transcript_path(video_id: str) -> Path:
    """Return the cached transcript file path for a video."""
    return TRANSCRIPTS_DIR / f"{video_id}.txt"


def load_roster(round_num: int | None = None) -> tuple[str, dict[str, str]]:
    """Load the driver roster from data.json — for one round when given.

    Returns (formatted_roster_block, {driver_name_lower: team}) for prompt
    injection and post-filtering. With a round that has a classification, the
    roster is exactly who raced it, with the team they raced for: a mid-season
    seat change (2026: Lawson to Red Bull from round 12) must neither relabel
    earlier quotes nor list a driver who sat that round out. Otherwise it is the
    full standings with current teams. Falls back to an empty roster (no
    filtering) if data.json is missing — extraction still runs but loses the
    safety net.
    """
    if not DATA_JSON_PATH.exists():
        print(f"  ⚠️  {DATA_JSON_PATH} not found — roster filter disabled")
        return "(roster unavailable)", {}

    with open(DATA_JSON_PATH, encoding="utf-8") as f:
        data = json.load(f)

    drivers = data.get("drivers", [])
    if not drivers:
        return "(roster unavailable)", {}

    entries = [(d.get("name", ""), d.get("team", "")) for d in drivers]
    if round_num is not None:
        by_id = {d.get("driverId"): d.get("name", "") for d in drivers}
        race = next((r for r in data.get("races", []) if r.get("round") == round_num), None)
        rows = [(by_id.get(r.get("did")), r.get("team")) for r in (race or {}).get("results", [])]
        if rows and all(name for name, _ in rows):
            entries = rows

    # Group by team for a readable prompt block
    by_team: dict[str, list[str]] = {}
    roster_map: dict[str, str] = {}
    for name, team in entries:
        name = (name or "").strip()
        team = (team or "").strip()
        if not name or not team:
            continue
        by_team.setdefault(team, []).append(name)
        roster_map[name.lower()] = team

    lines = []
    for team in sorted(by_team):
        for name in sorted(by_team[team]):
            lines.append(f"  - {name} — {team}")

    return "\n".join(lines), roster_map


def load_overrides() -> list[dict]:
    """Load manual quote overrides; empty list if file missing or malformed."""
    if not OVERRIDES_PATH.exists():
        return []
    try:
        with open(OVERRIDES_PATH, encoding="utf-8") as f:
            data = json.load(f)
        return data.get("overrides", [])
    except (json.JSONDecodeError, OSError) as e:
        print(f"  ⚠️  Could not load {OVERRIDES_PATH}: {e}")
        return []


def apply_overrides(rounds_data: list[dict], overrides: list[dict]) -> int:
    """Apply manual driver/team overrides to extracted quotes. Returns count applied."""
    if not overrides:
        return 0
    applied = 0
    for r in rounds_data:
        for session_name, session in r.get("sessions", {}).items():
            for q in session.get("quotes", []):
                quote_text = (q.get("quote") or "").lower()
                for rule in overrides:
                    if rule.get("round") != r.get("round"):
                        continue
                    if rule.get("session") != session_name:
                        continue
                    match = (rule.get("matchText") or "").lower()
                    if match and match in quote_text:
                        new_driver = rule.get("newDriver")
                        new_team = rule.get("newTeam")
                        if not new_driver or not new_team:
                            print(f"      ⚠️  Skipping malformed override rule (needs newDriver+newTeam): {rule}")
                            continue
                        old_driver = q.get("driver")
                        q["driver"] = new_driver
                        q["team"] = new_team
                        print(f"      ✍️  Override applied: R{r['round']} {session_name} — "
                              f"'{old_driver}' → '{rule['newDriver']}' "
                              f"(matched: '{rule.get('matchText')}')")
                        applied += 1
                        break
    return applied


def filter_quotes(quotes: list[dict], roster_map: dict[str, str]) -> list[dict]:
    """Drop quotes whose driver isn't on the current roster; fix any team mismatch."""
    if not roster_map:
        return quotes
    kept = []
    for q in quotes:
        name = (q.get("driver") or "").strip()
        canonical_team = roster_map.get(name.lower())
        if not canonical_team:
            print(f"      🚫 Dropping quote — '{name}' not on {SEASON} roster")
            continue
        if q.get("team") != canonical_team:
            print(f"      🔧 Correcting team for {name}: '{q.get('team')}' → '{canonical_team}'")
            q["team"] = canonical_team
        kept.append(q)
    return kept


def discover_new_videos(season_videos: dict) -> int:
    """Check the F1 YouTube RSS feed for new 'Drivers React' videos and update video-ids.json."""
    race_to_round = {}
    if DATA_JSON_PATH.exists():
        try:
            with open(DATA_JSON_PATH, encoding="utf-8") as f:
                data = json.load(f)
            for race in data.get("schedule", []):
                race_to_round[norm_race(race["name"])] = (race["round"], race["name"])
        except Exception:
            pass

    if not race_to_round:
        print("  ⚠️  Could not load race schedule from data.json, skipping auto-discovery")
        return 0

    print("🔍 Checking F1 YouTube channel for new reaction videos...")
    try:
        resp = requests.get(F1_RSS_URL, timeout=15)
        resp.raise_for_status()
    except Exception as e:
        print(f"  ⚠️  Could not fetch RSS feed: {e}")
        return 0

    root = ET.fromstring(resp.text)
    ns = {"atom": "http://www.w3.org/2005/Atom", "yt": "http://www.youtube.com/xml/schemas/2015"}

    found = 0
    for entry in root.findall("atom:entry", ns):
        title = entry.findtext("atom:title", "", ns)
        video_id_el = entry.find("yt:videoId", ns)
        if video_id_el is None:
            continue
        video_id = video_id_el.text

        for session_type, pattern in SESSION_PATTERNS:
            m = pattern.match(title)
            if m and int(m.group(1)) == SEASON:
                race_name = canonical_race(m.group(2))
                round_num, race_name = race_to_round.get(norm_race(race_name), (None, race_name))
                if round_num:
                    rkey = str(round_num)
                    if rkey not in season_videos:
                        season_videos[rkey] = {"raceName": race_name}
                    if not season_videos[rkey].get(session_type):
                        season_videos[rkey][session_type] = video_id
                        season_videos[rkey]["raceName"] = race_name
                        print(f"  ✨ Discovered {session_type} video for R{round_num} {race_name}: {video_id}")
                        found += 1
                else:
                    # YouTube title naming may not match Jolpica raceName exactly
                    # (2026 has BOTH "Barcelona Grand Prix" and "Spanish Grand Prix").
                    # Add a YOUTUBE_RACE_ALIASES entry or the ID to video-ids.json manually.
                    print(f"  ⚠️  '{race_name}' from video title doesn't match any round in data.json "
                          f"— add {video_id} to video-ids.json manually if it belongs to this season")
                break  # Don't try less-specific patterns against the same title

    if found > 0:
        with open(VIDEO_IDS_PATH, encoding="utf-8") as f:
            all_ids = json.load(f)
        all_ids[str(SEASON)] = season_videos
        with open(VIDEO_IDS_PATH, "w", encoding="utf-8") as f:
            json.dump(all_ids, f, indent=2, ensure_ascii=False)
            f.write("\n")  # same layout as scripts/merge-video-ids.mjs
        print(f"  📝 Updated video-ids.json with {found} new video(s)")
    else:
        print("  ℹ️  No new reaction videos found")

    return found


def search_youtube(query: str) -> list[tuple[str, str, str]]:
    """(videoId, title, channel) for each video on a YouTube search-results page."""
    url = "https://www.youtube.com/results?search_query=" + requests.utils.quote(query)
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/140 Safari/537.36",
               "Accept-Language": "en-US,en;q=0.9"}
    html = requests.get(url, headers=headers, timeout=20).text
    m = re.search(r"var ytInitialData = (\{.*?\});</script>", html, re.S)
    if not m:
        return []
    found = []

    def walk(node):
        if isinstance(node, dict):
            vr = node.get("videoRenderer")
            if vr:
                runs = lambda k: "".join(r.get("text", "") for r in vr.get(k, {}).get("runs", []))
                found.append((vr.get("videoId"), runs("title"), runs("ownerText")))
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(json.loads(m.group(1)))
    return found


def expected_sessions(race: dict) -> list[str]:
    return ["sprintQualifying", "sprint", "qualifying", "race"] if race.get("sprint") else ["qualifying", "race"]


def backfill_missing_videos(season_videos: dict) -> int:
    """For finished rounds still missing a session's video, search YouTube.

    The RSS feed only holds F1's ~15 latest uploads, and a race weekend's burst
    pushes Friday's videos off it before the Monday run (2026 R17 lost its
    sprint-qualifying video that way). Local runs only — search pages may not
    serve CI. Accepts only FORMULA 1-owned titles that match a session pattern
    and this round's race, and only fills gaps, never replaces an ID.
    """
    if not DATA_JSON_PATH.exists():
        return 0
    with open(DATA_JSON_PATH, encoding="utf-8") as f:
        schedule = json.load(f).get("schedule", [])
    found = 0
    for race in schedule:
        if not race.get("completed"):
            continue
        rkey = str(race["round"])
        have = season_videos.get(rkey, {})
        missing = [s for s in expected_sessions(race) if not have.get(s)]
        if not missing:
            continue
        print(f"  🔎 R{rkey} {race['name']}: searching YouTube for {', '.join(missing)}")
        names = {race["name"]} | {k for k, v in YOUTUBE_RACE_ALIASES.items() if v == race["name"]}
        results = []
        for name in names:
            try:
                results += search_youtube(f"Drivers React {SEASON} {name}")
            except Exception as e:
                print(f"     ⚠️  search failed: {e}")
            time.sleep(1)
        for vid, title, owner in results:
            if owner.strip().upper() != "FORMULA 1":
                continue
            for session_type, pattern in SESSION_PATTERNS:
                m = pattern.match(title)
                if not m:
                    continue
                if (session_type in missing and int(m.group(1)) == SEASON
                        and norm_race(canonical_race(m.group(2))) == norm_race(race["name"])
                        and not season_videos.setdefault(rkey, {"raceName": race["name"]}).get(session_type)):
                    season_videos[rkey][session_type] = vid
                    print(f"     ✨ {session_type}: {vid} ({title})")
                    found += 1
                break
    if found:
        with open(VIDEO_IDS_PATH, encoding="utf-8") as f:
            all_ids = json.load(f)
        all_ids[str(SEASON)] = season_videos
        with open(VIDEO_IDS_PATH, "w", encoding="utf-8") as f:
            json.dump(all_ids, f, indent=2, ensure_ascii=False)
            f.write(chr(10))  # trailing newline, same layout as merge-video-ids.mjs
    return found


def fetch_transcript_from_youtube(video_id: str) -> str | None:
    """Fetch auto-generated captions from YouTube and cache to disk."""
    if YouTubeTranscriptApi is None:
        print("      ⚠️  youtube-transcript-api not installed. Run: pip install youtube-transcript-api")
        return None
    try:
        ytt_api = YouTubeTranscriptApi()
        transcript = ytt_api.fetch(video_id, languages=["en"])
        full_text = " ".join(snippet.text for snippet in transcript)
        # Cache to disk
        TRANSCRIPTS_DIR.mkdir(exist_ok=True)
        transcript_path(video_id).write_text(full_text, encoding="utf-8")
        print(f"      💾 Cached transcript ({len(full_text)} chars)")
        return full_text
    except Exception as e:
        print(f"      ⚠️  Could not fetch transcript for {video_id}: {e}")
        return None


def get_transcript(video_id: str) -> str | None:
    """Get transcript from cache, or return None if not cached."""
    cached = transcript_path(video_id)
    if cached.exists():
        text = cached.read_text(encoding="utf-8")
        print(f"      📂 Using cached transcript ({len(text)} chars)")
        return text
    return None


def extract_quotes(transcript: str, race_name: str, session_type: str,
                   roster_block: str, roster_map: dict[str, str]) -> list[dict] | None:
    """Send transcript to Claude and extract driver quotes.

    Returns None when extraction FAILED (SDK/API/parse error) so the caller can
    leave the session out of the output and retry next run. An empty list means
    the call succeeded and found nothing usable.
    """
    if anthropic is None:
        print("      ⚠️  anthropic not installed. Run: pip install anthropic")
        return None

    api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        print("      ⚠️  ANTHROPIC_API_KEY not set, skipping quote extraction")
        return None

    client = anthropic.Anthropic(api_key=api_key)

    if len(transcript) > MAX_TRANSCRIPT_CHARS:
        print(f"      ⚠️  Transcript truncated {len(transcript)} → {MAX_TRANSCRIPT_CHARS} chars — "
              "quotes from drivers interviewed late in the video may be missed")

    prompt = EXTRACTION_PROMPT.format(
        season=SEASON,
        session_type=session_type,
        race_name=race_name,
        roster=roster_block,
        transcript=transcript[:MAX_TRANSCRIPT_CHARS],
    )

    response_text = ""
    try:
        # anthropic SDK 1.x removed `temperature=` from messages.create() (CI
        # installs the latest SDK — the keyword raised TypeError and silently
        # produced 0-quote rounds). Sonnet 4.6 still honours it on the wire, so
        # it goes through extra_body: extraction wants determinism.
        message = client.messages.create(
            model="claude-sonnet-4-6",
            max_tokens=16000,
            output_config={"format": {"type": "json_schema", "schema": QUOTES_SCHEMA}},
            messages=[{"role": "user", "content": prompt}],
            extra_body={"temperature": 0},
        )
        # A response cut off at max_tokens is incomplete JSON, and a refusal has no
        # quotes at all — report both explicitly instead of as a parse error.
        if message.stop_reason == "max_tokens":
            print("      ⚠️  Response hit max_tokens — output truncated, session left out")
            return None
        if message.stop_reason == "refusal":
            print("      ⚠️  Claude declined this transcript (stop_reason=refusal)")
            return None
        text_blocks = [b.text for b in message.content if getattr(b, "type", "") == "text"]
        if not text_blocks:
            print(f"      ⚠️  No text in response (stop_reason={message.stop_reason})")
            return None
        response_text = text_blocks[0].strip()
        print(f"      📨 Claude response length: {len(response_text)} chars")

        # Strip markdown code fences if Claude wrapped the JSON in them
        if response_text.startswith("```"):
            response_text = re.sub(r"^```(?:json)?\s*\n?", "", response_text)
            response_text = re.sub(r"\n?\s*```\s*$", "", response_text)

        data = json.loads(response_text)
        quotes = data.get("quotes", [])
        return filter_quotes(quotes, roster_map)
    except json.JSONDecodeError as e:
        print(f"      ⚠️  Failed to parse Claude response as JSON: {e}")
        print(f"      ⚠️  Raw response: {response_text[:500]}")
        return None
    except Exception as e:
        print(f"      ⚠️  Claude API error: {type(e).__name__}: {e}")
        return None


def process_video(video_id: str, race_name: str, session_type: str,
                  roster_block: str = "", roster_map: dict[str, str] | None = None,
                  fetch_only: bool = False) -> dict:
    """Process a single video: get transcript (from cache or YouTube), optionally extract quotes."""
    print(f"    📹 {session_type}: {video_id}")

    # Try cache first, then YouTube
    transcript = get_transcript(video_id)
    if not transcript:
        print("      ⬇️  Not cached, fetching from YouTube...")
        transcript = fetch_transcript_from_youtube(video_id)
    if not transcript:
        # No transcript is not the same as "no quotes": the caller must leave the
        # session out, or an empty round ships and hides the Overview reactions.
        return {"videoId": video_id, "quotes": [], "missing": True}

    if fetch_only:
        return {"videoId": video_id, "quotes": []}

    print("      🤖 Extracting quotes via Claude...")
    time.sleep(1)

    quotes = extract_quotes(transcript, race_name, session_type, roster_block, roster_map or {})
    if quotes is None:
        print("      ❌ Extraction failed — session left out so the next run retries it")
        return {"videoId": video_id, "quotes": [], "failed": True}
    print(f"      ✅ Extracted {len(quotes)} quotes")
    # extractedAt marks the session done even when Claude found nothing usable,
    # so an empty-but-successful session isn't re-sent (and re-billed) every run
    return {"videoId": video_id, "quotes": quotes,
            "extractedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}


def session_done(session: dict | None) -> bool:
    """A session counts as extracted if it has quotes or an extractedAt stamp."""
    return bool(session and (session.get("quotes") or session.get("extractedAt")))


def verify_video(video_id: str, race_name: str, session_type: str) -> bool:
    """Check through YouTube oEmbed that an ID is an official F1 reaction video for
    this race and session, before caching its transcript under that round.

    Returns False only on a definite mismatch (wrong channel, wrong race or
    session, removed video); network trouble lets the fetch go ahead.
    """
    try:
        r = requests.get("https://www.youtube.com/oembed",
                         params={"url": f"https://www.youtube.com/watch?v={video_id}", "format": "json"},
                         timeout=10)
    except Exception as e:
        print(f"      ⚠️  oEmbed check skipped ({type(e).__name__})")
        return True
    if r.status_code in (400, 401, 403, 404):
        print(f"      ❌ {video_id} is private, removed or not a video (oEmbed HTTP {r.status_code})")
        return False
    if not r.ok:
        print(f"      ⚠️  oEmbed check skipped (HTTP {r.status_code})")
        return True
    info = r.json()
    author = (info.get("author_name") or "").strip()
    title = (info.get("title") or "").strip()
    if author.upper() != "FORMULA 1":
        print(f"      ❌ {video_id} belongs to '{author}', not the FORMULA 1 channel")
        return False
    for kind, pattern in SESSION_PATTERNS:
        m = pattern.match(title)
        if not m:
            continue
        if kind != session_type or norm_race(canonical_race(m.group(2))) != norm_race(race_name):
            print(f"      ❌ {video_id} is '{title}' — not {session_type} at the {race_name}")
            return False
        return True
    print(f"      ⚠️  '{title}' doesn't look like a Drivers React video — fetching anyway")
    return True


def load_existing_quotes() -> dict:
    """Load existing driver-quotes.json if it exists."""
    if OUTPUT_PATH.exists():
        try:
            with open(OUTPUT_PATH, encoding="utf-8") as f:
                existing = json.load(f)
            # Last season's file must not seed this one: rounds share numbers, so
            # round 1 would look done (scripts/archive-season.mjs keeps the old one)
            if existing.get("season") == SEASON:
                return existing
        except (json.JSONDecodeError, KeyError):
            pass
    return {"season": SEASON, "fetchedAt": None, "rounds": []}


def main():
    parser = argparse.ArgumentParser(description="Fetch F1 driver quotes from YouTube")
    parser.add_argument("--video-id", help="Process a single YouTube video ID")
    parser.add_argument("--race", help="Process a specific race by name")
    parser.add_argument("--fetch-transcripts", action="store_true",
                        help="Only fetch and cache transcripts from YouTube (run locally, then commit)")
    parser.add_argument("--force", action="store_true",
                        help="Re-extract quotes for all rounds, ignoring existing driver-quotes.json")
    args = parser.parse_args()

    print(f"\n💬 F1 Driver Quotes — {SEASON} season\n")

    if args.fetch_transcripts:
        print("📥 Mode: Fetch & cache transcripts from YouTube\n")
    else:
        print("📤 Mode: Extract quotes from cached transcripts via Claude\n")

    # Load video IDs
    if not VIDEO_IDS_PATH.exists():
        print(f"❌ {VIDEO_IDS_PATH} not found")
        sys.exit(1)

    with open(VIDEO_IDS_PATH, encoding="utf-8") as f:
        video_ids = json.load(f)

    season_videos = video_ids.get(str(SEASON), {})

    # Load roster once for the whole run (skip in fetch-only mode — no Claude call)
    roster_block, roster_map = ("", {})
    if not args.fetch_transcripts:
        roster_block, roster_map = load_roster()
        if roster_map:
            print(f"📋 Loaded {SEASON} roster: {len(roster_map)} drivers\n")

    # Auto-discover new videos from RSS; locally, also search for any finished
    # round's sessions the feed dropped before they were seen
    if not args.video_id:
        discover_new_videos(season_videos)
        if args.fetch_transcripts:
            backfill_missing_videos(season_videos)

    # Single video mode
    if args.video_id:
        result = process_video(args.video_id, "Unknown Race", "race",
                               roster_block=roster_block, roster_map=roster_map,
                               fetch_only=args.fetch_transcripts)
        if not args.fetch_transcripts:
            print(json.dumps(result, indent=2))
        return

    # Load existing data to preserve already-fetched quotes
    existing = load_existing_quotes()
    existing_rounds = {r["round"]: r for r in existing.get("rounds", [])}

    rounds_data = []
    cached_count = 0
    missing_count = 0
    failed_sessions = 0
    missing_sessions = 0

    for round_num, videos in sorted(season_videos.items(), key=lambda x: int(x[0])):
        round_int = int(round_num)
        race_name = videos.get("raceName", f"Round {round_num}")

        if args.race and args.race.lower() not in race_name.lower():
            if round_int in existing_rounds:
                rounds_data.append(existing_rounds[round_int])
            continue

        print(f"🏁 Round {round_num}: {race_name}")
        if not args.fetch_transcripts:
            roster_block, roster_map = load_roster(round_int)

        # Sessions that have video IDs configured for this round
        configured_sessions = [s for s in SESSION_TYPES if videos.get(s)]

        # In extract mode, skip rounds where every configured session already has quotes
        if not args.fetch_transcripts and round_int in existing_rounds and not args.race and not args.force:
            existing_round = existing_rounds[round_int]
            existing_sessions = existing_round.get("sessions", {})
            all_done = all(session_done(existing_sessions.get(s)) for s in configured_sessions)
            if configured_sessions and all_done:
                print("  ⏭️  Already have quotes for all configured sessions, skipping (use --race to re-fetch)")
                rounds_data.append(existing_round)
                continue

        sessions = {}
        existing_session_data = existing_rounds.get(round_int, {}).get("sessions", {}) if round_int in existing_rounds else {}

        for session_type in configured_sessions:
            vid = videos.get(session_type)
            if not vid:
                continue

            if args.fetch_transcripts:
                # Only check if we need to fetch
                if transcript_path(vid).exists():
                    print(f"    📂 {session_type}: {vid} (already cached)")
                    cached_count += 1
                elif not verify_video(vid, race_name, session_type):
                    print("      ⏭️  Not caching — fix this ID in video-ids.json")
                    missing_count += 1
                else:
                    result = process_video(vid, race_name, session_type, fetch_only=True)
                    if transcript_path(vid).exists():
                        cached_count += 1
                    else:
                        missing_count += 1
                continue

            # Preserve existing per-session quotes unless --force or --race targets this round
            existing_session = existing_session_data.get(session_type)
            if session_done(existing_session) and not args.force and not args.race:
                print(f"    📂 {session_type}: preserving {len(existing_session.get('quotes', []))} existing quote(s)")
                sessions[session_type] = existing_session
                continue

            # Warn loudly if a transcript will need to be fetched here — CI usually
            # can't reach YouTube. Local runs are fine.
            if not transcript_path(vid).exists():
                in_ci = os.environ.get("GITHUB_ACTIONS") == "true"
                if in_ci:
                    print(f"    ⚠️  {session_type}: {vid} not cached. "
                          f"YouTube likely blocks CI — transcript fetch will fail. "
                          f"Run 'python scripts/fetch-driver-quotes.py --fetch-transcripts' "
                          f"locally and commit scripts/transcripts/.")
            result = process_video(
                vid, race_name, session_type,
                roster_block=roster_block, roster_map=roster_map,
            )
            if result.get("missing"):
                missing_sessions += 1
                print("      ⏳ No transcript yet — session left out until one is cached")
                continue
            if result.get("failed"):
                failed_sessions += 1
            else:
                sessions[session_type] = result
            time.sleep(2)

        # A round with no successfully extracted session is left out entirely —
        # the dashboard shouldn't list a race with "0 quotes"
        if not args.fetch_transcripts and sessions:
            rounds_data.append({
                "round": round_int,
                "raceName": race_name,
                "sessions": sessions,
            })

    if args.fetch_transcripts:
        print(f"\n✅ Transcripts: {cached_count} cached, {missing_count} failed")
        print("   Commit scripts/transcripts/ and push to let CI extract quotes.\n")
        return

    # Apply manual overrides (for misattributions Claude can't resolve from captions alone)
    overrides = load_overrides()
    if overrides:
        applied = apply_overrides(rounds_data, overrides)
        if applied:
            print(f"\n✍️  Applied {applied} manual override(s) from quote-overrides.json")

    # Write output
    output = {
        "season": SEASON,
        "fetchedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "rounds": sorted(rounds_data, key=lambda r: r["round"]),
    }

    with open(OUTPUT_PATH, "w", encoding="utf-8") as f:
        json.dump(output, f, indent=2)

    total_quotes = sum(
        len(s.get("quotes", []))
        for r in output["rounds"]
        for s in r.get("sessions", {}).values()
    )
    print(f"\n✅ Wrote {len(output['rounds'])} rounds, {total_quotes} total quotes to {OUTPUT_PATH}\n")

    if missing_sessions:
        # Expected in CI until transcripts are fetched locally — not a failure
        print(f"⏳ {missing_sessions} session(s) have no cached transcript yet. Run "
              f"'python scripts/fetch-driver-quotes.py --fetch-transcripts' locally and push.")

    if failed_sessions:
        # Non-zero exit makes the CI step show red (it's continue-on-error, so the
        # deploy still ships with whatever was extracted successfully)
        print(f"❌ {failed_sessions} session(s) failed extraction — will retry next run")
        sys.exit(1)


if __name__ == "__main__":
    main()
