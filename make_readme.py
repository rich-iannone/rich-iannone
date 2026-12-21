"""
Render the profile terminal: it types a command, shows the output, and moves on to the next.
There are two of them, profile-night.svg for GitHub's dark mode and profile-day.svg for light.

    GITHUB_TOKEN=$(gh auth token) uv run --no-project --with fonttools --with brotli python make_readme.py
    uv run --no-project --with fonttools --with brotli python make_readme.py --cached   # reuse .cache/

Everything is measured at render time: from the GitHub API, followers, stars, releases, last
pushes, and how far along each book is; from the profile page, the contribution calendar as
visitors see it, private contributions included; from pypistats.org and the CRAN
logs, each package's downloads in the last month; and from Open-Meteo, the day's weather and
daylight in Toronto, which take turns with the date in the title bar. The animation is CSS in
the SVG, so it plays inside an <img> on GitHub with no scripts. IBM Plex Mono (SIL OFL, in
fonts/) is embedded as a subset, so the columns line up on every system.

The star replay reads stars.json, each project's stars at the end of each year. Every run writes
the current year's count there, so a finished year keeps its last one. Only admins and
collaborators can list stargazers, so the past years are filled in with a personal token, once
and again whenever a project is added:

    GITHUB_TOKEN=$(gh auth token) uv run --no-project --with fonttools --with brotli python make_readme.py --seed-stars

The favorite book, album, film, restaurant, and project come from favorites.csv (month, kind,
title, by). Each one shown is the latest pick at or before the current month, so a new row takes
over on its month.
Every run also writes .cache/preview.html, which shows both versions the way GitHub will.
"""

import base64
import csv
import datetime as dt
import io
import json
import os
import re
import sys
import time
import urllib.request
from pathlib import Path
from xml.sax.saxutils import escape

from fontTools import subset
from fontTools.ttLib import TTFont

HERE = Path(__file__).parent
CACHE = HERE / ".cache" / "data.json"
STARS = HERE / "stars.json"
USER = "rich-iannone"
CITY, LAT, LON, TZ = "Toronto", 43.65, -79.38, "America/Toronto"
TIMEOUT = 30   # seconds to wait on any one request, so a stalled one fails the run, not hangs it

PROJECTS = [
    # name, repo, language, what it does
    ("Great Tables", "posit-dev/great-tables", "Python", "Display tables, made beautiful"),
    ("gt", "rstudio/gt", "R", "Publication-quality display tables"),
    ("DiagrammeR", "rich-iannone/DiagrammeR", "R", "Graphs and diagrams from tabular data"),
    ("Pointblank", "posit-dev/pointblank", "Python", "Data validation that reports back as a table"),
    ("pointblank", "rstudio/pointblank", "R", "Data quality checks and metadata reports"),
    ("blastula", "rstudio/blastula", "R", "HTML email messages, composed and sent from R"),
    ("bigD", "rstudio/bigD", "R", "Dates and times, formatted for any locale"),
    ("i18n", "rich-iannone/i18n", "R", "Locale data from the Unicode CLDR, as tables"),
    ("omsvg", "rich-iannone/omsvg", "R", "Build and transform SVG images"),
    ("juicyjuice", "rstudio/juicyjuice", "R", "Inline CSS properties into HTML tags"),
    ("Great Docs", "posit-dev/great-docs", "Python", "Docs sites for people, and for agents"),
    ("Greenwood", "rich-iannone/greenwood", "Python", "Survival analysis, done the modern way"),
    ("Whittaker", "rich-iannone/whittaker", "Python", "Generalized additive models, with inference"),
    ("glassdelta", "rich-iannone/glassdelta", "Python", "Meta-analysis, from effect sizes to publication bias"),
    ("multimark", "posit-dev/multimark", "Python", "Fast Markdown rendering, six output formats"),
    ("nokap", "posit-dev/nokap", "Python", "Screenshots and PDFs of any web page"),
    ("gridwell", "rich-iannone/gridwell", "Python", "Make a table once, get it in eleven formats"),
    ("EdgeCase", "rich-iannone/edgecase", "Python", "Fast, friendly graph analysis"),
    ("trialforge", "rich-iannone/trialforge", "Python", "Synthetic clinical-trial data from study specs"),
    ("sweet-data", "rich-iannone/sweet-data", "Python", "Explore and transform data in the terminal"),
    ("talk-box", "rich-iannone/talk-box", "Python", "LLM chatbots with attention-optimized prompts"),
]
ROWS = 6   # a listing shows the top six of its ranking, so which ones appear can change

BOOKS = [
    # title, repo, language; each is a Quarto book with numbered chapter files (01-intro.qmd)
    ("The Great Tables Book", "rich-iannone/great-tables-the-book", "Python"),
    ("Pointblank: The Complete Guide", "rich-iannone/pointblank-the-complete-guide", "Python"),
    ("Effective Display Tables with gt", "rich-iannone/gt-effective-display-tables", "R"),
]


