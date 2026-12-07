"""python3 -m unittest discover -s reports: the collector and the compatibility table."""
import hashlib
import json
import os
import sys
import tempfile
import unittest
import urllib.error

sys.path.insert(0, os.path.dirname(__file__))
import compat  # noqa: E402
import devices  # noqa: E402
import pull  # noqa: E402


def record(rid="8aea312c31b8821d-3f2a", **over):
    r = {
        "schema": "oneos.report/1", "reportId": rid, "receivedAt": "2026-10-30T09:00:00.000Z",
        "app": {"id": "com.fahadali.oneos", "version": "0.4.29-s25", "versionCode": 46, "series": "s25"},
        "phone": {"model": "SM-S938B", "device": "pa3q", "profile": "s-ultra-8750", "label": "Galaxy S25 Ultra"},
        "image": "infinityx41-findx9u", "imageName": "Infinity-X 4.1", "sessionId": "8aea312c31b8821d",
        "checklist": {"start": "home", "items": {"screen": "works", "wifi": "works", "calls": "problem", "camera": "not_tried"}},
        "note": "calls drop", "contact": "@tester", "logs": None,
    }
    r.update(over)
    return r


class FakeService:
    def __init__(self, store):
        self.store = store
        self.deleted = []

    def call(self, method, path, **params):
        if path == "/v1/delete":
            self.deleted.append(params["key"])
            return b"{}"
        if params["key"] not in self.store:
            raise urllib.error.HTTPError("x", 404, "not found", {}, None)
        return self.store[params["key"]]


