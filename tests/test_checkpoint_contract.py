import json
import unittest

from workspace_state import checkpoint


class CheckpointContractTests(unittest.TestCase):
    def test_known_legacy_versions_migrate_without_editing_input(self):
        for version in (None, 1, 2, 3, 4, 5, 6):
            source = {'sessions': []}
            if version is not None:
                source['version'] = version
            migrated = checkpoint.migrate(source)
            self.assertEqual(migrated['version'], checkpoint.CURRENT_VERSION)
            self.assertEqual(source.get('version'), version)

    def test_migration_keeps_every_stored_timestamp_string(self):
        stamps = {
            'created_at': '2026-10-31T21:15:02+02:00',
            'capture_context': {'schema_version': 2, 'captured_at': '2026-10-31T19:15:01.500000+00:00',
                                'completed_at': '2026-10-31T19:15:03.250000+00:00',
                                'snapshot_created_at': '2026-10-31T21:15:02+02:00'},
            'category_provenance': {'browsers': {
                'schema_version': 1, 'captured_at': '2026-10-31T19:15:01.500000+00:00',
                'retention_evidence': {'attempted_at': '2026-10-31T21:15:02+02:00'}}},
        }
        source = {'version': 5, 'sessions': [], **json.loads(json.dumps(stamps))}
        migrated = checkpoint.migrate(source)
        self.assertEqual(migrated['version'], checkpoint.CURRENT_VERSION)
        for key, value in stamps.items():
            self.assertEqual(migrated[key], value)

    def test_a_save_of_a_newer_release_is_refused(self):
        with self.assertRaisesRegex(ValueError, 'newer than this wsctl supports'):
            checkpoint.migrate({'version': checkpoint.CURRENT_VERSION + 1, 'sessions': []})

    def test_an_unknown_version_is_refused(self):
        for version in (True, 0, -1, '2', 2.0):
            with self.subTest(version=version), self.assertRaisesRegex(ValueError, 'unsupported'):
                checkpoint.migrate({'version': version, 'sessions': []})


if __name__ == '__main__':
    unittest.main()