def top(d: dict, key: str, newest_first: bool = True) -> list[tuple]:
    """The ROWS projects that rank highest by one field of their data."""
    return sorted(PROJECTS, key=lambda p: d["repos"][p[1]][key], reverse=newest_first)[:ROWS]


# Layout: one line of terminal text is LH tall, and every character is CW wide
W, FS, LH, PADX = 860, 14, 22, 22
CW = FS * 0.6                     # IBM Plex Mono's advance width is 600 units per em
BAR_H, BASE0, LINES = 30, 62, 8   # title bar height, first baseline, lines per view
H = BASE0 + (LINES - 1) * LH + 22

# Two palettes, GitHub's own: night for dark mode, day for light mode
THEMES = {
    "night": dict(bg="#0d1117", bar="#161b22", edge="#30363d", text="#e6edf3", muted="#8b949e",
                  green="#3fb950", blue="#58a6ff", yellow="#d29922", purple="#bc8cff",
                  heat=["#161b22", "#0e4429", "#006d32", "#26a641", "#39d353"]),
    "day": dict(bg="#ffffff", bar="#f6f8fa", edge="#d0d7de", text="#1f2328", muted="#59636e",
                green="#1a7f37", blue="#0969da", yellow="#9a6700", purple="#8250df",
                heat=["#ebedf0", "#9be9a8", "#40c463", "#30a14e", "#216e39"]),
}
C = THEMES["night"]   # the palette being drawn with; render() switches it
LEVELS = ["NONE", "FIRST_QUARTILE", "SECOND_QUARTILE", "THIRD_QUARTILE", "FOURTH_QUARTILE"]
LANG = {"R": "blue", "Python": "yellow"}
KIND = {"book": "purple", "album": "blue", "film": "yellow", "restaurant": "green",
        "project": "purple"}


# ---------------------------------------------------------------------------------------------
# Data


def api(path: str, accept: str = "application/vnd.github+json", body: dict | None = None):
    req = urllib.request.Request(f"https://api.github.com/{path}", headers={"Accept": accept},
                                 data=json.dumps(body).encode() if body else None)
    if token := os.environ.get("GITHUB_TOKEN"):
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        sys.exit(f"GitHub API {e.code} on {path}: {e.read().decode()[:300]}")


def get(url: str):
    req = urllib.request.Request(url, headers={"User-Agent": f"{USER}-profile-readme"})
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            # A busy service (pypistats limits the runners' shared addresses) asks us to come
            # back later, so wait as long as it says, or longer each time, up to a minute
            if (e.code != 429 and e.code < 500) or attempt == 3:
                raise
            wait = e.headers.get("Retry-After", "")
            time.sleep(min(int(wait) if wait.isdigit() else 15 * 2 ** attempt, 60))


def downloads(repo: str, lang: str) -> int:
    """Downloads in the last month, from CRAN for R packages and PyPI for Python ones."""
    package = repo.split("/")[1]
    if lang == "R":
        return get(f"https://cranlogs.r-pkg.org/downloads/total/last-month/{package}")[0]["downloads"]
    time.sleep(1)   # pypistats asks for gentle use
    try:
        return get(f"https://pypistats.org/api/packages/{package}/recent")["data"]["last_month"]
    except urllib.error.HTTPError as e:
        # pypistats only knows a package after a day of downloads, so a new one has none yet
        if e.code == 404:
            return 0
        raise


def calendar() -> dict:
    """The contribution calendar as the profile shows it to visitors. The GraphQL one leaves out
    contributions to repositories the token can't read, and the Actions token can only read public
    ones, while the profile counts private contributions too (without saying where they were)."""
    req = urllib.request.Request(f"https://github.com/users/{USER}/contributions",
                                 headers={"User-Agent": f"{USER}-profile-readme"})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        html = r.read().decode()
    # Each day is a cell with its date and level, and a tooltip with its count
    tips = dict(re.findall(r'<tool-tip [^>]*for="([^"]+)"[^>]*>(No|[\d,]+) contributions? on', html))
    days = []
    for tag in re.findall(r"<td [^>]*ContributionCalendar-day[^>]*>", html):
        a = dict(re.findall(r'([\w-]+)="([^"]*)"', tag))
        if "data-date" in a:
            n = tips.get(a["id"])
            if n is None:
                sys.exit(f"No contribution count for {a['data-date']} on the profile page")
            days.append(dict(date=a["data-date"], contributionLevel=LEVELS[int(a["data-level"])],
                             contributionCount=0 if n == "No" else int(n.replace(",", ""))))
    if len(days) < 365:
        sys.exit(f"Read only {len(days)} days of contributions from the profile page")
    weeks = []
    for day in sorted(days, key=lambda x: x["date"]):
        if not weeks or dt.date.fromisoformat(day["date"]).weekday() == 6:   # weeks start on Sunday
            weeks.append({"contributionDays": []})
        weeks[-1]["contributionDays"].append(day)
    return {"totalContributions": sum(x["contributionCount"] for x in days), "weeks": weeks}


