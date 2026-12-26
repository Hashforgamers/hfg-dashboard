"""The cafe's "about" text and social accounts, edited in Settings. Sign-in: app/middleware/rbac_guard.py."""
from flask import Blueprint, current_app, jsonify, request
from sqlalchemy.exc import SQLAlchemyError

from app.extension.extensions import db
from app.services import cafe_public_profile
from app.services.form_validation import FieldInvalid

bp_cafe_public_profile = Blueprint('cafe_public_profile', __name__, url_prefix='/api/vendor/<int:vendor_id>/public-profile')


@bp_cafe_public_profile.get('')
def get_profile(vendor_id):
    return jsonify(cafe_public_profile.load(vendor_id))


@bp_cafe_public_profile.put('')
def put_profile(vendor_id):
    data = request.get_json(silent=True)
    try:
        return jsonify(cafe_public_profile.save(vendor_id, data if isinstance(data, dict) else {}))
    except FieldInvalid as error:
        return jsonify(error=str(error), message=str(error)), 400
    except SQLAlchemyError:
        db.session.rollback()
        current_app.logger.exception('Saving public profile failed vendor=%s', vendor_id)
        message = 'Could not save right now. Please try again.'
        return jsonify(error=message, message=message), 503
