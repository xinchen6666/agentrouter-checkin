"""CSV for administrators: account-day aggregates, never raw run dictionaries."""
from __future__ import annotations

import csv
import io
import unicodedata

_HEADERS = ('业务日期', '站点标识', '站点名称', '账号编号', '账号名称', '当前分组',
            '最后状态', '尝试次数', '金额确认', '已确认奖励（USD）')
_LABELS = {'success': '成功', 'already': '已签', 'failed': '失败',
           'unverified': '待核验', 'manual_required': '需人工处理'}


def _text(value: str) -> str:
    # CSV quoting protects separators, but does not stop spreadsheet formulas.
    # Inspect a normalized prefix (including full-width operators); preserve the
    # user's original printable characters instead of normalizing their name.
    value = ''.join(' ' if unicodedata.category(c) in ('Cc', 'Cf', 'Zl', 'Zp') else c for c in value)
    if unicodedata.normalize('NFKC', value).lstrip().startswith(('=', '+', '-', '@')):
        return "'" + value
    return value


def encode_report(rows: list[dict]) -> bytes:
    output = io.StringIO(newline='')
    writer = csv.writer(output, quoting=csv.QUOTE_ALL)
    writer.writerow(_HEADERS)
    for row in rows:
        # Dates, IDs, counters and amounts come from the typed aggregation;
        # names and group labels can be edited by the administrator. Keep the
        # numeric column empty when unknown, including unsuccessful days.
        writer.writerow((row['day'], _text(row['site_key']), _text(row['site_name']), row['account_id'],
                         _text(row['name']), _text(row['group_name']), _LABELS.get(row['status'], '未知'),
                         row['attempts'], '已确认' if row['known'] else '未确认',
                         format(row['reward'], '.15g') if row['known'] else ''))
    return output.getvalue().encode('utf-8-sig')
