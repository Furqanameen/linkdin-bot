# linkedin_agent.py
# ===================
#
# Verbose, resilient LinkedIn automator:
# - Prints EVERY major step to terminal ([STEP]/[INFO]/[OK]/[SKIP]/[WARN]/[ERR]).
# - Searches US remote RoR jobs -> collects up to 5 companies/day (scrolls if needed).
# - For each company: finds 1 HR + up to 5 devs.
# - Skips profiles already attempted (no pauses) and continues.
# - Sends connection (no prompts), logs result.
# - If request sent: opens posts, classifies content (skip job posts), generates comment via HF LLM or heuristic,
#   types it, then CLICKS the Post/Comment button (with retries).
# - Reads HF token from .env or .enc (or env var).
# - Auto-installs 'requests' and 'python-dotenv' if missing.

from __future__ import annotations

import json
import os
import sys
import time
import random
import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.parse import quote_plus, urlparse

# --------- minimal auto-install for lightweight deps ----------
def _ensure(package: str, import_name: Optional[str] = None):
    try:
        __import__(import_name or package)
        return
    except Exception:
        import subprocess
        print(f"[STEP] Installing missing package: {package} ...")
        subprocess.check_call([sys.executable, "-m", "pip", "install", package])
        __import__(import_name or package)

_ensure("requests")
_ensure("python-dotenv", "dotenv")

import requests
from dotenv import load_dotenv

from selenium import webdriver
from selenium.common.exceptions import (
    NoSuchElementException,
    SessionNotCreatedException,
    TimeoutException,
)
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.chrome.options import Options
from selenium.webdriver import ActionChains
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC

try:
    from webdriver_manager.chrome import ChromeDriverManager
except ImportError:
    ChromeDriverManager = None  # type: ignore

# ---------------------- logging helpers ----------------------
def log(tag: str, msg: str) -> None:
    print(f"[{tag}] {msg}")

def _sleep(a=0.3, b=0.9):
    time.sleep(random.uniform(a, b))

def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")

def _rand_jitter(px: int = 16) -> dict:
    return {"x": random.randint(-px, px), "y": random.randint(-px, px)}

# ---------------------- env/token ----------------------
def _load_hf_token() -> Optional[str]:
    """
    Load HF token from:
      1) environment HF_TOKEN
      2) .env (HF_TOKEN=...)
      3) .enc (either HF_TOKEN=... or raw token on first line)
    """
    tok = os.environ.get("HF_TOKEN")
    if tok:
        return tok.strip()

    load_dotenv(override=False)
    tok = os.environ.get("HF_TOKEN")
    if tok:
        return tok.strip()

    enc_path = Path(".enc")
    if enc_path.exists():
        try:
            raw = enc_path.read_text(encoding="utf-8").strip()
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

