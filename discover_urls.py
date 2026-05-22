"""
User persona: PROSPECTIVE international student deciding whether to apply
to Paderborn. They need: programs, application process, visa, housing,
language requirements, cost of living, and semester structure. They do NOT
need detailed library operational info (that's for once-they-arrive).

Strategy:
  1. Hub-crawl deep on application-relevant sites.
  2. Hand-pick ~3 high-level library pages (basics only).
  3. Curated list of ~14 English-taught Master's programs.
  
"""

import requests
from urllib.parse import urljoin, urlparse
from bs4 import BeautifulSoup

USER_AGENT = "PaderBot_Project"

# ============================================================
# DEEP CRAWL HUBS — application-relevant pages.
# Multiple hubs in the international/studies sections = deeper coverage there.
# ============================================================
HUBS = [
    # International office — top-level + likely subpages
    "https://www.uni-paderborn.de/en/international",
    "https://www.uni-paderborn.de/international",
    "https://www.uni-paderborn.de/en/international/international-campus",
    "https://www.uni-paderborn.de/en/international/international-profile",

    # Studies — application, semester structure, registration
    "https://www.uni-paderborn.de/en/studies",
    "https://www.uni-paderborn.de/studium",

    # Study offer — overview only; specific programs added via PROGRAM_SLUGS
    "https://www.uni-paderborn.de/en/studyoffer",
    "https://www.uni-paderborn.de/studienangebot",

    # Studierendenwerk — housing, mensa, cost of living
    "https://www.studierendenwerk-pb.de/en/",
    "https://www.studierendenwerk-pb.de/",
    "https://stwpb.de/wohnen/bewerbung-fuer-wohnraum/",
    "https://stwpb.de/en/live/application-for-housing/",
    "https://stwpb.de/en/gastronomy/",
    "https://stwpb.de/gastronomie/",
    "https://stwpb.de/en/bafoeg-co/bafoeg/",
    "https://stwpb.de/bafoeg-co/bafoeg/",
]

# ============================================================
# Library: NO crawling. Just 3 hand-picked overview pages.
# ============================================================
LIBRARY_PAGES = [
    "https://www.ub.uni-paderborn.de/en/",
    "https://www.ub.uni-paderborn.de/en/library-use-and-borrowing/library-card",
    "https://www.ub.uni-paderborn.de/",
]

# ============================================================
# Curated English-taught Master's programs.
# ============================================================
PROGRAM_SLUGS = [
    "computer-science-master",
    "computer-engineering-master",
    "electrical-systems-engineering-english-taught-program-master",
    "optoelectronics-and-photonics-master",
    "international-business-studies-master",
    "management-information-systems-master",
    "industrial-mathematics-master",
    "physics-master",
    "chemistry-master",
    "mechatronics-master",
    "automotive-systems-engineering-master",
    "international-economics-and-management-master",
]

# ============================================================
# Path filters — KEEP only URLs matching one of these substrings.
# ============================================================
PATH_FILTERS = [
    "international",
    "studium",
    "studies",
    "application",
    "bewerbung",
    "admission",
    "zulassung",
    "enrol",
    "immatrikul",
    "accommodation",
    "wohnen",
    "housing",
    "dining",
    "mensa",
    "essen",
    "finance",
    "finanzierung",
    "bafoeg",
    "fees",
    "gebuehr",
    "visa",
    "residence",
    "aufenthalt",
    "insurance",
    "krankenvers",
    "language",
    "sprach",
    "deutsch",     # German language courses for foreigners
]

# ============================================================
# Skip rules.
# ============================================================
SKIP_PATTERNS = [
    "/news-item/",
    "/news/",
    "/event",
    "/veranstaltung",
    "/people/",
    "/staff/",
    "/profile/",
    "/login",
    "/calendar",
    "/kalender",
    "/research",
    "/forschung",
    "/equality",
    "/gleichstell",
    "/phdpostdoc",
    "/lehre/",
    "/impressum",
    "/imprint",
    "/privacy",
    "/datenschutz",
    "/accessibility",
    "/barrierefrei",
    "/declaration",
    "/cookie",
    "/contact",
    "/kontakt",
    "/alumni",
    "/patent",
    "/legal",
    "/rechtl",
    "/studyoffer/course_of_study/",
    "/studienangebot/studiengang/",
    ".pdf",
    "#",
    "?",
]


def fetch(url):
    try:
        resp = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=20)
        if resp.status_code != 200:
            print(f"  [HTTP {resp.status_code}]  {url}")
            return None
        return resp.text
    except requests.RequestException as e:
        print(f"  [ERROR]  {url} — {e}")
        return None


def keep_url(url):
    if any(p in url for p in SKIP_PATTERNS):
        return False
    if not any(s in url for s in PATH_FILTERS):
        return False
    return True


def language_of(url):
    parsed = urlparse(url)
    if "/en/" in parsed.path or parsed.path == "/en":
        return "en"
    return "de"


def normalize_to_canonical(url):
    parsed = urlparse(url)
    path = parsed.path.rstrip("/") or "/"
    return f"{parsed.scheme}://{parsed.netloc}{path}"


def derive_other_lang(url):
    parsed = urlparse(url)
    path = parsed.path
    if path.startswith("/en/"):
        new_path = path[len("/en"):]
    elif path == "/en":
        new_path = "/"
    else:
        new_path = "/en" + path
    return f"{parsed.scheme}://{parsed.netloc}{new_path}"


def crawl_hub(hub_url):
    print(f"Crawling {hub_url}")
    html = fetch(hub_url)
    if not html:
        return set()
    soup = BeautifulSoup(html, "html.parser")
    hub_parsed = urlparse(hub_url)
    found = set()
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        full = urljoin(hub_url, href)
        parsed = urlparse(full)
        if parsed.netloc != hub_parsed.netloc:
            continue
        full = normalize_to_canonical(full)
        if keep_url(full):
            found.add(full)
    return found


def main():
    all_urls = set()
    for hub in HUBS:
        all_urls.update(crawl_hub(hub))

    print(f"\nApplication-relevant URLs found via crawling: {len(all_urls)}")

    pairs = set()
    for u in all_urls:
        pairs.add((u, language_of(u)))
        other = derive_other_lang(u)
        if other != u:
            pairs.add((other, language_of(other)))

    # Add hand-picked library overview pages + German equivalents
    print(f"Adding {len(LIBRARY_PAGES)} library overview pages")
    for u in LIBRARY_PAGES:
        pairs.add((u, language_of(u)))
        other = derive_other_lang(u)
        if other != u:
            pairs.add((other, language_of(other)))

    # Add curated program URLs (English + German variants)
    print(f"Adding {len(PROGRAM_SLUGS)} programs × 2 languages")
    for slug in PROGRAM_SLUGS:
        en_url = f"https://www.uni-paderborn.de/en/studyoffer/course_of_study/{slug}"
        de_url = f"https://www.uni-paderborn.de/studienangebot/studiengang/{slug}"
        pairs.add((en_url, "en"))
        pairs.add((de_url, "de"))

    pairs = sorted(pairs, key=lambda x: (x[0].split("/")[2], x[1] != "en", x[0]))
    print(f"\nFinal list: {len(pairs)} URLs")
    print(f"  English: {sum(1 for _, l in pairs if l == 'en')}")
    print(f"  German:  {sum(1 for _, l in pairs if l == 'de')}\n")

    print("# === Paste into scrape.py's SEED_URLS === ")
    print("SEED_URLS = [")
    for url, lang in pairs:
        print(f'    ("{url}", "{lang}"),')
    print("]")


if __name__ == "__main__":
    main()
