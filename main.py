#!/usr/bin/env python3

import csv
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from enum import Enum
from functools import partial
from pprint import pprint

import requests
import git
from multiprocessing import Pool
from datetime import date, datetime, timezone

import argparse
import json

import gspread
from gspread.exceptions import APIError, WorksheetNotFound
from oauth2client.service_account import ServiceAccountCredentials
from github import Github

DOCUMENT_ID = "1DnKxat0S0H62CJOzXpKGPXTa8hgoVOjGYZzoClmGSB8"


FILES = [
    ('0.16.csv', "1860904166"),
    ('0.17.csv', "119635402"),
    ('0.18.csv', "988587662"),
    ('0.19.csv', "259176943"),
    ('0.20.csv', "1507625552"),
    ('0.21.csv', "331846632"),
    ('0.22.csv', "1796444839"),
    ('0.23.csv', "1637681185"),
    ('0.24.csv', "1723848108"),
    ('0.25.csv', "1543943941"),
    ('0.26.csv', "1508745094"),
    ('0.27.csv', "1591965303"),
    ('0.28.csv', "1290127568"),
    ('0.29.csv', "896801947"),
    ('0.30.csv', "1032898469"),
    ('v31.csv', "82764727"),
    ('v32.csv', "1425249267"),
    ('v33.csv', "260703346"),
]


def download_and_write_file(file_tuple):
    document_id = "1DnKxat0S0H62CJOzXpKGPXTa8hgoVOjGYZzoClmGSB8"

    file = file_tuple[0]
    gid = file_tuple[1]
    print("downloading", file)
    file_link = f"https://docs.google.com/spreadsheets/d/{document_id}/export?gid={gid}&format=csv"
    response = requests.get(file_link, timeout=120)
    assert response.status_code == 200, 'Wrong status code'

    if os.path.exists(file):
        os.remove(file)

    with open(file, "wb") as csvfile:
        csvfile.write(response.content)


def download_sheet_as_csv(files):
    print("downloading necessary google sheet files")
    with Pool(len(files)) as p:
        p.map(download_and_write_file, files)

    return


class StatusDone(Enum):
    DONE = 1
    DNM = 2
    NONE = 3

    def __str__(self):
        if self == StatusDone.DONE:
            return "DONE"
        elif self == StatusDone.DNM:
            return "DNM"
        elif self == StatusDone.NONE:
            return "NONE"
        assert False



class StatusStaged(Enum):
    STAGED = 1
    NONE = 2
    def __str__(self):
        if self == StatusStaged.STAGED:
            return "STAGED"
        elif self == StatusStaged.NONE:
            return "NONE"
        assert False


@dataclass
class backport_object:
    status_done: StatusDone
    status_staged: StatusStaged
    commit_hash: str
    message: str
    notes: str
    problem: bool
    version: str
    non_trivial: bool

    def get_number(self):
        return self.message.split("#", 1)[1].split(":", 1)[0]

    def __str__(self):
        ret = f"{self.version} {self.status_done} {self.status_staged} {self.commit_hash} {self.message} {self.notes} {str(self.problem)}"
        return ret


# Dash merges its own PRs as "Merge #N: title", and release fixes cherry-picked from them keep that
# subject. That N is a Dash PR number, so a Bitcoin row with the same number must not match it.
DASH_MERGE_PREFIX = re.compile(r'^merge:? #\d+:\s*')
# "Merge #<bitcoin N>: title (#<dash N>)" names Dash's number at the end; keep the Bitcoin one.
TRAILING_PR = re.compile(r'\(#\d+\)$')


def dash_log(subjects, own_merges):
    """Lower-cased subjects from `git log --format='%H %s'`, minus Dash's own merge prefix."""
    commits = [(sha, subject.lower()) for sha, _, subject in (line.partition(' ') for line in subjects.splitlines())]
    own = {subject for sha, subject in commits if sha in own_merges and not TRAILING_PR.search(subject)}
    return [DASH_MERGE_PREFIX.sub('', subject, count=1) if subject in own else subject for _, subject in commits]


def search_for_merge_number(log_i, backport_object, ignore_partial=True):
    number = backport_object.get_number()
    if "bitcoin-core/gui" in backport_object.message:
        pattern = re.compile(f"gui#{re.escape(number)}:")
    else:
        # The trailing guard keeps "#714" from matching "#7142".
        pattern = re.compile(f"(?:bitcoin ?#|bitcoin |backport #?|merge:? #){re.escape(number)}(?!\\d)")
    for item in log_i:
        if number in item and pattern.search(item):
            if ignore_partial and "partial" in item:
                continue
            return True

    return False


