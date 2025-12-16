import argparse
import csv
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from typing import Optional
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup
from tqdm import tqdm

ARN_RE = re.compile(r"/document/(\d+)")
PDF_URL_RE = re.compile(r"https?://[^\"'<> ]+?\.pdf(?:\?[^\"'<> ]*)?", re.IGNORECASE)
GETPDF_RE = re.compile(r"(/stampPDF/getPDF\.jsp\?[^\"'<> ]+)", re.IGNORECASE)


@dataclass(frozen=True)
class IEEEPaperItem:
    source_url: str
    arnumber: str


def eprint(*args: object) -> None:
    print(*args, file=sys.stderr)


def load_items(txt_path: Path) -> list[IEEEPaperItem]:
    if not txt_path.exists():
        raise FileNotFoundError(f"Input file not found: {txt_path}")

    urls: list[str] = []
    for line in txt_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        urls.append(line)

    items: list[IEEEPaperItem] = []
    for u in urls:
        match = ARN_RE.search(u)
        if not match:
            eprint(f"[!] Skipping (no arnumber found): {u}")
            continue
        items.append(IEEEPaperItem(source_url=u, arnumber=match.group(1)))

    # De-duplicate by arnumber (preserve order)
    seen: set[str] = set()
    deduped: list[IEEEPaperItem] = []
    for it in items:
        if it.arnumber in seen:
            continue
        seen.add(it.arnumber)
        deduped.append(it)

    print(f"[i] Total unique papers to process: {len(deduped)}")
    return deduped


def make_session(user_agent: str, cookies_file: Optional[Path]) -> requests.Session:
    sess = requests.Session()
    sess.headers.update({"User-Agent": user_agent})

    if cookies_file:
        try:
            import http.cookiejar as cookielib

            jar = cookielib.MozillaCookieJar(str(cookies_file))
            jar.load(ignore_discard=True, ignore_expires=True)
            sess.cookies.update(jar)
            print(f"[i] Loaded cookies from: {cookies_file}")
        except Exception as ex:
            eprint(f"[!] Failed to load cookies from {cookies_file}: {ex}")

    return sess


def is_pdf_response(resp: requests.Response) -> bool:
    ctype = (resp.headers.get("Content-Type") or "").lower()

    if "application/pdf" in ctype:
        return True

    try:
        head = resp.content[:5]
        return head == b"%PDF-"
    except Exception:
        return False


def normalize_title(name: str, max_len: int = 180) -> str:
    name = name.strip()

    name = re.sub(r"[\\/:*?\"<>|]+", "_", name)  # Replace illegal filename chars
    name = re.sub(r"\s+", " ", name).strip()  # Remove excess whitespace

    if len(name) > max_len:
        name = name[:max_len].rstrip()

    return name


def try_fetch_title(
    session: requests.Session,
    arnumber: str,
    timeout: int,
) -> Optional[str]:
    url = f"https://ieeexplore.ieee.org/document/{arnumber}"

    try:
        r = session.get(url, timeout=timeout)
        if r.status_code != 200:
            return None
        soup = BeautifulSoup(r.text, "html.parser")

        for meta_name in ("citation_title", "dc.Title", "DC.Title"):
            tag = soup.find("meta", attrs={"name": meta_name})
            if tag and tag.get("content"):
                return str(tag["content"]).strip()

        # Fallbacks
        og = soup.find("meta", attrs={"property": "og:title"})
        if og and og.get("content"):
            return str(og["content"]).strip()
        if soup.title and soup.title.text:
            return soup.title.text.replace("| IEEE Xplore", "").strip()
    except Exception:
        tqdm.write(f"[!] Failed to fetch title for arnumber '{arnumber}'")
        return None

    return None


