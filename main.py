import hmac
import json
import logging
from datetime import datetime, timezone
from uuid import uuid4

from fastapi import Depends, FastAPI, Header, HTTPException, Response, status
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.config import setting
from app.database import Base, engine, get_db
from app.models import Deployment, SecurityRule
from app.schemas import ApplyRequest, DeploymentCreate, DeploymentOut, JenkinsEvent, RuleOut, RulePayload
from app.services import apply_aws_rule, apply_private_rule, revoke_aws_rule, revoke_private_rule, service_status, target_status, trigger_jenkins

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
logger = logging.getLogger("bridgeops")
Base.metadata.create_all(bind=engine)
app = FastAPI(title="BridgeOps API", version="1.0.0", description="Hybrid-cloud deployment management API")
frontend_origin = setting("FRONTEND_ORIGIN", "http://localhost:5173")
allowed_origins = list({frontend_origin, "http://localhost:5173", "http://127.0.0.1:5173"})
app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_credentials=False,
    allow_methods=["GET", "POST", "PUT", "DELETE"],
    allow_headers=["Content-Type", "X-BridgeOps-Token"],
)


def utcnow():
    return datetime.now(timezone.utc)


@app.get("/api/health")
def health(db: Session = Depends(get_db)):
    try:
        db.execute(text("SELECT 1"))
    except Exception as exc:
        logger.exception("Database health check failed")
        raise HTTPException(status_code=503, detail="Database is unavailable.") from exc
    return {"status": "ok", "database": "connected"}


@app.get("/api/config")
def config():
    return {
        "environment": setting("APP_ENV", "development"),
        "services": service_status(),
        "azure_enabled": False,
    }


@app.get("/api/targets")
def targets():
    return target_status()


def deployment_target(mode: str) -> str:
    return {"public": "aws_ec2", "private": "virtualbox", "hybrid": "both", "lambda": "aws_lambda"}[mode]


@app.get("/api/deployments", response_model=list[DeploymentOut])
def list_deployments(db: Session = Depends(get_db)):
    return db.query(Deployment).order_by(Deployment.created_at.desc()).limit(100).all()


@app.post("/api/deployments", response_model=DeploymentOut, status_code=status.HTTP_201_CREATED)
def create_deployment(payload: DeploymentCreate, db: Session = Depends(get_db)):
    deployment = Deployment(
        project_name=payload.project_name,
        repository_url=payload.repository_url,
        branch=payload.branch,
        deployment_mode=payload.deployment_mode,
        target=deployment_target(payload.deployment_mode),
        status="created",
        image_tag=f"bridgeops-{uuid4().hex[:12]}",
        target_result="{}",
    )
    db.add(deployment)
    db.commit()
    db.refresh(deployment)
    return deployment


@app.get("/api/deployments/{deployment_id}", response_model=DeploymentOut)
def get_deployment(deployment_id: str, db: Session = Depends(get_db)):
    deployment = db.get(Deployment, deployment_id)
    if not deployment:
        raise HTTPException(status_code=404, detail="Deployment was not found.")
    return deployment


@app.post("/api/deployments/{deployment_id}/trigger", response_model=DeploymentOut)
def trigger_deployment(deployment_id: str, db: Session = Depends(get_db)):
    deployment = db.get(Deployment, deployment_id)
    if not deployment:
        raise HTTPException(status_code=404, detail="Deployment was not found.")
    if deployment.status != "created":
        raise HTTPException(status_code=409, detail="This deployment has already been submitted and cannot be triggered again.")
    required = ("JENKINS_URL", "JENKINS_JOB", "JENKINS_USER", "JENKINS_API_TOKEN", "JENKINS_CALLBACK_TOKEN")
    if not all(setting(name) for name in required):
        raise HTTPException(status_code=503, detail="Jenkins is not fully configured. The deployment request is saved but was not triggered.")
    try:
        queue_id, queue_url = trigger_jenkins(deployment)
    except RuntimeError as exc:
        logger.warning("Deployment %s trigger failed: %s", deployment_id, exc)
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    deployment.status = "queued"
    deployment.jenkins_queue_id = queue_id
    base = setting("JENKINS_URL").rstrip("/")
    deployment.jenkins_build_url = f"{base}/job/{setting('JENKINS_JOB')}/" if base else None
    if queue_url and not deployment.jenkins_queue_id:
        logger.info("Jenkins queued deployment %s", deployment_id)
    db.commit()
    db.refresh(deployment)
    return deployment


