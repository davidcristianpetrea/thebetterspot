import hashlib
import os
from PyQt6.QtCore import Qt, QUrl
from PyQt6.QtGui import QPixmap
from PyQt6.QtNetwork import QNetworkAccessManager, QNetworkRequest, QNetworkReply
from PyQt6.QtWidgets import QLabel, QHBoxLayout, QWidget
from ..otsconfig import config, cache_dir

# Shared QNetworkAccessManager singleton and pixmap cache to prevent thread/socket exhaustion
# and provide instantaneous thumbnail rendering without stutter on macOS.
_shared_manager = None
_pixmap_cache = {}


def _get_shared_manager():
    global _shared_manager
    if _shared_manager is None:
        _shared_manager = QNetworkAccessManager()
    return _shared_manager


def _get_disk_cache_path(url, size):
    try:
        thumbs_dir = os.path.join(cache_dir(), "thumbs")
        os.makedirs(thumbs_dir, exist_ok=True)
        url_hash = hashlib.md5(url.encode("utf-8")).hexdigest()
        return os.path.join(thumbs_dir, f"{url_hash}_{size}.png")
    except Exception:
        return None


class LabelWithThumb(QWidget):
    def __init__(self, label, thumb_url):
        super().__init__()

        self.aspect_ratio = config.get("thumbnail_size", 60)
        self.thumb_url = thumb_url or ""

        # Create a horizontal layout
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)

        # Create the QLabel for the text
        self.label = QLabel(self)
        self.label.setText((label or "").strip())
        self.label.setWordWrap(True)
        self.label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)

        # Create the QLabel for the pixmap
        self.image_label = QLabel(self)
        self.image_label.setFixedSize(self.aspect_ratio, self.aspect_ratio)

        # Check in-memory pixmap cache first (instantaneous rendering)
        cache_key = (self.thumb_url, self.aspect_ratio)
        if cache_key in _pixmap_cache:
            self.image_label.setPixmap(_pixmap_cache[cache_key])
        elif self.thumb_url and self.thumb_url.startswith(("http://", "https://")):
            # Check persistent disk cache next
            disk_path = _get_disk_cache_path(self.thumb_url, self.aspect_ratio)
            if disk_path and os.path.isfile(disk_path):
                disk_pixmap = QPixmap(disk_path)
                if not disk_pixmap.isNull():
                    _pixmap_cache[cache_key] = disk_pixmap
                    self.image_label.setPixmap(disk_pixmap)
                else:
                    self._start_download(cache_key, disk_path)
            else:
                self._start_download(cache_key, disk_path)

        # Add both labels to the layout
        layout.addWidget(self.image_label)
        layout.addWidget(self.label)

        self.setLayout(layout)

    def text(self):
        return self.label.text() if hasattr(self, 'label') else ""

    def _start_download(self, cache_key, disk_path):
        manager = _get_shared_manager()
        request = QNetworkRequest(QUrl(self.thumb_url))
        request.setAttribute(
            QNetworkRequest.Attribute.RedirectPolicyAttribute,
            QNetworkRequest.RedirectPolicy.NoLessSafeRedirectPolicy
        )
        reply = manager.get(request)
        reply.finished.connect(lambda r=reply, key=cache_key, dp=disk_path: self._on_thumb_finished(r, key, dp))

    def _on_thumb_finished(self, reply: QNetworkReply, cache_key, disk_path):
        try:
            if reply.error() == QNetworkReply.NetworkError.NoError:
                image_data = reply.readAll()
                pixmap = QPixmap()
                if pixmap.loadFromData(image_data):
                    scaled_pixmap = pixmap.scaled(
                        self.aspect_ratio,
                        self.aspect_ratio,
                        Qt.AspectRatioMode.KeepAspectRatio,
                        Qt.TransformationMode.SmoothTransformation
                    )
                    _pixmap_cache[cache_key] = scaled_pixmap
                    self.image_label.setPixmap(scaled_pixmap)
                    # Persist to disk cache so future loads are instantaneous
                    if disk_path:
                        try:
                            scaled_pixmap.save(disk_path, "PNG")
                        except Exception:
                            pass
        except Exception:
            pass
        finally:
            reply.deleteLater()
