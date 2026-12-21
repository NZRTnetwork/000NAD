#!/usr/bin/env python3
"""
NZRT Activity aggregator.

Pulls recent activity from seven sources, normalises to one schema, writes
activity.json next to index.html. Runs locally on the Windows box (Task
Scheduler) so it needs no server-side secrets:

  wordpress  -> public WP REST  (/wp-json/wp/v2/posts + /pages, main + BUS sites)
  flarum     -> public JSON:API (/public/api/discussions)
  dolibarr   -> keyed agenda RSS (exportkey, NOT the DOLAPIKEY)
  github     -> gh CLI (authenticated, sees private repos)
  obsidian   -> local vault .md file mtimes
  claude     -> local Claude Code session transcripts
  nextcloud  -> Activity OCS API (xc Basic Auth)

Every source is wrapped in try/except: one failing feed never blanks the board.

Common event schema:
  { source, type, title, url, author, category, ts(ISO-8601 UTC) }
"""

import io
import sys
import re
import html
import json
import subprocess
from pathlib import Path
from datetime import datetime, timezone, timedelta
from email.utils import parsedate_to_datetime
import xml.etree.ElementTree as ET

import requests
from dotenv import dotenv_values

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

# ---------------------------------------------------------------- config
HERE      = Path(__file__).resolve().parent
OUT       = HERE / "activity.json"
OBS_STATE = HERE / "obsidian_seen.json"   # note paths seen last run — for new-vs-updated diff
LOCAL     = dotenv_values(HERE / ".env")                      # see .env.example
CFG       = {**(dotenv_values(LOCAL["SHARED_ENV"]) if LOCAL.get("SHARED_ENV") else {}), **LOCAL}
CREDS     = Path(CFG.get("CREDS") or "creds.html")           # HTML creds page
VAULT     = Path(CFG.get("VAULT") or "vault")

# WOR multisite — main site + BUS sites; posts and pages from each
WP_SITES   = {
    "https://nzrtnetwork.com":     "Website",
    "https://pei.nzrtnetwork.com": "Website · PEI",
    "https://aca.nzrtnetwork.com": "Website · ACA",
    "https://ics.nzrtnetwork.com": "Website · ICS",
    "https://ite.nzrtnetwork.com": "Website · ITE",
    "https://ncs.nzrtnetwork.com": "Website · NCS",
}
WP_TYPES   = {"posts": "post", "pages": "page"}
FLARUM_URL = "https://forum.nzrtnetwork.com/public/api/discussions?sort=-createdAt&page%5Blimit%5D=10"
FLARUM_WEB = "https://forum.nzrtnetwork.com/public/d/"

# Dolibarr REST (DOLAPIKEY) — used only to backfill ticket-close events the agenda
# feed misses. Closing a ticket via REST PUT status=8 fires TICKET_MODIFY, not
# TICKET_CLOSE, so the agenda RSS often lacks an AC_TICKET_CLOSE row. We query
# recently-closed tickets directly and synthesise the missing "closed" events.
DOL_REST    = "https://erp.nzrtnetwork.com/dolibarr/api/index.php"
DOL_TICKET  = "https://erp.nzrtnetwork.com/dolibarr/ticket/card.php?id="
CLOSE_DAYS  = 30     # backfill closes whose date_close is within the last N days
CLOSE_SCAN  = 40     # tickets to scan (newest by rowid) for recent closures
CREATE_DAYS = 30     # backfill creates whose date_creation is within the last N days
CREATE_SCAN = 40     # tickets to scan (newest by rowid) for recent creations

PER_SOURCE   = 10     # cap items pulled per source
TOTAL_CAP    = 80    # cap the merged feed
GH_REPOS     = 5      # scan the N most-recently-pushed repos
GH_COMMITS   = 4      # commits per repo
VAULT_DAYS   = 14     # only surface notes touched in the last N days
CLAUDE_DAYS  = 14     # only surface Claude Code sessions active in the last N days
CLAUDE_DIR   = Path.home() / ".claude" / "projects"
TIMEOUT      = 15

