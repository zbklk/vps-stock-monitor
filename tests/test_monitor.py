"""Regression tests for cursor continuity, delivery and Telegram chat isolation."""
import io
import json
import sqlite3
import sys
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT)]
import build
import stockctl as ctl
import stockd as d
import stocklib as lib


def event(seq=51, kind="restock", name="HKG.AS3.Pro.TINY", status="in_stock"):
    return {"seq": seq, "type": kind, "id": "dmit:265",
            "ts": datetime.now(lib.CN_TIME).isoformat(timespec="seconds"),
            "product": {"id": "dmit:265", "merchant": "dmit", "merchant_name": "DMIT",
                        "name": name, "line": "8", "status": status, "in_stock": status != "sold_out",
                        "stock_qty": None, "spec_text": "1C1G20GB 1Gbps@500GB/月",
                        "price": {"amount": 39.9, "currency": "USD", "cycle": "month", "text": "$39.9/月"},
                        "url": "https://www.dmit.io/cart.php?a=add&pid=265"}}


class MonitorTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        config_dir = patch.object(lib, "ETC", Path(self.tmp.name))
        config_dir.start()
        self.addCleanup(config_dir.stop)
        ctl.config_init()
        self.tg = {"token": "123456:" + "x" * 28, "chat_id": "12345"}
        lib.write_json(lib.ETC / "telegram.json", self.tg)
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        d.init_db(self.db)
        d.STOP.clear()
        self.addCleanup(d.STOP.clear)

    def rows(self):
        return self.db.execute("SELECT seq,state FROM restocks ORDER BY seq").fetchall()

    def test_regions_recognize_codes_and_names(self):
        for name in ("JP01", "HKG.AS3.Pro.TINY", "Singapore", "首爾", "澳门", "KIX-02"):
            self.assertTrue(lib.matches(event(name=name)["product"], lib.DEFAULT), name)
        for name in ("US.LAX02", "Amsterdam", "HokMock"):
            self.assertFalse(lib.matches(event(name=name)["product"], lib.DEFAULT), name)

    def test_merchants_and_keywords(self):
        p = event()["product"]
        cfg = dict(lib.DEFAULT, keywords=["CN2 GIA", "CMIN2"], merchants=["dmit"])
        self.assertFalse(lib.matches(p, cfg))
        self.assertTrue(lib.matches(dict(p, line="CMI N2"), cfg))
        self.assertFalse(lib.matches(dict(p, merchant="vmiss", line="CN2-GIA"), cfg))

    def test_cursor_and_restock_updates_are_atomic(self):
        d.ingest(self.db, [event(52), event(51)], 53)
        d.ingest(self.db, [event(51)], 51)
        self.assertEqual(self.rows(), [(51, "被新补货替代"), (52, "待发送")])
        self.assertEqual(d.meta(self.db, "cursor"), "53")
        with self.assertRaises((KeyError, ValueError)):
            d.ingest(self.db, [event(54), {"seq": 55, "type": "restock", "id": "bad"}], 55)
        self.assertEqual(d.meta(self.db, "cursor"), "53")
        self.assertEqual(self.rows()[-1], (52, "待发送"))

    def test_soldout_preorder_and_unconfigured_bot(self):
        d.ingest(self.db, [event(), event(52, "soldout", status="sold_out")])
        self.assertEqual(self.rows(), [(51, "已售罄")])
        d.ingest(self.db, [event(53, status="preorder")])
        self.assertEqual(self.rows()[-1], (53, "仅预订"))
        lib.write_json(lib.ETC / "telegram.json", lib.EMPTY_TG)
        d.ingest(self.db, [event(54)])
        self.assertEqual(self.rows()[-1], (54, "未配置通知"))

    def test_sse_ignores_id_only_frame_and_heartbeats(self):
        seen, heartbeats = [], []
        a, b = json.dumps(event(53)).split(",", 1)
        frames = f"id: 900\n\n: ping\r\n\r\nid: 53\nevent: restock\ndata: {a},\ndata: {b}\n\n"
        with self.assertRaises(lib.ServiceError):
            d.read_sse(io.BytesIO(frames.encode()), seen.append, lambda: heartbeats.append(1))
        self.assertEqual([v["seq"] for v in seen], [53])
        self.assertEqual(heartbeats, [1])

    def test_first_connection_and_fallback(self):
        def api(path, params, timeout=30):
            if params == {"limit": 1}:
                return {"next": 800, "events": [event(800)]}
            self.assertEqual(params["since"], 800)
            if params["wait"] == 0:
                return {"events": [], "next": 800}
            self.assertEqual(params["wait"], 30)
            d.STOP.set()
            return {"events": [event(801)], "next": 801}
        with patch.object(lib, "api", side_effect=api), patch.object(d, "stream", side_effect=lib.ServiceError("offline")):
            d.feed(self.db)
        self.assertEqual(self.rows(), [(801, "待发送")])
        self.assertEqual(d.meta(self.db, "cursor"), "801")

    def test_retry_after_failed_delivery(self):
        e = event()
        d.ingest(self.db, [e])
        with patch.object(lib, "send", side_effect=lib.ServiceError("temporarily unavailable")):
            self.assertTrue(d.deliver_one(self.db))
        self.assertEqual(self.rows(), [(51, "待发送")])
        self.assertFalse(d.deliver_one(self.db))
        self.db.execute("UPDATE restocks SET retry_at=0")
        with patch.object(lib, "api", return_value={"product": e["product"]}), patch.object(lib, "send") as send:
            self.assertTrue(d.deliver_one(self.db))
            self.assertFalse(d.deliver_one(self.db))
            send.assert_called_once()
        self.assertEqual(self.rows(), [(51, "已发送")])

    def test_old_restock_checks_current_stock(self):
        e = dict(event(), ts="2020-01-01T00:00:00+08:00")
        d.ingest(self.db, [e])
        with patch.object(lib, "api", return_value=dict(e["product"], status="sold_out")), patch.object(lib, "send") as send:
            d.deliver_one(self.db)
            send.assert_not_called()
        self.assertEqual(self.rows(), [(51, "现货已变更")])

    def test_product_removed_from_api(self):
        e = dict(event(), ts="2020-01-01T00:00:00+08:00")
        with patch.object(lib, "api", side_effect=lib.ServiceError("not found", status=404)):
            self.assertIsNone(d.live_event(e, 0))

    def test_only_bound_private_chat_can_query(self):
        with patch.object(lib, "send") as send:
            for chat in ({"type": "private", "id": 555}, {"type": "group", "id": 12345}):
                d.handle_command(self.db, self.tg, {"chat": chat, "text": "/status", "date": int(time.time())})
            send.assert_not_called()
            d.handle_command(self.db, self.tg, {"chat": {"id": 12345, "type": "private"}, "text": "/status", "date": int(time.time())})
            send.assert_called_once()

    def test_price_and_safe_links(self):
        p = event()["product"]
        self.assertIn("$39.9/月", lib.alert(event()))
        self.assertEqual(lib.price(dict(p, price=None)), "待官网核实")
        self.assertEqual(lib.product_url(dict(p, url="javascript:alert(1)")), "")
        self.assertIn("产品线编号", lib.alert(event()))

    def test_installer_matches_source(self):
        self.assertEqual((ROOT / "install.sh").read_bytes(), build.render())


if __name__ == "__main__":
    unittest.main()
