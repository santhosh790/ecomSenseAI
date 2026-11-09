import tempfile
import unittest
import uuid
from datetime import date
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from api.main import app
from infrastructure.database import get_engine
from infrastructure.order_repository import get_order_snapshot, save_order


def _body(order_id, expected_revision, quantity="2 KG", **extra):
    return {
        "order_id": str(order_id),
        "expected_revision": expected_revision,
        "order_date": "2026-11-04",
        "source_file": "PO.pdf",
        "client_name": "RPL-LT-CST",
        "items": [{"Source Name": "Onion", "Tamil Name": "வெங்காயம்", "Quantity": quantity}],
        **extra,
    }


class OrderSyncApiTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database_url = f"sqlite:///{Path(self.temp_dir.name) / 'orders.db'}"
        self.patches = [
            patch("api.main._database_url", return_value=self.database_url),
            patch("api.main.save_validated_items_to_csv", return_value=(True, "csv saved")),
            patch.dict("os.environ", {"ECOMSENSE_API_TOKENS": "", "ECOMSENSE_REQUIRE_CONDITIONAL_SAVE": ""}),
        ]
        for active_patch in self.patches:
            active_patch.start()
        self.client = TestClient(app)
        self.order_id = uuid.uuid4()

    def tearDown(self):
        for active_patch in self.patches:
            active_patch.stop()
        get_engine(self.database_url).dispose()
        get_engine.cache_clear()
        self.temp_dir.cleanup()

    def _server_order(self):
        return get_order_snapshot(self.database_url, date(2026, 11, 4), "PO.pdf")

    def test_create_then_update_increments_revision(self):
        created = self.client.post("/api/v1/orders/confirm", json=_body(self.order_id, 0))
        self.assertEqual(created.status_code, 200)
        self.assertEqual(created.json()["revision"], 1)
        self.assertEqual(created.json()["order_id"], str(self.order_id))
        item_id = created.json()["order"]["items"][0]["item_id"]

        updated = self.client.post("/api/v1/orders/confirm", json=_body(self.order_id, 1, "5 KG"))
        self.assertEqual(updated.status_code, 200)
        self.assertEqual(updated.json()["revision"], 2)
        self.assertNotEqual(updated.json()["order"]["items"][0]["item_id"], item_id)

    def test_item_id_is_preserved_when_client_sends_it_back(self):
        created = self.client.post("/api/v1/orders/confirm", json=_body(self.order_id, 0)).json()
        body = _body(self.order_id, 1, "9 KG")
        body["items"][0]["item_id"] = created["order"]["items"][0]["item_id"]

        updated = self.client.post("/api/v1/orders/confirm", json=body).json()

        self.assertEqual(
            updated["order"]["items"][0]["item_id"], created["order"]["items"][0]["item_id"]
        )

    def test_stale_revision_returns_409_and_writes_nothing(self):
        self.client.post("/api/v1/orders/confirm", json=_body(self.order_id, 0))
        self.client.post("/api/v1/orders/confirm", json=_body(self.order_id, 1, "5 KG"))

        stale = self.client.post("/api/v1/orders/confirm", json=_body(self.order_id, 1, "99 KG"))

        self.assertEqual(stale.status_code, 409)
        payload = stale.json()
        self.assertEqual(payload["reason"], "revision_mismatch")
        self.assertEqual(payload["current_order"]["revision"], 2)
        self.assertEqual(payload["current_order"]["items"][0]["Quantity"], "5 KG")
        self.assertEqual(self._server_order()["revision"], 2)
        self.assertEqual(self._server_order()["items"][0]["Quantity"], "5 KG")

    def test_update_of_unknown_order_is_conflict(self):
        response = self.client.post("/api/v1/orders/confirm", json=_body(self.order_id, 3))

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["reason"], "order_not_found")
        self.assertIsNone(self._server_order())

    def test_duplicate_creation_with_new_order_id_is_conflict(self):
        self.client.post("/api/v1/orders/confirm", json=_body(self.order_id, 0))

        duplicate = self.client.post("/api/v1/orders/confirm", json=_body(uuid.uuid4(), 0))

        self.assertEqual(duplicate.status_code, 409)
        self.assertEqual(duplicate.json()["reason"], "duplicate_order")
        self.assertEqual(duplicate.json()["current_order"]["order_id"], str(self.order_id))

    def test_recreating_same_order_id_is_conflict(self):
        self.client.post("/api/v1/orders/confirm", json=_body(self.order_id, 0))

        again = self.client.post("/api/v1/orders/confirm", json=_body(self.order_id, 0))

        self.assertEqual(again.status_code, 409)
        self.assertEqual(again.json()["reason"], "revision_mismatch")
        self.assertEqual(again.json()["current_order"]["revision"], 1)

    def test_retry_with_same_key_returns_original_result_without_saving_again(self):
        key = str(uuid.uuid4())
        headers = {"Idempotency-Key": key}
        self.client.post("/api/v1/orders/confirm", json=_body(self.order_id, 0))

        first = self.client.post(
            "/api/v1/orders/confirm", json=_body(self.order_id, 1, "5 KG"), headers=headers
        )
        retry = self.client.post(
            "/api/v1/orders/confirm", json=_body(self.order_id, 1, "5 KG"), headers=headers
        )

        self.assertEqual(first.status_code, 200)
        self.assertEqual(retry.status_code, 200)
        self.assertTrue(retry.json()["idempotent_replay"])
        self.assertEqual(retry.json()["revision"], first.json()["revision"])
        self.assertEqual(self._server_order()["revision"], 2)

    def test_same_key_with_different_request_is_rejected(self):
        headers = {"Idempotency-Key": str(uuid.uuid4())}
        self.client.post("/api/v1/orders/confirm", json=_body(self.order_id, 0), headers=headers)

        reused = self.client.post(
            "/api/v1/orders/confirm", json=_body(self.order_id, 1, "7 KG"), headers=headers
        )

        self.assertEqual(reused.status_code, 422)
        self.assertEqual(self._server_order()["revision"], 1)

    def test_failed_save_rolls_back_and_does_not_consume_the_key(self):
        headers = {"Idempotency-Key": str(uuid.uuid4())}
        duplicate_ids = _body(self.order_id, 0)
        shared_id = str(uuid.uuid4())
        duplicate_ids["items"] = [
            {"item_id": shared_id, "Source Name": "Onion", "Tamil Name": "x", "Quantity": "1 KG"},
            {"item_id": shared_id, "Source Name": "Mint", "Tamil Name": "y", "Quantity": "1 KG"},
        ]

        failed = self.client.post("/api/v1/orders/confirm", json=duplicate_ids, headers=headers)
        self.assertEqual(failed.status_code, 422)
        self.assertIsNone(self._server_order())

        retried = self.client.post("/api/v1/orders/confirm", json=_body(self.order_id, 0), headers=headers)
        self.assertEqual(retried.status_code, 200)
        self.assertFalse(retried.json()["idempotent_replay"])

    def test_order_id_and_expected_revision_must_be_sent_together(self):
        body = _body(self.order_id, 0)
        del body["expected_revision"]

        self.assertEqual(self.client.post("/api/v1/orders/confirm", json=body).status_code, 422)

    def test_idempotency_key_must_be_uuid(self):
        response = self.client.post(
            "/api/v1/orders/confirm",
            json=_body(self.order_id, 0),
            headers={"Idempotency-Key": "not-a-uuid"},
        )

        self.assertEqual(response.status_code, 422)

    def test_conditional_save_can_be_made_mandatory(self):
        legacy = {key: value for key, value in _body(self.order_id, 0).items()
                  if key not in {"order_id", "expected_revision"}}
        with patch.dict("os.environ", {"ECOMSENSE_REQUIRE_CONDITIONAL_SAVE": "true"}):
            response = self.client.post("/api/v1/orders/confirm", json=legacy)

        self.assertEqual(response.status_code, 428)

    def test_unauthenticated_caller_is_rejected_when_tokens_are_configured(self):
        with patch.dict("os.environ", {"ECOMSENSE_API_TOKENS": "phone=secret-token"}):
            missing = self.client.post("/api/v1/orders/confirm", json=_body(self.order_id, 0))
            wrong = self.client.post(
                "/api/v1/orders/confirm",
                json=_body(self.order_id, 0),
                headers={"Authorization": "Bearer nope"},
            )
            valid = self.client.post(
                "/api/v1/orders/confirm",
                json=_body(self.order_id, 0),
                headers={"Authorization": "Bearer secret-token"},
            )

        self.assertEqual(missing.status_code, 401)
        self.assertEqual(wrong.status_code, 401)
        self.assertEqual(valid.status_code, 200)

    def test_idempotency_keys_are_scoped_per_caller(self):
        key = str(uuid.uuid4())
        with patch.dict("os.environ", {"ECOMSENSE_API_TOKENS": "a=token-a,b=token-b"}):
            first = self.client.post(
                "/api/v1/orders/confirm",
                json=_body(self.order_id, 0),
                headers={"Authorization": "Bearer token-a", "Idempotency-Key": key},
            )
            other_caller = self.client.post(
                "/api/v1/orders/confirm",
                json=_body(self.order_id, 0),
                headers={"Authorization": "Bearer token-b", "Idempotency-Key": key},
            )

        self.assertEqual(first.status_code, 200)
        self.assertEqual(other_caller.status_code, 409)

    def test_legacy_save_bumps_revision_and_metadata_is_exposed(self):
        self.client.post("/api/v1/orders/confirm", json=_body(self.order_id, 0))
        save_order(
            self.database_url,
            date(2026, 11, 4),
            "PO.pdf",
            [{"Source Name": "Mint", "Tamil Name": "புதினா", "Quantity": "1 KG"}],
        )

        with patch("api.main._google_sheet_secrets", return_value=None), patch(
            "api.main._order_metadata", return_value={"PO Number": "", "Total Order Value": ""}
        ), patch("api.main.load_saved_rows_for_date", return_value=None):
            detail = self.client.get(
                "/api/v1/orderitem", params={"order_date": "2026-11-04", "source_file": "PO.pdf"}
            )
            listing = self.client.get("/api/v1/orders", params={"order_date": "2026-11-04"})

        self.assertEqual(detail.status_code, 200, detail.text)
        self.assertEqual(detail.json()["order_id"], str(self.order_id))
        self.assertEqual(detail.json()["revision"], 2)
        self.assertTrue(detail.json()["items"][0]["item_id"])
        self.assertEqual(listing.json()["orders"][0]["order_id"], str(self.order_id))
        self.assertEqual(listing.json()["orders"][0]["revision"], 2)

    def test_api_exposes_no_delete_operations(self):
        methods = {method for route in app.routes for method in getattr(route, "methods", set())}

        self.assertNotIn("DELETE", methods)


if __name__ == "__main__":
    unittest.main()
