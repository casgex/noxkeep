import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import (
        QApplication,
        QCheckBox,
        QLabel,
        QPushButton,
        QProgressBar,
        QTreeWidget,
        QListWidget,
        QWidget,
    )
except ImportError as exc:
    import unittest

    raise unittest.SkipTest("PySide6 is missing") from exc

import unittest
from pathlib import Path

from cloudvault.control import Progress
from cloudvault.gui.transfer import (
    ProgressPage,
    RestorePage,
    ResultPage,
    UploadPage,
)

app = QApplication.instance() or QApplication([])


def widget(page, cls, name):
    """Return the named child widget, or fail the test."""
    found = page.findChild(cls, name)
    assert found is not None, f"missing {cls.__name__} {name}"
    return found


def progress(step="sending", path="/v/a.bin", **overrides):
    """Return a Progress, overriding only the given fields."""
    values = dict(file_done=0, file_total=0, files_done=0,
                  files_total=0, bytes_done=0, bytes_total=0)
    values.update(overrides)
    return Progress(step, path, **values)


class UploadPageTests(unittest.TestCase):
    def setUp(self):
        self.page = UploadPage({"report.txt"})
        self.page.show()

    def tearDown(self):
        self.page.close()

    def view(self):
        return widget(self.page, QTreeWidget, "sourcesView")

    def test_empty_start_and_remove_disabled(self):
        self.assertFalse(
            widget(self.page, QPushButton, "startButton").isEnabled()
        )
        self.assertFalse(
            widget(self.page, QPushButton, "removeButton").isEnabled()
        )
        self.assertFalse(
            widget(self.page, QCheckBox, "againBox").isChecked()
        )

    def test_existing_and_new_marking(self):
        self.page.add_sources(
            [Path("/a/report.txt"), Path("/a/other.txt")])
        self.assertEqual(self.view().topLevelItemCount(), 2)
        self.assertEqual(
            self.view().topLevelItem(0).text(1),
            'replaces or updates "report.txt"',
        )
        self.assertEqual(self.view().topLevelItem(1).text(1), "new")
        self.assertTrue(
            widget(self.page, QPushButton, "startButton").isEnabled()
        )
        self.assertEqual(
            self.page.sources(),
            [Path("/a/report.txt"), Path("/a/other.txt")],
        )

    def test_duplicate_name_refused_with_error(self):
        self.page.add_sources(
            [Path("/a/report.txt"), Path("/b/report.txt")])
        self.assertFalse(
            widget(self.page, QPushButton, "startButton").isEnabled()
        )
        banner = widget(self.page, QWidget, "errorBanner")
        self.assertFalse(banner.isHidden())
        self.assertEqual(
            banner.text(),
            'Two entries are called "report.txt". '
            "Upload them one after the other.",
        )

    def test_same_path_not_added_twice_and_remove(self):
        self.page.add_sources([Path("/a/x.txt"), Path("/a/x.txt")])
        self.assertEqual(self.page.sources(), [Path("/a/x.txt")])
        self.assertEqual(self.view().topLevelItemCount(), 1)
        self.view().setCurrentItem(self.view().topLevelItem(0))
        widget(self.page, QPushButton, "removeButton").click()
        self.assertEqual(self.page.sources(), [])
        self.assertFalse(
            widget(self.page, QPushButton, "removeButton").isEnabled()
        )

    def test_start_wanted_and_back(self):
        self.page.add_sources([Path("/a/x.txt")])
        widget(self.page, QCheckBox, "againBox").setChecked(True)
        got = []
        self.page.start_wanted.connect(lambda *a: got.append(a))
        back = []
        self.page.back_wanted.connect(lambda *a: back.append(a))
        widget(self.page, QPushButton, "startButton").click()
        widget(self.page, QPushButton, "backButton").click()
        self.assertEqual(got, [([Path("/a/x.txt")], True)])
        self.assertEqual(back, [()])

    def test_dots_are_resolved(self):
        """".." must not hide which folder is replaced."""
        page = UploadPage({"usr"})
        page.add_sources([Path("/usr/lib/.."), Path("/usr/bin/../lib")])
        self.assertEqual(page.sources(), [Path("/usr"), Path("/usr/lib")])
        view = widget(page, QTreeWidget, "sourcesView")
        self.assertIn('"usr"', view.topLevelItem(0).text(1))

    def test_changed_names_from_a_dialog_are_refused(self):
        self.page._files_picked(["/a/pay\ufffd.txt", "/a/good"])
        self.assertEqual(self.page.sources(), [Path("/a/good")])
        self.assertIn(
            "Drag that file",
            widget(self.page, QWidget, "errorBanner").text(),
        )

    def test_escaped_name_but_real_source_and_error(self):
        self.page.add_sources([Path("/a/bad\udcff.txt")])
        self.assertIn("\\udcff",
                      self.view().topLevelItem(0).text(0))
        self.assertEqual(self.page.sources(),
                         [Path("/a/bad\udcff.txt")])
        self.page.show_error("already\\x0aescaped")
        self.assertEqual(
            widget(self.page, QWidget, "errorBanner").text(),
            "already\\x0aescaped",
        )


