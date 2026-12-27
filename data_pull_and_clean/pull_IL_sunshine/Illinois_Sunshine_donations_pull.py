"""
This file will be used to pull all donations linked to bill sponsors from the
Illinois Sunshine database.
website: https://illinoissunshine.org/
"""

import csv
import httpx
import io
from lxml import html
import json
import os
import re
import sys
from pathlib import Path

import psycopg2
from dotenv import load_dotenv

load_dotenv()

# Connection string for the local copy of the Illinois Sunshine database, used
# when the public API is unavailable. Override with SUNSHINE_DATABASE_URL.
SUNSHINE_DATABASE_URL = os.environ.get(
    "SUNSHINE_DATABASE_URL", "postgresql:///illinois_sunshine"
)

# Columns of the receipts table, in the order the API's CSV export used
RECEIPT_COLUMNS = [
    "id",
    "committee_id",
    "filed_doc_id",
    "etrans_id",
    "last_name",
    "first_name",
    "received_date",
    "amount",
    "aggregate_amount",
    "loan_amount",
    "occupation",
    "employer",
    "address1",
    "address2",
    "city",
    "state",
    "zipcode",
    "d2_part",
    "description",
    "vendor_last_name",
    "vendor_first_name",
    "vendor_address1",
    "vendor_address2",
    "vendor_city",
    "vendor_state",
    "vendor_zipcode",
    "archived",
    "country",
    "redaction_requested",
    "search_name",
    "search_date",
]

# Errors that mean the API is down or returned something unexpected
API_ERRORS = (httpx.HTTPError, ValueError, KeyError, IndexError)

# Set after the first failed API call so we don't retry a dead API per sponsor
_api_unavailable = False

# Shared connection to the local database, opened on first use
_local_db_connection = None


class LocalDatabaseUnavailableError(Exception):
    """Raised when the local Illinois Sunshine database can't be reached."""


def query_local_db(sql: str, params: tuple) -> list[tuple]:
    """
    Run a read-only query against the local Illinois Sunshine database and
    return all rows. Raises LocalDatabaseUnavailableError if the database
    can't be reached or the query fails.
    """
    global _local_db_connection

    if _local_db_connection is None:
        try:
            _local_db_connection = psycopg2.connect(SUNSHINE_DATABASE_URL)
            _local_db_connection.set_session(readonly=True, autocommit=True)
        except psycopg2.OperationalError as e:
            raise LocalDatabaseUnavailableError(
                f"Could not connect to the local Illinois Sunshine database at "
                f"{SUNSHINE_DATABASE_URL!r}. Make sure it exists and is running, "
                f"or set SUNSHINE_DATABASE_URL.\n{e}"
            ) from e

    try:
        with _local_db_connection.cursor() as cur:
            cur.execute(sql, params)
            return cur.fetchall()
    except psycopg2.Error as e:
        raise LocalDatabaseUnavailableError(
            f"Error querying the local Illinois Sunshine database: {e}"
        ) from e


def with_local_db_fallback(api_call, local_db_call):
    """
    Return api_call()'s result, or local_db_call()'s if the API fails. After
    the first API failure, skip the API for the rest of the run.
    """
    global _api_unavailable

    if not _api_unavailable:
        try:
            return api_call()
        except API_ERRORS as e:
            _api_unavailable = True
            reason = (
                f"HTTP {e.response.status_code}"
                if isinstance(e, httpx.HTTPStatusError)
                else type(e).__name__
            )
            print(
                f"Illinois Sunshine API unavailable ({reason}); "
                f"falling back to local database for the rest of this run.",
                file=sys.stderr,
            )

    return local_db_call()


