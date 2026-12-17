"""Read-only Stage 09 inventory and a consistent SQLite snapshot for rehearsal."""

import argparse
import json
import sqlite3
from contextlib import closing
from pathlib import Path


def inventory(connection):
    tables = {name for (name,) in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    columns = {row[1] for row in connection.execute('PRAGMA table_info(chat_widget)')}
    policy_flag = 'security_policy IS NULL' if 'security_policy' in columns else '1'
    rows = connection.execute(f'''
        SELECT id, enabled, mcp_enabled, mcp_apps_enabled, knowledge_id, {policy_flag}
        FROM chat_widget ORDER BY id
    ''').fetchall()
    result = []
    for widget_id, enabled, mcp_enabled, apps_enabled, knowledge_id, inherited in rows:
        reasons = []
        if mcp_enabled and apps_enabled:
            reasons.append('combined_connectors')
        if mcp_enabled or apps_enabled:
            reasons.append('verify_connector_grants_and_private_auth')
        if knowledge_id and 'knowledge_file' in tables:
            query = 'SELECT COUNT(*) FROM knowledge_file AS link WHERE link.knowledge_id = ?'
            parameters = [knowledge_id]
            if 'chat_widget_evidence' in tables:
                query += ''' AND NOT EXISTS (
                    SELECT 1 FROM chat_widget_evidence AS review
                    WHERE review.widget_id = ? AND review.collection_id = link.knowledge_id
                      AND review.file_id = link.file_id AND review.status = 'published'
                )'''
                parameters.append(widget_id)
            unreviewed = connection.execute(query, parameters).fetchone()[0]
            if unreviewed:
                reasons.append('rescan_knowledge')
        else:
            unreviewed = 0
        if 'chat_widget_message' in tables and connection.execute(
            'SELECT 1 FROM chat_widget_message WHERE widget_id = ? LIMIT 1', (widget_id,)
        ).fetchone():
            reasons.append('review_legacy_history_retention')
        result.append({'widget_id': widget_id, 'enabled': bool(enabled), 'inherits_policy': bool(inherited),
                       'unreviewed_files': unreviewed, 'owner_or_operator_review': reasons})
    return {'widget_count': len(result), 'unreviewed_files': sum(row['unreviewed_files'] for row in result),
            'widgets': result}


def readonly(path):
    return sqlite3.connect(path.resolve(strict=True).as_uri() + '?mode=ro', uri=True)


def snapshot(source, target):
    with target.open('xb'):
        pass
    try:
        with closing(sqlite3.connect(target)) as destination:
            source.backup(destination)
    except BaseException:
        target.unlink()
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('database', type=Path)
    parser.add_argument('--snapshot', type=Path, help='Create a new disposable SQLite copy')
    args = parser.parse_args()
    with closing(readonly(args.database)) as connection:
        if args.snapshot:
            snapshot(connection, args.snapshot)
            with closing(readonly(args.snapshot)) as copy:
                result = inventory(copy)
        else:
            connection.execute('BEGIN')
            result = inventory(connection)
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
