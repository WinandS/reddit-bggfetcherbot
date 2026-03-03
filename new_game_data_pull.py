import gzip
import io
import re
from collections import defaultdict
from time import sleep

import pandas as pd
import numpy as np
from lxml.etree import XMLSyntaxError
from bs4 import BeautifulSoup
import requests
from cloudscraper import create_scraper, CloudScraper

REGEX_FILTER = r"boardgame|boardgamefamily"


# Define Reliable Sitemap Parser
def parse_sitemap(sitemap: str, session: CloudScraper | None = None, **kwargs) -> None | pd.DataFrame:
    if session is None:
        session = requests
    urls = pd.DataFrame()
    sm_urls = pd.DataFrame()
    resp = session.get(sitemap, **kwargs)
    if not resp.ok:
        return None
    if resp.headers["Content-Type"] == "application/x-gzip" or re.search(r"\.gz$", sitemap):
        content = gzip.decompress(resp.content)
    else:
        content = resp.content
    soup = BeautifulSoup(content, "xml")
    if soup.select("sitemapindex"):
        sitemaps = pd.read_xml(io.BytesIO(content))
        filtered_sitemaps = sitemaps[sitemaps["loc"].str.contains(rf"_{REGEX_FILTER}_")]
        for sitemap in filtered_sitemaps["loc"]:
            if re.search(rf"_{REGEX_FILTER}_", sitemap):
                resp = session.get(sitemap, **kwargs)

                if resp.ok:
                    if resp.headers["Content-Type"] == "application/x-gzip" or re.search(r"\.gz$", sitemap):
                        content = gzip.decompress(resp.content)
                    else:
                        content = resp.content

                    try:
                        sm_urls = pd.read_xml(io.BytesIO(content))
                        sm_urls["sitemap"] = sitemap
                    except ValueError as e:
                        print(f"{sitemap} unparsable.\n{e}")
                    except XMLSyntaxError as e:
                        print(f"{sitemap} unparsable.\n{e}")
                else:
                    print(f"Unable to fetch {sitemap}. Request returned HTTP Response {resp.status_code}.")
                urls = pd.concat([urls, sm_urls])
    else:
        urls = pd.read_xml(io.BytesIO(content))
        urls["sitemap"] = sitemap
    return urls

def add_data_frame(game_data: defaultdict[list], entry_type: str, base_info: pd.Series, details: dict) -> pd.DataFrame:
    """Append a crawled entry to the game_data accumulator and return it as a DataFrame.

    Args:
        game_data:  Accumulator dict mapping column names to lists of values.
        entry_type: Either ``"thing"`` (a board game) or ``"family"`` (a game family).
        base_info:  Row from the live_urls DataFrame, providing ``game_id`` and ``url``.
        details:    Parsed JSON response from the geekdo market/products API.

    Returns:
        A DataFrame built from the current state of ``game_data``.

    Note:
        ``game_data`` is mutated in place. ``game_year`` is only populated for
        ``"thing"`` entries; family entries leave it absent (filled as ``NaN`` on concat).
    """
    # Store object type for later use in filtering, since we now store both family and thing types in the same table.
    game_data["type"].append(entry_type)

    linked_item = details.get("linkeditem", {})

    # Store common info for both family and thing types
    game_data["game_title"].append(linked_item.get("name"))
    game_data["game_id"].append(base_info["game_id"])
    game_data["url"].append(base_info["url"])

    # Store unique info for family and thing types
    match entry_type:
        case "family":
            # TODO: find a way to get the list of linked games to this family,
            # so we can give the user a preview of games in this family?
            pass

        case "thing":
            # Get game_year
            game_year = np.nan
            for item in linked_item.get("descriptors", []):
                if item.get("name") == "yearpublished":
                    game_year = float(item.get("displayValue"))
            game_data["game_year"].append(game_year)

    return pd.DataFrame(game_data)


# Pull all board game URLS
scraper = create_scraper()
live_urls = parse_sitemap("https://boardgamegeek.com/sitemapindex", session=scraper)[["loc"]]
live_urls.rename(columns={"loc": "url"}, inplace=True)
live_urls["game_id"] = live_urls["url"].str.extract(rf"/{REGEX_FILTER}/(\d+)/")

# Pull existing game URLs into a DataFrame
existing_table = pd.read_pickle("game_data.pickle.gz").dropna(subset="game_title")

# Pull out just newly discovered URLS and crawl for title and year
new_entries = pd.concat([live_urls, existing_table]).drop_duplicates(subset="game_id", keep=False)

# Initialize defaultdict to store game data as we crawl through new entries.
# We will convert this to a DataFrame at the end of the crawl and concatenate with existing_table before pushing to database.
game_data = defaultdict(list)

if new_entries.empty:
    exit("No new entries to pull.")

# crawl new_entries urls for title and year, push update to gzipped pickle file.

# Initiate retry counter
retry_counter = 0

for i, row in new_entries.iterrows():
    if retry_counter >= 35:
        print("Too many retries.")
        break
    print(f"Row {i} of {len(new_entries)}")
    object_type = "family" if "family" in row["url"] else "thing"
    resp = requests.get(
        "https://api.geekdo.com/api/market/products",
        params={
            "ajax": 1,
            "nosession": 1,
            "objectid": row["game_id"],
            "objecttype": object_type,
            "pageid": 1,
            "showcount": 1,
            "stock": "instock",
        },
    )

    # To mitigate stoppage from rate limits or server errors, sleep then move on.
    try:
        resp.raise_for_status()
    except requests.HTTPError:
        if resp.status_code == 429:
            print(resp.status_code)
            sleep(60 * 20)  # Sleep for 20 minutes for every 429
            continue
        else:
            print(resp.status_code)
            retry_counter += 1
            sleep(60)
            continue

    try:
        json_resp = resp.json()
    except requests.exceptions.JSONDecodeError:
        print(f"JSON decoder failed for game_id {row["game_id"]}.")
        sleep(15)
        continue

    add_data_frame(game_data, object_type, row, json_resp)

# Create game_data DataFrame
game_data_df = pd.DataFrame(game_data)

# Build existing table and push to database
existing_table = pd.concat([existing_table, game_data_df])
existing_table.sort_values("game_year", ascending=False, inplace=True)
existing_table.reset_index(drop=True, inplace=True)
existing_table.to_pickle("game_data.pickle.gz")
