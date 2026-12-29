import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

try:
    from PySide6.QtCore import QModelIndex, Qt, qInstallMessageHandler
    from PySide6.QtGui import Qt as GuiQt, QTextDocument
    from PySide6.QtTest import QAbstractItemModelTester, QTest
    from PySide6.QtWidgets import (
        QApplication,
        QPushButton,
        QStyle,
        QStyleOptionViewItem,
        QTreeView,
    )
except ImportError as exc:
    import unittest

    raise unittest.SkipTest("PySide6 is missing") from exc

import unittest

from noxkeep.gui import theme
from noxkeep.gui.importing import ImportPage, OfferPage
from noxkeep.source import CloudFile, CloudListing

app = QApplication.instance() or QApplication([])

ON = Qt.CheckState.Checked
OFF = Qt.CheckState.Unchecked
SOME = Qt.CheckState.PartiallyChecked
ROLE = Qt.ItemDataRole.CheckStateRole


def listing(paths, folders=(), free=None, size=10):
    """Return a listing of files of ``size`` bytes at ``paths``."""
    files = [CloudFile(path, size, 0) for path in paths]
    return CloudListing(files, list(folders), free)


class OfferPageTests(unittest.TestCase):
    def test_buttons(self):
        page = OfferPage()
        said = []
        page.import_wanted.connect(lambda: said.append("import"))
        page.later_wanted.connect(lambda: said.append("later"))
        bring = page.findChild(QPushButton, "importButton")
        self.assertTrue(bring.isDefault())
        page.show()
        page.activateWindow()
        app.processEvents()
        self.assertIs(app.focusWidget(), bring)
        self.addCleanup(page.close)
        bring.click()
        page.findChild(QPushButton, "laterButton").click()
        self.assertEqual(said, ["import", "later"])


