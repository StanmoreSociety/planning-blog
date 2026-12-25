#!/usr/bin/env python3
"""Collect PlanNexus evidence for an on-demand Copilot assessment."""

import argparse
import calendar
from collections import Counter
from datetime import date, datetime, timedelta, timezone
import email.utils
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid

from pypdf import PdfReader

API = "https://api.plannexus.io"
ROOT = Path(__file__).resolve().parent.parent
CACHE = ROOT / ".planning-data"
LEDGER = ROOT / "_data" / "retry-ledger.json"
SCOPE = "ha7-harrow-v1"
FIELDS = (
    "id", "reference", "address", "postcode", "description", "application_type",
    "status", "date_received", "date_validated", "first_published_at",
    "consultation_end_date", "source_url", "authority_name", "ward",
    "latitude", "longitude", "geocode_precision", "constraints",
    "parent_reference", "parent_application_id",
)


class APIError(Exception):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise APIError("PlanNexus returned an unexpected redirect")


def parse_time(value):
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.tzinfo is None:
        raise ValueError("A timestamp with a timezone is required")
    return result.astimezone(timezone.utc)


def timestamp(value):
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


class Client:
    def __init__(self, key):
        self.key = key
        self.opener = urllib.request.build_opener(NoRedirect)

    def get(self, path, params=None):
        url = API + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        request = urllib.request.Request(
            url, headers={"X-API-Key": self.key, "Accept": "application/json, application/pdf"}
        )
        try:
            with self.opener.open(request, timeout=90) as response:
                return response.read(), response.headers
        except urllib.error.HTTPError as error:
            raise APIError(f"PlanNexus returned HTTP {error.code} for {path}") from error
        except urllib.error.URLError as error:
            raise APIError(f"PlanNexus request failed for {path}: {error.reason}") from error

    def json(self, path, params=None):
        data, headers = self.get(path, params)
        try:
            return json.loads(data), headers
        except (ValueError, UnicodeDecodeError) as error:
            raise APIError(f"PlanNexus returned invalid JSON for {path}") from error


def search(client, since):
    page = 1
    results = []
    server_time = None
    while True:
        data, headers = client.json("/v1/applications", {
            "postcode": "HA7", "changed_since": timestamp(since), "per_page": 100, "page": page,
        })
        if not isinstance(data.get("data"), list) or not isinstance(data.get("meta"), dict):
            raise APIError("Unexpected PlanNexus search response")
        meta = data["meta"]
        if meta.get("preview") or meta.get("notice") or headers.get("X-PlanNexus-Data-Delay"):
            raise APIError("PlanNexus returned preview or delayed data; fresh coverage cannot be assured")
        if server_time is None:
            date = headers.get("Date")
            if not date:
                raise APIError("PlanNexus response has no Date header for the next checkpoint")
            server_time = email.utils.parsedate_to_datetime(date).astimezone(timezone.utc)
        results.extend(data["data"])
        pages = meta.get("total_pages", meta.get("pages"))
        if not isinstance(pages, int):
            raise APIError("PlanNexus search response is missing pagination metadata")
        if page >= pages:
            return results, server_time
        page += 1


def classify(application, since):
    authority = application.get("authority_name")
    if not isinstance(authority, str) or not authority.strip():
        return "unknown_authority"
    if authority.strip().casefold() != "harrow":
        return "outside"
    postcode = re.sub(r"\s+", "", application.get("postcode") or "").upper()
    if not postcode:
        return "unknown_postcode"
    if not re.fullmatch(r"HA7(?:\d[A-Z]{2})?", postcode):
        return "outside"
    first_published = application.get("first_published_at")
    if not first_published:
        return "unknown_date"
    if parse_time(first_published) < since:
        return "old"
    return "in_scope"