def fetch() -> dict:
    data = {"user": api(f"users/{USER}"), "repos": {}}
    for _, repo, lang, _ in PROJECTS:
        info = api(f"repos/{repo}")
        releases, page = [], 1
        while batch := api(f"repos/{repo}/releases?per_page=100&page={page}"):
            releases += [r["published_at"] for r in batch if r["published_at"]]
            page += 1
        release = api(f"repos/{repo}/releases/latest")
        # A project counts as new from its first release, since some were private until then
        data["repos"][repo] = dict(stars=info["stargazers_count"], created=info["created_at"],
                                   pushed=info["pushed_at"],
                                   tag=release["tag_name"], released=release["published_at"],
                                   first=min(releases), downloads=downloads(repo, lang))
    data["weather"] = get("https://api.open-meteo.com/v1/forecast?"
                          f"latitude={LAT}&longitude={LON}&timezone={TZ}&forecast_days=2&daily="
                          "weather_code,temperature_2m_max,temperature_2m_min,daylight_duration")
    data["calendar"] = calendar()
    data["now"] = dt.datetime.now(dt.UTC).isoformat()
    data["books"] = books(when(data["now"]))
    history = json.loads(STARS.read_text()) if STARS.exists() else {}
    for repo, r in data["repos"].items():
        history.setdefault(repo, {})[data["now"][:4]] = r["stars"]
    STARS.write_text(json.dumps(history, indent=2, sort_keys=True) + "\n")
    data["stars"] = history
    return data


def books(now: dt.datetime) -> dict:
    """Each book's chapter count, when it was last written, and its commits in the last 30 days."""
    since = (now - dt.timedelta(days=30)).isoformat()
    parts = []
    for i, (_, repo, _) in enumerate(BOOKS):
        owner, name = repo.split("/")
        parts.append(f'b{i}:repository(owner:"{owner}",name:"{name}"){{'
                     f'defaultBranchRef{{target{{...on Commit{{'
                     f'last:history(first:1){{nodes{{committedDate}}}}'
                     f'recent:history(since:"{since}"){{totalCount}}}}}}}}'
                     f'object(expression:"HEAD:"){{...on Tree{{entries{{name}}}}}}}}')
    got = api("graphql", body={"query": "query{" + "".join(parts) + "}"})["data"]
    out = {}
    for i, (_, repo, _) in enumerate(BOOKS):
        b = got[f"b{i}"]
        head = b["defaultBranchRef"]["target"]
        files = [e["name"] for e in b["object"]["entries"]]
        out[repo] = dict(chapters=sum(1 for f in files if re.match(r"\d+-.+\.qmd$", f)),
                         written=head["last"]["nodes"][0]["committedDate"],
                         commits=head["recent"]["totalCount"])
    return out


def seed_stars():
    """Count each project's stars at the end of every past year, from when each star was given."""
    history = json.loads(STARS.read_text()) if STARS.exists() else {}
    year = dt.date.today().year
    for _, repo, _, _ in PROJECTS:
        stamps, page = [], 1
        while batch := api(f"repos/{repo}/stargazers?per_page=100&page={page}",
                           accept="application/vnd.github.star+json"):
            stamps += [int(s["starred_at"][:4]) for s in batch]
            page += 1
        born = int(api(f"repos/{repo}")["created_at"][:4])
        counts = history.setdefault(repo, {})
        for yr in range(born, year):
            counts[str(yr)] = sum(1 for x in stamps if x <= yr)
        print(f"{repo}: {len(stamps):,} stars since {born}")
    STARS.write_text(json.dumps(history, indent=2, sort_keys=True) + "\n")


SKY = {0: "clear", 1: "mostly clear", 2: "partly cloudy", 3: "overcast", 45: "fog", 48: "fog",
       51: "light drizzle", 53: "drizzle", 55: "heavy drizzle", 56: "freezing drizzle",
       57: "freezing drizzle", 61: "light rain", 63: "rain", 65: "heavy rain",
       66: "freezing rain", 67: "freezing rain", 71: "light snow", 73: "snow", 75: "heavy snow",
       77: "snow grains", 80: "rain showers", 81: "rain showers", 82: "heavy showers",
       85: "snow showers", 86: "heavy snow showers", 95: "thunderstorms",
       96: "thunderstorms with hail", 99: "thunderstorms with hail"}


def weather(d: dict) -> list[str]:
    """Today's sky and temperatures, and today's daylight against tomorrow's."""
    if "weather" not in d:
        return []
    day = d["weather"]["daily"]
    deg = lambda t: f"{round(t)}°".replace("-", "−")
    sky = f"{CITY} today: {SKY.get(day['weather_code'][0], 'weather')}, " \
          f"{deg(day['temperature_2m_max'][0])} / {deg(day['temperature_2m_min'][0])}"
    today, tomorrow = day["daylight_duration"][:2]
    h, m = divmod(round(today / 60), 60)
    change = round(tomorrow - today)
    if change == 0:
        than = "the same tomorrow"
    else:
        mins, secs = divmod(abs(change), 60)
        than = (f"{mins}m {secs}s" if mins else f"{secs}s") + \
               (" more" if change > 0 else " less") + " tomorrow"
    return [sky, f"{h}h {m:02d}m of daylight, {than}"]


