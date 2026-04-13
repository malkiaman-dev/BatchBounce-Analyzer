#!/usr/bin/env python3
"""
MalkiBouncer – Full Batch Block Detector (Last 50 DSN Emails Only)

- For each Gmail account:
  - Look at ONLY the last 50 *bounce/DSN emails* in INBOX (and optionally Spam).
  - Detect if any of those are "full batch blocked" (>= 10 recipients).
- Keeps read/unread status unchanged (BODY.PEEK[]).
- Writes CSV:
    gmail_account, recipient
  (one row per recipient from blocked batches; deduplicated).
- Prints, per account: how many fully blocked batches.
- End summary: accounts + recipients that had blocked batches.
"""

import imaplib
import email
import re
import json
import csv
import os
import time
import socket
from email.header import decode_header, make_header
from html import unescape
from typing import Optional, Dict, Any, Tuple, Set, List

IMAP_HOST = "imap.gmail.com"

# Set a sane socket timeout so we never "hang" forever
socket.setdefaulttimeout(15)

# Number of recipients per batch (1 To + 9 Bcc)
BATCH_SIZE = 10

# How many recent *DSN* messages per folder to scan
LAST_N_MESSAGES = 50

# Where to read Gmail logins from
CREDENTIALS_FILE = "credentials.json"

# Output CSV
OUTPUT_CSV = "full_batch_blocks_report.csv"

# Whether to also scan Spam folder
SCAN_SPAM = True

# Retries for network / IMAP issues
MAX_ACCOUNT_RETRIES = 3
RETRY_DELAY_SECONDS = 5


# ----------------- Helpers ----------------- #

def load_credentials(path: str):
    if not os.path.exists(path):
        raise FileNotFoundError(f"Credentials file not found: {path}")
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, list):
        raise ValueError("credentials.json must contain a list of {email, password} objects.")
    return data


def decode_str(s: str) -> str:
    if not s:
        return ""
    try:
        return str(make_header(decode_header(s)))
    except Exception:
        return s


def strip_html(html: str) -> str:
    """Very rough HTML → text stripper (good enough for DSNs)."""
    html = re.sub(r"(?is)<(script|style).*?>.*?(</\1>)", "", html)
    html = re.sub(r"(?s)<[^>]+>", " ", html)
    html = unescape(html)
    html = re.sub(r"\s+", " ", html)
    return html.strip()


def get_text_payload(msg: email.message.Message) -> str:
    """
    Return best-effort plain text from text/plain or text/html.

    Many Gmail "Message blocked" notices are HTML-only, so we need this.
    """
    text_parts = []
    html_parts = []

    if msg.is_multipart():
        for part in msg.walk():
            ctype = part.get_content_type()
            disp = str(part.get("Content-Disposition") or "").lower()

            if "attachment" in disp:
                continue

            try:
                charset = part.get_content_charset() or "utf-8"
                payload = part.get_payload(decode=True)
                if payload is None:
                    continue
                decoded = payload.decode(charset, errors="replace")
            except Exception:
                continue

            if ctype == "text/plain":
                text_parts.append(decoded)
            elif ctype == "text/html":
                html_parts.append(decoded)
    else:
        try:
            charset = msg.get_content_charset() or "utf-8"
            payload = msg.get_payload(decode=True)
            if payload is not None:
                decoded = payload.decode(charset, errors="replace")
            else:
                decoded = msg.get_payload()
        except Exception:
            decoded = msg.get_payload()

        ctype = msg.get_content_type()
        if ctype == "text/plain":
            text_parts.append(decoded)
        elif ctype == "text/html":
            html_parts.append(decoded)

    if text_parts:
        return "\n".join(text_parts)

    if html_parts:
        combined_html = "\n".join(html_parts)
        return strip_html(combined_html)

    return ""


def extract_original_message_id(msg: email.message.Message, body: str) -> Optional[str]:
    """
    Try to extract the original message-id that this DSN refers to.
    """
    in_reply_to = msg.get("In-Reply-To")
    if in_reply_to:
        in_reply_to = in_reply_to.strip()
        m = re.search(r"<([^>]+)>", in_reply_to)
        return m.group(0) if m else in_reply_to

    refs = msg.get("References")
    if refs:
        m = re.search(r"<([^>]+)>", refs)
        if m:
            return "<" + m.group(1) + ">"

    m = re.search(r"Message-ID:\s*(<[^>]+>)", body, re.IGNORECASE)
    if m:
        return m.group(1)

    return None