class ImportPageTests(unittest.TestCase):
    def make(self, data):
        page = ImportPage(data)
        page.resize(640, 480)
        page.show()
        page.activateWindow()
        app.processEvents()
        self.addCleanup(page.close)
        self.view = page.findChild(QTreeView, "cloudView")
        self.model = self.view.model()
        self.sent = []
        page.start_wanted.connect(
            lambda files, folders: self.sent.append(
                ([file.path for file in files], folders)
            )
        )
        return page

    @classmethod
    def setUpClass(cls):
        cls.old = app.styleSheet(), app.palette()
        theme.use(app)

    @classmethod
    def tearDownClass(cls):
        app.setStyleSheet(cls.old[0])
        app.setPalette(cls.old[1])

    def find(self, *names):
        """Return the index of the row with these names, from the top."""
        index = QModelIndex()
        for name in names:
            index = next(
                self.model.index(row, 0, index)
                for row in range(self.model.rowCount(index))
                if self.model.index(row, 0, index).data() == name
            )
        return index

    def names(self, parent=QModelIndex()):
        return [
            self.model.index(row, 0, parent).data()
            for row in range(self.model.rowCount(parent))
        ]

    def state(self, *names):
        return Qt.CheckState(self.find(*names).data(ROLE))

    def box(self, index):
        """Return the middle of the box of ``index``."""
        self.view.scrollTo(index)
        option = QStyleOptionViewItem()
        self.view.initViewItemOption(option)
        option.rect = self.view.visualRect(index)
        option.features |= (
            QStyleOptionViewItem.ViewItemFeature.HasCheckIndicator
        )
        return self.view.style().subElementRect(
            QStyle.SubElement.SE_ItemViewItemCheckIndicator,
            option, self.view,
        ).center()

    def click(self, *names):
        QTest.mouseClick(
            self.view.viewport(), Qt.MouseButton.LeftButton,
            pos=self.box(self.find(*names)),
        )

    def test_click_and_states(self):
        page = self.make(listing(
            ["a/b/one", "a/two", "three"], ["a", "a/b", "e"]
        ))
        self.view.expandAll()
        self.click("a", "b", "one")
        self.assertEqual(self.state("a", "b", "one"), OFF)
        self.assertEqual(self.state("a", "b"), OFF)
        self.assertEqual(self.state("a"), SOME)
        self.assertEqual(page.amountLabel.text(),
                         "2 files (20 B) and 1 empty folder")
        self.click("a")
        self.assertEqual(self.state("a"), ON)
        self.assertEqual(self.state("a", "b", "one"), ON)
        self.click("a")
        self.assertEqual(self.state("a", "two"), OFF)
        page.startButton.click()
        self.assertEqual(self.sent, [(["three"], ["e"])])
        self.click("e")
        self.click("three")
        self.assertFalse(page.startButton.isEnabled())
        self.click("e")
        self.assertTrue(page.startButton.isEnabled())

    def test_everything_box(self):
        page = self.make(listing(["a/one", "a/two", "three"], ["a"]))
        box = page.allBox
        self.assertEqual(box.objectName(), "allBox")
        self.assertEqual(box.checkState(), ON)
        box.click()
        self.assertEqual(box.checkState(), OFF)
        self.assertEqual(self.state("three"), OFF)
        self.assertEqual(self.state("a"), OFF)
        self.assertFalse(page.startButton.isEnabled())
        self.model.toggle(self.find("three"))
        self.assertEqual(box.checkState(), SOME)
        box.click()
        self.assertEqual(box.checkState(), ON)
        self.assertEqual(page.amountLabel.text(), "3 files (30 B)")
        QTest.keyClick(box, Qt.Key.Key_Space)
        self.assertEqual(box.checkState(), OFF)
        QTest.keyClick(box, Qt.Key.Key_Space)
        self.assertEqual(box.checkState(), ON)
        self.model.toggle(self.find("a"))
        self.model.toggle(self.find("three"))
        self.assertEqual(box.checkState(), OFF)

    def test_space_bar_in_both_columns_and_focus(self):
        page = self.make(listing(["x"]))
        self.assertIs(app.focusWidget(), self.view)
        QTest.keyClick(self.view, Qt.Key.Key_Space)
        self.assertEqual(self.state("x"), OFF)
        self.view.setCurrentIndex(self.find("x").siblingAtColumn(1))
        QTest.keyClick(self.view, Qt.Key.Key_Space)
        self.assertEqual(self.state("x"), ON)
        QTest.keyClick(self.view, Qt.Key.Key_Tab)
        self.assertIs(app.focusWidget(), page.backButton)
        QTest.keyClick(page.backButton, Qt.Key.Key_Tab)
        self.assertIs(app.focusWidget(), page.startButton)
        self.assertTrue(page.startButton.isDefault())

    def test_model_rules(self):
        self.make(listing(["a/b/one", "a/two", "three"], ["a", "a/b", "e"]))
        tester = QAbstractItemModelTester(
            self.model,
            QAbstractItemModelTester.FailureReportingMode.Warning,
        )
        messages = []
        old = qInstallMessageHandler(
            lambda _kind, _context, text: messages.append(text)
        )
        try:
            self.view.expandAll()
            self.model.toggle(self.find("a", "b", "one"))
            self.model.toggle(self.find("a"))
            app.processEvents()
        finally:
            qInstallMessageHandler(old)
        self.assertIsNotNone(tester)
        self.assertEqual([m for m in messages if "FAIL" in m], [])

    def test_odd_listings_lose_nothing(self):
        paths = ["gone/deep/f", "x", "x/inside", "twice", "twice"]
        page = self.make(listing(paths, ["x", "x"]))
        self.assertEqual(self.names(), ["gone", "x", "twice", "twice", "x"])
        self.assertEqual(self.names(self.find("gone", "deep")), ["f"])
        page.startButton.click()
        self.assertEqual(self.sent, [(paths, [])])

    def test_full_name_as_tool_tip(self):
        name = "n" * 200 + "<b>\n"
        self.make(listing([name]))
        self.assertEqual(
            self.model.index(0, 0).data(Qt.ItemDataRole.ToolTipRole),
            f"<qt>{'n' * 200}&lt;b&gt;\\x0a</qt>",
        )

    def test_names_are_escaped(self):
        self.make(listing(["<b>a\nb\u202ec"]))
        self.assertEqual(self.names(), ["<b>a\\x0ab\\u202ec"])

    def test_unknown_size_and_free_space(self):
        data = CloudListing(
            [CloudFile("d/u", -1, 0), CloudFile("d/k", 2048, 0)], [], 1000
        )
        page = self.make(data)
        self.assertEqual(self.find("d").siblingAtColumn(1).data(), "2.0 KiB")
        self.assertEqual(
            self.find("d", "u").siblingAtColumn(1).data(), ""
        )
        self.assertEqual(page.amountLabel.text(), "2 files (2.0 KiB)")
        self.assertEqual(page.warningBanner.text(),
                         "Your cloud has only 1000 B free.")
        self.model.toggle(self.find("d", "k"))
        self.assertTrue(page.warningBanner.isHidden())

    def test_locked_folders_are_named(self):
        def shown(names, files=("a",)):
            page = self.page = self.make(
                CloudListing([CloudFile(f, 1, 0) for f in files], [], None,
                             names)
            )
            self.assertEqual(
                page.unreadableBanner.isVisible(), bool(names)
            )
            return page.unreadableBanner.text()

        self.assertEqual(shown([]), "")
        text = "Locked by your cloud, so left out: "
        self.assertEqual(shown(["Tresor"], ()), text + "Tresor")
        self.assertEqual(self.page.emptyLabel.text(),
                         "There is nothing to import.")
        self.assertTrue(self.page.emptyLabel.isVisible())
        self.assertFalse(self.page.startButton.isEnabled())
        self.assertEqual(
            shown(["a\nb", "<b>", "c", "d", "e"]),
            text + "a\\x0ab, <b>, c and 2 more",
        )

    def test_files_without_office_format_are_named(self):
        def shown(names, files=("a",)):
            page = self.page = self.make(
                CloudListing([CloudFile(f, 1, 0) for f in files], [], None,
                             unsupported=names)
            )
            self.assertEqual(
                page.unsupportedBanner.isVisible(), bool(names)
            )
            self.assertTrue(page.unreadableBanner.isHidden())
            return page.unsupportedBanner.text()

        self.assertEqual(shown([]), "")
        self.assertEqual(self.page.unsupportedBanner.toolTip(), "")
        text = "No Office format, so left out: "
        self.assertEqual(shown(["Form"], ()), text + "Form")
        self.assertEqual(self.page.emptyLabel.text(),
                         "There is nothing to import.")
        self.assertEqual(
            shown(["a\nb", "<b>", "c", "d", "e", "f", "g"]),
            text + "a\\x0ab, <b>, c and 4 more",
        )

    def test_all_names_that_are_left_out_are_in_the_tool_tip(self):
        names = ["<b>x</b>", "a\nb", "&lt;", "<img src='x'>"]
        shown = ["<b>x</b>", "a\\x0ab", "&lt;", "<img src='x'>"]
        many = [f"n{number}" for number in range(62)]
        for given, expected in (
            (names, shown),
            (many[:50], many[:50]),
            (many, [*many[:50], "and 12 more"]),
        ):
            page = self.make(CloudListing(
                [], [], None, unreadable=given, unsupported=given
            ))
            for banner in (page.unreadableBanner, page.unsupportedBanner):
                # What Qt shows for it.
                document = QTextDocument()
                document.setHtml(banner.toolTip())
                self.assertTrue(GuiQt.mightBeRichText(banner.toolTip()))
                self.assertEqual(
                    document.toPlainText().split("\n"), expected
                )

    def test_empty_account(self):
        page = self.make(listing([]))
        self.assertTrue(page.emptyLabel.isVisible())
        self.assertFalse(self.view.isVisible())
        self.assertFalse(page.amountLabel.isVisible())
        self.assertFalse(page.allBox.isVisible())
        self.assertFalse(page.startButton.isEnabled())

    def test_fits_a_small_window(self):
        page = self.make(listing(["a"], free=1))
        page.show_error("Something went wrong.")
        app.processEvents()
        needed = page.minimumSizeHint()
        self.assertLessEqual(needed.width(), 640)
        self.assertLessEqual(needed.height(), 420)

    def test_many_files(self):
        paths = [f"d{n % 50}/f{n}" for n in range(5000)]
        page = self.make(listing(paths))
        top = self.find("d0")
        self.view.expand(top)
        self.model.toggle(top)
        page.startButton.click()
        self.assertEqual(len(self.sent[0][0]), 4900)


if __name__ == "__main__":
    unittest.main()
