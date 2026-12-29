"""Short reads of the append-only rejected BUY history."""

import json


def pending_15m(db, period):
    return {r[0] for r in db.execute("""
        SELECT r.observation FROM outcomes r INDEXED BY due_idx
        CROSS JOIN observations o ON o.id=r.observation
        WHERE r.status='pending' AND r.minutes=15 AND o.period=? AND o.decision='rejected'
    """, (period,))}


def history(db, period, pending, query):
    """Freeze membership and pending labels together. Final outcomes never change."""
    ids = [r[0] for r in db.execute(
        "SELECT id FROM observations WHERE period=? AND decision='rejected'", (period,))]
    db.commit()
    ids.sort()
    rows = []
    for i in range(0, len(ids), 128):
        batch = db.execute(query, (json.dumps(ids[i:i+128]),)).fetchall()
        for item in batch:
            row = dict(item)
            if row["id"] in pending:
                row.update(status="pending", checked=None, net=None)
            rows.append(row)
    return rows
