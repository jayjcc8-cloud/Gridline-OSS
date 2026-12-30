"""Check the two independent article approvals without database or image access."""

from copy import deepcopy
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from src import daily_png
from src.daily_png import confirm, make_draft, ready


ARCHIVE = "2026-12-29-first"
TEXTS = {
    "forecast": "【选日依据】同型日\n【负荷判断】午后回落\n【气象对照】气温下降\n【调整与风险】留意复工",
    "review": "【全天表现】高估\n【偏差定位】午间\n【气象偏差】实测低于预报\n【改进措施】核对选日",
}


class DailyPngApproval(TestCase):
    def setUp(self):
        self.draft = make_draft(ARCHIVE, TEXTS)
        self.articles = self.draft["articles"]
        self.ids = {kind: row["id"] for kind, row in self.articles.items()}

    def test_each_confirmation_binds_the_exact_text_and_both_are_required(self):
        self.assertEqual(self.draft["archive"], ARCHIVE)
        self.assertIs(ready(self.draft), False)
        for kind, text in TEXTS.items():
            self.assertRegex(self.ids[kind], r"^[0-9a-f]{64}$")
            self.assertEqual(self.articles[kind], dict(id=self.ids[kind], text=text, confirmed_at=None))
        confirm(self.draft, {"review": self.ids["review"]})
        stamp = self.articles["review"]["confirmed_at"]
        self.assertIsNotNone(datetime.fromisoformat(stamp).utcoffset())
        self.assertIsNone(self.articles["forecast"]["confirmed_at"])
        self.assertIs(ready(self.draft), False)
        confirm(self.draft, self.ids)
        self.assertIs(ready(self.draft), True)
        self.assertEqual(self.articles["review"]["confirmed_at"], stamp)

    def test_invalid_or_mixed_confirmations_never_partially_apply(self):
        before = deepcopy(self.draft)
        for ids in (None, [], {}, {"forecast": ""}, {"other": self.ids["review"]},
                    {"review": self.ids["forecast"]}, dict(self.ids, review="0" * 64),
                    dict(self.ids, other=self.ids["review"])):
            with self.subTest(ids=ids):
                with self.assertRaises(ValueError):
                    confirm(self.draft, ids)
                self.assertEqual(self.draft, before)

    def test_revision_resets_only_changed_article_and_rejects_old_id(self):
        confirm(self.draft, self.ids)
        self.assertEqual(make_draft(ARCHIVE, TEXTS, self.draft), self.draft)
        for changed, kept in (("forecast", "review"), ("review", "forecast")):
            with self.subTest(changed=changed):
                texts = {**TEXTS, changed: TEXTS[changed] + "。"}
                revised = make_draft(ARCHIVE, texts, self.draft)
                row = revised["articles"][changed]
                self.assertEqual(revised["articles"][kept], self.articles[kept])
                self.assertNotEqual(row["id"], self.ids[changed])
                self.assertIsNone(row["confirmed_at"])
                with self.assertRaises(ValueError):
                    confirm(revised, self.ids)
                self.assertIs(ready(revised), False)
                confirm(revised, {changed: row["id"]})
                self.assertIs(ready(revised), True)

    def test_concise_copy_is_bound_to_the_full_text_and_date(self):
        texts = {"forecast": "按近期同类日估算，预计午后负荷回落。", "review": "午间实绩比预期低，尚无证据判断原因。"}
        draft = make_draft(ARCHIVE, texts)
        self.assertEqual(daily_png._sections("review", texts["review"]), [{"label": "全天表现", "text": texts["review"]}])
        confirm(draft, {k: row["id"] for k, row in draft["articles"].items()})
        self.assertTrue(ready(draft))
        revised = make_draft(ARCHIVE, texts | {"review": texts["review"] + "\n午间偏差集中在两户。"}, draft)
        self.assertFalse(ready(revised))
        self.assertEqual(revised["articles"]["forecast"], draft["articles"]["forecast"])
        self.assertIsNone(revised["articles"]["review"]["confirmed_at"])
        for invalid in ("", "   ", "多" * 801, "【全天表现】未写完"):
            with self.subTest(invalid=invalid[:8]), self.assertRaises(ValueError):
                make_draft(ARCHIVE, texts | {"review": invalid})

    def test_identical_text_in_another_archive_needs_two_new_confirmations(self):
        confirm(self.draft, self.ids)
        other = make_draft("2026-12-29-second", TEXTS, self.draft)
        for kind, row in other["articles"].items():
            self.assertNotEqual(row["id"], self.ids[kind])
            self.assertIsNone(row["confirmed_at"])
        with self.assertRaises(ValueError):
            confirm(other, self.ids)
        self.assertIs(ready(other), False)

    def test_incomplete_text_and_post_confirmation_edits_are_rejected(self):
        for texts in ({"review": TEXTS["review"]}, dict(TEXTS, forecast=TEXTS["forecast"].split("\n")[0]),
                      dict(TEXTS, review=TEXTS["review"].replace("核对选日", ""))):
            with self.subTest(texts=texts), self.assertRaises(ValueError):
                make_draft(ARCHIVE, texts)
        confirm(self.draft, self.ids)
        self.articles["review"]["text"] += "。"
        with self.assertRaises(ValueError):
            ready(self.draft)


