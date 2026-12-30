"""Encode large, already shaped workbench tables in one pass."""

import json

from fastapi import Response
from fastapi.encoders import jsonable_encoder


def table_response(data):
    # Let the JSON encoder walk native rows. FastAPI still formats dates and other scalar types.
    body = json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":"), default=jsonable_encoder)
    return Response(body, media_type="application/json")
