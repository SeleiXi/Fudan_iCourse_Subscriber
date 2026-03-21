#!/usr/bin/env python3
"""Send all processed-but-unsent lecture summaries."""

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src import config  # noqa: E402
from src.database import Database  # noqa: E402
from src.emailer import Emailer  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description='Send pending lecture summary emails.')
    parser.add_argument('--db', default='data/icourse.db', help='Database path (default: data/icourse.db)')
    args = parser.parse_args()

    if not os.path.isfile(args.db):
        print('[Email] No database file, skipping.')
        return 0

    if not config.SMTP_EMAIL or not config.SMTP_PASSWORD or not config.RECEIVER_EMAIL:
        print('[Email] SMTP configuration incomplete, skipping.')
        return 0

    db = Database(args.db)
    items = db.get_unsent_lectures()
    if not items:
        print('[Email] No pending lecture summaries, skipping.')
        return 0

    print(f'[Email] Sending {len(items)} pending lecture(s)...')
    emailer = Emailer()
    if not emailer.send(items):
        print('[Email] Send failed; lectures remain pending for retry.')
        return 1

    db.mark_emailed_batch([item['sub_id'] for item in items])
    print(f'[Email] Marked {len(items)} lecture(s) as emailed.')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
