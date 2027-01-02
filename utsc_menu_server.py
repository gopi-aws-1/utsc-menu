#!/usr/bin/env python3
"""Harmony Commons menu synchronizer and digital-signage web server.

No demonstration dishes are served. A meal is published only when the source
page's date and selected meal period can be verified. Failure is visible through
sync_status.json and /api/health; old data is never relabeled as a new meal.

Local: python utsc_menu_server.py
One-shot (GitHub Actions): python utsc_menu_server.py --once
Diagnostics: python utsc_menu_server.py --once --debug
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, time as clocktime
import http.server
import json
import logging
import os
from pathlib import Path
import re
import socketserver
import threading
import time
from zoneinfo import ZoneInfo

TARGET_URL = os.getenv(
    "MENU_SOURCE_URL", "https://torontosc.mydininghub.ca/en/location/harmony-commons-dining-hall"
)
TORONTO = ZoneInfo("America/Toronto")
BASE_DIR = Path(__file__).resolve().parent
JSON_PATH = BASE_DIR / "menu_data.json"
STATUS_PATH = BASE_DIR / "sync_status.json"
SNAPSHOT_PATH = BASE_DIR / "live_menu_snapshot.png"
DEBUG_PATH = BASE_DIR / "menu_debug.html"
PORT = int(os.getenv("PORT", "8080"))
REFRESH_SECONDS = max(60, int(os.getenv("REFRESH_SECONDS", "120")))

# Displayed meal windows for Harmony Commons (confirm when operational hours change).
# Staff can override times through environment variables when dining hours change.
MEAL_WINDOWS = (
    ("Breakfast", os.getenv("BREAKFAST_START", "09:00"), os.getenv("BREAKFAST_END", "11:30")),
    ("Lunch", os.getenv("LUNCH_START", "11:30"), os.getenv("LUNCH_END", "16:00")),
    ("Dinner", os.getenv("DINNER_START", "16:00"), os.getenv("DINNER_END", "21:00")),
)
COLORS = ("#3b82f6", "#f59e0b", "#ef4444", "#10b981", "#8b5cf6", "#ec4899", "#06b6d4")
log = logging.getLogger("utsc-menu")
_update_lock = threading.Lock()


def now_toronto() -> datetime:
    return datetime.now(TORONTO)


def meal_period(now: datetime) -> str:
    local = now.astimezone(TORONTO).time()
    for name, start, end in MEAL_WINDOWS:
        if clocktime.fromisoformat(start) <= local < clocktime.fromisoformat(end):
            return name
    return "Closed"


def next_boundary(now: datetime) -> datetime:
    today = now.astimezone(TORONTO).date()
    values = {x for _, start, end in MEAL_WINDOWS for x in (start, end)}
    future = []
    for days in (0, 1):
        for value in values:
            dt = datetime.combine(today + timedelta(days=days), clocktime.fromisoformat(value), TORONTO)
            if dt > now:
                future.append(dt)
    return min(future)


def write_json_atomic(path: Path, data: dict) -> None:
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(temp, path)


def read_json(path: Path) -> dict | None:
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
        return obj if isinstance(obj, dict) else None
    except (ValueError, OSError):
        return None


def public_status() -> dict:
    current = now_toronto()
    period = meal_period(current)
    data = read_json(JSON_PATH)
    status = read_json(STATUS_PATH) or {}
    valid = bool(data and data.get("stations") and data.get("menuDate")
                 and data.get("verifiedSource") is True)
    age = None
    if valid:
        try:
            then = datetime.fromisoformat(data["fetchedAt"])
            age = int((current - then).total_seconds())
            valid = -120 <= age <= 36 * 3600  # Mark delayed instead of inventing current data.
        except (KeyError, ValueError, TypeError):
            valid = False
    return {
        "status": ("live" if valid and age is not None and age <= 900
                   else "delayed" if valid else "unavailable"),
        "mealPeriod": (data or {}).get("mealPeriod"),
        "menuDate": (data or {}).get("menuDate"),
        "serviceWindow": period,
        "checkedAt": current.isoformat(),
        "lastSuccessfulFetch": (data or {}).get("fetchedAt"),
        "ageSeconds": age,
        "lastAttempt": status.get("lastAttempt"),
        "lastError": status.get("lastError"),
    }


def mark_attempt(success: bool, error: str = "", fetched_at: str | None = None) -> None:
    now = now_toronto().isoformat()
    last = read_json(STATUS_PATH) or {}
    write_json_atomic(STATUS_PATH, {
        "lastAttempt": now,
        "lastSuccessfulFetch": (fetched_at or last.get("lastSuccessfulFetch")) if success else last.get("lastSuccessfulFetch"),
        "lastError": "" if success else error[:400],
        "success": success,
    })


# Source-page inspection is purposely specific about evidence. Clicking a tab and
# parsing an unrelated paragraph must NEVER produce a purportedly live menu.
MEAL_CONTROLS = "button, [role=tab], [role=button], select, a[href], input[type=radio], label"
EXTRACT_JS = r"""() => {
  const clean = s => (s || '').replace(/\s+/g, ' ').trim();
  const result = [];
  const normalize = s => clean(s).toLowerCase();
  const push = (name, items) => {
    name = clean(name);
    if (!name || !items.length || result.some(x => normalize(x.name) === normalize(name))) return;
    result.push({name, items});
  };
  const parseRecipe = node => {
    const h = node.querySelector('h4');
    if (!h) return null;
    const name = clean(h.textContent);
    if (!name || name.length > 110) return null;
    const calorieText = clean(node.textContent);
    const match = calorieText.match(/(?:^|[^0-9])(\d{1,4})\s*(?:Calories|kcal|Cal)(?=\s|$|Add\b)/i);
    return {name, cal: match ? match[1] + ' Cal' : ''};
  };
  const printed = document.querySelector('.print-menu-container .print-menu table');
  if (printed) {
    let name = '', items = [];
    for (const tr of printed.querySelectorAll('tbody > tr')) {
      const heading = tr.querySelector('td[data-focus-heading]');
      if (heading) { push(name, items); name=clean(heading.textContent); items=[]; }
      else if (name) for (const recipe of tr.querySelectorAll('[role="group"][aria-label="Recipe"]')) {
        const item=parseRecipe(recipe);
        if (item && !items.some(x=>normalize(x.name)===normalize(item.name))) items.push(item);
      }
    }
    push(name,items);
  }
  // Source's printable list has all dishes. Its visible cards contain optional
  // published ingredient *summaries* and dietary/marketing highlight labels.
  // Never infer absent ingredients or certifications.
  for (const section of document.querySelectorAll('section[data-scroll-section]')) {
    const h = section.querySelector('h3[data-focus-heading]');
    if (!h) continue;
    const stationName=clean(h.textContent);
    let station=result.find(x=>normalize(x.name)===normalize(stationName));
    if(!station){ station={name:stationName,items:[]}; result.push(station); }
    for (const card of section.querySelectorAll('li.row-span-2')) {
      const node=card.querySelector('[role="group"][aria-label="Recipe"]');
      if(!node)continue;
      const fromCard=parseRecipe(node);
      if(!fromCard)continue;
      let item=station.items.find(x=>normalize(x.name)===normalize(fromCard.name));
      if(!item){item=fromCard;station.items.push(item);} else if(!item.cal && fromCard.cal)item.cal=fromCard.cal;
      const ingredients = node.querySelector('p.mt-2xs.text-sm.text-type-secondary');
      if(ingredients){const summary=clean(ingredients.textContent);if(summary && summary.length<=550)item.ingredients=summary;}
      const labels=[];
      for (const li of card.querySelectorAll('div.border-t ul > li')) {
        const span=li.querySelector('span');
        if(!span)continue;
        const label=clean(span.textContent);
        if(label && label.length<=45 && !labels.includes(label))labels.push(label);
      }
      if(labels.length)item.dietary=labels;
      const servingButtons=[];
      for(const button of node.querySelectorAll('button[aria-pressed]')){
        const label=clean(button.textContent);
        if(/^(\d+(?:\.\d+)?)\s*(gram|grams|g|oz|ml|each)$/i.test(label)){
          servingButtons.push(label);
          if(button.getAttribute('aria-pressed')==='true')item.serving=label;
        }
      }
      for(const input of node.querySelectorAll('[role="radiogroup"] input[type="radio"]')){
        const label=clean(input.getAttribute('label') || (input.closest('label') || {}).textContent);
        if(!label || label.length > 50)continue;
        if(servingButtons.indexOf(label)===-1)servingButtons.push(label);
        if(input.checked || input.getAttribute('aria-checked')==='true')item.serving=label;
      }
      if(servingButtons.length)item.servingOptions=servingButtons;
    }
  }
  // Source print menu represents each serving size as a separate row,
  // whereas the visual recipe card represents one recipe with variants.
  // Merge only when a source-visible parent recipe was actually found.
  for(const station of result){
    const remove=[];
    for(const item of station.items){
      const m=item.name.match(/^(.*?)\s+\((\d+(?:\.\d+)?\s*(?:gram|grams|g|oz|ml|each))\)$/i);
      if(!m)continue;
      const main=station.items.find(x=>normalize(x.name)===normalize(m[1]));
      if(!main || main===item)continue;
      if(!main.servingCalories)main.servingCalories=[];
      main.servingCalories.push({serving:m[2],cal:item.cal});
      remove.push(item);
    }
    if(remove.length){
      station.items=station.items.filter(i=>remove.indexOf(i)===-1);
      for(const item of station.items){
        if(item.servingCalories && item.servingCalories.length){
          item.servingCalories.sort((a,b)=>parseFloat(a.serving)-parseFloat(b.serving));
          const selected=item.servingCalories.find(v=>normalize(v.serving)===normalize(item.serving || ''));
          if(selected && selected.cal)item.cal=selected.cal;
        }
      }
    }
  }
  return result.filter(x=>x.items.length);
}"""

def assert_today_in_source(frame, today: datetime, today_clicked: bool = False) -> None:
    """Verify source menu date and selected meal, without relying on brittle heading CSS.

    MyDiningHub's calendar heading may be missing, zero-padded or lag its
    printable menu after a date rollover. The printable title supplies an
    explicit weekday/month/day and the meal selector corroborates its period.
    A title for any other date fails closed, even if the heading looks right.
    """
    title = frame.locator(".print-menu-container h1")
    if not title.count():
        raise RuntimeError("MyDiningHub dated print menu title unavailable")
    text = re.sub(r"\s+", " ", title.first.inner_text()).strip()
    match = re.fullmatch(
        r"Daily Menu\s+(Breakfast|Lunch|Dinner)\s*-\s*([A-Za-z]{3})\s+(\d{1,2})/(\d{1,2})",
        text, re.I
    )
    if not match:
        raise RuntimeError(f"MyDiningHub title cannot verify date: {text!r}")
    period, weekday, month, day = match.groups()
    expected = today.astimezone(TORONTO).date()
    if (int(month), int(day), weekday.casefold()) != (
        expected.month, expected.day, expected.strftime("%a").casefold()
    ):
        raise RuntimeError(f"Source menu title {text!r} does not match {expected}")
    if not source_meal_selected(frame, period.title()):
        raise RuntimeError("MyDiningHub menu title and meal selector disagree")
    # Print title and live meal selector are authoritative. Calendar headings
    # are only diagnostic: their format can change or they can roll over early.
    headings = frame.locator('h2[class*="text-heading-4"]')
    visible = [h.inner_text().strip()
               for h in (headings.nth(i) for i in range(headings.count()))
               if h.is_visible()]
    log.info("Verified dated menu title=%r; visible calendar headings=%r", text, visible)

def selected_source_menu(frame, reference: datetime) -> tuple[str, datetime]:
    """Use the selected MyDiningHub menu and date, with independent verification."""
    controls = frame.locator('button[data-testid="selectButton"]')
    period = None
    for i in range(min(8, controls.count())):
        button = controls.nth(i)
        if button.is_visible():
            match = re.fullmatch(r"Meal:\s*(Breakfast|Lunch|Dinner)",
                                 re.sub(r"\s+", " ", button.inner_text()).strip(), re.I)
            if match:
                period = match.group(1).title()
                break
    if not period or not source_meal_selected(frame, period):
        raise RuntimeError("Source meal selection cannot be verified")
    title = frame.locator(".print-menu-container h1")
    if not title.count():
        raise RuntimeError("MyDiningHub print menu title was not found")
    text = re.sub(r"\s+", " ", title.first.inner_text()).strip()
    match = re.fullmatch(
        r"Daily Menu\s+" + re.escape(period) + r"\s*-\s*([A-Za-z]{3})\s+(\d{1,2})/(\d{1,2})",
        text, re.I)
    if not match:
        raise RuntimeError("Source menu title does not confirm a date")
    weekday, month, day = match.groups()
    try:
        candidates = [datetime(y, int(month), int(day), tzinfo=TORONTO)
                      for y in (reference.year - 1, reference.year, reference.year + 1)]
    except ValueError as exc:
        raise RuntimeError("Invalid date on MyDiningHub menu") from exc
    selected = min(candidates, key=lambda d: abs((d.date() - reference.date()).days))
    if abs((selected.date() - reference.date()).days) > 7:
        raise RuntimeError("Source-selected date is unexpectedly distant")
    if selected.strftime("%a").lower() != weekday.lower():
        raise RuntimeError("Source weekday and date disagree")
    # MyDiningHub may render the day with a leading zero (e.g. Dec 02),
    # while Python's date formatting produces an unpadded day (Dec 2).
    # Compare the date components rather than requiring identical formatting.
    headings = frame.locator('h2[class*="text-heading-4"]')
    visible_headings = [
        h.inner_text().strip()
        for h in (headings.nth(i) for i in range(headings.count()))
        if h.is_visible()
    ]
    heading_matches = any(
        re.fullmatch(
            rf"{re.escape(selected.strftime('%a'))},\s*{re.escape(selected.strftime('%b'))}\s+0?{selected.day}",
            heading,
            re.I,
        )
        for heading in visible_headings
    )
    if not heading_matches:
        # MyDiningHub can roll its calendar forward before Toronto midnight
        # while its printed menu is still today's final meal. Accept only
        # that exact one-day-ahead rollover during local evening hours.
        tomorrow = selected + timedelta(days=1)
        next_heading = f"{tomorrow.strftime('%a, %b')} {tomorrow.day}"
        evening_rollover = (
            selected.date() == reference.date()
            and reference.hour >= 20
            and next_heading in visible_headings
        )
        if not evening_rollover:
            raise RuntimeError(
                "Selected date heading conflicts with source menu title: "
                f"title={text!r}, headings={visible_headings!r}"
            )
        log.warning("MyDiningHub calendar rolled to tomorrow; verified current-day print menu %s", text)
    return period, selected

def choose_today(frame) -> bool:
    """Site defaults to today. Validation uses the selected visible date heading."""
    return False


def source_meal_selected(frame, period: str) -> bool:
    """Check the website's meal dropdown AND the matching rendered menu title."""
    controls = frame.locator('button[data-testid="selectButton"]')
    matching_control = False
    for i in range(min(8, controls.count())):
        control = controls.nth(i)
        if not control.is_visible():
            continue
        label = re.sub(r"\s+", " ", control.inner_text()).strip()
        if re.fullmatch(r"Meal:\s*" + re.escape(period), label, flags=re.I):
            matching_control = True
            break
    if not matching_control:
        return False
    title = frame.locator('.print-menu-container h1')
    if not title.count():
        return False
    title_text = re.sub(r"\s+", " ", title.first.inner_text()).strip()
    return bool(re.match(r"Daily Menu\s+" + re.escape(period) + r"\s*-", title_text, re.I))


