#!/usr/bin/env python3
"""Erzeugt die Stats-Karten (hell und dunkel) für das GitHub-Profil.

Jede Zahl ist ein eigenes Bild, weil Links innerhalb eines eingebundenen SVGs auf
GitHub nicht funktionieren. Die Links stehen im README.

Token kommen nur aus der Umgebung: STATS_TOKEN (optional, zählt private Repos
mit) oder GITHUB_TOKEN. Action-Logs sind öffentlich, deshalb enthalten Ausgaben
nie Token, Repo-Namen oder URLs.
"""

import base64
import http.client
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from fnmatch import fnmatchcase
from pathlib import Path

# --- Config ------------------------------------------------------------------

USER = "Jer0m3"
AUTHORS = {"Fingon", "Jerome Haas"}  # exakter Abgleich mit Autorname oder E-Mail
INCLUDE_FORKS = True
ALL_BRANCHES = False  # True zählt Squash-Merges doppelt
EXCLUDE_REPOS = set()  # eigene Repos, deren Commits nicht zählen
# Fremde Repos, in denen ein Bot gemergte PRs unter eigenem Namen übernimmt. Nur hier
# zählen die Commits aus dem PR, sonst zählten gestapelte PRs mit Squash doppelt.
BOT_MERGED_REPOS = {"github/advisory-database"}
EXCLUDE_FILES = {  # Muster für den Dateinamen ohne Pfad, Groß/Klein egal
    # Lockfiles
    "*.lock", "*.lockb", "*-lock.json", "*-lock.yaml", "*.lock.json",
    "npm-shrinkwrap.json", "go.sum", ".terraform.lock.hcl",
    # minifiziert
    "*.min.js", "*.min.mjs", "*.min.css", "*.min.html", "*.min.js.map", "*.min.css.map",
    # SVGs
    "*.svg",
}

# -----------------------------------------------------------------------------

API = "https://api.github.com"
RETRY_WAITS = (5, 20)  # Sekunden vor dem zweiten und dritten Versuch
OUT_DIR = Path(__file__).resolve().parent / "profile"

THEMES = {
    "light": {"text": "#1f2328", "label": "#59636e", "add": "#1a7f37", "del": "#d1242f"},
    "dark": {"text": "#f0f6fc", "label": "#9198a1", "add": "#3fb950", "del": "#f85149"},
}


class StatsError(Exception):
    """Fehler, dessen Text gefahrlos im öffentlichen Log stehen darf."""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """urllib würde den Authorization-Header sonst an das Umleitungsziel mitschicken."""

    def redirect_request(self, *args, **kwargs):
        return None


OPENER = urllib.request.build_opener(NoRedirect)