def extract_pdf(path, text_path):
    try:
        reader = PdfReader(path)
        if reader.is_encrypted:
            return "unreadable", "PDF is encrypted"
        pages = [page.extract_text() or "" for page in reader.pages]
        if not pages:
            return "unreadable", "PDF has no pages"
        text = "\n\n".join(f"--- Page {i} ---\n{page}" for i, page in enumerate(pages, 1))
        text_path.write_text(text, encoding="utf-8")
        if not shutil.which("swift") or sys.platform != "darwin":
            return "unreadable", "PDF visual review requires macOS Swift/PDFKit rendering"
        prefix = path.with_suffix("")
        page_numbers = range(1, len(pages) + 1)
        command = ["swift", str(ROOT / "scripts" / "render_pdf.swift"), str(path), str(prefix)]
        command.extend(map(str, page_numbers))
        result = subprocess.run(command, capture_output=True, text=True, timeout=120)
        if result.returncode:
            return "unreadable", f"PDF page rendering failed: {result.stderr.strip()}"
        if any(not prefix.with_name(f"{prefix.name}-page-{number:03}.png").exists() for number in page_numbers):
            return "unreadable", "PDF page rendering did not produce all expected images"
        return "downloaded", "Rendered pages must be visually reviewed"
    except Exception as error:
        return "unreadable", f"PDF extraction failed: {type(error).__name__}: {error}"


def prepare_documents(client, application_id, directory):
    path = f"/v1/applications/{application_id}/documents"
    cached, _ = client.json(path)
    live, _ = client.json(path + "/live")
    if not isinstance(cached, list) or not isinstance(live, list):
        raise APIError("Unexpected PlanNexus document listing response")
    if not cached or not live:
        raise APIError("PlanNexus returned an empty document listing; verify the council portal")
    cached_counts = Counter(doc.get("download_key") for doc in cached)
    live_counts = Counter(doc.get("key") for doc in live)
    if cached_counts != live_counts or None in cached_counts:
        raise APIError("Cached and live document listings differ; reconcile them before assessment")
    directory.mkdir(parents=True, exist_ok=True)
    documents = []
    for doc in cached:
        doc_id = str(uuid.UUID(doc["id"]))
        key = doc["download_key"]
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", key):
            raise APIError("Invalid PlanNexus document key")
        pdf_path = directory / f"{doc_id}.pdf"
        text_path = directory / f"{doc_id}.txt"
        other_path = directory / f"{doc_id}.bin"
        record = {
            "id": doc_id, "title": doc.get("title"), "document_type": doc.get("document_type"),
            "date_published": doc.get("date_published"), "council_url": doc.get("url"),
            "pdf": str(pdf_path), "text": str(text_path),
        }
        if not pdf_path.exists() and cached_counts[key] > 1:
            record.update(status="manual_required", reason="PlanNexus uses this download key for multiple documents")
        elif not pdf_path.exists() and other_path.exists():
            record.update(status="manual_required", reason="Downloaded document is not a PDF", other_file=str(other_path))
        else:
            if not pdf_path.exists():
                data, _ = client.get(f"{path}/{key}/file")
                if not data.startswith(b"%PDF-"):
                    other_path.write_bytes(data)
                    record.update(status="manual_required", reason="Downloaded document is not a PDF", other_file=str(other_path))
                    documents.append(record)
                    continue
                pdf_path.write_bytes(data)
            if not pdf_path.read_bytes().startswith(b"%PDF-"):
                record.update(status="manual_required", reason="Supplied file is not a PDF")
            else:
                status, reason = extract_pdf(pdf_path, text_path)
                record.update(status=status, reason=reason)
                record["rendered_pages"] = [str(p) for p in sorted(directory.glob(f"{doc_id}-page-*.png"))]
        documents.append(record)
    return documents


def process(client, application, cache):
    application_id = str(uuid.UUID(application["id"]))
    directory = cache / "applications" / application_id
    directory.mkdir(parents=True, exist_ok=True)
    manifest_path = directory / "manifest.json"
    manifest = {
        "application": {key: application.get(key) for key in FIELDS},
        "documents": [],
        "ready_for_review": False,
    }
    try:
        manifest["documents"] = prepare_documents(client, application_id, directory / "documents")
        manifest["ready_for_review"] = all(d["status"] == "downloaded" for d in manifest["documents"])
    except (APIError, KeyError, ValueError, OSError) as error:
        manifest["error"] = str(error)
    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return manifest_path, manifest