@app.get("/api/security/rules", response_model=list[RuleOut])
def list_rules(db: Session = Depends(get_db)):
    return db.query(SecurityRule).order_by(SecurityRule.created_at.desc()).all()


@app.post("/api/security/rules", response_model=RuleOut, status_code=status.HTTP_201_CREATED)
def create_rule(payload: RulePayload, db: Session = Depends(get_db)):
    rule = SecurityRule(**payload.model_dump())
    db.add(rule)
    db.commit()
    db.refresh(rule)
    return rule


@app.put("/api/security/rules/{rule_id}", response_model=RuleOut)
def update_rule(rule_id: str, payload: RulePayload, db: Session = Depends(get_db)):
    rule = db.get(SecurityRule, rule_id)
    if not rule:
        raise HTTPException(status_code=404, detail="Security rule was not found.")
    if rule.last_apply_result == "success":
        raise HTTPException(status_code=409, detail="Revoke this applied rule before editing it so the old infrastructure permission is not left behind.")
    for key, value in payload.model_dump().items():
        setattr(rule, key, value)
    rule.last_apply_result = None
    rule.last_apply_error = None
    db.commit()
    db.refresh(rule)
    return rule


@app.delete("/api/security/rules/{rule_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_rule(rule_id: str, db: Session = Depends(get_db)):
    rule = db.get(SecurityRule, rule_id)
    if not rule:
        raise HTTPException(status_code=404, detail="Security rule was not found.")
    if rule.last_apply_result == "success":
        try:
            revoke_aws_rule(rule) if rule.target == "aws_ec2" else revoke_private_rule(rule)
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
    db.delete(rule)
    db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@app.post("/api/security/rules/{rule_id}/apply")
def apply_rule(rule_id: str, request: ApplyRequest, db: Session = Depends(get_db)):
    rule = db.get(SecurityRule, rule_id)
    if not rule:
        raise HTTPException(status_code=404, detail="Security rule was not found.")
    if not rule.enabled:
        raise HTTPException(status_code=409, detail="This security rule is disabled and cannot be applied.")
    broad = rule.source_cidr in {"0.0.0.0/0", "::/0"}
    if rule.protocol == "tcp" and rule.port == 22 and broad:
        raise HTTPException(status_code=400, detail="Public SSH ingress is blocked.")
    if broad and not request.confirm_public_access:
        raise HTTPException(status_code=400, detail="Confirm broad public access before applying this rule.")
    try:
        result = apply_aws_rule(rule) if rule.target == "aws_ec2" else apply_private_rule(rule)
        rule.last_applied_at = utcnow()
        rule.last_apply_result = "success"
        rule.last_apply_error = None
        db.commit()
        return {"status": "success", "message": result, "rule_id": rule.id}
    except (RuntimeError, ValueError) as exc:
        rule.last_apply_result = "failed"
        rule.last_apply_error = str(exc)[:500]
        db.commit()
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@app.post("/api/internal/deployments/{deployment_id}/events")
def deployment_event(
    deployment_id: str,
    payload: JenkinsEvent,
    x_bridgeops_token: str | None = Header(default=None),
    db: Session = Depends(get_db),
):
    expected = setting("JENKINS_CALLBACK_TOKEN")
    if not expected or not x_bridgeops_token or not hmac.compare_digest(expected, x_bridgeops_token):
        raise HTTPException(status_code=401, detail="Invalid callback authentication.")
    deployment = db.get(Deployment, deployment_id)
    if not deployment:
        raise HTTPException(status_code=404, detail="Deployment was not found.")
    new_status = payload.status
    deployment.status = new_status
    deployment.jenkins_build_number = str(payload.build_number) if payload.build_number is not None else deployment.jenkins_build_number
    supplied_url = payload.build_url
    if isinstance(supplied_url, str) and supplied_url.startswith(setting("JENKINS_URL").rstrip("/") + "/"):
        deployment.jenkins_build_url = supplied_url[:1000]
    target_result = payload.target_result
    deployment.target_result = json.dumps(target_result)[:20000]
    message = payload.error_message
    deployment.error_message = str(message)[:1000] if message and new_status in {"failed", "partially_failed"} else None
    deployment.updated_at = utcnow()
    if new_status in {"success", "failed", "partially_failed", "cancelled"}:
        deployment.completed_at = utcnow()
    db.commit()
    return {"status": "accepted"}
