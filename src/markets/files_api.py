"""Download a verified copy, including partial reads from the same bytes."""

from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated

from fastapi import Depends, Path as PathParam, Query, Request, Response
from fastapi.responses import FileResponse

from ..http_errors import api_errors


Revision = Annotated[int, Query(ge=1, le=2147483647)]
Fingerprint = Annotated[str, PathParam(pattern=r"^[a-f0-9]{64}$")]


def _range_directory(request: Request):
    if "range" in request.headers:
        with TemporaryDirectory() as directory:
            yield Path(directory)
    else:
        yield None


RangeDirectory = Annotated[Path | None, Depends(_range_directory)]


def download(workbook, fingerprint, directory):
    with api_errors(missing=FileNotFoundError, conflict=ValueError):
        content = workbook.read(fingerprint)
    mime = ("application/vnd.ms-excel" if workbook.path.suffix.lower() == ".xls"
            else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    if directory is None:
        headers = FileResponse(workbook.path, filename=workbook.path.name, media_type=mime).headers
        return Response(content, headers=headers)
    copy = directory / workbook.path.name
    copy.write_bytes(content)
    return FileResponse(copy, filename=copy.name, media_type=mime)