def get_candidate_pdf_urls(html: str, base_url: str) -> list[str]:
    html = html.replace("&amp;", "&")

    # 1) Look for a stampPDF/getPDF.jsp link.
    m = GETPDF_RE.search(html)
    if m:
        return [urljoin(base_url, m.group(1))]

    # 2) Look for any explicit .pdf URL.
    pdfs = PDF_URL_RE.findall(html)
    seen: set[str] = set()
    out: list[str] = []
    for p in pdfs:
        if p not in seen:
            seen.add(p)
            out.append(p)

    return out


def try_download_article(
    session: requests.Session,
    arnumber: str,
    out_path: Path,
    timeout: int,
    max_retries: int,
    delay_s: float,
) -> tuple[bool, str]:
    """
    Returns (success, message).
    """
    out_path.parent.mkdir(parents=True, exist_ok=True)

    urls_to_try: list[str] = []

    # (A) Try direct getPDF endpoint first (often triggers a PDF/redirect when authorized).
    direct = f"https://ieeexplore.ieee.org/stampPDF/getPDF.jsp?tp=&arnumber={arnumber}"
    urls_to_try.append(direct)

    # (B) Then parse the stamp page for other candidates.
    stamp = f"https://ieeexplore.ieee.org/stamp/stamp.jsp?tp=&arnumber={arnumber}"
    urls_to_try.append(stamp)

    last_err = ""
    for url in urls_to_try:
        for attempt in range(1, max_retries + 1):
            try:
                r = session.get(url, timeout=timeout, allow_redirects=True)
                if is_pdf_response(r):
                    out_path.write_bytes(r.content)
                    return True, f"Downloaded via {url}"

                # If this was the stamp HTML, try to extract a PDF URL and fetch it.
                if "stamp/stamp.jsp" in url and r.status_code == 200 and r.text:
                    candidates = get_candidate_pdf_urls(
                        r.text, "https://ieeexplore.ieee.org"
                    )
                    for pdf_url in candidates:
                        rr = session.get(pdf_url, timeout=timeout, allow_redirects=True)
                        if is_pdf_response(rr):
                            out_path.write_bytes(rr.content)
                            return True, f"Downloaded via {pdf_url}"

                # Not a PDF; likely needs login/subscription.
                last_err = f"Not a PDF (status={r.status_code}, content-type={r.headers.get('Content-Type')})"
                break
            except requests.RequestException as ex:
                last_err = str(ex)
                backoff = delay_s * (2 ** (attempt - 1))
                time.sleep(backoff)
            except Exception as ex:
                last_err = str(ex)
                break

    return False, last_err or "Download failed (unknown error)"


def find_existing_pdf(out_dir: Path, arnumber: str) -> Optional[Path]:
    """Return an existing PDF path for this arnumber (if any), else None."""
    if not out_dir.exists():
        return None
    # Matches both "{arnumber}.pdf" and "{arnumber} - title.pdf"
    matches = sorted(out_dir.glob(f"{arnumber}*.pdf"))
    return matches[0] if matches else None


