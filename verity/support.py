"""Help → Support Wildo's World: the Wildo's World image and a PayPal donation link."""

from pathlib import Path

from PyQt6.QtCore import Qt, QUrl
from PyQt6.QtGui import QAction, QDesktopServices, QPixmap
from PyQt6.QtWidgets import (QDialog, QDialogButtonBox, QHBoxLayout, QLabel,
                            QPushButton, QVBoxLayout)

PAYPAL_URL = "https://www.paypal.com/qrcodes/p2pqrc/K5AKVLJ6QAYEN"
IMAGE = Path(__file__).resolve().parent / "support" / "wildos-world.png"


def open_paypal():
    QDesktopServices.openUrl(QUrl(PAYPAL_URL))


class SupportDialog(QDialog):
    def __init__(self, app_name, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Support Wildo's World")
        pic = QLabel()
        pix = QPixmap(str(IMAGE))
        if not pix.isNull():
            pic.setPixmap(pix.scaled(160, 160, Qt.AspectRatioMode.KeepAspectRatio,
                                     Qt.TransformationMode.SmoothTransformation))
        text = QLabel(
            f"<h3>Wildo's World</h3>"
            f"<p>{app_name} is free and open source. If you enjoy it, you can "
            f"support its development with a donation through "
            f"<a href='{PAYPAL_URL}'>PayPal</a>.</p>")
        text.setWordWrap(True)
        text.setOpenExternalLinks(True)
        text.setMinimumWidth(280)
        donate = QPushButton("Donate with PayPal")
        donate.clicked.connect(open_paypal)
        right = QVBoxLayout()
        right.addWidget(text)
        right.addWidget(donate)
        right.addStretch(1)
        row = QHBoxLayout()
        row.addWidget(pic, 0, Qt.AlignmentFlag.AlignTop)
        row.addLayout(right, 1)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.reject)
        lay = QVBoxLayout(self)
        lay.addLayout(row)
        lay.addWidget(buttons)


def add_support_actions(menu, parent, app_name):
    """Add "Support Wildo's World…" and "Donate with PayPal" to a Help menu."""
    menu.addSeparator()
    support = QAction("Support Wildo's World…", parent)
    support.triggered.connect(lambda: SupportDialog(app_name, parent).exec())
    menu.addAction(support)
    donate = QAction("Donate with PayPal", parent)
    donate.triggered.connect(open_paypal)
    menu.addAction(donate)
    return support, donate
