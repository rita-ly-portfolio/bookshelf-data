#!/usr/bin/env python3
"""Keeps the "My Bookshelf" page in step with the public Goodreads shelves.

    python3 update.py                 reads Goodreads once and saves the list
    python3 update.py --alarm <url>   once a day: is the list on the website still fresh?

GitHub starts it twice an hour (.github/workflows/update.yml). It writes only into site/ next to this file, books.json and
covers/, and needs nothing but Python itself.

Where the books come from: the widget Goodreads offers for showing your shelves on your own website. It lists a
shelf in the order the books were first added to Goodreads, 100 books at a time, so this program
  - remembers when it first saw a book on a shelf ("since"): one that moves from Want to Read to Read comes first;
  - reads a long shelf from both ends (200 books) and remembers the ones in between.

books.json carries two moments: "synced", the last time Goodreads was read properly, new books or not (the page says "last
updated 12 minutes ago" from it), and "changed", the last time a book, a rating or a number was different.

Nothing is saved unless all three shelves were read properly: if Goodreads is away, the last saved books stay, and the next
try is half an hour later. No single failure turns a run red; only the alarm does, when the website's list is three days old.
The settings (whose shelves, which books to leave out but still count) come from the secret BOOKSHELF_SETTINGS,
or from settings.json on Rita's Mac. Without them nothing is changed, so a book left out can never slip through.
"""
import datetime
import hashlib
import html
import json
import os
import re
import struct
import sys
import time
import traceback
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
SITE = os.path.join(HERE, "site")
COVERS = os.path.join(SITE, "covers")
BOOKS = os.path.join(SITE, "books.json")
SHELVES = [("reading", "currently-reading"), ("want", "to-read"), ("read", "read")]
WIDGET = ("https://www.goodreads.com/review/custom_widget/%s.Books?cover_size=medium&num_books=100&order=%s&shelf=%s"
          "&show_author=1&show_cover=1&show_rating=1&show_title=1&sort=date_added&widget_id=%d")
FULL = 100                                  # the widget's own limit
PATIENCE = datetime.timedelta(days=3)       # how old the list on the website may get before the alarm
ALARM_HOUR = 2                              # the alarm looks once a day, at 2:00 world time = 9:00 in Phnom Penh
NOW = datetime.datetime.now(datetime.timezone.utc)


class Unavailable(Exception):
    """No proper answer this time. Nothing is changed; the next run tries again."""


class Refused(Unavailable):
    """A clear no (not found, not allowed, "are you a robot?"): asking again at once is of no use."""


