"""HTTP routes for SilverShield."""

from flask import Blueprint, jsonify

from .db import get_db

bp = Blueprint("main", __name__)


@bp.get("/health")
def health():
    """Report app and database availability."""
    get_db().execute("SELECT 1")
    return jsonify(status="ok")
