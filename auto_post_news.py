"""
auto_post_news.py - Standalone script to fetch Indian geopolitics news from RSS feeds,
summarize via Perplexity AI, and post to Reddit as a link submission with SS comment.

Usage: python auto_post_news.py
Intended to run via crontab twice daily (morning + evening).
"""

import os
import re
import json
import time
import random
import logging
from datetime import datetime
from difflib import SequenceMatcher
from pathlib import Path

import feedparser
import praw
from dotenv import load_dotenv
from googlenewsdecoder import new_decoderv1

from src.perplexity import query_perplexity

load_dotenv()

# --- Colorized Logging ---

RESET = "\033[0m"
BOLD = "\033[1m"
DIM = "\033[2m"
RED = "\033[31m"
GREEN = "\033[32m"
YELLOW = "\033[33m"
BLUE = "\033[34m"
MAGENTA = "\033[35m"
CYAN = "\033[36m"


class ColorFormatter(logging.Formatter):
    LEVEL_COLORS = {
        logging.DEBUG: DIM,
        logging.INFO: GREEN,
        logging.WARNING: YELLOW,
        logging.ERROR: RED,
        logging.CRITICAL: f"{BOLD}{RED}",
    }

    def format(self, record):
        color = self.LEVEL_COLORS.get(record.levelno, RESET)
        timestamp = self.formatTime(record, self.datefmt)
        level = f"{color}{record.levelname:<7}{RESET}"
        msg = record.getMessage()
        return f"{DIM}{timestamp}{RESET} {level} {msg}"


handler = logging.StreamHandler()
handler.setFormatter(ColorFormatter(datefmt="%H:%M:%S"))
logging.basicConfig(level=logging.INFO, handlers=[handler])
log = logging.getLogger(__name__)

# --- Configuration ---

RSS_FEEDS = [
    "https://feeds.bbci.co.uk/news/world/asia/india/rss.xml",
    "https://www.theguardian.com/world/india/rss",
    "https://www.thehindu.com/news/international/feeder/default.rss",
    "https://www.firstpost.com/commonfeeds/v1/mfp/rss/world.xml",
    "https://timesofindia.indiatimes.com/rssfeeds/1898055.cms",
    "https://www.hindustantimes.com/feeds/rss/world-news/rssfeed.xml",
    "https://news.google.com/rss/search?q=site:theprint.in/diplomacy+when:2d&hl=en-IN&gl=IN&ceid=IN:en",
    "https://news.google.com/rss/search?q=site:https://www.reuters.com/world/india/+when:2d&hl=en-IN&gl=IN&ceid=IN:en",
]

INDIA_PATTERN = re.compile(r"\bindia\b|indian|modi|jaishankar|new delhi", re.IGNORECASE)

GEOPOLITICS_KEYWORDS = re.compile(
    r"geopolit|foreign policy|diplomacy|diplomatic|bilateral"
    r"|china|pakistan|united states|america|\bus\b.*(tariff|trade|sanction|strike)"
    r"|indo.pacific|brics|quad"
    r"|sanctions|trade war|tariff|alliance|treaty|summit"
    r"|military|defence cooperation|defense pact|nuclear|missile|drone strike"
    r"|iran|strait of hormuz|lng export"
    r"|border.*(dispute|tension|clash|standoff)"
    r"|ceasefire|armed conflict|invasion"
    r"|nato|asean|sco|g7|g20|un general assembly"
    r"|embassy|diplomat|extradition|territorial"
    r"|trump|biden|xi jinping|putin"
    r"|state visit|diplomatic.*(row|protest|ties|rift)"
    r"|seafarer|sailor.*(kill|attack|gulf)",
    re.IGNORECASE,
)