def api(path, token, **params):
    req = urllib.request.Request(
        f"{API}{path}?{urllib.parse.urlencode(params)}",
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "User-Agent": "profile-stats",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    for wait in (*RETRY_WAITS, None):
        try:
            with OPENER.open(req, timeout=30) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as err:
            if wait is None or (err.code < 500 and err.code != 429):
                raise StatsError(f"GitHub-API antwortet mit HTTP {err.code}") from None
        except (OSError, ValueError, http.client.HTTPException):
            if wait is None:
                raise StatsError("GitHub-API nicht erreichbar oder Antwort unlesbar") from None
        time.sleep(wait)


def pages(path, token, **params):
    """Alle Einträge einer seitenweisen API-Liste."""
    page = 1
    while True:
        batch = api(path, token, per_page=100, page=page, **params)
        yield from batch
        if len(batch) < 100:
            return
        page += 1


def list_repos(token, private):
    """Eigene Repos ohne Duplikate; private nur mit STATS_TOKEN."""
    sources = [(f"/users/{USER}/repos", {"type": "owner"})]
    if private:
        sources.append(("/user/repos", {"affiliation": "owner"}))
    repos = {}
    for path, params in sources:
        repos.update((repo["id"], repo) for repo in pages(path, token, **params))
    selected = [
        repo["full_name"]
        for repo in repos.values()
        if repo["owner"]["login"].lower() == USER.lower()
        and repo["name"] not in EXCLUDE_REPOS
        and (INCLUDE_FORKS or not repo["fork"])
    ]
    if not selected:
        raise StatsError("Keine Repos gefunden")
    return selected


def search(token, query, **params):
    for wait in (*RETRY_WAITS, None):
        result = api("/search/issues", token, q=query, **params)
        if not result["incomplete_results"]:
            return result
        if wait is not None:
            time.sleep(wait)
    raise StatsError("Suchergebnis ist unvollständig")


def search_count(token, query):
    return search(token, query, per_page=1)["total_count"]


def git_env(token):
    """Umgebung ohne Nutzer-Config; das Token steht nur hier, nicht in Argumenten."""
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("GIT_") and key not in ("STATS_TOKEN", "GITHUB_TOKEN", "GH_TOKEN")
    }
    basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    env.update(
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_NOSYSTEM="1",
        GIT_TERMINAL_PROMPT="0",
        GIT_CONFIG_COUNT="2",
        GIT_CONFIG_KEY_0="http.https://github.com/.extraHeader",
        GIT_CONFIG_VALUE_0=f"Authorization: Basic {basic}",
        GIT_CONFIG_KEY_1="http.followRedirects",
        GIT_CONFIG_VALUE_1="false",
    )
    return env


def git(args, env):
    # stderr enthält Repo-Namen und wird deshalb nie ausgegeben.
    try:
        proc = subprocess.run(["git", *args], env=env, capture_output=True, timeout=900)
    except (OSError, subprocess.TimeoutExpired):
        raise StatsError(f"git {args[0]} nicht ausführbar oder Zeitlimit erreicht") from None
    if proc.returncode != 0:
        raise StatsError(f"git {args[0]} endet mit Code {proc.returncode}")
    return proc.stdout.decode("utf-8", "replace")


def excluded(path):
    name = path.rsplit("/", 1)[-1].lower()
    return any(fnmatchcase(name, pattern) for pattern in EXCLUDE_FILES)


def parse_log(log):
    """Eigene Commits aus `git log --numstat -z` als {sha: (hinzugefügt, entfernt)}.

    Getrennt wird nur an NUL, denn das kann weder in Namen noch in Pfaden stehen.
    Andere Trennzeichen könnten fremde Commits in Forks fälschen. Auf den Kopf
    'sha\\0name\\0email\\0' folgen Zeilen 'add\\tdel\\tpfad\\0', bei Umbenennungen
    'add\\tdel\\t\\0alt\\0neu\\0'."""
    commits = {}
    sha = None
    fields = iter(log.split("\0"))
    try:
        for field in fields:
            field = field.lstrip("\n")
            if not field:
                continue
            if "\t" not in field:
                name, email = next(fields), next(fields)
                sha = field if name in AUTHORS or email in AUTHORS else None
                if sha:
                    commits[sha] = (0, 0)
                continue
            plus, minus, path = field.split("\t", 2)
            if not path:
                next(fields)
                path = next(fields)
            if sha is None or plus == "-" or excluded(path):  # "-" steht für Binärdateien
                continue
            added, removed = commits[sha]
            commits[sha] = (added + int(plus), removed + int(minus))
    except (ValueError, StopIteration):
        raise StatsError("Ausgabe von git log nicht lesbar") from None
    return commits


def repo_commits(full_name, target, env):
    """Eigene Commits eines Repos als {sha: (hinzugefügt, entfernt)}."""
    clone = ["clone", "--bare", "--quiet", "--no-tags"]
    if not ALL_BRANCHES:
        clone.append("--single-branch")
    for wait in (*RETRY_WAITS, None):
        try:
            git([*clone, f"https://github.com/{full_name}.git", target], env)
            break
        except StatsError:
            if wait is None:
                raise
            shutil.rmtree(target, ignore_errors=True)
            time.sleep(wait)

    repo = f"--git-dir={target}"
    if not git([repo, "for-each-ref", "--count=1", "refs/heads"], env).strip():
        return {}  # leeres Repo
    log = git(
        [repo, "log", "--branches" if ALL_BRANCHES else "HEAD",
         "--numstat", "-z", "--format=%H%x00%an%x00%ae%x00"],
        env,
    )
    return parse_log(log)