ignore_list = [
    "d451d0bcf",
    "e7f125562",
    "6970b30c6",
    "46d1ebfcf",
    "0f8e09599",
    "aae64a21b",
    "9a75902c5",
    "9a2db3b3d",
    "5f0c6a7b0",
    "e76acf338",
    "418ae49ee",
    "d9ebb6391",
    "5c05dd628",
    "19d8ca5cc",
    "cbb91cd0e",

    # Needed as these are ambiguous ex: "Merge #20" is ambiguous and results in false positives
    "9453fbf5a0",
    "d875bcc8f9",
    "d1ddead09a",
    "7fca189a2a",
    "7723479300",
    "03ecceedf6",
]


def check_object(log, obj):

    if obj.commit_hash in ignore_list:
        return True

    if "Merge " not in obj.message and "merge" not in obj.message:
        return True

    if obj.status_done is StatusDone.DONE:
        if not search_for_merge_number(log, obj):
            print("Stated done, not found for: ", obj.message.split('`')[0])
            return False
    else:
        if search_for_merge_number(log, obj):
            print("Stated NOT done, found for:", obj.message.split('`')[0])
            return False
    return True


def update_merged_rows(spreadsheet, sheet_name, objs):
    """Set Status to merged and clear Staged (B) and the staged date (G); keep Notes and the rest."""
    try:
        worksheet = spreadsheet.worksheet(sheet_name)
        # Fresh read, since rows may have moved since the CSV export.
        values = [row + [''] * (7 - len(row)) for row in worksheet.get_values('A:G')]
        # The writes below assume this column layout.
        if not values or values[0][:3] != ['Status', 'Staged', 'Commit Hash']:
            raise ValueError(f"unexpected header {values[0][:3] if values else []}")
        updates, date_updates = [], []
        marked = 0
        for obj in objs:
            if not obj.commit_hash:
                print(f"Skipping '{sheet_name}' row without a commit hash: {obj.message}")
                continue
            rows = [i for i, row in enumerate(values, start=1) if row[2] == obj.commit_hash]
            if len(rows) != 1:
                print(f"Skipping '{sheet_name}' {obj.commit_hash}: found in {len(rows)} rows")
                continue
            row = rows[0]
            updates.append({'range': f'A{row}', 'values': [["Done (Merged to dashpay)"]]})
            # Only touch B/G when set: some tabs protect them, and clearing an empty cell is a no-op.
            if values[row - 1][1]:
                updates.append({'range': f'B{row}', 'values': [[""]]})
            if values[row - 1][6]:
                date_updates.append({'range': f'G{row}', 'values': [[""]]})
            marked += 1
            print(f"Marking '{sheet_name}' row {row} merged: {obj.message}")
        if updates:
            # Status and Staged go together so Stats never counts a row as both merged and staged.
            worksheet.batch_update(updates)
            print(f"Updated {marked} rows in '{sheet_name}'")
        if date_updates:
            # A leftover staged date does not affect Stats, so a protected G column is not fatal.
            try:
                worksheet.batch_update(date_updates)
            except APIError as e:
                print(f"Could not clear staged dates in '{sheet_name}': {e}")
    except Exception as e:
        print(f"Failed to update sheet '{sheet_name}': {e}")


LAST_UPDATED_LABEL = "Last automated update: "


def stamp_last_updated(spreadsheet):
    """Show on the Stats tab when a run last finished, two rows below the totals."""
    try:
        stats = spreadsheet.worksheet('Stats')
        column = stats.col_values(1)
        row = next((i for i, value in enumerate(column, start=1) if value.startswith(LAST_UPDATED_LABEL)),
                   len(column) + 2)
        if stats.row_count < row:
            stats.resize(rows=row)
        now = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')
        stats.update_acell(f'A{row}', LAST_UPDATED_LABEL + now)
    except Exception as e:
        print(f"Failed to update the last updated time: {e}")