def write_checkpoint(path, value, scope=None):
    temporary = path.with_suffix(".tmp")
    state = {"checkpoint": timestamp(value)}
    if scope is not None:
        state["scope"] = scope
    temporary.write_text(json.dumps(state) + "\n", encoding="utf-8")
    temporary.replace(path)


def load_ledger(path):
    if not path.exists():
        return {"version": 1, "applications": {}}
    ledger = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(ledger, dict) or ledger.get("version") != 1 or not isinstance(ledger.get("applications"), dict):
        raise ValueError("Invalid retry ledger format")
    for application_id, entry in ledger["applications"].items():
        if str(uuid.UUID(application_id)) != application_id or not isinstance(entry, dict):
            raise ValueError("Invalid retry ledger entry")
        if entry.get("status") not in ("blocked", "ready_for_review"):
            raise ValueError("Invalid retry ledger status")
        if not isinstance(entry.get("reference"), str) or not isinstance(entry.get("last_attempt"), str):
            raise ValueError("Invalid retry ledger metadata")
        blockers = entry.get("blockers")
        if not isinstance(blockers, dict) or any(
            not isinstance(key, str) or type(count) is not int or count < 1
            for key, count in blockers.items()
        ):
            raise ValueError("Invalid retry ledger blockers")
        date.fromisoformat(entry["last_attempt"])
        if entry["status"] == "blocked":
            if not isinstance(entry.get("next_retry"), str):
                raise ValueError("Blocked retry ledger entry has no next retry date")
            date.fromisoformat(entry["next_retry"])
    return ledger


def next_month(day):
    year = day.year + (day.month == 12)
    month = day.month % 12 + 1
    return date(year, month, min(day.day, calendar.monthrange(year, month)[1]))


def ledger_blockers(manifest):
    if manifest.get("error"):
        return {"retrieval_or_scope_error": 1}
    blockers = Counter()
    for document in manifest["documents"]:
        if document["status"] == "downloaded":
            continue
        reason = document.get("reason")
        if reason == "PlanNexus uses this download key for multiple documents":
            kind = "ambiguous_document_key"
        elif reason in ("Downloaded document is not a PDF", "Supplied file is not a PDF"):
            kind = "non_pdf"
        elif document["status"] == "unreadable":
            kind = "unreadable_pdf"
        else:
            kind = "other_document_error"
        blockers[kind] += 1
    return dict(blockers)