def when(iso: str) -> dt.datetime:
    return dt.datetime.fromisoformat(iso.replace("Z", "+00:00"))


def ago(then: dt.datetime, now: dt.datetime) -> str:
    days = (now.date() - then.date()).days
    if days <= 0:
        return "today"
    if days == 1:
        return "yesterday"
    if days < 31:
        return f"{days} days ago"
    if days < 365:
        n = round(days / 30.4)
        return f"{n} month{'s' * (n > 1)} ago"
    n = days // 365
    return f"{n} year{'s' * (n > 1)} ago"


# ---------------------------------------------------------------------------------------------
# Animation: every element is visible for one window of a single looping timeline


class Timeline:
    def __init__(self, total: float):
        self.T, self.css, self.n = total, [], 0

    def pct(self, t: float) -> float:
        return max(0.0, min(100.0, t / self.T * 100))

    def _rule(self, frames: str, extra: str = "") -> str:
        self.n += 1
        self.css.append(f"@keyframes k{self.n}{{{frames}}}"
                        f".k{self.n}{{animation:k{self.n} {self.T}s linear infinite;{extra}}}")
        return f"k{self.n}"

    def show(self, a: float, e: float) -> str:
        """A class that makes an element visible from time a to time e."""
        pa, pe, eps = self.pct(a), self.pct(e), 0.01
        if pa <= 0 and pe >= 100:
            return ""
        head = "" if pa <= 0 else f"0%,{pa:.3f}%{{opacity:0}}"
        mid = f"{0 if pa <= 0 else pa + eps:.3f}%,{pe:.3f}%{{opacity:1}}"
        tail = "" if pe >= 100 else f"{pe + eps:.3f}%,100%{{opacity:0}}"
        return self._rule(head + mid + tail, "opacity:0")

    def slide(self, a: float, b: float, dx: float, steps: int) -> str:
        """Move right by dx between times a and b, in `steps` jumps (typing, sweeping)."""
        return self._rule(f"0%,{self.pct(a):.3f}%{{transform:translateX(0);"
                          f"animation-timing-function:steps({steps},end)}}"
                          f"{self.pct(b):.3f}%,100%{{transform:translateX({dx:.1f}px)}}")

    def grow(self, points: list[tuple[float, float]]) -> str:
        """Scale an element's width through (time, fraction) points."""
        frames = "".join(f"{self.pct(t):.3f}%{{transform:scaleX({v:.4f})}}" for t, v in points)
        return self._rule(f"0%{{transform:scaleX({points[0][1]:.4f})}}{frames}"
                          f"100%{{transform:scaleX({points[-1][1]:.4f})}}",
                          "transform-box:fill-box;transform-origin:0 50%")


def y(line: int) -> float:
    return BASE0 + line * LH


def text(x, line, s, cls="", color=None, bold=False) -> str:
    color = color or C["text"]
    w = ' font-weight="700"' if bold else ""
    c = f' class="{cls}"' if cls else ""
    return f'<text x="{x:.1f}" y="{y(line):.1f}" fill="{color}"{w}{c}>{escape(s)}</text>'


def spans(x, line, parts, cls="") -> str:
    """One line in several colors: parts are (text, color, bold)."""
    bold = ' font-weight="700"'
    out = "".join(f'<tspan fill="{c}"{bold if b else ""}>{escape(s)}</tspan>' for s, c, b in parts)
    c = f' class="{cls}"' if cls else ""
    return f'<text x="{x:.1f}" y="{y(line):.1f}"{c}>{out}</text>'


def g(cls: str, inner: str) -> str:
    return f'<g class="{cls}">{inner}</g>' if cls else inner


# ---------------------------------------------------------------------------------------------
# Views. Each one types a command, then shows its output, and returns its SVG.


def command(tl: Timeline, s: float, e: float, cmd: str) -> tuple[str, float]:
    """The prompt and a typed command. Returns the SVG and the time the output starts."""
    a, rate = s + 0.5, 0.055
    b = a + len(cmd) * rate
    out_at = b + 0.45
    x0 = PADX + 4 * CW
    cover = (f'<rect x="{x0:.1f}" y="{y(0) - FS:.1f}" width="{W}" height="{LH}" '
             f'fill="{C["bg"]}"/>')
    cursor = (f'<g class="blink"><rect x="{x0:.1f}" y="{y(0) - FS + 1:.1f}" width="{CW:.1f}" '
              f'height="{FS + 4}" fill="{C["green"]}"/></g>')
    prompt = [("~ ", C["blue"], False), ("$ ", C["green"], True), (cmd, C["text"], False)]
    svg = (g(tl.show(s, e), spans(PADX, 0, prompt))
           + g(tl.show(s, e), g(tl.slide(a, b, len(cmd) * CW, len(cmd)), cover))
           + g(tl.show(s, out_at), g(tl.slide(a, b, len(cmd) * CW, len(cmd)), cursor)))
    return svg, out_at


