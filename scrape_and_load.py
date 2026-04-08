# scrape_and_load.py
#
# Uses Selenium + headless Chrome to avoid 403 errors on Drugs.com.
# Attempts each page load up to two times; if still failing, skips it and continues.
# Finally saves to CSV/JSON and loads whatever succeeded into MongoDB.

import time
import string
import json
import pandas as pd

from bs4 import BeautifulSoup
from pymongo import MongoClient

from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.common.exceptions import (
    InvalidSessionIdException,
    WebDriverException,
    TimeoutException
)

# ─────────────────────────────────────────────────────────────────────────────
# 1) FUNCTION TO CREATE A NEW HEADLESS-CHROME DRIVER (with increased timeouts)
# ─────────────────────────────────────────────────────────────────────────────
def make_driver():
    chrome_options = Options()
    chrome_options.add_argument("--headless")
    chrome_options.add_argument("--disable-gpu")
    chrome_options.add_argument("--no-sandbox")
    chrome_options.add_argument("--window-size=1920,1080")

    driver = webdriver.Chrome(options=chrome_options)
    driver.set_page_load_timeout(60)
    driver.set_script_timeout(60)
    return driver

# Instantiate the first driver
driver = make_driver()

# ─────────────────────────────────────────────────────────────────────────────
# 2) HELPER TO LOAD A URL WITH TWO ATTEMPTS, RETURNING SUCCESS/FAILURE
# ─────────────────────────────────────────────────────────────────────────────
def robust_get(url):
    """
    Try driver.get(url). If it raises any exception, quit the old driver, spin up a new one,
    and try one more time. Return True if load succeeded, False otherwise.
    """
    global driver
    try:
        driver.get(url)
        return True
    except (InvalidSessionIdException, WebDriverException, TimeoutException):
        # First attempt failed; rebuild driver & retry once
        try:
            driver.quit()
        except:
            pass
        driver = make_driver()
        try:
            driver.get(url)
            return True
        except:
            return False

# ─────────────────────────────────────────────────────────────────────────────
# 3) SCRAPE THE A–Z PAGES FOR ALL DRUG NAMES
# ─────────────────────────────────────────────────────────────────────────────
BASE_URL = "https://www.drugs.com"
name_to_url = {}

for letter in string.ascii_lowercase:
    alpha_url = f"{BASE_URL}/alpha/{letter}.html"
    print(f"→ Loading A–Z page for '{letter.upper()}' … ", end="", flush=True)

    if not robust_get(alpha_url):
        print("FAILED twice → skipping this letter.")
        continue

    time.sleep(0.8)  # allow JS or Cloudflare checks to finish

    soup = BeautifulSoup(driver.page_source, "lxml")
    found_count = 0

    for ul in soup.select("ul.ddc-list-column-1, ul.ddc-list-column-2"):
        for a in ul.select("li a"):
            brand = a.get_text(strip=True)
            href = a.get("href", "")
            if href.startswith("/"):
                href = BASE_URL + href
            if brand and href and brand not in name_to_url:
                name_to_url[brand] = href
                found_count += 1

    print(f"{found_count} new drugs found.")

print(f"\nTotal distinct drugs scraped (so far): {len(name_to_url)}\n")

# ─────────────────────────────────────────────────────────────────────────────
# 4) FOR EACH DRUG, SCRAPE ITS DETAIL PAGE FOR “GENERIC NAME”
# ─────────────────────────────────────────────────────────────────────────────
def get_generic_name(brand_name, detail_url):
    """
    Try robust_get(detail_url). If it fails twice, return None. Otherwise, parse out
    <p class="drug-subtitle"><b>Generic name:</b><a>…</a></p>; return the lowercase text or None.
    """
    global driver

    # Attempt #1
    if not robust_get(detail_url):
        return None

    # Wait a moment, then try to grab page_source
    time.sleep(0.5)
    try:
        page_html = driver.page_source
    except Exception:
        # page_source itself failed; rebuild driver and skip
        try:
            driver.quit()
        except:
            pass
        driver = make_driver()
        return None

    soup = BeautifulSoup(page_html, "lxml")
    subtitle = soup.find("p", class_="drug-subtitle")
    if not subtitle:
        return None

    bold_tag = subtitle.find("b", string="Generic name:")
    if not bold_tag:
        return None

    generic_anchor = bold_tag.find_next("a")
    return generic_anchor.get_text(strip=True).lower() if generic_anchor else None

