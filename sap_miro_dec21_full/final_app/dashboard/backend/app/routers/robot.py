"""FastAPI router for the MIRO robot — status, start, stop, log, report."""
from __future__ import annotations

from collections import deque
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse, PlainTextResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..database import get_db
from ..models import RobotRun, User
from ..security import current_user, require
from ..services import robot
from ..services.persist import audit
from ..services.sap import get_sap

router = APIRouter(prefix="/api", tags=["robot"])


@router.get("/robot/status")
def robot_status(_: User = Depends(current_user)):
    return robot.status()


@router.post("/robot/run")
def robot_run(db: Session = Depends(get_db), user: User = Depends(require("approver"))):
    r = robot.trigger(user.username, "MANUAL")
    if not r["started"] and not r["queued"]:
        raise HTTPException(409, r["reason"])
    audit(db, "ROBOT_START_REQUESTED", None, r, user.username)
    return r


@router.post("/robot/stop")
def robot_stop(db: Session = Depends(get_db), user: User = Depends(require("admin"))):
    ok = robot.stop_current()
    audit(db, "ROBOT_STOP_REQUESTED", None, {"stopped": ok}, user.username)
    return {"stopped": ok}


@router.get("/robot/runs")
def robot_runs(limit: int = 20, _: User = Depends(current_user), db: Session = Depends(get_db)):
    runs = db.scalars(select(RobotRun).order_by(RobotRun.id.desc()).limit(min(limit, 200)))
    return [robot.run_dict(r) for r in runs]


@router.get("/robot/runs/{run_id}/log")
def robot_log(run_id: int, tail: int = 200, _: User = Depends(current_user), db: Session = Depends(get_db)):
    run = db.get(RobotRun, run_id)
    if run is None:
        raise HTTPException(404, "Run not found")
    if not run.log_path or not Path(run.log_path).is_file():
        raise HTTPException(404, "Log file not found")
    lines = deque(Path(run.log_path).read_text(encoding="utf-8", errors="replace").splitlines(), maxlen=tail)
    return PlainTextResponse("\n".join(lines))


@router.get("/robot/runs/{run_id}/report")
def robot_report(run_id: int, _: User = Depends(current_user), db: Session = Depends(get_db)):
    run = db.get(RobotRun, run_id)
    if run is None:
        raise HTTPException(404, "Run not found")
    if not run.report_path or not Path(run.report_path).is_file():
        raise HTTPException(404, "Report not found")
    return FileResponse(run.report_path, media_type="text/html")


@router.get("/sap/status")
def sap_status(_: User = Depends(current_user)):
    return get_sap()