def lines_in(tl, at, e, rows, gap=0.07) -> str:
    """Output lines that appear one after another, starting at `at`."""
    return "".join(g(tl.show(at + i * gap, e), r) for i, r in enumerate(rows))


def view_whoami(tl, s, e, d):
    svg, at = command(tl, s, e, "whoami")
    total = sum(r["stars"] for r in d["repos"].values())
    count = ("zero one two three four five six seven eight nine ten eleven twelve thirteen "
             "fourteen fifteen sixteen seventeen eighteen nineteen twenty").split()
    count += [f"twenty-{n}" for n in count[1:10]] + ["thirty"]
    rows = [
        text(PADX, 1, "Richard Iannone", bold=True),
        text(PADX, 2, "Software engineer at Posit. Open-source tools for data in R and Python.",
             color=C["muted"]),
        spans(PADX, 4, [(f"{d['user']['followers']:,}", C["green"], True),
                        (" followers   ", C["muted"], False),
                        (f"{total:,}", C["green"], True),
                        (f" stars across {count[len(PROJECTS)]} projects   ", C["muted"], False),
                        (f"{d['calendar']['totalContributions']:,}", C["green"], True),
                        (" contributions in the last year", C["muted"], False)]),
    ]
    return svg + lines_in(tl, at, e, rows, gap=0.25)


def view_ls(tl, s, e, d):
    svg, at = command(tl, s, e, "ls ~/projects --by-stars")
    cols = [0, 15, 24, 32]
    head = "".join(text(PADX + c * CW, 1, h, color=C["muted"])
                   for c, h in zip(cols, ["PROJECT", "LANG", "STARS", "WHAT IT DOES"]))
    rows = [head]
    for i, (name, repo, lang, what) in enumerate(top(d, "stars"), start=2):
        stars = f"{d['repos'][repo]['stars']:,}".rjust(5)
        rows.append(text(PADX, i, name, bold=True)
                    + text(PADX + cols[1] * CW, i, lang, color=C[LANG[lang]])
                    + text(PADX + cols[2] * CW, i, stars, color=C["green"])
                    + text(PADX + cols[3] * CW, i, what, color=C["muted"]))
    return svg + lines_in(tl, at, e, rows)


def view_replay(tl, s, e, d):
    """The most-starred projects, their stars replayed year by year from the oldest's start."""
    svg, at = command(tl, s, e, "stars --replay")
    now = when(d["now"])
    shown = sorted(top(d, "stars"), key=lambda p: d["repos"][p[1]]["created"])
    years = list(range(when(d["repos"][shown[0][1]]["created"]).year, now.year + 1))
    slot = min(0.55, (e - at - 2.5) / len(years))
    t_year = {yr: at + 0.3 + i * slot for i, yr in enumerate(years)}
    x_bar, bar_w = PADX + 14 * CW, 560
    x_num = x_bar + bar_w + 14
    most = max(d["repos"][p[1]]["stars"] for p in shown)
    out = []
    for i, yr in enumerate(years):
        end = t_year[years[i + 1]] if i + 1 < len(years) else e
        out.append(g(tl.show(t_year[yr], end), spans(PADX, 1, [(str(yr), C["green"], True)])))
    for row, (name, repo, _, _) in enumerate(shown, start=2):
        r = d["repos"][repo]
        born = when(r["created"]).year
        history = d["stars"].get(repo, {})

        def count(yr):
            if yr == now.year:
                return r["stars"]
            # A year that was never recorded keeps the count of the last one that was
            past = [int(y_) for y_ in history if int(y_) <= yr]
            return history[str(max(past))] if past else 0

        # The name is dim until the year the repo was made
        out.append(g(tl.show(at, t_year[born]), text(PADX, row, name, color=C["edge"], bold=True)))
        out.append(g(tl.show(t_year[born], e), text(PADX, row, name, bold=True)))
        points = [(at, 0.0)] + [(t_year[yr] + slot, count(yr) / most) for yr in years]
        bar = (f'<rect x="{x_bar:.1f}" y="{y(row) - 11:.1f}" width="{bar_w}" height="12" rx="2" '
               f'fill="{C["green"]}"/>')
        out.append(g(tl.show(at, e), g(tl.grow(points), bar)))
        for i, yr in enumerate(years):
            if yr < born:
                continue
            end = t_year[years[i + 1]] if i + 1 < len(years) else e
            out.append(g(tl.show(t_year[yr], end),
                         text(x_num, row, f"{count(yr):,}".rjust(5), color=C["muted"])))
    return svg + g(tl.show(at, e), "".join(out))


