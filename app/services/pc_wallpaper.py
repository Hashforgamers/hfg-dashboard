"""Wallpaper images for the PC kiosk (lock screen and launcher).

The dashboard uploads an image here, then sends the ``set_wallpaper`` action with the
returned ``image_url`` to the chosen PCs (app/services/pc_remote.py). PCs download it, so
it is hosted on Cloudinary, as a JPEG no wider than the 2560 px the kiosk draws. A PC is
only ever sent an image its own cafe uploaded (``owns``), never an arbitrary link.
"""
import re
import uuid

from flask import current_app

from app.services.cafe_wallet_service import CafeError

MAX_BYTES = 10 * 1024 * 1024
MAX_WIDTH = 2560
FOLDER = 'KIOSK_WALLPAPERS'
TOO_BIG = 'Keep the wallpaper under 10 MB'


def _is_image(head):
    """JPEG, PNG or WEBP, by content: a browser's file type can't be trusted."""
    return (head.startswith(b'\xff\xd8\xff') or head.startswith(b'\x89PNG\r\n\x1a\n')
            or (head[:4] == b'RIFF' and head[8:12] == b'WEBP'))


def owns(vendor_id, url):
    cloud = current_app.config.get('CLOUDINARY_CLOUD_NAME')
    if not cloud or not isinstance(url, str):
        return False
    return bool(re.fullmatch(
        rf'https://res\.cloudinary\.com/{re.escape(cloud)}/image/upload/(?:v\d+/)?'
        rf'{FOLDER}/vendor_{int(vendor_id)}/[0-9a-f]{{32}}\.jpg', url))


def upload(vendor_id, storage):
    if storage is None or not storage.filename:
        raise CafeError('Choose an image')
    data = storage.stream.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise CafeError(TOO_BIG, 413)
    if not _is_image(data[:12]):
        raise CafeError('The wallpaper must be a JPG, PNG or WEBP image')
    cfg = current_app.config
    if not all(cfg.get(k) for k in ('CLOUDINARY_CLOUD_NAME', 'CLOUDINARY_API_KEY', 'CLOUDINARY_API_SECRET')):
        raise CafeError('Image uploads are not set up on the server', 503)
    import cloudinary
    import cloudinary.uploader
    cloudinary.config(cloud_name=cfg['CLOUDINARY_CLOUD_NAME'], api_key=cfg['CLOUDINARY_API_KEY'],
                      api_secret=cfg['CLOUDINARY_API_SECRET'], secure=True)
    try:
        result = cloudinary.uploader.upload(
            data, folder=f'{FOLDER}/vendor_{int(vendor_id)}', public_id=uuid.uuid4().hex, resource_type='image',
            overwrite=False, format='jpg',
            transformation=[{'width': MAX_WIDTH, 'crop': 'limit', 'quality': 'auto:good'}])
    except Exception as error:  # cloudinary raises its own error types
        current_app.logger.warning('Wallpaper upload failed for vendor %s: %s', vendor_id, error)
        raise CafeError('The image could not be uploaded. Try again, or try another image.', 502) from error
    return {'image_url': result['secure_url'], 'width': result.get('width'), 'height': result.get('height')}
