import csv
import hashlib
import json
import os
import re
import sys
import time

from google import genai
from google.genai import types
from pypdf import PdfReader

MODEL = "gemini-3.5-flash-lite"
DOCS_DIR = "documents"
CATEGORIES = {"meal", "transport", "accommodation", "equipment", "software", "services", "other"}
TRANSPORT_TYPES = {"public", "taxi", "other", "not_transport"}
YES_NO = {"yes", "no", "unclear"}
SECONDS_BETWEEN_CALLS = 5   # stays under 15 requests/minute
MAX_RETRIES = 5

PROMPT = """You extract facts from an expense document. Do NOT decide whether it is approved.
Return ONLY valid JSON with exactly these fields:
- category: one of meal, transport, accommodation, equipment, software, services, other
  (if there are several categories, use the one with the largest total amount)
- amount: total amount of the document as a number (negative for a credit note)
- currency: ISO code, e.g. EUR
- has_alcohol: true/false (any alcoholic drink among the line items)
- alcohol_amount: total amount of the alcoholic items as a number (0 if there is no alcohol)
- is_personal: true/false (clearly a personal, non-business expense)
- business_purpose: "yes", "no" or "unclear" (judge from the claim description and the document)
- client_meal: true/false (meal with a client, based on the description)
- client_name_stated: true/false (client's name is given in the description)
- transport_type: "public", "taxi", "other" or "not_transport"
- taxi_for_business: "yes", "no" or "unclear" (only relevant for taxi, otherwise "unclear")
- nights: number of nights for accommodation, otherwise 0
- note: one short sentence describing what the document is

Claim description: {description}
Document text:
{text}"""


def read_pdf_text(path):
    text = ""
    for page in PdfReader(path).pages:
        text += page.extract_text() or ""
    return text.strip()


def validate_facts(d):
    if d["category"] not in CATEGORIES:
        raise ValueError(f"bad category: {d['category']}")
    d["amount"] = float(d["amount"])
    d["nights"] = int(d["nights"])
    d["alcohol_amount"] = float(d["alcohol_amount"])
    d["currency"] = str(d["currency"]).upper()
    for key in ("has_alcohol", "is_personal", "client_meal", "client_name_stated"):
        if not isinstance(d[key], bool):
            raise ValueError(f"{key} is not a boolean")
    if d["business_purpose"] not in YES_NO or d["taxi_for_business"] not in YES_NO:
        raise ValueError("bad yes/no value")
    if d["transport_type"] not in TRANSPORT_TYPES:
        raise ValueError(f"bad transport_type: {d['transport_type']}")
    return d


def extract_facts(client, claim, text):
    prompt = PROMPT.format(description=claim["description"], text=text)
    config = types.GenerateContentConfig(
        temperature=0, response_mime_type="application/json")
    last_error = None
    for attempt in range(MAX_RETRIES):
        try:
            response = client.models.generate_content(
                model=MODEL, contents=prompt, config=config)
            raw = response.text.strip().removeprefix("```json").removesuffix("```").strip()
            return validate_facts(json.loads(raw))
        except Exception as error:
            last_error = error
            print(f"  attempt {attempt + 1} failed: {str(error)[:120]}")
            if "404" in str(error) or "401" in str(error) or "403" in str(error):
                break   # not temporary, retrying will not help
            time.sleep(5 * (attempt + 1))   # back off for 429/503
    raise RuntimeError(f"AI extraction failed: {last_error}")