def extract_failed_recipients(msg: email.message.Message, body: str) -> list[str]:
    """
    Extract failed recipients from DSN / bounce content.
    """
    recipients: set[str] = set()

    # 1. X-Failed-Recipients header
    x_failed = msg.get_all("X-Failed-Recipients", [])
    for header_val in x_failed:
        for raw_piece in re.split(r"[,\s]+", header_val.strip()):
            if "@" in raw_piece:
                recipients.add(raw_piece.strip("<>;()\"'"))

    # 2. Final-Recipient lines in body
    for line in body.splitlines():
        m = re.search(r"Final-Recipient:\s*rfc822;\s*([^\s]+)", line, re.IGNORECASE)
        if m:
            recipients.add(m.group(1).strip("<>;()\"'"))

    # 3. Gmail "Your message to X has been blocked" pattern
    blocked_matches = re.findall(
        r"Your message to\s+([^\s]+)\s+has been blocked",
        body,
        flags=re.IGNORECASE,
    )
    for addr in blocked_matches:
        if "@" in addr:
            recipients.add(addr.strip("<>;()\"'"))

    # 4. Fallback regex near common failure phrases
    if not recipients:
        failure_blocks = re.findall(
            r"(?:failed|undeliverable|could not be delivered|blocked)[\s\S]{0,300}",
            body,
            flags=re.IGNORECASE,
        )
        for block in failure_blocks:
            for m in re.findall(r"[\w\.-]+@[\w\.-]+\.\w+", block):
                recipients.add(m.strip("<>;()\"'"))

    return sorted(recipients)


def is_probable_block(body: str) -> bool:
    text = body.lower()
    patterns = [
        r"your message to .* has been blocked",
        r"message blocked",
        r"blocked",
        r"rate limit",
        r"quota exceeded",
        r"daily user sending quota exceeded",
        r"temporarily deferred",
        r"too many.*messages",
    ]
    return any(re.search(p, text) for p in patterns)


# ----------------- Core Logic ----------------- #

def get_last_n_bounce_uids(conn, n: int) -> list[bytes]:
    """
    Return the UIDs of the *latest N DSN/bounce emails* in the folder.

    We search only:
      FROM "Mail Delivery Subsystem"
      FROM "mailer-daemon"
    so we don't fetch big normal emails.
    """
    uid_set = set()

    try:
        # Mail Delivery Subsystem
        status1, data1 = conn.uid("SEARCH", None, 'FROM', '"Mail Delivery Subsystem"')
        if status1 == "OK" and data1 and data1[0]:
            uid_set.update(data1[0].split())
    except Exception as e:
        print(f"   ⚠️ UID SEARCH error (Mail Delivery Subsystem): {e}")

    try:
        # mailer-daemon
        status2, data2 = conn.uid("SEARCH", None, 'FROM', 'mailer-daemon')
        if status2 == "OK" and data2 and data2[0]:
            uid_set.update(data2[0].split())
    except Exception as e:
        print(f"   ⚠️ UID SEARCH error (mailer-daemon): {e}")

    if not uid_set:
        return []

    # Sort numerically, take last N
    uids = sorted(uid_set, key=lambda x: int(x))
    if len(uids) > n:
        uids = uids[-n:]

    return uids


def process_account(email_addr: str, password: str) -> Dict[str, Dict[str, Any]]:
    """
    Process INBOX (and optional Spam) for a single account.

    Returns:
      batches: {
        batch_id: {
          "recipients": set([...]),
          "probable_block": bool,
          "subjects": set([...]),
        },
        ...
      }
    """
    print(f"\n📬 Processing account: {email_addr}")

    conn = imaplib.IMAP4_SSL(IMAP_HOST)
    conn.login(email_addr, password)

    folders = ["INBOX"]
    if SCAN_SPAM:
        folders.append("[Gmail]/Spam")

    batches: Dict[str, Dict[str, Any]] = {}

    for folder in folders:
        try:
            conn.select(folder)
        except Exception as e:
            print(f"   ⚠️ Could not select {folder} for {email_addr}: {e}")
            continue

        uids = get_last_n_bounce_uids(conn, LAST_N_MESSAGES)
        if not uids:
            continue

        for u in uids:
            try:
                # Use BODY.PEEK[] to avoid changing read/unread
                status, msg_data = conn.uid("FETCH", u, "(BODY.PEEK[])")
                if status != "OK" or not msg_data or msg_data[0] is None:
                    continue
            except Exception as e:
                print(f"     ⚠️ Fetch error for UID {u}: {e}")
                continue

            try:
                raw_email = msg_data[0][1]
            except Exception:
                continue

            msg = email.message_from_bytes(raw_email)

            body = get_text_payload(msg)
            batch_id = extract_original_message_id(msg, body)
            if not batch_id:
                continue

            recipients = extract_failed_recipients(msg, body)
            if not recipients:
                continue

            if batch_id not in batches:
                batches[batch_id] = {
                    "recipients": set(),
                    "probable_block": False,
                    "subjects": set(),
                }

            subj = decode_str(msg.get("Subject", ""))
            batches[batch_id]["recipients"].update(recipients)
            batches[batch_id]["subjects"].add(subj)
            if is_probable_block(body):
                batches[batch_id]["probable_block"] = True

    conn.logout()
    return batches


