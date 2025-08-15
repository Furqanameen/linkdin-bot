"""
Improved LinkedIn automation script
===================================

This script demonstrates how to automate searching for company profiles on
LinkedIn, iterating through the employees found on each company page,
opening each profile in a new tab, sending a connection request and (if
desired) posting a comment after reviewing the profile content with an
integrated language model (LLM).  It uses Selenium with explicit waits
to cope with LinkedIn's dynamic page loading and includes robust error
handling so that the automation continues even when individual pages
cannot be scraped.

**Important:** Running automation against LinkedIn may violate their
terms of service.  This code is provided as an educational example of
web‑automation techniques only.  Use at your own risk and always
respect the website's terms and local regulations.

Before running this script you need to install the following packages:

    pip install selenium webdriver-manager

You will also need a chromedriver (or another WebDriver) that matches
your browser version.  The `webdriver-manager` package takes care of
downloading the appropriate driver automatically.

Replace the placeholder `EMAIL` and `PASSWORD` variables with your
LinkedIn credentials.  Alternatively you can modify the `login()`
function to accept them as parameters or prompt the user at runtime.

Finally, this script references a `generate_comment_via_llm` function
which you must implement.  It should take a dictionary of profile
information and return a string containing your personalised comment.

"""

from __future__ import annotations

import time
from typing import List, Set

from selenium import webdriver
from selenium.common.exceptions import TimeoutException, NoSuchElementException, ElementClickInterceptedException
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.common.action_chains import ActionChains
from webdriver_manager.chrome import ChromeDriverManager

import json
import pdb

from datetime import datetime


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

# TODO: replace these with your actual LinkedIn login credentials or read
# them securely from environment variables.
EMAIL = ""
PASSWORD = ""

# Keywords for the company search.  You can modify this list according to
# your own criteria.  The script will search for companies matching
# these terms and iterate through the results.
COMPANY_SEARCH_QUERY = "AI startup London"

# Maximum number of companies to process.  Set to `None` to process
# all results.  Be cautious: visiting too many profiles in one session
# can trigger LinkedIn's anti‑abuse mechanisms.
MAX_COMPANIES = 5

# Maximum number of employees per company to visit.  Again, limit this
# to avoid being flagged for unusual behaviour.
MAX_EMPLOYEES_PER_COMPANY = 10

# Delay between actions (seconds).  Adjust these values to mimic
# realistic browsing speeds.  Longer delays reduce the likelihood of
# detection.
SHORT_DELAY = 2
MEDIUM_DELAY = 5

# Path to a JSON file containing LinkedIn login credentials.  The file
# should have the following structure:
# {
#   "email": "you@example.com",
#   "password": "yourPassword"
# }
CREDENTIALS_FILE = "credentials.json"

# List of region names to search for software‑engineer jobs.  Each
# region will be used to filter job postings.  Modify this list to
# reflect the specific countries or regions you want to target.  Note
# that LinkedIn uses localized names for some regions; choose values
# that match LinkedIn's job search filters.
TARGET_REGIONS = [
    "United States",
    "United Kingdom",
    "European Union",
    "United Arab Emirates",
    "Saudi Arabia",
    "Qatar",
    "Kuwait",
    "Bahrain",
    "Oman",
]

# Role priorities for sorting employees.  Lower numbers indicate
# higher priority.  Any headline containing one of the listed
# keywords will be assigned the corresponding priority.  Keywords are
# checked case‑insensitively.
ROLE_PRIORITY: dict[str, int] = {
    # HR roles
    "human resources": 1,
    "hr": 1,
    "recruiter": 1,
    "talent": 1,
    # Executive roles
    "chief technology officer": 2,
    "cto": 2,
    "chief executive officer": 2,
    "ceo": 2,
    "founder": 2,
    "co-founder": 2,
    "cofounder": 2,
    # Engineering roles
    "software engineer": 3,
    "developer": 3,
    "engineer": 3,
    "software": 3,
}

# File path used to store a log of visited profiles.  Each line in
# this file records the timestamp, company URL, profile URL, detected
# role priority and the person's name.  Logs are appended to the file
# throughout the run and can be examined after the script finishes.
LOG_FILE = "visit_log.txt"

# File path used to persist the list of profiles to which a connection
# request has been sent.  Each time a connection request is
# successfully made, the corresponding profile URL is appended to
# this JSON array if it is not already present.
CONNECTIONS_FILE = "connections.json"


# ---------------------------------------------------------------------------
# Helper functions
# ---------------------------------------------------------------------------

