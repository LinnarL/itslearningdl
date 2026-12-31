# /// script
# requires-python = ">=3.11"
# dependencies = ["requests", "beautifulsoup4", "lxml", "yt-dlp[default]", "imageio-ffmpeg"]
# ///
"""Save what the links found by library_build.py lead to:

videos (720p at most), documents, open-access articles, and web pages as PDF. Dead links are looked up in the
Internet Archive. Only what opens without a login is saved; the rest stay as links in the overview.
Finished items are skipped, so run it again to resume or retry. Then run library_build.py.
"""
import hashlib, json, re, shutil, subprocess, sys, tempfile, threading, time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.parse import unquote, urljoin, urlparse

import imageio_ffmpeg, requests, yt_dlp
from bs4 import BeautifulSoup

from library_fetch import CACHE, Client, google_file

LINKED = CACHE / "linked"
BROWSER = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/143 Safari/537.36"}
STREAM = "https://api.kaltura.nordu.net/p/365/sp/36500/playManifest/entryId/{}/format/applehttp/protocol/https/a.m3u8"
key = lambda url: hashlib.sha1(url.encode()).hexdigest()[:16]


REFUSED = "YouTube refused the download, try again later"
REASONS = {
    "Private video": "Private video",
    "confirm your age": "Age-restricted, needs a YouTube login",
    "HTTP Error 401": "The site refuses downloads, try it in a browser",
    "Requested format is not available": REFUSED,
    "HTTP Error 400": "The link has stopped working",
    "Max retries": "The site did not answer",
    "timed out": "The site did not answer",
    "Unable to download webpage": "The site did not answer",
}


ARCHIVE, YOUTUBE = threading.Lock(), threading.Lock()
refusals = 0


def archive_copy(url, year):
    """Timestamp of the Internet Archive's copy, or None. One question at a time, since it stops answering otherwise."""
    with ARCHIVE:
        for wait in (2, 15, 40):
            time.sleep(wait)
            try:
                r = requests.get("https://archive.org/wayback/available", params={"url": url, "timestamp": year}, timeout=60)
                if r.status_code == 200:
                    hit = r.json().get("archived_snapshots", {}).get("closest", {})
                    return hit["timestamp"] if hit.get("status") == "200" else None
            except (requests.exceptions.RequestException, ValueError):
                pass
    raise IOError("The Internet Archive did not answer")


def archive_get(url):
    """Download from the Internet Archive, slowly, waiting when it asks for it."""
    with ARCHIVE:
        for wait in (6, 60, 120):
            time.sleep(wait)
            r = requests.get(url, headers=BROWSER, stream=True, timeout=(30, 120))
            if r.status_code != 429:
                r.raise_for_status()
                return r
    raise IOError("The Internet Archive did not answer")


class Quiet:
    debug = info = warning = error = lambda self, msg: None


def university_video(entry):
    """(stream, title) if the video has a page anyone can open; otherwise an error."""
    r = requests.get(f"https://video.su.se/media/t/{entry}", headers=BROWSER, timeout=60)
    if not r.url.startswith("https://video.su.se/media/"):
        raise PermissionError("Needs a university login")
    title = BeautifulSoup(r.text, "lxml").title.get_text(strip=True).removesuffix("Videotjänsten").strip(" -")
    if not title:
        raise LookupError("Removed or not public")
    return STREAM.format(entry), title


def sources(client, url):
    """The (address, title, needs subtitles) of each video behind a link."""
    if "LtiDeep" in url:
        form = client.get(url).text
        m = re.search(r"entryid/([01]_\w{8})", form)
        if not m:
            raise LookupError("No video found on the page")
        return [university_video(m[1])]
    if "video.su.se/playlist" in url:
        own = re.search(r"([01]_\w{8})", url)[1]
        page = requests.get(url, headers=BROWSER, timeout=60).text
        found = []
        for e in dict.fromkeys(re.findall(r'[01]_\w{8}(?=[/"\\])', page)):
            try:
                found += [university_video(e)] if e != own else []
            except (PermissionError, LookupError):
                pass  # keep the ones that are open
        if not found:
            raise PermissionError("Needs a university login")
        return found
    if "video.su.se" in url:
        return [university_video(re.findall(r"[01]_\w{8}", url)[-1])]
    if re.search(r"youtube\.com/(channel|user|c/|@)|youtube\.com/?$", url):
        raise ValueError("A whole channel, not a video")
    m = re.search(r"vimeo\.com/(\d+)", url)
    return [(f"https://player.vimeo.com/video/{m[1]}" if m else url, None)]


CHROME = next((p for p in ("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome", "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
                           shutil.which("google-chrome"), shutil.which("chromium")) if p and Path(p).exists()), None)
KINDS = {"pdf": ".pdf", "wordprocessingml": ".docx", "msword": ".doc", "presentationml": ".pptx", "powerpoint": ".ppt", "spreadsheetml": ".xlsx",
         "ms-excel": ".xls", "zip": ".zip", "opendocument.text": ".odt", "audio/mpeg": ".mp3", "video/mp4": ".mp4", "epub": ".epub"}