def decide(claim, facts, duplicate):
    """Business rules live here, in code, not in the prompt."""
    amount = round(facts["amount"], 2)
    claimed = round(float(claim["amount_eur"]), 2)
    category = facts["category"]

    if duplicate:
        return "MANUAL_REVIEW", "This document was submitted more than once. Check which claim is the original."
    if amount < 0:
        return "MANUAL_REVIEW", "Credit note (negative amount). Check why a refund was issued."
    if facts["currency"] != "EUR":
        return "MANUAL_REVIEW", f"Document is in {facts['currency']}, not EUR. Check the conversion."
    if abs(amount - claimed) > 0.01:
        return "MANUAL_REVIEW", f"Claimed {claimed:.2f} EUR but document shows {amount:.2f} EUR. Check which is correct."
    if facts["has_alcohol"]:
        alcohol = round(facts["alcohol_amount"], 2)
        if alcohol <= 0 or alcohol > amount + 0.01:
            return "MANUAL_REVIEW", "Alcohol was detected but its amount is unclear. Check the receipt and reimburse only the non-alcohol part."
        if alcohol >= amount - 0.01:
            return "REJECTED", "The whole document is alcohol, which is not reimbursed."
        rest = round(amount - alcohol, 2)
        return "MANUAL_REVIEW", (f"Receipt mixes alcohol ({alcohol:.2f} EUR) with other items ({rest:.2f} EUR). "
                                 "Alcohol is not reimbursed: reimburse only the non-alcohol part after checking it against the policy.")
    if facts["is_personal"]:
        return "REJECTED", "Personal expense, which is not reimbursed."
    if facts["business_purpose"] == "no":
        return "REJECTED", "No business purpose."
    if facts["business_purpose"] == "unclear":
        return "MANUAL_REVIEW", "Business purpose is unclear. Ask the employee to explain it."

    if category == "meal":
        client_ok = facts["client_meal"] and facts["client_name_stated"]
        limit = 80 if client_ok else 30
        if amount <= limit:
            return "APPROVED", f"Meal of {amount:.2f} EUR is within the {limit} EUR limit."
        hint = " A client meal needs the client's name." if facts["client_meal"] and not client_ok else ""
        return "REJECTED", f"Meal of {amount:.2f} EUR exceeds the {limit} EUR limit.{hint}"

    if category == "transport":
        if facts["transport_type"] == "public":
            return "APPROVED", "Public transport is always approved."
        if facts["transport_type"] == "taxi":
            if facts["taxi_for_business"] == "yes":
                return "APPROVED", "Taxi for business purposes."
            if facts["taxi_for_business"] == "no":
                return "REJECTED", "Taxi is not for business."
            return "MANUAL_REVIEW", "Check whether the taxi ride was for business."
        return "MANUAL_REVIEW", "Transport type is not public transport or taxi. Check the document."

    if category == "accommodation":
        if facts["nights"] < 1:
            return "MANUAL_REVIEW", "Number of nights is unclear. Check the dates on the document."
        per_night = amount / facts["nights"]
        if per_night <= 120:
            return "APPROVED", f"{per_night:.2f} EUR per night is within the 120 EUR limit."
        return "REJECTED", f"{per_night:.2f} EUR per night exceeds the 120 EUR limit."

    if category in ("equipment", "software", "services"):
        if amount <= 200:
            return "APPROVED", f"{category.capitalize()} of {amount:.2f} EUR is within the 200 EUR limit."
        return "MANUAL_REVIEW", f"{category.capitalize()} over 200 EUR ({amount:.2f}). Check the purchase approval."

    return "MANUAL_REVIEW", "Category 'other'. Check what the expense is."


def normalized_hash(text):
    return hashlib.sha256(re.sub(r"\s+", " ", text).encode()).hexdigest()


def main():
    limit = int(sys.argv[1]) if len(sys.argv) > 1 else None   # e.g. python pipeline.py 3
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        sys.exit("Set GEMINI_API_KEY first (see README).")
    client = genai.Client(api_key=api_key)

    with open("claims.csv", encoding="utf-8") as f:
        claims = list(csv.DictReader(f))

    # read all documents first (needed for duplicate detection)
    texts, hashes = {}, {}
    for claim in claims:
        path = os.path.join(DOCS_DIR, claim["document"])
        try:
            texts[claim["id"]] = read_pdf_text(path)
        except Exception:
            texts[claim["id"]] = None
        if texts[claim["id"]]:
            hashes[claim["id"]] = normalized_hash(texts[claim["id"]])
    counts = {}
    for h in hashes.values():
        counts[h] = counts.get(h, 0) + 1

    results = []
    for claim in (claims[:limit] if limit else claims):
        cid = claim["id"]
        claimed = round(float(claim["amount_eur"]), 2)
        text = texts[cid]
        if not text:
            results.append((cid, "other", claimed, "MANUAL_REVIEW",
                            "Document is missing or unreadable. Check the attachment."))
            continue
        duplicate = counts[hashes[cid]] > 1
        try:
            facts = extract_facts(client, claim, text)
            decision, reasoning = decide(claim, facts, duplicate)
            results.append((cid, facts["category"], round(facts["amount"], 2), decision, reasoning))
        except Exception as error:
            results.append((cid, "other", claimed, "MANUAL_REVIEW",
                            f"AI processing failed ({str(error)[:80]}). Review manually."))
        print(cid, results[-1][1:4])
        time.sleep(SECONDS_BETWEEN_CALLS)

    with open("results.csv", "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["id", "category", "amount_eur", "decision", "reasoning"])
        for cid, category, amount, decision, reasoning in results:
            writer.writerow([cid, category, f"{amount:.2f}", decision, reasoning])
    print("Saved results.csv")


if __name__ == "__main__":
    main()