def stamp(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def say(words):
    """A line in the run's log; on GitHub it also shows as a yellow note on the run."""
    print(("::warning::" if os.environ.get("GITHUB_ACTIONS") else "") + words)


# ---------------------------------------------------------------- reading Goodreads

def get(url, tries=3):
    for n in range(tries):
        if n:
            time.sleep(4 * n)
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (compatible; bookshelf-widget)"})
            with urllib.request.urlopen(req, timeout=40) as r:
                if r.status != 200:
                    raise Refused("answer %d" % r.status)
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code < 500 and e.code not in (408, 429):
                raise Refused("answer %d" % e.code)
        except OSError:
            pass
    raise Unavailable("no answer")


def text(fragment):
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", "", fragment))).strip()


def parse(js, user, shelf):
    """The widget is a line of JavaScript holding HTML. Returns its books, or raises Unavailable."""
    m = re.search(r"var widget_code = '(.*?)'\s*\n", js, re.S)
    if not m:
        raise Unavailable("not a widget")
    page = re.sub(r"\\(.)", lambda c: "\n" if c.group(1) == "n" else c.group(1), m.group(1))
    if not re.search(r"/review/list/%s[^\"]*[?&;]shelf=%s[&\"]" % (user, shelf), page):
        raise Unavailable("not the shelf that was asked for")
    books = []
    for part in re.split(r'class="gr_custom_each_container_\d+"', page)[1:]:
        review = re.search(r"/review/show/(\d+)", part)
        cover = re.search(r'<img alt="(.*?)" border="0" src="([^"]+)"', part, re.S)
        if not review or not cover:
            raise Unavailable("the widget has changed")
        author = re.search(r'class="gr_custom_author_\d+">(.*?)</div>', part, re.S)
        title, src = text(cover.group(1)), html.unescape(cover.group(2))
        pic = re.search(r"/books/(\d+)[a-z]?/(\d+)\.", src)
        books.append({
            "review": review.group(1),
            "key": pic.group(2) if pic else "t" + hashlib.sha1(title.encode()).hexdigest()[:10],
            "title": title,
            "author": re.sub(r"^by ", "", text(author.group(1))) if author else "",
            "stars": len(re.findall(r"red_star_active", part)),
            "src": src if pic else None,
            "made": pic.group(1) if pic else None,
        })
    return books


numbers = iter(range(int(time.time()) * 10, 10 ** 12))


def read_shelf(user, shelf):
    """All the books of a shelf, the newest first. Every question carries its own number (widget_id): Goodreads keeps
    its answers by that number alone, and would otherwise send an old answer, or another shelf's, again."""
    def ask(order):
        time.sleep(1)
        return parse(get(WIDGET % (user, order, shelf, next(numbers))).decode("utf-8", "replace"), user, shelf)
    books = ask("d")
    if len(books) >= FULL:
        have = {b["review"] for b in books}
        books += [b for b in reversed(ask("a")) if b["review"] not in have]
    return books


def read_surely(user, name, shelf, had):
    """One shelf, believed only when it makes sense. It may lose many books at once because Rita tidied it, or because
    Goodreads has a bad moment: then it is read again a minute later and must say the same. Read and Want to Read are
    never believed to be empty when there were more than a few books on them."""
    books = read_shelf(user, shelf)
    if len(books) * 2 >= min(had, 2 * FULL):
        return books
    if not books and name != "reading" and had > 4:
        raise Unavailable("the %s shelf came back empty" % name)
    time.sleep(60)
    if [b["review"] for b in read_shelf(user, shelf)] != [b["review"] for b in books]:
        raise Unavailable("the %s shelf looks incomplete" % name)
    return books


# ---------------------------------------------------------------- covers

def size(data):
    """Width and height of a JPEG or PNG, or None when it is not a proper picture."""
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return struct.unpack(">II", data[16:24])
    if data[:2] != b"\xff\xd8":
        return None
    i = 2
    while i + 9 < len(data):
        if data[i] != 0xFF:
            i += 1
            continue
        mark = data[i + 1]
        if mark in (0xC0, 0xC1, 0xC2, 0xC3):
            h, w = struct.unpack(">HH", data[i + 5:i + 9])
            return w, h
        if mark == 0xFF or mark == 0x01 or 0xD0 <= mark <= 0xD8:
            i += 1 if mark == 0xFF else 2
            continue
        i += 2 + struct.unpack(">H", data[i + 2:i + 4])[0]
    return None


def fetch_cover(book, old, day):
    """The sharpest cover Goodreads has, saved in covers/. Returns (cover, asked): cover = {file, w, h}, or None (the page
    then shows a title card); asked = today when Goodreads clearly has no such picture, so it is asked again only tomorrow."""
    if not book["src"]:
        return None, None
    last = old.get("cover") if old else None
    start = "%s-%s." % (book["key"], book["made"])
    if last and last["file"].startswith(start) and os.path.exists(os.path.join(COVERS, last["file"])):
        return last, None
    if old and old.get("asked") == day:
        return last, day
    plain = re.sub(r"\._[A-Z0-9_,]+_(?=\.\w+$)", "", book["src"])
    original = re.sub(r"/(\d+)[a-z]/", r"/\1i/", plain)               # "i" = the picture as it was uploaded
    sized = re.sub(r"(?=\.\w+$)", "._SY640_QL95_", original)          # 640px high at most, never enlarged
    clear = True
    for url in (sized, original, plain):
        try:
            data = get(url, tries=2)
        except Unavailable as e:
            clear = clear and isinstance(e, Refused)
            continue
        wh = size(data)
        if wh and wh[0] > 60 and wh[1] > 90:
            name = start + ("png" if data[:4] == b"\x89PNG" else "jpg")
            with open(os.path.join(COVERS, name), "wb") as f:
                f.write(data)
            return {"file": name, "w": wh[0], "h": wh[1]}, None
    return last, day if clear else None


# ---------------------------------------------------------------- the list

def hidden(book, hide):
    return any(book["review"] == str(h.get("review")) or book["key"] == str(h.get("book")) or book["title"] == h.get("title") for h in hide)


def build(found, before, hide, cover=fetch_cover, now=NOW):
    """found = {"reading": [...], ...} fresh from Goodreads; before = the last saved books.json (or {})."""
    day = stamp(now)[:10]
    out = {"synced": stamp(now), "changed": stamp(now), "counts": {}, "books": {}}
    known = {b["key"]: b for rows in before.get("books", {}).values() for b in rows}       # a book keeps its cover when it changes shelf
    for name, _ in SHELVES:
        fresh, last = found[name], before.get("books", {}).get(name)
        left_out = sum(hidden(b, hide) for b in fresh)
        was_out = before["counts"][name] - len(last) if last is not None else 0
        by_key = {b["key"]: b for b in last or []}
        by_title = {b["title"]: b for b in last or []}
        rows = []
        for b in fresh:
            if hidden(b, hide):
                continue
            old = by_key.get(b["key"]) or by_title.get(b["title"])
            if old:
                since = old.get("since")
            else:
                since = stamp(now) if last is not None else None              # the very first reading: Goodreads' own order
            pic, asked = cover(b, old or known.get(b["key"]), day)
            row = {"key": b["key"], "title": b["title"], "author": b["author"], "stars": b["stars"], "since": since, "cover": pic}
            if asked:
                row["asked"] = asked
            rows.append(row)
        if len(fresh) >= 2 * FULL:                # a very long shelf: the books in the middle are not listed, but they are still there
            here = {r["key"] for r in rows} | {r["title"] for r in rows}
            elsewhere = {b["key"] for other, _ in SHELVES if other != name for b in found[other]}
            rows += [b for b in last or [] if b["key"] not in here and b["title"] not in here and b["key"] not in elsewhere
                     and not hidden(dict(b, review=""), hide)]
            left_out = max(left_out, was_out)
        rows.sort(key=lambda r: r["since"] or "", reverse=True)               # what came last stands first; otherwise Goodreads' order
        out["books"][name] = rows
        out["counts"][name] = len(rows) + left_out
    if before and visible(out) == visible(before):
        out["changed"] = before["changed"]
    return out


def visible(d):
    """What a visitor can see of a list."""
    return d["counts"], {n: [[b[k] for k in ("key", "title", "author", "stars", "cover")] for b in rows] for n, rows in d["books"].items()}


def load_settings():
    raw = os.environ.get("BOOKSHELF_SETTINGS", "").strip()
    if not raw and os.path.exists(os.path.join(HERE, "settings.json")):
        with open(os.path.join(HERE, "settings.json"), encoding="utf-8") as f:
            raw = f.read()
    if not raw:
        raise Unavailable("the settings are missing")
    s = json.loads(raw)
    if not re.fullmatch(r"\d+", str(s["user"])) or not isinstance(s["hide"], list):
        raise Unavailable("the settings are not complete")
    return str(s["user"]), s["hide"]


def report(fresh, keep):
    """Tells the rest of the run what to do: fresh = put this list online; keep = also save it in the project."""
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as f:
            f.write("fresh=%s\nkeep=%s\n" % ("yes" if fresh else "no", "yes" if keep else "no"))


def main():
    os.makedirs(COVERS, exist_ok=True)
    before = {}
    if os.path.exists(BOOKS):
        with open(BOOKS, encoding="utf-8") as f:
            before = json.load(f)
    try:
        user, hide = load_settings()
        found = {name: read_surely(user, name, shelf, before.get("counts", {}).get(name, 0)) for name, shelf in SHELVES}
        out = build(found, before, hide)
    except Unavailable as e:
        say("Goodreads could not be read this time (%s). The last saved books stay as they are." % e)
        return report(False, False)
    tmp = BOOKS + ".new"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
        f.write("\n")
    os.replace(tmp, BOOKS)
    used = {b["cover"]["file"] for rows in out["books"].values() for b in rows if b["cover"]}
    for name in os.listdir(COVERS):
        if name not in used:
            os.remove(os.path.join(COVERS, name))
    new = not before or out["changed"] != before["changed"]
    # Saved in the project when something is new, and once a day anyway: GitHub stops the schedule of a project in which
    # nothing has happened for 60 days.
    report(True, new or before["synced"][:10] != out["synced"][:10])
    print("%s: reading %d, read %d, want to read %d." % ("Something new" if new else "Nothing new",
                                                       out["counts"]["reading"], out["counts"]["read"], out["counts"]["want"]))


def alarm(url):
    """The one thing that may turn a run red, so that GitHub sends an email: the list on the website is more than three days
    old, whatever the reason. It looks once a day, and whenever a run is started by hand."""
    if os.environ.get("GITHUB_EVENT_NAME") == "schedule" and NOW.hour != ALARM_HOUR:
        return
    for n in range(8):
        try:
            synced = json.loads(get("%s?%d" % (url, time.time())))["synced"]
            break
        except (Unavailable, ValueError, KeyError):
            time.sleep(15)
    else:
        sys.exit("The list cannot be found on the website.")
    age = NOW - datetime.datetime.strptime(synced, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)
    if age > PATIENCE:
        sys.exit("The list on the website is %d days old: the bookshelf is no longer following Goodreads." % age.days)
    print("The list on the website is fresh.")


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--alarm":
        alarm(sys.argv[2])
    else:
        try:
            main()
        except Exception:                       # a surprise: leave everything as it is, say so, and try again next time
            traceback.print_exc()
            say("Something unexpected happened. The last saved books stay as they are.")
            report(False, False)
