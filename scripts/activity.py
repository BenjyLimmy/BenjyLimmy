#!/usr/bin/env python3
"""Draw a one-year contribution heatmap from GitHub and GitLab into assets/activity-{light,dark}.svg.

Environment:
  GITHUB_TOKEN        token for the GitHub GraphQL API (required)
  GITHUB_USERS        GitHub logins to sum, comma or space separated (default "BenjyLimmy")
  GITLAB_TOKEN        GitLab token; when set, the authenticated events API is used,
                      which also counts work in private projects
  GITLAB_USER         GitLab username for the public calendar when GITLAB_TOKEN is unset
                      (default "benjamin312")
  ACTIVITY_TZ_OFFSET  UTC offset that defines a day (default "+08:00")
  ACTIVITY_ALLOW_DROP set to 1 to accept a total under half of the one already drawn
  ACTIVITY_COUNTS_CACHE local only: a JSON path outside the repo. When the file exists, its daily
                      counts are drawn without fetching; otherwise the fetched counts are saved there.
"""
import datetime as dt
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ASSETS = Path(__file__).resolve().parent.parent / "assets"
USER_AGENT = "profile-activity-svg"
FONT = '-apple-system, BlinkMacSystemFont, "Segoe UI", "Noto Sans", Helvetica, Arial, sans-serif'


class Layout:
    """Grid geometry in viewBox units. Shown at width 100%, so the viewBox width sets the text scale."""

    def __init__(self, left, right, weeks, month_px, caption_px, legend_px, legend_row):
        self.left, self.right, self.weeks, self.gap = left, right, weeks, 4.0
        self.cell = (right - left - (weeks - 1) * self.gap) / weeks
        self.month_px, self.caption_px, self.legend_px = month_px, caption_px, legend_px
        self.grid_top = 34.0
        grid_bottom = self.grid_top + 7 * self.cell + 6 * self.gap
        self.caption_y = grid_bottom + 36
        self.legend_y = self.caption_y + 30 if legend_row else self.caption_y
        self.height = round(self.legend_y + 14)


# Wide: the full year across the header's content column. Narrow (phones): the last 26 weeks,
# sized so text renders at 10px or more when the image is 324px wide.
LAYOUTS = {
    "activity": Layout(48, 1152, 53, 16, 18, 15, legend_row=False),
    "activity-narrow": Layout(0, 500, 26, 16, 16.5, 16, legend_row=True),
}

PALETTE = {
    "dark": {"text": "#e6edf3", "muted": "#7d8590",
             "levels": ["#1c2128", "#0f3b3a", "#11655f", "#14958a", "#2dd4bf"]},
    "light": {"text": "#1f2328", "muted": "#59636e",
              "levels": ["#eef1f4", "#b9ece4", "#6fd3c4", "#1fa898", "#0f766e"]},
}

GITLAB_TARGET_ACTIONS = {
    "MergeRequest": {"opened", "accepted", "merged", "closed", "approved"},
    "Issue": {"opened", "closed", "reopened"},
    "WorkItem": {"opened", "closed", "reopened"},
}


class SourceError(Exception):
    pass


