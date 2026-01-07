# =========================
# UNTESTED CODE - PLEASE TEST BEFORE MERGING TO MAIN
# =========================

import requests
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

# =========================
# Configuration
# =========================
API_TOKEN = "YOUR-API-TOKEN-HERE"

BASE_URL = "https://api.up.com.au/api/v1"
OUTPUT_DIR = Path(".")
WRITE_COMBINED_OFX = True          # Also write a single combined file containing all accounts
INCLUDE_PENDING = False            # If False, only includes SETTLED transactions (recommended for most importers)

# OFX identifiers (these are not provided by Up; set sensible constants)
BANK_ID = "UP"                     # BANKID in OFX. If your importer expects a numeric ID, change this.
ORG = "Up"
FID = "UP"                         # Some importers care; some ignore.

USER_AGENT = "up-to-ofx/1.0"


# =========================
# Helpers
# =========================
def ofx_escape(text: str) -> str:
    """OFX SGML is forgiving, but keep it tidy."""
    if text is None:
        return ""
    return (
        str(text)
        .replace("&", "and")
        .replace("<", "(")
        .replace(">", ")")
        .strip()
    )

def to_ofx_datetime(dt_str: str) -> str:
    """
    Up provides ISO-8601 timestamps (UTC). OFX 1.x typically uses:
    YYYYMMDDHHMMSS[.mmm][gmt offset:TZ]
    We'll output UTC with +0000 offset: YYYYMMDDHHMMSS.000[+0000:UTC]
    """
    if not dt_str:
        return ""
    dt = datetime.fromisoformat(dt_str.replace("Z", "+00:00"))
    dt = dt.astimezone(timezone.utc)
    return dt.strftime("%Y%m%d%H%M%S") + ".000[+0000:UTC]"

def money_to_decimal(value_str: str) -> Decimal:
    try:
        return Decimal(value_str)
    except (InvalidOperation, TypeError):
        return Decimal("0.00")

def txn_type_from_amount(amount: Decimal) -> str:
    # OFX TRNTYPE is a controlled-ish vocabulary; DEBIT/CREDIT is broadly accepted.
    return "DEBIT" if amount < 0 else "CREDIT"

def safe_filename(name: str) -> str:
    keep = "".join(c if c.isalnum() or c in ("-", "_", ".") else "_" for c in name)
    return keep.strip("_") or "account"

def build_ofx_header() -> str:
    # OFX 1.0.2 SGML header
    return "\n".join([
        "OFXHEADER:100",
        "DATA:OFXSGML",
        "VERSION:102",
        "SECURITY:NONE",
        "ENCODING:UTF-8",
        "CHARSET:NONE",
        "COMPRESSION:NONE",
        "OLDFILEUID:NONE",
        "NEWFILEUID:NONE",
        "",
    ])

def build_signon_block() -> str:
    now = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S") + ".000[+0000:UTC]"
    return f"""
<SIGNONMSGSRSV1>
  <SONRS>
    <STATUS>
      <CODE>0
      <SEVERITY>INFO
    </STATUS>
    <DTSERVER>{now}
    <LANGUAGE>ENG
    <FI>
      <ORG>{ofx_escape(ORG)}
      <FID>{ofx_escape(FID)}
    </FI>
  </SONRS>
</SIGNONMSGSRSV1>
""".strip()