def main():
    parser = argparse.ArgumentParser(description="Backports validation script")
    parser.add_argument('--count', type=int, default=0, help='Number of PRs to backport')
    parser.add_argument('--check-only', action='store_true', help='Only run checks, do not update sheets or backport')
    parser.add_argument('--update-sheet-only', action='store_true',
                        help='Validate and update merged status, but never backport or open PRs')
    args = parser.parse_args()
    # Initialize Google Sheets client (from ENV or fallback to file)
    scope = ['https://www.googleapis.com/auth/spreadsheets', 'https://www.googleapis.com/auth/drive']
    creds = ServiceAccountCredentials.from_json_keyfile_name('.secrets/service_account.json', scope)
    gs_client = gspread.authorize(creds)
    spreadsheet = gs_client.open_by_key(DOCUMENT_ID)
    if not os.path.isdir("dashpaydash"):
        print("Cloning dashpay/dash repo")
        try:
            repo = git.Repo.clone_from('https://github.com/DashCoreAutoGuix/dash', 'dashpaydash', branch='develop')
            repo.create_remote('upstream', 'https://github.com/dashpay/dash')
            repo.create_remote('bitcoin', 'https://github.com/bitcoin/bitcoin')
            repo.remote('bitcoin').fetch()
            repo.remote('upstream').fetch()
            print("Done cloning repo")
        except git.exc.GitCommandError as e:
            print(f"Error cloning repository: {e}")
            sys.exit(1)
    else:
        print("Initializing dashpay/dash repo")
        try:
            repo = git.Repo('dashpaydash')
            if args.check_only or args.update_sheet_only:
                # Read upstream history without resetting or checking out the local repo.
                repo.remotes.upstream.fetch('+refs/heads/develop:refs/remotes/upstream/develop')
            else:
                repo.git.checkout("develop")
                repo.remotes.origin.pull('develop')
        except git.exc.GitCommandError as e:
            print(f"Error initializing repository: {e}")
            sys.exit(1)

    files = FILES

    # Skip 0.16 and 0.17 to auto-bp from
    auto_files = files[2:]
    auto_files = files[9:]

    download_sheet_as_csv(files)

    backport_objects = []

    for file, _ in files:
        with open(file) as csvfile:
            reader = csv.reader(csvfile, delimiter=',')
            header = next(reader, [])
            header_index = {name: idx for idx, name in enumerate(header)}
            non_trivial_idx = header_index.get("Non-Trivial")

            for row in reader:
                status = row[header_index["Status"]] if "Status" in header_index and len(row) > header_index["Status"] else ""
                staged = row[header_index["Staged"]] if "Staged" in header_index and len(row) > header_index["Staged"] else ""
                commit_hash = row[header_index["Commit Hash"]] if "Commit Hash" in header_index and len(row) > header_index["Commit Hash"] else ""
                message = row[header_index["Message"]] if "Message" in header_index and len(row) > header_index["Message"] else ""

                # Skip fully blank lines
                if status == "" and staged == "" and commit_hash == "" and message == "":
                    continue

                obj = backport_object(StatusDone.NONE, StatusStaged.NONE, "", "", "", False, csvfile.name, False)
                if status == "DNM (Did Not Merge)":
                    obj.status_done = StatusDone.DNM
                elif status == "Done (Merged to dashpay)":
                    obj.status_done = StatusDone.DONE

                if "Staged" in staged:
                    obj.status_staged = StatusStaged.STAGED

                obj.commit_hash = commit_hash
                obj.message = message

                non_trivial_value = row[non_trivial_idx] if non_trivial_idx is not None and len(row) > non_trivial_idx else ""
                obj.non_trivial = non_trivial_value == 'TRUE'
                try:
                    obj.get_number()
                    backport_objects.append(obj)
                except:
                    pass


    log_ref = 'upstream/develop' if args.check_only or args.update_sheet_only else 'HEAD'
    commit = repo.commit(log_ref)

    print("Commit hash:", commit)

    own_merges = set(repo.git.log(log_ref, '--first-parent', '--merges', '--format=%H').split())
    # Release branches merged back into develop carry Dash's own merges off the first-parent line.
    # Dash stopped merging Bitcoin's history in 2016, so later merges are all its own.
    own_merges |= set(repo.git.log(log_ref, '--merges', '--since=2017-01-01', '--format=%H').split())
    log = dash_log(repo.git.log(log_ref, '--format=%H %s'), own_merges)

    print(len(log))

    with Pool(8) as pool:
        results = pool.map(partial(check_object, log), backport_objects)
    # pprint(results)
    # Single threaded version to use when debugging
    # results = []
    # for obj in backport_objects:
    #     results.append(check_object(obj))

    to_backport_count = args.count

    if False in results:
        print("Errors detected!")
    else:
        print("All good, no errors detected.")
    if args.check_only:
        print("Check-only mode enabled; skipping sheet updates and backporting.")
        return
    # Mark rows that are actually merged as done, grouped per worksheet so a backfill of
    # hundreds of rows costs one read and one write per tab instead of tripping API quotas.
    merged_by_sheet = {}
    for obj, passed in zip(backport_objects, results):
        # A failed check on a row not marked done means its merge was found in the log.
        if not passed and obj.status_done is not StatusDone.DONE:
            merged_by_sheet.setdefault(obj.version.replace('.csv', ''), []).append(obj)
    for sheet_name, objs in merged_by_sheet.items():
        update_merged_rows(spreadsheet, sheet_name, objs)
    stamp_last_updated(spreadsheet)

    if args.update_sheet_only:
        print("Update-sheet-only mode; skipping backporting and PR creation.")
        return

    # --- Automatic backport PR creation, marking Non-trivial to prevent reprocessing ---
    gh = Github(os.environ['GITHUB_TOKEN'])
    upstream = gh.get_repo("DashCoreAutoGuix/dash")
    fork = gh.get_user().get_repo("dash")
    # Column indexes: A=1, B=2, C=3, D=4, E=5, F=6, G=7, H=8, I=9, J=10
    nontrivial_col = 10
    notes_col = 5
    for file, _ in auto_files:
        sheet_name = file.replace('.csv', '')
        print(file)
        try:
            ws = spreadsheet.worksheet(sheet_name)
        except (APIError, WorksheetNotFound) as e:
            print(f"Skipping sheet '{sheet_name}': {e}")
            continue
        rows = ws.get_all_records()
        for idx, row in enumerate(rows, start=2):
            if row['Status'] != '':
                print(f"skipping status {row['Status']}")
                continue
            if "Staged" in row['Staged']:
                print("skipping staged")
                continue
            if row['Non-Trivial'] == True or row['Non-Trivial'] == 'TRUE':
                print("skipping non-triv")
                continue
            if row['Problem'] != "FALSE":
                print(f"skipping problem")
                continue
            if 'Merge' not in row['Message']:
                print(f"skipping bad message {row['Message']}")
                continue
            sha = str(row['Commit Hash'])
            msg = row['Message']
            branch = f"auto-backport-{sha[:8]}-{sheet_name}"
            try:
                repo.git.checkout("develop")
                repo.git.checkout("-b", branch)
                repo.git.cherry_pick("-m1", sha)
                # Open PR on upstream
                try:
                    repo.remotes.origin.push(refspec=f"{branch}:{branch}")
                    pr = upstream.create_pull(
                        title=f"[{sheet_name}] Backport {sha[:8]}",
                        body=f"Cherry-pick {sha} to {sheet_name}",
                        head=f"{fork.owner.login}:{branch}",
                        base="develop"
                    )
                except Exception as e:
                    print(e)
                    raise e
                # Mark non-trivial so we don’t reprocess
                ws.update_cell(idx, nontrivial_col, "TRUE")
                print(f"Opened PR {pr.html_url} for {sha}, marked Non-trivial")
            except Exception as e:
                # ws.update_cell(idx, notes_col, f"Auto-backport error: {e}")
                repo.git.reset("--hard")
                repo.git.checkout("develop")
                repo.git.branch("-D", branch)
                print(f"Error creating backport for {sha}")

    if repo.is_dirty():
        try:
            repo.git.cherry_pick("--abort")
        except git.exc.GitCommandError:
            pass
        repo.git.reset('--hard')

    try:
        repo.git.checkout("-b", f'develop-trivial-{date.today()}')
    except git.exc.GitCommandError:
        repo.git.checkout(f'develop-trivial-{date.today()}')

    backported_count = 0

    for index, obj in enumerate(backport_objects):
        if backported_count >= to_backport_count:
            print("Done :)")
            break
        if obj.status_done == StatusDone.NONE and \
                not obj.non_trivial and \
                obj.status_staged != StatusStaged.STAGED and \
                ("Merge #" in obj.message or "Merge bitcoin" in obj.message):
            try:
                repo.git.cherry_pick('-m1', f'{obj.commit_hash}')
                # To be implemented
                # build_result = subprocess.run(['cd', 'dashpaydash', '&&', 'make', '-j8'], check=True)
                print(f'(({backported_count}:{index}) / {len(backport_objects)}) {obj.commit_hash} was cherry-picked cleanly')
                backported_count += 1
            except git.exc.GitCommandError:
                repo.git.reset("--hard")
                print(f'(({backported_count}:{index}) / {len(backport_objects)}) {obj.commit_hash} NOT was cherry-picked cleanly')
            except subprocess.CalledProcessError:
                # Reset to the previous state if build fails
                repo.git.reset("--hard", "HEAD~1")
                print(f'(({backported_count}:{index}) / {len(backport_objects)}) Build failed after cherry-picking {obj.commit_hash}')

        else:
            pass
    print("Exiting...")

if __name__ == "__main__":
    main()
