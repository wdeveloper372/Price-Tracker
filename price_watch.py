"""Check product pages for price drops and send ntfy notifications."""

# --- IMPORTS: tools the script borrows -------------------------------------
import json                      # read/write .json files
import os                        # read environment variables (like your secret topic)
import re                        # regular expressions, used to pull numbers out of text
import sys                       # lets us exit the script with an error code
from pathlib import Path         # easy way to work with file paths

import requests                  # downloads web pages and sends the ntfy message
from bs4 import BeautifulSoup    # parses HTML so we can find the price on the page

# --- SETTINGS --------------------------------------------------------------
ITEMS_FILE = Path("items.json")  # the list of things you want to track
STATE_FILE = Path("state.json")  # where the script remembers past prices

# Where to send alerts. os.environ.get("X", "default") uses a default if X isn't set.
NTFY_SERVER = os.environ.get("NTFY_SERVER", "https://ntfy.sh")
# os.environ["X"] (square brackets) has no default: it crashes if the secret is missing,
# which is what we want, since the script is useless without a topic.
NTFY_TOPIC = os.environ["NTFY_TOPIC"]
# Only needed if your ntfy topic is password/token protected. Otherwise stays None.
NTFY_TOKEN = os.environ.get("NTFY_TOKEN")

# Pretend to be a normal browser. Many sites block requests that look like bots.
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}


# --- FUNCTION 1: turn price text into a number -----------------------------
def parse_price(text):
    """Turn '$1,299.99' into 1299.99."""
    # Find the first chunk that starts with a digit and contains digits, commas, a dot.
    match = re.search(r"\d[\d,]*\.?\d*", str(text))
    # If we found one: remove commas, convert to a decimal number. Otherwise return None.
    return float(match.group().replace(",", "")) if match else None


# --- FUNCTION 2: backup way to find the price ------------------------------
def find_price_in_jsonld(soup):
    """Many shops embed schema.org Product data; look for offers.price."""

    # Inner helper: digs through nested data until it finds a key called "price".
    def walk(node):
        if isinstance(node, dict):           # if this piece is a dictionary...
            if "price" in node:              # ...and it has a "price" key, we're done
                return node["price"]
            for v in node.values():          # otherwise look inside each value
                found = walk(v)
                if found is not None:
                    return found
        elif isinstance(node, list):         # if it's a list, look inside each item
            for v in node:
                found = walk(v)
                if found is not None:
                    return found
        return None                          # nothing found in this branch

    # Shops hide product data in <script type="application/ld+json"> tags.
    for tag in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(tag.string or "")   # convert the text into Python data
        except json.JSONDecodeError:
            continue                              # not valid JSON? skip to the next tag
        price = walk(data)
        if price is not None:
            return parse_price(price)
    return None                                   # no price found anywhere


# --- FUNCTION 3: get the current price for one item ------------------------
def get_price(item):
    resp = requests.get(item["url"], headers=HEADERS, timeout=30)  # download the page
    resp.raise_for_status()                      # crash with an error on 404, 403, etc.
    soup = BeautifulSoup(resp.text, "html.parser")  # turn the HTML into searchable form

    if item.get("selector"):                     # if you gave a CSS selector in items.json
        el = soup.select_one(item["selector"])   # find the first element matching it
        if el:
            return parse_price(el.get_text())    # read its text and convert to a number
    return find_price_in_jsonld(soup)            # no selector (or no match): use backup


# --- FUNCTION 4: send the phone notification -------------------------------
def notify(item, price, reason):
    # The message ntfy will display. JSON means emoji/special characters are safe.
    payload = {
        "topic": NTFY_TOPIC,
        "title": f"Price alert: {item['name']}",
        "message": f"${price:,.2f} ({reason})",   # :,.2f formats as 1,234.50
        "click": item["url"],                      # tapping the notification opens the product
        "tags": ["moneybag"],                      # shows a money bag emoji
        "priority": 4,                             # 1 (lowest) to 5 (urgent)
    }
    # Add the login token only if one was provided.
    headers = {"Authorization": f"Bearer {NTFY_TOKEN}"} if NTFY_TOKEN else {}
    r = requests.post(NTFY_SERVER, json=payload, headers=headers, timeout=15)
    r.raise_for_status()                          # crash if ntfy rejected the message


# --- MAIN: the part that actually runs -------------------------------------
def main():
    items = json.loads(ITEMS_FILE.read_text())    # load your items list
    # Load saved prices if the file exists; otherwise start with an empty memory.
    state = json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {}
    failures = 0                                  # count items we couldn't check

    for item in items:                            # go through each tracked item
        url = item["url"]
        prev = state.get(url, {})                 # what we remembered about this item

        try:
            price = get_price(item)
        except requests.RequestException as e:    # network problem or blocked page
            print(f"[error] {item['name']}: {e}")
            failures += 1
            continue                              # skip to the next item

        if price is None:                         # page loaded but no price was found
            print(f"[warn] {item['name']}: couldn't find a price (check selector)")
            failures += 1
            continue

        print(f"[ok] {item['name']}: ${price:,.2f}")  # shows up in the Actions log

        target = item.get("target_price")         # your target (None if you didn't set one)
        last_price = prev.get("last_price")       # price at the previous check
        last_notified = prev.get("notified_price")  # price we last alerted you about

        reason = None                             # stays None unless we decide to alert
        if target is not None:
            # Alert if at/below target, but not again for the exact same price.
            if price <= target and price != last_notified:
                reason = f"at or below your ${target:,.2f} target"
        elif last_price is not None and price < last_price:
            # No target set: alert on any drop since the last check.
            reason = f"down from ${last_price:,.2f}"

        if reason:                                # an alert is warranted
            notify(item, price, reason)
            prev["notified_price"] = price        # remember so we don't repeat it
            print(f"[notify] {item['name']}: {reason}")

        # If the price went back above target, forget the last alert so a
        # future drop below target will notify you again.
        if target is not None and price > target:
            prev.pop("notified_price", None)

        prev["last_price"] = price                # remember this price for next time
        state[url] = prev

    STATE_FILE.write_text(json.dumps(state, indent=2))  # save memory to state.json
    if failures == len(items):                    # every single item failed
        sys.exit(1)                               # makes the Actions run show as failed


# This makes main() run only when you execute the file directly
# (python price_watch.py), not if another file imports it.
if __name__ == "__main__":
    main()