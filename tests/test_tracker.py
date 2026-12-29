import csv
import io
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, call, patch

import main
import sync_version_tabs as sync


HEADER = ['Status', 'Staged', 'Commit Hash', 'Message', 'Notes', 'Problem', 'empty']
MERGED_ROW_2 = [{'range': 'A2', 'values': [['Done (Merged to dashpay)']]},
                {'range': 'B2', 'values': [['']]},
                {'range': 'G2', 'values': [['']]}]
STAGED_ROW = ['', 'K_Staged', '1234567890', 'Merge bitcoin/bitcoin#123: example', 'keep me', 'FALSE', '10/24/2025']


def example(commit_hash='1234567890'):
    return main.backport_object(main.StatusDone.NONE, main.StatusStaged.NONE, commit_hash,
                                'Merge bitcoin/bitcoin#123: example', '', False, 'v33.csv', False)


def run_update(rows, objs, error=None):
    spreadsheet = MagicMock()
    worksheet = spreadsheet.worksheet.return_value
    worksheet.get_values.return_value = rows
    worksheet.batch_update.side_effect = error
    out = io.StringIO()
    with redirect_stdout(out):
        main.update_merged_rows(spreadsheet, 'v33', objs)
    return worksheet, out.getvalue()


class TrackerTests(unittest.TestCase):
    def run_mode(self, flags, merged=True, version='v33', status='', subject=None, first_parent='', back_merged=''):
        spreadsheet = MagicMock()
        repo = MagicMock()
        subject = subject or ('Backport bitcoin#123: example' if merged else 'Other change')
        merges = {'--first-parent': first_parent, '--since=2017-01-01': back_merged}
        repo.git.log.side_effect = lambda *a: next((v for k, v in merges.items() if k in a), 'abc ' + subject)
        worksheet = spreadsheet.worksheet.return_value
        worksheet.get_values.return_value = [HEADER, [status] + STAGED_ROW[1:]]
        with tempfile.TemporaryDirectory() as directory:
            files = [(str(Path(directory) / (version + '.csv')), '260703346')]
            with open(files[0][0], 'w') as f:
                csv.writer(f).writerows([
                    ['Status', 'Staged', 'Commit Hash', 'Message', 'Notes'],
                    [status, 'Staged', '1234567890', 'Merge bitcoin/bitcoin#123: example', 'keep me'],
                ])
            with patch.object(main, 'FILES', files), \
                 patch.object(main, 'download_sheet_as_csv'), \
                 patch.object(main.ServiceAccountCredentials, 'from_json_keyfile_name'), \
                 patch.object(main.gspread, 'authorize') as authorize, \
                 patch.object(main.git, 'Repo', return_value=repo), \
                 patch.object(main.os.path, 'isdir', return_value=True), \
                 patch.object(main, 'Github') as github, \
                 patch.object(main, 'Pool') as pool, \
                 patch.object(main, 'stamp_last_updated') as stamp, \
                 patch('sys.argv', ['main.py'] + flags), redirect_stdout(io.StringIO()):
                authorize.return_value.open_by_key.return_value = spreadsheet
                pool.return_value.__enter__.return_value.map.side_effect = lambda fn, xs: list(map(fn, xs))
                main.main()
                github.assert_not_called()
                self.assertEqual(stamp.call_count, 0 if '--check-only' in flags else 1)
        repo.git.checkout.assert_not_called()
        repo.git.cherry_pick.assert_not_called()
        repo.git.reset.assert_not_called()
        repo.remotes.origin.pull.assert_not_called()
        repo.remotes.upstream.fetch.assert_called_once_with('+refs/heads/develop:refs/remotes/upstream/develop')
        self.assertEqual(repo.git.log.call_args_list,
                         [call('upstream/develop', '--first-parent', '--merges', '--format=%H'),
                          call('upstream/develop', '--merges', '--since=2017-01-01', '--format=%H'),
                          call('upstream/develop', '--format=%H %s')])
        if merged and '--check-only' not in flags:
            spreadsheet.worksheet.assert_called_once_with(files[0][0].replace('.csv', ''))
        return worksheet

    def test_requested_tabs(self):
        self.assertEqual(dict(main.FILES), {
            **dict(main.FILES[:13]), '0.29.csv': '896801947', '0.30.csv': '1032898469',
            'v31.csv': '82764727', 'v32.csv': '1425249267', 'v33.csv': '260703346',
        })
        self.assertEqual(len(main.FILES), 18)

    def test_sheet_only_marks_merged_and_clears_staging(self):
        worksheet = self.run_mode(['--update-sheet-only'])
        worksheet.get_values.assert_called_once_with('A:G')
        self.assertEqual(worksheet.batch_update.call_args_list,
                         [call(MERGED_ROW_2[:2]), call(MERGED_ROW_2[2:])])

    def test_empty_staging_cells_are_not_written(self):
        # Some tabs protect B/G; untouched empty cells keep the batch writable.
        worksheet, _ = run_update([HEADER, ['', '', '1234567890', 'm']], [example()])
        worksheet.batch_update.assert_called_once_with(MERGED_ROW_2[:1])

    def test_protected_date_column_still_marks_status(self):
        def protected_g(data):
            if data[0]['range'].startswith('G'):
                raise main.APIError(MagicMock())
        worksheet, out = run_update([HEADER, STAGED_ROW], [example()], error=protected_g)
        worksheet.batch_update.assert_any_call(MERGED_ROW_2[:2])
        self.assertIn("Could not clear staged dates in 'v33'", out)
        self.assertNotIn('Failed to update sheet', out)

    def test_ambiguous_or_missing_hash_is_skipped(self):
        for rows in [[HEADER], [HEADER, STAGED_ROW, STAGED_ROW]]:
            with self.subTest(rows=rows):
                worksheet, _ = run_update(rows, [example()])
                worksheet.batch_update.assert_not_called()

    def test_blank_hash_or_unexpected_layout_writes_nothing(self):
        cases = [('', [HEADER, ['', '', ''], STAGED_ROW]),
                 ('1234567890', [['Status', 'Notes', 'Commit Hash'], STAGED_ROW]),
                 ('1234567890', [])]
        for commit_hash, rows in cases:
            with self.subTest(commit_hash=commit_hash, rows=rows):
                worksheet, _ = run_update(rows, [example(commit_hash)])
                worksheet.batch_update.assert_not_called()

    def test_protected_sheet_failure_is_contained(self):
        _, out = run_update([HEADER, STAGED_ROW], [example()], error=main.APIError(MagicMock()))
        self.assertIn("Failed to update sheet 'v33'", out)

    def test_all_requested_versions_participate_in_status_updates(self):
        for version in sync.VERSION_RANGES:
            with self.subTest(version=version):
                worksheet = self.run_mode(['--update-sheet-only'], version=version)
                worksheet.batch_update.assert_any_call(MERGED_ROW_2[:2])

    def test_check_only_does_not_write_even_on_mismatch(self):
        worksheet = self.run_mode(['--check-only'])
        worksheet.batch_update.assert_not_called()

    def test_check_only_takes_precedence(self):
        worksheet = self.run_mode(['--check-only', '--update-sheet-only'])
        worksheet.batch_update.assert_not_called()

    def test_dnm_row_found_merged_is_marked_merged(self):
        # The sheet's owner wants the log to win over a person's DNM.
        worksheet = self.run_mode(['--update-sheet-only'], status='DNM (Did Not Merge)')
        worksheet.batch_update.assert_any_call(MERGED_ROW_2[:2])

    def test_status_set_after_export_is_overwritten(self):
        worksheet, _ = run_update([HEADER, ['DNM - superseded'] + STAGED_ROW[1:]], [example()])
        worksheet.batch_update.assert_any_call(MERGED_ROW_2[:2])

    def test_dash_own_merge_number_is_not_a_bitcoin_pr(self):
        # Directly on develop, or brought in by merging a release branch back.
        for merges in [{'first_parent': 'abc\n'}, {'back_merged': 'abc\n'}]:
            with self.subTest(**merges):
                worksheet = self.run_mode(['--update-sheet-only'], subject='Merge #123: chore: release',
                                          merged=False, **merges)
                worksheet.batch_update.assert_not_called()

    def test_sheet_only_no_mismatch(self):
        worksheet = self.run_mode(['--update-sheet-only'], merged=False)
        worksheet.batch_update.assert_not_called()