def choose_meal(frame, period: str) -> bool:
    """Use the site's actual custom listbox, rather than unrelated hours links."""
    if source_meal_selected(frame, period):
        return True
    controls = frame.locator('button[data-testid="selectButton"]')
    for i in range(min(8, controls.count())):
        control = controls.nth(i)
        if not control.is_visible() or 'Meal:' not in control.inner_text():
            continue
        control.click(timeout=5000)
        # DXP uses a custom accessible listbox opened by the 'Meal:' button.
        options = frame.get_by_role('option', name=re.compile(r"^\s*" + re.escape(period) + r"\s*$", re.I))
        if options.count():
            options.first.click(timeout=5000)
        else:
            # Support alternative implementations that expose the option as text.
            menu = frame.locator('[role="listbox"]')
            if not menu.count():
                return False
            match = menu.get_by_text(period, exact=True)
            if not match.count():
                return False
            match.first.click(timeout=5000)
        for _ in range(15):
            frame.wait_for_timeout(500)
            if source_meal_selected(frame, period):
                return True
        return False
    return False


def pull_from_playwright(debug: bool = False, inspect_period: str | None = None, inspect_day_offset: int = 0) -> dict:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise RuntimeError("Playwright missing. Install dependencies in requirements.txt") from exc

    started = now_toronto()
    period = inspect_period or meal_period(started)
    # MyDiningHub does not expose the meal selector outside service hours.
    # Treat this as an expected no-service window, not a scraper failure.
    # The next scheduled run during Breakfast/Lunch/Dinner will fetch the live menu.
    if period == "Closed" and not inspect_period:
        log.info("Harmony Commons is outside its published service windows; skipping source scrape")
        return {"closed": True, "checkedAt": started.isoformat()}
    target_date = started + timedelta(days=inspect_day_offset)
    with sync_playwright() as p:
        options = {"headless": True}
        # Works with 'playwright install chromium' and with Linux system Chromium.
        executable = os.getenv("CHROMIUM_PATH")
        if executable:
            options["executable_path"] = executable
        browser = p.chromium.launch(**options)
        try:
            context = browser.new_context(
                viewport={"width": 1600, "height": 1000},
                timezone_id="America/Toronto", locale="en-CA",
                service_workers="block",
            )
            page = context.new_page()
            page.goto(TARGET_URL, wait_until="domcontentloaded", timeout=60000)
            page.wait_for_timeout(2500)
            frames = [page.main_frame] + [f for f in page.frames if f != page.main_frame]
            errors = []
            for frame in frames:
                try:
                    if period == "Closed":
                        # Follow the actual selected source meal, even after hours.
                        selected_period, selected_date = selected_source_menu(frame, started)
                    else:
                        today_clicked = choose_today(frame)
                        assert_today_in_source(frame, target_date, today_clicked)
                        if not choose_meal(frame, period):
                            errors.append("MyDiningHub did not verify the selected '" + period + "' menu")
                            continue
                        assert_today_in_source(frame, target_date)
                        selected_period, selected_date = period, target_date
                    # Make all available recipe cards visible so ingredient
                    # summaries and source dietary highlights can be captured.
                    # The print table still supplies the complete dish inventory.
                    for _ in range(40):
                        more = frame.locator('button[aria-label^="View more"]')
                        if not more.count():
                            break
                        try:
                            more.first.click(timeout=2500)
                            frame.wait_for_timeout(180)
                        except Exception as exc:
                            log.warning("Unable to expand additional menu cards: %s", exc)
                            break
                    stations = frame.evaluate(EXTRACT_JS)
                    if inspect_period and debug:
                        (BASE_DIR / "menu_inspect_source.html").write_text(frame.content(), encoding="utf-8")
                    total = sum(len(s["items"]) for s in stations)
                    if not stations or total < 2:
                        errors.append(f"Menu '{period}' selector found, but no reliable food items ({total})")
                        continue
                    # Don't publish data if the meal changed during a long scrape.
                    completed = now_toronto()
                    if completed.date() != started.date() or (not inspect_period and meal_period(completed) != period):
                        raise RuntimeError("Meal changed during fetch; retry next cycle")
                    # Always publish Home first and Vegan second for every day/meal.
                    # Preserve the existing relative order of all other stations.
                    def station_priority(station):
                        name = " ".join(str(station.get("name", "")).split()).casefold()
                        if name == "home":
                            return 0
                        if name == "vegan":
                            return 1
                        return 2

                    stations.sort(key=station_priority)
                    for n, station in enumerate(stations):
                        station["accent"] = COLORS[n % len(COLORS)]
                    page.screenshot(path=str(SNAPSHOT_PATH), full_page=True)
                    return {
                        "schemaVersion": 2,
                        "dateLabel": selected_date.strftime("%a, %b %d, %Y"),
                        "menuDate": selected_date.date().isoformat(),
                        "mealPeriod": selected_period,
                        "fetchedAt": completed.isoformat(),
                        "fetchedAtEpochMs": int(completed.timestamp() * 1000),
                        "verifiedSource": True,
                        "locationName": "Harmony Commons Dining Hall",
                        "sourceUrl": TARGET_URL,
                        "stations": stations,
                    }
                except Exception as exc:
                    errors.append(f"Frame {frame.url[:130]}: {str(exc)[:180]}")
            if debug:
                DEBUG_PATH.write_text(page.content(), encoding="utf-8")
                diagnostics = []
                for n, frame in enumerate(frames):
                    try:
                        (BASE_DIR / f"menu_debug_frame_{n}.html").write_text(frame.content(), encoding="utf-8")
                        diagnostics.append({"frame":n,"url":frame.url,
                            "controls":frame.locator("button,[role=tab],select,input[type=date]").all_inner_texts()[:120]})
                    except Exception as exc:
                        diagnostics.append({"frame":n,"error":str(exc)})
                write_json_atomic(BASE_DIR / "menu_debug_diagnostics.json", {"frames": diagnostics, "errors": errors})
                try:
                    page.screenshot(path=str(BASE_DIR / "menu_debug.png"), full_page=True)
                except Exception:
                    pass
            raise RuntimeError("; ".join(errors[:5]) or "No rendered menu located")
        finally:
            browser.close()