# ====================== Agent ======================
class LinkedInAgent:
    def __init__(
        self,
        credentials_path: str = "credentials.json",
        comments_path: str = "comment_history.json",
        connections_path: str = "connections.json",
        headless: bool = False,
        companies_per_day: int = 5,
    ) -> None:
        self.credentials_path = Path(credentials_path)
        self.comments_path = Path(comments_path)
        self.connections_path = Path(connections_path)
        self.headless = headless
        self.driver: Optional[webdriver.Chrome] = None

        self.credentials = self._load_credentials()
        self.comment_history = self._load_json_file(self.comments_path, {})
        self.connections = self._load_json_file(self.connections_path, {})

        self.hf_token = _load_hf_token()
        self.hf_model = os.environ.get("HF_MODEL", "google/flan-t5-small")

        self.max_companies = companies_per_day
        self.sent_invites = 0
        self.posted_comments = 0

    # ---------- config & state ----------
    def _load_credentials(self) -> Dict[str, str]:
        if not self.credentials_path.exists():
            raise FileNotFoundError(
                f"Credentials file {self.credentials_path} not found. "
                "Create a JSON file with 'email' and 'password' keys."
            )
        with self.credentials_path.open("r", encoding="utf-8") as f:
            data = json.load(f)
        if "email" not in data or "password" not in data:
            raise KeyError("Credentials JSON must contain 'email' and 'password'.")
        return {"email": data["email"], "password": data["password"]}

    def _load_json_file(self, path: Path, default):
        if path.exists():
            try:
                with path.open("r", encoding="utf-8") as f:
                    return json.load(f)
            except json.JSONDecodeError:
                return default
        return default

    def _save_json_file(self, path: Path, obj) -> None:
        with path.open("w", encoding="utf-8") as f:
            json.dump(obj, f, indent=2)

    def _save_comment_history(self) -> None:
        self._save_json_file(self.comments_path, self.comment_history)

    def _save_connections(self) -> None:
        self._save_json_file(self.connections_path, self.connections)

    # ---------- driver ----------
    def _setup_driver(self) -> None:
        log("STEP", "Starting Chrome WebDriver...")
        options = Options()
        if self.headless:
            options.add_argument("--headless=new")
        options.add_argument("--no-sandbox")
        options.add_argument("--disable-dev-shm-usage")
        options.add_argument("--disable-blink-features=AutomationControlled")
        options.add_argument("--window-size=1400,1000")
        options.add_argument("--disable-gpu")
        options.add_argument("--lang=en-US,en")
        options.add_argument("--user-agent=Mozilla/5.0 (X11; Linux x86_64) "
                             "AppleWebKit/537.36 (KHTML, like Gecko) "
                             "Chrome/120.0.0.0 Safari/537.36")

        chromedriver_path = os.environ.get("CHROMEDRIVER_PATH")
        if chromedriver_path and Path(chromedriver_path).exists():
            try:
                self.driver = webdriver.Chrome(service=Service(chromedriver_path), options=options)
                log("OK", "WebDriver started using provided CHROMEDRIVER_PATH.")
                return
            except SessionNotCreatedException:
                log("WARN", "Provided chromedriver mismatch. Falling back to webdriver-manager.")

        if ChromeDriverManager is None:
            raise ImportError("Install webdriver-manager: pip install webdriver-manager")

        try:
            driver_path = ChromeDriverManager().install()
            self.driver = webdriver.Chrome(service=Service(driver_path), options=options)
            log("OK", "WebDriver started with webdriver-manager.")
        except SessionNotCreatedException as e:
            log("ERR", f"ChromeDriver/Chrome version mismatch: {e}")
            sys.exit(1)

    def _teardown_driver(self) -> None:
        if self.driver:
            log("STEP", "Shutting down WebDriver...")
            try:
                self.driver.quit()
            finally:
                self.driver = None
            log("OK", "WebDriver closed.")

    # ---------- utils ----------
    def _dismiss_popups(self) -> None:
        if not self.driver:
            return
        selectors = [
            "//button[contains(@aria-label, 'Dismiss')]",
            "//button[contains(@aria-label, 'Close')]",
            "//button[contains(@aria-label, 'Got it')]",
            "//button[contains(@aria-label, 'No thanks')]",
            "//button[contains(@aria-label, 'Skip')]",
            "//button[@data-control-name='overlay.close']",
            "//button[contains(., 'Accept')]",
            "//button[contains(., 'Agree')]",
        ]
        for xp in selectors:
            try:
                btns = self.driver.find_elements(By.XPATH, xp)
                for b in btns:
                    if b.is_displayed():
                        b.click()
                        _sleep(0.2, 0.5)
            except Exception:
                continue

    def _wait_dom_ready(self, timeout: int = 20) -> None:
        if not self.driver:
            return
        WebDriverWait(self.driver, timeout).until(
            lambda d: d.execute_script("return document.readyState") == "complete"
        )

    def _safe_get(self, url: str, timeout_ready: int = 20) -> None:
        if not self.driver:
            raise RuntimeError("Driver not initialised")
        log("STEP", f"Open: {url}")
        self.driver.get(url)
        self._wait_dom_ready(timeout_ready)
        time.sleep(1)
        self._dismiss_popups()

    def _company_people_url(self, any_company_url: str) -> str:
        try:
            base = any_company_url.split("?", 1)[0].split("#", 1)[0].rstrip("/")
            parts = base.split("/")
            if "company" in parts:
                idx = parts.index("company")
                if len(parts) > idx + 1:
                    slug = parts[idx + 1]
                    return f"https://www.linkedin.com/company/{slug}/people"
        except Exception:
            pass
        return (any_company_url.rstrip("/")) + "/people"

    def _normalize_profile_url(self, url: str) -> str:
        parsed = urlparse(url)
        path = parsed.path
        if path.startswith("/in/"):
            segs = [s for s in path.split("/") if s]
            if len(segs) >= 2:
                slug = segs[1]
                return f"https://www.linkedin.com/in/{slug}/"
        return f"{parsed.scheme}://{parsed.netloc}{path}".rstrip("/") + "/"

    # ---------- core interactions ----------
    def login(self) -> None:
        if not self.driver:
            raise RuntimeError("Driver not initialised")
        log("STEP", "Navigating to LinkedIn login page...")
        self.driver.get("https://www.linkedin.com/login")
        _sleep(1.5, 2.5)
        email_field = self.driver.find_element(By.ID, "username")
        pw_field = self.driver.find_element(By.ID, "password")
        email_field.clear(); email_field.send_keys(self.credentials["email"])
        _sleep()
        pw_field.clear(); pw_field.send_keys(self.credentials["password"])
        _sleep()
        pw_field.send_keys(Keys.RETURN)
        log("OK", "Submitted login form. Waiting for dashboard to load...")
        time.sleep(5)
        self._dismiss_popups()

    def _open_direct_jobs_url(self, keywords: str, location: str) -> None:
        if not self.driver:
            raise RuntimeError("Driver not initialised")
        k = quote_plus(keywords); l = quote_plus(location)
        url = f"https://www.linkedin.com/jobs/search/?keywords={k}&location={l}"
        log("STEP", f"Opening Jobs search: {url}")
        self.driver.get(url)
        time.sleep(6)
        self._dismiss_popups()
        try:
            remote_btns = self.driver.find_elements(By.XPATH, "//button[contains(@aria-label, 'Remote')]")
            if remote_btns:
                remote_btns[0].click()
                time.sleep(2)
                self._dismiss_popups()
                log("OK", "Applied Remote filter.")
        except Exception:
            log("WARN", "Remote filter not available/failed.")

    def _harvest_companies_from_jobs(self, need: int = 5, max_scrolls: int = 6) -> List[str]:
        """Collect company hrefs from job cards, trying to scroll to reach 'need' items."""
        links: List[str] = []
        seen = set()
        for i in range(max_scrolls):
            cards = self.driver.find_elements(By.CSS_SELECTOR, 'a[data-tracking-control-name]')
            for a in cards:
                try:
                    tracking = a.get_attribute("data-tracking-control-name") or ""
                    if "company-name" in tracking:
                        href = a.get_attribute("href")
                        if href and href not in seen:
                            seen.add(href)
                            links.append(href)
                            log("INFO", f"Found company link: {href}")
                            if len(links) >= need:
                                return links[:need]
                except Exception:
                    continue
            self.driver.execute_script("window.scrollBy(0, 1200);")
            time.sleep(2)
        # fallback generic anchors
        if len(links) < need:
            more = self.driver.find_elements(By.XPATH, "//a[contains(@href, '/company/')]")
            for a in more:
                href = a.get_attribute("href")
                if href and href not in seen:
                    seen.add(href)
                    links.append(href)
                    log("INFO", f"Found (fallback) company link: {href}")
                if len(links) >= need:
                    break
        return links[:need]

    def search_remote_jobs(
        self,
        keywords: str = "remote ruby on rails",
        location: str = "United States",
        use_direct: bool = True,
    ) -> List[str]:
        if not self.driver:
            raise RuntimeError("Driver not initialised")
        log("STEP", "Starting job search for remote roles...")
        if use_direct:
            self._open_direct_jobs_url(keywords, location)
        else:
            self._open_direct_jobs_url(keywords, location)

        companies = self._harvest_companies_from_jobs(need=self.max_companies, max_scrolls=10)
        log("OK", f"Identified {len(companies)} companies for engagement.")
        return companies[: self.max_companies]

    def identify_contacts(self, company_url: str) -> Tuple[str, List[str]]:
        if not self.driver:
            raise RuntimeError("Driver not initialised")
        hr_profile = ""
        dev_profiles: List[str] = []

        people_url = self._company_people_url(company_url)
        log("STEP", f"Open People tab: {people_url}")
        self._safe_get(people_url)

        # ensure we're on people
        people_tab_xpaths = [
            "//a[contains(@data-control-name, 'people')]",
            "//a[contains(@href, '/people') and contains(@class, 'ember-view')]",
            "//a[contains(@href, '/people')]",
        ]
        for xp in people_tab_xpaths:
            try:
                tab = WebDriverWait(self.driver, 6).until(EC.element_to_be_clickable((By.XPATH, xp)))
                if "/people" not in self.driver.current_url:
                    tab.click()
                    self._wait_dom_ready(12)
                    time.sleep(1.2)
                    self._dismiss_popups()
                break
            except Exception:
                continue

        keyword_box = None
        for by, sel in [
            (By.CSS_SELECTOR, 'input[placeholder="Search by keyword"]'),
            (By.XPATH, "//input[contains(@placeholder, 'Search by keyword')]"),
            (By.XPATH, "//input[@type='text' and not(@aria-hidden='true')]"),
        ]:
            try:
                keyword_box = WebDriverWait(self.driver, 8).until(EC.visibility_of_element_located((by, sel)))
                break
            except TimeoutException:
                continue

        if not keyword_box:
            log("WARN", "No People keyword search; company likely restricts People view.")
            return hr_profile, dev_profiles

        def _search(term: str, limit: int) -> List[str]:
            try:
                keyword_box.click()
                keyword_box.send_keys(Keys.CONTROL, "a")
                keyword_box.send_keys(Keys.BACKSPACE)
                time.sleep(0.2)
                keyword_box.send_keys(term)
                time.sleep(0.2)
                keyword_box.send_keys(Keys.RETURN)
                time.sleep(1.6)
                self._wait_dom_ready(12)
                time.sleep(0.6)
                links = self.driver.find_elements(By.XPATH, "//a[contains(@href, '/in/')]")
                out = []
                for a in links:
                    href = a.get_attribute("href")
                    if href and "/in/" in href and href not in out:
                        out.append(href)
                        if len(out) >= limit:
                            break
                log("INFO", f"Search '{term}' -> {len(out)} profiles")
                return out
            except Exception:
                return []

        # HR
        for term in ["recruiter", "talent acquisition", "human resources", "HR"]:
            hits = _search(term, 1)
            if hits:
                hr_profile = hits[0]
                break

        # Devs
        for term in ["software engineer", "software developer", "backend engineer", "ruby on rails"]:
            if len(dev_profiles) >= 5:
                break
            hits = _search(term, 5 - len(dev_profiles))
            for h in hits:
                if h not in dev_profiles:
                    dev_profiles.append(h)
                if len(dev_profiles) >= 5:
                    break

        log("OK", f"Contacts found — HR: {bool(hr_profile)} | Devs: {len(dev_profiles)}")
        return hr_profile, dev_profiles

    # ---------- comment frequency control ----------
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

    def _record_comment(self, profile_url: str) -> None:
        entry = self.comment_history.setdefault(profile_url, {"count": 0, "last_commented": ""})
        entry["count"] += 1
        entry["last_commented"] = datetime.now().isoformat()
        self._save_comment_history()

    # ---------- NLP ----------
    _JOB_PAT = re.compile(
        r"\b(hiring|we(?:’|'|)re hiring|apply|opening|open role|role(s)?|position(s)?|vacancy|vacancies|careers?|"
        r"join our team|referrals?|job(s)?|send (?:me|us) your cv|looking for|candidate(s)?)\b",
        re.IGNORECASE
    )

    def _is_job_post(self, text: str) -> bool:
        if not text:
            return False
        return bool(self._JOB_PAT.search(text))

    def _hf_generate_comment(self, post_text: str) -> Optional[str]:
        if not self.hf_token:
            log("SKIP", "HF token not found. Using heuristic comment.")
            return None
        prompt = (
            "Write a short, professional LinkedIn comment (max 2 sentences, no emojis, no hashtags). "
            "Be supportive and specific to this post:\n\n"
            f"{(post_text or '').strip()[:800]}\n\nComment:"
        )
        try:
            log("STEP", f"HF generate comment via {self.hf_model} ...")
            resp = requests.post(
                f"https://api-inference.huggingface.co/models/{self.hf_model}",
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

    # ---------- posts/helpers ----------
    def _open_posts_tab(self) -> bool:
        if not self.driver:
            return False
        try:
            activity_tab = self.driver.find_element(By.XPATH, "//a[contains(@href, 'recent-activity')]")
            self.driver.execute_script("arguments[0].scrollIntoView({block:'center'});", activity_tab)
            _sleep(0.2, 0.4)
            activity_tab.click()
            time.sleep(3)
            log("OK", "Opened Activity.")
        except Exception:
            log("INFO", "Activity tab not found; may already be on activity.")
        for xp in [
            "//a[contains(@href,'recent-activity/shares')]",
            "//button[.//span[normalize-space()='Posts']]",
            "//a[normalize-space()='Posts']",
        ]:
            try:
                el = WebDriverWait(self.driver, 4).until(EC.element_to_be_clickable((By.XPATH, xp)))
                self.driver.execute_script("arguments[0].scrollIntoView({block:'center'});", el)
                _sleep(0.2, 0.4)
                try:
                    el.click()
                except Exception:
                    self.driver.execute_script("arguments[0].click();", el)
                time.sleep(3)
                log("OK", "Filtered to Posts.")
                return True
            except Exception:
                continue
        log("INFO", "Using general activity feed (Posts tab not found).")
        return True

    def _extract_first_post_text(self) -> str:
        if not self.driver:
            return ""
        candidates = [
            "//div[contains(@data-urn,'activity')][1]//span[contains(@class,'break-words')]",
            "(//div[contains(@data-urn,'activity')]//div[contains(@class,'feed-shared-update-v2__commentary')])[1]",
            "(//article[contains(@data-urn,'activity')]//span)[1]",
            "(//div[contains(@class,'feed-shared-update-v2')])[1]//span",
        ]
        for xp in candidates:
            try:
                el = self.driver.find_element(By.XPATH, xp)
                txt = el.text.strip()
                if txt:
                    log("OK", f"Extracted first post text ({len(txt)} chars).")
                    return txt[:1000]
            except Exception:
                continue
        log("WARN", "Could not extract first post text.")
        return ""

    # ---------- connect & comment ----------
    def _mark_connected(self, profile_url: str, reason: str = "sent") -> None:
        key = self._normalize_profile_url(profile_url)
        self.connections[key] = {"status": reason, "updated_at": _now_iso()}
        self._save_connections()

    def _already_attempted(self, profile_url: str) -> bool:
        key = self._normalize_profile_url(profile_url)
        return key in self.connections

    def send_connection_request(self, profile_url: str) -> bool:
        if not self.driver:
            raise RuntimeError("Driver not initialised")
        norm = self._normalize_profile_url(profile_url)
        if self._already_attempted(norm):
            log("SKIP", f"Already attempted/connected with {norm}")
            return False

        log("INFO", f"I’m going to send a connection request to: {norm}")
        self.driver.get(profile_url)
        time.sleep(5)
        self._dismiss_popups()

        def _modal_send_if_present() -> bool:
            try:
                time.sleep(0.6)
                xps = [
                    "//button[contains(@aria-label, 'Send now')]",
                    "//button[normalize-space()='Send']",
                    "//button[normalize-space()='Send without a note']",
                    "//button[normalize-space()='Done']",
                ]
                for xp in xps:
                    btns = self.driver.find_elements(By.XPATH, xp)
                    for b in btns:
                        if b.is_displayed() and b.is_enabled():
                            b.click(); _sleep(0.3, 0.6)
                            return True
            except Exception:
                pass
            return False

        def _open_more_menu() -> bool:
            for cxp in [
                "//div[contains(@class,'pvs-profile-actions')]",
                "//div[contains(@class,'pv-top-card')]",
                "//div[contains(@class,'pv-top-card-v2-ctas')]",
            ]:
                try:
                    WebDriverWait(self.driver, 6).until(EC.presence_of_element_located((By.XPATH, cxp)))
                    break
                except TimeoutException:
                    continue
            for xp in [
                "//button[.//span[normalize-space()='More']]",
                "//button[contains(@aria-label, 'More actions')]",
                "//button[normalize-space()='More']",
                "//div[contains(@class,'pvs-profile-actions')]//button[contains(@class,'artdeco-dropdown')]",
            ]:
                try:
                    more_btn = WebDriverWait(self.driver, 10).until(EC.element_to_be_clickable((By.XPATH, xp)))
                    self.driver.execute_script("arguments[0].scrollIntoView({block:'center'});", more_btn)
                    ActionChains(self.driver).move_to_element_with_offset(more_btn, **_rand_jitter()).pause(0.2).perform()
                    _sleep(0.2, 0.4)
                    try:
                        more_btn.click()
                    except Exception:
                        self.driver.execute_script("arguments[0].click();", more_btn)
                    menu_loc = (
                        By.XPATH,
                        "//div[@role='menu' and not(contains(@class,'hidden'))]"
                        " | //div[contains(@class,'artdeco-dropdown__content') and contains(@class,'is-open')]",
                    )
                    WebDriverWait(self.driver, 6).until(EC.visibility_of_element_located(menu_loc))
                    return True
                except Exception:
                    continue
            return False

        def _click_connect_in_menu() -> bool:
            try:
                connect_item = WebDriverWait(self.driver, 8).until(EC.visibility_of_element_located((
                    By.XPATH,
                    "//div[@role='menu']//span[normalize-space()='Connect']/ancestor::*[self::button or @role='menuitem' or self::a]"
                )))
            except TimeoutException:
                try:
                    connect_item = self.driver.find_element(
                        By.XPATH,
                        "//span[normalize-space()='Connect']/ancestor::*[self::button or @role='button' or @role='menuitem' or self::a]"
                    )
                except Exception:
                    return False
            try:
                self.driver.execute_script("arguments[0].scrollIntoView({block:'center'});", connect_item)
                _sleep(0.2, 0.4)
                try:
                    connect_item.click()
                except Exception:
                    self.driver.execute_script("arguments[0].click();", connect_item)
                _sleep(0.4, 0.8)
                return True
            except Exception:
                return False

        sent = False
        if _open_more_menu():
            if _click_connect_in_menu():
                if _modal_send_if_present():
                    sent = True
                else:
                    log("INFO", "Invite likely requires extra info (email). Skipping.")
            else:
                log("INFO", "No 'Connect' in More menu. Trying inline button...")

        if not sent:
            try:
                connect_buttons = self.driver.find_elements(By.XPATH, "//button[contains(@aria-label, 'Connect')]")
                if connect_buttons:
                    btn = connect_buttons[0]
                    self.driver.execute_script("arguments[0].scrollIntoView({block:'center'});", btn)
                    _sleep(0.2, 0.4)
                    try:
                        btn.click()
                    except Exception:
                        self.driver.execute_script("arguments[0].click();", btn)
                    _sleep(0.4, 0.8)
                    if _modal_send_if_present():
                        sent = True
                    else:
                        log("INFO", "Inline invite requires extra info (email). Skipping.")
            except Exception:
                pass

        if sent:
            self.sent_invites += 1
            log("OK", f"Connection request sent to {norm}")
            self._mark_connected(norm, reason="sent")
            return True
        else:
            log("WARN", "Connect not available or failed. Marking to avoid retry.")
            self._mark_connected(norm, reason="no_connect")
            return False

    # ---- comment submit with retries ----
    def _click_comment_submit(self) -> bool:
        if not self.driver:
            return False
        candidates = [
            "//button[.//span[normalize-space()='Post'] and not(@disabled)]",
            "//button[normalize-space()='Post' and not(@disabled)]",
            "//button[.//span[normalize-space()='Comment'] and not(@disabled)]",
            "//button[normalize-space()='Comment' and not(@disabled)]",
            "(//div[contains(@class,'comments-comment') or contains(@class,'editor')]//button[not(@disabled) and (@type='submit' or contains(@class,'artdeco-button'))])[1]",
        ]
        for attempt in range(3):
            for xp in candidates:
                try:
                    btn = WebDriverWait(self.driver, 3).until(EC.element_to_be_clickable((By.XPATH, xp)))
                    self.driver.execute_script("arguments[0].scrollIntoView({block:'center'});", btn)
                    ActionChains(self.driver).move_to_element_with_offset(btn, **_rand_jitter(6)).pause(0.1).perform()
                    _sleep(0.1, 0.25)
                    try:
                        btn.click()
                    except Exception:
                        self.driver.execute_script("arguments[0].click();", btn)
                    _sleep(0.25, 0.45)
                    log("OK", "Clicked Post/Comment button.")
                    return True
                except TimeoutException:
                    continue
                except Exception:
                    continue
            _sleep(0.2, 0.4)
        try:
            active = self.driver.switch_to.active_element
            active.send_keys(Keys.CONTROL, Keys.RETURN)
            _sleep(0.25, 0.45)
            log("OK", "Submitted via Ctrl+Enter fallback.")
            return True
        except Exception:
            return False

    def comment_on_recent_post(self, profile_url: str) -> None:
        """
        Profile -> Posts -> FIRST post -> NLP (skip job posts) -> 1–2 line comment -> type -> CLICK SUBMIT.
        """
        if not self.driver:
            raise RuntimeError("Driver not initialised")
        if not self._should_comment(profile_url):
            log("SKIP", f"Comment freq limit reached for {profile_url}")
            return

        log("STEP", f"Open profile to comment: {profile_url}")
        self.driver.get(profile_url)
        time.sleep(5)
        self._dismiss_popups()

        if not self._open_posts_tab():
            log("WARN", "Could not open Posts tab; skipping comment.")
            return

        self.driver.execute_script("window.scrollBy(0, 400);")
        time.sleep(2)

        post_text = self._extract_first_post_text()
        if self._is_job_post(post_text):
            log("SKIP", "First post looks like a job post — skipping comment.")
            return

        comment = (self._hf_generate_comment(post_text) or self._heuristic_comment(post_text)).strip()
        comment = " ".join(comment.split())[:260]
        log("INFO", f"Prepared comment: {comment}")

        try:
            # open editor
            comment_buttons = self.driver.find_elements(By.XPATH, "(//button[contains(@aria-label, 'Comment')])[1]") \
                              or self.driver.find_elements(By.XPATH, "//button[contains(@aria-label, 'Comment')]")
            if not comment_buttons:
                log("WARN", "No comment button found on first post; skipping.")
                return
            btn = comment_buttons[0]
            self.driver.execute_script("arguments[0].scrollIntoView({block:'center'});", btn)
            _sleep(0.1, 0.25)
            try: btn.click()
            except Exception: self.driver.execute_script("arguments[0].click();", btn)
            _sleep(0.2, 0.35)

            # editor
            textareas = self.driver.find_elements(By.XPATH, "//textarea[contains(@aria-label, 'Add a comment')]") \
                       or self.driver.find_elements(By.XPATH, "//div[@role='textbox' and @contenteditable='true']")
            if not textareas:
                log("WARN", "Comment input not found; skipping.")
                return
            ta = textareas[0]
            self.driver.execute_script("arguments[0].scrollIntoView({block:'center'});", ta)
            _sleep(0.1, 0.25)
            try: ta.clear()
            except Exception: pass
            ta.send_keys(comment)
            _sleep(0.2, 0.35)

            # submit (explicit click)
            if self._click_comment_submit():
                self.posted_comments += 1
                log("OK", f"Comment posted on {self._normalize_profile_url(profile_url)}")
                self._record_comment(profile_url)
            else:
                log("WARN", "Submit not found; retrying once...")
                try: btn.click()
                except Exception: self.driver.execute_script("arguments[0].click();", btn)
                _sleep(0.2, 0.35)
                textareas = self.driver.find_elements(By.XPATH, "//textarea[contains(@aria-label, 'Add a comment')]") \
                           or self.driver.find_elements(By.XPATH, "//div[@role='textbox' and @contenteditable='true']")
                if textareas:
                    ta = textareas[0]
                    try: ta.clear()
                    except Exception: pass
                    ta.send_keys(comment)
                    _sleep(0.2, 0.35)
                    if self._click_comment_submit():
                        self.posted_comments += 1
                        log("OK", f"Comment posted on retry for {self._normalize_profile_url(profile_url)}")
                        self._record_comment(profile_url)
                    else:
                        log("ERR", "Could not submit comment after retry; skipping.")
        except Exception as e:
            log("ERR", f"Failed to post comment: {e}")

    # ---------- main flow ----------
    def run_daily(self) -> None:
        self._setup_driver()
        try:
            self.login()

            companies = self.search_remote_jobs(
                keywords="remote ruby on rails",
                location="United States",
                use_direct=True,
            )

            processed = 0
            for company_url in companies:
                if processed >= self.max_companies:
                    break
                log("STEP", f"Processing company ({processed+1}/{self.max_companies}): {company_url}")
                hr, devs = self.identify_contacts(company_url)

                # Build target list: HR + devs
                targets: List[str] = []
                if hr:
                    targets.append(hr)
                targets.extend(devs)

                if not targets:
                    log("WARN", "No contacts found; moving to next company.")
                    processed += 1
                    continue

                for idx, profile_url in enumerate(targets, start=1):
                    norm = self._normalize_profile_url(profile_url)
                    if self._already_attempted(norm):
                        log("SKIP", f"({idx}/{len(targets)}) Already attempted: {norm}")
                        continue

                    log("STEP", f"({idx}/{len(targets)}) Target profile: {norm}")
                    sent = self.send_connection_request(norm)
                    if sent:
                        self.comment_on_recent_post(norm)
                    time.sleep(2.5 + (idx % 3))

                processed += 1
                log("OK", f"Finished company {processed}/{self.max_companies}")

            log("OK", f"Daily run complete. Invites sent: {self.sent_invites} | Comments posted: {self.posted_comments}")
        finally:
            self._teardown_driver()

# ---------------------- entry ----------------------
def main() -> None:
    agent = LinkedInAgent()
    agent.run_daily()

if __name__ == "__main__":
    main()
