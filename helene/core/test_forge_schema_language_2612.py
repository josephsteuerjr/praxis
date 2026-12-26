"""Keep discovery and proposal checks visible when projecting the two stock tools."""
import copy
import unittest

import frame_language
import tool_language
from test_general_tool_language_1511 import stock


class ForgeSchemaLanguage(unittest.TestCase):
    def test_checked_actions_and_preview_reach_the_model_in_every_frame(self):
        tools = stock()
        edit, review = tools['edit'], tools['coding_review']
        for tool in (edit, review):
            digest = tool_language.fingerprint(tool)
            self.assertEqual(tool_language.sources()[tool['name']], {'raw': digest, 'english': digest})
        # Even if the prose matches, a callable without list is not this stock schema.
        other = copy.deepcopy(review)
        other['input_schema']['properties']['action']['enum'].remove('list')
        for language in frame_language.LANGUAGES:
            with self.subTest(language=language), frame_language.use(language):
                projected, critic, untouched = tool_language.apply([edit, review, other])
                proposal = projected['input_schema']['properties']['proposal_id']['description']
                for token in ('task_id', 'preview', 'diff'):
                    self.assertIn(token, proposal)
                for token in ('list', 'status', 'review_id'):
                    self.assertIn(token, critic['description'])
                self.assertIs(untouched, other)
                self.assertFalse(tool_language.known(other))