def generate_comment_via_llm(profile_data: dict[str, str]) -> str:
    """
    Placeholder function for generating a personalised comment using an
    integrated language model (LLM).

    You should implement this function according to your own use case.
    The `profile_data` argument will contain keys such as `name`,
    `headline` and `about` extracted from the user's profile.  Use these
    fields to construct an intelligent comment, possibly summarising or
    engaging with the user's work.
    """
    # Example implementation: create a simple comment based on headline.
    name = profile_data.get("name", "there")
    headline = profile_data.get("headline", "your background")
    return (
        f"Hi {name}, thanks for connecting! I noticed your role as {headline}. "
        "It would be great to share insights and explore potential synergies."
    )


def setup_driver() -> webdriver.Chrome:
    """
    Create and configure a Selenium Chrome WebDriver.

    The `webdriver-manager` package is used to automatically download the
    appropriate chromedriver version.  You can adjust the options to run
    headless or control other browser settings.
    """
    options = webdriver.ChromeOptions()
    # Uncomment the next line to run in headless mode (no visible browser)
    # options.add_argument("--headless")
    # Disabling notifications and other features that may interfere with
    # automation.
    options.add_argument("--disable-notifications")
    options.add_argument("--disable-infobars")
    options.add_argument("--disable-extensions")
    options.add_argument("--disable-blink-features=AutomationControlled")
    options.add_experimental_option("excludeSwitches", ["enable-automation"])
    options.add_experimental_option('useAutomationExtension', False)
    
    driver = webdriver.Chrome(
        service=webdriver.chrome.service.Service(ChromeDriverManager().install()),
        options=options,
    )
    
    # Execute script to prevent detection
    driver.execute_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined})")
    driver.maximize_window()
    return driver


def read_credentials() -> tuple[str, str]:
    """
    Read LinkedIn login credentials from a JSON file defined by
    ``CREDENTIALS_FILE``.  Returns a tuple ``(email, password)``.

    If the file cannot be read or is missing required keys, a
    ``RuntimeError`` is raised.  Storing credentials in a separate
    configuration file is safer than hard‑coding them directly in the
    script.
    """
    try:
        with open(CREDENTIALS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        email = data.get("email")
        password = data.get("password")
        if not email or not password:
            raise RuntimeError(
                f"Credentials file {CREDENTIALS_FILE} must contain 'email' and 'password' keys."
            )
        return email, password
    except FileNotFoundError:
        raise RuntimeError(
            f"Credentials file {CREDENTIALS_FILE} not found. Please create it with your LinkedIn credentials."
        )


def log_visit(company_url: str, profile_url: str, priority: int, name: str) -> None:
    """
    Append a line to the visit log file recording a profile that has
    been visited.  Each entry includes the current UTC timestamp,
    company URL, profile URL, the determined role priority and the
    person's name.  This log can be used to audit the automation
    process after it completes.
    """
    timestamp = datetime.utcnow().isoformat()
    line = f"{timestamp}\t{company_url}\t{profile_url}\t{priority}\t{name}\n"
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line)
    except Exception:
        # If logging fails, skip silently
        pass