def bitcoin_row(message):
    return main.backport_object(main.StatusDone.NONE, main.StatusStaged.NONE, '1234567890',
                                message, '', False, '0.16.csv', False)


class MatchTests(unittest.TestCase):
    def found(self, message, subjects, own_merges=()):
        log = main.dash_log('\n'.join(subjects), set(own_merges))
        return main.search_for_merge_number(log, bitcoin_row(message))

    def test_dash_merge_number_collision(self):
        # bitcoin#7142 vs Dash's own "Merge #7142", which once marked a DNM row as merged.
        row = 'Merge #7142: Travis: Test build against system libs (& Qt4)'
        self.assertFalse(self.found(row, ['d1 Merge #7142: chore: translations 202602 follow-up'], ['d1']))
        # A release fix cherry-picked from a Dash merge keeps its subject, and its number.
        self.assertFalse(self.found(row, ['d1 Merge #7142: chore: translations', 'c1 Merge #7142: chore: translations'],
                                    ['d1']))
        # The same subject on a commit that is not a Dash merge is a cherry-picked Bitcoin merge.
        self.assertTrue(self.found(row, ['b1 Merge #7142: Travis: Test build against system libs'], []))
        # Here the Dash number is the trailing one.
        self.assertTrue(self.found(row, ['d1 Merge #7142: Travis: Test build (#3161)'], ['d1']))
        for subject in ['d1 Merge #7142: backport: bitcoin#7142', 'd1 Merge #6584: backport: Merge #7142: travis',
                        'd1 Merge #7142 without the colon of a Dash merge']:
            with self.subTest(subject=subject):
                self.assertTrue(self.found(row, [subject], ['d1']))

    def test_number_must_not_be_a_prefix(self):
        for row, subject in [('Merge #714: x', 'Merge #7142: y'),
                             ('Merge #162: x', 'Merge bitcoin#16286: y'),
                             ('Merge #79: x', 'Backport 7940: y'),
                             ('Merge #22: x', 'Merge bitcoin/bitcoin#22098: y')]:
            with self.subTest(row=row, subject=subject):
                self.assertFalse(self.found(row, ['c1 ' + subject]))
        for subject in ['bitcoin #714', 'bitcoin#714:', 'merge: #714', 'backport 714,', 'Bitcoin 714']:
            with self.subTest(subject=subject):
                self.assertTrue(self.found('Merge #714: x', ['c1 ' + subject]))

    def test_gui_number(self):
        row = 'Merge bitcoin-core/gui#16: x'
        self.assertTrue(self.found(row, ['c1 Merge bitcoin-core/gui#16: x']))
        self.assertFalse(self.found(row, ['c1 Merge bitcoin-core/gui#162: y']))

    def test_partial_backport_does_not_count(self):
        self.assertFalse(self.found('Merge #714: x', ['c1 partial bitcoin#714']))