NOT_CONTENT = re.compile(r"(?i)page not found|sidan (kunde inte hittas|finns inte|saknas)|404 |access denied|just a moment|enable javascript|verify you are human|are you a robot")


def save_file(r, folder):
    """Store a response that is a document; None if it is a web page."""
    kind = r.headers.get("Content-Type", "").lower()
    given = re.search(r"filename\*?=(?:UTF-8'')?\"?([^\";]+)", r.headers.get("Content-Disposition", ""))
    name = unquote(given[1] if given else urlparse(r.url).path.rstrip("/").split("/")[-1])
    ext = next((e for k, e in KINDS.items() if k in kind), None)
    if given and re.fullmatch(r"image/(png|jpeg)", kind):
        ext = {"image/png": ".png", "image/jpeg": ".jpg"}[kind]
    if not ext and "octet-stream" in kind and re.search(r"\.(pdf|docx?|pptx?|xlsx?|zip|mp4|mp3)$", name.lower()):
        ext = Path(name.lower()).suffix
    if not ext:
        return None
    p = folder / f"0{ext}"
    size = 0
    with open(p, "wb") as f:
        for chunk in r.iter_content(1 << 20):
            size += len(chunk)
            if size > 10_000_000_000:
                raise ValueError("Larger than 10 GB")
            f.write(chunk)
    want = r.headers.get("Content-Length")
    if want and not r.headers.get("Content-Encoding") and int(want) != size:
        raise IOError("The site did not answer")
    if ext == ".pdf" and not p.read_bytes()[:1024].lstrip().startswith(b"%PDF"):
        p.unlink()
        return None
    return {"path": str(p.relative_to(CACHE)), "title": re.sub(r"\.\w{2,4}$", "", name), "kind": "file"}


def print_page(url, folder):
    """The page as a PDF, made by the browser on this computer with an empty profile."""
    p = folder / "0.pdf"
    if "web.archive.org" in url:
        with ARCHIVE:
            time.sleep(6)
    with tempfile.TemporaryDirectory() as profile:
        subprocess.run([CHROME, "--headless=new", "--disable-gpu", "--no-first-run", f"--user-data-dir={profile}", "--no-pdf-header-footer",
                        "--virtual-time-budget=12000", f"--print-to-pdf={p}", url], capture_output=True, timeout=90)
    text = subprocess.run(["pdftotext", "-q", p, "-"], capture_output=True).stdout.decode("utf8", "replace") if p.exists() else ""
    if len(text) < 700 or NOT_CONTENT.search(text[:600]):
        p.unlink(missing_ok=True)
        raise LookupError("Nothing readable on the page")
    return p


def open_document(client, item, folder):
    """Documents and web pages. Tries the file itself, then a free PDF the page points to, then a PDF print of the page."""
    url = item["url"]
    if "box.com/s/" in url:
        page = requests.get(url, headers=BROWSER, timeout=60)
        fid, name = re.search(r'"typedID":"(f_\d+)"', page.text), re.search(r'"typedID":"f_\d+".*?"name":"([^"]+\.\w+)"|"name":"([^"]+\.\w+)"', page.text)
        if not fid or '"canDownload":true' not in page.text:
            raise PermissionError("Not openly downloadable")
        u = urlparse(page.url)
        r = requests.get(f"https://{u.netloc}/index.php?rm=box_download_shared_file&shared_name={u.path.split('/')[-1]}&file_id={fid[1]}", headers=BROWSER, stream=True, timeout=120)
        r.raise_for_status()
        f = save_file(r, folder)
        return f and {**f, "title": re.sub(r"\.\w+$", "", name[1] or name[2]), "kind": "lecture" if f["path"].endswith(".mp4") else "file"}
    if "itslearning.com/" in url:
        r = client.get(url, stream=True)
        return save_file(r, folder)
    url = re.sub(r"(/index\.php/\w+/article)/view/(\d+/\d+)$", r"\1/download/\2", url)  # open journals: the PDF itself
    archived = False
    try:
        r = requests.get(google_file(url) or url, headers=BROWSER, stream=True, timeout=(15, 60))
        code = r.status_code
    except requests.exceptions.RequestException:
        r, code = None, 0
    if code in (401, 403, 429, 503):
        raise PermissionError("The site refuses downloads, try it in a browser")
    if code != 200:
        stamp = archive_copy(url, item.get("year", "2024"))
        if not stamp:
            raise LookupError("The link has stopped working and no archived copy exists")
        archived = f"https://web.archive.org/web/{stamp}id_/{url}"
        r = archive_get(archived)
    f = save_file(r, folder)
    if f:
        return {**f, "archived": bool(archived)}
    if google_file(url):
        raise PermissionError("Not shared openly")
    if item.get("files_only"):
        raise LookupError("A web page, kept as a link")
    if re.search(r"(?i)idp\.|/login|signin|shibboleth|ezp\.sub", r.url):
        raise PermissionError("Needs a university login")
    soup = BeautifulSoup(r.content[:3_000_000], "lxml")
    title = (soup.title.get_text(" ", strip=True) if soup.title else "")[:160]
    meta = soup.find("meta", attrs={"name": "citation_pdf_url"})
    pdf = meta and meta.get("content") or next((a["href"] for a in soup.select('a[href*="FULLTEXT"]')), None)
    if pdf and not archived:
        try:
            f = save_file(requests.get(urljoin(r.url, pdf), headers=BROWSER, stream=True, timeout=(15, 90)), folder)
            if f and f["path"].endswith(".pdf"):
                cite = soup.find("meta", attrs={"name": "citation_title"})
                return {**f, "title": cite["content"] if cite else title}
        except requests.exceptions.RequestException:
            pass
    if len(urlparse(url).path.strip("/")) < 3 or re.search(r"(?i)search|/sok|sfxsub|/login", url):
        raise LookupError("A start page or search page, kept as a link")
    if not CHROME:
        raise LookupError("Needs Chrome to save web pages")
    try:
        p = print_page(f"https://web.archive.org/web/{stamp}/{url}" if archived else url, folder)
    except LookupError:  # some sites answer "page not found" as if all were well
        stamp = None if archived else archive_copy(url, item.get("year", "2024"))
        if not stamp:
            raise
        archived, p = True, print_page(f"https://web.archive.org/web/{stamp}/{url}", folder)
    return {"path": str(p.relative_to(CACHE)), "title": title, "kind": "page", "archived": bool(archived)}