def view_releases(tl, s, e, d):
    svg, at = command(tl, s, e, "releases --latest")
    now = when(d["now"])
    cols = [0, 15, 25, 42]
    head = "".join(text(PADX + c * CW, 1, h, color=C["muted"])
                   for c, h in zip(cols, ["PROJECT", "VERSION", "RELEASED", "LAST PUSH"]))
    rows = [head]
    for i, (name, repo, _, _) in enumerate(top(d, "released"), start=2):
        r = d["repos"][repo]
        rel, push = ago(when(r["released"]), now), ago(when(r["pushed"]), now)
        fresh = (now - when(r["released"])).days < 31
        rows.append(text(PADX, i, name, bold=True)
                    + text(PADX + cols[1] * CW, i, r["tag"].removeprefix("py-"), color=C["purple"])
                    + text(PADX + cols[2] * CW, i, rel, color=C["green"] if fresh else C["muted"])
                    + text(PADX + cols[3] * CW, i, push, color=C["muted"]))
    return svg + lines_in(tl, at, e, rows)


def view_newest(tl, s, e, d):
    svg, at = command(tl, s, e, "ls ~/projects --newest")
    now = when(d["now"])
    cols = [0, 15, 32]
    head = "".join(text(PADX + c * CW, 1, h, color=C["muted"])
                   for c, h in zip(cols, ["PROJECT", "FIRST RELEASE", "WHAT IT DOES"]))
    rows = [head]
    for i, (name, repo, _, what) in enumerate(top(d, "first"), start=2):
        rows.append(text(PADX, i, name, bold=True)
                    + text(PADX + cols[1] * CW, i, ago(when(d["repos"][repo]["first"]), now),
                           color=C["green"])
                    + text(PADX + cols[2] * CW, i, what, color=C["muted"]))
    return svg + lines_in(tl, at, e, rows)


def view_downloads(tl, s, e, d):
    """The most-downloaded packages, bars and numbers counting up together."""
    svg, at = command(tl, s, e, "downloads --last-month")
    total = sum(r["downloads"] for r in d["repos"].values())
    ease = [1 - (1 - k / 10) ** 2 for k in range(11)]   # fast, then settling
    rise = 1.2

    def counting(x, line, value, color, width, bold=False):
        """A number that counts up to its value as the bars grow."""
        out = []
        for k, f in enumerate(ease):
            a = at + k * rise / 10
            b = at + (k + 1) * rise / 10 if k < 10 else e
            out.append(g(tl.show(a, b), text(x, line, f"{round(value * f):,}".rjust(width),
                                             color=color, bold=bold)))
        return "".join(out)

    out = [counting(PADX, 1, total, C["green"], 0, bold=True),
           text(PADX + len(f"{total:,}") * CW, 1, f" downloads in the last month, from PyPI and CRAN",
                color=C["muted"])]
    x_bar, bar_w = PADX + 14 * CW, 560
    ranked = top(d, "downloads")
    most = d["repos"][ranked[0][1]]["downloads"]
    for row, (name, repo, lang, _) in enumerate(ranked, start=2):
        n = d["repos"][repo]["downloads"]
        points = [(at + k * rise / 10, f * n / most) for k, f in enumerate(ease)]
        bar = (f'<rect x="{x_bar:.1f}" y="{y(row) - 11:.1f}" width="{bar_w}" height="12" rx="2" '
               f'fill="{C[LANG[lang]]}"/>')
        out += [text(PADX, row, name, bold=True), g(tl.grow(points), bar),
                counting(x_bar + bar_w + 14, row, n, C["muted"], 7)]
    return svg + g(tl.show(at, e), "".join(out))


def view_contributions(tl, s, e, d):
    svg, at = command(tl, s, e, "contributions --last-year")
    cal = d["calendar"]
    weeks = cal["weeks"]
    cell, gap = 12, 3
    x0, y0 = PADX, y(1) - FS + 4
    cells = []
    for wi, wk in enumerate(weeks):
        for day in wk["contributionDays"]:
            dow = (dt.date.fromisoformat(day["date"]).weekday() + 1) % 7   # Sunday on top
            cells.append(f'<rect x="{x0 + wi * (cell + gap)}" y="{y0 + dow * (cell + gap):.1f}" '
                         f'width="{cell}" height="{cell}" rx="2" '
                         f'fill="{C["heat"][LEVELS.index(day["contributionLevel"])]}"/>')
    span = len(weeks) * (cell + gap)
    sweep = g(tl.slide(at, at + 1.6, span, len(weeks)),
              f'<rect x="{x0 - 2}" y="{y0 - 2:.1f}" width="{span + 4}" height="{7 * (cell + gap) + 4}" '
              f'fill="{C["bg"]}"/>')
    days = [x for wk in weeks for x in wk["contributionDays"]]
    best = max(days, key=lambda x: x["contributionCount"])
    streak = run = 0
    for x in days:
        run = run + 1 if x["contributionCount"] else 0
        streak = max(streak, run)
    # Today isn't over yet (and the refresh runs early), so a day without any so far is no break
    current = 0
    for x in reversed(days if days[-1]["contributionCount"] else days[:-1]):
        if not x["contributionCount"]:
            break
        current += 1
    best_day = dt.date.fromisoformat(best["date"])
    if current == streak:
        streaks = [(f"{streak}", C["green"], True), (" day streak, still going   ", C["muted"], False)]
    else:
        streaks = [(f"{streak}", C["green"], True), (" day longest streak   ", C["muted"], False),
                   (f"{current}", C["green"], True), (" day current streak   ", C["muted"], False)]
    summary = spans(PADX, 7, [(f"{cal['totalContributions']:,}", C["green"], True),
                              (" contributions   ", C["muted"], False)] + streaks
                    + [("busiest day: ", C["muted"], False),
                       (f"{best_day:%b} {best_day.day}", C["text"], True),
                       (f" ({best['contributionCount']:,})", C["muted"], False)])
    return (svg + g(tl.show(at, e), "".join(cells) + sweep)
            + g(tl.show(at + 1.7, e), summary))