def record_attempt(path, ledger, application_id, reference, manifest, today):
    applications = ledger["applications"]
    if manifest["ready_for_review"] and application_id not in applications:
        return
    if not isinstance(reference, str) or not re.fullmatch(r"[A-Za-z0-9/._-]{1,60}", reference):
        reference = application_id
    blockers = ledger_blockers(manifest)
    if manifest.get("error") and application_id in applications:
        blockers = {**applications[application_id].get("blockers", {}), **blockers}
    entry = {
        "reference": reference,
        "status": "ready_for_review" if manifest["ready_for_review"] else "blocked",
        "last_attempt": today.isoformat(),
        "blockers": blockers,
    }
    if entry["status"] == "blocked":
        previous = applications.get(application_id, {})
        previous_retry = date.fromisoformat(previous["next_retry"]) if previous.get("status") == "blocked" else today
        entry["next_retry"] = (previous_retry if today < previous_retry else next_month(today)).isoformat()
    applications[application_id] = entry
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(ledger, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    temporary.replace(path)


def retry_due(client, ledger, today):
    issues = []
    attempted = 0
    for application_id, entry in sorted(ledger["applications"].items()):
        if entry["status"] != "blocked" or date.fromisoformat(entry["next_retry"]) > today:
            continue
        attempted += 1
        reference = entry["reference"]
        try:
            detail, _ = client.json(f"/v1/applications/{application_id}")
            if detail.get("id") != application_id:
                raise APIError("PlanNexus returned a different application ID")
            classification = classify(detail, datetime.min.replace(tzinfo=timezone.utc))
            if classification != "in_scope":
                raise APIError(f"Application scope requires manual review: {classification}")
            path, manifest = process(client, detail, CACHE)
            reference = detail.get("reference", reference)
            print(f"{reference}: {path}")
        except (APIError, OSError, ValueError, KeyError) as error:
            manifest = {"ready_for_review": False, "documents": [], "error": str(error)}
        record_attempt(LEDGER, ledger, application_id, reference, manifest, today)
        if not manifest["ready_for_review"]:
            reason = manifest.get("error") or "documents still require attention"
            issues.append(f"{reference}: {reason}")
        else:
            print("  PDFs downloaded; all sources still require human review.")
    if not attempted:
        print("No blocked applications are due for retry.")
    return issues


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--since", help="First publication timestamp, ISO 8601 with timezone")
    mode.add_argument("--retry-due", action="store_true", help="Retry blocked applications due for review")
    args = parser.parse_args(argv)
    key_path = Path(os.environ.get("PLANNEXUS_API_KEY_FILE", "~/.plannexus")).expanduser()
    try:
        os.umask(0o077)
        key = key_path.read_text(encoding="utf-8").strip()
        if not key:
            raise ValueError("API key file is empty")
        client = Client(key)
        now = datetime.now(timezone.utc)
        CACHE.mkdir(parents=True, exist_ok=True)
        ledger = load_ledger(LEDGER)
        if args.retry_due:
            issues = retry_due(client, ledger, now.date())
            if issues:
                print("\nIncomplete retries:", file=sys.stderr)
                for issue in issues:
                    print(f"  {issue}", file=sys.stderr)
                return 1
            return 0
        state_path = CACHE / "state.json"
        if args.since:
            since = parse_time(args.since)
        elif state_path.exists():
            state = json.loads(state_path.read_text(encoding="utf-8"))
            since = parse_time(state["checkpoint"]) - timedelta(days=1)
            if state.get("scope") != SCOPE:
                since = min(since, now - timedelta(days=7))
        else:
            since = now - timedelta(days=7)
            write_checkpoint(state_path, since + timedelta(days=1))
        summaries, server_time = search(client, since)
        issues = []
        seen = set()
        for summary in summaries:
            application_id = str(uuid.UUID(summary["id"]))
            if application_id in seen:
                continue
            seen.add(application_id)
            try:
                detail, _ = client.json(f"/v1/applications/{application_id}")
                if detail.get("id") != application_id:
                    raise APIError("PlanNexus returned a different application ID")
                classification = classify(detail, since)
            except (APIError, OSError, ValueError, KeyError) as error:
                manifest = {"ready_for_review": False, "documents": [], "error": str(error)}
                record_attempt(LEDGER, ledger, application_id, summary.get("reference"), manifest, now.date())
                issues.append(f"{summary.get('reference', application_id)}: {error}")
                continue
            if classification.startswith("unknown_"):
                manifest = {"ready_for_review": False, "documents": [], "error": classification}
                record_attempt(LEDGER, ledger, application_id, detail.get("reference"), manifest, now.date())
                issues.append(f"{detail.get('reference', application_id)}: {classification}")
            elif classification == "in_scope":
                path, manifest = process(client, detail, CACHE)
                record_attempt(LEDGER, ledger, application_id, detail.get("reference"), manifest, now.date())
                missing = sum(d["status"] != "downloaded" for d in manifest["documents"])
                print(f"{detail['reference']}: {path.relative_to(ROOT)}")
                if manifest.get("error"):
                    issues.append(f"{detail['reference']}: {manifest['error']}")
                elif missing:
                    issues.append(f"{detail['reference']}: {missing} documents need manual attention")
                else:
                    print("  PDFs downloaded; all sources and drawings still require review.")
        if issues:
            print("\nIncomplete evidence or classification:", file=sys.stderr)
            for issue in issues:
                print(f"  {issue}", file=sys.stderr)
            return 1
        if not args.since:
            write_checkpoint(state_path, server_time, SCOPE)
        return 0
    except (APIError, OSError, ValueError, KeyError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
