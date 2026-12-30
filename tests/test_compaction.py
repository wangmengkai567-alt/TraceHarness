import copy
import json
import unittest

from harness.compaction import empty_summary, parse_summary, summary_items, validate_summary
from harness.contracts import ModelError, ModelReply
from tests.compaction_support import batches
from harness.sessions import validate_group


def summary_reply(covered=1, text="Only report.py may change.", sources=None):
    return ModelReply(content=json.dumps({"covered_group_seq": covered,
        "items": [{"kind": "constraint", "text": text, "sources": sources or [1]}]}))


class SummaryContractTests(unittest.TestCase):
    def test_fixture_has_complete_tool_protocol_groups(self):
        for batch in batches():
            for group in batch:
                validate_group(group["messages"])

    def test_exact_coverage_and_source_links(self):
        first = parse_summary(summary_reply(), empty_summary(), 1, 2000)
        second = parse_summary(summary_reply(2, sources=[1, 2]), first, 2, 2000)
        self.assertEqual((second["version"], second["covered_group_seq"]), (2, 2))
        self.assertEqual(summary_items(second["text"], 2, 2000)[0]["sources"], [1, 2])
        validate_summary(empty_summary(), 0, 2000)

    def test_rejects_partial_wrong_coverage_unbounded_or_fake_sources(self):
        cases = [ModelReply(content="not json"), summary_reply(2), summary_reply(sources=[2]),
                 summary_reply(sources=[True]), summary_reply(sources=[1, 1]),
                 summary_reply(text="x" * 2001), ModelReply(content="{}"),
                 ModelReply(content='{"covered_group_seq":true,"items":[]}'),
                 ModelReply(content='{"covered_group_seq":1,"items":[{"kind":"rule","text":"x","sources":[1]}]}')]
        for reply in cases:
            with self.subTest(reply=reply), self.assertRaisesRegex(ModelError, "summary_invalid_response"):
                parse_summary(reply, empty_summary(), 1, 2000)

    def test_invalid_candidate_never_mutates_previous(self):
        previous = parse_summary(summary_reply(), empty_summary(), 1, 2000)
        before = copy.deepcopy(previous)
        with self.assertRaises(ModelError):
            parse_summary(ModelReply(content="broken"), previous, 2, 2000)
        self.assertEqual(previous, before)


if __name__ == "__main__":
    unittest.main()
