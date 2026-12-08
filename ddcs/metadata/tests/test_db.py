from unittest.mock import patch

from django.test import SimpleTestCase

from ddcs.metadata.db import set_local_work_mem


class SetLocalWorkMemTests(SimpleTestCase):
    @staticmethod
    def _statements(vendor: str, work_mem: str) -> list[tuple]:
        """What ``set_local_work_mem`` sends to a database of that vendor."""
        with patch("ddcs.metadata.db.connection") as database:
            database.vendor = vendor
            set_local_work_mem(work_mem)
        execute = database.cursor.return_value.__enter__.return_value.execute
        return [call.args for call in execute.call_args_list]

    def test_set_for_the_transaction_on_postgresql(self):
        self.assertEqual(
            self._statements("postgresql", "32MB"),
            [("SELECT set_config('work_mem', %s, true)", ["32MB"])],
        )

    def test_empty_value_keeps_the_database_setting(self):
        self.assertEqual(self._statements("postgresql", ""), [])

    def test_not_set_on_other_databases(self):
        self.assertEqual(self._statements("sqlite", "32MB"), [])