class PullTest(unittest.TestCase):
    def test_collects_joins_checks_and_deletes(self):
        data = b"PK" + os.urandom(3000)
        logs = {"kind": "session", "name": "oneos-logs-8aea.zip", "full": False, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(), "parts": 2}
        rid = "8aea312c31b8821d-3f2a"
        name = f"report:2026-10-30T09:00:00.000Z:{rid}"
        svc = FakeService({name: json.dumps(record(logs=logs)).encode(), f"part:{rid}:0": data[:1000], f"part:{rid}:1": data[1000:]})
        with tempfile.TemporaryDirectory() as d:
            line = pull.collect(svc, name, d, keep=False)
            self.assertTrue(line.startswith("new 8aea312c31b8821d-3f2a: Galaxy S25 Ultra, Infinity-X 4.1, OneOS 0.4.29-s25, start home"))
            folder = os.path.join(d, "inbox", "2026-10-30", rid)
            with open(os.path.join(folder, "oneos-logs-8aea.zip"), "rb") as f:
                self.assertEqual(data, f.read())
            self.assertEqual(svc.deleted, [name, f"part:{rid}:0", f"part:{rid}:1"])
            # Collected twice (a retry): one line in the db.
            pull.collect(svc, name, d, keep=True)
            with open(os.path.join(d, "db", "reports.jsonl")) as f:
                self.assertEqual(1, len(f.readlines()))

    def test_waits_for_missing_or_wrong_parts(self):
        data = b"x" * 10
        rid = "8aea312c31b8821d-3f2a"
        name = f"report:t:{rid}"
        good = {"kind": "session", "name": "a.zip", "full": True, "bytes": 10, "sha256": hashlib.sha256(data).hexdigest(), "parts": 1}
        with tempfile.TemporaryDirectory() as d:
            svc = FakeService({name: json.dumps(record(logs=good)).encode()})
            self.assertIn("part 0 not there", pull.collect(svc, name, d, keep=False))
            svc = FakeService({name: json.dumps(record(logs=good)).encode(), f"part:{rid}:0": b"y" * 10})
            self.assertIn("do not match", pull.collect(svc, name, d, keep=False))
            self.assertEqual(svc.deleted, [])
            svc = FakeService({name: json.dumps(record(rid="../../etc-abcd")).encode()})
            self.assertIn("bad report id", pull.collect(svc, name, d, keep=False))


    def test_failed_retry_does_not_replace_archive_or_leave_scratch(self):
        data = b"legacy archive"
        rid = record()["reportId"]
        name = f"report:t:{rid}"
        key = f"part:{rid}:0"
        logs = {"name": "a.zip", "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(), "parts": 1}
        svc = FakeService({name: json.dumps(record(logs=logs)).encode(), key: data})
        with tempfile.TemporaryDirectory() as d:
            pull.collect(svc, name, d, keep=True)
            archive = os.path.join(d, "inbox", "2026-10-30", rid, "a.zip")
            svc.store[key] = b"longer invalid archive"
            self.assertIn("do not match", pull.collect(svc, name, d, keep=False))
            with open(archive, "rb") as f:
                self.assertEqual(data, f.read())
            self.assertEqual(svc.deleted, [])
            self.assertEqual(sorted(os.listdir(d)), ["db", "inbox"])

    def test_collect_keeps_only_one_part_in_memory(self):
        import tracemalloc

        class GeneratedParts(FakeService):
            def call(self, method, path, **params):
                if method == "GET" and params["key"].startswith("part:"):
                    return b"x" * (3 * 1024 * 1024)
                return super().call(method, path, **params)

        rid = record()["reportId"]
        name = f"report:t:{rid}"
        size = 12 * 1024 * 1024
        logs = {"bytes": size, "sha256": hashlib.sha256(b"x" * size).hexdigest(), "parts": 4}
        svc = GeneratedParts({name: json.dumps(record(logs=logs)).encode()})
        with tempfile.TemporaryDirectory() as d:
            tracemalloc.start()
            try:
                self.assertTrue(pull.collect(svc, name, d, keep=True).startswith("new "))
                _, peak = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()
            self.assertLess(peak, 5 * 1024 * 1024)


    def test_rejects_bad_archive_metadata_before_requesting_parts(self):
        rid = record()["reportId"]
        name = f"report:t:{rid}"
        good = {"bytes": 10, "sha256": hashlib.sha256(b"x" * 10).hexdigest(), "parts": 1}
        for change in ({"parts": 0}, {"parts": True}, {"parts": pull.MAX_PARTS + 1},
                       {"bytes": pull.MAX_ZIP_BYTES + 1}, {"bytes": "10"}, {"sha256": None},
                       {"bytes": pull.PART_BYTES + 1}):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as d:
                svc = FakeService({name: json.dumps(record(logs={**good, **change})).encode()})
                self.assertIn("bad archive metadata", pull.collect(svc, name, d, keep=False))
                self.assertEqual(svc.deleted, [])
                self.assertEqual(os.listdir(d), [])

    def test_unrecognized_received_date_uses_unknown_bucket(self):
        rid = record()["reportId"]
        name = f"report:t:{rid}"
        with tempfile.TemporaryDirectory() as d:
            for date in (None, 123, "not a date"):
                with self.subTest(date=date):
                    svc = FakeService({name: json.dumps(record(receivedAt=date)).encode()})
                    self.assertTrue(pull.collect(svc, name, d, keep=True).startswith("new "))
                    self.assertTrue(os.path.isfile(os.path.join(d, "inbox", "unknown", rid, "report.json")))


class UntrustedZipTest(unittest.TestCase):
    """The log bundle and the findings zip are a tester's upload: reading them must not inflate whole members."""

    @staticmethod
    def bomb(names, size):
        import io
        import zipfile
        b = io.BytesIO()
        with zipfile.ZipFile(b, "w", zipfile.ZIP_DEFLATED) as z:
            for n in names:
                z.writestr(n, b"x" * size)
        return b.getvalue()

    @staticmethod
    def peak(fn):
        import tracemalloc
        tracemalloc.start()
        try:
            out = fn()
            return out, tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()

    def test_implausible_reads_only_the_head_of_each_log(self):
        data = self.bomb([f"l{i}.log" for i in range(12)], 40 * 1024 * 1024)
        why, peak = self.peak(lambda: pull.implausible(data, None))
        self.assertIn("12 of 12", why)  # still judged from the first 4 KiB
        self.assertLess(peak, 4 * 1024 * 1024, f"peak {peak} bytes: whole members were inflated")

    def test_findings_summary_is_capped(self):
        import io
        import zipfile
        import notify
        data = self.bomb(["summary.txt", "cpu/uname.txt"], 40 * 1024 * 1024)
        (text, uname), peak = self.peak(lambda: notify._summary(zipfile.ZipFile(io.BytesIO(data))))
        self.assertEqual(notify.MEMBER_MAX, len(text))
        self.assertEqual(notify.MEMBER_MAX, len(uname))
        self.assertLess(peak, 4 * 1024 * 1024, f"peak {peak} bytes: whole members were inflated")

    def test_devices_scan_summary_is_capped(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "2026-11-19", "findings-1")
            os.makedirs(p)
            data = self.bomb(["summary.txt"], 40 * 1024 * 1024)
            with open(os.path.join(p, "findings.zip"), "wb") as f:
                f.write(data)
            _, peak = self.peak(lambda: devices.scan({"phones": []}, [], d))
            self.assertLess(peak, 4 * 1024 * 1024, f"peak {peak} bytes: devices.scan inflated summary.txt whole")

    def test_encrypted_members_quarantined_without_aborting_collector(self):
        import io
        import struct
        import zipfile
        b = io.BytesIO()
        with zipfile.ZipFile(b, "w", zipfile.ZIP_STORED) as z:
            for i in range(10):
                z.writestr(f"l{i}.log", b"12:00:00 normal log line with spaces\n" * 2)
        raw = bytearray(b.getvalue())
        # Set the general-purpose bit 0 (encrypted) in both local file headers and central directory headers
        i = 0
        while True:
            j = raw.find(b"PK\x03\x04", i)
            if j < 0:
                break
            flags = struct.unpack_from("<H", raw, j + 6)[0] | 0x1
            struct.pack_into("<H", raw, j + 6, flags)
            i = j + 4
        i = 0
        while True:
            j = raw.find(b"PK\x01\x02", i)
            if j < 0:
                break
            flags = struct.unpack_from("<H", raw, j + 8)[0] | 0x1
            struct.pack_into("<H", raw, j + 8, flags)
            i = j + 4
        enc_zip = bytes(raw)
        # Verify Python's zipfile itself considers it encrypted on open()
        with zipfile.ZipFile(io.BytesIO(enc_zip)) as zchk:
            with self.assertRaises(RuntimeError):
                zchk.read("l0.log")
        why = pull.implausible(enc_zip, None)
        self.assertIn("encrypted", why)
        # End-to-end: encrypted report is quarantined to suspect/ and later records still collect
        rid1 = "enc-report-0001"
        rid2 = "good-report-0002"
        n1, n2 = f"report:2026-11-19T01:00:00Z:{rid1}", f"report:2026-11-19T02:00:00Z:{rid2}"
        logs1 = {"kind": "session", "name": "logs.zip", "full": False, "bytes": len(enc_zip), "sha256": hashlib.sha256(enc_zip).hexdigest(), "parts": 1}
        good_zip = b"PK" + b"a" * 64
        logs2 = {"kind": "session", "name": "report.json", "full": False, "bytes": len(good_zip), "sha256": hashlib.sha256(good_zip).hexdigest(), "parts": 1}
        svc = FakeService({
            n1: json.dumps(record(rid=rid1, receivedAt="2026-11-19T01:00:00Z", logs=logs1)).encode(),
            f"part:{rid1}:0": enc_zip,
            n2: json.dumps(record(rid=rid2, receivedAt="2026-11-19T02:00:00Z", logs=logs2)).encode(),
            f"part:{rid2}:0": good_zip,
        })
        with tempfile.TemporaryDirectory() as d:
            out1 = pull.collect(svc, n1, d, keep=False)
            out2 = pull.collect(svc, n2, d, keep=False)
            self.assertTrue(out1.startswith("suspect enc-report-0001"))
            self.assertTrue(out2.startswith("new good-report-0002"))
            # A suspect report is kept beside the inbox, but never counted in db/reports.jsonl
            with open(os.path.join(d, "db", "reports.jsonl")) as f:
                self.assertEqual([rid2], [json.loads(line)["reportId"] for line in f if line.strip()])
            # A10: archive named "report.json" must not be overwritten by metadata report.json
            folder2 = os.path.join(d, "inbox", "2026-11-19", rid2)
            with open(os.path.join(folder2, "logs.zip"), "rb") as f:
                self.assertEqual(good_zip, f.read())
            with open(os.path.join(folder2, "report.json")) as f:
                meta = json.load(f)
            self.assertEqual(rid2, meta["reportId"])


class DevicesTest(unittest.TestCase):
    @staticmethod
    def phone(pid, label, model, chip):
        return {"id": pid, "label": label, "model": model, "chip": chip,
                "systems": [{"image": "oxygenos16-cph2745", "label": "OxygenOS 16", "tested": False}]}

    def test_a_phone_sold_under_two_names_answers_to_either(self):
        self.assertEqual(["e55", "f55"], devices.triggers("Galaxy F55/E55"))
        self.assertEqual(["s24+", "s24 +", "s24plus", "s24 plus"], devices.triggers("Galaxy S24+"))

    def test_series_replies_cover_the_s22_and_name_the_chip_of_a_one_chip_phone(self):
        entries = devices.build({"phones": [
            self.phone("s-8450", "Galaxy S22", "SM-S901", "SM8450"),
            self.phone("s-plus-9945", "Galaxy S24+ (Exynos)", "SM-S926", "s5e9945"),
            self.phone("s-ultra-8650", "Galaxy S24 Ultra", "SM-S928", "SM8650"),
        ]}, {})
        cmds = devices.filters_grouped(entries)
        s22 = [c for c in cmds if "OneOS on Galaxy S22\n" in c]
        self.assertEqual(1, len(s22))
        self.assertTrue(s22[0].startswith("/filter (s22) "), s22[0][:40])
        s24 = "\n".join(cmds)
        self.assertIn("\nS24+ (SM-S926, Exynos): 🔲 OxygenOS 16", s24)
        self.assertIn("\nS24 Ultra: 🔲 OxygenOS 16", s24)

    def test_a_supported_phone_outside_every_series_stops_the_run(self):
        entries = devices.build({"phones": [self.phone("x", "Galaxy Note30", "SM-N999", "SM8650")]}, {})
        with self.assertRaises(AssertionError):
            devices.filters_grouped(entries)


class CompatTest(unittest.TestCase):
    def test_counts_by_version_phone_and_system(self):
        recs = [
            record(),
            record(rid="b-0001", checklist={"start": "home", "items": {"screen": "works", "wifi": "problem", "calls": "problem"}}),
            record(rid="c-0002", checklist={"start": "black", "items": {}}),
            record(rid="d-0003", app={"version": "0.4.28-s26", "versionCode": 45}, phone={"label": "Galaxy S26 Ultra"}),
            record(rid="e-0004", checklist=None),
            record(rid="f-0005", phone={"label": "<script>"}, imageName="| bad |"),
            # OneOS Probe: no session, an empty checklist; not counted.
            record(rid="g-0006", sessionId=None, phone={"label": "Galaxy Z Flip5"}, checklist={"start": None, "items": {"wifi": "not_tried"}}),
        ]
        md = compat.render(recs, today="2026-10-30")
        self.assertLess(md.index("## OneOS 0.4.29"), md.index("## OneOS 0.4.28"))
        row = next(l for l in md.splitlines() if l.startswith("| Galaxy S25 Ultra | Infinity-X 4.1 |"))
        cells = [c.strip() for c in row.strip("|").split("|")]
        self.assertEqual(cells[2:7], ["3", "⚠️ 2/3", "✅ 2/2", "⚠️ 1/2", "–"])
        self.assertEqual(cells[7], "❌ 0/2")
        self.assertIn("| Other phone | Other system |", md)
        self.assertNotIn("Galaxy Z Flip5", md)
        for private in ("calls drop", "@tester", "SM-S938B", "8aea312c", "<script>"):
            self.assertNotIn(private, md)

    def test_an_old_session_sent_from_a_newer_app_does_not_reorder_the_releases(self):
        recs = [
            record(rid="h-0007", app={"version": "0.4.74-s25", "versionCode": 100}),
            record(rid="i-0008", app={"version": "0.4.74-s25", "versionCode": 100},
                   sessionApp={"version": "0.4.71-s25", "versionCode": 97}),
            record(rid="j-0009", app={"version": "0.4.100", "versionCode": 130}),
            record(rid="k-0010", app={"version": "0.4.9", "versionCode": 20}),
        ]
        md = compat.render(recs, today="2026-11-10")
        order = [l[len("## OneOS "):] for l in md.splitlines() if l.startswith("## OneOS ")]
        self.assertEqual(["0.4.100", "0.4.74", "0.4.71", "0.4.9"], order)

    def test_no_reports(self):
        self.assertIn("No reports yet.", compat.render([], today="2026-10-30"))
        self.assertEqual("0.4.29", compat.version_of({"version": "0.4.29-fold"}))


if __name__ == "__main__":
    unittest.main()