class ReferenceUsage(TestCase):
    def test_count_each_date_once_per_user_and_average_only_segmented_hours(self):
        a, b, c = "2026-11-29", "2026-12-06", "2026-12-13"
        plans = [{a: 1, c: 0}, {a: 1}, {b: 1}, {b: 1}, {b: 1}]
        usage = daily_png._reference_usage([(plans, [c]), ([{b: 1}] * 5, []), ([], [a, a, c])])
        self.assertEqual(usage["users"], {a: 2, b: 2, c: 1})
        self.assertEqual(usage["weighted_users"], 2)
        self.assertEqual(usage["weights"], {a: 10 / 48, b: 38 / 48})

    def test_incomplete_or_unnormalized_weights_are_rejected(self):
        for plans in ([{"a": 1}] * 4 + [{}], [{"a": 0.9}] * 5, [{"a": 1.2, "b": -0.2}] * 5,
                      [{"a": 0.5}] + [{"a": 1}] * 3 + [{"a": 1.5}]):
            with self.subTest(plans=plans), self.assertRaisesRegex(ValueError, "权重"):
                daily_png._reference_usage([(plans, ["b"])])

    def test_review_excludes_unscored_and_forced_zero_but_keeps_measured_zero(self):
        report = dict(method="workbench", method_version=daily_png.pool.VERSION, settled=dict(users=5))
        statuses = dict(active="zero", base="complete", filled="complete", forced="zero",
                        monthly="complete", missing="absent", outside="complete")
        arrival = dict(users=[dict(user_code=k, status=v) for k, v in statuses.items()])
        batch = dict(zeroed={"forced": []}, month_absent=["monthly"], reference_dates=["a"],
                     sample_fallbacks={"filled": ["b"]}, details={
                         "active": dict(pool=[{"a": 0.75, "c": 0.25}] * 5),
                         "base": dict(pool=[{}] * 5), "filled": dict(pool=[{}] * 5)})
        with patch.object(daily_png.daily_forecasts, "_algorithm_batch",
                          return_value=(batch, set(statuses) - {"outside"})):
            self.assertEqual(daily_png._review_usage(report, arrival), dict(
                users={"a": 2, "b": 1, "c": 1}, weighted_users=1, weights={"a": 0.75, "c": 0.25}))
            with self.assertRaisesRegex(ValueError, "复盘范围不一致"):
                daily_png._review_usage(dict(report, settled=dict(users=6)), arrival)

    def test_review_does_not_guess_unrecoverable_dates(self):
        report = dict(method="workbench", method_version=daily_png.pool.VERSION, settled=dict(users=1))
        arrival = dict(users=[dict(user_code="u", status="complete")])
        batch = dict(zeroed={}, month_absent=[], reference_dates=["a", "b"],
                     sample_fallbacks={}, details={"u": dict(pool=[{}] * 5)})
        for changes in (dict(sample_fallbacks={"u": ["c"]}), dict(details={}),
                        dict(january_references={"u": {"mode": "monthly"}})):
            with self.subTest(changes=changes), patch.object(
                    daily_png.daily_forecasts, "_algorithm_batch", return_value=(dict(batch, **changes), {"u"})):
                self.assertIsNone(daily_png._review_usage(report, arrival))


