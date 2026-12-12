"""Bounded public metadata, shared by single-account edits and bulk changes."""
from __future__ import annotations

import re
import unicodedata

from checkin_app.core.errors import SafeUserError


def _name(value: str, limit: int) -> str:
    if not isinstance(value, str) or len(value) > 256:
        raise SafeUserError('invalid_account_labels')
    value = unicodedata.normalize('NFKC', value)
    if any(unicodedata.category(char) in {'Cc', 'Cs', 'Cf'} or char in ',、' for char in value):
        raise SafeUserError('invalid_account_labels')
    value = ' '.join(value.split())
    if len(value) > limit:
        raise SafeUserError('invalid_account_labels')
    return value


def normalize_group(value: str) -> str:
    return _name(value, 32)


def normalize_tags(value: str | list[str]) -> list[str]:
    if isinstance(value, str) and len(value) <= 256:
        value = re.split('[,，、]', value) if value.strip() else []
    if not isinstance(value, list) or len(value) > 256:
        raise SafeUserError('invalid_account_labels')
    tags = {}
    for entry in value:
        tag = _name(entry, 24)
        if tag:
            tags.setdefault(tag.lower(), tag)
    if (value and not tags) or len(tags) > 8:
        raise SafeUserError('invalid_account_labels')
    return list(tags.values())


def label_change(action: str, value: str):
    """Validate once; apply in one transaction, including per-row tag limits."""
    if not isinstance(value, str):
        raise SafeUserError('invalid_account_labels')
    if action == 'move' and (group := normalize_group(value)):
        return lambda account: (group, account.tags)
    if action == 'ungroup' and not value.strip():
        return lambda account: ('', account.tags)
    if action == 'clear_tags' and not value.strip():
        return lambda account: (account.group_name, [])
    if action in ('add_tags', 'remove_tags') and (tags := normalize_tags(value)):
        if action == 'add_tags':
            return lambda account: (account.group_name, normalize_tags([*account.tags, *tags]))
        removed = {tag.lower() for tag in tags}
        return lambda account: (account.group_name, [tag for tag in account.tags if tag.lower() not in removed])
    raise SafeUserError('invalid_label_action')