def download(client, item):
    """YouTube videos go one at a time with pauses; after three refusals in a row the rest wait for another run."""
    global refusals
    if "youtu" not in item["url"]:
        return fetch(client, item)
    with YOUTUBE:
        if refusals < 3 or (LINKED / key(item["url"]) / "0.mp4").exists():
            begun, r = time.time(), fetch(client, item)
            refusals = refusals + 1 if r["error"] == REFUSED else 0 if time.time() - begun > 2 else refusals
            if time.time() - begun > 2:
                time.sleep(15)
            return r
    return {"url": item["url"], "files": [], "error": REFUSED}


def fetch(client, item):
    url = item["url"]
    folder = LINKED / key(url)
    done = folder / "done.json"
    if done.exists() and json.loads(done.read_text())["files"]:
        return json.loads(done.read_text())
    result = {"url": url, "files": [], "error": ""}
    try:
        folder.mkdir(parents=True, exist_ok=True)
        if not item["video"]:
            f = open_document(client, item, folder)
            if not f:
                raise LookupError("Not a document")
            result["files"].append({"seconds": None, "lecture": f["kind"] == "lecture", **f})
        for n, (src, title) in enumerate(sources(client, url) if item["video"] else []):
            with yt_dlp.YoutubeDL({
                "quiet": True, "noprogress": True, "logger": Quiet(), "noplaylist": True, "retries": 5, "socket_timeout": 30,
                "format": "bv*[height<=720][ext=mp4]+ba[ext=m4a]/b[height<=720]/bv*[height<=720]+ba/b", "merge_output_format": "mp4",
                "ffmpeg_location": imageio_ffmpeg.get_ffmpeg_exe(), "js_runtimes": {"node": {}}, "outtmpl": str(folder / f"{n}.%(ext)s"),
                "writesubtitles": title is not None, "subtitleslangs": ["all"], "concurrent_fragment_downloads": 4,
                "postprocessors": [{"key": "FFmpegEmbedSubtitle"}] if title is not None else [],
            }) as y:
                info = y.extract_info(src)
            info = info["entries"][0] if info.get("entries") else info
            f = max((p for p in folder.glob(f"{n}.*") if p.suffix in (".mp4", ".mkv", ".webm", ".m4a")), key=lambda p: p.stat().st_size)
            result["files"].append({"path": str(f.relative_to(CACHE)), "title": title or info["title"], "seconds": info.get("duration"),
                                    "lecture": title is not None})
    except Exception as e:
        text = str(e)
        result["error"] = next((why for sign, why in REASONS.items() if sign in text), text[:150] or type(e).__name__)
        result["files"] = []
    done.write_text(json.dumps(result, ensure_ascii=False))
    return result


def main():
    items = json.loads((CACHE / "links-to-save.json").read_text())
    if "--no-youtube" in sys.argv:
        items = [i for i in items if "youtu" not in i["url"]]
    client = Client()
    print(f"{len(items)} links", flush=True)
    failed = []
    with ThreadPoolExecutor(6) as pool, ThreadPoolExecutor(1) as youtube:
        jobs = [(youtube if "youtu" in x["url"] else pool).submit(download, client, x) for x in items]
        for i, r in enumerate((j.result() for j in as_completed(jobs)), 1):
            if r["error"]:
                failed.append(r["error"])
            if i % 50 == 0:
                print(f"  {i}/{len(items)}", flush=True)
    print(f"Done, {len(items) - len(failed)} saved, {len(failed)} not saved (reasons are in the overview)")
    for why in sorted(set(failed), key=failed.count, reverse=True)[:25]:
        print(f"  {failed.count(why):4} {why}")


if __name__ == "__main__":
    main()