def query_candidates_api(name: str) -> list[dict]:
    """
    Search the Illinois Sunshine API for candidates matching a name.

    Returns a list of candidate dicts (with at least "id", "first_name" and
    "last_name"). Raises an httpx, JSON or KeyError exception if the API is
    unreachable or returns an unexpected response.
    """
    # Scrape the search page using headers and parameters observed in the POST
    url = "https://illinoissunshine.org/api/advanced-search/"

    headers = {
        "referer": "https://illinoissunshine.org/search/?term=Sara+Feigenholtz&table_name=candidates&search_date__ge=&search_date__le="
    }

    params = {
        "term": name,
        "table_name": "candidates",
        "draw": "1",
        "columns[0][data]": "last_name",
        "columns[0][searchable]": "true",
        "columns[0][orderable]": "true",
        "columns[0][search][regex]": "false",
        "columns[1][data]": "party",
        "columns[1][searchable]": "true",
        "columns[1][orderable]": "true",
        "columns[1][search][regex]": "false",
        "columns[2][data]": "office",
        "columns[2][searchable]": "true",
        "columns[2][orderable]": "true",
        "columns[2][search][regex]": "false",
        "order[0][column]": "0",
        "order[0][dir]": "asc",
        "start": "0",
        "length": "10",
        "search[regex]": "false",
        "_": "1770178172833",
    }

    with httpx.Client(headers=headers) as c:
        response = c.get(url, params=params)
        response.raise_for_status()
        json_dic = json.loads(response.text)
        return json_dic["objects"]["candidates"]


def query_candidates_local_db(name: str) -> list[dict]:
    """
    Search the local Illinois Sunshine Postgres database for candidates
    matching a name, using the same full-text index the website's search uses.

    Returns a list of candidate dicts with "id", "first_name" and "last_name".
    Raises LocalDatabaseUnavailableError if the database can't be reached.
    """
    rows = query_local_db(
        """
        SELECT id, first_name, last_name
        FROM candidates
        WHERE search_name @@ plainto_tsquery('english', %s)
        ORDER BY last_name
        """,
        (name,),
    )
    return [
        {"id": id, "first_name": first or "", "last_name": last or ""}
        for id, first, last in rows
    ]


def filter_candidates(name: str, candidates: list[dict]) -> list[str]:
    """
    Given a sponsor's name and a list of candidate search results, return the
    IDs of candidates whose first name, last name and title (Jr, II, etc.)
    match the sponsor.
    """
    # Split the name into first and last and title
    name_split = name.split()
    first_name = name_split[0]
    last_name = name_split[1]
    if len(name_split) > 2:
        title = name_split[2]
    else:
        title = None

    id_list = []
    for candidate in candidates:
        # Check that first and last name match
        if (
            first_name in candidate["first_name"]
            and last_name in candidate["last_name"]
        ):
            # Check on appropriate title or lack thereof
            if title is None:
                if not (
                    re.search(r"Jr|II+", candidate["first_name"])
                    or re.search(r"Jr|II+", candidate["last_name"])
                ):
                    id_list.append(candidate["id"])
            else:
                if re.search(title, candidate["first_name"]) or re.search(
                    title, candidate["last_name"]
                ):
                    id_list.append(candidate["id"])
    return id_list


def match_sponsor_to_candidate(name: str) -> list[str]:
    """
    Using a name from the unique names list, look that name up on the Illinois
    Sunshine API and return the candidate IDs that match. If the API is
    unavailable, fall back to the local Illinois Sunshine database.

    Raises LocalDatabaseUnavailableError if the API fails and the local
    database can't be reached either.
    """
    candidates = with_local_db_fallback(
        lambda: query_candidates_api(name),
        lambda: query_candidates_local_db(name),
    )
    return filter_candidates(name, candidates)


def get_committee_ids_api(candidate_ids: list[str]) -> list[str]:
    """
    Scrape each candidate's Illinois Sunshine page for the committee ids in
    its first committee table (the candidate's active committees).
    """
    unique_committee_ids = set()
    for candidate_id in candidate_ids:
        response = httpx.get(f"https://illinoissunshine.org/candidates/{candidate_id}/")
        response.raise_for_status()
        root = html.fromstring(response.text)

        table = root.cssselect("table.table.table-striped")[0]

        for link in table.cssselect("a"):
            committee_url = link.get("href")
            committee_id = committee_url.rstrip("/").split("-")[-1]
            unique_committee_ids.add(committee_id)

    return list(unique_committee_ids)


