"""photosort: local culling and organising for large Sony RAW + JPEG photo libraries."""

__version__ = "0.1.0"

RAW_EXTS = {".arw", ".srf", ".sr2", ".dng", ".cr2", ".cr3", ".nef", ".raf", ".orf", ".rw2"}
JPEG_EXTS = {".jpg", ".jpeg"}
HEIF_EXTS = {".hif", ".heif", ".heic"}
IMAGE_EXTS = RAW_EXTS | JPEG_EXTS | HEIF_EXTS