def commit_lines(repo_path, sha, token):
    """(hinzugefügt, entfernt) eines Commits; Merges zählen wie bei git log 0."""
    added = removed = 0
    page = 1
    while True:
        commit = api(f"{repo_path}/commits/{sha}", token, per_page=100, page=page)
        if len(commit["parents"]) > 1:
            return 0, 0
        files = commit.get("files", [])
        for file in files:
            if not excluded(file["filename"]):
                added += file["additions"]
                removed += file["deletions"]
        if len(files) < 100:
            return added, removed
        page += 1


def external_commits(token, known):
    """Eigene Commits aus gemergten PRs in fremden öffentlichen Repos.

    Läuft über die API, weil fremde Repos mehrere GB groß sein können. Commits aus
    `known` (z. B. aus einem synchronisierten Fork) werden nicht noch einmal geholt."""
    query = f"author:{USER} type:pr is:merged is:public -user:{USER}"
    pulls = {}
    page = 1
    while True:
        # Die Suche liefert höchstens 1000 Treffer.
        items = search(token, query, per_page=100, page=page)["items"]
        for item in items:
            path = urllib.parse.urlsplit(item["repository_url"]).path
            pulls.setdefault(path, []).append(item["number"])
        if len(items) < 100 or page == 10:
            break
        page += 1

    commits = {}
    for path, numbers in pulls.items():
        shas = {commit["sha"] for commit in pages(f"{path}/commits", token, author=USER)}
        if path.removeprefix("/repos/") in BOT_MERGED_REPOS:
            for pull_number in numbers:
                for commit in pages(f"{path}/pulls/{pull_number}/commits", token):
                    author = commit["commit"]["author"]
                    if author["name"] in AUTHORS or author["email"] in AUTHORS:
                        shas.add(commit["sha"])
        commits.update((sha, commit_lines(path, sha, token)) for sha in shas - known)
    return commits


def collect(token, private):
    # Ohne STATS_TOKEN nur Öffentliches zählen, auch wenn das Token mehr sehen darf.
    scope = "" if private else " is:public"
    stats = {
        "prs": search_count(token, f"author:{USER} type:pr{scope}"),
        "merged": search_count(token, f"author:{USER} type:pr is:merged{scope}"),
        "issues": search_count(token, f"author:{USER} type:issue{scope}"),
    }
    commits = {}
    env = git_env(token)
    with tempfile.TemporaryDirectory(prefix="stats-") as tmp:
        for index, full_name in enumerate(list_repos(token, private)):
            commits.update(repo_commits(full_name, os.path.join(tmp, str(index)), env))
    commits.update(external_commits(token, commits.keys()))
    stats["commits"] = len(commits)
    stats["added"] = sum(added for added, _ in commits.values())
    stats["removed"] = sum(removed for _, removed in commits.values())
    return stats


def number(value):
    return f"{value:,}"


def cells(stats):
    return [
        (number(stats["commits"]), "Commits", "text"),
        ("+" + number(stats["added"]), "Lines added", "add"),
        ("−" + number(stats["removed"]), "Lines removed", "del"),
        (number(stats["prs"]), "Pull requests", "text"),
        (number(stats["merged"]), "PRs merged", "text"),
        (number(stats["issues"]), "Issues opened", "text"),
    ]


def card_path(label, theme_name):
    """Zum Beispiel profile/lines-added-light.svg; das README verweist auf diese Namen."""
    return OUT_DIR / f"{label.lower().replace(' ', '-')}-{theme_name}.svg"


