"""Tunable configuration for the discovery engine.

Everything a user would reasonably want to change lives here — freshness
window, salary floor, currency conversion, and the location-preference
ruleset. Edit these for your own search; the engine reads them at runtime.

The location ruleset shipped below encodes ONE example preference
(Canada-focused, Calgary-preferred, Ontario and BC allowed above a salary floor).
Swap the regexes for your own geography — the classifier logic in
``discover.py`` is generic and does not hard-code any city.
"""

import re

# --- Freshness -------------------------------------------------------------
# Roles whose last-updated date is older than this are dropped.
DEFAULT_MAX_AGE_DAYS = 30

# --- HTTP ------------------------------------------------------------------
HTTP_TIMEOUT = 8
USER_AGENT = "Mozilla/5.0 (apply-pipeline)"
# A full browser UA for the few ATS hosts that sit behind a bot-check and
# reject the terse UA above (e.g. HiBob's Cloudflare page-then-JSON handshake).
# Still no login and no API key — just a realistic User-Agent.
USER_AGENT_BROWSER = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
MAX_WORKERS = 12

# --- Search scope ----------------------------------------------------------
# Keywords for the sources that take a query (Amazon, Apple, Netflix, LinkedIn).
# title_filter.py still judges every title, so casting slightly wide is safe.
SEARCH_QUERIES = ["technical program manager", "technical project manager"]
# Country scoping for those same sources. Change all of these together.
HOME_COUNTRY_NAME = "Canada"
AMAZON_COUNTRY = "CAN"
APPLE_LOCATION = "postLocation-CANC"

# LinkedIn guest search returns only the newest ~60 cards per query and ignores
# its paging cursor, so recall comes from several narrow queries, not one deep one.
LINKEDIN_LOCATIONS = [
    "Canada",
    "Calgary, Alberta, Canada",
    "Toronto, Ontario, Canada",
    "Vancouver, British Columbia, Canada",
]
# Title variants that surface cards the core keywords bury. Searched country-wide.
LINKEDIN_EXTRA_KEYWORDS = [
    "Senior Technical Program Manager",
    "Staff Technical Program Manager",
    "Technology Program Manager",
    "Senior Program Manager",
]

# --- Salary ----------------------------------------------------------------
# Approximate FX used to normalize foreign salary bands into the home currency
# for the threshold check. Conservative by design.
USD_TO_CAD = 1.35
# Roles in the "conditional" location tier (see below) pass only if their
# listed salary clears this floor. Set to 0 to disable the salary gate.
CONDITIONAL_SALARY_FLOOR = 150_000

# --- Location ruleset ------------------------------------------------------
# The classifier assigns each role to a tier by matching its location string
# against these patterns, then the engine keeps/ranks tiers in RANK_ORDER.
#
# Tiers (edit the regexes, not the logic):
#   PREFERRED   — always pass, ranked first (e.g. your home city)
#   REMOTE_HOME — remote + a home-country signal → always pass
#   CONDITIONAL — pass only if salary clears CONDITIONAL_SALARY_FLOOR
#   HOME_OTHER  — other home-country cities; onsite here is rejected unless
#                 a remote signal is also present
#   FOREIGN     — explicit non-home signals → reject (unless a home signal
#                 also appears, i.e. a multi-location role hireable at home)

PREFERRED = re.compile(r"\bcalgary\b", re.IGNORECASE)

HOME_COUNTRY = re.compile(
    r"\bcanada\b|\b(?:alberta|ab)\b|\bremote[\s\-]*ca\b", re.IGNORECASE
)

REMOTE = re.compile(
    r"\bremote\b|\banywhere\b|\bworldwide\b|\bglobal\b", re.IGNORECASE
)

# Conditional tier — passes only with a qualifying salary.
# "London" deliberately omitted (ambiguous with London, UK).
CONDITIONAL = re.compile(
    r"\b(?:toronto|ottawa|waterloo|mississauga|hamilton|kitchener|"
    r"markham|brampton|vaughan|burlington|oakville|guelph|kingston|"
    r"windsor|thunder\s*bay|sudbury|richmond\s*hill|ontario|"
    r"vancouver|victoria|burnaby|kelowna|kamloops|nanaimo|coquitlam|"
    r"langley|richmond|surrey|british\s*columbia)\b",
    re.IGNORECASE,
)
# Standalone province abbreviation, careful not to match "On-site".
CONDITIONAL_ABBR = re.compile(r",\s*(?:ON|BC)\b|\b(?:ON|BC),\b", re.IGNORECASE)

# Signals a foreign location can't fake, used to settle city-name collisions
# ("Vancouver, WA" vs "Vancouver, BC").
HOME_ANCHOR = re.compile(
    r"\bontario\b|\bbritish\s*columbia\b|,\s*(?:ON|BC)\b|\b(?:ON|BC),\b",
    re.IGNORECASE,
)

HOME_OTHER = re.compile(
    r"\b(?:montreal|montr[eé]al|edmonton|winnipeg|halifax|"
    r"quebec\s*city|qu[eé]bec)\b",
    re.IGNORECASE,
)

FOREIGN_COUNTRY = re.compile(
    r"\b(?:us|usa|u\.s\.|u\.s\.a\.|united\s+states)\b", re.IGNORECASE
)
FOREIGN_CITY = re.compile(
    r"\b(?:san francisco|new york|seattle|austin|chicago|atlanta|boston|"
    r"london|berlin|dublin|singapore|tokyo|sydney|mumbai|bangalore|"
    r"bengaluru|hyderabad|sao paulo|mexico city|tel aviv|amsterdam|paris|"
    r"madrid|barcelona|warsaw|krakow|budapest|prague|lisbon|cape town|"
    r"nairobi|lagos|buenos aires|santiago|bogota|lima)\b",
    re.IGNORECASE,
)

# State or region after a comma. ", CA" is left out: it is both California and
# the country code for Canada.
FOREIGN_REGION = re.compile(
    r",\s*(?:alabama|alaska|arizona|arkansas|california|colorado|connecticut|"
    r"delaware|florida|georgia|hawaii|idaho|illinois|indiana|iowa|kansas|"
    r"kentucky|louisiana|maine|maryland|massachusetts|michigan|minnesota|"
    r"mississippi|missouri|montana|nebraska|nevada|new\s+hampshire|"
    r"new\s+jersey|new\s+mexico|new\s+york|north\s+carolina|north\s+dakota|"
    r"ohio|oklahoma|oregon|pennsylvania|rhode\s+island|south\s+carolina|"
    r"south\s+dakota|tennessee|texas|utah|vermont|virginia|washington|"
    r"west\s+virginia|wisconsin|wyoming|district\s+of\s+columbia)\b",
    re.IGNORECASE,
)
# Uppercase only: lowercased codes collide with words (", or", ", in", ", me").
FOREIGN_REGION_ABBR = re.compile(
    r",\s*(?:AL|AK|AZ|AR|CO|CT|DE|FL|GA|HI|ID|IL|IN|IA|KS|KY|LA|ME|MD|MA|MI|"
    r"MN|MS|MO|MT|NE|NV|NH|NJ|NM|NY|NC|ND|OH|OK|OR|PA|RI|SC|SD|TN|TX|UT|VT|"
    r"VA|WA|WV|WI|WY|DC)\b"
)

# Rank order for the output — lower sorts first.
RANK_ORDER = {"preferred": 0, "remote_home": 1, "conditional": 2, "maybe": 3}