class RestorePageTests(unittest.TestCase):
    def test_everything_and_no_destination(self):
        page = RestorePage(None, "12 files, 3.4 GiB")
        try:
            page.show()
            self.assertEqual(
                widget(page, QLabel, "whatLabel").text(),
                "Everything in the vault",
            )
            self.assertEqual(
                widget(page, QLabel, "countLabel").text(),
                "12 files, 3.4 GiB",
            )
            self.assertEqual(
                widget(page, QWidget, "destinationLabel").text(),
                "No folder chosen yet",
            )
            self.assertFalse(
                widget(page, QPushButton, "startButton").isEnabled()
            )
        finally:
            page.close()

    def test_list_truncated_to_five(self):
        paths = [f"dir/file{i}.txt" for i in range(6)]
        page = RestorePage(paths, "6 files, 1 KiB")
        try:
            page.show()
            self.assertEqual(
                widget(page, QLabel, "whatLabel").text(),
                "\n".join(paths[:5]) + "\nand 1 more",
            )
        finally:
            page.close()

    def test_set_destination_enables_and_start_sends(self):
        page = RestorePage(["a.txt"], "1 file, 5 B")
        try:
            page.show()
            got = []
            page.start_wanted.connect(lambda *a: got.append(a))
            page.set_destination(Path("/dest<dir>"))
            self.assertEqual(
                widget(page, QWidget, "destinationLabel").text(),
                "To: /dest<dir>",
            )
            widget(page, QCheckBox, "overwriteBox").setChecked(True)
            widget(page, QPushButton, "startButton").click()
            self.assertEqual(
                got, [(["a.txt"], Path("/dest<dir>"), True)])
        finally:
            page.close()

    def test_overwrite_warning_and_error_and_back(self):
        page = RestorePage(None, "1 file, 5 B")
        try:
            page.show()
            banner = widget(page, QWidget, "warningBanner")
            self.assertTrue(banner.isHidden())
            widget(page, QCheckBox, "overwriteBox").setChecked(True)
            self.assertFalse(banner.isHidden())
            self.assertEqual(
                banner.text(),
                "Files with the same name in this folder "
                "will be lost.",
            )
            widget(page, QCheckBox, "overwriteBox").setChecked(False)
            self.assertTrue(banner.isHidden())
            page.show_error("already\\x0aescaped")
            self.assertEqual(
                widget(page, QWidget, "errorBanner").text(),
                "already\\x0aescaped",
            )
            got = []
            page.back_wanted.connect(lambda *a: got.append(a))
            widget(page, QPushButton, "backButton").click()
            self.assertEqual(got, [()])
        finally:
            page.close()


    def test_changed_folder_from_a_dialog_is_refused(self):
        page = RestorePage(None, "1 file, 5 B")
        got = []
        page.start_wanted.connect(lambda *a: got.append(a))
        page._folder_picked("/a/out\ufffd")
        banner = widget(page, QWidget, "errorBanner")
        self.assertFalse(banner.isHidden())
        start = widget(page, QPushButton, "startButton")
        self.assertFalse(start.isEnabled())
        page._folder_picked("/a/out")
        self.assertTrue(banner.isHidden())
        start.click()
        self.assertEqual(got, [(None, Path("/a/out"), False)])