def render(value, label, color, theme, width):
    return "\n".join([
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="76" '
        f'viewBox="0 0 {width} 76" role="img" aria-label="{value} {label}">',
        "<style>",
        "text { font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', 'Noto Sans', "
        "Helvetica, Arial, sans-serif; }",
        ".n { font-size: 28px; font-weight: 600; }",
        f".l {{ font-size: 13px; fill: {theme['label']}; }}",
        "</style>",
        f'<text class="n" x="4" y="34" fill="{theme[color]}">{value}</text>',
        f'<text class="l" x="4" y="55">{label}</text>',
        "</svg>",
    ]) + "\n"


def previous_values(stats):
    """Zahlen der letzten Karten als {Label: Wert}; unlesbare Karten fehlen."""
    old = {}
    for _, label, _ in cells(stats):
        try:
            svg = card_path(label, "light").read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        value = re.search(rf'aria-label="\D?(\d[\d,]*) {re.escape(label)}"', svg)
        if value:
            old[label] = int(value[1].replace(",", ""))
    return old


def changed_values(old, stats):
    """Geänderte Zahlen als [(Label, alt, neu)]; unbekannte Labels zählen nicht."""
    values = [(label, int(re.sub(r"\D", "", value))) for value, label, _ in cells(stats)]
    return [(label, old[label], new) for label, new in values if new != old.get(label, new)]


def check_plausible(changes):
    """Ein Einbruch spricht eher für ein kaputtes Token als für echte Zahlen."""
    for label, before, after in changes:
        if before - after >= 10 and after < before / 2:
            raise StatsError(
                f"{label} fällt von {number(before)} auf {number(after)}. "
                "STATS_TOKEN prüfen; falls es stimmt, Workflow manuell mit 'force' starten"
            )


def describe_changes(changes):
    """Zum Beispiel 'Commits +1 (21) · Pull requests +4 (10)', leer ohne Änderung."""
    return " · ".join(
        f"{label} {after - before:+,} ({number(after)})".replace("-", "−")
        for label, before, after in changes
    )


def write_output(changes):
    """Reicht die Änderungen an die nächsten Schritte des Workflows weiter."""
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as output:
            output.write(f"changes={changes}\n")


def write_cards(stats):
    """Erst alle Dateien vollständig schreiben, dann alle ersetzen."""
    OUT_DIR.mkdir(exist_ok=True)
    items = cells(stats)
    # Alle Karten wachsen gemeinsam mit, damit die Spalten bündig bleiben.
    width = max(180, 19 * max(len(value) for value, _, _ in items))
    pending = []
    try:
        for name, theme in THEMES.items():
            for value, label, color in items:
                target = card_path(label, name)
                temp = target.with_suffix(".tmp")
                pending.append((temp, target))
                temp.write_text(render(value, label, color, theme, width), encoding="utf-8")
        for temp, target in pending:
            temp.replace(target)
    finally:
        for temp, _ in pending:
            temp.unlink(missing_ok=True)


def main():
    stats_token = os.environ.get("STATS_TOKEN", "").strip()
    token = stats_token or os.environ.get("GITHUB_TOKEN", "").strip()
    try:
        if not token:
            raise StatsError("Weder STATS_TOKEN noch GITHUB_TOKEN gesetzt")
        stats = collect(token, private=bool(stats_token))
        changed = changed_values(previous_values(stats), stats)
        if os.environ.get("FORCE") != "true":
            check_plausible(changed)
        changes = describe_changes(changed)
        write_cards(stats)
        write_output(changes)
    except StatsError as err:
        print(f"Fehler: {err}. SVGs bleiben unverändert.", file=sys.stderr)
        return 1
    except Exception as err:  # Traceback könnte Repo-Namen enthalten
        print(f"Unerwarteter Fehler: {type(err).__name__}", file=sys.stderr)
        return 1
    print(" | ".join(f"{label}: {value}" for value, label, _ in cells(stats)))
    print(f"Änderungen: {changes or 'keine'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
