import json
import tempfile
import unittest
from pathlib import Path

from datapi.infer import infer_from_file
from datapi.subscriptions import (
    SubscriptionStore,
    schema_from_dict,
    schema_to_dict,
)


class TestSchemaSerde(unittest.TestCase):
    def test_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            csv_path = Path(td) / "widgets.csv"
            csv_path.write_text("id,name,price\n1,Widget,9.99\n")
            schema = infer_from_file(csv_path, resource_name="widget")
            restored = schema_from_dict(schema_to_dict(schema))
        self.assertEqual(restored.resource_name, schema.resource_name)
        self.assertEqual(restored.primary_key, schema.primary_key)
        self.assertEqual(
            {f.name: f.python_type for f in restored.fields},
            {f.name: f.python_type for f in schema.fields},
        )
        self.assertEqual(
            {f.name: f.nullable for f in restored.fields},
            {f.name: f.nullable for f in schema.fields},
        )
        self.assertEqual(
            [f.enum_values for f in restored.fields],
            [f.enum_values for f in schema.fields],
        )


class TestSubscriptionStore(unittest.TestCase):
    def _sub(self, **kw):
        base = {
            "id": "s1",
            "repo": "acme/widgets",
            "baseline": "/tmp/base.json",
            "data": "/tmp/new.csv",
        }
        base.update(kw)
        return base

    def test_load_and_for_repo(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "subs.json"
            path.write_text(
                json.dumps({"subscriptions": [self._sub(), self._sub(id="s2", repo="acme/other")]})
            )
            store = SubscriptionStore.load(path)
            self.assertEqual(len(store.for_repo("acme/widgets")), 1)
            self.assertEqual(len(store.for_repo("acme/other")), 1)
            self.assertEqual(store.for_repo("nope/repo"), [])

    def test_mark_processed_persists(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "subs.json"
            path.write_text(json.dumps({"subscriptions": [self._sub()]}))
            store = SubscriptionStore.load(path)
            sub = store.for_repo("acme/widgets")[0]
            self.assertFalse(store.is_processed(sub, "abc123"))
            store.mark_processed("s1", "abc123")
            self.assertTrue(store.is_processed(sub, "abc123"))
            reloaded = SubscriptionStore.load(path)
            self.assertTrue(reloaded.is_processed(reloaded.for_repo("acme/widgets")[0], "abc123"))

    def test_validation_rejects_bad_entries(self):
        for bad in (
            {"id": "x"},
            self._sub(repo="no-slash"),
        ):
            with self.assertRaises(ValueError):
                SubscriptionStore(subscriptions=[bad])

    def test_empty_path_store_is_memory_only(self):
        store = SubscriptionStore(subscriptions=[self._sub()])
        store.mark_processed("s1", "sha")
        self.assertEqual(len(store.for_repo("acme/widgets")), 1)

    def test_upsert_remove_all_get(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "subs.json"
            path.write_text(json.dumps({"subscriptions": [self._sub()]}))
            store = SubscriptionStore.load(path)
            store.mark_processed("s1", "sha1")
            # Update keeps last_sha (dedup state survives edits).
            store.upsert(self._sub(repo="acme/widgets-v2"))
            sub = store.get("s1")
            self.assertEqual(sub["repo"], "acme/widgets-v2")
            self.assertEqual(sub["last_sha"], "sha1")
            self.assertEqual(len(store.all()), 1)
            store.upsert(self._sub(id="s2", repo="acme/other"))
            self.assertEqual(len(store.all()), 2)
            self.assertTrue(store.remove("s2"))
            self.assertFalse(store.remove("s2"))
            self.assertEqual(len(store.all()), 1)
            reloaded = SubscriptionStore.load(path)
            self.assertEqual([s["id"] for s in reloaded.all()], ["s1"])


if __name__ == "__main__":
    unittest.main()
