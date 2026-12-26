import importlib.util
import contextlib
from datetime import date, datetime, timezone
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError


SPEC = importlib.util.spec_from_file_location(
    "fetch_applications", Path(__file__).resolve().parents[1] / "scripts" / "fetch_applications.py"
)
fetch = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(fetch)
SINCE = datetime(2026, 12, 18, tzinfo=timezone.utc)
APP_ID = "de170c8d-7aed-4e6f-8d37-f3efae97d5c8"
DOC1 = "050688ea-b3fa-4547-ae4e-7c4fc90a3a4d"
DOC2 = "8bf5382b-f434-459a-9d10-c209ef7ff16c"


class FakeClient:
    def __init__(self, cached, live, content=b"%PDF-example"):
        self.cached = cached
        self.live = live
        self.content = content
        self.downloads = []

    def json(self, path, params=None):
        return (self.live if path.endswith("/live") else self.cached), {}

    def get(self, path, params=None):
        self.downloads.append(path)
        return self.content, {}


def document(doc_id, key):
    return {
        "id": doc_id, "download_key": key, "title": "Plan",
        "document_type": "Plans", "url": "https://planningsearch.harrow.gov.uk/",
    }


class ClassificationTests(unittest.TestCase):
    def setUp(self):
        self.application = {
            "authority_name": "Harrow", "postcode": "HA7 4JS", "ward": "Stanmore",
            "first_published_at": "2026-12-22T00:00:00Z",
        }

    def test_any_harrow_ward_in_ha7_is_in_scope(self):
        self.assertEqual(fetch.classify(self.application, SINCE), "in_scope")
        self.application["ward"] = "Belmont"
        self.assertEqual(fetch.classify(self.application, SINCE), "in_scope")
        self.application["ward"] = None
        self.assertEqual(fetch.classify(self.application, SINCE), "in_scope")

    def test_missing_data_is_not_silently_excluded(self):
        for field in ("postcode", "first_published_at", "authority_name"):
            app = dict(self.application, **{field: None})
            self.assertTrue(fetch.classify(app, SINCE).startswith("unknown_"))

    def test_other_postcode_district_and_old_publication_are_excluded(self):
        self.application["postcode"] = "HA70 1AA"
        self.assertEqual(fetch.classify(self.application, SINCE), "outside")
        self.application["postcode"] = "HA7 4JS"
        self.application["first_published_at"] = "2026-12-17T23:59:59Z"
        self.assertEqual(fetch.classify(self.application, SINCE), "old")

    def test_ha7_outside_harrow_is_excluded(self):
        self.application["authority_name"] = "Barnet"
        self.assertEqual(fetch.classify(self.application, SINCE), "outside")