EXCLUDE_PATTERN = re.compile(
    r"cricket|\bipl\b|bbl|football|fifa|messi|sport"
    r"|bollywood|film|movie|music|grammy"
    r"|heat.?wave|temperature|weather|flood"
    r"|electric.car|gig.worker|startup|ipo"
    r"|murder|rape|killed.in.crash|deportation|arrested|charged.in.death"
    r"|stock.*(crash|rally|surge|slip|climb|fall|drop)|shares.*(climb|fall|rally|drop|surge)"
    r"|sensex|nifty|bse|nse|brokerage|infosys|tcs|wipro|hcl.tech"
    r"|iphone|android|smartphone|gadget"
    r"|school|college|exam|jee|neet|upsc"
    r"|railway|metro|highway|road.project"
    r"|pollution|waste|water.quality|sewage"
    r"|rupee|forex|currency.*(rise|fall|rebound|slip)",
    re.IGNORECASE,
)

SUBREDDIT = os.environ.get("SUBREDDIT")
MAX_RETRIES = 5
RETRY_DELAY = 10
DEDUP_THRESHOLD = 0.55
REDDIT_DUP_THRESHOLD = 0.55

# --- Failure notification ---

NOTIFY_STATE_FILE = Path(__file__).resolve().parent / ".failure_notify_state.json"
NOTIFY_COOLDOWN_HOURS = 24
CRON_LOG = Path(__file__).resolve().parent / "cron.log"
LOG_TAIL_CHARS = 2000


def _load_notify_state():
    try:
        with open(NOTIFY_STATE_FILE) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _save_notify_state(state):
    NOTIFY_STATE_FILE.write_text(json.dumps(state, indent=2))


def reset_failure_notification():
    """Clear pending failure state after a successful run."""
    try:
        NOTIFY_STATE_FILE.unlink(missing_ok=True)
    except OSError as e:
        log.warning(f"Could not reset notification state: {e}")


def notify_failure(reason):
    """DM the configured recipient via Reddit when a run fails.

    Rate-limited to once per NOTIFY_COOLDOWN_HOURS so a persistent outage
    (e.g. dead Perplexity session) doesn't spam 3 messages a day. If the
    cooldown is active but the send itself previously failed, retry anyway.
    """
    if os.environ.get("DRY_RUN") == "1":
        return

    state = _load_notify_state()
    last_sent = state.get("last_sent_ts", 0)
    hours_since = (time.time() - last_sent) / 3600
    if last_sent and hours_since < NOTIFY_COOLDOWN_HOURS:
        log.info(
            f"{DIM}Failure notification suppressed (sent {hours_since:.1f}h ago, "
            f"cooldown {NOTIFY_COOLDOWN_HOURS}h){RESET}"
        )
        return

    recipient = os.environ.get("NOTIFY_REDDIT_USERNAME") or os.environ.get("REDDIT_USERNAME")
    if not recipient:
        log.warning("No recipient for failure notification (NOTIFY_REDDIT_USERNAME/REDDIT_USERNAME unset)")
        return

    # Attach a tail of the log for context
    log_tail = ""
    try:
        log_tail = CRON_LOG.read_text(errors="replace")[-LOG_TAIL_CHARS:]
    except OSError:
        pass

    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M %Z")
    body = (
        f"Auto Post News failed on **{timestamp}**.\n\n"
        f"**Reason:** {reason}\n\n"
        f"---\nLast log output:\n\n```\n{log_tail}\n```"
    )

    try:
        reddit = initialize_reddit()
        reddit.redditor(recipient).message(
            subject="[Auto Post News] Run failed",
            message=body,
        )
        log.info(f"{MAGENTA}Failure notification sent to u/{recipient}{RESET}")
        _save_notify_state({"last_sent_ts": time.time(), "last_reason": reason})
    except Exception as e:
        # Don't record state so the next run retries the notification
        log.error(f"Failed to send failure notification: {e}")


def decode_google_news_url(url):
    """Resolve Google News redirect URL to the original article URL."""
    if "news.google.com" not in url:
        return url
    try:
        result = new_decoderv1(url)
        if result.get("status"):
            return result["decoded_url"]
    except Exception as e:
        log.warning(f"Google News decode failed: {e}")
    return url


# --- Reddit ---

