#!/usr/bin/env python3
# SPDX-License-Identifier: BSD-3-Clause
"""schema/session-types.json is a valid draft 2020-12 schema AND conforms to its own meta-schema
(tests/session-types.meta.json: the structure of the x- extensions). Skipped when python3-jsonschema is absent."""
import json, os, sys, unittest
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
try:
    import jsonschema
except ImportError:
    jsonschema = None

@unittest.skipUnless(jsonschema, "python3-jsonschema not installed")
class SessionSchema(unittest.TestCase):
    def setUp(self):
        self.doc = json.load(open(os.path.join(ROOT, "schema", "session-types.json"), encoding="utf-8"))
        self.meta = json.load(open(os.path.join(ROOT, "tests", "session-types.meta.json"), encoding="utf-8"))
    def test_is_a_2020_12_schema(self):
        self.assertEqual(self.doc["$schema"], "https://json-schema.org/draft/2020-12/schema")
        jsonschema.Draft202012Validator.check_schema(self.doc)
        self.assertEqual(self.doc["$id"], "edy-rdp:schema:session-types")
    def test_meta_schema_is_a_2020_12_schema(self):
        jsonschema.Draft202012Validator.check_schema(self.meta)
    def test_conforms_to_its_meta_schema(self):
        jsonschema.Draft202012Validator(self.meta).validate(self.doc)
    def test_meta_schema_rejects_a_broken_type(self):
        bad = json.loads(json.dumps(self.doc))
        del bad["x-types"]["vnc"]["label"]
        with self.assertRaises(jsonschema.ValidationError):
            jsonschema.Draft202012Validator(self.meta).validate(bad)
        bad = json.loads(json.dumps(self.doc))
        bad["x-types"]["vnc"]["fields"]["nonsense"] = {}
        with self.assertRaises(jsonschema.ValidationError):
            jsonschema.Draft202012Validator(self.meta).validate(bad)

if __name__ == "__main__":
    unittest.main()