def run_downloader(args: argparse.Namespace) -> int:
    txt_path = Path(args.input)
    out_dir = Path(args.out)
    report_csv = Path(args.report)

    items = load_items(txt_path)
    if not items:
        eprint("[!] No valid IEEE Xplore URLs found in input file.")
        return 2

    out_dir.mkdir(parents=True, exist_ok=True)
    report_csv.parent.mkdir(parents=True, exist_ok=True)

    cookies_path = Path(args.cookies) if args.cookies else None

    # NOTE: requests.Session is not thread-safe. Use one session per worker thread.
    tls = threading.local()

    def get_session() -> requests.Session:
        s = getattr(tls, "session", None)
        if s is None:
            s = make_session(args.user_agent, cookies_path)
            tls.session = s
        return s

    def worker(it: IEEEPaperItem) -> tuple[str, str, str, str, str]:
        """Return a CSV row: [arnumber, source_url, status, filename, message]."""
        try:
            session = get_session()

            title = try_fetch_title(session, it.arnumber, timeout=args.timeout)
            filename = (
                f"{it.arnumber}.pdf"
                if not title
                else f"{it.arnumber} - {normalize_title(title)}.pdf"
            )
            out_path = out_dir / filename  # Target PDF path

            if args.skip_existing and out_path.exists():
                return (
                    it.arnumber,
                    it.source_url,
                    "SKIP",
                    str(out_path),
                    "File already exists",
                )

            success, msg = try_download_article(
                session=session,
                arnumber=it.arnumber,
                out_path=out_path,
                timeout=args.timeout,
                max_retries=args.retries,
                delay_s=args.delay,
            )

            # Politeness throttle between papers per thread.
            if args.delay and args.delay > 0:
                time.sleep(args.delay)

            return (
                it.arnumber,
                it.source_url,
                "OK" if success else "FAIL",
                str(out_path),
                msg,
            )
        except Exception as ex:
            return (
                it.arnumber,
                it.source_url,
                "FAIL",
                "N/A",
                f"Exception: {ex}",
            )

    total = len(items)

    # Progress bar: count skips + completed downloads.
    pbar = tqdm(total=total, desc="Downloading", unit="paper")

    ok = 0

    with report_csv.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["arnumber", "source_url", "status", "filename", "message"])

        # Pre-handle skips (using arnumber prefix matching)
        to_download: list[IEEEPaperItem] = []
        for it in items:
            if args.skip_existing:
                existing = find_existing_pdf(out_dir, it.arnumber)
                if existing is not None:
                    writer.writerow(
                        [
                            it.arnumber,
                            it.source_url,
                            "SKIP",
                            str(existing),
                            "File already exists",
                        ]
                    )
                    pbar.update(1)
                    continue
            to_download.append(it)

        # Multi-threaded download
        workers = int(args.workers) if getattr(args, "workers", None) else 1
        if workers < 1:
            workers = 1

        if workers == 1:
            for it in to_download:
                row = worker(it)
                writer.writerow(list(row))
                if row[2] == "OK":
                    ok += 1
                pbar.update(1)
        else:
            with ThreadPoolExecutor(max_workers=workers) as ex:
                futures = [ex.submit(worker, it) for it in to_download]
                for fut in as_completed(futures):
                    row = fut.result()
                    writer.writerow(list(row))
                    if row[2] == "OK":
                        ok += 1
                    pbar.update(1)

    pbar.close()

    print(f"[i] Download completed: {ok} succeeded, {total - ok} failed/skipped.")

    return 0


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Download IEEE Xplore PDFs from a text list of URLs."
    )

    p.add_argument(
        "--input",
        default="paperlist.txt",
        help="Path to the text file containing IEEE Xplore URLs.",
    )
    p.add_argument(
        "--out",
        default="pdfs",
        help="Output directory for downloaded PDFs.",
    )
    p.add_argument(
        "--cookies",
        default=None,
        help="Path to Netscape cookies.txt to authenticate requests mode.",
    )
    p.add_argument(
        "--timeout",
        type=int,
        default=30,
        help="(requests) HTTP timeout in seconds.",
    )
    p.add_argument(
        "--retries",
        type=int,
        default=1,
        help="(requests) Max retries per URL.",
    )
    p.add_argument(
        "--workers",
        type=int,
        default=4,
        help="(requests) Parallel worker threads (use 1 to disable multithreading).",
    )
    p.add_argument(
        "--delay",
        type=float,
        default=0.2,
        help="Delay between papers in seconds.",
    )
    p.add_argument(
        "--skip-existing",
        action="store_true",
        help="Skip if the target PDF already exists.",
    )
    p.add_argument(
        "--user-agent",
        default="Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36",
        help="User-Agent string.",
    )
    p.add_argument(
        "--report",
        default="download_report.csv",
        help="CSV report path.",
    )
    return p.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    args = parse_args(argv)

    return run_downloader(args)


if __name__ == "__main__":
    raise SystemExit(main())