# --- deploy: push activity.json to status.nzrtnetwork.com (Hoopla) after each run
SSH_HOST    = CFG.get("CPANEL_SSH_HOST")
SSH_PORT    = int(CFG.get("CPANEL_SSH_PORT") or 22)
SSH_USER    = CFG.get("CPANEL_SSH_USER")
SSH_KEY     = CFG.get("CPANEL_SSH_KEY")
SSH_PASS    = CFG.get("CPANEL_SSH_PASSPHRASE")
REMOTE_JSON = CFG.get("REMOTE_JSON")
DEPLOY      = bool(REMOTE_JSON)

UA = {"User-Agent": "nzrt-activity-aggregator/1.0"}

# Titles with these words never go on the public status page. No filter = no run.
if not CFG.get("PRIVATE_WORDS"):
    sys.exit("ERROR: PRIVATE_WORDS not set in .env")
PRIVATE = re.compile(rf"\b({CFG['PRIVATE_WORDS']})\b", re.I)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def log(src, n, err=None):
    print(f"  {src:<10} {'ERROR: ' + err if err else str(n) + ' items'}")


# ---------------------------------------------------------------- creds page
# The credentials store is an HTML page, not a markdown table. Values live in
# <section id="dol|ncl"> blocks; secrets in <code>/<span class="secret"> tags.
def _creds_text():
    """Full creds page with HTML entities decoded (so &amp; -> & inside URLs)."""
    return html.unescape(CREDS.read_text(encoding="utf-8", errors="replace"))


def _creds_section(sid):
    m = re.search(rf'<section id="{sid}".*?</section>', _creds_text(), re.S)
    if not m:
        raise RuntimeError(f"creds section id={sid!r} not found in {CREDS.name}")
    return m.group(0)


def _dt_value(section, label):
    """Text of the <dd> following <dt>label</dt>, inner tags stripped."""
    m = re.search(rf"<dt>{label}</dt>\s*<dd>(.*?)</dd>", section, re.S)
    return re.sub(r"<[^>]+>", "", m.group(1)).strip() if m else None


# ---------------------------------------------------------------- sources
def from_wordpress():
    out, errs = [], []
    for site, label in WP_SITES.items():
        for path, kind in WP_TYPES.items():
            try:
                r = requests.get(f"{site}/wp-json/wp/v2/{path}",
                                 params={"per_page": PER_SOURCE, "orderby": "date",
                                         "order": "desc", "_embed": "author"},
                                 headers=UA, timeout=TIMEOUT)
                r.raise_for_status()
            except requests.RequestException as e:
                errs.append(f"{site}/{path}: {e}")
                continue
            for p in r.json():
                emb = p.get("_embedded", {}).get("author", [{}])
                author = emb[0].get("name") if emb else None
                out.append({
                    "source": "wordpress", "type": kind,
                    "title": re.sub("<[^>]+>", "", p["title"]["rendered"]).strip(),
                    "url": p.get("link", ""), "author": author,
                    "category": label, "ts": iso(datetime.fromisoformat(p["date_gmt"] + "+00:00")),
                })
    if errs and not out:
        raise RuntimeError("; ".join(errs))
    for e in errs:
        print(f"  wordpress  WARN {e}")
    out.sort(key=lambda e: e["ts"], reverse=True)
    return out[:PER_SOURCE]


def from_flarum():
    r = requests.get(FLARUM_URL, headers=UA, timeout=TIMEOUT)
    r.raise_for_status()
    out = []
    for d in r.json().get("data", []):
        a = d.get("attributes", {})
        out.append({
            "source": "flarum", "type": "discussion",
            "title": a.get("title", "(untitled)"),
            "url": FLARUM_WEB + str(d.get("id", "")),
            "author": None, "category": "Forum",
            "ts": iso(parsedate_to_datetime(a["createdAt"]) if "," in a.get("createdAt", "")
                      else datetime.fromisoformat(a["createdAt"].replace("Z", "+00:00"))),
        })
    return out


