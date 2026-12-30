"""Map only the domain exceptions declared by an HTTP endpoint."""

from contextlib import contextmanager

from fastapi import HTTPException


@contextmanager
def api_errors(*, missing=(), conflict=(), invalid=()):
    try:
        yield
    except missing as error:
        raise HTTPException(404, detail=str(error)) from error
    except conflict as error:
        raise HTTPException(409, detail=getattr(error, "detail", str(error))) from error
    except invalid as error:
        raise HTTPException(422, detail=str(error)) from error