class LastUpdatedTests(unittest.TestCase):
    def stamp(self, column, row_count):
        spreadsheet = MagicMock()
        stats = spreadsheet.worksheet.return_value
        stats.col_values.return_value = column
        stats.row_count = row_count
        main.stamp_last_updated(spreadsheet)
        spreadsheet.worksheet.assert_called_once_with('Stats')
        (cell, text), _ = stats.update_acell.call_args
        self.assertRegex(text, r'^Last automated update: \d{4}-\d\d-\d\d \d\d:\d\d UTC$')
        return stats, cell

    def test_first_stamp_goes_below_totals(self):
        stats, cell = self.stamp(['Version', 'v33', 'Totals'], 3)
        self.assertEqual(cell, 'A5')
        stats.resize.assert_called_once_with(rows=5)

    def test_existing_stamp_is_reused_after_rows_move(self):
        stats, cell = self.stamp(['Version', 'v33', 'v34', 'Totals', '', 'Last automated update: old'], 6)
        self.assertEqual(cell, 'A6')
        stats.resize.assert_not_called()

    def test_failure_does_not_stop_the_run(self):
        spreadsheet = MagicMock()
        spreadsheet.worksheet.return_value.col_values.side_effect = ValueError('protected')
        out = io.StringIO()
        with redirect_stdout(out):
            main.stamp_last_updated(spreadsheet)
        self.assertIn('protected', out.getvalue())