class ArchivedReports(TestCase):
    def test_legacy_hourly_comparison_still_requires_exact_bytes_for_both_reports(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        target = dict(market="hainan", portfolio="测试", delivery_date="2026-12-29",
                      cutoff="2026-12-28T10:00:00+08:00", candidate_id="FC_test")
        forecast = dict(market="hainan", method="test",
                        reference_source={"origin": {"user_hourly_batches": {"2026-12-22": 17}}})
        review = {"weather": {"references": []}}
        self.enterContext(patch.object(daily_png.daily, "hainan_connection", return_value="dbname=test"))
        self.enterContext(patch.object(daily_png.daily, "recheck", return_value={"status": "gaps", "errors": []}))
        self.enterContext(patch.object(daily_png.daily_forecasts, "day_ahead", return_value=forecast))
        self.enterContext(patch.object(daily_png.daily_archive, "read", return_value={}))
        self.enterContext(patch.object(daily_png.daily_forecasts, "forecast_report", return_value=({}, "新对照")))
        self.enterContext(patch.object(daily_png.daily, "frozen_review", return_value=(review, "复盘")))
        self.enterContext(patch.object(daily_png, "_review_usage", return_value=None))
        legacy = self.enterContext(patch.object(daily_png.daily_forecasts, "legacy_comparison",
                                                return_value=({"legacy": True}, "旧对照")))
        (root / "review.csv").write_text("复盘", encoding="utf-8-sig")
        (root / "forecast.csv").write_text("新对照", encoding="utf-8-sig")
        self.assertEqual(daily_png._reports(root, target)["forecast"], {})
        legacy.assert_not_called()
        (root / "forecast.csv").write_text("旧对照", encoding="utf-8-sig")
        self.assertTrue(daily_png._reports(root, target)["forecast"]["legacy"])
        for name in ("review.csv", "forecast.csv"):
            (root / name).write_text("已更改", encoding="utf-8-sig")
            with self.assertRaisesRegex(ValueError, "归档不一致"):
                daily_png._reports(root, target)
            (root / name).write_text("复盘" if name == "review.csv" else "旧对照", encoding="utf-8-sig")


class ReportPublication(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.object(daily_png, "HOME", self.root))
        self.enterContext(patch.object(daily_png, "check_write_paths"))
        self.enterContext(patch.object(daily_png, "_sources", return_value={
            "delivery_date": "2030-01-02", "review_date": "2029-12-31"}))
        self.reports = self.enterContext(patch.object(daily_png, "_reports"))
        self.render = self.enterContext(patch.object(daily_png, "_render"))
        draft = daily_png.run("draft", ARCHIVE, TEXTS)
        self.ids = {kind: row["id"] for kind, row in draft["articles"].items()}

    def test_pending_and_partial_approval_never_open_the_database_or_browser(self):
        for ids in (None, {"forecast": self.ids["forecast"]}):
            if ids:
                progress = daily_png.run("confirm", ARCHIVE, ids)
                self.assertEqual(progress["pending"], ["review"])
            with self.assertRaisesRegex(ValueError, "尚未全部确认"):
                daily_png.run("render", ARCHIVE)
        self.reports.assert_not_called()
        self.render.assert_not_called()
        self.assertFalse(list(self.root.rglob("*.png")))

    def test_preview_publishes_both_marked_images_without_changing_pending_articles(self):
        images = {"海南预测日报_2030-01-02_待审预览.png": b"forecast",
                  "海南复盘日报_2029-12-31_待审预览.png": b"review"}
        path = self.root / ARCHIVE / "analysis.json"
        original = path.read_bytes()
        pending = daily_png.run("status", ARCHIVE)
        self.assertCountEqual(pending["pending"], ["forecast", "review"])

        def render(directory, reports, draft, *, preview=False):
            self.assertIs(preview, True)
            self.assertEqual(draft["articles"], pending["articles"])
            for name, content in images.items():
                (directory / name).write_bytes(content)

        self.render.side_effect = render
        result = daily_png.run("preview", ARCHIVE)
        self.assertNotIn("png", result)
        paths = [Path(item) for item in result["preview_png"]]
        self.assertCountEqual([item.name for item in paths], images)
        self.assertEqual({item.name: item.read_bytes() for item in paths}, images)
        self.assertEqual(result, dict(pending, preview_png=result["preview_png"]))
        self.assertEqual(path.read_bytes(), original)
        with self.assertRaisesRegex(ValueError, "尚未全部确认"):
            daily_png.run("render", ARCHIVE)
        self.assertEqual(daily_png.run("status", ARCHIVE), pending)
        self.assertEqual(path.read_bytes(), original)
        self.reports.assert_called_once()
        self.render.assert_called_once()
        self.assertCountEqual(self.root.rglob("*.png"), paths)

    def test_new_layout_preserves_old_preview_without_approving_either_article(self):
        def render(directory, reports, draft, *, preview=False):
            self.assertTrue(preview)
            for name in ("海南预测日报_2030-01-02_待审预览.png", "海南复盘日报_2029-12-31_待审预览.png"):
                (directory / name).write_bytes(daily_png.LAYOUT.encode())

        self.render.side_effect = render
        with patch.object(daily_png, "LAYOUT", "previous"):
            old = daily_png.run("preview", ARCHIVE)["preview_png"]
        current = daily_png.run("preview", ARCHIVE)
        self.assertEqual(daily_png.run("preview", ARCHIVE), current)
        self.assertCountEqual(current["pending"], ["forecast", "review"])
        self.assertEqual(len(old), 2)
        for before, after in zip(map(Path, old), map(Path, current["preview_png"]), strict=True):
            self.assertNotEqual(before.parent, after.parent)
            self.assertEqual(before.read_bytes(), b"previous")
            self.assertEqual(after.read_bytes(), daily_png.LAYOUT.encode())
        with self.assertRaisesRegex(ValueError, "尚未全部确认"):
            daily_png.run("render", ARCHIVE)
        self.assertEqual(self.render.call_count, 2)
        self.assertEqual(self.reports.call_count, 2)

    def test_retry_after_second_image_failure_does_not_ask_again_or_overwrite(self):
        def render(directory, reports, draft, *, preview=False):
            self.assertIs(preview, False)
            (directory / "海南预测日报_2030-01-02.png").write_bytes(b"test1")
            if self.render.call_count == 1:
                raise TimeoutError
            (directory / "海南复盘日报_2029-12-31.png").write_bytes(b"test2")

        self.render.side_effect = render
        with self.assertRaises(TimeoutError):
            daily_png.run("confirm", ARCHIVE, self.ids)
        self.assertFalse(list(self.root.rglob("*.png")))
        self.assertEqual(daily_png.run("status", ARCHIVE)["pending"], [])
        result = daily_png.run("render", ARCHIVE)
        self.assertEqual(len(result["png"]), 2)
        self.assertEqual(daily_png.run("confirm", ARCHIVE, self.ids), result)
        self.assertEqual(self.render.call_count, 2)
        Path(result["png"][0]).write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "拒绝覆盖"):
            daily_png.run("render", ARCHIVE)
        self.assertEqual(self.render.call_count, 2)