def initialize_reddit():
    return praw.Reddit(
        client_id=os.environ.get("CLIENT_ID"),
        client_secret=os.environ.get("CLIENT_SECRET"),
        user_agent=f'AutoPostNews/1.0 by u/{os.environ.get("REDDIT_USERNAME")}',
        username=os.environ.get("REDDIT_USERNAME"),
        password=os.environ.get("PASSWORD"),
        check_for_async=False,
    )


# --- Deduplication ---

def title_similarity(a, b):
    """Compute similarity ratio between two titles (0-1)."""
    return SequenceMatcher(None, a.lower(), b.lower()).ratio()


def deduplicate_articles(articles):
    """Remove articles covering the same story based on title similarity."""
    if not articles:
        return articles

    unique = []
    dropped = []
    for article in articles:
        is_dup = False
        for kept in unique:
            sim = title_similarity(article["title"], kept["title"])
            if sim > DEDUP_THRESHOLD:
                dropped.append((article["title"], kept["title"], sim))
                is_dup = True
                break
        if not is_dup:
            unique.append(article)

    if dropped:
        log.info(f"{CYAN}Cross-source dedup: {len(dropped)} duplicates removed ({len(articles)} → {len(unique)}){RESET}")
        for orig, kept, sim in dropped:
            log.info(f"  {DIM}├ Dropped: \"{orig}\"{RESET}")
            log.info(f"  {DIM}│  ({sim:.0%} match) → \"{kept}\"{RESET}")
    else:
        log.info(f"{CYAN}Cross-source dedup: no duplicates found ({len(articles)} articles){RESET}")

    return unique


# --- Reddit Duplicate Check ---

def fetch_recent_reddit_posts():
    """Fetch recent post titles from the subreddit using PRAW (new listing)."""
    try:
        reddit = initialize_reddit()
        subreddit = reddit.subreddit(SUBREDDIT)
        posts = []
        for post in subreddit.new(limit=200):
            posts.append({"title": post.title})
        log.info(f"{BLUE}Fetched {len(posts)} recent posts from r/{SUBREDDIT}{RESET}")
        return posts
    except Exception as e:
        log.warning(f"Failed to fetch Reddit posts: {e}")
        return []


def filter_already_posted(articles, reddit_posts):
    """Filter out articles already posted on Reddit. Returns (remaining, duplicates)."""
    remaining = []
    duplicates = []

    for article in articles:
        matched = None
        for post in reddit_posts:
            sim = title_similarity(article["title"], post["title"])
            if sim > REDDIT_DUP_THRESHOLD:
                matched = (post["title"], sim)
                break
        if matched:
            duplicates.append((article["title"], matched[0], matched[1]))
        else:
            remaining.append(article)

    if duplicates:
        log.info(f"{MAGENTA}Reddit dedup: {len(duplicates)} already posted ({len(articles)} → {len(remaining)}){RESET}")
        for orig, reddit_title, sim in duplicates:
            log.info(f"  {DIM}├ \"{orig}\"{RESET}")
            log.info(f"  {DIM}│  ({sim:.0%} match) → \"{reddit_title}\"{RESET}")
    else:
        log.info(f"{MAGENTA}Reddit dedup: no duplicates found ({len(articles)} articles){RESET}")

    return remaining


# --- RSS Feed ---