def process_account_with_retry(email_addr: str, password: str) -> Dict[str, Dict[str, Any]]:
    attempt = 0
    while attempt < MAX_ACCOUNT_RETRIES:
        try:
            return process_account(email_addr, password)
        except (socket.error, imaplib.IMAP4.error, OSError) as e:
            attempt += 1
            print(
                f"❌ Network/IMAP error for {email_addr} "
                f"(attempt {attempt}/{MAX_ACCOUNT_RETRIES}): {e}"
            )
            if attempt < MAX_ACCOUNT_RETRIES:
                print(f"   ⏳ Retrying {email_addr} in {RETRY_DELAY_SECONDS} seconds...")
                time.sleep(RETRY_DELAY_SECONDS)
            else:
                print(f"   🚫 Giving up on {email_addr} after {MAX_ACCOUNT_RETRIES} attempts.")
                return {}
        except Exception as e:
            attempt += 1
            print(
                f"❌ Unexpected error for {email_addr} "
                f"(attempt {attempt}/{MAX_ACCOUNT_RETRIES}): {e}"
            )
            if attempt < MAX_ACCOUNT_RETRIES:
                print(f"   ⏳ Retrying {email_addr} in {RETRY_DELAY_SECONDS} seconds...")
                time.sleep(RETRY_DELAY_SECONDS)
            else:
                print(f"   🚫 Giving up on {email_addr} after {MAX_ACCOUNT_RETRIES} attempts.")
                return {}


def main():
    try:
        creds = load_credentials(CREDENTIALS_FILE)
    except Exception as e:
        print(f"❌ Could not load credentials: {e}")
        return

    print("🚀 Starting MalkiBouncer Full-Batch Block Detector (Last 50 DSN emails)...")
    print(f"   Batch size set to: {BATCH_SIZE}")
    print(f"   Checking last {LAST_N_MESSAGES} DSN messages per folder (INBOX + Spam={SCAN_SPAM}).")

    row_keys: Set[Tuple[str, str]] = set()  # (gmail_account, recipient)
    blocked_accounts: Set[str] = set()

    for cred in creds:
        email_addr = cred.get("email")
        password = (
            cred.get("password")
            or cred.get("app_password")
            or cred.get("app__password")
        )

        if not email_addr or not password:
            print(f"⚠️ Skipping credential entry (missing email/password): {cred}")
            continue

        batches = process_account_with_retry(email_addr, password)

        account_full_batches = 0

        for _batch_id, info in batches.items():
            num_recipients = len(info["recipients"])
            if num_recipients >= BATCH_SIZE:
                account_full_batches += 1
                for r in sorted(info["recipients"]):
                    row_keys.add((email_addr, r))

        print(
            f"\n📩 {email_addr} has {account_full_batches} fully blocked batch(es) "
            f"in last {LAST_N_MESSAGES} DSN messages.\n"
        )

        if account_full_batches > 0:
            blocked_accounts.add(email_addr)

    # Write CSV
    if row_keys:
        fieldnames = ["gmail_account", "recipient"]
        try:
            with open(OUTPUT_CSV, "w", newline="", encoding="utf-8") as f:
                writer = csv.DictWriter(f, fieldnames=fieldnames)
                writer.writeheader()
                for ga, rc in sorted(row_keys):
                    writer.writerow({"gmail_account": ga, "recipient": rc})
        except Exception as e:
            print(f"\n⚠️ Failed to write CSV report: {e}")
    else:
        print("\n✅ No full-batch blocks detected in the last DSN messages across all accounts.")

    # Final summary
    if blocked_accounts:
        print("\n📋 Gmail accounts with at least one fully blocked batch (last DSN messages):")
        for acc in sorted(blocked_accounts):
            print(f"   - {acc}")

        all_recipients = sorted({rc for (_ga, rc) in row_keys})
        print("\n📧 Unique recipient emails that appeared in blocked batches:")
        for rc in all_recipients:
            print(f"   - {rc}")
    else:
        print("\nℹ️ No accounts with fully blocked batches in the last DSN messages.")


if __name__ == "__main__":
    main()