class ProgressPageTests(unittest.TestCase):
    def setUp(self):
        self.page = ProgressPage("Uploading")
        self.page.show()
        self.bar = widget(self.page, QProgressBar, "bar")

    def tearDown(self):
        self.page.close()

    def test_huge_bytes_and_amount_label(self):
        self.page.show_progress(progress(
            files_done=3, files_total=12,
            bytes_done=2 ** 40, bytes_total=2 ** 41))
        self.assertEqual(self.bar.minimum(), 0)
        self.assertEqual(self.bar.maximum(), 1000)
        self.assertEqual(self.bar.value(), 500)
        self.assertEqual(
            widget(self.page, QLabel, "stepLabel").text(), "Sending"
        )
        self.page.show_progress(progress(
            files_done=3, files_total=12,
            bytes_done=1258291, bytes_total=3650727936))
        self.assertEqual(
            widget(self.page, QLabel, "amountLabel").text(),
            "3 of 12 files, 1.2 MiB of 3.4 GiB",
        )

    def test_files_only_bar_and_busy(self):
        self.page.show_progress(progress(
            files_done=3, files_total=12, bytes_total=0))
        self.assertEqual(self.bar.maximum(), 1000)
        self.assertEqual(self.bar.value(), 250)
        self.page.show_progress(progress())
        self.assertEqual(self.bar.maximum(), 0)
        self.assertEqual(
            widget(self.page, QLabel, "amountLabel").text(), ""
        )

    def test_deleting_old_versions_can_be_stopped(self):
        skip = widget(self.page, QPushButton, "skipButton")
        for total, hidden in ((0, True), (4, False)):
            self.page.show_progress(
                progress(step="finishing", file_total=total)
            )
            self.assertEqual(skip.isHidden(), hidden)

    def test_finishing_and_cleaning_up_states(self):
        self.page.show_progress(progress(
            step="finishing", file_done=1, file_total=4,
            files_done=1, files_total=2,
            bytes_done=2 ** 40, bytes_total=2 ** 41))
        self.assertEqual(self.bar.value(), 250)
        self.assertFalse(
            widget(self.page, QPushButton, "cancelButton").isEnabled()
        )
        self.assertFalse(
            widget(self.page, QPushButton, "skipButton").isHidden()
        )
        self.page.show_progress(progress(
            step="cleaning up", file_done=2, file_total=4))
        self.assertFalse(
            widget(self.page, QPushButton, "skipButton").isHidden()
        )
        self.assertTrue(
            widget(self.page, QPushButton, "cancelButton").isHidden()
        )
        self.assertEqual(self.bar.value(), 500)
        self.page.show_progress(progress(step="cleaning up"))
        self.assertEqual(self.bar.maximum(), 0)

    def test_cancel_and_skip_signals_and_cancelling(self):
        cancel = []
        self.page.cancel_wanted.connect(lambda *a: cancel.append(a))
        skip = []
        self.page.skip_wanted.connect(lambda *a: skip.append(a))
        widget(self.page, QPushButton, "cancelButton").click()
        self.page.show_progress(progress(step="cleaning up"))
        widget(self.page, QPushButton, "skipButton").click()
        self.assertEqual(cancel, [()])
        self.assertEqual(skip, [()])
        self.page.set_cancelling()
        self.assertFalse(
            widget(self.page, QPushButton, "cancelButton").isEnabled()
        )
        self.assertEqual(
            widget(self.page, QLabel, "stepLabel").text(), "Cancelling…"
        )
        self.page.show_progress(progress(step="sending"))
        self.assertEqual(
            widget(self.page, QLabel, "stepLabel").text(), "Cancelling…"
        )
        self.page.show_progress(progress(step="cleaning up"))
        self.assertEqual(
            widget(self.page, QLabel, "stepLabel").text(), "Cleaning up"
        )

    def test_too_late_and_escaped_path(self):
        self.page.show_progress(progress(path="<b>bad</b>\nnext"))
        path_label = widget(self.page, QWidget, "pathLabel")
        self.assertIn("\\x0a", path_label.text())
        self.assertEqual(path_label.textFormat(),
                         Qt.TextFormat.PlainText)
        self.page.set_too_late()
        button = widget(self.page, QPushButton, "cancelButton")
        self.assertFalse(button.isEnabled())
        self.assertEqual(button.text(), "Too late to cancel")


class ResultPageTests(unittest.TestCase):
    def test_no_problem_no_details_and_done(self):
        page = ResultPage("Done", "2 uploaded")
        try:
            page.show()
            self.assertTrue(
                widget(page, QWidget, "problemBanner").isHidden())
            self.assertTrue(
                widget(page, QListWidget, "detailsList").isHidden())
            self.assertTrue(
                widget(page, QPushButton, "doneButton").isDefault())
            got = []
            page.done_wanted.connect(lambda *a: got.append(a))
            widget(page, QPushButton, "doneButton").click()
            self.assertEqual(got, [()])
        finally:
            page.close()

    def test_problem_and_details_kept_as_escaped(self):
        page = ResultPage("Done", "1 failed", "&lt;b&gt;bad&lt;/b&gt;",
                          ["&lt;x&gt; first", "second"])
        try:
            page.show()
            self.assertFalse(
                widget(page, QWidget, "problemBanner").isHidden())
            self.assertEqual(
                widget(page, QWidget, "problemBanner").text(),
                "&lt;b&gt;bad&lt;/b&gt;",
            )
            rows = widget(page, QListWidget, "detailsList")
            self.assertFalse(rows.isHidden())
            self.assertEqual(rows.count(), 2)
            self.assertEqual(rows.item(0).text(), "&lt;x&gt; first")
        finally:
            page.close()

    def test_more_than_1000_details(self):
        details = [f"detail {i}" for i in range(1001)]
        page = ResultPage("Done", "ok", details=details)
        try:
            page.show()
            rows = widget(page, QListWidget, "detailsList")
            self.assertEqual(rows.count(), 1001)
            self.assertEqual(rows.item(999).text(), "detail 999")
            self.assertEqual(rows.item(1000).text(), "and 1 more")
        finally:
            page.close()

    def test_exactly_1000_details_no_more_row(self):
        details = [f"detail {i}" for i in range(1000)]
        page = ResultPage("Done", "ok", details=details)
        try:
            page.show()
            rows = widget(page, QListWidget, "detailsList")
            self.assertEqual(rows.count(), 1000)
            self.assertEqual(rows.item(999).text(), "detail 999")
        finally:
            page.close()


if __name__ == "__main__":
    unittest.main()