def http_json(url, headers=None, data=None):
    req = urllib.request.Request(url, data=data, headers={"User-Agent": USER_AGENT, **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.load(resp), resp.headers
    except urllib.error.HTTPError as e:
        body = e.read(300).decode("utf-8", "replace")
        raise SourceError(f"{url.split('?')[0]} returned HTTP {e.code}: {body}") from None
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as e:
        raise SourceError(f"{url.split('?')[0]} failed: {e}") from None


def parse_offset(text):
    m = re.fullmatch(r"([+-])(\d{2}):(\d{2})", text)
    if not m:
        raise SystemExit(f"ACTIVITY_TZ_OFFSET must look like +08:00, got {text!r}")
    sign = 1 if m.group(1) == "+" else -1
    return dt.timezone(sign * dt.timedelta(hours=int(m.group(2)), minutes=int(m.group(3))))


def github_days(logins, token, start, end, tz):
    query = """query($login: String!, $from: DateTime!, $to: DateTime!) {
      user(login: $login) { contributionsCollection(from: $from, to: $to) {
        contributionCalendar { weeks { contributionDays { date contributionCount } } } } } }"""
    offset = tz.tzname(None).replace("UTC", "") or "+00:00"
    counts = {}
    for login in logins:
        payload = json.dumps({"query": query, "variables": {
            "login": login,
            "from": f"{start.isoformat()}T00:00:00{offset}",
            "to": f"{end.isoformat()}T23:59:59{offset}",
        }}).encode()
        body, _ = http_json("https://api.github.com/graphql", {
            "Authorization": f"bearer {token}", "Content-Type": "application/json"}, payload)
        if body.get("errors"):
            raise SourceError(f"GitHub GraphQL for {login}: {body['errors'][0].get('message')}")
        user = (body.get("data") or {}).get("user")
        if not user:
            raise SourceError(f"GitHub user {login!r} not found")
        for week in user["contributionsCollection"]["contributionCalendar"]["weeks"]:
            for day in week["contributionDays"]:
                d = dt.date.fromisoformat(day["date"])
                if start <= d <= end and day["contributionCount"]:
                    counts[d] = counts.get(d, 0) + day["contributionCount"]
    return counts


def gitlab_counts_event(event):
    if event.get("push_data"):
        return True
    if event.get("action_name") == "commented on":
        return True
    return event.get("action_name") in GITLAB_TARGET_ACTIONS.get(event.get("target_type"), ())


def gitlab_events_days(token, start, end, tz):
    # Offset pagination stops after 10,000 rows, so the year is read in 30-day windows.
    # after/before are exclusive UTC dates; one spare day each side covers the offset.
    counts, seen = {}, set()
    window_start = start - dt.timedelta(days=1)
    while window_start <= end + dt.timedelta(days=1):
        window_end = min(window_start + dt.timedelta(days=29), end + dt.timedelta(days=1))
        params = {"after": (window_start - dt.timedelta(days=1)).isoformat(),
                  "before": (window_end + dt.timedelta(days=1)).isoformat(), "per_page": "100"}
        page = "1"
        while page:
            params["page"] = page
            events, headers = http_json("https://gitlab.com/api/v4/events?" + urllib.parse.urlencode(params),
                                        {"PRIVATE-TOKEN": token})
            if not isinstance(events, list):
                raise SourceError(f"GitLab events page {page}: unexpected response {str(events)[:200]}")
            for e in events:
                if e["id"] in seen or not gitlab_counts_event(e):
                    continue
                seen.add(e["id"])
                created = dt.datetime.fromisoformat(e["created_at"].replace("Z", "+00:00"))
                d = created.astimezone(tz).date()
                if start <= d <= end:
                    counts[d] = counts.get(d, 0) + 1
            next_page = headers.get("X-Next-Page", "")
            if not next_page and len(events) == 100 and int(page) >= 100:
                raise SourceError(f"GitLab events from {window_start} to {window_end} exceed 10,000 rows")
            page = next_page
        window_start = window_end + dt.timedelta(days=1)
    return counts


def gitlab_public_days(user, start, end):
    cal, _ = http_json(f"https://gitlab.com/users/{urllib.parse.quote(user)}/calendar.json")
    if not isinstance(cal, dict):
        raise SourceError(f"GitLab calendar for {user!r}: unexpected response {str(cal)[:200]}")
    counts = {}
    for day, n in cal.items():
        d = dt.date.fromisoformat(day)
        if start <= d <= end and n:
            counts[d] = int(n)
    return counts


def quantile(values, q):
    pos = q * (len(values) - 1)
    lo = int(pos)
    hi = min(lo + 1, len(values) - 1)
    return values[lo] + (values[hi] - values[lo]) * (pos - lo)


def level_fn(counts):
    nonzero = sorted(n for n in counts.values() if n > 0)
    if not nonzero:
        return lambda n: 0
    q1, q2, q3 = (quantile(nonzero, q) for q in (0.25, 0.5, 0.75))

    def level(n):
        if n <= 0:
            return 0
        if n <= q1:
            return 1
        if n <= q2:
            return 2
        if n <= q3:
            return 3
        return 4
    return level


def month_labels(grid_start, first, weeks):
    labels = []
    for col in range(weeks):
        col_first = first if col == 0 else grid_start + dt.timedelta(days=7 * col)
        last = grid_start + dt.timedelta(days=7 * col + 6)
        if last.day <= 7 and last.replace(day=1) >= col_first:
            month = last.month
        elif col == 0:
            month = col_first.month
        else:
            continue
        if not labels or labels[-1][1] != month:
            labels.append((col, month))
    kept = [lab for i, lab in enumerate(labels) if i + 1 >= len(labels) or labels[i + 1][0] - lab[0] >= 3]
    return [(col, dt.date(2000, m, 1).strftime("%b").lower()) for col, m in kept]


def render(theme, lay, counts, level, start, end, total):
    pal = PALETTE[theme]
    year_grid_start = start - dt.timedelta(days=(start.weekday() + 1) % 7)
    year_weeks = (end - year_grid_start).days // 7 + 1
    grid_start = year_grid_start + dt.timedelta(days=7 * (year_weeks - lay.weeks))
    first = max(start, grid_start)
    step = lay.cell + lay.gap
    width = lay.right - lay.left
    css = "".join(f".l{i}{{fill:{c}}}" for i, c in enumerate(pal["levels"]))
    out = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="{lay.left} 0 {width} {lay.height}" width="{width}" '
        f'height="{lay.height}" role="img" aria-labelledby="t" data-total="{total}">',
        f"<title id=\"t\">{total:,} contributions from {start:%d %b %Y} to {end:%d %b %Y} across GitHub and GitLab</title>",
        f'<style>text{{font-family:{FONT};fill:{pal["muted"]}}}.m{{font-size:{lay.month_px}px}}'
        f'.c{{font-size:{lay.caption_px}px}}.c tspan{{fill:{pal["text"]};font-weight:600}}'
        f'.g{{font-size:{lay.legend_px}px}}{css}</style>',
    ]
    for col, name in month_labels(grid_start, first, lay.weeks):
        out.append(f'<text class="m" x="{lay.left + col * step:.1f}" y="20">{name}</text>')
    d = first
    while d <= end:
        col, row = divmod((d - grid_start).days, 7)
        out.append(f'<rect class="l{level(counts.get(d, 0))}" x="{lay.left + col * step:.1f}" '
                   f'y="{lay.grid_top + row * step:.1f}" width="{lay.cell:.1f}" height="{lay.cell:.1f}" rx="2"/>')
        d += dt.timedelta(days=1)
    out.append(f'<text class="c" x="{lay.left}" y="{lay.caption_y:.1f}"><tspan>{total:,} contributions</tspan>'
               f" in the last year &#183; github + gitlab</text>")
    swatch, sgap = 14.0, 4.0
    x = lay.right - 44 - 5 * swatch - 4 * sgap
    out.append(f'<text class="g" x="{lay.right}" y="{lay.legend_y:.1f}" text-anchor="end">more</text>')
    out.append(f'<text class="g" x="{x - 8:.1f}" y="{lay.legend_y:.1f}" text-anchor="end">less</text>')
    for i in range(5):
        out.append(f'<rect class="l{i}" x="{x + i * (swatch + sgap):.1f}" y="{lay.legend_y - 12:.1f}" '
                   f'width="{swatch:.0f}" height="{swatch:.0f}" rx="2"/>')
    out.append("</svg>\n")
    return "\n".join(out)


def previous_total(path):
    try:
        m = re.search(r'data-total="(\d+)"', path.read_text())
    except OSError:
        return None
    return int(m.group(1)) if m else None


def main():
    cache = os.environ.get("ACTIVITY_COUNTS_CACHE", "")
    if cache and Path(cache).exists():
        data = json.loads(Path(cache).read_text())
        start, end = dt.date.fromisoformat(data["start"]), dt.date.fromisoformat(data["end"])
        gh, gl = ({dt.date.fromisoformat(d): n for d, n in data[key].items()} for key in ("github", "gitlab"))
        logins, gl_source = data["logins"], f"{data['gitlab_source']}, cached in {cache}"
    else:
        tz = parse_offset(os.environ.get("ACTIVITY_TZ_OFFSET", "+08:00"))
        end = dt.datetime.now(tz).date()
        start = end - dt.timedelta(days=364)
        token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
        if not token:
            raise SystemExit("error: GITHUB_TOKEN is not set")
        logins = [u for u in re.split(r"[,\s]+", os.environ.get("GITHUB_USERS", "BenjyLimmy")) if u]
        try:
            gh = github_days(logins, token, start, end, tz)
            gl_token = os.environ.get("GITLAB_TOKEN", "").strip()
            if gl_token:
                gl, gl_source = gitlab_events_days(gl_token, start, end, tz), "events API"
            else:
                user = os.environ.get("GITLAB_USER", "benjamin312")
                gl, gl_source = gitlab_public_days(user, start, end), f"public calendar of {user}"
        except SourceError as e:
            raise SystemExit(f"error: {e}; no SVG was written")
        if cache:
            Path(cache).write_text(json.dumps({
                "start": start.isoformat(), "end": end.isoformat(), "logins": logins, "gitlab_source": gl_source,
                "github": {d.isoformat(): n for d, n in sorted(gh.items())},
                "gitlab": {d.isoformat(): n for d, n in sorted(gl.items())}}, indent=1))

    counts = dict(gh)
    for d, n in gl.items():
        counts[d] = counts.get(d, 0) + n
    total = sum(counts.values())
    print(f"{start} to {end}: GitHub {sum(gh.values()):,} ({', '.join(logins)}), "
          f"GitLab {sum(gl.values()):,} ({gl_source}), total {total:,}")

    targets = {(stem, theme): ASSETS / f"{stem}-{theme}.svg" for stem in LAYOUTS for theme in PALETTE}
    before = previous_total(targets[("activity", "light")])
    if before and total < before / 2 and os.environ.get("ACTIVITY_ALLOW_DROP") != "1":
        raise SystemExit(f"error: total fell from {before:,} to {total:,}; a source probably came back "
                         "incomplete. No SVG was written. Set ACTIVITY_ALLOW_DROP=1 to accept it.")
    ASSETS.mkdir(exist_ok=True)
    level = level_fn(counts)
    rendered = {(stem, theme): render(theme, LAYOUTS[stem], counts, level, start, end, total)
                for stem, theme in targets}
    for key, svg in rendered.items():
        tmp = targets[key].with_suffix(".svg.tmp")
        tmp.write_text(svg, encoding="utf-8")
        os.replace(tmp, targets[key])
        print(f"wrote {targets[key]} ({len(svg.encode()):,} bytes)")


if __name__ == "__main__":
    main()