def get_committee_ids_local_db(candidate_ids: list[str]) -> list[str]:
    """
    Look up the active committees linked to each candidate in the local
    database. Only active committees are returned, matching the committee
    table the API version scrapes.
    """
    rows = query_local_db(
        """
        SELECT DISTINCT cc.committee_id
        FROM candidate_committees cc
        JOIN committees c ON c.id = cc.committee_id
        WHERE cc.candidate_id = ANY(%s) AND c.active
        ORDER BY cc.committee_id
        """,
        ([int(id) for id in candidate_ids],),
    )
    return [str(committee_id) for (committee_id,) in rows]


def get_committee_ids(candidate_ids: list[str]) -> list[str]:
    """
    Given a list of candidate ids, returns a list of donation committee ids
    associated with the candidate. Uses the API, falling back to the local
    database if it's unavailable.
    """
    if not candidate_ids:
        return []
    return with_local_db_fallback(
        lambda: get_committee_ids_api(candidate_ids),
        lambda: get_committee_ids_local_db(candidate_ids),
    )


def download_donations_api(committee: str) -> list[list[str]]:
    """
    Download all of a committee's donations as CSV rows (header first) from
    the Illinois Sunshine API.
    """
    response = httpx.get(
        f"https://illinoissunshine.org/api/receipts/?committee_id={committee}&datatype=csv&limit=100000",
        headers={"Referer": f"https://illinoissunshine.org/committees/{committee}/"},
    )
    response.raise_for_status()
    rows = list(csv.reader(io.StringIO(response.text)))
    if not rows or rows[0][:2] != ["id", "committee_id"]:
        raise ValueError("API did not return a receipts CSV")
    return rows


def download_donations_local_db(committee: str) -> list[list]:
    """
    Get all of a committee's donations as rows (header first) from the local
    database, in the same columns and order as the API's CSV export. Archived
    (superseded) receipts are excluded, as they were from the API.
    """
    rows = query_local_db(
        f"""
        SELECT {", ".join(RECEIPT_COLUMNS)}
        FROM receipts
        WHERE committee_id = %s AND archived IS NOT TRUE
        ORDER BY received_date DESC
        """,
        (int(committee),),
    )
    return [RECEIPT_COLUMNS] + [list(row) for row in rows]


def download_donations(committee: str) -> list[list]:
    """
    Given a committee id, gets all donations for that committee. Uses the
    API, falling back to the local database if it's unavailable.
    """
    return with_local_db_fallback(
        lambda: download_donations_api(committee),
        lambda: download_donations_local_db(committee),
    )


if __name__ == "__main__":
    # Loop through each unique sponsor name
    with open(
        "data_pull_and_clean/pull_IL_sunshine/intermediate_data/unique_sponsors.csv",
        "r",
    ) as name_list:
        next(name_list)
        reader = csv.reader(name_list)
        for name in reader:
            sponsor = name[1]
            filepath = Path(
                f"data_pull_and_clean/pull_IL_sunshine/intermediate_data/donations/{sponsor}.csv"
            )
            filepath.parent.mkdir(parents=True, exist_ok=True)

            # Download a CSV with all donations for that sponsor
            try:
                ids = get_committee_ids(match_sponsor_to_candidate(sponsor))
                donations = [download_donations(id) for id in ids]
            except LocalDatabaseUnavailableError as e:
                sys.exit(f"Error: {e}")
            if ids != []:
                with open(filepath, "w") as f:
                    writer = csv.writer(f)
                    for rows in donations:
                        writer.writerows(rows)