class DocumentTests(unittest.TestCase):
    def test_manifest_paths_are_relative_to_the_application(self):
        client = FakeClient([document(DOC1, "unique")], [{"key": "unique"}])
        with tempfile.TemporaryDirectory() as directory, patch.object(
            fetch, "extract_pdf", return_value=("downloaded", None)
        ):
            _, manifest = fetch.process(client, {"id": APP_ID}, Path(directory))
            doc = manifest["documents"][0]
            self.assertEqual(doc["pdf"], f"documents/{DOC1}.pdf")
            self.assertEqual(doc["text"], f"documents/{DOC1}.txt")
            self.assertTrue((Path(directory) / "applications" / APP_ID / doc["pdf"]).is_file())

    def test_client_preserves_http_error_status(self):
        client = fetch.Client("test-key")
        with patch.object(client.opener, "open", side_effect=HTTPError(
                "https://api.plannexus.io/document", 502, "Bad gateway", {}, None)):
            with self.assertRaises(fetch.HTTPAPIError) as caught:
                client.get("/document")
        self.assertEqual(caught.exception.status, 502)

    def test_temporary_download_failure_is_retried_after_a_minute(self):
        client = FakeClient([document(DOC1, "unique")], [{"key": "unique"}])
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(client, "get", side_effect=[
                    fetch.HTTPAPIError(502, "/document"), (b"%PDF-example", {}),
                ]) as get, \
                patch.object(fetch.time, "sleep") as sleep, \
                patch.object(fetch, "extract_pdf", return_value=("downloaded", None)), \
                contextlib.redirect_stderr(io.StringIO()):
            docs = fetch.prepare_documents(client, APP_ID, Path(directory))
        self.assertEqual(docs[0]["status"], "downloaded")
        self.assertEqual(get.call_count, 2)
        sleep.assert_called_once_with(60)

    def test_persistent_502_is_recorded_and_other_documents_are_processed(self):
        client = FakeClient(
            [document(DOC1, "first"), document(DOC2, "second")],
            [{"key": "first"}, {"key": "second"}],
        )
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(client, "get", side_effect=[
                    fetch.HTTPAPIError(502, "/first"), fetch.HTTPAPIError(502, "/first"),
                    (b"%PDF-example", {}),
                ]) as get, \
                patch.object(fetch.time, "sleep") as sleep, \
                patch.object(fetch, "extract_pdf", return_value=("downloaded", None)), \
                contextlib.redirect_stderr(io.StringIO()):
            docs = fetch.prepare_documents(client, APP_ID, Path(directory))
        self.assertEqual([d["status"] for d in docs], ["download_failed", "downloaded"])
        self.assertEqual(docs[0]["http_status"], 502)
        self.assertEqual(fetch.ledger_blockers({"documents": docs}), {"document_fetch_temporary": 1})
        self.assertEqual(get.call_count, 3)
        sleep.assert_called_once_with(60)

    def test_404_is_not_retried_and_is_recorded_separately(self):
        client = FakeClient([document(DOC1, "unique")], [{"key": "unique"}])
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(client, "get", side_effect=fetch.HTTPAPIError(404, "/document")) as get, \
                patch.object(fetch.time, "sleep") as sleep:
            docs = fetch.prepare_documents(client, APP_ID, Path(directory))
        self.assertEqual(docs[0]["status"], "download_failed")
        self.assertEqual(docs[0]["http_status"], 404)
        self.assertEqual(fetch.ledger_blockers({"documents": docs}), {"document_not_listed": 1})
        get.assert_called_once()
        sleep.assert_not_called()

    def test_extract_renders_text_and_image_only_pages(self):
        class Page:
            def __init__(self, text):
                self.text = text

            def extract_text(self):
                return self.text

        class Reader:
            is_encrypted = False
            pages = [Page("Text with a diagram"), Page("")]

        def render(command, **kwargs):
            prefix = Path(command[3])
            for number in command[4:]:
                prefix.with_name(f"{prefix.name}-page-{int(number):03}.png").write_bytes(b"image")
            return type("Result", (), {"returncode": 0, "stderr": ""})()

        with tempfile.TemporaryDirectory() as directory:
            pdf = Path(directory) / "report.pdf"
            text = pdf.with_suffix(".txt")
            with patch.object(fetch, "PdfReader", return_value=Reader()), \
                    patch.object(fetch.shutil, "which", return_value="/usr/bin/swift"), \
                    patch.object(fetch.sys, "platform", "darwin"), \
                    patch.object(fetch.subprocess, "run", side_effect=render) as run:
                status, _ = fetch.extract_pdf(pdf, text)
            self.assertEqual(status, "downloaded")
            self.assertEqual(run.call_args.args[0][-2:], ["1", "2"])
            self.assertIn("Text with a diagram", text.read_text())

    def test_duplicate_keys_require_each_original_document(self):
        cached = [document(DOC1, "same"), document(DOC2, "same")]
        client = FakeClient(cached, [{"key": "same"}, {"key": "same"}])
        with tempfile.TemporaryDirectory() as directory:
            docs = fetch.prepare_documents(client, APP_ID, Path(directory))
        self.assertEqual([d["status"] for d in docs], ["manual_required", "manual_required"])
        self.assertEqual(client.downloads, [])

    def test_unique_download_is_cached_and_can_be_reprocessed(self):
        client = FakeClient([document(DOC1, "unique")], [{"key": "unique"}])
        with tempfile.TemporaryDirectory() as directory, patch.object(
            fetch, "extract_pdf", return_value=("downloaded", None)
        ):
            first = fetch.prepare_documents(client, APP_ID, Path(directory))
            second = fetch.prepare_documents(client, APP_ID, Path(directory))
        self.assertEqual(first[0]["status"], "downloaded")
        self.assertEqual(second[0]["status"], "downloaded")
        self.assertEqual(len(client.downloads), 1)

    def test_manually_supplied_duplicate_documents_are_used(self):
        cached = [document(DOC1, "same"), document(DOC2, "same")]
        client = FakeClient(cached, [{"key": "same"}, {"key": "same"}])
        with tempfile.TemporaryDirectory() as directory, patch.object(
            fetch, "extract_pdf", return_value=("downloaded", None)
        ):
            for doc_id in (DOC1, DOC2):
                (Path(directory) / f"{doc_id}.pdf").write_bytes(b"%PDF-example")
            docs = fetch.prepare_documents(client, APP_ID, Path(directory))
        self.assertEqual([d["status"] for d in docs], ["downloaded", "downloaded"])
        self.assertEqual(client.downloads, [])

    def test_listing_mismatch_blocks_assessment(self):
        client = FakeClient([document(DOC1, "old")], [{"key": "new"}])
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(fetch.APIError):
                fetch.prepare_documents(client, APP_ID, Path(directory))
        self.assertEqual(client.downloads, [])

    def test_non_pdf_is_preserved_and_not_repeatedly_downloaded(self):
        client = FakeClient([document(DOC1, "unique")], [{"key": "unique"}], b"spreadsheet")
        with tempfile.TemporaryDirectory() as directory:
            first = fetch.prepare_documents(client, APP_ID, Path(directory))
            second = fetch.prepare_documents(client, APP_ID, Path(directory))
            self.assertEqual(Path(first[0]["other_file"]).read_bytes(), b"spreadsheet")
        self.assertEqual(second[0]["status"], "manual_required")
        self.assertEqual(len(client.downloads), 1)