def dolibarr_feed_url():
    url = _dt_value(_creds_section("dol"), "Feed URL")
    if not url:
        raise RuntimeError("agenda feed URL not found in the creds page")
    return url


def dolibarr_api_key():
    """First agent DOLAPIKEY (40-hex) from the DOL creds section — read-only ticket access."""
    m = re.search(r"[0-9a-f]{40}", _creds_section("dol"))
    if not m:
        raise RuntimeError("no Dolibarr DOLAPIKEY found in the creds page")
    return m.group(0)


def dolibarr_closures(have_refs):
    """Synthesise 'closed' events for recently-closed tickets the agenda feed missed.

    have_refs = set of ticket refs that already have an AC_TICKET_CLOSE agenda row,
    so we never duplicate a close the feed already carries.
    """
    hdr = {"DOLAPIKEY": dolibarr_api_key(), **UA}
    r = requests.get(f"{DOL_REST}/tickets?sortfield=t.rowid&sortorder=DESC&limit={CLOSE_SCAN}",
                     headers=hdr, timeout=TIMEOUT)
    r.raise_for_status()
    cutoff = (datetime.now(timezone.utc) - timedelta(days=CLOSE_DAYS)).timestamp()
    out = []
    for t in r.json():
        ref = t.get("ref") or ""
        if str(t.get("status")) != "8" or ref in have_refs:
            continue
        dc = t.get("date_close")
        try:
            dc = int(dc)
        except (TypeError, ValueError):
            continue
        if dc < cutoff:
            continue
        out.append({
            "source": "dolibarr", "type": "event",
            "title": f"Ticket {ref} closed",
            "url": DOL_TICKET + str(t.get("id", "")),
            "author": None, "category": "ERP",
            "ts": iso(datetime.fromtimestamp(dc, timezone.utc)),
        })
    return out


def dolibarr_creations(have_refs):
    """Synthesise 'created' events for recently-created tickets the agenda feed missed.

    The agenda RSS is an oldest-first window (~1000 items) that lags weeks behind, so
    recent ticket creations fall off the end and never reach the board — the mirror of
    the close case. We query the newest tickets by rowid via REST and synthesise the
    missing 'created' events, skipping any ref the agenda feed already carries.
    """
    hdr = {"DOLAPIKEY": dolibarr_api_key(), **UA}
    r = requests.get(f"{DOL_REST}/tickets?sortfield=t.rowid&sortorder=DESC&limit={CREATE_SCAN}",
                     headers=hdr, timeout=TIMEOUT)
    r.raise_for_status()
    cutoff = (datetime.now(timezone.utc) - timedelta(days=CREATE_DAYS)).timestamp()
    out = []
    for t in r.json():
        ref = t.get("ref") or ""
        if not ref or ref in have_refs:
            continue
        dc = t.get("date_creation")
        try:
            dc = int(dc)
        except (TypeError, ValueError):
            continue
        if dc < cutoff:
            continue
        out.append({
            "source": "dolibarr", "type": "event",
            "title": f"Ticket {ref} created",
            "url": DOL_TICKET + str(t.get("id", "")),
            "author": None, "category": "ERP",
            "ts": iso(datetime.fromtimestamp(dc, timezone.utc)),
        })
    return out


def from_dolibarr():
    r = requests.get(dolibarr_feed_url(), headers=UA, timeout=TIMEOUT)
    r.raise_for_status()
    root = ET.fromstring(r.content)
    out = []
    for it in root.findall(".//item"):        # feed is oldest-first; parse all, sort later
        def txt(tag):
            el = it.find(tag)
            return el.text.strip() if el is not None and el.text else ""
        pub = txt("pubDate")
        if not pub:
            continue
        out.append({
            "source": "dolibarr", "type": "event",
            "title": txt("title"), "url": txt("link"),
            "author": None, "category": "ERP",
            "ts": iso(parsedate_to_datetime(pub)),
        })

    # Backfill create/close events the agenda RSS window lacks: it is oldest-first and
    # capped (~1000 items), so recent tickets fall off the end (REST failure must not
    # blank the feed). Closes come from date_close, creates from date_creation.
    try:
        have = {m.group(1) for m in
                (re.match(r"Ticket (\S+) closed", e["title"]) for e in out) if m}
        out.extend(dolibarr_closures(have))
    except Exception as e:
        print(f"  {'dolibarr':<10} close-backfill skipped: {e}")
    try:
        have = {m.group(1) for m in
                (re.match(r"Ticket (\S+) created", e["title"]) for e in out) if m}
        out.extend(dolibarr_creations(have))
    except Exception as e:
        print(f"  {'dolibarr':<10} create-backfill skipped: {e}")

    out.sort(key=lambda e: e["ts"], reverse=True)   # newest first
    return out[:PER_SOURCE]


