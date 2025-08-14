# linkedin_agent_playwright.py
# ============================
#
# Playwright-based LinkedIn automator:
# - Prioritizes job POSTER (/in/...) from job cards; fallback to company HR if no poster.
# - Uses HF LLM to generate short, relevant comments (token from .env or .enc).
# - Types the comment and explicitly CLICKS the Post/Comment button (with retries).
# - Verbose terminal logs for every step.
# - Skips any profile already attempted (tracked in connections.json).
#
# Setup (first time):
#   pip install playwright python-dotenv requests
#   playwright install chromium
#
# Run:
#   python3 linkedin_agent_playwright.py
#
# .env (or .enc) should include:
#   HF_TOKEN=hf_xxx
#   HF_MODEL=google/flan-t5-small

from __future__ import annotations

import json
import os
import re
import sys
import time
import random
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import List, Optional, Tuple

# ---------- lightweight deps ----------
def _ensure(pkg: str, import_name: Optional[str] = None):
    try:
        __import__(import_name or pkg)
        return
    except Exception:
        import subprocess
        print(f"[STEP] Installing missing package: {pkg} ...")
        subprocess.check_call([sys.executable, "-m", "pip", "install", pkg])
        __import__(import_name or pkg)

_ensure("requests")
_ensure("python-dotenv", "dotenv")
_ensure("playwright")

import requests
from dotenv import load_dotenv
from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout

# -------------- logging helpers --------------
def log(tag: str, msg: str):
    print(f"[{tag}] {msg}")

def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")

def _sleep(a=0.3, b=0.9):
    time.sleep(random.uniform(a, b))

# -------------- env / token -------------------
def _load_hf_token() -> Optional[str]:
    tok = os.environ.get("HF_TOKEN")
    if tok:
        return tok.strip()

    load_dotenv(override=False)
    tok = os.environ.get("HF_TOKEN")
    if tok:
        return tok.strip()

    enc = Path(".enc")
    if enc.exists():
        try:
            raw = enc.read_text(encoding="utf-8").strip()
            if not raw:
                return None
            if "=" in raw:
                for line in raw.splitlines():
                    line = line.strip()
                    if not line or line.startswith("#"):
                        continue
                    if line.startswith("HF_TOKEN="):
                        return line.split("=", 1)[1].strip()
            return raw
        except Exception:
            return None
    return None

# -------------- config ------------------------
@dataclass
class Config:
    credentials_path: str = "credentials.json"
    comments_path: str = "comment_history.json"
    connections_path: str = "connections.json"
    headless: bool = False
    jobs_to_scan: int = 40
    companies_per_day: int = 15
    targets_per_company: int = 8
    user_agent: str = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                       "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
    hf_model: str = os.environ.get("HF_MODEL", "google/flan-t5-small")