def view_books(tl, s, e, d):
    """The books being written, most recently worked on first."""
    svg, at = command(tl, s, e, "books --in-progress")
    now = when(d["now"])
    cols = [0, 36, 45, 56, 71]
    head = "".join(text(PADX + c * CW, 1, h, color=C["muted"])
                   for c, h in zip(cols, ["BOOK", "LANG", "CHAPTERS", "LAST WRITTEN", "LAST 30 DAYS"]))
    rows = [head]
    shown = sorted(BOOKS, key=lambda b: d["books"][b[1]]["written"], reverse=True)
    for i, (title, repo, lang) in enumerate(shown, start=2):
        b = d["books"][repo]
        written = when(b["written"])
        fresh = (now - written).days < 7
        commits = f"{b['commits']:,}".rjust(5) + " commit" + "s" * (b["commits"] != 1)
        rows.append(text(PADX, i, title, bold=True)
                    + text(PADX + cols[1] * CW, i, lang, color=C[LANG[lang]])
                    + text(PADX + cols[2] * CW, i, str(b["chapters"]).rjust(3))
                    + text(PADX + cols[3] * CW, i, ago(written, now),
                           color=C["green"] if fresh else C["muted"])
                    + text(PADX + cols[4] * CW, i, commits,
                           color=C["green"] if b["commits"] else C["muted"]))
    chapters = sum(b["chapters"] for b in d["books"].values())
    commits = sum(b["commits"] for b in d["books"].values())
    rows.append(text(PADX, len(BOOKS) + 3, f"{chapters} chapters so far, and {commits:,} commits "
                     "to them in the last 30 days", color=C["muted"]))
    return svg + lines_in(tl, at, e, rows)


def favorites(now: dt.datetime) -> tuple[str, list[dict]]:
    """The newest pick of each kind made at or before this month, and that month's name."""
    month = f"{now:%Y-%m}"
    with open(HERE / "favorites.csv", newline="") as f:
        rows = [r for r in csv.DictReader(f) if r["month"] <= month]
    picks = []
    for kind in KIND:
        mine = [r for r in rows if r["kind"] == kind]
        if mine:
            picks.append(max(mine, key=lambda r: r["month"]))
    if not picks:
        return "", []
    newest = dt.date.fromisoformat(max(r["month"] for r in picks) + "-01")
    return f"{newest:%B %Y}", picks


def view_favorites(tl, s, e, d):
    svg, at = command(tl, s, e, "favorites --this-month")
    month, picks = favorites(when(d["now"]))
    fit = lambda s, n: s if len(s) <= n else s[:n - 1] + "…"
    width = min(40, max(len(r["title"]) for r in picks)) + 4
    rows = [text(PADX, 1, month, color=C["green"], bold=True)]
    for i, r in enumerate(picks, start=3):
        rows.append(text(PADX, i, r["kind"].upper(), color=C[KIND[r["kind"]]])
                    + text(PADX + 12 * CW, i, fit(r["title"], width - 4), bold=True)
                    + text(PADX + (12 + width) * CW, i, fit(r["by"], 90 - 12 - width),
                           color=C["muted"]))
    return svg + lines_in(tl, at, e, rows, gap=0.2)


VIEWS = [(view_whoami, 5.5), (view_ls, 7), (view_replay, 11), (view_newest, 6.5),
         (view_downloads, 6.5), (view_releases, 7), (view_books, 6.5),
         (view_contributions, 7.5), (view_favorites, 6)]


# ---------------------------------------------------------------------------------------------


def font_face(path: Path, weight: int, chars: str) -> str:
    font = TTFont(path)
    opts = subset.Options()
    opts.flavor, opts.layout_features = "woff2", []
    opts.drop_tables += ["meta"]   # metadata about the font, which fontTools would drop anyway, noisily
    sub = subset.Subsetter(opts)
    sub.populate(text=chars)
    sub.subset(font)
    buf = io.BytesIO()
    font.flavor = "woff2"
    font.save(buf)
    b64 = base64.b64encode(buf.getvalue()).decode()
    return (f"@font-face{{font-family:'Plex';font-weight:{weight};"
            f"src:url(data:font/woff2;base64,{b64}) format('woff2')}}")