class PaginationTests(unittest.TestCase):
    def test_search_pages_and_uses_server_date(self):
        class Pages:
            def json(self, path, params):
                page = params["page"]
                return {
                    "data": [{"id": str(page)}],
                    "meta": {"total_pages": 2, "preview": False, "notice": None},
                }, {"Date": "Fri, 25 Dec 2026 03:00:00 GMT"}

        rows, checkpoint = fetch.search(Pages(), SINCE)
        self.assertEqual([row["id"] for row in rows], ["1", "2"])
        self.assertEqual(checkpoint, datetime(2026, 12, 25, 3, tzinfo=timezone.utc))

    def test_delayed_data_is_rejected(self):
        class Delayed:
            def json(self, path, params):
                return {"data": [], "meta": {"total_pages": 1, "notice": "7-day delay"}}, {
                    "Date": "Fri, 25 Dec 2026 03:00:00 GMT"
                }

        with self.assertRaises(fetch.APIError):
            fetch.search(Delayed(), SINCE)


class EvidenceStorageTests(unittest.TestCase):
    def test_configured_storage_and_environment_override(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            local = root / "local"
            local.mkdir()
            shared = root / "shared"
            shared.mkdir()
            override = root / "override"
            override.mkdir()
            (local / "storage.json").write_text(json.dumps({"evidence_directory": str(shared)}))
            with patch.dict(fetch.os.environ, {}, clear=True):
                self.assertEqual(fetch.evidence_directory(local), shared.resolve())
            with patch.dict(fetch.os.environ, {"PLANNEXUS_DATA_DIR": str(override)}):
                self.assertEqual(fetch.evidence_directory(local), override.resolve())

    def test_missing_configured_storage_fails_instead_of_falling_back(self):
        with tempfile.TemporaryDirectory() as directory:
            local = Path(directory)
            (local / "storage.json").write_text(json.dumps({
                "evidence_directory": str(local / "missing"),
            }))
            with patch.dict(fetch.os.environ, {}, clear=True), self.assertRaisesRegex(
                ValueError, "existing absolute directory"
            ):
                fetch.evidence_directory(local)

    def test_new_search_uses_shared_storage_and_keeps_checkpoint_local(self):
        app = {
            "id": APP_ID, "reference": "PL/3328/26", "authority_name": "Harrow",
            "postcode": "HA7 4JS", "first_published_at": "2099-12-22T00:00:00Z",
        }

        class Client:
            def __init__(self, key):
                pass

            def json(self, path, params=None):
                return app, {}

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            local = root / "local"
            local.mkdir()
            shared = root / "shared"
            shared.mkdir()
            (local / "storage.json").write_text(json.dumps({"evidence_directory": str(shared)}))
            key = root / "key"
            key.write_text("test-key")
            manifest = {"documents": [{"status": "downloaded"}], "ready_for_review": True}
            with patch.object(fetch, "CACHE", local), patch.object(fetch, "LEDGER", root / "ledger.json"), \
                    patch.object(fetch, "Client", Client), \
                    patch.object(fetch, "search", return_value=(
                        [app], datetime(2099, 12, 25, tzinfo=timezone.utc))), \
                    patch.object(fetch, "process", return_value=(shared / "manifest.json", manifest)) as process, \
                    patch.dict(fetch.os.environ, {"PLANNEXUS_API_KEY_FILE": str(key)}, clear=True), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(fetch.main([]), 0)
            self.assertEqual(process.call_args.args[2], shared.resolve())
            self.assertTrue((local / "state.json").exists())
            self.assertFalse((shared / "state.json").exists())


class CheckpointTests(unittest.TestCase):
    def test_completed_run_advances_checkpoint(self):
        server_time = datetime(2099, 12, 25, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cache = root / ".planning-data"
            key = root / "key"
            key.write_text("test-key")
            with patch.object(fetch, "CACHE", cache), patch.object(fetch, "Client"), \
                    patch.object(fetch, "LEDGER", root / "_data" / "retry-ledger.json"), \
                    patch.object(fetch, "search", return_value=([], server_time)), \
                    patch.dict(fetch.os.environ, {"PLANNEXUS_API_KEY_FILE": str(key)}):
                self.assertEqual(fetch.main([]), 0)
            state = json.loads((cache / "state.json").read_text())
            self.assertEqual(state["checkpoint"], "2099-12-25T00:00:00Z")
            self.assertEqual(state["scope"], fetch.SCOPE)

    def test_scope_change_backfills_seven_days_only_until_success(self):
        fixed_now = datetime(2099, 12, 25, tzinfo=timezone.utc)

        class FixedDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return fixed_now

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cache = root / ".planning-data"
            cache.mkdir()
            (cache / "state.json").write_text(json.dumps({"checkpoint": "2099-12-24T00:00:00Z"}))
            key = root / "key"
            key.write_text("test-key")
            with patch.object(fetch, "CACHE", cache), patch.object(fetch, "Client"), \
                    patch.object(fetch, "LEDGER", root / "_data" / "retry-ledger.json"), \
                    patch.object(fetch, "datetime", FixedDatetime), \
                    patch.object(fetch, "search", return_value=([], fixed_now)) as search, \
                    patch.dict(fetch.os.environ, {"PLANNEXUS_API_KEY_FILE": str(key)}):
                self.assertEqual(fetch.main([]), 0)
                self.assertEqual(search.call_args.args[1], datetime(2099, 12, 18, tzinfo=timezone.utc))
                self.assertEqual(fetch.main([]), 0)
                self.assertEqual(search.call_args.args[1], datetime(2099, 12, 24, tzinfo=timezone.utc))

    def test_incomplete_evidence_does_not_advance_checkpoint(self):
        app = {
            "id": APP_ID, "reference": "PL/3328/26", "authority_name": "Harrow",
            "postcode": "HA7 4JS", "ward": "Stanmore",
            "first_published_at": "2099-12-22T00:00:00Z",
        }

        class Client:
            def __init__(self, key):
                pass

            def json(self, path, params=None):
                return app, {}

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cache = root / ".planning-data"
            key = root / "key"
            key.write_text("test-key")
            manifest = {"documents": [{"status": "manual_required"}], "ready_for_review": False}
            patches = (
                patch.object(fetch, "ROOT", root),
                patch.object(fetch, "CACHE", cache),
                patch.object(fetch, "LEDGER", root / "_data" / "retry-ledger.json"),
                patch.object(fetch, "Client", Client),
                patch.object(fetch, "search", return_value=([app], datetime(2099, 12, 25, tzinfo=timezone.utc))),
                patch.object(fetch, "process", return_value=(cache / "manifest.json", manifest)),
                patch.dict(fetch.os.environ, {"PLANNEXUS_API_KEY_FILE": str(key)}),
            )
            with contextlib.ExitStack() as stack:
                for mock in patches:
                    stack.enter_context(mock)
                stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
                stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
                self.assertEqual(fetch.main([]), 1)
                checkpoint = json.loads((cache / "state.json").read_text())["checkpoint"]
                entry = fetch.load_ledger(root / "_data" / "retry-ledger.json")["applications"][APP_ID]
                self.assertEqual(entry["status"], "blocked")
                self.assertEqual(fetch.main([]), 1)
                self.assertEqual(json.loads((cache / "state.json").read_text())["checkpoint"], checkpoint)
                self.assertNotEqual(checkpoint, "2099-12-25T00:00:00Z")

    def test_detail_retrieval_failure_is_tracked_for_retry(self):
        class Client:
            def __init__(self, key):
                pass

            def json(self, path, params=None):
                raise fetch.APIError("temporary application lookup failure")

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            key = root / "key"
            key.write_text("test-key")
            with patch.object(fetch, "CACHE", root / "cache"), \
                    patch.object(fetch, "LEDGER", root / "retry-ledger.json"), \
                    patch.object(fetch, "Client", Client), \
                    patch.object(fetch, "search", return_value=(
                        [{"id": APP_ID, "reference": "PL/3328/26"}],
                        datetime(2026, 12, 25, tzinfo=timezone.utc))), \
                    patch.dict(fetch.os.environ, {"PLANNEXUS_API_KEY_FILE": str(key)}), \
                    contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(fetch.main([]), 1)
            entry = fetch.load_ledger(root / "retry-ledger.json")["applications"][APP_ID]
        self.assertEqual(entry["status"], "blocked")
        self.assertEqual(entry["blockers"], {"retrieval_or_scope_error": 1})


class RetryLedgerTests(unittest.TestCase):
    def test_explicit_references_retry_early_and_validate_all_before_starting(self):
        other_id = "2d8399d8-80b4-4ef6-9c41-7ab2ebbd857a"
        ledger = {"version": 1, "applications": {
            APP_ID: {"reference": "PL/3328/26"},
            other_id: {"reference": "PL/3346/26"},
        }}
        with patch.object(fetch, "retry_applications", return_value=[]) as retry:
            self.assertEqual(fetch.retry_references(
                object(), ledger, date(2026, 12, 26),
                ["pl/3328/26", "PL/3346/26", "PL/3328/26"],
            ), [])
            self.assertEqual(retry.call_args.args[3], [APP_ID, other_id])
            retry.reset_mock()
            with self.assertRaisesRegex(ValueError, "PL/unknown"):
                fetch.retry_references(object(), ledger, date(2026, 12, 26),
                                       ["PL/3328/26", "PL/unknown"])
            retry.assert_not_called()

    def test_calendar_month_and_blocker_recording(self):
        manifest = {
            "ready_for_review": False,
            "documents": [
                {"status": "manual_required", "reason": "PlanNexus uses this download key for multiple documents"},
                {"status": "manual_required", "reason": "Downloaded document is not a PDF"},
            ],
        }
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "retry-ledger.json"
            ledger = fetch.load_ledger(path)
            fetch.record_attempt(path, ledger, APP_ID, "PL/3328/26", manifest, date(2027, 1, 31))
            entry = fetch.load_ledger(path)["applications"][APP_ID]
        self.assertEqual(entry["next_retry"], "2027-02-28")
        self.assertEqual(entry["blockers"], {"ambiguous_document_key": 1, "non_pdf": 1})
        self.assertNotIn("pdf", entry)

    def test_retry_uses_application_id_without_new_publication_search(self):
        class Client:
            def __init__(self):
                self.paths = []

            def json(self, path, params=None):
                self.paths.append(path)
                return {
                    "id": APP_ID, "reference": "PL/3328/26", "authority_name": "Harrow",
                    "postcode": "HA7 4JS", "ward": "Stanmore",
                    "first_published_at": "2026-12-22T00:00:00Z",
                }, {}

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            ledger_path = root / "retry-ledger.json"
            ledger = {"version": 1, "applications": {
                APP_ID: {"reference": "PL/3328/26", "status": "blocked",
                         "last_attempt": "2026-12-25", "next_retry": "2027-01-25",
                         "blockers": {"non_pdf": 1}},
            }}
            client = Client()
            manifest = {"ready_for_review": True, "documents": [{"status": "downloaded"}]}
            with patch.object(fetch, "LEDGER", ledger_path), \
                    patch.object(fetch, "CACHE", root / "cache"), \
                    patch.object(fetch, "process", return_value=(root / "manifest.json", manifest)):
                self.assertEqual(fetch.retry_due(client, ledger, date(2027, 1, 24)), [])
                self.assertEqual(client.paths, [])
                self.assertEqual(fetch.retry_due(client, ledger, date(2027, 1, 25)), [])
            entry = fetch.load_ledger(ledger_path)["applications"][APP_ID]
        self.assertEqual(client.paths, [f"/v1/applications/{APP_ID}"])
        self.assertEqual(entry["status"], "ready_for_review")
        self.assertNotIn("next_retry", entry)

    def test_explicit_retry_uses_shared_evidence_directory(self):
        application = {
            "id": APP_ID, "reference": "PL/3328/26", "authority_name": "Harrow",
            "postcode": "HA7 4JS", "first_published_at": "2026-12-22T00:00:00Z",
        }

        class Client:
            def json(self, path, params=None):
                return application, {}

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            shared = root / "shared"
            shared.mkdir()
            ledger = {"version": 1, "applications": {
                APP_ID: {"reference": "PL/3328/26", "status": "blocked",
                         "last_attempt": "2026-12-25", "next_retry": "2027-01-25",
                         "blockers": {"non_pdf": 1}},
            }}
            manifest = {"ready_for_review": True, "documents": [{"status": "downloaded"}]}
            with patch.object(fetch, "LEDGER", root / "ledger.json"), \
                    patch.object(fetch, "process", return_value=(shared / "manifest.json", manifest)) as process, \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(fetch.retry_references(
                    Client(), ledger, date(2026, 12, 26), ["PL/3328/26"], shared
                ), [])
            self.assertEqual(process.call_args.args[2], shared)

    def test_early_failure_does_not_postpone_monthly_retry(self):
        manifest = {"ready_for_review": False, "documents": [
            {"status": "manual_required", "reason": "Downloaded document is not a PDF"},
        ]}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "retry-ledger.json"
            ledger = fetch.load_ledger(path)
            fetch.record_attempt(path, ledger, APP_ID, "PL/3328/26", manifest, date(2026, 12, 25))
            fetch.record_attempt(path, ledger, APP_ID, "PL/3328/26", manifest, date(2027, 1, 10))
            entry = fetch.load_ledger(path)["applications"][APP_ID]
        self.assertEqual(entry["last_attempt"], "2027-01-10")
        self.assertEqual(entry["next_retry"], "2027-01-25")

    def test_failed_retry_preserves_prior_blockers_and_does_not_store_error(self):
        class Client:
            def json(self, path, params=None):
                raise fetch.APIError("temporary error with local detail")

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "retry-ledger.json"
            ledger = {"version": 1, "applications": {
                APP_ID: {"reference": "PL/3328/26", "status": "blocked",
                         "last_attempt": "2026-12-25", "next_retry": "2027-01-25",
                         "blockers": {"non_pdf": 1}},
            }}
            with patch.object(fetch, "LEDGER", path), contextlib.redirect_stderr(io.StringIO()):
                issues = fetch.retry_due(Client(), ledger, date(2027, 1, 25))
            entry = fetch.load_ledger(path)["applications"][APP_ID]
        self.assertIn("temporary error", issues[0])
        self.assertEqual(entry["blockers"], {"non_pdf": 1, "retrieval_or_scope_error": 1})
        self.assertNotIn("temporary error", json.dumps(entry))

    def test_retry_does_not_assess_changed_or_uncertain_scope(self):
        class Client:
            def json(self, path, params=None):
                return {
                    "id": APP_ID, "reference": "PL/3328/26", "authority_name": None,
                    "postcode": "HA7 4JS",
                    "first_published_at": "2026-12-22T00:00:00Z",
                }, {}

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "retry-ledger.json"
            ledger = {"version": 1, "applications": {
                APP_ID: {"reference": "PL/3328/26", "status": "blocked",
                         "last_attempt": "2026-12-25", "next_retry": "2027-01-25",
                         "blockers": {"non_pdf": 1}},
            }}
            with patch.object(fetch, "LEDGER", path), patch.object(fetch, "process") as process:
                issues = fetch.retry_due(Client(), ledger, date(2027, 1, 25))
            process.assert_not_called()
            entry = fetch.load_ledger(path)["applications"][APP_ID]
        self.assertIn("unknown_authority", issues[0])
        self.assertEqual(entry["status"], "blocked")

    def test_malformed_blockers_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "retry-ledger.json"
            path.write_text(json.dumps({"version": 1, "applications": {
                APP_ID: {"reference": "PL/3328/26", "status": "blocked",
                         "last_attempt": "2026-12-25", "next_retry": "2027-01-25",
                         "blockers": []},
            }}))
            with self.assertRaisesRegex(ValueError, "blockers"):
                fetch.load_ledger(path)


if __name__ == "__main__":
    unittest.main()
