"""Read only the profile, following and artwork cards of Deep Dream Generator."""
import re
from dataclasses import dataclass
from urllib.parse import parse_qs, urlsplit

from bs4 import BeautifulSoup

SITE = "https://deepdreamgenerator.com"
HANDLE = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,99}")


class ImportProblem(Exception):
    pass


class StopImport(ImportProblem):
    """A failure affecting the whole job, not a single profile or artwork."""


def profile_handle(value):
    raw = value.strip()
    if raw.startswith(("https://", "http://")):
        try:
            url = urlsplit(raw)
        except ValueError:
            raise ImportProblem("Invalid profile link.") from None
        if url.netloc.lower() not in ("deepdreamgenerator.com", "www.deepdreamgenerator.com"):
            raise ImportProblem("Use a deepdreamgenerator.com profile link.")
        raw = url.path
        if not raw.startswith("/u/"):
            raise ImportProblem("Use a profile link containing /u/.")
    name = raw.removeprefix("/u/").removeprefix("@").removesuffix("/")
    if not HANDLE.fullmatch(name):
        raise ImportProblem("Enter a profile URL, username or numeric ID.")
    return name


@dataclass(frozen=True)
class Profile:
    remote_id: int
    handle: str
    name: str
    avatar: str


@dataclass(frozen=True)
class Picture:
    uid: str
    order: int
    title: str
    description: str
    url: str


def parse_following(soup):
    profiles = []
    for card in soup.select(".user-card"):
        link = card.select_one(".title a[href]")
        button = card.select_one("[follow-id]")
        img = card.select_one(".avatar img")
        if not link or not button or not button["follow-id"].isdigit():
            raise ImportProblem("A following card is missing its profile ID.")
        profiles.append(Profile(int(button["follow-id"]), profile_handle(link["href"]),
                                link.get_text(strip=True)[:250], img.get("src", "") if img else ""))
    if not profiles:
        raise ImportProblem("No profiles found on the following page.")
    return profiles


def parse_profile(soup):
    title = soup.select_one(".title h1, h1")
    canonical = soup.select_one('link[rel="canonical"]')
    follow = soup.select_one("[follow-id]")
    avatar = soup.select_one('meta[property="og:image"]')
    if not (title and canonical and follow and follow["follow-id"].isdigit()):
        raise ImportProblem("Profile not found or unavailable. Check the username or URL.")
    return Profile(int(follow["follow-id"]), profile_handle(canonical["href"]),
                   title.get_text(strip=True)[:250], avatar.get("content", "") if avatar else "")


def parse_gallery(soup, artist_id):
    # The signed-in page also links to other users' works outside this grid.
    cards = soup.select('.gallery .item[ddg-type="dream"][ddg-uid]')
    pictures = {}
    for card in cards:
        uid = card["ddg-uid"]
        image = card.select_one("img.light-gallery-item[data-src]")
        if not image or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", uid):
            continue
        url = image["data-src"].strip()
        if not urlsplit(url).path.startswith(f"/{artist_id}/"):
            continue
        caption = BeautifulSoup(image.get("data-sub-html", ""), "html.parser")
        title = caption.get_text(" ", strip=True) or image.get("alt") or "Untitled"
        share = card.select_one(".share-pinterest[href]")
        description = ""
        if share:
            query = urlsplit(share["href"]).query
            description = parse_qs(query).get("description", [""])[0].strip()
        number = card.select_one(".report-button[objectid]")
        order = number["objectid"] if number else ""
        pictures[uid] = Picture(uid, int(order) if order.isdigit() else 0,
                                title[:500], description, url)
    if cards and not pictures:
        raise ImportProblem("No matching image cards. Check the profile ID or the gallery layout.")
    if not cards and not soup.select_one(".gallery"):
        raise ImportProblem("Gallery unavailable or page layout changed.")
    return list(pictures.values())


def next_page(soup, page):
    link = soup.select_one('.pagination a[rel~="next"][href]')
    if not link:
        return None
    number = parse_qs(urlsplit(link["href"]).query).get("page")
    if number != [str(page + 1)]:
        raise ImportProblem("Unexpected page number. Import paused.")
    return page + 1