def fetch_news_article():
    """Fetch a deduplicated, non-reposted article from RSS feeds."""
    entries = []
    total_entries = 0
    for feed_url in RSS_FEEDS:
        log.info(f"{DIM}Fetching: {feed_url[:70]}...{RESET}")
        feed = feedparser.parse(feed_url)
        total_entries += len(feed.entries)
        for entry in feed.entries:
            title = entry.get("title", "")
            link = entry.get("link", "")
            if not link or not title:
                continue
            if INDIA_PATTERN.search(title) and GEOPOLITICS_KEYWORDS.search(title) and not EXCLUDE_PATTERN.search(title):
                entries.append({"title": title, "url": link, "_needs_decode": "news.google.com" in link})

    # Decode Google News URLs only for articles that passed filtering
    needs_decode = [a for a in entries if a.get("_needs_decode")]
    if needs_decode:
        log.info(f"{BLUE}Decoding {len(needs_decode)} Google News URLs...{RESET}")
    for article in entries:
        if article.pop("_needs_decode", False):
            article["url"] = decode_google_news_url(article["url"])

    log.info(f"{BLUE}RSS total: {total_entries} entries → {len(entries)} after filtering{RESET}")
    if not entries:
        return None

    # Deduplicate same-story articles from different sources
    entries = deduplicate_articles(entries)
    if not entries:
        return None

    # Check against recent Reddit posts
    reddit_posts = fetch_recent_reddit_posts()
    entries = filter_already_posted(entries, reddit_posts)

    if not entries:
        log.warning("All articles already posted on Reddit")
        return None

    random.shuffle(entries)
    selected = entries[0]
    selected["_candidates"] = entries
    log.info(f"{GREEN}{BOLD}Selected: \"{selected['title']}\"{RESET}")
    return selected


# --- Post to Reddit ---

def post_to_reddit(article, summary):
    """Post the article as a link submission and add the SS as a comment."""
    reddit = initialize_reddit()
    subreddit = reddit.subreddit(SUBREDDIT)

    submission = subreddit.submit(
        title=article["title"],
        url=article["url"],
        send_replies=False,
    )

    ss_comment = f"Submission Statement: {summary}"
    submission.reply(body=ss_comment)

    log.info(f"{GREEN}Posted: {submission.url}{RESET}")
    return submission


# --- Main ---

def main(dry_run=False):
    log.info(f"{BOLD}{'═' * 50}{RESET}")
    log.info(f"{BOLD}  Auto Post News{' (DRY RUN)' if dry_run else ''}{RESET}")
    log.info(f"{BOLD}{'═' * 50}{RESET}")

    article = fetch_news_article()
    if not article:
        log.warning("No suitable article found. Exiting.")
        return

    if dry_run:
        log.info(f"{GREEN}{BOLD}Dry run complete. Would post: \"{article['title']}\"{RESET}")
        log.info(f"{DIM}  URL: {article['url']}{RESET}")
        if article.get("_candidates"):
            log.info(f"{CYAN}All {len(article['_candidates'])} candidates:{RESET}")
            for i, c in enumerate(article["_candidates"], 1):
                log.info(f"  {i}. {c['title']}")
                log.info(f"     {DIM}{c['url']}{RESET}")
        return

    log.info(f"{BLUE}Summarizing: {article['url']}{RESET}")
    summary = query_perplexity(
        f"Summarize this news article in 2-3 paragraphs for a geopolitics discussion forum: {article['title']} {article['url']} \n\n Make sure to include key facts, context, and implications. Avoid opinions or analysis. Focus on the who, what, when, where, and why. Donot ask any follow up questions."
    )
    if not summary or len(summary) < 160:
        log.error("Failed to get summary or summary too short. Exiting.")
        notify_failure(
            f"Summary generation failed for article \"{article['title']}\"\n\n"
            f"URL: {article['url']}\n\n"
            f"Most likely the Perplexity session cookies in the Firefox profile "
            f"have expired (sign-in wall). Log in to perplexity.ai in Firefox to fix."
        )
        return

    log.info(f"{BLUE}Posting to Reddit...{RESET}")
    post_to_reddit(article, summary)
    reset_failure_notification()
    log.info(f"{GREEN}{BOLD}Done ✓{RESET}")


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true", help="Only fetch feeds, filter, and check Reddit duplicates — no summarizing or posting")
    args = parser.parse_args()
    if args.dry_run:
        os.environ["DRY_RUN"] = "1"
    try:
        main(dry_run=args.dry_run)
    except Exception as e:
        log.exception(f"Unexpected crash: {e}")
        notify_failure(f"Unexpected crash: {e!r}")
        raise SystemExit(1)