generic_names = {}
print("→ Scraping generic names (this may take a minute)…")
count = 0

for brand, url in name_to_url.items():
    gen = get_generic_name(brand, url)
    generic_names[brand] = gen
    count += 1
    if count % 50 == 0:
        print(f"  Scraped {count}/{len(name_to_url)}…", end="", flush=True)

print(f"\nFinished scraping generic names for {len(name_to_url)} brands.\n")

# ─────────────────────────────────────────────────────────────────────────────
# 5) SCRAPE ASPIRIN INTERACTIONS PAGE
# ─────────────────────────────────────────────────────────────────────────────
ASPIRIN_URL = f"{BASE_URL}/drug-interactions/aspirin.html"
print(f"→ Loading Aspirin interactions from {ASPIRIN_URL} …")

if robust_get(ASPIRIN_URL):
    # Scroll + wait in case of JS‐rendered content
    driver.execute_script("window.scrollTo(0, document.body.scrollHeight);")
    time.sleep(2)

    soup_asp = BeautifulSoup(driver.page_source, "lxml")
    aspirin_interactions = []

    for div in soup_asp.select("div.interactions-reference"):
        other = div.select_one("span.interactions-drug-name")
        detail = div.select_one("div.interaction-text")
        if other and detail:
            aspirin_interactions.append({
                "with":   other.get_text(strip=True),
                "detail": detail.get_text(strip=True)
            })

    print(f"  → Found {len(aspirin_interactions)} total Aspirin interactions.\n")
else:
    print("  → Failed to load Aspirin interactions twice → skipping.\n")
    aspirin_interactions = []

# ─────────────────────────────────────────────────────────────────────────────
# 6) SAVE TO CSV/JSON FOR BACKUP OR CASSANDRA
# ─────────────────────────────────────────────────────────────────────────────
df_drugs = pd.DataFrame([
    {"brand": b, "url": u, "generic": generic_names.get(b)}
    for b, u in name_to_url.items()
])
df_drugs.to_csv("drug_list.csv", index=False)

df_asp = pd.DataFrame(aspirin_interactions)
df_asp.to_csv("aspirin_interactions.csv", index=False)

with open("aspirin_interactions.json", "w", encoding="utf-8") as f:
    json.dump(aspirin_interactions, f, indent=2)

print("Saved CSV/JSON files:")
print("  • drug_list.csv")
print("  • aspirin_interactions.csv")
print("  • aspirin_interactions.json\n")

# ─────────────────────────────────────────────────────────────────────────────
# 7) LOAD EVERYTHING INTO MONGODB
# ─────────────────────────────────────────────────────────────────────────────
client = MongoClient("mongodb://localhost:27017/")
db = client["world_data"]

drugs_col = db["drugs"]
aspir_col = db["aspirin_interactions"]

drugs_col.delete_many({})

if aspirin_interactions:
    aspir_col.delete_many({})

drugs_to_insert = [
    {"brand": b, "url": u, "generic": generic_names.get(b)}
    for b, u in name_to_url.items()
]
drugs_col.insert_many(drugs_to_insert)

if aspirin_interactions:
    aspir_col.insert_many(aspirin_interactions)

print(f"Inserted {drugs_col.count_documents({})} drug documents ", end="")
if aspirin_interactions:
    print(f"and {aspir_col.count_documents({})} aspirin interactions into 'world_data'.")
else:
    print("and 0 aspirin interactions into 'world_data'.")

# ─────────────────────────────────────────────────────────────────────────────
# 8) CLEAN UP / QUIT SELENIUM
# ─────────────────────────────────────────────────────────────────────────────
driver.quit()