def save_connection(profile_url: str) -> None:
    """
    Record a successfully sent connection request in ``CONNECTIONS_FILE``.

    The file contains a JSON array of profile URLs.  If the file does
    not exist it is created.  Duplicate entries are ignored.
    """
    try:
        try:
            with open(CONNECTIONS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, list):
                data = []
        except FileNotFoundError:
            data = []
        if profile_url not in data:
            data.append(profile_url)
            with open(CONNECTIONS_FILE, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
    except Exception:
        # If writing fails, silently ignore; logging such errors can be added here
        pass


def click_show_more_buttons(driver: webdriver.Chrome) -> bool:
    """
    Attempt to click "Show more", "See more" or "Next" buttons on
    pages where more content needs to be loaded (e.g. company People
    pages).  Returns ``True`` if a button was clicked, otherwise ``False``.

    The helper scrolls the target element into view and uses
    ``force_click`` to trigger it.  A short sleep is inserted to
    simulate human interaction.  This function is adapted from a
    user‑provided snippet and extended to handle both ``<button>`` and
    ``<a>`` elements.  It deliberately avoids raising exceptions to
    allow callers to continue scrolling if no button is present.
    """
    # Build a set of case‑insensitive XPath expressions for various phrases
    # that LinkedIn might use to load additional results.  We use the
    # translate() function to convert the text to lowercase to perform
    # case‑insensitive matching, and we select both <button> and <a>
    # elements as potential triggers for loading more people.
    phrases = [
        "show more",
        "see more",
        "load more",
        "more results",
        "view more",
        "next",
    ]
    xpaths: list[str] = []
    for phrase in phrases:
        # Search for buttons containing the phrase (case‑insensitive)
        xpaths.append(
            f"//button[contains(translate(normalize-space(), 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'), '{phrase}') and not(@disabled)]"
        )
        # Search for anchor tags containing the phrase
        xpaths.append(
            f"//a[contains(translate(normalize-space(), 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'), '{phrase}')]"
        )
        # Search for spans containing the phrase inside a button or link
        xpaths.append(
            f"//span[contains(translate(normalize-space(), 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'), '{phrase}')]/ancestor::*[self::button or self::a]"
        )
    for xp in xpaths:
        try:
            elements = driver.find_elements(By.XPATH, xp)
            for btn in elements:
                if btn.is_displayed():
                    # Scroll to the element and click it using a forced click
                    driver.execute_script(
                        "arguments[0].scrollIntoView({block:'center'});", btn
                    )
                    time.sleep(SHORT_DELAY)
                    force_click(driver, btn)
                    # Wait briefly to allow new content to load
                    time.sleep(1.2)
                    return True
        except Exception:
            continue
    return False


def force_click(driver: webdriver.Chrome, element) -> None:
    """
    Enhanced click function that tries multiple strategies to click an element.
    This is particularly important for LinkedIn as elements can be intercepted
    by overlays or be in dynamic states.
    """
    strategies = [
        # Strategy 1: Normal click
        lambda: element.click(),
        # Strategy 2: JavaScript click
        lambda: driver.execute_script("arguments[0].click();", element),
        # Strategy 3: ActionChains move and click
        lambda: ActionChains(driver).move_to_element(element).click().perform(),
        # Strategy 4: ActionChains with offset
        lambda: ActionChains(driver).move_to_element_with_offset(element, 5, 5).click().perform(),
        # Strategy 5: Scroll into view and JavaScript click
        lambda: (
            driver.execute_script("arguments[0].scrollIntoView({behavior: 'smooth', block: 'center'});", element),
            time.sleep(0.5),
            driver.execute_script("arguments[0].click();", element)
        )[-1]
    ]
    
    for i, strategy in enumerate(strategies):
        try:
            strategy()
            print(f"Click successful using strategy {i+1}")
            return
        except Exception as e:
            print(f"Click strategy {i+1} failed: {str(e)}")
            continue
    
    print("All click strategies failed")


def dismiss_popups(driver: webdriver.Chrome) -> None:
    """
    Enhanced popup dismissal function that handles more LinkedIn popup types.
    """
    try:
        # Common dismissal buttons and their selectors
        popup_selectors = [
            # Generic dismissal buttons
            "//button[contains(translate(text(), 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'), 'dismiss')]",
            "//button[contains(translate(text(), 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'), 'close')]",
            "//button[contains(translate(text(), 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'), 'not now')]",
            "//button[contains(translate(text(), 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'), 'cancel')]",
            "//button[contains(translate(text(), 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'), 'skip')]",
            "//button[contains(translate(text(), 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'), 'done')]",
            # X buttons and close icons
            "//button[@aria-label='Dismiss']",
            "//button[@aria-label='Close']",
            "//button[contains(@class, 'artdeco-modal__dismiss')]",
            # Modal overlay close buttons
            "//button[@data-test-modal-close-btn]",
            "//div[contains(@class, 'artdeco-modal')]//button[contains(@class, 'artdeco-button--circle')]",
        ]
        
        for selector in popup_selectors:
            try:
                elements = driver.find_elements(By.XPATH, selector)
                for element in elements:
                    if element.is_displayed() and element.is_enabled():
                        force_click(driver, element)
                        time.sleep(0.5)
                        return
            except Exception:
                continue
                
    except Exception:
        pass


def login(driver: webdriver.Chrome) -> None:
    """
    Log in to LinkedIn using the provided credentials.

    This function waits explicitly for the username and password fields to
    be present before interacting with them.  According to
    GeeksforGeeks, explicit waits pause the script until a specified
    condition occurs, allowing web elements to load before the code
    continues【590427864730744†L96-L118】.  Without explicit waits the
    script may attempt to find elements that are not yet present, leading
    to `NoSuchElementException` errors.
    """
    # Read credentials from the JSON file
    email, password = read_credentials()
    driver.get("https://www.linkedin.com/login")
    wait = WebDriverWait(driver, 15)
    # Wait for the username and password fields
    username_field = wait.until(EC.presence_of_element_located((By.ID, "username")))
    password_field = wait.until(EC.presence_of_element_located((By.ID, "password")))
    # Enter credentials
    username_field.clear()
    username_field.send_keys(email)
    password_field.clear()
    password_field.send_keys(password)
    # Click the sign-in button
    signin_button = driver.find_element(By.XPATH, "//button[@type='submit']")
    signin_button.click()
    # Wait for the home page to load (e.g. wait for search bar)
    wait.until(EC.presence_of_element_located((By.CSS_SELECTOR, "input.search-global-typeahead__input")))
    time.sleep(SHORT_DELAY)


def search_companies(driver: webdriver.Chrome, query: str) -> List[str]:
    """
    Perform a search for companies on LinkedIn and return a list of
    company profile URLs.

    The function navigates to the search page, enters the query in the
    top search bar and filters the results to companies.  It uses a loop
    to scroll through the results and collects unique company links.  By
    waiting explicitly for the "Companies" filter and the search results
    to be clickable, we avoid interacting with elements before they are
    ready【654263043553658†L296-L307】.
    """
    wait = WebDriverWait(driver, 15)
    # Locate the global search bar
    search_bar = wait.until(
        EC.element_to_be_clickable((By.CSS_SELECTOR, "input.search-global-typeahead__input"))
    )
    search_bar.clear()
    search_bar.send_keys(query)
    search_bar.send_keys(Keys.RETURN)
    time.sleep(MEDIUM_DELAY)
    # Click the "Companies" filter
    companies_filter = wait.until(
        EC.element_to_be_clickable((By.XPATH, "//button[contains(., 'Companies')]"))
    )
    companies_filter.click()
    time.sleep(MEDIUM_DELAY)
    # Scroll and collect company links
    company_links: Set[str] = set()
    while True:
        # Collect all links that look like company URLs
        anchors = driver.find_elements(By.XPATH, "//a[contains(@href, '/company/') and contains(@href, '?trk=')]")
        for a in anchors:
            url = a.get_attribute("href")
            if url and url not in company_links:
                company_links.add(url.split("?")[0])  # Remove tracking parameters
                if MAX_COMPANIES and len(company_links) >= MAX_COMPANIES:
                    return list(company_links)
        # Try to scroll down to load more results
        driver.execute_script("window.scrollTo(0, document.body.scrollHeight);")
        time.sleep(SHORT_DELAY)
        # Attempt to click the "Next" pagination button if present
        try:
            next_button = driver.find_element(By.XPATH, "//button[@aria-label='Next']")
            if next_button.is_enabled():
                next_button.click()
                time.sleep(MEDIUM_DELAY)
            else:
                break
        except NoSuchElementException:
            break
    return list(company_links)


def search_companies_from_job_postings(
    driver: webdriver.Chrome, job_title: str, regions: list[str]
) -> List[str]:
    """
    Find companies that have posted job listings for a given job title in
    specified regions.  It navigates to LinkedIn's job search page for
    each region, extracts company profile URLs from the job cards and
    returns a deduplicated list of companies.

    Because LinkedIn's HTML can change, this function uses a simple
    heuristic: it looks for `<a>` elements whose href contains
    `/company/`.  It waits briefly for job cards to load and collects
    company links until the configured ``MAX_COMPANIES`` limit is
    reached.  If no companies are found for a region, it moves on to
    the next region.
    """
    wait = WebDriverWait(driver, 15)
    company_links: Set[str] = set()
    for region in regions:
        if MAX_COMPANIES and len(company_links) >= MAX_COMPANIES:
            break
        # Encode job title and region for URL
        title_encoded = job_title.replace(" ", "%20")
        region_encoded = region.replace(" ", "%20")
        url = f"https://www.linkedin.com/jobs/search/?keywords={title_encoded}&location={region_encoded}"
        driver.get(url)
        time.sleep(MEDIUM_DELAY)
        # Attempt to scroll to load job cards
        driver.execute_script("window.scrollTo(0, document.body.scrollHeight);")
        time.sleep(SHORT_DELAY)
        # Collect company links from the job listings
        anchors = driver.find_elements(By.XPATH, "//a[contains(@href, '/company/')]")
        for a in anchors:
            href = a.get_attribute("href")
            if href and "/company/" in href:
                link = href.split("?")[0]
                if link not in company_links:
                    company_links.add(link)
                    if MAX_COMPANIES and len(company_links) >= MAX_COMPANIES:
                        break
    return list(company_links)


def open_people_tab(driver: webdriver.Chrome) -> bool:
    """
    Attempt to open the "People" tab on a LinkedIn company page.

    Returns True if successful, False otherwise.  If the tab isn't
    clickable (e.g. due to LinkedIn restricting access), the caller
    should skip processing this company.  Explicit waits are used here
    because the People tab may take a few seconds to become clickable
    after the company page loads.
    """
    wait = WebDriverWait(driver, 10)
    try:
        people_tab = wait.until(
            EC.element_to_be_clickable((By.XPATH, "//a[contains(@href, '/people/')]"))
        )
        people_tab.click()
        time.sleep(MEDIUM_DELAY)
        return True
    except TimeoutException:
        return False


def collect_employee_profiles(driver: webdriver.Chrome) -> List[str]:
    """
    Collect a list of employee profile URLs from the currently open
    company People page.

    This function scrolls the page gradually to load more employees and
    collects unique profile links.  It stops when the maximum number of
    employees specified by `MAX_EMPLOYEES_PER_COMPANY` is reached.
    """
    profile_links: Set[str] = set()
    scroll_attempts = 0
    # Loop through the People page and collect profile URLs.  We allow
    # multiple iterations to load additional results via scrolling or
    # clicking "Show more"/"See more"/"Next" buttons.  The loop stops when
    # either the maximum number of employee profiles is collected or
    # the maximum number of scroll attempts is reached.
    while scroll_attempts < 10:
        anchors = driver.find_elements(By.XPATH, "//a[contains(@href, '/in/')]")
        for a in anchors:
            url = a.get_attribute("href")
            if url and url not in profile_links:
                profile_links.add(url.split("?")[0])
                if MAX_EMPLOYEES_PER_COMPANY and len(profile_links) >= MAX_EMPLOYEES_PER_COMPANY:
                    return list(profile_links)
        # Try clicking a "Show more"/"See more"/"Next" button; if none are
        # found then scroll down slightly.  This ensures additional
        # profiles load even when LinkedIn uses a pagination button.
        if not click_show_more_buttons(driver):
            driver.execute_script("window.scrollBy(0, 1000);")
            time.sleep(SHORT_DELAY)
        else:
            # After clicking a show/see more button, wait a bit longer than
            # usual to give LinkedIn time to load extra results.
            time.sleep(MEDIUM_DELAY)
        # Attempt to dismiss any pop‑ups that may have appeared while
        # scrolling or loading more results.  These pop‑ups can obscure
        # buttons and links on the page, causing subsequent actions to
        # fail.  We ignore any errors when dismissing.
        dismiss_popups(driver)
        scroll_attempts += 1
    return list(profile_links)


def find_connect_button(driver: webdriver.Chrome) -> object:
    """
    Enhanced function to find Connect button with multiple strategies.
    Returns the button element if found, None otherwise.
    """
    wait = WebDriverWait(driver, 5)
    
    # Strategy 1: Look for direct Connect button
    
    connect_selectors = [
        # Primary button with Connect text
        "//main//button[.//span[contains(text(), 'Connect')]]",
        "//main//button[contains(text(), 'Connect')]",
        "//main//button[@aria-label='Invite to connect']",
        # Secondary button patterns
        "//button[contains(@class, 'artdeco-button--primary') and .//span[contains(text(), 'Connect')]]",
        "//button[contains(@class, 'pvs-profile-actions__action') and .//span[contains(text(), 'Connect')]]",
    ]
    
    for selector in connect_selectors:
        try:

            element = wait.until(EC.element_to_be_clickable((By.XPATH, selector)))
            if element.is_displayed():
                print(f"Found Connect button with selector: {selector}")
                return element
        except TimeoutException:
            continue
    
    return None


def find_more_button(driver: webdriver.Chrome) -> object:
    """
    Enhanced function to find More button with multiple strategies.
    Returns the button element if found, None otherwise.
    """
    wait = WebDriverWait(driver, 3)
    
    # More button selectors - LinkedIn uses various patterns
    more_selectors = [
        # Most common More button patterns
        "//main//button[.//span[contains(text(), 'More')]]",
        "//main//button[@aria-label='More actions']",
        "//button[contains(@class, 'artdeco-dropdown__trigger') and .//span[contains(text(), 'More')]]",
        # Alternative patterns
        "//button[@id='ember-actions-overflow-menu']",
        "//button[contains(@class, 'pvs-profile-actions__action') and .//span[contains(text(), 'More')]]",
        # Icon-based More buttons
        "//button[contains(@aria-label, 'More') or contains(@title, 'More')]",
    ]
    
    for selector in more_selectors:
        try:
            element = wait.until(EC.element_to_be_clickable((By.XPATH, selector)))
            if element.is_displayed():
                print(f"Found More button with selector: {selector}")
                return element
        except TimeoutException:
            continue
    
    return None


def find_connect_in_dropdown(driver: webdriver.Chrome) -> object:
    """
    Find Connect option in the dropdown menu after clicking More.
    Returns the Connect element if found, None otherwise.
    """
    wait = WebDriverWait(driver, 5)
    
    # Wait for dropdown menu to appear
    try:
        wait.until(EC.presence_of_element_located((By.XPATH, "//div[@role='menu' or contains(@class, 'artdeco-dropdown__content')]")))
    except TimeoutException:
        print("Dropdown menu not found")
        return None
    
    time.sleep(0.5)  # Allow menu to fully render
    
    # Connect option selectors in dropdown
    connect_dropdown_selectors = [
        "//div[@role='menu']//span[contains(text(), 'Connect')]/ancestor::*[self::div or self::li or self::button][1]",
        "//div[contains(@class, 'artdeco-dropdown__content')]//span[contains(text(), 'Connect')]/ancestor::*[self::div or self::li or self::button][1]",
        "//li[.//span[contains(text(), 'Connect')]]",
        "//div[@role='menuitem' and .//span[contains(text(), 'Connect')]]",
    ]
    
    for selector in connect_dropdown_selectors:
        try:
            element = driver.find_element(By.XPATH, selector)
            if element.is_displayed():
                print(f"Found Connect in dropdown with selector: {selector}")
                return element
        except NoSuchElementException:
            continue
    
    return None


def send_connection_request(driver: webdriver.Chrome) -> bool:
    """
    Enhanced function to send connection request with better error handling
    and multiple strategies.
    """
    print("Attempting to send connection request...")
    
    # Step 1: Try to find direct Connect button
    connect_button = find_connect_button(driver)
    if connect_button:
        print("Found direct Connect button")
        # Scroll into view
        driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", connect_button)
        time.sleep(0.5)
        
        # Click the Connect button
        force_click(driver, connect_button)
        time.sleep(1)
        
        # Handle connection modal if it appears
        return handle_connection_modal(driver)
    
    # Step 2: Try More button approach
    print("Direct Connect button not found, trying More button...")
    more_button = find_more_button(driver)
    
    if more_button:
        print("Found More button")
        # Scroll into view
        driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", more_button)
        time.sleep(0.5)
        
        # Click More button
        force_click(driver, more_button)
        time.sleep(1)
        
        # Find Connect option in dropdown
        connect_option = find_connect_in_dropdown(driver)
        
        if connect_option:
            print("Found Connect option in dropdown")
            force_click(driver, connect_option)
            time.sleep(1)
            
            # Handle connection modal if it appears
            return handle_connection_modal(driver)
    
    print("Could not find Connect button or More button")
    return False


def handle_connection_modal(driver: webdriver.Chrome) -> bool:
    """
    Handle the connection request modal that appears after clicking Connect.
    Returns True if connection was sent successfully, False otherwise.
    """
    wait = WebDriverWait(driver, 10)
    
    try:
        # Wait for modal to appear
        modal_selectors = [
            "//div[@role='dialog']",
            "//div[contains(@class, 'artdeco-modal')]",
            "//div[contains(@class, 'send-invite')]",
        ]
        
        modal_found = False
        for selector in modal_selectors:
            try:
                wait.until(EC.presence_of_element_located((By.XPATH, selector)))
                modal_found = True
                print(f"Connection modal found with selector: {selector}")
                break
            except TimeoutException:
                continue
        
        if not modal_found:
            print("No connection modal found, connection might have been sent directly")
            return True
        
        time.sleep(0.5)
        
        # Look for Send button in modal
        send_selectors = [
            "//button[.//span[contains(text(), 'Send')]]",
            "//button[contains(text(), 'Send')]",
            "//button[@aria-label='Send invitation']",
            "//button[contains(@class, 'artdeco-button--primary') and .//span[contains(text(), 'Send')]]",
        ]
        
        for selector in send_selectors:
            try:
                send_button = driver.find_element(By.XPATH, selector)
                if send_button.is_displayed() and send_button.is_enabled():
                    print(f"Found Send button with selector: {selector}")
                    force_click(driver, send_button)
                    time.sleep(1)
                    
                    # Dismiss any success popup
                    dismiss_popups(driver)
                    print("Connection request sent successfully")
                    return True
            except NoSuchElementException:
                continue
        
        print("Send button not found in modal")
        return False
        
    except Exception as e:
        print(f"Error handling connection modal: {e}")
        return False


def process_profile(
    driver: webdriver.Chrome, profile_url: str, company_url: str
) -> None:
    """
    Enhanced profile processing function with improved connection request handling.
    """
    main_tab = driver.current_window_handle
    # Open profile in a new tab
    driver.execute_script("window.open(arguments[0]);", profile_url)
    driver.switch_to.window(driver.window_handles[-1])
    wait = WebDriverWait(driver, 15)
    priority = 99  # default low priority
    name = ""
    headline = ""
    about = ""
    
    try:
        print(f"Processing profile: {profile_url}")
        
        # Wait for the profile header to load with multiple strategies
        profile_selectors = [
            ".pv-text-details__left-panel",
            ".ph5.pb5",
            "main section",
        ]
        
        profile_loaded = False
        for selector in profile_selectors:
            try:
                wait.until(EC.presence_of_element_located((By.CSS_SELECTOR, selector)))
                profile_loaded = True
                break
            except TimeoutException:
                continue
        
        if not profile_loaded:
            print("Profile failed to load properly")
            return
        
        # Ensure that the DOM has fully loaded
        try:
            WebDriverWait(driver, 10).until(
                lambda d: d.execute_script("return document.readyState") == "complete"
            )
        except Exception:
            pass
        
        time.sleep(SHORT_DELAY)
        
        # Dismiss any popups that might interfere
        dismiss_popups(driver)
        
        # Extract name and headline with multiple selectors
        name_selectors = [
            ".pv-text-details__left-panel h1",
            "h1.text-heading-xlarge",
            "main h1",
        ]
        
        for selector in name_selectors:
            try:
                name_element = driver.find_element(By.CSS_SELECTOR, selector)
                name = name_element.text.strip()
                if name:
                    break
            except NoSuchElementException:
                continue
        
        headline_selectors = [
            ".pv-text-details__left-panel .text-body-medium",
            ".text-body-medium.break-words",
            ".pv-text-details__left-panel div.text-body-medium",
        ]
        
        for selector in headline_selectors:
            try:
                headline_element = driver.find_element(By.CSS_SELECTOR, selector)
                headline = headline_element.text.strip()
                if headline:
                    break
            except NoSuchElementException:
                continue
        
        print(f"Profile: {name} - {headline}")
        
        # Determine role priority by searching for keywords in the headline
        lowered = headline.lower()
        for key, value in ROLE_PRIORITY.items():
            if key in lowered:
                priority = min(priority, value)
        
        # Extract about section for LLM input
        about_selectors = [
            "section[data-section='summary'] div.pv-shared-text-with-see-more",
            "section#about div.display-flex",
            "section[data-section='about'] div",
        ]
        
        for selector in about_selectors:
            try:
                about_element = driver.find_element(By.CSS_SELECTOR, selector)
                about = about_element.text.strip()
                if about:
                    break
            except NoSuchElementException:
                continue
        
        # Log the visit
        log_visit(company_url, profile_url, priority, name)
        
        # Skip profiles that are not HR/executive/engineer
        if priority > 3:
            print(f"Skipping {name} - priority {priority} (not target role)")
            return
        
        print(f"Attempting to connect with {name} (priority: {priority})")
        
        # Enhanced connection request sending
        connection_sent = send_connection_request(driver)
        
        if connection_sent:
            print(f"Successfully sent connection request to {name}")
            # Save this profile URL as a successful connection
            save_connection(profile_url)
            
            # Generate personalised comment via LLM and limit it to 5 lines
            profile_data = {"name": name, "headline": headline, "about": about}
            comment = generate_comment_via_llm(profile_data)
            if comment:
                # Ensure the comment does not exceed five lines
                lines = comment.split("\n")
                trimmed = "\n".join(lines[:5])
                comment = trimmed
                
                # Optional: locate a comment box and post the comment
                # Note: This is often not available for new connections
                try:
                    comment_selectors = [
                        "div.comments-comment-box__editor",
                        ".comments-comment-texteditor",
                        "div[contenteditable='true']",
                    ]
                    
                    comment_box = None
                    for selector in comment_selectors:
                        try:
                            comment_box = driver.find_element(By.CSS_SELECTOR, selector)
                            if comment_box.is_displayed():
                                break
                        except NoSuchElementException:
                            continue
                    
                    if comment_box:
                        comment_box.click()
                        time.sleep(0.5)
                        comment_box.send_keys(comment)
                        
                        post_selectors = [
                            "//button[.//span[contains(text(),'Post')]]",
                            "//button[contains(text(),'Post')]",
                        ]
                        
                        for selector in post_selectors:
                            try:
                                post_button = driver.find_element(By.XPATH, selector)
                                if post_button.is_displayed() and post_button.is_enabled():
                                    post_button.click()
                                    print(f"Posted comment to {name}'s profile")
                                    break
                            except NoSuchElementException:
                                continue
                        
                        time.sleep(SHORT_DELAY)
                except Exception as e:
                    print(f"Could not post comment: {e}")
        else:
            print(f"Failed to send connection request to {name}")
            
    except Exception as e:
        print(f"Error processing profile {profile_url}: {e}")
        
    finally:
        # Close the profile tab and switch back to the company tab
        try:
            driver.close()
            driver.switch_to.window(main_tab)
        except Exception as e:
            print(f"Error closing tab: {e}")


def process_company(driver: webdriver.Chrome, company_url: str) -> None:
    """
    Open a LinkedIn company page, navigate to the People tab, collect
    employee profiles and process each profile.

    If the People tab is not available (for instance, the company has
    restricted access or LinkedIn's layout has changed), the function
    logs a message and returns without interrupting the entire script.
    """
    main_tab = driver.current_window_handle
    driver.execute_script("window.open(arguments[0]);", company_url)
    driver.switch_to.window(driver.window_handles[-1])
    wait = WebDriverWait(driver, 15)
    
    try:
        print(f"Processing company: {company_url}")
        
        # Wait for the company page to load (ensure the company name header exists)
        company_selectors = [
            "h1",
            ".org-top-card-summary__title",
            "main h1",
        ]
        
        company_loaded = False
        for selector in company_selectors:
            try:
                wait.until(EC.presence_of_element_located((By.CSS_SELECTOR, selector)))
                company_loaded = True
                break
            except TimeoutException:
                continue
        
        if not company_loaded:
            print(f"Company page failed to load: {company_url}")
            return
        
        time.sleep(SHORT_DELAY)
        
        # Dismiss any popups
        dismiss_popups(driver)
        
        if not open_people_tab(driver):
            print(f"Skipping {company_url}: unable to open People tab.")
            return
        
        print("Successfully opened People tab, collecting employee profiles...")
        employee_profiles = collect_employee_profiles(driver)
        print(f"Found {len(employee_profiles)} employee profiles")
        
        for i, profile_url in enumerate(employee_profiles, 1):
            try:
                print(f"Processing profile {i}/{len(employee_profiles)}")
                process_profile(driver, profile_url, company_url)
                # Add delay between profiles to avoid being flagged
                time.sleep(SHORT_DELAY)
            except Exception as e:
                # Log any errors but continue with the next profile
                print(f"Error processing profile {profile_url}: {e}")
                continue
                
    except Exception as e:
        print(f"Error processing company {company_url}: {e}")
        
    finally:
        try:
            driver.close()
            driver.switch_to.window(main_tab)
        except Exception as e:
            print(f"Error closing company tab: {e}")


def main() -> None:
    driver = setup_driver()
    try:
        print("Logging into LinkedIn...")
        login(driver)
        print("Successfully logged in!")
        
        # Find companies that have posted jobs for software engineers in
        # the target regions.  We use a job search rather than a
        # general search because the user requested to focus on
        # companies advertising software‑engineering roles.  The
        # ``TARGET_REGIONS`` list defines the locations to search.
        print("Searching for companies...")
        company_urls = search_companies_from_job_postings(
            driver, "software engineer", TARGET_REGIONS
        )
        print(f"Found {len(company_urls)} company pages to process.")
        
        for i, url in enumerate(company_urls, 1):
            try:
                print(f"\nProcessing company {i}/{len(company_urls)}: {url}")
                process_company(driver, url)
                # Add delay between companies
                time.sleep(MEDIUM_DELAY)
            except Exception as e:
                print(f"Error processing company {url}: {e}")
                continue
                
        print("\nAutomation completed!")
        
    except Exception as e:
        print(f"Critical error in main execution: {e}")
        
    finally:
        print("Closing browser...")
        driver.quit()


if __name__ == "__main__":
    main()