def gh(*args):
    p = subprocess.run(["gh", *args], capture_output=True, text=True, encoding="utf-8")
    if p.returncode != 0:
        raise RuntimeError(p.stderr.strip() or "gh failed")
    return p.stdout


def from_github():
    repos = json.loads(gh("repo", "list", "nzrtnetwork", "--limit", "30",
                          "--json", "name,pushedAt"))
    repos.sort(key=lambda r: r["pushedAt"], reverse=True)
    out = []
    for repo in repos[:GH_REPOS]:
        name = repo["name"]
        try:
            commits = json.loads(gh("api", f"repos/nzrtnetwork/{name}/commits?per_page={GH_COMMITS}"))
        except RuntimeError:
            continue
        for c in commits:
            out.append({
                "source": "github", "type": "commit",
                "title": f"{name}: " + c["commit"]["message"].split("\n")[0],
                "url": c.get("html_url", ""),
                "author": c["commit"]["author"].get("name"),
                "category": name,
                "ts": iso(datetime.fromisoformat(c["commit"]["author"]["date"].replace("Z", "+00:00"))),
            })
    return out


def from_obsidian():
    if not VAULT.exists():
        raise RuntimeError(f"vault not found: {VAULT}")
    cutoff = datetime.now(timezone.utc) - timedelta(days=VAULT_DAYS)
    all_paths = {}          # every note path in the vault -> mtime epoch (this run's snapshot)
    notes = []              # recently-touched notes: (mtime, file, relpath)
    for f in VAULT.rglob("*.md"):
        if any(part.startswith(".") for part in f.parts):   # skip .obsidian/, .trash/
            continue
        try:                                                 # skip Nextcloud online-only placeholders
            st = f.stat()
        except OSError:
            continue
        mtime = datetime.fromtimestamp(st.st_mtime, timezone.utc)
        rel = str(f.relative_to(VAULT)).replace("\\", "/")
        all_paths[rel] = st.st_mtime
        if mtime >= cutoff:
            notes.append((mtime, f, rel))

    # Diff against last run's snapshot: a path we've never seen before is new.
    try:
        prev = json.loads(OBS_STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        prev = None                                         # cold start — don't mislabel as new

    notes.sort(reverse=True)
    out = []
    for mtime, f, rel in notes[:PER_SOURCE]:
        verb = "New note" if (prev is not None and rel not in prev) else "Updated"
        out.append({
            "source": "obsidian", "type": "note",
            "title": f"{verb}: {f.stem}",
            "url": "",
            "author": None,
            "category": str(f.relative_to(VAULT).parent).replace("\\", "/"),
            "ts": iso(mtime),
        })

    try:                                                    # persist snapshot for next run's diff
        OBS_STATE.write_text(json.dumps(all_paths), encoding="utf-8")
    except OSError:
        pass
    return out


def _human_text(c):
    """Human-typed text of a user message, or None.

    content is a string, or a list of blocks — no-folder desktop sessions send the
    opener as [<system-reminder> text, "dol-scr" text]. Tool results are skipped.
    """
    parts = [c] if isinstance(c, str) else [
        b.get("text", "") for b in (c or [])
        if isinstance(b, dict) and b.get("type") == "text"]
    for s in (p.strip() for p in parts):
        if not s or s.startswith("<"):            # injected <command>/<system-reminder>
            continue
        if s[:8].lower() == "you are ":           # agent/tool role-prompt, not a human open
            continue
        return s
    return None


def _first_human_prompt(jsonl_path):
    """First genuine human prompt + its timestamp in a Claude Code transcript.

    Returns (prompt, start_ts), or (None, None) when the transcript has no human
    opener (automated agent/tool run) or made no tool call (empty session —
    "say ok" health checks, "Login expired"). Those are excluded from the feed.
    start_ts (session start, not file mtime, which keeps moving) keeps a session
    next to the ticket/events it spawned.
    """
    prompt = start = None
    try:
        with open(jsonl_path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    o = json.loads(line)
                except ValueError:
                    continue
                c = o.get("message", {}).get("content")
                if o.get("type") == "assistant":
                    if isinstance(c, list) and any(
                            isinstance(b, dict) and b.get("type") == "tool_use" for b in c):
                        if prompt:
                            return prompt, start  # opener found and the session did tasks
                    continue
                if o.get("type") != "user" or prompt:
                    continue
                s = _human_text(c)
                if s:
                    prompt, start = s.replace("\n", " ")[:90], o.get("timestamp")
    except OSError:
        pass
    return None, None                             # no human opener or no tasks → skip


def from_claude():
    if not CLAUDE_DIR.exists():
        raise RuntimeError(f"not found: {CLAUDE_DIR}")
    cutoff = datetime.now(timezone.utc) - timedelta(days=CLAUDE_DAYS)
    rows = []
    for proj in CLAUDE_DIR.iterdir():
        if not proj.is_dir():
            continue
        for f in proj.glob("*.jsonl"):
            try:
                mtime = datetime.fromtimestamp(f.stat().st_mtime, timezone.utc)
            except OSError:
                continue
            if mtime < cutoff:                    # recency filter still uses mtime
                continue
            prompt, start_ts = _first_human_prompt(f)
            if prompt is None:                    # automated agent/tool run, not a human session
                continue
            try:                                  # display at session start, not last write
                ts = iso(datetime.fromisoformat(start_ts.replace("Z", "+00:00"))) if start_ts else iso(mtime)
            except (ValueError, AttributeError):
                ts = iso(mtime)
            rows.append({
                "source": "claude", "type": "session",
                "title": prompt,
                "url": "", "author": "cla", "category": None,   # launch dir (always 'Obsidian') — unhelpful
                "ts": ts,
            })
    rows.sort(key=lambda e: e["ts"], reverse=True)
    return rows[:PER_SOURCE]


def nextcloud_creds():
    sec = _creds_section("ncl")
    url, user, pw = _dt_value(sec, "URL"), _dt_value(sec, "Username"), _dt_value(sec, "Password")
    if not (url and user and pw):
        raise RuntimeError("Nextcloud admin creds not found in the creds page")
    return url, user, pw   # url, user, password


def _nc_files(a):
    """File objects referenced by a Nextcloud activity, from subject_rich.

    Returns a list of {name, path, link} dicts, or None if the activity carries
    no file objects (e.g. a share or comment). subject_rich is [template, {refs}].
    """
    rich = a.get("subject_rich")
    if not (isinstance(rich, list) and len(rich) == 2 and isinstance(rich[1], dict)):
        return None
    files = [v for v in rich[1].values()
             if isinstance(v, dict) and v.get("type") == "file"]
    return files or None


def _is_generic(path):
    """True for app/plugin config that rides along on every sync, not real content.

    Anything inside a dot-folder (.obsidian/, .claude/, .trash/ …) — e.g.
    .obsidian/app.json, .obsidian/community-plugins.json.
    """
    return any(seg.startswith(".") for seg in (path or "").split("/"))


def _short(f):
    """Parent-folder/filename for a Nextcloud file object — enough context to tell
    apart same-named notes (e.g. 10 - NCS Website/HOME.md) without the full path."""
    parts = [p for p in (f.get("path") or "").split("/") if p]
    if len(parts) >= 2:
        return "/".join(parts[-2:])
    return f.get("name") or (parts[-1] if parts else "")


def _nc_title(verb, kept):
    """Readable, length-bounded title for a multi-file Nextcloud change.

    Shows parent-folder/filename for context. When every file shares one folder,
    the folder is named once (folder/: a.md, b.md); otherwise each item keeps its
    own parent. The list is capped with '+N more' so it never runs to truncation.
    """
    names = [_short(f) for f in kept]
    parents = {n.rsplit("/", 1)[0] for n in names if "/" in n}
    if len(names) > 1 and len(parents) == 1 and all("/" in n for n in names):
        folder = next(iter(parents))
        bases = [n.rsplit("/", 1)[1] for n in names]
        shown, extra = bases[:4], len(bases) - 4
        body = f"{folder}/: " + ", ".join(shown)
    else:
        shown, extra = names[:2], len(names) - 2
        body = ", ".join(shown)
    if extra > 0:
        body += f" +{extra} more"
    return f"{verb} {body}"


def from_nextcloud():
    url, user, pw = nextcloud_creds()
    # Over-fetch: file-sync activities get their generic-config files stripped
    # below and drop out if nothing real remains, so fetch a wider batch to still
    # surface PER_SOURCE meaningful events.
    ep = f"{url}/ocs/v2.php/apps/activity/api/v2/activity/all?format=json&limit={PER_SOURCE * 4}"
    r = requests.get(ep, auth=(user, pw),
                     headers={"OCS-APIRequest": "true", "Accept": "application/json", **UA},
                     timeout=TIMEOUT)
    r.raise_for_status()
    out = []
    for a in r.json()["ocs"]["data"]:
        is_file = a.get("app") == "files" or str(a.get("type", "")).startswith("file")
        title = (a.get("subject") or a.get("message") or "(activity)")
        link = a.get("link") or ""

        if is_file:
            files = _nc_files(a) or []
            kept = [f for f in files if not _is_generic(f.get("path", ""))]
            if not kept:
                continue                      # only config churn — nothing worth showing
            verb = re.match(r"You \w+", a.get("subject", "") or "")
            title = _nc_title(verb.group(0) if verb else "Changed", kept)
            link = kept[0].get("link") or link   # point at the note, not a config file

        out.append({
            "source": "nextcloud", "type": a.get("type", "activity"),
            "title": title[:140],
            "url": link,
            "author": a.get("user"),
            "category": a.get("app", "files").capitalize(),
            "ts": iso(datetime.fromisoformat(a["datetime"])),
        })
        if len(out) >= PER_SOURCE:
            break
    return out


SOURCES = {
    "wordpress": from_wordpress,
    "flarum":    from_flarum,
    "dolibarr":  from_dolibarr,
    "github":    from_github,
    "obsidian":  from_obsidian,
    "claude":    from_claude,
    "nextcloud": from_nextcloud,
}


def main():
    print("NZRT activity aggregator")
    events = []
    for name, fn in SOURCES.items():
        try:
            got = fn()
            events.extend(got)
            log(name, len(got))
        except Exception as e:
            log(name, 0, str(e))

    events = [e for e in events if not PRIVATE.search(e.get("title") or "")]
    events.sort(key=lambda e: e["ts"], reverse=True)
    events = events[:TOTAL_CAP]
    OUT.write_text(json.dumps(events, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\nWrote {len(events)} events -> {OUT}")

    if DEPLOY:
        try:
            push_activity()
            print(f"Pushed -> {SSH_HOST}:{REMOTE_JSON}")
        except Exception as e:
            print(f"Push FAILED (local file still written): {e}")


def push_activity():
    import paramiko
    t = paramiko.Transport((SSH_HOST, SSH_PORT))
    t.connect(username=SSH_USER, pkey=paramiko.RSAKey.from_private_key_file(SSH_KEY, password=SSH_PASS))
    sf = paramiko.SFTPClient.from_transport(t)
    try:
        sf.put(str(OUT), REMOTE_JSON)
    finally:
        sf.close(); t.close()


if __name__ == "__main__":
    main()
