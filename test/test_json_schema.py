import json
import pathlib
import re
import unittest

from vertesia_client.openapi.models.json_schema import JSONSchema

# JSONSchema has a property named additionalProperties. Every generated model also keeps the
# properties it does not declare in a map named additional_properties, so without a name mapping the
# map replaced the field: the keyword was dropped, and a schema with any undeclared keyword (enum,
# title, minimum) could not be written.
MAPPED_FIELD = "schema_additional_properties"
GENERATED_WITH_MAPPING = MAPPED_FIELD in JSONSchema.model_fields


def written(schema: JSONSchema) -> dict:
    # Unset nullable properties are written as null; they are not what these tests are about.
    def without_nulls(value):
        if isinstance(value, dict):
            return {key: without_nulls(item) for key, item in value.items() if item is not None}
        return value

    return without_nulls(json.loads(schema.to_json()))


class JSONSchemaNameMappingTest(unittest.TestCase):
    def test_generator_config_maps_the_additional_properties_keyword(self):
        config = pathlib.Path("openapi-generator-config.yaml").read_text()
        mapping = re.compile(rf"(?m)^nameMappings:\n(?:  .*\n)*?  additionalProperties: {MAPPED_FIELD}$")
        self.assertRegex(config, mapping)


@unittest.skipUnless(GENERATED_WITH_MAPPING, "the committed client predates the additionalProperties name mapping")
class JSONSchemaTest(unittest.TestCase):
    def assert_round_trips(self, body: dict):
        self.assertEqual(written(JSONSchema.from_dict(body)), body)

    def test_undeclared_keywords_are_written_back(self):
        self.assert_round_trips({"type": "string", "enum": ["a", "b"], "title": "Choice"})
        self.assert_round_trips({"type": "object", "properties": {"count": {"type": "integer", "minimum": 0}}})

    def test_additional_properties_keyword_is_kept(self):
        for value in (False, True, {"type": "string", "minLength": 1}):
            with self.subTest(additionalProperties=value):
                self.assert_round_trips({"type": "object", "additionalProperties": value, "x-custom": 1})

    def test_additional_properties_keyword_and_undeclared_keywords_are_separate(self):
        schema = JSONSchema.from_dict({"type": "object", "additionalProperties": False, "title": "Strict"})
        self.assertIs(getattr(schema, MAPPED_FIELD).actual_instance, False)
        self.assertEqual(schema.additional_properties, {"title": "Strict"})


if __name__ == "__main__":
    unittest.main()