# -------------- core agent --------------------
class LinkedInAgentPW:
    _JOB_PAT = re.compile(
        r"\b(hiring|we(?:’|'|)re hiring|apply|opening|open role|role(s)?|position(s)?|vacancy|vacancies|careers?|"
        r"join our team|referrals?|job(s)?|send (?:me|us) your cv|looking for|candidate(s)?)\b",
        re.IGNORECASE
    )

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.hf_token = _load_hf_token()
        self.context = None
        self.browser = None
        self.page = None

        # state & files
        self.credentials = self._load_credentials()
        self.comment_history = self._load_json(cfg.comments_path, {})
        self.connections = self._load_json(cfg.connections_path, {})
        self.sent_invites = 0
        self.posted_comments = 0

    # ---------- file helpers ----------
    def _load_credentials(self):
        p = Path(self.cfg.credentials_path)
        if not p.exists():
            raise FileNotFoundError(f"Missing {p}. Put JSON with 'email' and 'password'.")
        data = json.loads(p.read_text(encoding="utf-8"))
        if "email" not in data or "password" not in data:
            raise KeyError("credentials.json must contain 'email' and 'password'")
        return {"email": data["email"], "password": data["password"]}

    def _load_json(self, path: str, default):
        p = Path(path)
        if not p.exists():
            return default
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return default

    def _save_json(self, path: str, obj):
        Path(path).write_text(json.dumps(obj, indent=2), encoding="utf-8")

    def _save_comment_history(self):
        self._save_json(self.cfg.comments_path, self.comment_history)

    def _save_connections(self):
        self._save_json(self.cfg.connections_path, self.connections)

    # ---------- browser ----------
    def _setup(self):
        log("STEP", "Launching Playwright Chromium...")
        playwright = sync_playwright().start()
        self.browser = playwright.chromium.launch(headless=self.cfg.headless, args=["--start-maximized"])
        self.context = self.browser.new_context(
            user_agent=self.cfg.user_agent,
            viewport={"width": 1366, "height": 960},
            locale="en-US",
            timezone_id="UTC",
        )
        self.page = self.context.new_page()
        log("OK", "Browser & context ready.")

    def _teardown(self):
        log("STEP", "Closing browser...")
        try:
            if self.context:
                self.context.close()
            if self.browser:
                self.browser.close()
        finally:
            self.context = None
            self.browser = None
            self.page = None
        log("OK", "Browser closed.")

    # ---------- utils ----------
    def _already_attempted(self, profile_url: str) -> bool:
        key = self._normalize_profile_url(profile_url)
        return key in self.connections

    def _mark_connected(self, profile_url: str, reason: str):
        key = self._normalize_profile_url(profile_url)
        self.connections[key] = {"status": reason, "updated_at": _now_iso()}
        self._save_connections()

    def _should_comment(self, profile_url: str) -> bool:
        entry = self.comment_history.get(profile_url)
        if entry is None:
            return True
        if entry["count"] >= 5:
            return False
        try:
            last = datetime.fromisoformat(entry["last_commented"])
        except ValueError:
            return True
        return datetime.now() - last >= timedelta(days=2)

    def _record_comment(self, profile_url: str):
        entry = self.comment_history.setdefault(profile_url, {"count": 0, "last_commented": ""})
        entry["count"] += 1
        entry["last_commented"] = datetime.now().isoformat()
        self._save_comment_history()

    @staticmethod
    def _normalize_profile_url(url: str) -> str:
        try:
            # normalize /in/slug -> full canonical + trailing slash
            if "/in/" in url:
                base = url.split("?")[0].split("#")[0].rstrip("/")
                parts = base.split("/")
                idx = parts.index("in")
                slug = parts[idx + 1]
                return f"https://www.linkedin.com/in/{slug}/"
            return url.split("?")[0].split("#")[0].rstrip("/") + "/"
        except Exception:
            return url

    # ---------- login ----------
    def login(self):
        page = self.page
        log("STEP", "Navigating to LinkedIn login page...")
        page.goto("https://www.linkedin.com/login", wait_until="load", timeout=60000)
        page.fill("#username", self.credentials["email"])
        _sleep()
        page.fill("#password", self.credentials["password"])
        _sleep()
        page.press("#password", "Enter")
        page.wait_for_load_state("networkidle", timeout=60000)
        log("OK", "Submitted login form and loaded dashboard (or prompted).")

    # ---------- jobs -----------
    def open_jobs_search(self, keywords: str, location: str):
        k = requests.utils.quote(keywords)
        l = requests.utils.quote(location)
        url = f"https://www.linkedin.com/jobs/search/?keywords={k}&location={l}"
        log("STEP", f"Open Jobs search: {url}")
        self.page.goto(url, wait_until="domcontentloaded", timeout=60000)
        self.page.wait_for_timeout(3000)
        # try remote filter
        try:
            self.page.get_by_role("button", name=re.compile("Remote", re.I)).click(timeout=2000)
            self.page.wait_for_timeout(1500)
            log("OK", "Applied Remote filter.")
        except Exception:
            log("INFO", "Remote filter not found or not clickable.")

    def harvest_jobs_with_posters(self, need_jobs: int) -> List[Tuple[Optional[str], Optional[str]]]:
        """
        Return list of (poster_profile_url, company_url), harvested from job cards
        """
        page = self.page
        tuples: List[Tuple[Optional[str], Optional[str]]] = []
        seen = set()
        scrolls = 0
        while len(tuples) < need_jobs and scrolls < 20:
            cards = page.locator("//li[contains(@class,'jobs-search-results__list-item')] | //div[contains(@class,'base-card')]")
            count = cards.count()
            log("INFO", f"Job cards visible: {count} (scroll {scrolls})")
            for i in range(count):
                c = cards.nth(i)
                poster = None
                company = None
                # Poster (any /in/ link in the card)
                try:
                    a_post = c.locator(".//a[contains(@href,'/in/')]", has_text=re.compile(".", re.I)).first
                    if a_post and a_post.is_visible():
                        href = a_post.get_attribute("href")
                        if href and "/in/" in href:
                            poster = href.split("?")[0].split("#")[0]
                except Exception:
                    pass
                # Company (any /company/ link)
                try:
                    a_co = c.locator(".//a[contains(@href,'/company/')]", has_text=re.compile(".", re.I)).first
                    if a_co and a_co.is_visible():
                        href = a_co.get_attribute("href")
                        if href and "/company/" in href:
                            company = href.split("?")[0].split("#")[0]
                except Exception:
                    pass

                key = f"{poster or ''}|{company or ''}"
                if (poster or company) and key not in seen:
                    seen.add(key)
                    tuples.append((poster, company))
                    log("INFO", f"Job tuple -> poster: {poster} | company: {company}")
                    if len(tuples) >= need_jobs:
                        break
            # scroll
            page.mouse.wheel(0, 1600)
            page.wait_for_timeout(1800)
            scrolls += 1
        log("OK", f"Collected {len(tuples)} job tuples.")
        return tuples[:need_jobs]

    # ---------- company HR discovery ----------
    def company_people_url(self, company_url: str) -> str:
        base = company_url.split("?")[0].split("#")[0].rstrip("/")
        parts = base.split("/")
        if "company" in parts:
            slug = parts[parts.index("company") + 1]
            return f"https://www.linkedin.com/company/{slug}/people"
        return base + "/people"

    def identify_contacts(self, company_url: str, limit_devs: int) -> Tuple[str, List[str]]:
        page = self.page
        hr_profile = ""
        devs: List[str] = []

        ppl = self.company_people_url(company_url)
        log("STEP", f"Open People tab: {ppl}")
        page.goto(ppl, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(2000)

        # keyword search box
        kw = None
        for sel in [
            "input[placeholder='Search by keyword']",
            "//input[contains(@placeholder,'Search by keyword')]",
            "//input[@type='text' and not(@aria-hidden='true')]",
        ]:
            try:
                kw = page.locator(sel).first
                if kw and kw.is_visible():
                    break
            except Exception:
                continue
        if not kw or not kw.is_visible():
            log("WARN", "People keyword search not found.")
            return hr_profile, devs

        def _search(term: str, limit: int) -> List[str]:
            try:
                kw.click()
                kw.fill("")
                kw.type(term, delay=30)
                kw.press("Enter")
                page.wait_for_timeout(1800)
                links = page.locator("//a[contains(@href,'/in/')]")
                out = []
                for j in range(min(40, links.count())):
                    href = links.nth(j).get_attribute("href")
                    if href and "/in/" in href and href not in out:
                        out.append(href)
                        if len(out) >= limit:
                            break
                log("INFO", f"Search '{term}' -> {len(out)} profiles")
                return out
            except Exception:
                return []

        for term in ["recruiter", "talent acquisition", "human resources", "HR"]:
            hits = _search(term, 1)
            if hits:
                hr_profile = hits[0]; break

        for term in ["software engineer", "software developer", "backend engineer", "ruby on rails"]:
            if len(devs) >= limit_devs:
                break
            hits = _search(term, limit_devs - len(devs))
            for h in hits:
                if h not in devs:
                    devs.append(h)
                if len(devs) >= limit_devs:
                    break

        log("OK", f"Contacts found — HR: {bool(hr_profile)} | Devs: {len(devs)}")
        return hr_profile, devs

    # ---------- connect ----------
    def send_connection_request(self, profile_url: str) -> bool:
        page = self.page
        norm = self._normalize_profile_url(profile_url)
        if self._already_attempted(norm):
            log("SKIP", f"Already attempted/connected with {norm}")
            return False

        log("INFO", f"I’m going to send a connection request to: {norm}")
        page.goto(norm, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(2500)

        # Try More → Connect
        def modal_send_if_present() -> bool:
            for name in ["Send now", "Send", "Send without a note", "Done"]:
                try:
                    btn = page.get_by_role("button", name=re.compile(name, re.I))
                    if btn.is_visible():
                        btn.click()
                        page.wait_for_timeout(400)
                        return True
                except Exception:
                    continue
            return False

        def open_more_menu() -> bool:
            for name in ["More", "More actions"]:
                try:
                    btn = page.get_by_role("button", name=re.compile(name, re.I))
                    if btn.is_visible():
                        btn.click()
                        page.wait_for_timeout(600)
                        return True
                except Exception:
                    continue
            return False

        def click_connect_in_menu() -> bool:
            try:
                item = page.get_by_role("menuitem").filter(has_text=re.compile(r"^Connect$", re.I)).first
                if item and item.is_visible():
                    item.click()
                    page.wait_for_timeout(600)
                    return True
            except Exception:
                pass
            # broader
            try:
                any_btn = page.locator("//span[normalize-space()='Connect']/ancestor::*[self::button or self::a]")
                if any_btn and any_btn.first.is_visible():
                    any_btn.first.click()
                    page.wait_for_timeout(600)
                    return True
            except Exception:
                pass
            return False

        sent = False
        if open_more_menu():
            if click_connect_in_menu():
                if modal_send_if_present():
                    sent = True
                else:
                    log("INFO", "Invite modal requires extra info (email). Skipping.")
            else:
                log("INFO", "No 'Connect' in More menu. Trying inline button...")

        if not sent:
            try:
                btn = page.get_by_role("button", name=re.compile("Connect", re.I))
                if btn and btn.is_visible():
                    btn.click()
                    page.wait_for_timeout(600)
                    if modal_send_if_present():
                        sent = True
                    else:
                        log("INFO", "Inline invite requires extra info (email). Skipping.")
            except Exception:
                pass

        if sent:
            self.sent_invites += 1
            self._mark_connected(norm, "sent")
            log("OK", f"Connection request sent to {norm}")
            return True
        else:
            self._mark_connected(norm, "no_connect")
            log("WARN", "Connect not available or failed. Marking to avoid retry.")
            return False

    # ---------- comment ----------
    def _is_job_post(self, text: str) -> bool:
        return bool(text and self._JOB_PAT.search(text))

    def _hf_generate_comment(self, post_text: str) -> Optional[str]:
        if not self.hf_token:
            log("SKIP", "HF token not found. Using heuristic.")
            return None
        prompt = (
            "Write a short, professional LinkedIn comment (max 2 sentences, no emojis, no hashtags). "
            "Be supportive and specific to this post:\n\n"
            f"{(post_text or '').strip()[:800]}\n\nComment:"
        )
        try:
            log("STEP", "HF inference for comment...")
            resp = requests.post(
                f"https://api-inference.huggingface.co/models/{self.cfg.hf_model}",
                headers={"Authorization": f"Bearer {self.hf_token}"},
                json={"inputs": prompt, "parameters": {"max_new_tokens": 48, "temperature": 0.7}},
                timeout=18,
            )
            if resp.status_code == 200:
                out = resp.json()
                if isinstance(out, list) and out and "generated_text" in out[0]:
                    text = out[0]["generated_text"]
                else:
                    text = str(out)
                text = (text or "").split("Comment:")[-1].strip()
                lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
                text = " ".join(lines)[:260]
                log("OK", f"LLM comment: {text}")
                return text
            log("WARN", f"HF non-200: {resp.status_code} {resp.text[:120]}")
        except Exception as e:
            log("WARN", f"HF request failed: {e}")
        return None

    def _heuristic_comment(self, post_text: str) -> str:
        if not post_text:
            return "Great share—appreciate the insight."
        words = [w.strip(",.:-!()[]{}\"'").lower() for w in post_text.split()]
        if any(k in words for k in ["launch", "release", "shipped", "announce"]):
            return "Congrats on the launch—exciting milestone!"
        if any(k in words for k in ["opensource", "open-source", "community"]):
            return "Open-source wins—thanks for pushing the community forward."
        if any(k in words for k in ["learned", "insight", "lessons", "tips"]):
            return "Solid insights—thanks for sharing your take."
        topic = next((w for w in words if len(w) > 5), "this")
        return f"Nice perspective on {topic}—thanks for sharing."

    def _open_posts_tab(self) -> bool:
        page = self.page
        # Try Activity
        try:
            link = page.locator("//a[contains(@href,'recent-activity')]").first
            if link and link.is_visible():
                link.click()
                page.wait_for_timeout(2000)
                log("OK", "Opened Activity.")
        except Exception:
            pass
        # Prefer Posts
        for loc in [
            "//a[contains(@href,'recent-activity/shares')]",
            "//button[.//span[normalize-space()='Posts']]",
            "//a[normalize-space()='Posts']",
        ]:
            try:
                el = page.locator(loc).first
                if el and el.is_visible():
                    el.click()
                    page.wait_for_timeout(2000)
                    log("OK", "Filtered to Posts.")
                    return True
            except Exception:
                continue
        log("INFO", "Using general activity feed (Posts tab not found).")
        return True

    def _extract_first_post_text(self) -> str:
        page = self.page
        candidates = [
            "//div[contains(@data-urn,'activity')][1]//span[contains(@class,'break-words')]",
            "(//div[contains(@data-urn,'activity')]//div[contains(@class,'feed-shared-update-v2__commentary')])[1]",
            "(//article[contains(@data-urn,'activity')]//span)[1]",
            "(//div[contains(@class,'feed-shared-update-v2')])[1]//span",
        ]
        for xp in candidates:
            try:
                el = page.locator(xp).first
                if el and el.is_visible():
                    txt = el.inner_text().strip()
                    if txt:
                        log("OK", f"Extracted first post text ({len(txt)} chars).")
                        return txt[:1000]
            except Exception:
                continue
        log("WARN", "Could not extract first post text.")
        return ""

    def _click_comment_submit(self) -> bool:
        page = self.page
        candidates = [
            "//button[.//span[normalize-space()='Post'] and not(@disabled)]",
            "//button[normalize-space()='Post' and not(@disabled)]",
            "//button[.//span[normalize-space()='Comment'] and not(@disabled)]",
            "//button[normalize-space()='Comment' and not(@disabled)]",
            "(//div[contains(@class,'comments-comment') or contains(@class,'editor')]//button[not(@disabled)])[1]",
        ]
        for _ in range(3):
            for xp in candidates:
                try:
                    btn = page.locator(xp).first
                    if btn and btn.is_visible():
                        btn.click()
                        page.wait_for_timeout(400)
                        log("OK", "Clicked Post/Comment button.")
                        return True
                except Exception:
                    continue
            page.wait_for_timeout(300)
        # Ctrl+Enter fallback
        try:
            page.keyboard.press("Control+Enter")
            page.wait_for_timeout(400)
            log("OK", "Submitted via Ctrl+Enter fallback.")
            return True
        except Exception:
            return False

    def comment_on_recent_post(self, profile_url: str):
        page = self.page
        norm = self._normalize_profile_url(profile_url)
        if not self._should_comment(norm):
            log("SKIP", f"Comment freq limit reached for {norm}")
            return

        log("STEP", f"Open profile to comment: {norm}")
        page.goto(norm, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(2000)

        if not self._open_posts_tab():
            log("WARN", "Could not open Posts tab; skipping comment.")
            return

        page.mouse.wheel(0, 600)
        page.wait_for_timeout(1200)

        text = self._extract_first_post_text()
        if self._is_job_post(text):
            log("SKIP", "First post looks like a job post — skipping comment.")
            return

        comment = (self._hf_generate_comment(text) or self._heuristic_comment(text)).strip()
        comment = " ".join(comment.split())[:260]
        log("INFO", f"Prepared comment: {comment}")

        try:
            # open comment editor
            btn = page.get_by_role("button", name=re.compile("Comment", re.I)).first
            if not btn or not btn.is_visible():
                btns = page.locator("//button[contains(@aria-label, 'Comment')]").first
                if not btns or not btns.is_visible():
                    log("WARN", "No comment button found; skipping.")
                    return
                btn = btns
            btn.click()
            page.wait_for_timeout(400)

            # find input
            editor = page.locator("//textarea[contains(@aria-label, 'Add a comment')]").first
            if not editor or not editor.is_visible():
                editor = page.locator("//div[@role='textbox' and @contenteditable='true']").first
            if not editor or not editor.is_visible():
                log("WARN", "Comment input not found; skipping.")
                return

            editor.click()
            page.wait_for_timeout(200)
            editor.fill("")  # clear if textarea
            page.keyboard.type(comment, delay=25)
            page.wait_for_timeout(300)

            if self._click_comment_submit():
                self.posted_comments += 1
                self._record_comment(norm)
                log("OK", f"Comment posted on {norm}")
            else:
                log("WARN", "Could not find submit button; retry once...")
                btn.click()
                page.wait_for_timeout(300)
                editor = page.locator("//textarea[contains(@aria-label, 'Add a comment')]").first or \
                         page.locator("//div[@role='textbox' and @contenteditable='true']").first
                if editor and editor.is_visible():
                    editor.click()
                    page.keyboard.type(comment, delay=25)
                    if self._click_comment_submit():
                        self.posted_comments += 1
                        self._record_comment(norm)
                        log("OK", f"Comment posted on retry for {norm}")
                    else:
                        log("ERR", "Submit failed after retry; skipping.")
        except Exception as e:
            log("ERR", f"Failed to post comment: {e}")

    # ---------- main flow ----------
    def run_daily(self):
        self._setup()
        try:
            self.login()

            # Search: US remote RoR
            self.open_jobs_search("remote ruby on rails", "United States")

            job_tuples = self.harvest_jobs_with_posters(self.cfg.jobs_to_scan)

            processed_companies = 0
            seen_companies = set()

            for i, (poster, company) in enumerate(job_tuples, start=1):
                log("STEP", f"Job tuple {i}/{len(job_tuples)} -> poster: {poster} | company: {company}")

                # A) Try poster first
                if poster:
                    pnorm = self._normalize_profile_url(poster)
                    if not self._already_attempted(pnorm):
                        sent = self.send_connection_request(pnorm)
                        if sent:
                            self.comment_on_recent_post(pnorm)
                    else:
                        log("SKIP", f"Already attempted poster: {pnorm}")
                else:
                    log("INFO", "No poster profile on this job.")

                # B) Fallback to company HR (respect daily company cap)
                if company and processed_companies < self.cfg.companies_per_day:
                    ckey = company.split("?")[0].split("#")[0]
                    if ckey not in seen_companies:
                        seen_companies.add(ckey)
                        processed_companies += 1
                        log("STEP", f"Processing company ({processed_companies}/{self.cfg.companies_per_day}): {ckey}")
                        hr, devs = self.identify_contacts(ckey, limit_devs=max(0, self.cfg.targets_per_company - 1))
                        targets: List[str] = []
                        if hr:
                            targets.append(hr)
                        targets.extend(devs)
                        targets = targets[: self.cfg.targets_per_company]

                        if not targets:
                            log("WARN", "No contacts found; next.")
                            continue

                        for t_i, url in enumerate(targets, start=1):
                            norm = self._normalize_profile_url(url)
                            if self._already_attempted(norm):
                                log("SKIP", f"({t_i}/{len(targets)}) Already attempted: {norm}")
                                continue
                            log("STEP", f"({t_i}/{len(targets)}) Target profile: {norm}")
                            sent = self.send_connection_request(norm)
                            if sent:
                                self.comment_on_recent_post(norm)
                            _sleep(1.8, 2.8)
                        log("OK", f"Finished company {processed_companies}/{self.cfg.companies_per_day}")
                else:
                    if not company:
                        log("INFO", "No company link on this job.")
                    else:
                        log("INFO", "Daily company limit reached.")

            log("OK", f"Daily run complete. Invites sent: {self.sent_invites} | Comments posted: {self.posted_comments}")
        finally:
            self._teardown()

# ---------------- entry ----------------
def main():
    cfg = Config(
        headless=False,                # set True to run headless
        jobs_to_scan=60,               # tune as you like
        companies_per_day=20,
        targets_per_company=8,
    )
    agent = LinkedInAgentPW(cfg)
    agent.run_daily()

if __name__ == "__main__":
    main()