def render(d: dict, theme: str) -> str:
    global C
    C = THEMES[theme]
    now = when(d["now"])
    views = [(fn, t) for fn, t in VIEWS if fn is not view_favorites or favorites(now)[1]]
    tl = Timeline(sum(t for _, t in views))
    # The title bar's right side changes with each command: the date, the sky, the daylight
    status = [f"updated {now:%Y-%m-%d}"] + weather(d)
    body, bar, s = [], [], 0.0
    for i, (fn, length) in enumerate(views):
        body.append(fn(tl, s, s + length, d))
        bar.append(g(tl.show(s, s + length),
                     f'<text x="{W - 16}" y="{BAR_H / 2 + 4}" text-anchor="end" '
                     f'fill="{C["muted"]}" font-size="11">{escape(status[i % len(status)])}</text>'))
        s += length
    chrome = (f'<rect x="0.5" y="0.5" width="{W - 1}" height="{H - 1}" rx="10" fill="{C["bg"]}" '
              f'stroke="{C["edge"]}"/>'
              f'<path d="M0.5,{BAR_H} V10.5 A10,10 0 0 1 10.5,0.5 H{W - 10.5} A10,10 0 0 1 '
              f'{W - 0.5},10.5 V{BAR_H} Z" fill="{C["bar"]}"/>'
              f'<line x1="0.5" y1="{BAR_H}" x2="{W - 0.5}" y2="{BAR_H}" stroke="{C["edge"]}"/>'
              + "".join(f'<circle cx="{20 + i * 20}" cy="{BAR_H / 2}" r="6" fill="{c}"/>'
                        for i, c in enumerate(["#ff5f57", "#febc2e", "#28c840"]))
              + f'<text x="{W / 2}" y="{BAR_H / 2 + 4}" text-anchor="middle" fill="{C["muted"]}" '
                f'font-size="12">{USER}: ~</text>'
              + "".join(bar))
    content = "".join(body)
    chars = "".join(sorted(set(content + chrome + "0123456789")))
    css = (font_face(HERE / "fonts/IBMPlexMono-Regular.ttf", 400, chars)
           + font_face(HERE / "fonts/IBMPlexMono-Bold.ttf", 700, chars)
           + f"text{{font-family:'Plex',ui-monospace,Menlo,Consolas,monospace;font-size:{FS}px;"
             f"white-space:pre}}"
           + "@keyframes blink{50%{opacity:0}}.blink{animation:blink 1s step-end infinite}"
           + "".join(tl.css))
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" '
            f'viewBox="0 0 {W} {H}"><style>{css}</style>{chrome}'
            f'<clipPath id="screen"><rect x="1" y="{BAR_H + 1}" width="{W - 2}" '
            f'height="{H - BAR_H - 2}" rx="9"/></clipPath>'
            f'<g clip-path="url(#screen)">{content}</g></svg>')


def preview() -> str:
    """The README as GitHub shows it on the profile page, once in light mode and once in dark."""
    readme = (HERE / "README.md").read_text()
    # The paragraphs under the terminal: the lists of projects and books, in GitHub's <sub> text
    links = "".join(f"<p>{p}</p>" for p in readme.split("</picture>")[1].strip().split("\n\n"))
    links = re.sub(r"\[([^]]+)\]\(([^)]+)\)", r'<a href="\2">\1</a>', links)
    page = ('<section style="background:{bg};color:{fg};padding:32px 40px">'
            '<div style="max-width:900px;margin:auto;border:1px solid {edge};border-radius:6px;'
            'padding:16px 20px"><div style="font-size:12px;color:{muted};margin-bottom:12px">'
            'rich-iannone / README.md</div><img src="../profile-{theme}.svg" width="860">'
            '<div style="font-size:16px;line-height:1.5">{links}</div></div></section>')
    style = ("body{margin:0;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif}"
             "section:first-child a{color:#0969da}section:last-child a{color:#4493f8}"
             "a{text-decoration:none}p{margin:0 0 16px}"
             "sub{font-size:75%;line-height:0;position:relative;vertical-align:baseline;bottom:-.25em}")
    return (f"<!doctype html><title>Profile preview</title><style>{style}</style>"
            + page.format(bg="#ffffff", fg="#1f2328", edge="#d0d7de", muted="#59636e",
                          theme="day", links=links)
            + page.format(bg="#0d1117", fg="#e6edf3", edge="#30363d", muted="#8b949e",
                          theme="night", links=links))


def main():
    if "--seed-stars" in sys.argv:
        seed_stars()
    if "--cached" in sys.argv and CACHE.exists():
        d = json.loads(CACHE.read_text())
    else:
        d = fetch()
        CACHE.parent.mkdir(exist_ok=True)
        CACHE.write_text(json.dumps(d))
    for theme in THEMES:
        out = HERE / f"profile-{theme}.svg"
        out.write_text(render(d, theme))
        print(f"wrote {out.name}: {out.stat().st_size / 1000:.0f} KB")
    (CACHE.parent / "preview.html").write_text(preview())


if __name__ == "__main__":
    main()
