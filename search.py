"""Cron job: find new matching jobs and send them with Apply / Skip buttons."""
import os
import re

import requests

from bot import allowed_ids, init_db, load_env, run

# Used when a person answers "all". (system, name from the careers page URL).
# These are examples. Replace them with your target companies.
DEFAULT_COMPANIES = [
    ("greenhouse", "figma"),
    ("ashby", "linear"),
    # ("lever", "company-name"),
]
LIMIT = 10  # most new jobs sent to one person per run


def get(url):
    response = requests.get(url, timeout=30)
    response.raise_for_status()
    return response.json()


def fetch(system, name):
    """Return (title, location, url) for each open job."""
    if system == "greenhouse":
        data = get(f"https://boards-api.greenhouse.io/v1/boards/{name}/jobs")
        return [(j["title"], (j.get("location") or {}).get("name") or "",
                 j["absolute_url"]) for j in data["jobs"]]
    if system in ("lever", "lever-eu"):
        host = "api.eu.lever.co" if system == "lever-eu" else "api.lever.co"
        data = get(f"https://{host}/v0/postings/{name}?mode=json")
        jobs = []
        for j in data:
            categories = j.get("categories") or {}
            # a job can be open in several cities
            places = [categories.get("location")] + (categories.get("allLocations") or [])
            places = ", ".join(dict.fromkeys(p for p in places if p))
            jobs.append((j["text"], places, j["hostedUrl"]))
        return jobs
    if system == "ashby":
        data = get(f"https://api.ashbyhq.com/posting-api/job-board/{name}")
        jobs = []
        for j in data["jobs"]:
            if not j.get("isListed", True):
                continue
            places = [j.get("location") or ""]
            places += [s.get("location") or "" for s in j.get("secondaryLocations") or []]
            jobs.append((j["title"], ", ".join(places), j["jobUrl"]))
        return jobs
    raise ValueError(f"unknown system: {system}")


def split(text):
    return [part.strip().lower() for part in text.split(",") if part.strip()]


def words(text):
    return set(re.findall(r"[a-z0-9+#]+", text.lower()))


def matches(title, location, roles, places):
    role_ok = any(words(role) <= words(title) for role in split(roles) if words(role))
    place_ok = any(place in location.lower() for place in split(places))
    return role_ok and place_ok


def send(user_id, rowid, company, title, location, url):
    token = os.environ["BOT_TOKEN"]
    buttons = [[{"text": "Apply", "callback_data": f"apply:{rowid}"},
                {"text": "Skip", "callback_data": f"skip:{rowid}"}]]
    try:
        response = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage", timeout=30,
            json={"chat_id": user_id,
                  "text": f"{title}\n{company} | {location}\n{url}",
                  "reply_markup": {"inline_keyboard": buttons}})
    except requests.RequestException as error:
        print(f"send failed: {type(error).__name__}")  # keeps the token out of logs
        return False
    if not response.ok:
        print(f"send failed: {response.status_code} {response.text}")
    return response.ok


def companies_for(choice):
    if choice == "all":
        return DEFAULT_COMPANIES
    return [tuple(item.split(":", 1)) for item in choice.split()]


def main():
    load_env()
    init_db()
    cache = {}  # each company is fetched once per run, however many people chose it

    allowed = allowed_ids()
    users = run("SELECT id, role, location, companies FROM users")
    for user_id, roles, places, choice in users:
        if user_id not in allowed:
            continue
        jobs = []
        for system, name in companies_for(choice):
            if (system, name) not in cache:
                try:
                    cache[system, name] = [(name, *job) for job in fetch(system, name)]
                except Exception as error:  # one bad company must not stop the run
                    print(f"{name}: {error}")
                    cache[system, name] = []
            jobs += cache[system, name]
        sent = 0
        for company, title, location, url in jobs:
            if sent >= LIMIT:
                break
            if not matches(title, location, roles, places):
                continue
            run("INSERT OR IGNORE INTO jobs(user_id, url, title, company) VALUES (?,?,?,?)",
                (user_id, url, title, company))
            rowid, status = run("SELECT rowid, status FROM jobs WHERE user_id=? AND url=?",
                                (user_id, url))[0]
            if status != "new":
                continue
            if send(user_id, rowid, company, title, location, url):
                run("UPDATE jobs SET status='sent' WHERE rowid=?", (rowid,))
                sent += 1
        print(f"user {user_id}: sent {sent}")


if __name__ == "__main__":
    main()