class PopulationTests(unittest.TestCase):
    header = ['Status', 'Staged', 'Commit Hash', 'Message']
    commits = [('a' * 40, 'Merge bitcoin/bitcoin#123: example'),
               ('b' * 40, 'Merge bitcoin-core/gui#456: example')]

    def test_append_only_preserves_annotations_and_is_idempotent(self):
        rows = [self.header, ['DNM (Did Not Merge)', 'Staged', 'a' * 10, 'message', 'manual note']]
        original = [r[:] for r in rows]
        additions = sync.missing_rows(rows, self.commits)
        self.assertEqual(rows, original)
        self.assertEqual(additions, [['', '', 'b' * 10, self.commits[1][1], '', '', '', '', '', '']])
        self.assertEqual(sync.missing_rows(rows + additions, self.commits), [])

    def test_reject_bad_or_duplicate_commits(self):
        for hashes in [['c' * 10], ['a' * 10, 'a' * 10], ['a']]:
            with self.subTest(hashes=hashes), self.assertRaises(ValueError):
                sync.missing_rows([self.header] + [['', '', sha] for sha in hashes], self.commits)

    def test_pr_merge_filter(self):
        for subject in [c[1] for c in self.commits] + ['Merge #789: example']:
            self.assertTrue(sync.PR_MERGE.match(subject))
        for subject in ['Update leveldb subtree', "Merge commit 'abc' into subtree"]:
            self.assertFalse(sync.PR_MERGE.match(subject))

    def test_upcoming_range_prefers_tag_then_release_branch_then_master(self):
        for codes, expected in [([0], 'v33.0'), ([1, 0], '33.x'), ([1, 1], 'master')]:
            with self.subTest(expected=expected), \
                 patch.object(sync.subprocess, 'run', side_effect=[MagicMock(returncode=c) for c in codes]), \
                 patch.object(sync, 'git_output', side_effect=['a' * 40, 'b' * 40, '']) as output:
                result = sync.upstream_merges('repo', 'v32.0', 'v33.0')
                self.assertEqual(result[2], expected)
                self.assertEqual(output.call_args_list[1].args[-1], expected + '^{commit}')
                self.assertEqual(output.call_args_list[2].args[-1], 'a' * 40 + '..' + 'b' * 40)

    def test_sync_defaults_to_audit(self):
        spreadsheet = MagicMock()
        worksheet = spreadsheet.worksheet.return_value
        worksheet.get_all_values.return_value = [self.header]
        with patch.object(sync, 'VERSION_RANGES', {'v33': ('v32.0', 'v33.0')}), \
             patch.object(sync, 'upstream_merges', return_value=('a', 'b', 'master', self.commits)), \
             redirect_stdout(io.StringIO()):
            self.assertEqual(sync.sync_tabs(spreadsheet, 'repo'), 2)
            worksheet.append_rows.assert_not_called()
            sync.sync_tabs(spreadsheet, 'repo', apply=True)
            worksheet.append_rows.assert_called_once()

    def test_invalid_later_tab_prevents_all_writes(self):
        spreadsheet = MagicMock()
        first, second = MagicMock(), MagicMock()
        spreadsheet.worksheet.side_effect = [first, second]
        first.get_all_values.return_value = [self.header]
        second.get_all_values.return_value = [self.header, ['', '', 'c' * 10]]
        with patch.object(sync, 'VERSION_RANGES', {'v32': ('v31.0', 'v32.0'), 'v33': ('v32.0', 'v33.0')}), \
             patch.object(sync, 'upstream_merges', return_value=('a', 'b', 'master', self.commits)), \
             redirect_stdout(io.StringIO()), self.assertRaises(ValueError):
            sync.sync_tabs(spreadsheet, 'repo', apply=True)
        first.append_rows.assert_not_called()
        second.append_rows.assert_not_called()

    def test_concurrent_edit_prevents_append(self):
        spreadsheet = MagicMock()
        worksheet = spreadsheet.worksheet.return_value
        worksheet.get_all_values.side_effect = [[self.header], [self.header, ['', '', '', '', 'new note']]]
        with patch.object(sync, 'VERSION_RANGES', {'v33': ('v32.0', 'v33.0')}), \
             patch.object(sync, 'upstream_merges', return_value=('a', 'b', 'master', self.commits)), \
             redirect_stdout(io.StringIO()), self.assertRaises(ValueError):
            sync.sync_tabs(spreadsheet, 'repo', apply=True)
        worksheet.append_rows.assert_not_called()


if __name__ == '__main__':
    unittest.main()
