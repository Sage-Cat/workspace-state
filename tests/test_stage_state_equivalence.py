"""The state a restore returns and the state the status document derives must agree."""
import itertools
import unittest
from unittest.mock import patch

from workspace_state import cli, stage_state
from workspace_state.provider_results import (ADVISORY_PREFIX, RECIPE_AGE_ITEM, EvidenceState as S,
                                              PhaseEvidence as E, ProviderCount, ProviderItemResult,
                                              ProviderRestoreError)


def item(name, identity=S.VERIFIED, content=S.VERIFIED, placement=S.VERIFIED, attention=()):
    return ProviderItemResult('chrome', name, E(identity), E(content), E(placement), attention)


KINDS = {
    'ok': lambda n: item(n),
    'skipped': lambda n: item(n, S.SKIPPED, S.SKIPPED, S.SKIPPED),
    'failed': lambda n: item(n, placement=S.FAILED),
    'unknown': lambda n: item(n, content=S.UNKNOWN),
    'blocking': lambda n: item(n, attention=('needs a look',)),
    'advisory': lambda n: item(n, attention=(ADVISORY_PREFIX + 'old',)),
    'recipe': lambda n: item(RECIPE_AGE_ITEM, S.SKIPPED, S.SKIPPED, S.SKIPPED, (ADVISORY_PREFIX + 'old',)),
}


def returned_state(results, error):
    """What `_publish_category_outcome` hands its caller."""
    with patch.object(cli, 'update_stage'), patch.object(cli, 'publish_provider_results'), \
            patch.object(cli, '_record_seen'), patch.object(cli, '_seen_directory', return_value=None), \
            patch.object(cli, '_checkpoint_login', return_value=None):
        if error:
            return cli._publish_category_outcome('vscode', {}, error=ProviderRestoreError('boom', results))
        return cli._publish_category_outcome('vscode', {}, count=ProviderCount(0, results))


def document_state(results, failed_by_error):
    values = [result.to_dict() for result in results]
    return stage_state.stage_state(values, 'boom' if failed_by_error else None).real


class StageStateEquivalenceTests(unittest.TestCase):
    def combinations(self):
        for size in (1, 2):
            for names in itertools.product(KINDS, repeat=size):
                yield names, tuple(KINDS[name](str(index)) for index, name in enumerate(names))

    def test_restore_and_document_states_agree(self):
        different = {}
        for names, results in self.combinations():
            for error in (False, True):
                returned = returned_state(results, error)
                derived = document_state(results, returned == 'failed' and error)
                if returned != derived:
                    different[(names, error)] = (returned, derived)
        self.assertEqual(different, {})