def sync_once(debug: bool = False) -> bool:
    if not _update_lock.acquire(blocking=False):
        return False
    try:
        try:
            payload = pull_from_playwright(debug)
            if payload.get("closed"):
                mark_attempt(True)
                return True
            write_json_atomic(JSON_PATH, payload)
            mark_attempt(True, fetched_at=payload["fetchedAt"])
            log.info("Published %s: %s stations, %s dishes", payload["mealPeriod"],
                     len(payload["stations"]), sum(len(s["items"]) for s in payload["stations"]))
            return True
        except Exception as exc:
            message = str(exc)
            log.error("Fetch unsuccessful: %s", message)
            mark_attempt(False, error=message)
            return False
    finally:
        _update_lock.release()


def refresh_forever(debug: bool = False) -> None:
    """Resync on interval and immediately after each meal boundary."""
    previous_period = None
    last_attempt = 0.0
    while True:
        current = now_toronto()
        period = meal_period(current)
        if period != previous_period or time.monotonic() - last_attempt >= REFRESH_SECONDS:
            previous_period = period
            last_attempt = time.monotonic()
            sync_once(debug=debug)
        # Wake close to boundaries even if the regular refresh is relatively slow.
        remaining = (next_boundary(current) - current).total_seconds()
        time.sleep(max(0.4, min(15, remaining + 0.2)))


