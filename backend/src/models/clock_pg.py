"""换钟账本的 PostgreSQL 仓库。

所有写方法都在服务层传入的同一连接/事务内执行：先 ``SELECT ... FOR UPDATE``
锁定潮次行，把同一潮次的补录、对钟、领单串行化，再回放内存账本施加操作。
"""
from psycopg.types.json import Jsonb

from src.errors import Problem


class PostgresClockStore:
    def __init__(self, conn):
        self.conn = conn

    def create_cycle(self, cycle_id, curve_run_id, covered_minutes, actor_id):
        row = self.conn.execute(
            """INSERT INTO clock_cycles(cycle_id, curve_run_id, covered_minutes, created_by)
            VALUES (%s,%s,%s,%s) ON CONFLICT(cycle_id) DO NOTHING
            RETURNING cycle_id, curve_run_id, covered_minutes, created_by, created_at, updated_at""",
            (cycle_id, curve_run_id, Jsonb(sorted(covered_minutes)), actor_id),
        ).fetchone()
        if row is None:
            raise Problem(409, "cycle_exists", "潮次已登记。")
        return row

    def load_cycle(self, cycle_id, lock=False):
        suffix = " FOR UPDATE" if lock else ""
        return self.conn.execute(
            f"SELECT * FROM clock_cycles WHERE cycle_id=%s{suffix}", (cycle_id,),
        ).fetchone()

    def load_facts(self, cycle_id):
        cycle = self.load_cycle(cycle_id, lock=True)
        if cycle is None:
            return None
        syncs = self.conn.execute(
            "SELECT * FROM clock_syncs WHERE cycle_id=%s ORDER BY id", (cycle_id,),
        ).fetchall()
        backfills = self.conn.execute(
            "SELECT * FROM clock_backfills WHERE cycle_id=%s ORDER BY id", (cycle_id,),
        ).fetchall()
        orders = self.conn.execute(
            "SELECT * FROM clock_orders WHERE cycle_id=%s ORDER BY order_no", (cycle_id,),
        ).fetchall()
        return cycle, syncs, backfills, orders

    def persist(self, cycle_id, syncs=(), backfill_upserts=(), order_upserts=(),
                removed_order_nos=(), events=()):
        conn = self.conn
        for sync in syncs:
            conn.execute(
                """INSERT INTO clock_syncs(cycle_id, lower_offset, upper_offset, actor_id)
                VALUES (%s,%s,%s,%s)""",
                (cycle_id, sync["lower_offset"], sync["upper_offset"], sync.get("actor_id")),
            )
        for _key, row in backfill_upserts:
            conn.execute(
                """INSERT INTO clock_backfills(cycle_id, backfill_id, new_minute, status,
                adjudication, order_no)
                VALUES (%s,%s,%s,%s,%s,%s)
                ON CONFLICT(cycle_id, backfill_id) DO UPDATE SET
                    status=EXCLUDED.status, adjudication=EXCLUDED.adjudication,
                    order_no=EXCLUDED.order_no, updated_at=now()""",
                (cycle_id, row["backfill_id"], row["new_minute"], row["status"],
                 Jsonb(row["adjudication"]), row["order_no"]),
            )
        for order_no in removed_order_nos:
            conn.execute(
                "DELETE FROM clock_orders WHERE cycle_id=%s AND order_no=%s",
                (cycle_id, order_no),
            )
        for order_no, row in order_upserts:
            conn.execute(
                """INSERT INTO clock_orders(order_no, cycle_id, source, curve_run_id,
                new_minute, occupied_minutes, status, offset_basis, backfill_id,
                claimed_by, claimed_at, lineage)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT(order_no) DO UPDATE SET
                    status=EXCLUDED.status, offset_basis=EXCLUDED.offset_basis,
                    claimed_by=EXCLUDED.claimed_by, claimed_at=EXCLUDED.claimed_at,
                    lineage=EXCLUDED.lineage, occupied_minutes=EXCLUDED.occupied_minutes,
                    backfill_id=EXCLUDED.backfill_id, new_minute=EXCLUDED.new_minute""",
                (order_no, cycle_id, row["source"], row["curve_run_id"],
                 row["new_minute"], Jsonb(row["occupied_minutes"]), row["status"],
                 Jsonb(row["offset_basis"]) if row["offset_basis"] is not None else None,
                 row["backfill_id"], row["claimed_by"], row["claimed_at"],
                 Jsonb(row["lineage"])),
            )
        for seq, event, payload in events:
            conn.execute(
                """INSERT INTO clock_events(cycle_id, seq, event, payload)
                VALUES (%s,%s,%s,%s)""",
                (cycle_id, seq, event, Jsonb(payload)),
            )
        conn.execute("UPDATE clock_cycles SET updated_at=now() WHERE cycle_id=%s", (cycle_id,))

    # ---- 只读查询 -----------------------------------------------------
    def get_order(self, cycle_id, order_no):
        return self.conn.execute(
            "SELECT * FROM clock_orders WHERE cycle_id=%s AND order_no=%s",
            (cycle_id, order_no),
        ).fetchone()

    def list_orders(self, cycle_id, status=None):
        if status is None:
            return self.conn.execute(
                "SELECT * FROM clock_orders WHERE cycle_id=%s ORDER BY order_no",
                (cycle_id,),
            ).fetchall()
        return self.conn.execute(
            "SELECT * FROM clock_orders WHERE cycle_id=%s AND status=%s ORDER BY order_no",
            (cycle_id, status),
        ).fetchall()

    def list_backfills(self, cycle_id):
        return self.conn.execute(
            "SELECT * FROM clock_backfills WHERE cycle_id=%s ORDER BY id", (cycle_id,),
        ).fetchall()

    def list_cycles(self, limit, offset):
        return self.conn.execute(
            "SELECT * FROM clock_cycles ORDER BY created_at DESC, cycle_id DESC LIMIT %s OFFSET %s",
            (limit, offset),
        ).fetchall()