def build_stmt_for_account(account, account_transactions) -> str:
    acct_id = account["id"]
    attrs = account.get("attributes", {})
    acct_name = attrs.get("displayName") or attrs.get("name") or acct_id
    currency = attrs.get("balance", {}).get("currencyCode") or "AUD"

    # Filter & sort transactions
    filtered = []
    for t in account_transactions:
        a = t.get("attributes", {})
        status = (a.get("status") or "").upper()
        settled_at = a.get("settledAt")
        if INCLUDE_PENDING:
            filtered.append(t)
        else:
            # Commonly: only SETTLED have settledAt (best for importing)
            if status == "SETTLED" and settled_at:
                filtered.append(t)

    # Sort by posted date (use settledAt if available else createdAt)
    def txn_sort_key(t):
        a = t.get("attributes", {})
        return a.get("settledAt") or a.get("createdAt") or ""

    filtered.sort(key=txn_sort_key)

    # Determine date range for BANKTRANLIST
    if filtered:
        first_dt = filtered[0]["attributes"].get("settledAt") or filtered[0]["attributes"].get("createdAt")
        last_dt = filtered[-1]["attributes"].get("settledAt") or filtered[-1]["attributes"].get("createdAt")
        dt_start = to_ofx_datetime(first_dt)
        dt_end = to_ofx_datetime(last_dt)
    else:
        dt_start = ""
        dt_end = ""

    # Build <STMTTRN> list
    stmttrn_blocks = []
    for t in filtered:
        tid = t.get("id", "")
        a = t.get("attributes", {})

        desc = a.get("description") or ""
        msg = a.get("message") or ""
        raw = a.get("rawText") or ""
        memo = " | ".join([x for x in [desc, msg, raw] if x]).strip()
        memo = ofx_escape(memo)

        amount = money_to_decimal(a.get("amount", {}).get("value"))
        trn_type = txn_type_from_amount(amount)

        # Prefer settledAt for posted date; fall back to createdAt
        posted = a.get("settledAt") or a.get("createdAt") or ""
        dt_posted = to_ofx_datetime(posted)

        # OFX expects positive/negative with decimal point
        trn_amt = f"{amount:.2f}"

        # NAME is often merchant/short description; MEMO can be longer
        name = ofx_escape(desc)[:32] if desc else "UP"

        stmttrn_blocks.append(f"""
        <STMTTRN>
          <TRNTYPE>{trn_type}
          <DTPOSTED>{dt_posted}
          <TRNAMT>{trn_amt}
          <FITID>{ofx_escape(tid)}
          <NAME>{name}
          <MEMO>{memo}
        </STMTTRN>
        """.rstrip())

    stmttrn_list = "\n".join(stmttrn_blocks)

    # Many importers ignore LEDGERBAL; leaving it out is often fine.
    # If you want it, you'd need to use the account balance endpoint/field accurately at statement end.
    return f"""
<STMTTRNRS>
  <TRNUID>{ofx_escape(acct_id)}
  <STATUS>
    <CODE>0
    <SEVERITY>INFO
  </STATUS>
  <STMTRS>
    <CURDEF>{ofx_escape(currency)}
    <BANKACCTFROM>
      <BANKID>{ofx_escape(BANK_ID)}
      <ACCTID>{ofx_escape(acct_id)}
      <ACCTTYPE>CHECKING
    </BANKACCTFROM>
    <BANKTRANLIST>
      <DTSTART>{dt_start}
      <DTEND>{dt_end}
{stmttrn_list}
    </BANKTRANLIST>
  </STMTRS>
</STMTTRNRS>
""".strip(), acct_name

def fetch_all_pages(session: requests.Session, url: str):
    """Follow Up API pagination via links.next until exhausted."""
    items = []
    next_url = url
    while next_url:
        r = session.get(next_url, timeout=30)
        r.raise_for_status()
        payload = r.json()

        items.extend(payload.get("data", []))

        links = payload.get("links") or {}
        next_url = links.get("next")
    return items


# =========================
# Main
# =========================
def main():
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    session = requests.Session()
    session.headers.update({
        "Authorization": f"Bearer {API_TOKEN}",
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
    })

    # Step 1: accounts
    accounts = fetch_all_pages(session, f"{BASE_URL}/accounts")

    # Step 2: transactions per account
    account_txns = {}
    for account in accounts:
        account_id = account["id"]
        txns_url = f"{BASE_URL}/accounts/{account_id}/transactions"
        account_txns[account_id] = fetch_all_pages(session, txns_url)

    # Step 3: write OFX (per account)
    header = build_ofx_header()
    signon = build_signon_block()

    stmt_blocks = []
    for account in accounts:
        block, acct_name = build_stmt_for_account(account, account_txns.get(account["id"], []))
        stmt_blocks.append(block)

        attrs = account.get("attributes", {})
        label = attrs.get("displayName") or attrs.get("name") or acct_name
        filename = OUTPUT_DIR / f"{safe_filename(label)}_{account['id']}.ofx"

        ofx_text = header + "<OFX>\n" + signon + "\n<BANKMSGSRSV1>\n" + block + "\n</BANKMSGSRSV1>\n</OFX>\n"
        filename.write_text(ofx_text, encoding="utf-8")
        print(f"Wrote: {filename}")

    # Optional combined file
    if WRITE_COMBINED_OFX:
        combined = header + "<OFX>\n" + signon + "\n<BANKMSGSRSV1>\n" + "\n".join(stmt_blocks) + "\n</BANKMSGSRSV1>\n</OFX>\n"
        combined_file = OUTPUT_DIR / "up_all_accounts.ofx"
        combined_file.write_text(combined, encoding="utf-8")
        print(f"Wrote: {combined_file}")

if __name__ == "__main__":
    main()