class MenuHandler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(BASE_DIR), **kwargs)

    def end_headers(self):
        self.send_header("Cache-Control", "no-store, max-age=0, must-revalidate")
        self.send_header("X-Content-Type-Options", "nosniff")
        super().end_headers()

    def send_json(self, obj, code=200):
        output = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(output)))
        self.end_headers()
        self.wfile.write(output)

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path in ("/api/health", "/api/status"):
            return self.send_json(public_status())
        if path == "/api/menu":
            status = public_status()
            data = read_json(JSON_PATH)
            if status["status"] not in ("live", "delayed"):
                return self.send_json({"status": status, "stations": []}, 503)
            return self.send_json({**data, "status": status})
        if path == "/":
            self.path = "/index.html"
        elif path == "/snapshot":
            # Snapshot must be viewed as an audit image, not a guaranteed current menu.
            self.send_response(302)
            self.send_header("Location", "/live_menu_snapshot.png")
            self.end_headers()
            return
        elif path not in ("/index.html", "/menu_data.json", "/sync_status.json", "/live_menu_snapshot.png"):
            self.send_error(404, "Unknown path")
            return
        return super().do_GET()


class ThreadingServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main() -> int:
    parser = argparse.ArgumentParser(description="UTSC live menu synchronizer")
    parser.add_argument("--once", action="store_true", help="Fetch once for GitHub Pages workflow")
    parser.add_argument("--debug", action="store_true", help="Save debug HTML/screenshot if source structure is unrecognized")
    parser.add_argument("--inspect-meal", choices=("Breakfast", "Lunch", "Dinner"),
                        help="Non-publishing metadata inspection of a selected meal for QA")
    parser.add_argument("--inspect-day-offset", type=int, choices=(0, 1), default=0,
                        help="Inspect today or tomorrow without publishing")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if args.inspect_meal:
        # Test the menu selector and metadata extraction without changing
        # menu_data.json or the trusted live-update timestamp.
        try:
            result = pull_from_playwright(debug=args.debug, inspect_period=args.inspect_meal,
                                          inspect_day_offset=args.inspect_day_offset)
            if result.get("closed") or not result.get("stations"):
                raise RuntimeError("No menu available for metadata inspection")
            stations = result["stations"]
            dishes = [item for station in stations for item in station["items"]]
            coverage = {
                "mealPeriod": args.inspect_meal,
                "inspectedDate": (now_toronto() + timedelta(days=args.inspect_day_offset)).date().isoformat(),
                "stations": len(stations),
                "items": len(dishes),
                "withCalories": sum(bool(x.get("cal")) for x in dishes),
                "withIngredientSummaries": sum(bool(x.get("ingredients")) for x in dishes),
                "withDietaryHighlights": sum(bool(x.get("dietary")) for x in dishes),
                "source": TARGET_URL,
                "sample": [
                    {"name": x.get("name"), "ingredients": x.get("ingredients", ""),
                     "dietary": x.get("dietary", []), "cal": x.get("cal", "")}
                    for x in dishes if x.get("ingredients")
                ][:8],
            }
            write_json_atomic(BASE_DIR / "menu_inspection.json", coverage)
            log.info("SOURCE METADATA INSPECTION: %s", json.dumps(coverage))
            return 0
        except Exception as exc:
            log.error("SOURCE INSPECTION FAILED (production untouched): %s", exc)
            return 1
    if args.once:
        return 0 if sync_once(debug=args.debug) else 1
    thread = threading.Thread(target=refresh_forever, kwargs={"debug": args.debug}, daemon=True)
    thread.start()
    log.info("Signage on http://0.0.0.0:%s/; status on /api/health", PORT)
    with ThreadingServer(("0.0.0.0", PORT), MenuHandler) as server:
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())